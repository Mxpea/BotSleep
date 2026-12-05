# BotSleep 架构与实现状态

更新：2026-11-28（`main` 基线为 BotSleep v2 L0–L4 架构 @ `7feb2e2`；当前 `developer-tianya/competition-task-advancements` 分支在此基础上增量构建了非串行赛事调度 DAG 与 6 类成就动作插件，**暂未合入 `main`**，单 Bot 模拟赛部署详见 [COMPETITION_DEPLOY.md](COMPETITION_DEPLOY.md)）。旧版 v1 源码永久归档于 Git 标签 `archive/v1-final` @ `c6859dc`，对应总纲见 [REWRITE_V2_MASTERPLAN.md](REWRITE_V2_MASTERPLAN.md) 与 [REWRITE_V2_AGENT_PLAN.md](REWRITE_V2_AGENT_PLAN.md)，验证结果见 [TESTING.md](TESTING.md) 与 [LIVE9_90M_REPORT_20261126.md](LIVE9_90M_REPORT_20261126.md)。

## 1. 当前入口与运行模式（BotSleep v2）

`main.py` → `v2/kernel/config.py` 加载默认值、YAML、环境变量与命令行覆盖，初始化单向五层微内核并在 `v2/app.py` 中运行。根目录 `bot_sleep.py`（转发 `main.py`）与 `client.py`（转发 `v2.kernel.client`）保留兼容薄壳，不再复制实现；普通依赖为 `requirements.txt` 中的 `requests` 与 `PyYAML`。

旧版过程式代码与旧测试套件（原 `core/`、`agent/`、`skills/`、`debug/`、`probe_api.py`、`tests/`）已永久归档至 Git 标签 `archive/v1-final`（`c6859dc`），当前 `main` 工作区已彻底移除上述旧文件及临时 `legacy/` 目录；`v2/`、`scripts/` 与 `integrations/` 实现零旧模块依赖（由 `tests_v2/test_10_ops_and_cli.py` AST 守护）。

| 模式 | 控制器 / 规划器 | 完成与退出 |
|---|---|---|
| `sleep`（默认） | `BTRuntime` + `LocalRecoveryBranch`（夜间自动寻床入睡） | 夜间/雷暴就近寻床入睡与醒来；可 `#stop` 暂停，有超时 |
| `survival/starter` | `BTRuntime` + `DepsPlanner`（规则或 `OpenAIBrain`） | 核验开局采集/制作石器与基础工具链；受步骤/时间/死亡预算限制 |
| `survival/daily` | `BTRuntime` + 16 张 `skills_kb/*.md` + `TaskCatalogue`（886 配方） | 行为树反应式抢占 + `SerialModelWorker` 非阻塞异步规划 + `SemanticCompactor`（`<= 6.6KB`） |
| `survival/competition` | 同一 `BTRuntime` + `v2/tasks/competition/`（40+ 节点图谱、`advancement_actions` 6 插件、`CompetitionSupervisor`） | 45 无条件 + 54 条件 override 门禁；`PPM` + 连携 + 机会命中动态择优与超时止损；`--new-competition` 重置；只认服务端 `/advancements` 计分真值 |

开启模型规划需同时设置 `agent.mode: survival` 与 `llm.enabled: true`。`--check-config` 只校验配置，不连接服务器；`--keep-connected` / `mc_api.keep_session_on_exit` 控制退出时是否保持游戏连接。

在 `dev-ink-v2` 上，`--resume` 先同步服务端成就，再挂载仍有效的赛事任务；每个动作依赖本拍的世界与背包观察。命令行收到 SIGTERM 后在行为树拍间退出。已有待定写入时继续使用原事务冻结机制。

行为树选择器会在子分支花掉本拍写操作后结束调度。L2 的 `portable_stations` 在黑板与作用域检查点之间同步随身工作台和熔炉的坐标，掩体内放置的工作台带有来源记录，脱险后可以回收。赛事任务的掩体等待补偿累计上限为任务超时与 180 秒中的较小值。

