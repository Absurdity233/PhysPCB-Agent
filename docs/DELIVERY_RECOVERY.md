# 搜索结束后恢复交付

若搜索仍在进行且已开启 `--checkpoint-search`，请使用[搜索中断恢复](SEARCH_RECOVERY.md)。两种清单用途不同，不能交叉加载。

适用于候选搜索已经完成、官方编辑器在重铺铜或复验期间中断的任务。新版 `optimize` 会在开始交付前原子写入 `delivery-checkpoint.json`。即使尚未生成最终报告，只要清单及对应工程文件完整，就可以在新目录重试。

## 复用同一组候选

第一次运行时指定原工程、显式配置和全新的输出目录。保留整个输出目录。

```powershell
$src = "cases/case3_narrow_corridor_rollback/project"
$cfg = "docs/physpcb.case3.json"
physpcb optimize $src --config $cfg --autonomous --out tmp_out/search-01
```

确认嘉立创客户端可以加载 PCB 后，在另一个新目录中恢复。下面的命令同时接受原运行目录或其下的 `delivery-checkpoint.json` 文件。

```powershell
physpcb optimize $src --config $cfg --resume-delivery tmp_out/search-01 --out tmp_out/retry-01
$result = Get-Content -LiteralPath tmp_out/retry-01/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json
$result.delivery_checkpoint
$result.delivery
$result.official.attempts
if ($result.delivery.signed_off -eq $true) {
    $result.best_project
    $result.best_sha256
}
```

Case 3 用于验证连接错误能阻止签核。即使完全恢复候选，也可能因正式 DRC 失败而返回退出码 1。使用已有的真实开源电源板样例时，可以把 `$src`、`$cfg` 分别换成 `tmp_out/community_raw/robot_power`、`docs/physpcb.robot_power.json`，并换用新的运行目录。

## 恢复时的检查

1. 检查清单的内容摘要、软件版本、Python 源码与数值库版本指纹、PCB UUID、原工程文件摘要和生效配置。原板、旧运行目录、新交付目录必须彼此分离。所有 PCB 操作仍通过事务沙盒执行。
2. 核对原始副本及清单中各候选的工程文件，复制并重新解析，核查锁区零位移。对可以进入选优的候选独立复算全部工况，核对拓扑、扰动、设计裕量、改铜预算和适用的 PDN 要求。结果变化时停止。
3. 若搜索阶段已选中的动态覆铜候选在调用编辑器时失联，清单会用 `retry_repour` 标记。新任务从 `repour_inputs` 中的调用前副本重试该候选的重铺铜及全工况评估，丢弃中断时编辑器可能写到一半的副本。运行不会产生新的修复方案。
4. 沿用原选优规则和官方复验预算。重新进行重铺铜、保存、格式校验、保存后物理复算、重新打开和 DRC，核对文件稳定性。旧的签核结果不会被沿用。

在新的 `optimization.json` 中，`delivery_checkpoint.search_reused=true`、`telemetry.timings_s.search_s=0` 表明没有重新搜索。候选和搜索轮次来自上次记录。仅当 `delivery.signed_off=true` 时，才能使用此次报告给出的 `best_project` 和 `best_sha256` 作为签核结果。

## 可复现条件

- 使用原配置。首次若指定了 `--search`，恢复时同样指定。程序会恢复已记录的自主选优模式与当次参与搜索的策略经验，不再调用模型或读取更新后的经验库。不要附加 `--provider`、`--model`、`--experience`、`--memory-dir` 或 `--no-verify-cli`。
- 可以加 `--checkpoint-sha256`，值取自之前可信记录里的 `delivery_checkpoint.sha256`，或首次保存清单时独立记录的文件 SHA-256。清单自带的摘要用于发现内容变化，不能证明文件来源。
- 不要把旧报告里的 `best_project` 当作原工程，也不要在旧运行目录内创建新结果。确认交付前保留 `original`、`candidates`、可能存在的 `repour_inputs` 和清单。
- 搜索过程中尚未生成清单就中断、旧版本缺少清单，或输入和求解器发生变化时，需要重新搜索。多随机种子评测的逐种子恢复仍使用 `ablate --resume`。
