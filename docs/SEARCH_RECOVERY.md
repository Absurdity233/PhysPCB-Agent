# 搜索中断恢复

`optimize` 默认只在搜索完成后保存交付清单。若求解耗时长，首次运行加 `--checkpoint-search`，在搜索中途也能恢复。每次写入会同步刷新 JSON 文件，候选较多时会增加磁盘写入量。

| 中断时保留的文件 | 操作 | 输出目录 |
| --- | --- | --- |
| `search-checkpoint.json` 和已记入清单的工程副本 | `optimize --resume-search <原运行目录>`，继续剩余候选 | 全新目录 |
| `delivery-checkpoint.json` 和候选池 | [`optimize --resume-delivery <原运行目录>`](DELIVERY_RECOVERY.md)，重新进行官方交付 | 全新目录 |
| 配对评测的种子回执 | [`ablate --seeds … --resume`](ABLATION.md)，复用完整种子 | 原配对评测目录 |

## 用 Case 3 复现

下面的命令只检查离线交付条件。可在第一个候选落盘后按 Ctrl+C，或让第一次运行完成。保留整个输出目录，避免删除 `original`、`candidates` 或 `repour_inputs`。

```powershell
$src = "cases/case3_narrow_corridor_rollback/project"
$cfg = "docs/physpcb.seed_case3.json"
physpcb optimize $src --config $cfg --autonomous --no-verify-cli --checkpoint-search --out tmp_out/search-01
```

等进程退出后，记录最后一次原子写入的清单摘要。恢复时可传原目录或清单文件。如果有从可信渠道单独保存的摘要，用该值核对文件，避免把已改动的文件当作基准。文件内的自校验摘要只用于发现不一致。

```powershell
$file = "tmp_out/search-01/search-checkpoint.json"
$sha = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
physpcb optimize $src --config $cfg --no-verify-cli --resume-search $file --checkpoint-sha256 $sha --out tmp_out/search-02
$r = Get-Content -LiteralPath tmp_out/search-02/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json
$r.search_checkpoint.reused
$r.search_rounds
$r.delivery
```

`search_checkpoint.reused` 按阶段记录已复用的次数。键 `edit`、`coarse`、`adaptive` 和 `full` 分别对应试改、粗筛、标称求解和全工况复算。缺省的阶段复用数为零。搜索恢复会重新评估原板并重建调度状态，`search_s` 可以大于零。

## 如何继续同一次实验

- 使用原始输入工程、原 PCB UUID、同一配置、同一求解器源码与数值库版本。如果之前用了 `--search`，恢复时保持同一方法。官方复验选项也必须保持一致。示例加了 `--no-verify-cli`，要使用官方链路请在两次命令中都去掉该选项。
- 自主模式与已读取的经验保存在清单中。恢复时省略 `--experience` 和 `--memory-dir`。有模型参与时保持相同的厂商和模型。只重放已保存的工具选择、算子顺序和计数。尚未完成的后续轮次仍可调用模型，因此未来决策可能不同。
- 调度器从相同种子重建候选顺序、去重记录、反馈和种群，逐轮核对随机数状态、剩余预算和任务队列。文件、锁区、输入配置或重放状态不一致时停止。
- 每个阶段按队列顺序记录已完成的连续部分。并发任务可能乱序结束，尚未进入清单的任务会重算。编辑器在重铺铜时中断，恢复时优先使用与清单哈希相符的调用前副本。不会沿用上次签核。
- 缓存只在当前进程内使用。标称求解按候选隔离，每轮结束后依次合入已验证的直流结果。独立全工况求解和最终选中工程的文件复算都绕过该缓存。恢复前后的耗时、缓存命中数可以不同。

## MCP

`heal_pcb` 的首次请求可传 `checkpoint_search=true`。恢复时传 `resume_search`，可加 `expected_checkpoint_sha256`。每次传相同的 `project_path`、`config_path` 和 `verify_cli`，并指定新的 `output_dir`。`handoff=true` 也会返回 `search_checkpoint`。搜索恢复和交付恢复互斥。

只有当前运行的 `delivery.signed_off=true` 才代表官方签核通过。读取同一份 `optimization.json` 的 `best_project` 和 `best_sha256` 确认交付工程。Case 3 用来验证离线达标的板仍可能因官方 DRC 报错而拒签。

[中断恢复回归测试](../tests/test_search_checkpoint.py)覆盖首个全工况结果、部分编辑、模型调用、队列与文件变化、模拟编辑器中断和 MCP 普通搜索。[发布审计](RELEASE_AUDIT.md)的实机分支会在 Case 3 搜索中断后继续交付并检查两次 DRC。
