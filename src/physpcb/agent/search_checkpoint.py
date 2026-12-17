"""Atomic prefixes of ordered search batches. Replay the scheduler, not completed solves."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy

from physpcb.agent import delivery_checkpoint as dc
from physpcb.tx_engine import HardwareTransactionManager as Tx


class SearchPool(dc.FrozenPool):
    filename = dc.SEARCH_FILENAME

    def verify_files(self):
        # The file manifest and the stream of partial observations are two
        # views of the same prefix. Reject inconsistent or truncated histories.
        state = self.data.get("search_state")
        if (not isinstance(state, dict) or not isinstance(state.get("policy"), dict)
                or any(not isinstance(state.get(k), list) for k in ("frames", "choices", "generations"))):
            raise ValueError("Invalid search checkpoint")
        current = {}
        self.completed_full = set()
        for idx, frame in enumerate(state["frames"]):
            if (not isinstance(frame, dict) or frame.get("phase") not in ("edit", "coarse", "adaptive", "full")
                    or not isinstance(frame.get("done"), list) or not isinstance(frame.get("queue"), list)
                    or len(frame["done"]) > len(frame["queue"])
                    or (idx + 1 < len(state["frames"]) and len(frame["done"]) != len(frame["queue"]))):
                raise ValueError("Invalid search frame")
            for result in frame["done"]:
                if not isinstance(result, dict) or not isinstance(result.get("id"), str):
                    raise ValueError("Invalid saved observation")
                cid = result["id"]
                if frame["phase"] == "edit":
                    row = result.copy()
                    if cid in current or type(row.pop("materialized", None)) is not bool:
                        raise ValueError("Invalid saved edit")
                    current[cid] = row
                elif cid not in current:
                    raise ValueError("Observation without a saved edit")
                elif frame["phase"] == "full":
                    current[cid] = result
                    self.completed_full.add(cid)
        if list(current.values()) != self.data["candidates"][1:]:
            raise ValueError("Search candidate files differ from recorded results")
        super().verify_files()

    def folder(self, row):
        path = super().folder(row)
        # A worker may already have handed a suffix of the queue to the editor
        # when the last published prefix was interrupted.
        if row["id"] != "original" and not row.get("retry_repour"):
            pristine = self.path.parent / "repour_inputs" / row["id"]
            if pristine.is_dir() and row["id"] not in self.completed_full:
                from physpcb.agent.optimizer import _hashes
                if pristine.resolve() == pristine and _hashes(pristine) == row.get("files"):
                    return pristine
        return path

    def restore(self, out, config, checkpoint):
        from physpcb.agent.optimizer import _require_locks, _sandbox
        super().restore(out, config, checkpoint)
        for row in self.data["candidates"][1:]:
            if row.get("retry_repour"):
                copy = _sandbox(out / "candidates" / row["id"], out / "repour_inputs" / row["id"], config)
                _require_locks(copy, checkpoint)


def stage(pool, journal, phase, fn, items):
    return pool.map(fn, items) if journal is None else journal.run(pool, phase, fn, items)


class SearchJournal:
    def __init__(self, out, saved, origin, verify_cli, client, **metadata):
        self.out, self.saved, self.metadata = out, saved, metadata
        spec = getattr(client, "spec", None)
        # Never serialize client options, endpoints, tokens or completion text.
        policy = dict(verify_cli=verify_cli, llm=client is not None,
                      provider=getattr(spec, "vendor", None), model=getattr(spec, "model", None))
        if saved:
            dc.check_replay(saved.data["candidates"][0], origin)
            state = deepcopy(saved.data["search_state"])
            if state["policy"] != policy:
                raise ValueError("Search verification or model settings changed")
            rows = saved.data["candidates"][1:]
        else:
            state = dict(policy=policy, frames=[], generations=[], choices=[])
            rows = []
        self.state, self.pos, self.reused = state, 0, Counter()
        self.rows = {row["id"]: row for row in [deepcopy(origin), *rows]}
        self.flush()

    def flush(self):
        self.receipt = dc.save(
            self.out, rows=list(self.rows.values()), rounds=[], exploration=None,
            resumed_from=self.saved.digest if self.saved else None, search_state=self.state,
            **self.metadata,
        )

    def choose(self, planner, ops, tools, remaining):
        history = self.state["choices"]
        if planner.generation > len(history):
            tool, selected = planner._choices(ops, tools, remaining)
            history.append(dict(tool=tool, operators=selected, source=planner.source,
                                counts={k: planner.report[k] for k in
                                        ("llm_calls", "llm_decisions", "fallback_count")}))
            self.flush()
            return tool, selected
        item = history[planner.generation-1]
        selected = item["operators"]
        if (item["tool"] not in tools or item["source"] not in ("rules", "llm", "fallback")
                or not selected or len(set(selected)) != len(selected) or not set(selected) <= set(ops)):
            raise ValueError("Saved planning decision is no longer available")
        planner.source = item["source"]
        for k in ("llm_calls", "llm_decisions", "fallback_count"):
            planner.report[k] = item["counts"][k]
        return item["tool"], selected

    def generation(self, number, remaining, **limits):
        generations = self.state["generations"]
        record = dict(round=number, remaining=remaining, **limits)
        if number <= len(generations):
            if dc._digest(generations[number-1]) != dc._digest(record):
                raise ValueError("Search random state or budgets diverged")
        else:
            generations.append(record)
            self.flush()

    def run(self, pool, phase, fn, items):
        # Only the coordinator publishes results, in input order. Later futures
        # may finish first or even modify their working files before a crash.
        frames = self.state["frames"]
        queue = deepcopy(items) if phase == "edit" else [row["id"] for row, _ in items]
        if self.pos == len(frames):
            frames.append(dict(phase=phase, queue=queue, done=[]))
            self.flush()
        frame = frames[self.pos]
        self.pos += 1
        done = frame["done"]
        if (frame["phase"] != phase or dc._digest(frame["queue"]) != dc._digest(queue)
                or len(done) > len(items)):
            raise ValueError("Search queue diverged from the saved checkpoint")
        for item, recorded in zip(items, done):
            result = deepcopy(recorded)
            expected_id = f"c{item[0]:02d}" if phase == "edit" else item[0]["id"]
            if result["id"] != expected_id or expected_id not in self.rows:
                raise ValueError("Checkpoint candidate does not match its queue")
            self.reused[phase] += 1
            if phase == "edit":
                board = None
                if result.pop("materialized"):
                    cfg = self.metadata["config"]
                    board = Tx(self.out / "candidates" / expected_id, lock=cfg.lock, pcb_uuid=cfg.pcb_uuid).project
                yield result, board
            elif phase == "adaptive":
                yield item[0], item[1], result
            else:
                row, board = item
                row.clear()
                row.update(result)
                yield (row, board) if phase == "coarse" else row
        for result in pool.map(fn, items[len(done):]):
            snapshot = deepcopy(result if phase == "full" else result[-1] if phase == "adaptive" else result[0])
            if phase in ("edit", "full"):
                self.rows[snapshot["id"]] = snapshot
            if phase == "edit":
                snapshot = dict(snapshot, materialized=result[1] is not None)
            done.append(snapshot)
            self.flush()
            yield result

    def finish(self):
        if self.pos != len(self.state["frames"]):
            raise ValueError("Search ended before the saved queue was exhausted")
        if self.saved:
            self.saved.verify_files()
        return dict(self.receipt, reused=dict(self.reused))
