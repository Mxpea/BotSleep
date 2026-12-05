# BotSleep 9-Bot 降停滞专项监控测试报告 (`stuckfix_20261205_111822`)

- 生成时间：2026-12-05T12:21:08+08:00
- 运行分支：`exp/overnight-watchbot-10`（本次运行约 `61` 分钟后按用户指令手动收尾）
- 停滞率对比（vs 8h 基线均值 `75.88%` / Heatmap `76.40%`）：
  - 本轮全周期均停滞率：**`73.42%`**（Heatmap 总体 **`74.33%`**，较基线下降 **`2.46 pp`**）
  - 全员打齐热修复后的末段窗口（每 Bot 最近 25 帧）停滞率：**`18.98%`**（巡检 #4 实测低至 **`8.6%`**）
- 得分与死亡：平均分 **`27.22`**（中位 **`25`** / 最高 **`50`**）| 平均成就 **`4.78`** | 服务端总死亡 **`265`**（均值 **`29.44`**）

## 逐 Bot 明细

| Bot | 得分 | 成就数 | 服务端死亡 | 超时 | 全周期停滞率 | 主/备 LLM 调用 | LLM 异常 | 时长(分) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `SleepBot1` | **45** | 7 | 32 | 0 | 63.8% | 26/2 | 0 | 58.9 |
| `SleepBot2` | **40** | 6 | 27 | 1 | 74.08% | 18/2 | 0 | 58.8 |
| `SleepBot3` | **25** | 5 | 48 | 2 | 71.93% | 20/2 | 0 | 58.8 |
| `SleepBot4` | **25** | 5 | 29 | 2 | 52.81% | 28/3 | 0 | 58.8 |
| `SleepBot5` | **10** | 2 | 40 | 4 | 59.57% | 26/3 | 1 | 58.8 |
| `SleepBot6` | **15** | 3 | 49 | 0 | 84.23% | 14/1 | 0 | 58.7 |
| `SleepBot7` | **50** | 8 | 4 | 0 | 80.69% | 36/5 | 0 | 58.7 |
| `SleepBot8` | **35** | 7 | 2 | 0 | 76.51% | 19/3 | 0 | 58.6 |
| `SleepBot9` | **0** | 0 | 34 | 0 | 97.12% | 56/2 | 0 | 58.6 |

## 本轮代码修复时间线（`exp/overnight-watchbot-10`）

- **启动前 P0 降停滞补丁 (`10844e4`)**：打破 `unstuck_l4_exhausted` 原地无限清冷却、增加 `mine:all_directions_blocked` 地下自动返地表逃生、`safety_retreat_blocked` 连续 4 次无路后反击/豁免。
- **监控热修复 #1 (`ae4ce7d`)**：修复 `deps_planner.py` 中 `unstuck_l4_exhausted` / `mine:all_directions_blocked` 每拍延长冷却导致 `B7`/`B8`/`B1`/`B6`/`B9` 陷入无限 `llm_same_pos_cooldown` 的 Bug（`_awaiting_l4_or_mine_attempt` 守卫 + 冷却期触发 `PhysicalUnstuckBranch`）。
- **监控热修复 #2 (`897ec81`)**：修复 `hard_safety.py` 陆地 `safety_retreat` 在 `found_path=True` 但零位移（`moved < 0.35m`）且敌怪微抖时永不让出的 Bug（独立 `_land_retreat_pos_stalls` 计数 + 4 拍让出/反击），解决 `B5` 260+ 拍原地停滞。
- **运维脚本加固**：`sync_bot_remaining.py` 增补拍间无 `pending_tx` 等待窗口，避免热重启强杀截断在途写入。

## 服务端真实死亡原因分布

- `was slain by Zombie`：144 次
- `was shot by Skeleton`：41 次
- `was slain by Drowned`：22 次
- `was slain by Spider`：18 次
- `drowned`：16 次
- `was blown up by Creeper`：13 次
- `was slain by Enderman`：7 次
- `fell from a high place`：5 次
- `was slain by Zombie Villager`：4 次
- `discovered the floor was lava`：4 次

## 全周期 Top 10 停滞代码热点

| # | 分支 | 任务链 | 结果 | 失败归因 | Stuck/Ticks | 涉及 Bot |
|---:|---|---|---|---|---:|---|
| 1 | `AsyncLLMReplanNode` | `-` | `llm_same_pos_cooldown` | `mine:all_directions_blocked` | 4765/4774 | `bot_1,bot_4,bot_5,bot_6,bot_7,bot_8,bot_9` |
| 2 | `AsyncLLMReplanNode` | `-` | `llm_same_pos_cooldown` | `unstuck_l4_exhausted` | 970/970 | `bot_9` |
| 3 | `AsyncLLMReplanNode` | `-` | `llm_thinking_async` | `mine:all_directions_blocked` | 247/248 | `bot_1,bot_2,bot_3,bot_4,bot_5,bot_6,bot_7,bot_8,bot_9` |
| 4 | `LocalRecoveryBranch` | `AcquireItemTask(acquire:iron_pickaxex1)` | `waiting_in_shelter` | `navigate:path_not_found` | 181/181 | `bot_5` |
| 5 | `LocalRecoveryBranch` | `AcquireItemTask(acquire:diamond_bootsx1)` | `waiting_in_shelter` | `place:no_support` | 180/180 | `bot_2` |
| 6 | `LocalRecoveryBranch` | `AcquireItemTask(acquire:stone_pickaxex1)` | `waiting_in_shelter` | `-` | 163/163 | `bot_5,bot_9` |
| 7 | `ActiveGoalMount` | `AcquireItemTask(acquire:iron_ingotx1)>SmeltItemTask(smelt:iron_ingotx1)>AcquireItemTask(acquire:raw_ironx1)>MineResourceTask(mine:raw_ironx1)` | `nav:progressed:move_to` | `-` | 154/174 | `bot_2,bot_3,bot_4,bot_6,bot_7,bot_8` |
| 8 | `LocalRecoveryBranch` | `-` | `waiting_in_shelter` | `mine:all_directions_blocked` | 140/140 | `bot_1,bot_5,bot_6` |
| 9 | `LocalRecoveryBranch` | `ReturnToSurfaceTask(return_to_surface)` | `waiting_in_shelter` | `navigate:timeout` | 131/131 | `bot_2,bot_7` |
| 10 | `LocalRecoveryBranch` | `EnterNetherTask(enter_nether)` | `waiting_in_shelter` | `-` | 116/116 | `bot_3,bot_4` |
