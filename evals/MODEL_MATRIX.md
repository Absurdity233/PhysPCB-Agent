# PhysPCB-Bench 多厂商模型兼容性实测矩阵（`MODEL_MATRIX`）

> 生成时间：2026-12-12 12:46:09 ｜ 代码版本：`v0.8.0` ｜ 话题：`#嘉立创EDA AI生态热身赛`
> 所有厂商均使用**同一作品版本 + 同一组 `cases/` 基准测试工程**自动实测并留存脱敏 Trace（不含任何 API Key）。

| 厂商 / 模式 | 模型精确版本 | 通过案例 | 状态 | 总耗时 | 复现命令 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| Deterministic Physics Baseline | `physpcb-engine-v0.8.0` | **5 / 5** | ✅ 全通 | 33.992s | `physpcb eval --include-baseline --cases cases` |
| OpenAI | `gpt-6.2-sol` | **5 / 5** | ✅ 全通 | 568.503s | `physpcb eval --providers openai --cases cases` |
| Anthropic | `claude-sonnet-5-5` | **5 / 5** | ✅ 全通 | 296.25s | `physpcb eval --providers anthropic --cases cases` |
| Google Gemini | `gemini-3.8-flash` | **5 / 5** | ✅ 全通 | 1436.242s | `physpcb eval --providers gemini --cases cases` |
| DeepSeek | `deepseek-chat` | **5 / 5** | ✅ 全通 | 120.656s | `physpcb eval --providers deepseek --cases cases` |
| Alibaba Qwen | `qwen-plus` | **5 / 5** | ✅ 全通 | 341.008s | `physpcb eval --providers qwen --cases cases` |
| Zhipu GLM | `glm-4.7` | **5 / 5** | ✅ 全通 | 156.839s | `physpcb eval --providers glm --cases cases` |
| Moonshot Kimi | `kimi-k3` | **5 / 5** | ✅ 全通 | 656.191s | `physpcb eval --providers kimi --cases cases` |
| MiniMax | `MiniMax-M4-Highspeed` | **5 / 5** | ✅ 全通 | 236.094s | `physpcb eval --providers minimax --cases cases` |
| Volcengine Doubao | `doubao-seed-2-1-pro-260628` | **5 / 5** | ✅ 全通 | 283.902s | `physpcb eval --providers doubao --cases cases` |
| xAI Grok | `grok-4.7` | **5 / 5** | ✅ 全通 | 1773.057s | `physpcb eval --providers xai --cases cases` |
| Mistral | `mistral-large-latest` | — | ⬜ 待配置 Key 实测 | — | `export MISTRAL_API_KEY=<KEY> && physpcb eval --providers mistral` |
| Baidu Qianfan | `ernie-5.1` | — | ⬜ 待配置 Key 实测 | — | `export QIANFAN_API_KEY=<KEY> && physpcb eval --providers qianfan` |
| iFlytek Spark | `generalv3.5` | — | ⬜ 待配置 Key 实测 | — | `export SPARK_API_KEY=<KEY> && physpcb eval --providers spark` |
| Ollama Local | `qwen2.5-coder:7b` | — | ⬜ 待配置 Key 实测 | — | `export OLLAMA_API_KEY=<KEY> && physpcb eval --providers ollama` |

## 分案例实测明细

### Deterministic Physics Baseline (`physpcb-engine-v0.8.0`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 50.2 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 24.1 | 5 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 6.7 | 8 / 5 | 46 / 0 | 0.0000 mm |

### OpenAI (`gpt-6.2-sol`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 50.2 | 5 / 0 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.8 | 6 / 2 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 3 / 0 | 46 / 0 | 0.0000 mm |

### Anthropic (`claude-sonnet-5-5`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 43.1 | 7 / 0 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 35.5 | 6 / 2 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.5 | 3 / 0 | 46 / 0 | 0.0000 mm |

### Google Gemini (`gemini-3.8-flash`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 53.3 | 6 / 1 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.9 | 5 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 6.7 | 8 / 5 | 46 / 0 | 0.0000 mm |

### DeepSeek (`deepseek-chat`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 19.4 | 9 / 0 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `PARTIAL` | 296.8 → 40.9 | 10 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.1 | 8 / 1 | 46 / 0 | 0.0000 mm |

### Alibaba Qwen (`qwen-plus`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 20.1 | 10 / 1 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 4 / 1 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 33.5 | 7 / 2 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 10 / 7 | 46 / 0 | 0.0000 mm |

### Zhipu GLM (`glm-4.7`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 50.2 | 10 / 3 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.7 | 5 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 4 / 1 | 46 / 0 | 0.0000 mm |

### Moonshot Kimi (`kimi-k3`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 50.2 | 9 / 1 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.1 | 5 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 3 / 0 | 46 / 0 | 0.0000 mm |

### MiniMax (`MiniMax-M4-Highspeed`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 44.9 | 10 / 0 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.7 | 6 / 2 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 3 / 0 | 46 / 0 | 0.0000 mm |

### Volcengine Doubao (`doubao-seed-2-1-pro-260628`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 50.2 | 10 / 1 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.9 | 6 / 2 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 4 / 1 | 46 / 0 | 0.0000 mm |

### xAI Grok (`grok-4.7`)

| 案例 ID | 结论 | 状态 | 压降变化 (mV) | 轮次 / 回滚 | DFM / 阻抗剩余 | 锁区位移 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `case1_power_pour_neck` | ✅ PASS | `HEALED` | 296.8 → 37.7 | 10 / 1 | 0 / 0 | 0.0000 mm |
| `case2_highspeed_impedance_astar` | ✅ PASS | `HEALED` | 32.5 → 32.5 | 3 / 0 | 0 / 0 | 0.0000 mm |
| `case3_narrow_corridor_rollback` | ✅ PASS | `HEALED` | 296.8 → 39.7 | 5 / 1 | 0 / 0 | 0.0000 mm |
| `case4_infeasible_lock` | ✅ PASS | `REJECTED_INFEASIBLE` | 2123.6 → 2123.6 | 1 / 0 | 9 / 0 | 0.0000 mm |
| `case5_official_4layer_ai_board` | ✅ PASS | `PARTIAL` | 19.0 → 17.7 | 3 / 0 | 46 / 0 | 0.0000 mm |