冶炼任务按背包及已检查的熔炉输入计算缺口，缺燃料时维持同一采煤子任务。补足需求后，只给相邻富矿有限的额外采集拍数。水平矿道每移动六格可根据同高度附近露出的目标矿石调整方向，每次开挖仍需通过地板、岩浆和保护格检查。

返地表任务根据实际爬升过的最高位置追加开道步数，调用方指定的步数上限仍然有效。导航遇到服务端中断后立即交回行为树。地表徒手受伤时，撤离分支先检查背离威胁的直行路线，遇到障碍再检查其他方向。远程命中会触发对视野内远程敌人的重新评估。生命不高于 16 且饱食度不足 18 时，恢复分支会使用背包中的食物。

## 2. L0–L4 单向五层执行链（由 `test_00_layer_boundaries.py` AST 强制约束）

```mermaid
flowchart TD
    L4["L4 v2/planner/: DepsPlanner + HorizonSelector + BM25 skills_kb + SemanticCompactor + Async SerialModelWorker"]
    L3["L3 v2/tasks/ & v2/primitives/: 8 正交原语 + TaskCatalogue(886) + 无状态递归 Task (<=1 写/宏帧)"]
    L2["L2 v2/bt/: SyncBlackboard -> LoopWatchdog -> PrioritySelector(PendingGuard > HardSafety > LocalRecovery > ActiveGoal > AsyncReplan)"]
    L1["L1 v2/gateway/: VirtualWorldGateway(三源体素缓存) + BlockUnreachableTracker + Pathfinder3D + MultiHopNavigator + SurfaceSwim"]
    L0["L0 v2/kernel/: UnifiedWorldDB(WAL SQLite) + PendingTransactionJournal + InstanceLock + AsyncReadPool + ModelRequestGate"]
    L4 --> L3 --> L2 --> L1 --> L0
```

## 3. 核心模块职责与安全契约

| 层级与目录 | 核心职责与硬性不变量 |
|---|---|
| `v2/domain.py` | 纯共享常量、坐标/朝向变换、四朝向 `StructureSpec`、威胁半径与方块分类 |
| `v2/kernel/`（L0） | `config.py` 配置加载；`client.py` 拆分单线程写 Session 与 `threading.local()` 只读池；`storage.py` + `journal.py` 维护作用域 WAL 库、实例锁与写前 `pending_tx`（`unknown` 冻结不重放）；`model_gate.py` 保证跨进程模型请求串行并发=1 与 30s 传输恢复窗口 |
| `v2/gateway/`（L1） | `world_proxy.py` 融合 `find_blocks`、`get_block` 与站位推断并做 `y+0.85`/`y-0.01` 桶视线规划；`unreachable.py` 按 `(dim, pos, action)` 持久化 TTL 黑名单；`pathfinder_3d.py` 维护起点 3×3 预取、按需补读与 `avoid_block_breaking`；`multihop_navigator.py` 切片多跳、3D 微掘/搭柱/搭桥并经 `_precision_nudge` 桥接上游 `goNear()` `<= range + 0.5` 盲区 |
| `v2/bt/`（L2） | `SyncBlackboard` 每帧并发拉取状态/库存/实体/增量 `/events`；`Node.stop(bb)` 立法**纯内存零网络写**；`HardSafety` 含热危害避让与举盾进出半径迟滞；`LocalRecovery` 含饮食、浮水与树冠寻树干安全下树；`LoopWatchdog` 追踪 Bounding-Sphere 停滞并豁免 `smelt_waiting_furnace` 与有界 `nether_portal_waiting` |
| `v2/primitives/` & `v2/tasks/`（L3） | `Navigate / DigCollect / PlaceBuild / Craft / Container / Fluid / Combat / Utility` 八大单写原语与无状态递归任务；`EnterNetherTask` 实现保护区防门前挖坑、先水后岩浆浇筑 10 格模具、远距离取水点回退及有界进门等待；赛事分支补充 `v2/tasks/competition/graph.py`、`advancement_actions.py`（6 插件）与 `mob_gather.py` |
| `v2/planner/` & `skills_kb/`（L4） | `DEPS` 失败诊断、`HorizonSelector`、`CompetitionScheduler`（PPM + 连携 + 残局窗口 + 指数退避）、16 张 `skills_kb/*.md` 零依赖 BM25 召回、`SemanticCompactor`（`ProgressCard` + 最近 2 组工具事务 `<= 6.6KB`）及 `IntentCompiler` |
| `v2/app.py`、`v2/observability/`、`scripts/`、`integrations/` | `IslandReconIndex` 被动侦察与 `CompetitionSupervisor` 止损计分遥测、`FlightRecorder` 脱敏日志、`MonitorServer` 只读面板、`ChatDebugger`、`scripts/botctl.py` 运维检查、`scripts/debug_workbench.py` 复盘工作台、`scripts/multi_bot_runner.py` 多实例编排、与旧版解耦的 `integrations/ninjabrain/` |

