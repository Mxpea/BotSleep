# BotSleep 10-Bot 8小时过夜竞赛压测可视化报告 (`overnight_20261205_002924`)

- 生成时间：2026-12-05T08:35:24+08:00
- 对照组（9 Bot 无人工干预）：平均分 **83.89** / 中位 **65** / 最高 **180** | 平均成就 **9** | 平均死亡 **24.89** | 平均停滞率 **75.88%**
- 监控组（`WatchBot10`，独立分支 `exp/overnight-watchbot-10` + 夜间修复 1 次）：得分 **130**（较 9-Bot 均值 `+46.11`）| 成就 **11** | 死亡 **19** | 停滞率 **74.87%**

## 逐 Bot 明细

| Bot | 分组 | 得分 | 成就数 | 死亡 | 超时 | 停滞率 | 主/备 LLM 调用 | LLM 异常 | 时长(分) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `SleepBot1` | `baseline9` | **55** | 9 | 29 | 10 | 77.52% | 350/64 | 3 | 480.0 |
| `SleepBot2` | `baseline9` | **35** | 7 | 27 | 8 | 72.6% | 415/79 | 6 | 480.2 |
| `SleepBot3` | `baseline9` | **65** | 9 | 48 | 15 | 71.1% | 479/97 | 4 | 480.0 |
| `SleepBot4` | `baseline9` | **20** | 4 | 14 | 4 | 86.23% | 840/146 | 8 | 480.2 |
| `SleepBot5` | `baseline9` | **180** | 15 | 24 | 9 | 50.16% | 424/103 | 6 | 480.1 |
| `SleepBot6` | `baseline9` | **40** | 8 | 45 | 6 | 74.22% | 571/102 | 9 | 480.0 |
| `SleepBot7` | `baseline9` | **130** | 11 | 3 | 3 | 89.79% | 2230/256 | 6 | 480.0 |
| `SleepBot8` | `baseline9` | **105** | 8 | 2 | 3 | 87.88% | 1068/194 | 7 | 480.0 |
| `SleepBot9` | `baseline9` | **125** | 10 | 32 | 15 | 73.46% | 318/67 | 5 | 480.0 |
| `WatchBot10` | `watchbot` | **130** | 11 | 19 | 18 | 74.87% | 203/37 | 3 | 476.4 |

## 夜间持续监控热修复记录

- `2026-12-05T02:00:49+08:00` [`50620d4`] 原因：WatchBot10 deadlocked 1800+ ticks in safety_swim_retreat:silverfish under ceiling water → 修复：Track bot-displacement swim_retreat stall independently of mob jitter and yield/strike after 2 stalled ticks

## 服务端真实死亡原因分布（全员 10 Bot）

- `was slain by Zombie`：124 次
- `was shot by Skeleton`：39 次
- `was slain by Drowned`：21 次
- `was slain by Spider`：15 次
- `was blown up by Creeper`：11 次
- `drowned`：7 次
- `was slain by Enderman`：7 次
- `fell from a high place`：5 次
- `was slain by Zombie Villager`：3 次
- `drowned while trying to escape Drowned`：3 次

## 高频超时任务（全员 10 Bot）

- `minecraft:story/form_obsidian`：12 次
- `minecraft:husbandry/tactical_fishing`：12 次
- `minecraft:nether/charge_respawn_anchor`：11 次
- `minecraft:story/deflect_arrow`：8 次
- `minecraft:adventure/spyglass_at_ghast`：4 次
- `minecraft:adventure/crafters_crafting_crafters`：4 次
- `minecraft:story/lava_bucket`：3 次
- `minecraft:story/shiny_gear`：3 次
- `minecraft:story/enchant_item`：3 次
- `minecraft:adventure/ol_betsy`：3 次

## 关键发现与结论

1. **稳定性与双路 LLM 调度**：10 个 Bot 全员跑满 8 小时零进程崩溃退出（`rc=0`）；主/备双路 LLM 合计调用 `6898` / `1145` 次（备用路分流占比 `14.2%`），有效避免了 10-Bot 并发排队阻塞。
2. **监控热修复有效性**：`WatchBot10` 在运行至 1h26m 时于地下封顶积水遭遇 `silverfish` 触发 `safety_swim_retreat` 死锁（停滞 1,800+ 拍），在独立分支 `exp/overnight-watchbot-10`（`50620d4`）修复后立即脱离死锁并继续推进成就，最终得分 **130**（**11** 成就、**19** 死亡），显著优于 9-Bot 对照组均值（**83.89** 分 / **24.89** 死亡）。
3. **全员瓶颈与后续优化方向**：（a）下界与晚期任务（`form_obsidian`、`enter_the_nether`、`charge_respawn_anchor`）及 `tactical_fishing`/`deflect_arrow` 占用了大量超时预算；（b）服务端真实死亡共 `243` 次（其中 Zombie `124`、Skeleton `39`、Drowned `21` 占主体），夜间/洞穴近战防御与低血逃生仍可继续加强；（c）部分 Bot（如 `SleepBot7`/`SleepBot8`）出现高停滞率（`87%`+）与高频 LLM 轮询，需进一步收紧无效重规划冷却。
