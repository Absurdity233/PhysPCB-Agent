# 发布前审计

运行 [release_audit.py](../scripts/release_audit.py) 可以生成一份带源码指纹的 `release-audit.json`。默认执行离线回归。只有加上 `--verify-cli` 才会连接嘉立创桌面客户端，检查官方签核与拒签。脚本不会提交代码、打标签或发布版本。

## 从新目录运行

在仓库根目录使用 Python 3.10 以上的虚拟环境，安装本地开发版。需要 Node.js 运行桥接脚本测试，ngspice 用于电路对照。将 ngspice 控制台程序加入 PATH，或用 `PHYSPCB_NGSPICE` 指定它的路径。单元测试跳过也会导致审计失败。

```powershell
python -m pip install -e ".[dev]"
physpcb install-skill --target claude
python scripts/release_audit.py --fetch --out tmp_out/rc-offline
```

`--fetch` 联网下载固定提交中的板文件。要检查完整官方流程，请先启动嘉立创 EDA 专业版，避免同时运行其他桌面联调。使用另一个全新的输出目录。

```powershell
physpcb doctor
python scripts/release_audit.py --fetch --verify-cli --out tmp_out/rc-live
```

审计会调用 [build_showcase_and_facts.py](../scripts/build_showcase_and_facts.py)，更新当前工作区的 `docs/FACTS.md`、`docs/index.html`、优化报告、验证数据及图形资源。构建所需的工程沙盒位于当次审计目录，交付文件和输入工程保持分离。建议从干净工作区运行，便于查看生成的差异。

## 使用已下载的板

已有缓存时，把 `--fetch` 换成 `--sources <缓存父目录>`。父目录下应有 `example_car/` 和 `aht20/`。官方复验还需要 `robot_power/` 和 `envmon/`。直接复用完整审计的下载目录即可。脚本核对原工程和配置摘要，拒绝多余文件、文件变化和不一致的配置。

```powershell
python scripts/release_audit.py --sources tmp_out/rc-live/evidence/sources --out tmp_out/rc-recheck
```

内置 Case 3 及官方正例的指纹见 [release_inputs.json](../scripts/release_inputs.json)。两块留出板的上游提交、换行方式、焊盘及配置见[冻结清单](holdout/manifest.json)。审计不会读取旧的评测结论来判定本次运行是否通过。

## 读回执

运行过程中脚本分阶段原子更新回执。等命令完成并看到 `finished_utc` 后再使用最终结果。

| 字段 | 检查内容 |
| --- | --- |
| `ok` | 本次请求的全部检查通过。默认离线运行即使通过，也没有官方签核。 |
| `fingerprints`、`inputs` | 当前版本与安装记录、源码及测试、求解器和依赖、基准目录、各板工程和配置摘要。结束时复查。 |
| `offline_passed` | 自检 20/20、离线测试无失败或跳过、五案基准 5/5、独立物理对照、证书和配对评测均符合预期。 |
| `steps.certificate` | 在沙盒内修复 Case 3，核对原板与输出 PCB 哈希、UUID、锁区零位移及证书摘要。证书校验不能代替 DRC。 |
| `steps.case3`、`steps.example_car`、`steps.aht20` | 三个固定种子各跑五种方法，随后读回全部种子，对比恢复前后的汇总，并检查每个种子的实际生效配置。 |
| `steps.showcase.document_sha256` | 生成器输出的账本、展台和多物理验证数据的摘要。副本在 `evidence/documents/`。 |
| `official.status` | `not_requested` 未请求，`not_run` 未启动，`unverified` 缺少完整的官方复验证据，`passed` 表示正负对照与恢复复验均符合预期。 |
| `errors` | 未通过的步骤及原因。测试明细在 `evidence/pytest.log` 和 `evidence/pytest.xml`。 |

配对评测使用种子 17、29、41，每块板首次评测最多并行两个种子，随后用单进程核验回执。Case 3 要求四种搜索方法均通过压降、温升、改铜和过孔预算检查，规则基线单列。五负载星形供电板 `example_car` 要求五种方法均离线通过。两块留出板还逐一运行缺供电端、缺负载、缺电流和缺回流端的负对照。完整六板测试见[留出评测](HOLDOUT.md)。

对 `aht20`，所有方法均须完成三工况求解。规则基线仍因剩余 DFM 违规拒绝放行。四种搜索方法均须选中改版、清零 DFM、满足改版预算，并保持器件位置和过孔不变。另在内存中移除 J1.A4B9 的异形铜轮廓，要求求解器返回 `POWER_SOURCE_UNRESOLVED`。见 `steps.aht20.polygon_control` 与 `evidence/aht20.result.json`。

## 核实官方交付

正例 `robot_power` 需首次搜索和[交付恢复](DELIVERY_RECOVERY.md)两次签核均成功。恢复时绑定首次清单哈希、选中候选及搜索轮次，要求搜索时间为零。每次都要通过重铺、保存后复算、重开和两次 DRC，以及实际交付文件的哈希检查。

Case 3 在第一个全工况候选落盘后主动中断，绑定清单摘要，在新目录[恢复搜索](SEARCH_RECOVERY.md)。审计要求复用该次全工况求解、保持中断目录的文件树摘要一致，并在两次正式 DRC 中都看到真实错误。客户端断连不能算预期拒签。复用计数见 `official.case3.search_checkpoint.reused`。

对 `aht20` 独立执行一次[多工况 DFM 联合修复](DFM_REPAIR.md)。审计核对加宽、冗余走线删除和丝印改动记录，检查器件、过孔及锁区，再核对重铺、保存后复算和重开结果。签核证据在 `official.aht20` 和 `evidence/aht20-live/optimization.json`。配对评测的 15 次运行仍是离线对照。

最后对 `envmon` 运行[差分对协同重布线](PAIR_ROUTING.md)。审计从实际交付文件重算长度差和等宽平行区，核对最大线宽时的间距、三个保存后工况、改铜与过孔预算以及两次 DRC。查看 `official.envmon` 与 `evidence/envmon-live/optimization.json` 中的 `pair_review`，同时披露局部估算和主地铜覆盖不足。

```powershell
$result = Get-Content tmp_out/rc-live/release-audit.json -Raw -Encoding UTF8 | ConvertFrom-Json
$result.errors
$result.official.case3
if ($result.ok -and $result.official.retry.delivery.signed_off -eq $true) {
    $result.official.retry.best_project
    $result.official.retry.best_sha256
}
```

若官方客户端不可用，已请求的官方检查会失败，离线结果独立保留。输出路径以各次 `optimization.json` 中的 `best_project` 为准。官方保存可能改变文件字节，两次签核分别记录实际哈希。

## 离线复核存档

保存整个审计输出目录，并把完成时打印的 `sha256` 另行保存在可信位置。复核命令以该值核对回执，再核对 `evidence/` 中的文件名和文件内容。可在移动整个目录后使用，不会启动求解器或桌面客户端。存档中原有的绝对路径仍指向生成时的机器。

```powershell
$digest = Read-Host "输入此前独立保存的回执 SHA-256"
python scripts/release_audit.py --out tmp_out/rc-live --check $digest
```

退出码 0 表示请求的检查通过，1 表示审计记录含失败项，2 表示参数错误、目录冲突或复核时摘要不符。回执摘要用于检测内容变化，无法证明签发者身份。审计覆盖指定样例，其他 PCB 仍须独立验证。