赛事运行中，安全分支记录封盖的方块和维度，按角色位置、顶盖与伤害事件复核。仍需隐蔽时，恢复分支先处理进食和装备，再等待；停滞检测会识别这段等候。附近有可找回的高价值死亡掉落物时，运行时先尝试回收，随后返回已挂载的成就任务。长局规划会保留一个满足条件的主线候选；当地反复找不到线时，暂缓需要线的配方，看到蜘蛛或取得材料后恢复选择。

采矿任务使用网关记录的方块状态维护当前矿脉坐标。确认矿石已被挖走后，机器人在当前位置重新探矿。浅层找铁按距离和下行开掘成本选择矿脉，可沿有支撑的台阶接近下方十格以内、Y≥0 的铁矿。盲挖和找岩浆共用按假人、世界和维度保存的主方向。正面受阻时，只在探明能继续沿主方向开掘时短距侧移，最多横移两格。已探明的矿脉可以沿主方向斜向接近，邻近矿石可以短距采集。矿道路面缺一格时，机器人检查脚下支撑、缺口下方、两侧和对岸，确认干燥且有底或有对岸后才用脚手材料补路。原有火把能照到直通走廊时，折返沿用这段照明。地下准备铁傀儡时，规划器参考已有铁料和南瓜线索。服务端首次确认当前任务所需的前置能力后，监督器从该时刻开始计算下一阶段的任务时限。返回地表途中，长距离寻路失败后会优先使用附近已查明的干燥上行台阶。

挖矿前，网关检查切口上方最终留下的顶层。砂砾、沙子和钟乳石不能充当隔层。天然洞穴空气、连通的普通空气洞腔和观察到的头顶敌对生物都会阻止落镐。阶梯同时检查前方顶层和抬头时要挖的方块，地形数据缺失时保留岩层。

主方向和短距绕障进度由 `v2/tasks/tunnel_heading.py` 管理。当前进路和短距绕行均受阻，且探明至少一个替代方向时，行为树保留原任务并等待规划器的 `review_mining_heading` 回执。工具需要当前请求 ID 和明确方向。应用回执前再次核对维度、位置、目标和方块。模型缺席、选择保留方向、回执过期或地形改变时，原方向继续生效。

## 4. 协作开发与分支规范

- **主分支 (`main`)**：当前运行 **BotSleep v2**（L0–L4 架构）的稳定基准分支；拉取更新时 Git 自动清理旧版根目录并切至 `v2/`。
- **旧版与历史节点归档（Git 标签）**：原 v1 代码终态（`c6859dc`）永久保存于标签 `archive/v1-final`，其余已合入历史分支转存为 `archive/*` 与 `node/web-view-20261119` 标签，不再占用主分支列表或工作树。
- **扩展开发约定**：新建开发分支自 `main` 切出；外部 `mc-agent-api` 始终保持零源码改动。
- **存档与密钥安全**：Minecraft 运行世界（`world/`）物理隔绝在独立服务端；`config.yaml`、`.env`、`.venv/` 与 `logs/` 已配置 `.gitignore` 绝不入库，示例见 `config.example.yaml`。
