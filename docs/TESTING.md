# 配置、客户端、生存、赛事与监控验证

## 2026-12-04 顶部矿洞与模型确认换向

基线为 `dev-ink-v2` 的 `45edcf8`。专用重置世界使用 Leaves 1.21.11、官方 mc-agent-api 1.3.27 和一个假人。

- 在 Y=16 的矿道上方生成带僵尸的洞腔。针对天然洞穴空气、普通空气、洞腔下方有砂砾三种布置，采矿原语都保留了最后一层石头，每次写操作为零。另在切口与洞腔之间保留实心石顶，假人挖掉了目标方块，石顶仍在。
- 用正常行为树挂载粗铁采集任务。假人先向东前进，在基岩墙前停住，等待审批的 tick 写操作为零。配置中的 `qwen3.6-35b-a3b` 明确批准南向后，假人在原任务下向南前进一格。
- 离线回归覆盖上坡和下坡开口、两格高的窄道上有怪物、缺失的方块读数、绕障、换维度和重启，以及无模型、过期回执、审批期间地形改变。找岩浆另测仅余反向时等待审批，以及直线下行到 Y=12 以下后发现深层岩浆。
- 使用 Python 3.14 运行完整的 `unittest discover -s tests_v2 -v`。468 项中 465 项通过，2 项断言失败，1 个测试模块导入失败。与基线相同的三项为深处上爬八格取铁、地下脱困后调度出井，以及缺少 `scripts.local_mc_ctl`。本次新增的 7 项回归全部通过。
- 实服验收范围为单假人受控场景。九人比赛环境中的死亡率、全程进度和进下界情况待后续测试。

## 2026-12-04 矿道折返、洞口避险与挖掘选镐

BotSleep 基线为 `dev-ink-v2` 的 `cd5c883`。本地服务端使用 Leaves 1.21.11 和官方 `mc-agent-api` 1.3.27（`04f6137`），运行目录的 `src` 与官方检出一致。

- **原始九人测试**。在 `local_9b_14400s_20261203_191135` 每 20 tick 一次的位置采样中，Bot 1 在制作铁靴期间、Bot 4 在 `enter_nether` 期间、Bot 9 在制作钻石靴期间，都出现了两个相反方向之间夹着一次侧向移动的记录。Bot 4 的三个采样区间为 1720–1740（+X）、1800–1820（−Z）、1860–1880（−X）。采样无法区分中间每一步是在开掘还是在旧路上走动。服务端记录了 Bot 8 被骷髅射杀、随后被僵尸击杀，死亡消息没有洞穴几何信息。
- **镜像绕障**。在独立重置世界的 Y=−20 搭建两段实心岩层，正面放置宽三格的基岩障碍，分别封住左侧和右侧。采矿任务每次开掘并移动到下一格。两次都向可通行的一侧横移两格，随后沿初始方向前进两格。离线另测重新挂载后遇到封路、以及身后有明确矿脉时的行为。
- **遇敌退路**。实服在干燥大洞旁布置一条有顶窄巷，并在相反方向生成关闭 AI 的苦力怕。使用正常行为树 tick 检查移动终点，假人沿窄巷退了两格。封住窄巷后连续三个 tick 保持原位，未发出移动请求。在 Y=70 且直退将穿过石顶宽洞的地表场景中，假人侧向退了约八格。离线用例另测中间一步是岩浆、水或深坑。
- **选镐**。给同一个假人石、铁、钻石镐，记录 BotSleep 发给 `/dig` 的 `tool` 和官方服务端回执中的 `tool`。在同一坐标更换方块并使缓存失效，石头、深板岩、凝灰岩砖、深层铁矿均使用石镐，深层钻石矿使用铁镐，黑曜石使用钻石镐。两次矿石采集的回执分别确认获得 1 个粗铁和 1 颗钻石。官方 `dig-tool.test.js` 和 `get-section.test.js` 共 8 项通过。
- **全量离线结果**。运行 `python -B -m unittest discover -s tests_v2 -v`，本次 461 项中 458 项通过，2 项断言失败，1 个测试模块导入报错。独立检出基线的 456 项中有相同的 2 项断言失败（向上追踪铁矿、地下脱困后挂载出井任务）和相同的导入错误（缺少 `scripts.local_mc_ctl`）。基线另有 3 项空手脱困测试因 `tool` 参数报错，本次已通过。新增的 5 项回归全部通过。
- **复核范围**。离线回归覆盖真实 HTTP 客户端和虚拟世界。上述实服场景使用单个假人和预置地形，原九人四小时赛局仅用于定位问题。

## 暂存待解决上游问题（已于 2026-12-03 跟进解决）

- **挖掘普通石头/深板岩优先使用石镐保留铁镐（上游 `mc-agent-api` `703cf97` 已支持）**：
  - 现象：在本地 9-Bot 56 分钟实测（[`logs/local_9b_14400s_20261202_180213`](../logs/local_9b_14400s_20261202_180213)）中，服务端 `BLOCK_BREAK` 统计显示普通石头 `2,675/6,117` 格（44%）及深板岩 `680/788` 格（86%）消耗了 `iron_pickaxe`（累计 `3,355` 格，约浪费 13.4 把铁镐耐久）。
  - 根因：上游 [`mc-agent-api/src/session.js`](../../mc-agent-api/src/session.js) 原 `/dig` 端点会无条件调用最快工具选择并覆写主手；上游已于 `703cf97` 新增显式 `tool` 参数（`auto`/`hand`/物品名），并于 `19d9478` 新增 `/get_section` 16x16x16 区块段查询端点。
  - 状态：**已完成适配**：`BotSleep` 通过 `v2/domain.py` `select_dig_tool_for_block` 在所有岩石挖掘路径显式指定 `stone_pickaxe` 挖石头/深板岩/铁/铜/煤/青金石、保留 `iron_pickaxe` 挖金/钻石/红石/绿宝石、使用 `diamond_pickaxe` 挖黑曜石；并通过 `VirtualWorldGateway.get_section_blocks` / `section_block_name` / `has_cave_below_column` 接入 `/get_section` 增强地下 `cave_air` 洞穴判定。

## dev-ink-v2 分支评审回归（2026-11-29）

专用回归在 `tests_v2/test_35_branch_review.py`。虚拟世界、隔离的 SQLite 和期望的写请求共同验证以下行为。

- 地面撤退遇到不可达边后换目标。矿道绕路用距格心 0.35 格的容差，失败后尝试别的方向。长矿道拾遗只沿已连通的历史踏步移动。
- 行为树分支已发出一次写操作时，本拍结束。煤矿、出井和已拒绝的进食各有回归。畸形写回执的用例见 `test_30_hotfix_safety_and_transient_retry.py`，模拟世界实际挖掉方块后，事务会冻结等待核验。
- 冷缓存探路在首批 24 格后检查血量，此后每批至多 96 个不同坐标。测试分别覆盖空血量、掉血、位移和限时只读失败。
- 单个赛事任务累计最多获得 180 秒掩体等待补偿。采集过的能力与物资分别去重。调度能识别床经羊毛依赖线的路径，并可跳过因世界条件而无法执行的冷却任务。
- 工具合成、掩体撤离和进程重启后均可找回登记的工作台。另有铁镐损坏、熔炉远距离重入、跨维度矿路存档、近战目标冷却、干燥岸边和七根原木配额的用例。

本轮在 macOS 本地虚拟环境（Python 3.14.7）运行 `python -B -m unittest discover -s tests_v2 -v`，329 项全部通过，0 跳过，用时 174.447 秒。山地出井、实服装桶和维度切换需另外核对实服的坐标、背包和维度记录。

随后补测白天地表生命 4、饱食度 16 的工具制作者。模拟角色会走向同层 25 格外已看见的鸡；路上出现僵尸或入夜后均不作这段远行。含此用例的全量回归共 330 项通过。

上行回归覆盖 Y=42、旧井口高三十七格且在五十六格外的矿道。井口方向前两级台阶连续下降时，先走身边真正上行的台阶，再评估出口。

矿道取水回归使用十一格外的水源。机器人先验证整段平巷的地面、脚部和头部空间，再走到看得见水源的干燥岸边取水。另一条巷道中间有熔岩缺口，跳过这条取水路径。

采单块粗铁的回归从 Y=40 开始，石镐矿工会朝九格外、Y=37 的已探明矿石开巷，取得粗铁后即可回到冶炼任务。

无盾矿工不再绕回刚发生死亡的旧井口。回归中的死亡地点距井口四格，角色从三十格外就地开掘。正常井口复用和进入山体后的下层矿道仍分别有回归覆盖。

远距离回收回归在九十格外的矿层放置掉落物。附近旧井口离掉落物超过三十二格时，角色先沿地表按最多十二格的路段靠近。另一个用例覆盖有效井口和其下方的已知台阶。

淹水矿道回归使用 Y=46、生命 3.33、氧气 11 的矿工。上方仍在水中，一侧干燥有地面，另一侧空气下方是熔岩。核对角色用一次短游动抵达可呼吸的位置。

井下持钻石镐采集黑曜石的回归在角色附近设置两块黑曜石。角色优先检查本层可开采的方块，保留背后有熔岩的一块，实际收取另一块。

矿脉选择回归在 Y=2 放置背后有水的深层铁矿，并在 Y=-2 设置另一处干燥矿脉。角色将紧邻水的矿石保留为挡水墙，沿有支撑的台阶取得另一处粗铁。

传送门准备回归使用三颗余钻、空桶、便携工作台和足够制作镐柄的白桦木材。井下缺少可用铁镐时，角色实际消耗三颗钻石做出钻石镐。日常和赛事的下界装备检查均接受铁级以上的镐。

实服在 Y=0 发现钻石矿脉时，剩余约四十点耐久的铁镐足以开出短巷。对应回归覆盖六格外的钻石，核对角色在现有铁镐可用时先取矿，并逐拍检查写操作数。

采钻途中，角色从 Y=6 探测到侧方十二格、Y=-2 的钻石矿。用例要求沿有支撑的台阶转向矿脉，在附近水平开采并实际收到钻石。起点脚下方块完整，整个采集过程每拍最多执行一次写操作。

采钻补给回归复现角色在 Y=20 做出新铁镐后的背包，包含工作台、备用石镐、四根原木、木棍和煤。有顶井道中，这套物资允许继续下挖。铁镐耐久按到达前八层深板岩并留出 24 次挖掘估算，途中持续复核。

地下封顶避难处有完整岩壁、石镐、圆石、木棍和工作台时，角色在脚边凿出单格凹槽，在原地制作石剑，并收回自己放置的工作台。用例在东侧岩壁背后放置熔岩，验证东壁与头顶封口全程完整。薄壁避难处仍可在手持栏制作工作台。

模拟服务端首次读取方块时返回不可解析的 JSON。正常启动的生存流程会记录读取错误并在下一拍恢复。另一次模拟挖掘已在服务端执行，但响应无法解析，客户端将该写操作标为结果未知，回归核对服务端只收到一次挖掘。

山地矿井的回归从有岩层顶盖的 Y=69 通道开始。已知井口在 Y=79，下方巷道连到 Y=48。采铁时会直接沿下层井道前进；另一个用例验证从地表到达时仍先走到井口。

夜间封顶避难的矿工生命为 3.33，饥饿值为 14，携带七根白桦原木、石料和木棍，手边没有武器或工作台。四拍后背包多一张工作台，只耗一根原木，角色和头顶封口均保持原位。

受伤的矿工带七根白桦原木和四根木棍，同层十格外有骷髅，已有工作台距离十三格。回归验证角色在原地用一根原木制作工作台和石斧，未发出远距离移动请求。

熔岩桶回归从 Y=21 的封闭矿道开始，熔岩源在 Y=-26。角色带空桶和石镐，沿避开池顶的台阶下降，直至成功装桶。每拍最多执行一次写操作。采矿时凿开新的岩面计为实际进展，相同位置的重复动作仍受脱困检测约束。一次脱困移动失败且需要重新规划时，下一条移动会留到下一拍。

附魔任务从矿道带着六个青金石返回地表寻找甘蔗。测试覆盖了向上开挖并攀升超过原先三十拍的动作上限。准备材料时，角色每向地表多接近四格就能继续原任务。

采青金石的角色带着石镐和两块粗铁。模拟矿道旁有两块铁矿石，回归验证角色只多采一块，凑齐铁镐所需的三份材料后继续原任务。

井下制作熔炉的用例使用自带工作台和 107 块圆石，另一张工作台位于脚下八格的岩层内。角色就地摆台做出熔炉，已有的地下工作台保持原位。

赛事计时回归记录当前采矿任务实际走到的高度。对同一矿物连续创造十六次新低点，可为该赛事任务取得一次新的执行时段。一次大幅下落只计一个新低点，在原有台阶来回移动也不会重复计数。比赛总时限继续按原设置运行。

清晨伐木时，生命 15.33、饥饿 17 的角色发现两只猪。较近的一只高出十一格；另一只相距三十一格且同层。回归验证角色在继续下井备料前，向同层目标移动并实际发出捕猎动作。

空背包遭到箭击的用例在侧面两格设置一棵白桦。机器人走到树干背后，并在落脚点计算射手视线，确认树干挡住射线。搭临时掩体时，原木也可补足一个缺少的方块。

地表补木回归使用石镐、四根原木和十根白桦原木的采集任务。十七格外有僵尸，角色从已有木料做出工作台和木斧，随后才动手砍目标树。

出生点低洼地形的回归复现空手、9 点生命、僵尸近身、背后连续两级可通行石阶的情况。角色先核对石阶上方的跳跃空间，在服务端请求中给出目标高度和小于一格的到达半径。

无遮挡地表的骷髅射击回归使用三块白桦木板和 11.5 点生命。人物收到箭伤后，每拍放一块木板。两拍后用世界方块验证射手与角色之间的视线已被挡住。

三维寻路在读取地形期间还会核对角色位置。同一维度内复活、生命从 8 升至 15、位置变化二十格的用例会中断旧路线，零次移动写入。

地表采线用例使用一根白桦原木、两块木板和四根木棍。身边没有工作台和石料时，角色能先制作工作台和木剑，再用两秒的实体追踪攻击同层可见的蜘蛛。

井口补给用例复现白天生命 16.33、饥饿 17、准备挖青金石的矿工。未带食物且身边有鸡时，先获得食物。有可食用物品时会吃到饥饿值 18 以上，具备自然回血条件。

矿井避险回归从 Y=49 开始，前方十格有苦力怕，后方是角色自己走过的上行台阶。原逻辑把这段斜坡判为死路并开挖脚下石块。修复后的首次写操作是沿验证过的足下、头顶和起跳空间向后上楼。

洞穴远程战斗回归复现 Y=-6、附近有骷髅、背盾无弓的状态。调度和直接选取任务都会暂缓狙击。已有弓、已有三根线或回到地表，均可再次候选。另一个用例从采集线进入，在洞内看见蜘蛛时用随身工作台、圆石和木棍先做石剑，再接近目标。

盾牌回归覆盖同一探测范围内两只骷髅。隔在另一间石洞里的射手无法向角色射箭。出现视线通畅的第二只时，角色会举盾。

粗铁拾取回归有两个真实距离不同的掉落坐标。走近至少 0.6 格后，近处目标仍有六次连续尝试机会；原地连续六次或对同一实体累计十四次之后才切换。已有的两次地下寻路失败也会让高处角色暂缓追逐深坑里的掉落物，角色下到同层仍可再次尝试。

铁矿采集的两项回归分别复现五格外隔着岩壁的矿脉，以及下方至少四格为空的悬矿。第一项从采集根任务进入，沿已开工的矿道挖掉相邻岩石并实际取到粗铁。第二项令垫块失败，断言矿石保留、重复失败后暂时避开该目标；可成功垫块的原有用例也同时验证。

凌晨井口的受伤回归使用生命 5.5、手中只有泥土、在 1.5 格内被同一只僵尸打中的角色。角色先击退一次，下一拍再受击会移动撤离。远处骷髅和已挖开的避难坑继续走原有避险流程。

Y=52 的夜间采钻回归复现场上刚做好铁镐、带一把石镐、六根白桦原木和两块木板的状态。井下有顶且已带够二十四块可用木板时，角色直接继续开采。地表备料和缺少备用工具的原有回归同时保留。

地下装备回收的回归覆盖复活位置几乎正对掉落地点、已知井口在侧面十八格的情况。角色先走井口，再沿矿工实际走过的连通台阶下行。当附近目标主要在竖直方向较远时，发给服务端的移动请求保留目标高度。

白天找床的回归使用石剑和两根线。地表角色先寻找羊，搜索耗尽后，同一区域三分钟内再次挂载会转向收集线。观察到一只新羊会立即恢复取羊毛。

远程寻路的回归在第一批地形读取期间让角色受伤。寻路按每批最多二十四格读取，在较慢的查询中重新检查生命。受伤会交回行为树处理，本拍没有移动，目标也不会被标为不可达。

洞穴取水的武器回归使用空桶、工作台、木棍、圆石和十四格外的一只蜘蛛。角色在出发前利用已有材料做出石剑，每拍至多执行一个写操作，空桶保留在背包。

安山岩回归重现粗铁落在垫好的圆石上、头顶仍有两层安山岩的地形。带镐拾取时会逐块打开相邻的下行通道。禁挖安山岩时，寻路结果仍为空。

地下取水回归使用空桶、低矮的石顶和两格外的水源。现有站位具备视线和交互距离时，角色原地装满水桶。远处封闭水穴继续触发返回地表，沿途最多检查最近三个四格内水源。

任务计时回归模拟已有服务器铁镐成就、复活以后重新制作铁镐的采钻角色。背包首次重新满足当前目标的前置条件时，采钻阶段获得完整的执行时间。同一目标再次丢掉和拿回这把镐，计时不会重复延长。整场赛事起点保持一致。

矿井掉落物回归复现角色在 Y=13、目标在 Y=10，中间隔着一层石板的地形。三维寻路可打开相邻石块，从已经探明的干燥落脚处下去。相同石板旁边存在熔岩时，回归要求拒绝该路线。

另一项回归覆盖铁矿石下方连续两格为空气的情况。角色用背包的圆石在矿石下垫一格，下一拍才挖矿。断言分别检查垫块、仍然存在的铁矿以及最终背包里的粗铁。

采钻准备回归使用六根白桦原木、三块木板、石镐和白天地表的白桦树。角色在下井制作第一把铁镐前，顺路补足折合四十块木板的储备，覆盖深挖所需的三十二块以及制作工作台和镐柄的消耗。此项额外采集最多占用十六个动作周期。

井下准备回归覆盖 Y=10、已携带工作台、备用石镐、燃料和四根原木的矿工。现有设备计入准备状态，木材余量按十六块木板检查。铁镐按每级阶梯三点耐久核算剩余下降距离，再预留十二点。未带齐设备的角色仍使用完整补给要求。

夜间井口回归使用生命 12.6、饥饿 10 的角色。两只同高度敌怪从九至十一格外接近时，角色能在接触前挖坑封顶。同样两只敌怪被石墙挡住时，角色继续原任务。

工具回收回归在两格外放置木镐、十七格外放置任务所需的铁镐。角色先靠近铁镐，背包确认取得后才完成任务。每个掉落实体最多尝试六次，超过后继续原配方。

复活后的工具重建回归使用生命 3.33、饥饿 17、空背包的角色。白天有近处的猪时，先取食恢复；一次尝试受八个动作周期限制。

工具补给回归覆盖铁镐剩 23 点耐久、另有两把石镐和工作台的地下状态。重新挂载采钻任务后，机器人用现有石镐筹集替换铁镐的材料，继续已开始的采矿路线。


`test_hungry_miner_searches_a_small_daylight_pasture_before_descending` 复现角色白天来到地表，饥饿值 11、无口粮且身旁没有动物时的补给决策。矿工会在日落前尝试至多两个十二格搜索点，看到可达高度内的猎物便转向获取食物。已搜索的附近区域在三分钟内共享这次尝试。


`test_wood_gather_uses_actual_shaft_height_under_a_hill` 复现矿井口在 Y=77、角色在 Y=59 且仍处于实心岩层下的场景。补木任务会沿矿道继续上升到附近已记录的矿井口；遇到开阔天空可以提前结束上行。


`test_failed_surface_relay_uses_existing_uphill_treads` 模拟长距离寻路找不到出口，但身边有四级干燥、连通的上行台阶。机器人只尝试一次远距离寻路，随后沿现成楼梯连续上升四格，每拍至多一个写操作。楼梯尽头是实体岩壁时，有镐的角色会朝出口方向安全开凿下一级台阶。


`test_confirmed_prerequisite_grants_time_for_the_next_part_of_the_goal` 验证采钻途中首次取得服务器确认的铁镐成就后，采钻任务有完整的后续执行时间。无关成就、重复轮询均不会重置这段时间，比赛总时长继续照常累计。


`test_new_smelt_order_keeps_mining_after_checking_empty_owned_furnace` 模拟在矿道内换目标：此前刚看过的自有空炉在十二格外，缺少原料时继续采矿。再次向炉中投入原料后，立即清除空炉记录。


`test_blocked_primary_heading_uses_second_forward_axis` 在首选方向放置黑曜石，验证矿工会从另一条接近矿脉的轴线开掘。矿脉刷新用例还覆盖从 Y=7 选择附近的 Y=0 铁矿，比较远处同层矿石与附近低层矿石的行进成本。


地下库存只有一个铁锭时，`test_golem_waits_for_a_pumpkin_or_iron_stock_underground` 检查规划器是否保留铁料。持有雕刻南瓜或凑齐四块铁块后，召唤铁傀儡重新进入候选。


`test_level_miner_fills_dry_gap_before_stepping` 复现矿道横向路面缺一格的现场，检查填实路面前角色留在支撑点，并覆盖下方有熔岩时跳过填补。照明回归另检查折返回旧矿道时可以利用直通走廊内的火把，节省工具手柄和熔炉用煤。


铁矿回归 `test_depleted_vein_refreshes_from_current_depth` 模拟在 Y=7 开采最后一块已探明铁矿。网关确认方块已变为空气时，原地重新探测，沿受保护的阶梯转向 Y=1 的候选矿脉。此浅层找铁策略只选择当前高度往下十格内且 Y≥0 的矿脉。


> 新机 8 小时单 Bot + 仅主 API 部署指引与阶段成果总览见 [COMPETITION_DEPLOY.md](COMPETITION_DEPLOY.md)。历史基准、过夜报告与 Token 账单见 [OVERNIGHT_TEST_REPORT_20261126.md](OVERNIGHT_TEST_REPORT_20261126.md)、[API_AND_TOKEN_REPORT_20261126.md](API_AND_TOKEN_REPORT_20261126.md) 与 [LIVE9_90M_REPORT_20261126.md](LIVE9_90M_REPORT_20261126.md)。

## 单 Bot 铁器实服续跑（2026-11-29，dev-ink-v2）

基于 `main` 的 `c79b64d`，macOS 单角色赛事世界沿用此前的 10 分。第一次暂停前，服务端确认 `smelt_iron`，得分升至 15。恢复后，机器人返回已登记的熔炉，沿同高度煤脉取煤，回炉炼铁并制作铁靴，服务端确认 `obtain_armor`，得分升至 20。铁靴后的任务为制作铁镐。

标准库离线回归共 217 项，全部通过（112.673 秒）。新增用例覆盖同一任务采够缺口即返回熔炉、熄火时沿用炉内原料并按木板燃烧时长补燃料、按距离限制矿脉扫描、已在寻路容差内时零读，以及续跑恢复任务和拍间停止。分数以实服 `/advancements` 为准。

铁镐制作途中缺木棍，两把镐在从地下返回时耗尽，角色死亡并在地表重生。现场记录到一次约 20 秒的导航。另一次箭矢命中时，视野内有一只距角色约 24 格的骷髅。调整受伤后撤离、进食和取羊毛后，角色实际拿到两块白色羊毛和四块羊肉。它随后采集桦木，在 00:34:44 获得服务端确认的 `plant_seed`，累计 25 分。受伤后撤离、导航中断、饱食度、羊毛与深井爬升回归在内的 222 项测试全部通过（116.706 秒）。

地下燃料回归从 1 个橡木原木、3 块粗铁和 1 把石镐起步。模拟服务端记录到熔炉收到两块木板，背包得到三个铁锭，并保有制作铁镐所需的木棍。低耐久回归同时检查了更换铁镐后的工作台回收。包含这两项的 223 项离线测试全部通过（117.420 秒）。

00:50 前角色带备用石镐挖到 Y=16，取得三块粗铁，随后死于服务端记录的爆炸伤害。后续另一段实服采样记录到苦力怕接近至 3.3 格。夜间另一次死亡前，采矿任务拆除了角色自己放置的藏身处顶盖。针对这些现场条件的 229 项离线回归全部通过（120.022 秒），覆盖保留燃料制作照明、下矿前在附近获取食物、优先拾取有价值的死亡掉落物、提前避开苦力怕、在掩体中进食和等待，以及顶盖消失后重新判断危险。制作铁镐和回收地下掉落物仍待赛事服成就与背包确认。

01:15 后出生点反复出现摔落和近身伤害。实服事件中，上一条生命的死亡与下一条生命的受伤会在同一页返回。观察节点现按事件顺序判断，最近一次死亡后的受伤能唤醒安全分支。主动近战只追逐同一高度附近的目标，每次追逐限两秒；受重创且生命偏低时优先沿已检查的干燥路线脱离。230 项离线测试全部通过（120.384 秒）。重连后的前四次死亡仍有记录，此后角色离开出生点，背包里重新出现石剑和石镐。

实服角色在低生命时封盖并连续等待数分钟。模拟计时回归跨过一次完整的 340 秒隐蔽间隔，确认成就计时扣除连续两次采样都处于掩体内的等待时段。角色恢复行动后，闲置超时重新生效。整场赛事的总时限继续按实际运行时间计算。230 项全量测试通过（120.477 秒）。

01:30:41，计时器给钻石装备成就设置了 600 秒冷却；6 秒后模型再次指定相同任务，旧执行入口仍接受了它。赛事管理器现于选择入口和恢复检查点时执行冷却判断。空闲时收到过期的模型选择，规划器改选实际可用的任务。230 项回归通过（120.522 秒）。

01:39，从 Y=16 的矿道扫描到多块位于 Y=7 的铁矿石。原来定向开掘只考虑脚下一格至头顶两格。现在优先同层矿脉，另可沿已有的安全阶梯逻辑接近名义采矿层以下十格内的浅层铁脉。模拟地图在 Y=7 放置一块铁矿石，角色从 Y=16 自行采到粗铁，起点正下方的原石保留。231 项测试通过（121.435 秒）。

01:47，动作请求连续成功，但角色在 Y=14 的五个相邻方块间往返。矿道现缓存定向扫描的矿石坐标，每步按实际位置调整方向。回走已开掘的格子时要求缩短与目标的距离。新增模拟用例从已经走过的六格通道出发，验证角色前往矿脉并取得粗铁。232 项全量测试通过（122.597 秒）。

同一实服矿区的两次采集在 Y=16 和 Y=13 报告所有相邻方向受阻。矿工现可沿最近实际走过的台阶返回岔口换方向；每条替代路线最多八步。模拟封闭工作面用例验证角色绕过受保护的黑曜石得到粗铁。找线时，角色也会检查本层蜘蛛、蛛网和近期同维度目击，地下缺少这些线索时结束搜索。234 项全量测试通过（123.148 秒）。

02:03，恢复分支把盾牌装备到副手后，反弹箭任务又开始收集制作第二面盾牌的铁。现在用副手和背包共同判断盾牌可用性，并筛掉与角色高差过大的射手。模拟用例从空背包、已有副手盾牌开始，直接举盾；235 项全量回归通过（123.116 秒）。实服后续状态采样确认副手持盾。

实服跟踪显示，在有石剑、弩和铁傀儡配料准备子任务时，三类任务曾触发固定动作次数上限。现在按实际新增的所需材料、向采矿层下降的进尺刷新局部限额；在同一深度空转仍会触发超时。另一用例复现从岔口立即返回受阻位置的问题，验证矿工会从新的工作面继续开掘。236 项全量测试通过（124.709 秒）。

Y=13 的实服矿道有一排向矿脉开掘时缺少脚下支撑的工作面。02:14，角色在连续多个位置受阻后选中了另一处矿脉，随后下至 Y=8。调度会暂存三分钟的局部避让记录，新的采矿子任务可沿用。模拟覆盖相邻同脉矿石一起避让、改选低处第二条矿脉，以及单个工作面受阻时继续寻找岔口。237 项回归通过（125.238 秒）。

## BotSleep v2 非串行赛事任务调度与 3 轮 9-Bot 实服对照（2026-11-28，`developer-tianya/competition-task-advancements`）

- **源码基线与环境**：`developer-tianya/competition-task-advancements`（最新代码 `150d2de`，基于 `main` @ `7feb2e2`，**尚未合入 `main`**），Windows 11 / `.venv` Python 3.13，Leaves `1.21.11`（`difficulty=easy`、每轮重置世界），原版零修改 `mc-agent-api` `1.3.19` + `BotSleepDebug v1.0.0`。
- **离线验证（`150d2de`，不连接真实服务器）**：
  - `.\.venv\Scripts\python.exe -B -m unittest discover -s tests_v2 -v`：**`184 / 184` 全部通过**（`111.386s`，`0` 跳过、`0` 失败、`0` 错误），覆盖 L0–L4 AST 层边界、886 配方无状态任务、40+ 节点赛事 DAG 调度器、6 类 `advancement_actions` 行为插件、`GatherMobDropTask` 与悬崖防护。
- **3 轮 9-Bot 实服赛事对照（服务端 `/advancements` 45 项无条件成就为唯一计分真值）**：
  - **`Comp1`（`v2_live9_comp1_120m`，120 分钟 @ `0f54f29`）**：全员 `9/9 rc=0`；均分 **`25.0`**，最高 **`35`**（3 名 `>=30`）；`smelt_iron` `3/9`、`iron_tools` `0/9`、`plant_seed` `8/9`、`kill_a_mob` `8/9`、`obtain_armor` `2/9`、`fishy_business` `1/9`、`shoot_arrow` `1/9`、`sleep_in_bed` `1/9`、`breed_an_animal` `1/9`；总死亡 `84`、stuck `56.03%`。定位到 `NEEDS_AI` 未及时退避与接近床卡死（`654` ticks）。
  - **`Comp2`（`v2_live9_comp2_120m`，120 分钟 @ `35b845b`）**：全员 `9/9 rc=0`；均分 `18.89`，最高 `30`；总死亡降至 **`59`（`-29.8%`）**、床锁死清零、`smelt_iron` `3/9`、`iron_tools` `2/9`；暴露地下断镐无限重规划（`1,036` 次 / `19,155` ticks）与主世界误选 `spyglass_at_ghast`（`6,908` ticks）。
  - **`Comp3`（`v2_live9_comp3_60m`，60 分钟 @ `150d2de`）**：全员 `9/9 rc=0`；**半程时长下均分升至 `26.11`（三轮最高）**，最高 `35`（`4` 名达到 `30–35`）；**`smelt_iron` `8/9`（88.9%）**、**`iron_tools` `4/9`（44.4%）**、`plant_seed` `8/9`、`kill_a_mob` `8/9`、`breed_an_animal` `1/9`；`llm_same_pos_cooldown | unstuck_l4_exhausted` 卡死拍数 **`19,155 → 91`（`-99.5%`）**，`UNDERGROUND_NO_PICK_LOCK` **`1,036 → 4`**（8/9 机器人为 0），`bare_hand_rock` **`108 → 6`（`-94.4%`）**，主世界误选下界任务清零。
- **尚未实服完成项（严禁混同已通过）**：
  - 尚未在真实服务器跑过完整 **8 小时（28800s）单 Bot 连续无干预长跑**；
  - 60–120 分钟实服轮次尚无 Bot 进入下界或末地取得维度后续成就；
  - `sleep_in_bed` 4 线合成羊毛兜底与 `breed_an_animal` 猪/胡萝卜补充路线尚未补全。

## BotSleep v2 地下结构修复 + 9-Bot 90 分钟双 API 压测 + 代码覆盖（2026-11-26）

- **离线覆盖率 (`5e9a9cf`, `scratch/measure_v2_coverage.py`)**：`78 / 78` 单元测试 OK（`0` fail/err/skip，追踪下 `109.343s`，常规 `.\.venv\Scripts\python.exe -B -m unittest discover -s tests_v2 -v` `34.292s`）；`v2/` 全量 63 个文件共 `6,690 / 8,279` 可执行行被命中，**行覆盖率 `80.81%`**（`domain.py` `95.08%`、`observability` `85.52%`、`planner` `84.35%`、`bt` `83.54%`、`gateway` `83.03%`、`tasks` `81.16%`、`kernel` `79.19%`、`primitives` `77.11%`、`app.py` `57.93%`）。
- **单 Bot 15 分钟 R4 验证 (`single_r4_15m`, `SleepBot1`)**：单主路 API（`qwen3.6-35b-a3b`）实测 `907.15s` / `560 ticks`，`rc=0`，获得 `[Stone Age]` 与 `[Getting an Upgrade]`，`7` 次 `LLM_HTTP`（`8,908` tokens，`0` 错误，`0` 溢出）；`11` 次 `not_ready` 全数经软进展消化。
- **9-Bot 90 分钟双 API 压测 (`v2_live9_90m`, `SleepBot1..SleepBot9`)**：全新存档、单端口 `mc-agent-api :18900`，**9/9 全员 `rc=0` 正常退出**（最长 `5407.17s`），`0` 条 Python 异常。服务端记录 `24` 项成就（`9/9` 石器与石镐、`4/9` 获 `[Acquire Hardware]`，`2/9` 获 `[Isn't It Iron Pick]`，前排 `SleepBot1` 于 `+35.5m/+36.3m` 达成铁锭/铁镐，`SleepBot4` 挂载 `enter_nether` 但未及进下界 `0/9`），总死亡 `18` 次。`LLM_HTTP` 共 `2,291` 次（`3,508,582` tokens）：主路 `qwen3.6-35b-a3b` `1,946` 次（84.94%，`2` 次 `HTTP 429`）+ 溢出路 `deepseek-ai/DeepSeek-V4.1-Flash-1017` `345` 次（15.06%，`0` 错误）；`SleepBot2` 溺水/水下高频游泳（`428` tick）及 `SleepBot8` 水边高频重规划（`953` 次请求/`1,464,734` tokens）为下一阶段重点修复项。

## BotSleep v2 过夜单 Bot 迭代 + 9-Bot 30 分钟实服压测 + 代码覆盖（2026-11-26）

- **源码基线与环境**：`develop-tianya/rewrite-v2`（提交 `5e176a8` / `e528d86` / `cf39ed1` → `5bd6766` → `c53d3ad` → `c696764` → 终态修复 **`7b14b12`** + 本次文档同步），Windows 11 / `.venv` Python 3.13，Leaves `1.21.11`（`difficulty=easy`、每次实验前删档重置），官方未修改 `mc-agent-api` `1.3.19`（`http://127.0.0.1:18900/api/v1`，`git diff --stat` 为空）。
- **离线验证与代码覆盖（`7b14b12` 终态，不连接真实服务器）**：
  - `.\.venv\Scripts\python.exe -B -m unittest discover -s tests_v2 -v`：**77 项全部通过**（`33.727s`，`0` 跳过、`0` 失败）。
  - 标准库 `trace.Trace` + `dis.findlinestarts`（`scratch/measure_v2_coverage.py`，`77/77` OK，`105.651s`）：`v2/` 全部 62 个文件累计 **`6,529 / 8,089` 可执行行 = `80.71%`**（`domain.py` 95.08%、`observability` 85.52%、`planner` 84.15%、`bt` 83.54%、`gateway` 82.90%、`tasks` 81.69%、`kernel` 78.71%、`primitives` 76.40%、`app.py` 57.84%）。
- **实服结果汇总（共 5 场 / 13 个 Bot 实例 / ~4.96 Bot·小时，详情见两份专题报告）**：
  - **单 Bot（仅主路 `qwen3.6-35b-a3b`）**：R1（competition，`290.55s`）修复 `HorizonSelector` `x1` 误拼（`5bd6766`）；R1b（competition，`274.41s`）获 `2` 成就 **`comp_score=10`** 并修复垫脚轮询休眠与空闲 `update_progress` 连发（`c53d3ad`）；R2（daily+speedrun，`561.73s`）修复 `LocalRecoveryBranch` 暗水无限游泳锁死与 `furnacex1x1` 拼接（`c696764`）；R3（daily+speedrun，`491.09s`）跑满 480s `rc=0`，零卡死达成木镐→石镐→熔炉→煤矿→铁镐分支并获 2 成就。
  - **9-Bot 分散出生 30 分钟双 API 压测（`v2_live9`，`--min-dist 1500` 实测 `1731.1`）**：**9/9 全员 `rc=0` 正常退出**（`1800.24s–1808.78s`），`0` Python 未捕获异常；Leaves 服务端累计 **21 项成就**（`9/9` 石镐、`2/9` 铁锭、`1/9` 铁镐），共 **6 次死亡**（4 名 Bot 全场 0 死）；全夜累计真实调用 `338` 次主路（`0` 溢出、`0` `unknown` 写入、`486,306` total tokens）；赛后对 `bot_6` 500 拍零位移空转与丢弃异步请求遥测缺失已在 **`7b14b12`** 根因修复（待下一轮实服长跑复测，`30 min` 内尚无 Bot 进入 `the_nether`）。

## BotSleep v2（`develop-tianya/rewrite-v2`）L0–L4 分层重写离线与实服验证（2026-11-26）

- **源码基线与环境**：`develop-tianya/rewrite-v2`（提交 `2385ae5` → `3e48e92` → `52f6aa8` + 本次文档更新），Windows / `.venv` Python 3.13；相邻上游 `E:\Program Save\VisualCode\mc-agent-api`（1.3.19）保持**零源码改动**（仅 Node 启动后自动生成未跟踪运行缓存目录 `data/`，源码 `git diff` 为空）。
- **离线验证结果（不连接真实 Minecraft 服务器，不能替代实服验收）**：
  - `.\.venv\Scripts\python.exe -B -m unittest discover -s tests_v2 -v`：**72 项全部通过**（`35.401s`，`0` 跳过、`0` 失败），涵盖：
    - `test_00_layer_boundaries.py` & `test_10_ops_and_cli.py`：AST 单向层间依赖门禁（L0–L4 零逆向导入），`main.py` / `bot_sleep.py` / `client.py` / `v2/` / `scripts/` / `integrations/` 零 `core/agent/skills/debug` 耦合（仅 `scripts/botctl.py` 可选探测 `legacy.core.survival_state`），以及 `botctl` / `multi_bot_runner` / `ninjabrain` 离线回归；
    - `test_01_simulator.py`：`VirtualMcApiServer` 复现上游 `find_blocks` 跳过空气与非暴露块、`interact(bucket)` `y+0.85` 射线遮挡、`window/act` `{op: put/take, to/from}` 延迟烧炼、Mineflayer `yaw=0` 朝 `-Z`、Java 版岩浆遇邻格水成黑曜石、`goNear()` `<= range + 0.5` 死区提前返回、`control` 需按键校验及 `move_to` 无 32 格人为上限；
    - `tests_v2/kernel/`：WAL `UnifiedWorldDB` 并发写入、`PendingTransactionJournal` 未知写跨重启硬冻结、`instance_lock` 防重入、`AsyncReadPool` 线程本地 Session 隔离与 `ModelRequestGate` 串行并发=1；
    - `tests_v2/gateway/`：54 格跨树叶墙多跳导航、落差水岸 `y+0.85` 遮挡清除、`Pathfinder3D` 保护谓词与起点 3×3 预取/有界按需补读、`MultiHopNavigator._precision_nudge` 跨接 `goNear` 0.5m 盲区、浮水氧气门控；
    - `tests_v2/bt/`、`test_08_anti_deadlock_and_hysteresis.py`：骷髅抢占纯内存 `stop()`（0 网络写）、`PendingUnknownGuard` 冻结、Bounding-Sphere L1–L4 退避阶梯、树冠侧移寻树干逐级安全下树、持盾进出半径迟滞（raise/retreat/strike/lower）与 `LoopWatchdog`（含 `smelt_waiting_furnace` 与有界 `nether_portal_waiting`）；
    - `tests_v2/tasks/`、`test_07_review_regressions.py`、`test_09_api_utilization_and_mold.py`：886 配方 `TaskCatalogue` 递归求解、非橡木自适应开局、空手出生→两炉烧铁→浇筑 10 格黑曜石模进下界端到端仿真、45 无条件 + 54 条件 override 赛事门禁，以及水优先/岩浆后倒顺浇筑、安全水坑、8 格以上避让岩浆池与传送门冷却等待；
    - `tests_v2/planner/`：15 张 `skills_kb/*.md` 零依赖 BM25 召回、60 轮历史 `SemanticCompactor` `<= 6,600` 字节、`PORTAL_GATE_READY`、`AsyncLLMReplanNode`。
  - `.\.venv\Scripts\python.exe -m compileall -q main.py bot_sleep.py client.py v2 scripts integrations` 与 `.\.venv\Scripts\python.exe main.py --config config.example.yaml --check-config`、`scripts/botctl.py --help`、`scripts/multi_bot_runner.py --help` 均通过。
- **真实服务器专项与端到端联调结果（重置存档 `E:\Program Save\VisualCode\minecraft-server`，Leaves 1.21.11 + 官方未修改 `mc-agent-api` 1.3.19，`difficulty=easy`）**：
  - **Round 3 完整 4 用例一次性回归（提交 `3e48e92` 基线）**：
    - **Case A（不平整地形 10 块黑曜石浇筑 → 点火 → 进下界）**：`t=219` 抵达 `the_nether`，最终坐标 `(35.4, 92.0, 36.5)`、`hp=20.0`、`goal=COMPLETED`。实服验证了先放水后放岩浆顺序、`>=8m` 避让岩浆池、`protected_cells` 防门前挖坑、`MultiHopNavigator._precision_nudge` 桥接 `goNear()` 死区与 `nether_portal_waiting`（`control(sneak=True, ms=650)`）等待原版 4 秒传送冷却；
    - **Case B1（>5m 高树冠侧移至树干安全下树）**：从 `[258.5, 108.0, 200.5]` 侧移至树干 `(263, 106, 200)` 逐格安全落地 `[262.5, 101.0, 199.7]`，**`hp=20.0`（0 摔伤）** 并于 `t=9` 正常恢复制造 `oak_planks`；
    - **Case B2（`difficulty=easy` 骷髅遭遇与举盾迟滞）**：依次观测到 `safety_shield_raise:skeleton (hyst=True)` → `safety_retreat` → `safety_strike` → 威胁清除后干净触发 `safety_shield_lower (hyst=False)`；
    - **Case C（`main.py --mode survival --objective daily --max-steps 20` + 本地回环 Mock LLM）**：退出码 `0`，共 `10` 次 LLM 调用，每次请求体积严格为 `[3431, 3714, 4002, 4024, 4028, 4028, 4028, 4028, 4028, 4028]` 字节（全部 `<= 6,600` B），干净登出且 `0 pending` 未决写入。
  - **此前专项实服验证（已随分支演进记录，Leaves 1.21.11）**：`V2LiveDay3` 零作弊丛林出生 28 ticks 合成石镐（缓存命中 0.52）；`V2LivePhys` `SmeltItemTask("iron_ingot", 2)` 30.7s（22 ticks）通过 `window/view` + `window/act` 收回 2 个真实铁锭；`SurfaceSwimExecutor` `-Z` 北向位移实测（`dz=-0.70`）。
- **尚未实服验证（严禁混同已通过）**：
  - 尚未在真实服务器运行「零作弊空手出生 → 全程自寻资源与岩浆池浇筑下界门进下界」单 Bot 完整无干预长跑；
  - 尚未在真实服务器挂载真实远端大模型（`llm.enabled: true`）跑 **9-Bot 90 分钟分散出生压测**与 **`--objective competition` 实服计分验收**。
  - 旧版 v1 单元测试已随 `archive/v1-final`（`c6859dc`）归档，不再作为 `main` 分支门禁执行。

---

> [!WARNING]
> **以下为 BotSleep v1 历史测试记录（归档基线 `archive/v1-final` @ `c6859dc`）**：下文涉及 `tests/`、`core/`、`skills/` 等旧路径与旧命令，仅作历史演进对照，**请勿在当前 `main`（v2）分支直接执行**。当前 v2 离线测试请统一运行 `python -B -m unittest discover -s tests_v2 -v`。

## 双 API 溢出与 `v24`–`v31` 九 Bot 1.5 小时进地狱实服压测收官（2026-11-24 – 2026-11-25）

在 `develop-tianya/api-model-opt`（截至 `83ca6b0` + 本次文档更新）上使用全新重置 Leaves 1.21.11 世界（`difficulty=easy`、官方未修改 `mc-agent-api` 1.3.19、`--spread --min-dist 1500`、5400s 预算）、双 API 方案（主路 `https://api.nju-aia.com/v1` `model=default` 实返 `qwen3.6-35b-a3b`；溢出 `https://doro.lat/v1` 请求 `deepseek-v4.1-flash` 实返 `deepseek-ai/DeepSeek-V4.1-Flash-1017`）连续进行了多轮 9-Bot 实服定位、修复与复测（`v31` 完成后按约定停止迭代）：

- **离线全量与定向验证（在所有代码修改后运行）**：
  - 全量离线单元测试：`BOTSLEEP_RUN_LIVE_TESTS=0 .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q` 通过 **`2185`** 项（跳过 **`10`** 项依赖真实游戏世界的用例），含新增的 [tests/test_overflow_and_loop_fixes.py](../tests/test_overflow_and_loop_fixes.py)（`24` 项）。
  - 语法检查与示例配置校验：`compileall`、`main.py --check-config`、`git diff --check` 均通过（待本轮文档提交前最终复跑并记录于本节）。
- **历轮实服关键进展（`v24` → `v31`，均为重置存档 9-Bot 零人工干预压测）**：
  - **`v24`–`v28`**（`5f448d1`、`9f26d63`、`4d8a9d6`、`7c47a46`）：打通 `nether_portal_approach` 安全目的地放行、修正熔炉 `inspect_container`（196 次）与稳定站位计数循环、实现岸边站位优先与 6m 聚类宽域找水、修复阻塞水误解封与重定位重试清零；`v26` 达 `8/9` 烧铁、`v28` 中 `bot_8` 首次在实服完成 `collect_liquid("water")`（`water_ok=1`）并定位到 `gravel` 缺 `GATHERABLE` 支持；`v25`–`v31` 全员保持 **0 例模型门禁永久死锁**。
  - **`v29`**（~68m 中止）：提交 `792e95d` 打通砂砾采集与携带砂砾放置；`3/9` 达 `smelt_iron`，`bot_9` 拿齐 `flint: 4 + iron_ingot: 2` 后暴露低血 `BucketSkills._station(health < 12)` 拒收安全水桶（11 连败）以及 `bot_1/bot_4/bot_7` 滞留地下洞穴/坑洞（`y=43..59`）无法返回地表问题。
  - **`v30`**（`670ab3a`，90m 跑完 9/9 `rc=2`）：放松冷水拾取血量至 `3/4`、引入 `SurvivalSkills.escape_to_surface`，`3` 个 Bot 造出 `flint_and_steel`、`bot_2` 取到水桶；定位到 `bot_1/bot_5` 因 `max_reads=320` 仅爬 12 格或停在柱顶、`bot_8` 因 `already_in_range=True` 短回路 247 步跳过爬升、`bot_2` 在树冠因 `near_hostile` 死等，且全员消耗 `24.02M` tokens（主路 `31.8%` / 溢出 `68.2%`，p50 `4.63s`）。
  - **`v31`**（`83ca6b0`，**90m 跑完 9/9 `rc=2`**）：
    - 服务端成就：**`8/9` 达成 `story/smelt_iron`、`7/9` 达成 `story/iron_tools`**、`8` 个 Bot 进入 `nether_portal` 任务阶段，**`0/9` 进入 `the_nether`**（仅 `bot_9` 达 64 死触及 `death_limit` 暂停，其余 8/9 完整跑满 5400s）；
    - **关键里程碑**：**`bot_3`** 于 `step 1413` 一次取水成功，于 `step 1430..1434` 利用背包携带 `gravel` 现场放挖取得 `flint` 并合成 **`flint_and_steel`**，在 `step 1435..1442` 调用 **`build_portal` 路线 8 次**，暴露最后 1 处局部寻路阻断——`_run_task_nether_portal` 在 64 格搜出超过 32 格的岩浆池后仍调 `SurvivalSkills.execute("move_to")` 触发 `out_of_range: Only local movement within 32 blocks is supported`；另外 `bot_1`/`bot_6` 在有落差的水岸遇到 `collect_liquid` `target_occluded` 射线遮挡；
    - 性能与额度：`2,007` 次请求 / `1,988` 次响应（`0` 取消），主路由 `635` 次（`31.9%` / `6.66M tok` / p50 `7.48s`）、溢出 `deepseek-v4.1-flash` `1,353` 次（`68.1%` / `13.71M tok` / p50 `4.22s`），累计 **`20,372,954` tokens**（Prompt `20.18M` / Completion `0.19M` / Cached `6.59M`）。

## 1.5 小时 9-Bot 分散出生实服测试（`nether_bench_v22`）与六类问题修复（2026-11-24）

基线在 `develop-tianya/api-model-opt`（`a951a3b` 之后）对全新重置的 Leaves 1.21.11 世界（`Seed: [-3196205548112340014]`、`difficulty=easy`、`mc-agent-api` 1.3.19，`intent="speedrun"`、`llm_override_on_block=True`）执行了 **5400s（1.5 小时）零手动介入、9-Bot 分散出生测试（`nether_bench_v22`）**：

- **`nether_bench_v22` 实服结果（`SleepBot1..9`，`min_dist=1609.9`，`y=64..88`）**：
  - 全员 **9/9** 在 5400s 预算到达后以 `rc=2` 正常退出（`0` 次运行时永久冻结、`ACTION_WATCHDOG_TIMEOUT=0`，`AUTO_PAUSED_GAME_RECOVERED` 在 `bot_3=4`、`bot_6=2`、`bot_8=2`、`bot_4/5/7=1` 自动恢复）。
  - 服务端累计 **`minecraft:story/*` 成就 35 项**（`SleepBot3`/`6` 均达 5 项含 `iron_tools`；`SleepBot1`/`4`/`7`/`8` 各 4 项含 `smelt_iron`；`SleepBot2`/`5`/`9` 各 3 项）、总死亡 **52 次**（`SleepBot1=0`、`SleepBot8=1`、`SleepBot9=2`、`SleepBot7=3`、`SleepBot4/5=6`、`SleepBot6=9`、`SleepBot3=11`、`SleepBot2=14`）、**进入下界 `0/9`**。
  - **日志与旁观截屏定位的根因 + 6 类行为问题**（已在当前工作树修复，**尚未在实服复测**）：
    1. **复用已有矿道与开局阶梯**（[skills/mining.py](../skills/mining.py)、[core/autonomy_runtime.py](../core/autonomy_runtime.py)、[core/starter_mining_task.py](../core/starter_mining_task.py)）：`mine_targets_from_surface` 新增 `_find_reusable_shaft` 并转发 `origin`/`orientation`/`resume_progress`（失败再回退新选址），`_wf_deep_fishbone` 地表续挖先下 5 层楼梯再回放 `deep_trail`；`AutonomyRuntime` 持久化 `deep_mine_site`；`StarterMiningTask.survey` 复用 24×6 格内未废弃 `last_site`（补齐缺失 `import math`）。
    2. **禁止重复制造工作台**（[agent/llm_planner.py](../agent/llm_planner.py)、[core/intent_compiler.py](../core/intent_compiler.py)）：背包已持工作台或 16 水平格 / 4 垂直格内已可见工作台时拒绝重复 `craft_item` / `run_survival_task(craft crafting_table)`；`should_prefer_local_workstation` 放宽为 `max_horiz=16.0, max_dy=4.0`。
    3. **放置缺少空间不再死重试**（[core/autonomous_tasks.py](../core/autonomous_tasks.py)、[core/loop_supervisor.py](../core/loop_supervisor.py)、[agent/llm_planner.py](../agent/llm_planner.py)）：工作台/熔炉 `placement_candidates` 为空时先调用 `_clear_adjacent_placement_foliage` 清枝叶或有界 `_explore` 换位；`LoopSupervisor` 纳管 `place_item`/`plan_shelter`/`build_shelter_step` 空间失败签名冷却。
    4. **无镐禁止手挖岩石与矿石**（[skills/mining.py](../skills/mining.py)、[agent/llm_planner.py](../agent/llm_planner.py)）：将 `stone`/`cobblestone` 等岩石移出 `_dig_cell_safely` 的 `soft_without_pick` 集合（无镐触发 `missing_pickaxe`）；`LLMSurvivalPlanner` 在原子 `gather_block` / `gather_resource` 前校检对应镐阶。
    5. **已开矿脉挖净余矿**（[skills/ore_harvester.py](../skills/ore_harvester.py)）：`OreHarvester.mine_vein` 开启 `finish_vein=True`，已开挖同种矿脉（`dug > 0`）即使满足配额也挖完相连可见余块，不再新开其他矿脉。
    6. **夜间 `night_burrow` 地坑卡死与 `nether_portal` `v22` 故障修复**（[core/safety_arbiter.py](../core/safety_arbiter.py)、[core/loop_supervisor.py](../core/loop_supervisor.py)、[core/daily_policy.py](../core/daily_policy.py)、[skills/survival.py](../skills/survival.py)、[core/survival_harness.py](../core/survival_harness.py)、[core/autonomous_tasks.py](../core/autonomous_tasks.py)、[core/autonomy_runtime.py](../core/autonomy_runtime.py)）：
       - 兼容 `night_burrow.pos` 与 `burrow_feet`；处于密封坑内且未受击/掉血/危险方块时不再因地表头顶僵尸重复 `llm_cancelled`（`SleepBot1` 曾达 1951 次），并在 `SkillResult.data["preempt_code"]` 透传给 `LoopSupervisor` 触发护盾；
       - 新增白天无危险时自动出坑动作 `exit_burrow`（使用 `MINE_SHAFT_SPEC` 清顶帽并搭柱爬出），禁止在 `night_burrow` 坑内放置工作台/熔炉；
       - `nether_portal` 取水靠近改用 `goal="nether_portal_approach", range=2` 避免被 `move_to(goal="nether_portal")` 劫持，`AutonomyRuntime` 的 `move_to` 范围从 `5` 修正为 `4`（满足 `SurvivalSkills._move_to` `0.5..4` 上界）。
- 新增离线回归测试 [tests/test_v22_live_fixes.py](../tests/test_v22_live_fixes.py)（9 项），并在当前基线运行离线全量测试 `BOTSLEEP_RUN_LIVE_TESTS=0 .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q`（**`2161` 项通过、跳过 `10` 项**，详见提交后最终复验结果；实服 `nether_bench_v23` 复测待下一轮启动）。

## 端侧 API 过夜 9-Bot 长跑与「LLM 优先接管 + 警告降级」方案（2026-11-23）

基线为 `develop-tianya/api-model-opt`（提交 `0b02c21` 至 `9824e80` 实测，以及最新未提交/待推的 `llm_override_on_block` 改造）。Windows / Python 3.13，Leaves 1.21.11（`difficulty=easy`）+ 单端口 `mc-agent-api`（`18900`，未改动源码）+ 默认端侧 API（`https://api.nju-aia.com/v1`，`model: default`），跨 9 个 Bot 启用全局并发=1 FIFO 门禁与 `[4, 16, 32, 64, 128, 256]` 秒自动退避重试（`gate_wait_seconds: 600`、`recover_uncertain_transport: true`、`max_runtime_seconds: 4680`）。

- **过夜实服汇总（`nether_bench_v7`–`v14`，截至 `v14` 第 58 分钟仍在运行）**：
  - **是否已有 Bot 在 `< 1.3h` 内进入 `the_nether`**：**暂未（`0/9`）**。
  - **稳定到达铁器/进门前夜的代表 Bot**：
    - `v9`：`bot_1` 拿到 `13 iron_ingot` + `bucket` + `shield`；
    - `v12`：`bot_3` 达成 `[Acquire Hardware]`（0 死亡，开始烧铁）；
    - **`v13`**：`8/9` 达成 `[Getting an Upgrade]`（石镐），**`bot_6`（0 死、`iron_pickaxe + bucket + shield + 13 raw_iron + 2 iron_ingot`）与 `bot_9`（0 死、`iron_pickaxe + bucket + shield + 9 raw_iron + 3 iron_ingot`）均达成 `[Isn't It Iron Pick]`**；
    - **`v14`（T+58m，仍在跑）**：`bot_5` 达成 `[Isn't It Iron Pick]` 并持 `iron_pickaxe + bucket + shield + 6 iron_ingot + 210 cobblestone` 启动 `nether_portal`（后受单会话连续 HTTP 500 退避阻断）；`bot_3`/`bot_8` 也均采出铁矿/黑曜石前驱或燧石（`bot_8` 峰值 `raw_iron=9, flint=2`）。
- **逐轮定位并修复的全部主要问题**：
  1. **API 并发超限与断连熔断**（已在 `0b02c21` 修复）：新增跨进程/线程并发=1 FIFO 排队门禁与 `4..256s` 自动退避，清理 `model_gate` 死锁后 `v8` 起不再因单次波动全员永久停摆。
  2. **撤退/容器/树冠中断 `action_unconfirmed` 冻结**（`51d0f5e`–`fe3e8b1`、`9824e80`）：`retreat_from`、`inspect_container` 与 `canopy_escape`（含死亡触发的 `recovery_error="dead"/"life_changed"`）现优先在任务检查前复检恢复，`v11` 起连续运行时段保持 `pauses=0`。
  3. **多处本地策略与状态机死循环**（`0e80c27`、`0d46211`、`ab7c6b8`、`9824e80`）：修正 `found_wood` 键名拼写、限制禁用 `scout` 与重复工具打造、打破低血 `food < 18` 永久 `wait(5)` 僵死、洞穴被围 `retreat_from -> wait(2)` 死循环、目标冷却复选同任务循环，并修正 `iron_pickaxe + bucket` 误手动找砂砾而不调 `nether_portal` 的提示。
  4. **`v14` 新暴露残余阻塞（本轮新方案已全部覆盖）**：
     - **脚本卡死仍拦截 LLM 指挥**：`bot_9` 落水循环 821 次（`water_ex=327`）却被禁止在水中调用 `move_to`/`scout`；`bot_3` 遭遇 45 次 `target_out_of_range` 被本地直接报错拦截；
     - **单会话坏历史引发连续 HTTP 500**：`bot_2`（15 次）、`bot_5`（8 次）在同一代理端连续 HTTP 500 上重复发送同一批旧 `_turns` 退避；
     - **禁用 `scout` 参数循环 & `recover_drops` 送死**：`bot_1` 连续 28 次误传已禁用 `scout`；`bot_6`（`steps=132, deaths=52`）在 `recover_drops` 优先级 100 下反复夜里送死。
- **新开发「LLM 优先接管 + 非致命保护降级为警告」方案（`survival.llm_override_on_block`）**：
  - `core/config.py` & `config.example.yaml`：新增 `survival.llm_override_on_block`（默认 `false` 保持原有严格契约测试不变，开启后启用以下机制）；
  - `core/daily_policy.py` & `core/local_recovery_runtime.py` & `core/autonomous_tasks.py`：仅保留生命周期（`dead/not_ready`）、未知写入 `pending` 复查、`in_lava/on_fire`、低氧溺水（`oxygen <= 8`）等硬不变量；`water_escape` 失败 `>= 2` 次、`retreat` 被围、`low_health` 无食、夜间或 `food <= 6` 均立刻释放 `model_allowed=True`，并生成 `safety_warnings` 传给 LLM；
  - `skills/daily_survival.py`、`skills/survival.py`、`skills/combat.py`：新增 `force_override` 通道，放行 LLM 在水中/非地面/夜间执行 `move_to`、`gather_block`、`place_item`、`clear_foliage`（仍禁岩浆/着火/低氧），并在 `fight_hostile` 超距（`target_out_of_range` / `no_safe_attack_range`）时先短距逼近再挥击；
  - `agent/daily_survival.py`、`agent/llm_planner.py`、`core/survival_harness.py`：无可见近处掉落或夜间/多次死亡时降级 `recover_drops` 优先级（5/45）；`llm_override_on_block` 下保留 `scout` 可调并转发 `safety_warnings`；连续 `>= 2` 次 5xx/坏响应自动裁剪 `_turns` 解除坏上下文锁死。
- **`v15` 实服压测完成与发现（`f92763f`，2026-11-23 `09:13–10:33`）**：
  - `nether_bench_v15` 全员 9/9 Bot 在 `4680s` 预算内 `rc=2` 完整运行退出（0 熔断暂停，0 HTTP 500 锁死，0 `water_ex` 落水死循环，`scout` 禁用参数误选清零，`target_out_of_range` 降至 0–3 次）；服务端总进度 `16` 项、死亡 `388` 次、进地狱 `0/9`。
  - **`bot_3` 进门阻断精确原因**：`bot_3` 于 `09:56:17` 达成 `[Isn't It Iron Pick]` 并集齐 `iron_pickaxe + bucket + shield + 9 iron_ingot + 356 cobblestone` 后两次启动 `nether_portal`（`02:03:28Z` 与 `02:04:04Z`），但均因 `BucketSkills.execute(..., force_override=True)` 触发 `or kwargs` 校验返回 `bad_args` 失败 5 次并在约 2 分钟后夜间遭围杀掉光装备；`bot_9` `0` 死获 `[Acquire Hardware]`（峰值 `6 raw_iron + 1 iron_ingot + 245 cobblestone`）。
  - 本次已修复 `skills/buckets.py` 对 `force_override` 的兼容，并将 `core/survival_harness.py` 的 `force_override` 传递限定到 `self.skills`、`self.combat_skills`、`self.bucket_skills`。
  - 后续实服 `nether_bench_v16`–`v20` 迭代并合并提交 `06926da`、`1576edd`、`c804104`、`766736d`、`07daa6e`（消除 `water_escape`/`retreat_from`/游戏侧 `action_unconfirmed` 永久 `paused` 锁死，引入 `action_watchdog_seconds: 30` 动作超时看门狗，收敛二轮多余 `deep_mine(raw_iron)` 并调整预算，仅高价值装备启用夜间 `emergency_burrow` 挖三填一与退避、空手近战与掉落物找回、红树林浅水与竹林阻挡清理、`--spread` 分散安全林地出生及开局优先找树）。
  - `nether_bench_v20`（基线 `07daa6e`，9 Bot `4680s` 预算，`min_dist=1667.2`，`y=66..91`，`0` 树顶/水中出生）：9/9 全员按 `budget_exhausted`（`rc=2`）完整退出，实现全航程 `0` 永久暂停锁死（`ACTION_WATCHDOG_TIMEOUT=0`、`AUTO_PAUSED_GAME_RECOVERED=4`、`RECOVERY_REQUIRED=0`、`RETREAT_INTERRUPTION_RECOVERED=78`）；MC 服务端累计进度 `17` 项、总死亡 `55` 次（`bot_2/8/9` 全程 `0` 死，`bot_6` 夜间 `recover_drops` 重复死亡 `28` 次）、进地狱 `0/9`。
  - `nether_bench_v20` 剩余推进瓶颈：模型参数误用 `craft(item="sticks")` 与无效 `smelt` 参数导致 `bad_args`（如 `bot_8` 已至 `y=16`）、`bot_9` 携 `raw_iron=1` 停留在 `smelt:needs_ai`、`bot_2` 耗尽石镐后持 `cobblestone=149` 停滞及夜间地面 `recover_drops` 连续死亡。
  - **四阶段架构重构与离线验证（2026-11-24，并入 `origin/main` 与 `6d99700`..Phase 4）**：
    1. **`SafetyArbiter` 统一安全仲裁**（[core/safety_arbiter.py](../core/safety_arbiter.py)、[core/survival_harness.py](../core/survival_harness.py)）：抽出 `_monitor` / `_cycle` / `_observe` 重复监控逻辑，在 `llm_override_on_block=True` 下保证 `planning=True` 不自取消，并把连续 `>=2` 次被动 `observation_scope="safety"` `wait(1)` 滞留强制升级为完整观测；新增 [test_safety_arbiter.py](../tests/test_safety_arbiter.py)。
    2. **`LoopSupervisor` 双级看门狗**（[core/loop_supervisor.py](../core/loop_supervisor.py)、[agent/daily_survival.py](../agent/daily_survival.py)）：统一 L1 30s 动作超时看门狗与 L2 跨步活锁抑制（`llm_cancelled` 高频打断护盾、静止 wait 警告、重复 `bad_args`/失败签名冷却、夜间多死点暂停 `recover_drops`）；新增 [test_loop_supervisor.py](../tests/test_loop_supervisor.py)。
    3. **`IntentCompiler` 意图编译层**（[core/intent_compiler.py](../core/intent_compiler.py)、[agent/llm_planner.py](../agent/llm_planner.py)、[core/autonomous_tasks.py](../core/autonomous_tasks.py)）：确定性归一化复数别名与 `smelt` 输入（仅缺 `item` 时由 `resource` 补全，保留冲突参数校检）、拦截速通无效烧炼、`playbook` 对齐可见工具并支持远距工作台本地合成放置；新增 [test_intent_compiler.py](../tests/test_intent_compiler.py)。
    4. **分层深矿续挖与 4 铁速通门户链路**（[skills/mining.py](../skills/mining.py)、[core/autonomy_runtime.py](../core/autonomy_runtime.py)、[core/survival_memory.py](../core/survival_memory.py)）：支持 `y <= 52` 地下重入直接开挖鱼骨分支并真实回传失败码、`raw_iron` 深挖总预算调高至 720s（探索上限 60s）、`SurvivalMemory` 保留地表 `y >= 56` 岩浆地标（`ttl=3600` 跨死亡衰减保留）并供 `scout`/`nether_portal` 优先寻路、以及持 4 铁即触发 `PORTAL_IRON_READY` 与 `goal_focus="lava"`；新增 [test_phase4_mining_and_portal.py](../tests/test_phase4_mining_and_portal.py)。
    - 定向及全量离线单元测试通过 `BOTSLEEP_RUN_LIVE_TESTS=0 .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q` 验证（不连接真实游戏或上游模型）。

## 端侧 API 9-Bot 并行进地狱调试与阻断说明（2026-11-23）

基线为 `develop-tianya/api-model-opt`（提交 `4e7b9a7`、`c432674`、`3a483bf`、`3de226f`、`e900c65`、`3354b71`、`0779f21` 与 `scripts/multi_bot_runner.py` 散布点隔离改动）。Windows / Python 3.12，使用 Leaves 1.21.11（`difficulty=easy`）与 `mc-agent-api`（未改动其源码），通过 `scripts/multi_bot_runner.py` 启动 9 个 Bot 并行连接默认端侧 API（`https://api.nju-aia.com/v1`，`model: default`，实际返回模型为 `qwen3.6-35b-a3b`）进行实服压测。

- **已落地功能与实服问题修复**：
  - 探索、砂砾采燧石、宝箱拾取、干草块做面包与地狱门搭建/进门链路（`skills/survival.py`、`core/autonomous_tasks.py`、`core/autonomy_runtime.py`、`core/survival_harness.py`、`agent/llm_planner.py`）。
  - 夜间战斗与保活优化：扩大 `Easy` 敌对怪识别与低血近战阈值、`water_escape` 水中窒息绕过冷却与落地确认、多重威胁 `BFS` 回退放宽、深矿中断不误拉黑矿脉且 `raw_iron` 双熔炉并发、`PermissionError` (`WinError 5`) 状态写入重试、`deep_mine("cobblestone")` 地表遮挡回退、prompt 精简与连接空闲回收。
  - 多 Bot 启动散布防撞与逐个 `/spawnpoint` 隔离（`scripts/multi_bot_runner.py`）。
- **离线验证（截至最后一次代码提交 `0779f21`，含文档更新后复跑验证）**：
  - `BOTSLEEP_RUN_LIVE_TESTS=0 .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q` 通过 `1583` 项（跳过 `10` 项，未运行实服套件）。
- **实服 6 轮 9-Bot 压测进展（`nether_bench_v1`–`v6`）**：
  - 从早期落水卡死、夜战暴毙与状态写盘冲突逐步收敛到 `v5` 阶段 **0/9 死亡**、以及 `v6` **8/9 存活**（仅 `bot_1` 被骷髅击杀 1 次）；`v2` 中 `bot_3` 已完成 `deep_mine` 并启动 2 炉烧 `raw_iron`。
  - **已观察残余问题**：`v6` 中 `bot_3` 在高树冠（约 `[-2017.3, 73.0, 13.5]`）发生 `canopy_escape` 退避失败循环（连续 `198` 步冷却等待）。
- **当前硬阻断（尚未达成 `< 1.3h` 且 `> 50%` 进地狱目标）**：
  - `v2`、`v4`、`v5`、`v6` 均被上游端侧 LLM 链路稳定性打断：`v2` 出现 `llm_network_error`（耗时 `39975.1ms`）；`v4` 出现 `llm_network_error`（`17:15:25.122Z -> 17:15:56.458Z` / `31.34s`，总耗时 `40600.5ms`）；`v5` 出现 `SSLError`（`32.29s`，`elapsed_ms: 40250.6`）；`v6` 出现 `ConnectionError`（`17:47:31.239Z -> 17:48:35.483Z` / `64.24s`，`elapsed_ms: 67821.0`）。
  - 按 `AGENTS.md` 与 `core/model_gate.py` 强制约束，传输超时或连接中断会触发跨进程共享凭据的持久化 `"uncertain"` 状态锁，严禁自动重试或程序侧擅自清锁，因此每次触发后全部 9 个 Bot 均立即停机等待人工核查。

## 远程赛事修复复验（2026-11-23）

赛事本地调度复测：模型门禁仍为 `llm_request_uncertain`。第一次三步测试发现空背包且已有采石成就时无可选开局。修正阶段判断后，两步实服测试依次返回 `Task selected` 和 `Goal accepted`，随后按测试预算退出。仅验证了自主选项和派发，未验证新成就得分。赛事运行、规则任务和批量任务的 101 项定向离线测试通过。

在 `dev-aure` 基线 `3624c99` 上修改 BotSleep 后，使用 Windows / CPython 3.11.3、原竞赛 API 和 `--max-steps 4` 两次复验。一次通过 `--new-competition` 归档过期赛事，一次从此前触发访问冲突的测试检查点 `--resume`。两轮均完成四步并以预算结束码 2 退出。两次短测中访问冲突均未再现。当前改动把 `_place` 中逐条解码同维度地标改为按坐标和类别在 SQLite 中清除冲突记录，底层访问冲突的根因尚待长期验证。

模型门禁在两轮启动时均读到持久化的不确定状态。实服验证到等待阶段，选任务和计分仍需服务端确认旧请求结束。离线回归覆盖空闲确认后的模型选项、旧赛事归档保护及首个状态读超时的有界重试。

## 远程赛事复测（2026-11-23）

基线为 `dev-aure` 的 `3624c99`。沿用远程赛事 API、账号与模型配置，运行 `--mode survival --objective competition`，聊天调试关闭。时间为北京时间。

| 时间 | 现场记录 | 待排查 |
| --- | --- | --- |
| 12:41 | 恢复昨天的赛事检查点后成功登录，随即在第 0 步报 `budget_exhausted`。旧赛事仍处于 `selection`，八小时预算已过期。 | 明确新一轮赛事的启动入口和过期会话提示。 |
| 12:43:21–24 | 检查旧检查点无 `pending`，使用独立测试作用域启动。登录成功，首轮 `status` 读取超时。 | 检查读取时限与瞬时超时的处理。 |
| 12:43:37–38 | 赛事任务板刷新，`stale` 变为 `false`。选任务时被持久化的 `llm_request_uncertain` 拦下，未取得模型响应，得分仍为 0。 | 核实模型服务端是否已经结束上一轮超时的请求。 |
| 12:43:54 | 最后一条心跳为 `observing`。随后进程和本机监控消失，日志中没有 `CRASH` 或 `SHUTDOWN`，标准错误为空。 | 对照进程退出状态与启动环境，确认停止原因。 |
| 12:46:20 后 | 改为前台启动并再次复现。模型门禁随后仍报告 `llm_request_uncertain`，Python 最终以 `-1073741819`（Windows `0xC0000005`，访问冲突）退出。 | 已用 `-X faulthandler` 再次复现。崩溃线程栈为 `SurvivalHarness._prepare_context` → `SurvivalMemory.observe` → `SurvivalMemory._place` → `json.loads`，根因待定位。 |

复测日志归档于本地运行目录 `runtime/competition-test-20261123-124314-122/`，崩溃线程栈见同目录的 `faulthandler.stderr.log`。本轮确认了远程登录与赛事任务板刷新。模型选择、任务执行和计分仍待实服验证。

## 正式赛事模式复测（2026-11-22）

17:00 从日常模式切换到 `--mode survival --objective competition --resume`。首轮赛事选项阶段恢复了旧日常主线任务。修复后在空闲边界重启，17:03 观察到赛事任务板处于 `selection`、自主任务处于 `idle`。赛事时钟使用配置的八小时预算。赛事运行、任务恢复与模型调度相关的 76 项离线测试通过。

17:04 任务选择仍被 `llm_request_uncertain` 阻塞，当前得分为 0。模型服务端需确认先前超时请求已经结束。赛事循环会定期读取门禁，在有效的空闲确认写入后恢复模型调度。

## 批量采集与探索、策略提醒和评审修复（2026-11-22）

在当前 dev-ink 快照运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`，共 2059 项，2049 项通过、10 项跳过，耗时 201.628 秒。离线回归覆盖一次模型调用收集四根原木、侦察执行 96 格请求、建议时间归零仍可执行短侦察、低血觅食耗尽后模型接管，以及暂停或到时期间保留未知写入的只读恢复。

16:45 在原竞赛服启动 `daily` 持续模式和提醒式策略。已确认一次 `collect_drops` 后的背包与状态读回，耗时 0.766 秒。实服模型规划遇到 `llm_request_uncertain`，批量任务仍可由本地主线推进。完整实服木镐到石镐的耗时、模型发起的侦察和模型接管均待有效样本。

16:55 从已确认的空闲边界完成切换。新进程成功登录，监控继续显示 16:46 启用本版策略时开始计算的建议时间。

## 更换 MC Bot API 与开局观察提速（2026-11-22）

使用 dev-ink 配置运行 `survival` / `daily`。新 MC Bot API 的配置校验通过，匿名状态请求在 TLS 握手阶段断开，Harness 实际启动在 `auth/login` 返回 `network_error`。当前实服登录、动作验证与新线路测速均受连接故障阻塞。

无镐的主世界开局先验证可采原木，两处近距原木确认后结束视线扫描。白天、生命与饥饿充足且正在执行木镐任务时，推迟查找种子。出现已冷却排除的目标或开始其他任务时使用常规扫描。背包、危险方块、敌情与动作前核验继续使用现场数据。

对同一组含原木、岩石与种子植物的离线样本，完整观察从 92 次请求降到 52 次，单格请求从 80 次降到 41 次。两次采样均使用相同的木镐阶段和模拟状态。新线路的实服速度仍待复核。

Windows / Python 3.12 全量回归共 2051 项，2041 项通过、10 项跳过。开局观察的定向回归共 202 项通过。

15:54 切回原竞赛端点，配置校验通过，机器人成功登录并进入生存循环。实测中角色反复受击，达到三次死亡上限后登出，本轮未取得开局速度样本。

16:02 的竞赛服复测启用 `daily` 持续恢复，死亡仍计数，上游冷却继续按返回时间等待。复测启动器保留 60 分钟或 256 步的结束条件。实服已观察到一次落地确认超时后，只读复查并核验下一次移动。持续恢复、预算和连接的 17 项定向测试通过。

## 竞赛服濒死觅食恢复（2026-11-22）

在 `dev-ink` 目录快照上使用 `daily`、机会式睡眠和 TLS 1.2。初始生命约 1.33、饥饿 17、背包为空。安全站位扫描到相邻的高一格石台，原同高度限制使觅食以零步耗尽。接通濒死单格台阶并允许离开依舍入位置确认的墙边接触后，实服登上石台。首步落地读回达到 1.5 秒上限，以 `action_unconfirmed` 保留了旧移动。显式恢复先只读重新观察，随后核验了多步移位及单格下降。濒死台阶读回窗口提升至最多 6 秒，原动作总预算和读取数上限继续生效。

下一处走廊头部有泥土挡住。白天在实心支撑、清晰视线和无近敌的情况下，从原站位确认移除这块泥土，下一步重新核验后通过。觅食预算累计到 8 步后仍缺食物，生命与饥饿保持初始值。模型门禁因此前超时保持 `uncertain`。本次更改和测试使用公开赛事接口，测试位置、物资及时间来自服内状态。

最终离线验证在 Windows / Python 3.12 下运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`。共 2040 项，2030 通过、10 跳过，耗时 265.640 秒。新增回归覆盖极低生命下的相邻台阶、墙边接触、远程读回延迟及受支撑的泥土净空。

## 竞赛服开局复测与重生等待（2026-11-22）

同一账号重连后，服务端给出新出生点与满生命、满饥饿。前一轮低血觅食只验证了移位、净空和继续通行，未取得食物。新开局由本地木镐任务采得桦木，随后核验木板、木棍与工作台入库。夜间遇袭后，撤退勘测尚未发送移动时收到 `not_ready`，普通失败计数触发暂停。旧实例暂停后仍保持连接，复活点继续受到袭击。

日常运行把已确认未发写入的 `dead` / `not_ready` 作为生命周期变化，按轮询间隔重新观察并沿用现有死亡上限。复测启动器在到达死亡上限时退出并登出。动作前核验和未知意图规则继续生效。

竞赛服采样中，完整观察原为 103 次单格读取，耗时 26.70–29.31 秒。同轮地形、视线与植被勘测复用已成功读取的坐标后，观测到 97–98 次单格读取、25.53–26.53 秒。两轮取样期间地形和物品状态发生过变化，耗时仅供现场参考。快照结束即丢弃缓存，技能写入核验仍独立读回。

最新 Windows / Python 3.12 全量回归执行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`，2043 项中 2033 项通过、10 项跳过，耗时 171.180 秒。定向测试包含同轮读取消重、跨轮方块变化及重生加载和死亡上限的回归。实服模型门禁依然报告 `llm_request_uncertain`，开局进度来自本地任务。

## `dev-ink` 合并 `main`（2026-11-22）

本地基线为 `dev-ink cf0be63` 与 `origin/main c940598`。合入赛事计分路线、浅水自救、洞穴采矿、多炉熔炼、下界门备料与铸门，以及投眼回收。保留通关控制器、受击本地抢占、连续运行恢复和统一木种的建筑投影。木材探路同时遵守目标木种和树列冷却。圆石任务优先勘测短阶梯，有可核验邻格时先换位，仍无入口时才使用有界深矿工作流。深矿完成后按实际选址的出口核对位置。

离线衔接用例核对了先取水再铸门、低血时继续既有的原地制作、赛事仅在已就绪的战斗目标开放有界攻击，以及受击后按实际落脚重新规划。Windows 执行 `python -X utf8 -B -m unittest discover -s tests -v`，2035 项中 2030 项通过，5 项实服专用测试按配置跳过，耗时 178.367 秒。示例配置、原通关配置和监控脚本语法均通过检查。

## 1.21.11 普通新档实服（2026-11-19）

存档 `botsleep-campaign-live-20261119` 使用正常生成、普通难度、生存模式、自然昼夜和独立端口 `25587`。先由独立观察员加载末地，服务端确认 1 条末影龙，生命值 `200.0f`。随后观察员退出，`CampaignTestBot` 首次决策的背包为 `{}`，启用 `campaign` 和 `continuous`，模型调用数为零。

开局第 14 步制成木镐。12 个入口候选因净空不足被排除，机器人随后选到可用入口，向下挖阶梯取得 3 块圆石，原路返回后在第 81 步制成石镐。后续独立观察确认石剑制作、补采圆石和真实死亡掉落的石镐及 47 块圆石重新入库。16:08 从实服熔炉取出 1 份熟羊肉。

服务端记录了河坡溺亡与多次近身怪物袭击。依据现场日志修正追猎落脚点、水中救援、低血觅食、根部采木及原会话恢复，继续使用同一存档。监控端口为 `18932`。这份记录验证到石器和熟食阶段；获取铁器、进入下界、击龙和回到主世界仍需本轮实服证据。

16:39 连续清除 `[-942,76,-415]` 和 `[-943,76,-415]` 两格阻挡视线的叶子，随后挖开 `[-943,75,-413]` 的根部橡木。第一次没有入库，程序按实际掉落位置重新接近，背包获得原木后重做木镐。16:44 在新的阶梯开始回升，背包再次读到 3 块圆石。

16:46 已重做石镐并放下熔炉，进入 `iron_gear`。实服第一次深采铁任务从地表出发，最低到 Y=16，途中耗尽石镐。16:57 日志确认已回到地表，取得 116 块圆石和 1 块煤，铁矿尚未入库。随后利用现有材料重做工具，新增进矿前准备备用石镐，以及最后一把可采目标矿物的镐磨损后返程的检查。相关改动前一次 Windows 离线回归共 1921 项，1916 项通过，5 项实服测试按配置跳过，耗时 155.363 秒。

16:58 后端确认对同一只近身僵尸发出两次单击，角色之后被该处僵尸击杀。现场数据显示撤退找不到路时的 5 秒等待导致从 20 生命跌到约 10.33。新策略将危险仍在推进时的待观察缩为 0.25 秒，并重新核验侧向出口。横移避险失败仍由真实方块、落点和敌人距离判断。

17:06 背包中有两把石镐和一把石剑，启动第二趟深矿。17:09 返回地表时共采得 7 块原铁，随后熔炼并制作铁镐、铁剑和盾。17:12 独立读取库存和角色状态，确认两件铁工具在背包且盾在副手，角色仍在主世界，准备远行口粮。此前版本的 Windows 离线套件共 1924 项，1919 项通过，5 项实服测试按配置跳过。

17:19 机器人在浅洞从可见侧壁取得煤，重新到可用熔炉，从已狩猎获得的生牛肉制成 1 份熟牛肉。远处旧熔炉的寻路超时和只找木柴的循环已分别由现场日志复现。17:20 日志确认侧向避险移动，17:21 服务器记录「怪物猎人」进度，铁器和已装备的盾仍在。之后增加了熟羊肉，并进入铁桶制作所需的深采铁任务。当前 Windows 离线回归共 1927 项，1922 项通过，5 项实服测试按配置跳过。

17:31 本轮再取得 4 块原铁。遇敌打断任务后，程序从同一生命的日志取回已记录的矿口并上升到接近地表。17:36 从浅水区域出矿时被骷髅击杀，铁器与原铁掉落。服务端一度查到掉落仍存在，后续查到已消失，装备回收未完成。已补齐脚踩水底时的找岸条件及夜间在已核验矿道内等待白天的策略。17:49 实服确认重生后找到了食物，生命从 7 恢复至 9，饥饿达到 18。该阶段之前回归套件共 1929 项，1924 项通过，5 项实服测试按配置跳过。

18:06 重新找到原木并制成木镐，18:08 制成石镐和石剑。标准住所选址在坡地多次无法核验完整地板。小型临时掩体已确认放置第一格，另一侧悬空无支撑导致失败。已按实际坡地补入支撑格放置条件，并覆盖完整围墙和顶盖的离线施工。18:13–18:14 再遇骷髅和僵尸村民，后端死亡冷却生效。独立服务器与实时监控保持在线。

18:34 实服收到蜘蛛近战的原生受击事件，`COMBAT_PREEMPT` 记录本地规则根据距离和地形切换近身反击、常规撤退和短距离侧移。读回确认同一只蜘蛛的多次挥击和多次通过核验走廊的移动。该段模型调用为零，机器人存活。日志同时复现长撤退路线找不到出口、角色低血停在坡脚的问题。后来加入短出口候选补全与实墙遮挡核验。18:41 新版已在原会话上走出第一次停住的落脚点。离线用例另覆盖攻击者未出现时的中断和侧移、事件在普通轮询之间唤醒本地反应，以及缺少实墙时拒绝向敌侧移动。

18:42 苦力怕逼近低血角色时，常规撤退仍未找到可用路径，服务器确认角色被炸死。后续版本允许近距离苦力怕直接触发短撤退，并为同一敌人短时记忆走过的格子，让其他敌人出现时可以重新使用安全格。离线测试覆盖苦力怕逼近的提前响应、换敌复用和模型工具选择的约束。新版实服已从复活处恢复运行。

18:49–18:51 从复活处再次采木、制作木镐，下挖阶梯取得圆石并完成石镐。入夜前搭出小型临时掩体，服务端独立核实顶盖 `[-1030,67,-454]` 和墙格 `[-1030,66,-455]`。机器人进入掩体并持续检查自然夜晚。

战斗优先级调整后，Windows 离线回归共 1943 项，1938 项通过，5 项实服专用测试按配置跳过，耗时 177.537 秒。

## HiyoriAI 参考改动（2026-11-19）

源码基线为 `dev-ink` 的本地通关版本，参考 HiyoriAI `b60fb85`。Windows 执行 `python -X utf8 -B -m unittest discover -s tests`，共 1948 项，1943 项通过，5 项实服专用测试按配置跳过，耗时 181.220 秒。覆盖搜索扩圈与上限、跳过受阻树列、落地却未接近目标、开放通道上方的水与岩浆，以及实体隔层阻止灌入。

实服在独立存档运行时复用 `CampaignTestBot` 会话，从掩体坐标 `[-1029.5,65,-453.5]` 只读调用通关找木扫描。正常输入只扫 12 格并取得 8 个候选。将真实观测到的 4 个近处树列传入临时排除列表后，扫描按 12→24 格扩展，得到 29 个候选。两轮均无游戏写入。热重载后继续同一存档，天亮时自动离开掩体并通过新版阶梯检查开始采圆石。灌水与灌岩浆的否决用例使用离线模拟。

## 住所选址的地表换区（2026-11-19）

普通新档的坡地选址连续失败，原来的恢复动作在部分方向只换约 1–2 格，新位置仍落在邻近坡地。调整后各方向先核验 12 格和 6 格的通道，再尝试短路。专项用例在前方只有短路而旁边有长路时确认程序选择 12 格路线。19:06 实服重载后从 `[-1027.3,64,-418.5]` 到达 `[-1015.6,64,-418.5]`，状态读回确认单次移动约 11.7 格，随后继续勘测住所。

19:13 实服重载后打开了已封住的掩体出口，并重新开始作业。随后在铁器目标下向下挖矿。离线测试确认缺角地板在读 2 个方块后直接否决，平整地仍按原契约完成必要核验。通关采集观察使用一次背包读取，跳过农田及地形摘要。

长期住所的 5×3 门廊通过完整离线施工。东向用例核验 19 个实际放置与库存扣减，最后检查 15 个顶格和通畅的入口。在新档尚未观察到长期住所完工，门廊施工暂以离线证据为准。

本轮回归共 1953 项，1948 项通过，5 项实服专用用例按配置跳过，耗时 183.552 秒。19:22 机器人从本趟矿井回到地表后热重载，继续原存档。

## 版本 1 建筑投影（2026-11-19）

`timber_house` 有 539 个放置目标。离线模拟按一格高差和脚、头净空找路，按实际目标距离和实体支撑放置，检查背包扣减，再扫描整座建筑。测试覆盖放置后生成的双半门、完整屋顶、临时施工站位、预设旋转、对已建方块按实物抵扣，以及遇到箱子时零写入。

19:47 在普通实服从 `[-1037,64,-388]` 发起只读勘测，发现 `[-1032,64,-384]` 附近的地形不合适并返回受阻，期间无游戏写入。新版已装载到原会话，正常生存仍在恢复木石装备；这一座新房尚未在实服完工。

Windows 全量回归共 1957 项，1952 项通过，5 项实服专用测试按配置跳过，耗时 187.061 秒。最后补充明确的无支撑失败后，4 项投影测试与 39 项通关专项测试再次通过。

同一预设的木种回归将云杉和橡木同时放入模拟背包，核验 539 个目标全部按选定的云杉方案施工，橡木库存没有消耗。另覆盖从旧检查点重读实物后继续补同种原木、一个剩余木板不足以锁定需要原木的图纸，以及现场混用两种木料时零写入。本次全量回归 1960 项中 1955 项通过，5 项实服专用测试按配置跳过，耗时 187.453 秒。

## AltoClef 参考与 Java 通关主线（2026-11-19）

在 `dev-ink 6bc4878` 的本地采集与制作重构上新增通关模式。内存游戏核验下界换维后绑定回程提示、背包和健康变化切换烈焰棒与珍珠目标、完整朝内门框的逐格消费、插眼回执无方块变化时保留未知、末地单格桥先核验再走，以及新的屠龙进度与返程同时存在才完成。全局 harness 入口的专项用例使用真实检查点。配置开启和监控脚本语法均通过检查。

最终 Windows 离线回归共 1903 项，1898 项通过，5 项实服专用测试跳过，耗时 175.912 秒。完整自然新档尚未实测。高笼、深埋要塞和跨区块探路的边界见 [CAMPAIGN.md](CAMPAIGN.md)。

## 按库存推进采集与制作（2026-11-19）

在 `dev-ink 6bc4878` 上重构长任务的配方规划、原料来源与进展判断。完整 BotSleep harness 的内存世界测试中，12 块木板从 3 根原木一次制作完成。箱中有 8 根原木时，目标需要 3 根便只取 3 根，保留箱中 5 根。两条路径各使用一次模型目标和一次最终反馈。另验证无关的库存与视野变化不会掩盖制作停滞，过期或超出目标范围的箱子不用于取料。

Windows 上设置 `BOTSLEEP_RUN_LIVE_TESTS=0` 后执行 `python -X utf8 -B -m unittest discover -s tests -q`。1892 项中 1887 项通过，5 项实服专用测试跳过，耗时 176.461 秒。示例配置通过校验。本次验证使用离线环境。

## dev-ink 合并铁矿与钻石流程（2026-11-18）

本次合并的两个基线为 `dev-ink ef907be` 和 `develop-tianya/ai-iron-diamond-loop 1431a15`。主线第 11 章的离线测试从已有石镐、熔炉、基地和补给，但附近没有露铁的状态开始，验证控制器直接发起本地采铁。可见钻矿另测铁镐门槛、方块变化和实际掉落。深采的库存回执、取消和返程失败均有回归覆盖。

下方按原分支保留实服记录。`dev-ink` 已在原服采到 3 块圆石；铁钻分支的和平新档曾取得铁器。合并版本尚待实服复验，铁甲穿戴和实际采钻另待端到端验证。

Windows 上设置 `BOTSLEEP_RUN_LIVE_TESTS=0`，运行 `python -X utf8 -B -m unittest discover -s tests -q`。最终合并版本共发现 1886 项，1881 项通过，5 项实服专用测试跳过，耗时 120.442 秒。示例配置通过 `main.py --config config.example.yaml --check-config`。

## 日常持续运行（2026-11-18）

16:31 的旧会话在第 572 步达到原来的单轮 3 死上限。17:16 同一账号、同一普通世界开启 `survival.continuous`。监控心跳发布 `continuous=true`、`paused=false` 和本次累计死亡数。机器人自行制作木镐，从 `[4,69,29]` 选定朝北的阶梯。第 54 步向第三阶移动，实际落点和后续站位检查不一致；第 55 步只读取当前状态，保存原动作结果未知，然后继续决策。该会话执行到第 99 步，未因这次未知动作永久暂停。木镐与下阶已有实服记录，此时背包中尚无石镐。

离线回归把全局步数、时长和死亡上限设得很低，验证超过这些值后仍能在当前生命采木；模拟上游死亡冷却后按返回秒数等待、复用会话重新连接，并覆盖人工暂停、未知动作的只读复查和重复动作拦截。

17:22 会话在矿道内等到自然天亮。第 114 步用木镐采到第一块圆石，随后背包达到 3 块圆石和 2 根木棍。第 125 步尝试返回工作台 `[5,69,29]`，返回 `move_unverified`。停机时尚未制成石镐。最后的阶梯修复已用实服地形快照离线回放，仍待实服验证返程和制作。

本次提交前在 Windows 上设置 `BOTSLEEP_RUN_LIVE_TESTS=0`，执行 `python -B -m unittest discover -s tests -q`。共发现 1833 项，1828 项通过，5 项实服专用测试跳过，耗时 176.216 秒。

## 无龙主线、阶梯与清叶复查（2026-11-18）

实服使用同一普通存档、`ShelterTestBot` 和自然昼夜。15:02 重连后首次只读复查发现机器人从原站位跌落约 3 格、生命降低，原叶格已变成空气。这一结果没有给旧挖掘记成功。服务器随后记录了苦力怕和僵尸导致的死亡。15:17 重连时角色已在出生点，原木镐与材料随死亡丢失。死亡前的库存不能用于判定重生后的采矿进度。

15:26 的 `bot-20261118T072635Z` 在同一存档记录了 `FOLIAGE_INTENT_SUPERSEDED`。新程序用原动作的生命代际、后续死亡事件及重生现场的两次稳定读取，结束了旧清叶意图。第一步是只读观察，未重新发送挖掘请求。随后监控发布第 1 章「采木、工作台与木镐」，当时生命与饥饿均为 20，因入夜暂缓生产。

15:33 的 `bot-20261118T073308Z` 第 3 到 5 步从空背包取得 1 根橡木，制作出 4 块木板和 4 根木棍。第 41 步通过只读复查确认刚发出的清叶。后续登上树冠、两次规划请求和敌人追击都记录在同一会话。第 134、142、150 步返回同一树列，实际远程接近之后每次都被 `[4,73,0]` 的叶子遮住。这三步用于回归短时排除失败树列、近距重新确认和清叶后解封。

从保存的死亡前地形重放，原脚点 `[7.14,69,2.30]` 中心下方为空气，身体边缘仍接触西边的草方块。修复后的本地定位可先移到这格方块中心 `[6.5,69,2.5]`。从这里可朝北开阶梯，绕开附近被遮挡的石头。每格操作重新核对危险、支撑和回程通道，采矿量以背包增加的圆石为准。这段使用存档副本和模拟的动作接口。

在模拟昼间的同一地形上，用记录的木镐 1 把、木棍 2 根和原有工作台完整回放，控制器执行了 27 个本地子动作。它向北下行 5 阶，圆石从 0 增至 2、再增至 5；上返 5 阶后前往 `[-6,67,-1]` 的工作台。制作消耗了 3 块圆石和 2 根木棍，石镐从 0 增至 1，木镐仍在背包。程序随后选择第 3 章「准备第一批口粮」。全程零模型调用。本机记录为 `.test-runtime/starter-mine-replay-verification-20261118.json`。

实际住所已验收，但重生点到外门要走 11 格，原夜间逻辑只能检查 4 格内的路径。另一份存档回放逐格核实并走完这 11 格，然后开门、进屋、关门，共 14 个动作。最后观察同时确认角色在屋内、桦木门关闭。测试还覆盖路线遇水、敌人、门缺失，以及移动回执与实际站位不符等情况。本机记录为 `.test-runtime/night-home-verification-20261118.json`。

实服 `bot-20261118T074732Z` 迈出了返家第一步，从 `[-4.5,67,10.5]` 到达 `[-3.5,67,10.5]`。动作后的首个物理采样同时返回 `speed: null` 和 `velocity: null`，旧校验因此暂停。现在有完整移动回执时会在已有 1.5 秒只读窗口内等到连续稳定的物理采样，再检查落点和威胁。持续缺数据仍保留未决状态。该输入已在夜间定位和阶梯上下行专项中回放。

15:53 会话 `bot-20261118T075350Z` 在自然清晨从当前位置重新决策。第 5 步去 `[5,72,0]` 采木，接近后确认被 `[4,73,0]` 挡住。第 13 步本地选择了另一棵树 `[10,73,-1]`；原来反复走回同一树列的循环在这次观察中打断。前 68 步实服先后对 3 次清叶进行了只读确认，累计 1 次模型请求。

最终地面采木改用附近低段树干和同层落脚点。存档回放从 `[12.5,70,0.5]` 出发，走 5 格到 `[13.5,70,4.5]`，从 3.54 格外直接采下泥土上的白桦根 `[14,70,8]`，白桦原木从 0 增至 1。本机记录为 `.test-runtime/ground-log-proof-20261118.json`。

16:07 会话最初 13 步有 12 次树冠局部动作通过校验，模型调用为 0。同期实服方块采样显示，东侧最近的草地比机器人低 3 格，可核验的一至两格落差通路没有通向地面。16:15:36 加载最终兼容性修复，原服务器和 API 进程继续运行。16:15:59 监控确认机器人在生存模式、存活且未暂停，仍在树冠区域，尚未取得实服石镐。

最终全量 unittest 发现 1,808 项，1,803 项通过，5 项按配置跳过，用时 114.850 秒。本机日志为 `.test-runtime/survival-mainline-ground-compat-final.log`。示例和实服配置均通过 `--check-config`。

## 原址续建与备料（2026-11-18）

11 月 17 日 17:12 的隔离服会话 `bot-20261117T091203Z` 从空背包重新出发。机器人清除了 8 格天然凸土，采得 3 根原木，合成 12 块橡木板。采木第 36 步发生 `stalled`，程序随后脱离树冠、返回施工点，实际放置 7 块泥土和 5 块木板，均取得方块和物品消耗证据。返回时三次自然下台阶的 `landing_observation` 记录了初次尚在空中、随后速度归零，均在 0.36–0.47 秒内确认落地。该会话共 90 步、2 次模型请求，第一次住所目标包含上述清场、采集、制作及施工。

原址 `[-5,67,-1]` 朝东。已放的两块泥土墙 `[-7,67,-3]` 和 `[-7,67,1]` 后来自然长草。现场读取确认两格均为 `grass_block`，旧检查把它们列入 `occupied_blueprint_cells`，导致下一轮重新选址。现将墙顶验收与背包投放材料分开。11 月 18 日 13:20 会话 `bot-20261118T052047Z` 在同一存档从树冠返回地面后，重新取得 `base_site.verified=true`、`occupied_blueprint_cells=[]`、`missing_blocks=43`，正确认回已建的 12 格。暮色前清除了一片阻挡的树叶，随后进入本地等待，安全登出。

11 月 18 日 13:38 会话 `bot-20261118T053819Z` 在一次住所目标授权后，遇到已知采木/寻路失败，先经本地换位与树冠恢复继续生产。13:42 的新鲜背包确认持有 **4 根橡木、7 根桦木，共 11 根原木**；此轮目标执行期间没有追加模型请求，后续目标升级才重新询问模型。采料离原址超过观察范围后，旧版本仍出现重新选址的问题，因此该会话证明本地失败恢复和真实木材入库，尚未证明原址返场或续建完成。此前普通地图上已验证单次采木目标取得 8 根原木，以及工作台和木镐制作，具体会话和模型调用边界见下方 11 月 17 日实服记录。

离线回放使用保存的原址地形副本和实际库存，从已有 12 格开始。室内装门修复后，59 个本地子步骤完成 43 次补墙与屋顶、10 次站位、4 次合成、1 次就地放桌和 1 次装门。最终地板、墙、屋顶、闭门和出口几何均通过。回放脚本为本机忽略文件 `.test-runtime/replay_12wall.py`。

13:54 的 `bot-20261118T055412Z` 从带料的森林位置恢复已开工原址，在树叶挡路后两次自行清叶。第 40 步开始在原址续建；门外直线穿墙被拒后，模型改选进门路径，最终原址达到 18/55 格。新版本据此加入原址和朝向保护，并用新鲜门洞站位处理进屋。已有实放证据的旧存档可从同一作用域最近 8 MiB、最多 5000 条事件恢复施工位置，写入前仍需重新观察。

13:57 的 `bot-20261118T055746Z` 自动续接，额外完成 37 次实放，第 41 步满足 30/30 格墙与 25/25 格屋顶。第 43 步在 `[-6,67,-1]` 放置工作台，第 44 步用 6 块桦木板制作 3 扇门。此会话 71 步没有新增模型调用。第 46 步门内偏心站位的出门路径被拒，旧依赖安排了多余的采木，第 71 步贴墙降落的最终身体空间未获确认，保留未决动作并停机。随后的修复允许在已对齐的门内侧安装，并在持有门且完成墙顶时移除采木前置。

14:13 自然天亮后，`bot-20261118T061302Z` 通过 `--resume` 先执行全新观察，然后重新取得住所任务。第 3 步从北墙贴边落点移动到独立验证通过的相邻站位。途中再次遇到受阻的东侧坡道，本地换位后请求策略调整；第 29 步抵达门外，第 30 步在 `[-3,67,-1]` 装好桦木门并消耗 1 扇，背包余 2 扇。随后的新鲜观察在朝东原址同时记录 `missing_blocks=0`、`shelter_verified=true` 和地板、墙、顶、门、出口、结构六项真值。住房目标完成后转入 `starter_tools`，第 32 步制作 4 块桦木板，第 34 步制作木镐，背包增量为 1。全程自然时间、普通难度、生存模式，未给予物品或传送。

独立服务器只读查询确认：26 格地面与外门支撑、15 格下墙、15 格上墙、25 格屋顶、2 格出口空间、室内工作台以及上下两半桦木门。门的方块朝向为西、状态为关闭，施工蓝图朝东。两份本机脱敏证据为 `.test-runtime/isolated-rcon-finished-house-20261118.json` 和 `.test-runtime/independent-shelter-20261118T061529Z.json`。本次证明的是一座普通地图上的完整闭门住所；床、照明、整夜防怪与长期食物维持需另行实测。

结尾的施工寻路改进仅对尚未发出的 `unsafe_route` 生效。从别的脚格出发后可以重新检查同一门外站位；返回原脚格仍受原有冷却限制。全局危险目标与结果不确定的动作保留原处理。该改进完成于上述实服验收之后，已通过 226 项相关离线用例。最终全套 unittest 共 1753 项，用时 159.811 秒，1748 项通过，5 项按配置跳过，记录于本机 `.test-runtime/merged-door-route-final-20261118.log`。运行中的实服使用门洞修复版，最后的冷却调整将在下次正常重启时加载。

## 工作台候选与台阶后验修复（2026-11-17）

本节接续 `dev-ink 23e053f`，只修改 BotSleep。16:31 会话在自然山坡完成采木、木板/木棍/工作台制作与多次换位，但仍未找到完整住所场地。实读 `[27,76,22]` 为落叶层、下方为草方块，本可替换；另外三处目标虽为空气，下方却是落叶层，拒绝支撑是正确的。现已统一工作台候选与放置技能的植被规则，执行前重读目标和支撑；不把植物加入支撑集合。60 格脱敏实测几何在 `tests/fixtures/live_table_vegetation.json`，保留原傍晚时间元信息。

自主目标的工作台前置改用完整新鲜候选，缺少候选时有界换位；已验证小屋内避开门道并保留床与站位空间。未知放置的真实技能到 harness 集成回归确认只发送一次 place，保留 pending，后续 tick 不追加 stop 或重放。该批完整回归 **1618 项 / 168.572 秒，1613 通过、5 项实服专用跳过**，本机日志 `.test-runtime/workstation-final-regression-20261117.log`；后续台阶修复的验证另记，不能用此数字覆盖后来的源码。

16:56 会话实际完成一次下台阶和同层换位；第 19 步从 `[26.5,75,21.5]` 下到 `[25.5,74,21.5]` 后，落地确认返回 `action_unconfirmed/recovery_error=safety_changed`，保持 pending 并暂停，没有重放。随后只读状态为 `[25.4,74,21.5]`、速度 0、生命/饥饿 20/20；但失败瞬时状态未记录，不能断言具体是哪一运动字段触发。代码审查发现首次 on_ground 时残余速度或高度尚未稳定便立即失败，没有用完既有 1.5 秒只读窗口。实服还暴露 0.8 格合法邻格被本地探索最小距离 1 排除、随后由模型选择同点移动成功的问题。

这次会话 4 个真实模型响应均为 `qwen3.6-35b-a3b`，没有执行放桌、制作、清场挖掘或房屋施工。机器人暂停后仍在线，服务器在 **17:03:18** 确认其被僵尸击杀；17:04 维护读取确认重生点空背包并登出，不能把此前满血状态当作整轮无死亡。未知动作记录保留，恢复须重新取得完整状态并放弃旧意图，不能修改 journal 清除或重复执行。

加入台阶待稳、近距离邻格和跨任务搜索排序后的全量回归：**1630 项 / 173.501 秒，1625 通过、5 项实服专用跳过**，日志 `.test-runtime/landing-final-regression-20261117.log`。175 个 Python 文件 AST 解析通过，示例与私有隔离配置校验、差异空白检查通过，版本管理文件未检出真实密钥模式。台阶待稳的 8 项新增测试覆盖残速后稳定、持续不稳、最终状态再抖动、受伤/生命/维度/控制/危险状态、缺字段、新射手、读上限和网络错误；每条路径只发一次移动。该修复的等待分支仍需后续实服命中才能算真实验证。

17:12 自然白天使用 `--resume` 启动新会话（`bot-20261117T091203Z.stdout.log`）。第一步为 fresh 重观测并放弃旧未知任务，无旧动作重放；新库存为空。一次模型请求授权住所后，程序实际清除了 8 个不同的天然草方块，每步各发一次挖掘并后验确认移除；随后 `[-5,67,-1]` 朝东的普通场地勘测通过。首次施工因实体占用在写前拒绝，同一任务接着自主采木，前两根均有真实库存增量；这阶段没有再问 AI。准备清场、选址通过与完整房屋建成仍分开记录。

**完整住所仍未通过自然地图实服验收。** 前面会话的真实采集/木镐制作、离线完整施工和本轮安全拒绝是不同证据；最终结果需以新的方块、库存与门窗几何复核为准。

## dev-ink 同步后的住所与撤退修复（2026-11-17）

`main 9018f76` 已快进同步到 `dev-ink`，原普通世界 `botsleep-survival-world`、Leaves 1.21.11 和官方 API 1.3.14 用于本轮实服检查。只改 BotSleep；没有给予物品、传送、调整时间/难度或制造测试地形。

本轮修复施工站位被目标程序当成非资源坐标丢弃、`needs_position` 误冷却整个基地、检查住所时丢失站位需求，以及最后屋顶站位到门口的路线穿墙。住所材料与 `StructureSpec` 共用支持集合，已有且核验为打开的门优先关闭。离线假世界由真实 `ShelterSkills`、`PositioningSkills`、`DailySurvivalSkills` 执行，四朝向均完成墙顶与关闭的门；备齐材料的北向案例使用 55 次逐块施工、16 次站位和 1 次放门，共 72 个本地子步，没有 AI 升级。这些是离线执行证明，不是实服造屋完成。

空背包的混合木材回归另发现门材死锁：5 桦木板加 4 橡木板被通用木板总量判断成已满足 6 板配方，实际无法合成任一木门。现在按具体木种补齐门材，采木子步骤也保留该木种需求。库存守恒假世界中，纯橡木链 110 步、混木链 112 步完成；分别采 17/18 根原木，施工消耗 55 板、工作台 4 板、门配方同种 6 板产 3 门（放 1 留 2），最后分别剩 3/7 板。采集/合成由假世界模拟，施工、站位、桌子放置和门使用真实技能；这不是 600 秒内完成的实服保证，也不代表 shelter 目标会强制先做石器工具。

撤退新增树冠下降时对已在危险圈内、始终低于脚底 2.5 格以上的次要射手进行水平不接近判断；圈外禁入、同高度/近战限制及执行前复核仍保留。实服采集的 647 格地形保存为 `tests/fixtures/live_retreat_nine_hostiles.json`，未采集区域按 unknown 处理。落叶层只允许触发相邻方块接触检查，绝不作为实心支撑；须证实实际脚印重叠、支撑顶面高度和净空，并在移动前重新读取。受伤、新敌进入危险圈或已有敌明显逼近时，旧的撤退搜索冷却失效；无变化时仍有 30 秒搜索冷却，近射手时每秒观察一次。未知动作不会因受伤而重放。

实服会话 `be5c7a42a46f`（本机日志 `.test-runtime/daily-20261117T063055Z.stdout.log`）记录 17 次已验证移动，其中 15 次属于撤离中继；曾从树冠走到草地。该轮没有模型请求，也没有采集、制作或建造产出。服务器随后确认 14:32:48 被骷髅逼落、14:33:10 被掠夺者射杀、14:33:46 被骷髅射杀，触发上游死亡冷却并断开。这一轮暴露了落叶边缘误判和受伤不提前结束冷却的问题，不能把自然重生或中继移动算作稳定生存通过。暂停结果现在直接发布 `phase/pause_reason`，即使断线后心跳失败，监控也能显示正确原因。

边缘回退另支持有已验证邻块接触时，直接下降到同列低一格的实心落点，分别检查上层水平段和竖直下降段的净空、所有敌人的最近距离，并重读源支撑与目标，最后验证真实落地。独立下降只算局部恢复，不自动算完整撤离。复核发现无敌 `canopy_escape` 原有首尾威胁检查不足以授权新下降，已将该新增能力限制为 `retreat_from` 并保留反例测试。

中间版本完整离线回归为 **1478 项 / 103.163 秒：1473 通过、5 项实服专用跳过**；加入受伤中断适配后为 **1492 项 / 102.785 秒：1487 通过、5 项实服专用跳过**。命令为 `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests -q`。这些数字早于后续实服反馈修复，不能当作最新源码或实服通过证明。

14:50:48 启动的下一次实服尝试执行了 13 步，其中 3 次已验证下坡移动；14:51:04 在下一次移动中被骷髅击杀，动作保留为 `action_unconfirmed`，暂停后没有重放旧动作。14:51:13 上游再因死亡保护断开。此轮仍没有采集、制作或建造产出，暂停原因已能在断线监控中正确显示；后续恢复须等待上游冷却，并通过 fresh 重观测放弃旧动作意图，不能以重启绕过冷却或修改 pending 文件。

### 隔离普通地图验证（2026-11-17，Asia/Shanghai）

用户明确同意增加普通生成的隔离世界。原存档保留，新世界 `botsleep-shelter-validation-20261117` 使用相同 Leaves 1.21.11 / 官方 API 1.3.14，生存、普通难度；没有给物、传送、改时间或布置地形。游戏端口 `25586`、API `18921`、只读监控 `18931`，账号 `ShelterTestBot`。两个世界共享同一模型串行门禁，各自使用独立检查点和进程清单。

15:14 会话（`bot-20261117T071410Z.stdout.log`）第一次模型响应实际为 `qwen3.6-35b-a3b`，请求路由 `default`。`gather logs=8` 在 **9 个本地子步骤、2 次本地恢复、0 次 AI 升级**后得到 7 橡木原木和 1 桦木原木；随后工作台目标 2 步、木镐目标 7 步完成，包含两次工作台放置失败后换位置，实际工作台在 `[8,71,-11]`。另一采木目标又完成 4 根原木。该会话共 17 次模型响应，不能误说整轮只有一次模型调用；只有第一个采木长任务期间没有追加调用。

同会话还确认清除树叶并落到 y=69 后恢复生产。随后四次圆石目标均未产出：可见石头埋在 y=57–59，当前地面约 y=68，短距地表探索无法证明可达。已补充模型目标说明：木屋执行器负责木料、木板、工作台与门，不以石器、熔炉或燃料储备为前置，重复零产出应调整策略。

15:21 会话新增模型请求为 **0**；夜间完成 25 次撤退移动、11 次树冠恢复，但仍在 15:23:01、15:23:08、15:24:47 三次死亡，随后死亡上限暂停。复活满血不能当作无死亡。15:24:42 官方 API 明确返回因 hurt 终止，BotSleep 只读复核真实落点后报告 `retreat_interrupted`，随后重新观察并选择新撤退；没有追加 stop 或重放旧动作。这验证了已确认中断的适配，但不代表夜间避险已稳定。

15:33 自然白天新会话首次模型选择 `shelter`，真实执行四次只读选址；平坦地面仍因落叶/草判为占用且出口不通过，提前耗尽四次局部失败预算并请求 AI。当时没有施工、完整住所未通过实服验收。后续修复将只读候选否决与真正执行失败分开，并适配经过确认的可替换地表植被；最终结果需以之后的几何和库存证据为准。

原服另修复树冠落点记录：已访问落点再次到达时刷新最近顺序，阻止两格循环。64 步耗尽后只允许显式恢复申请一次新窗口；必须有新鲜完整、安全且同生命代/维度的观察，全局预算仍有余量，pending/unknown 会拒绝。保留排除点、访问历史、累计步数和窗口审计，不自动重启预算。

15:55–16:12 原服新窗口实测保留原 64 步累计值和 17 个访问落点，重新执行 64 次树冠恢复尝试；另有 19 次撤退中继成功，但仍未落地，最终正常耗尽窗口暂停。共 350 个本地安全步骤，新增模型请求和死亡均为 0，最终生命/饥饿 20/20。树冠最近落点去重生效，但多敌撤退仍出现回访，不能据此宣称所有寻路循环或任意树冠脱困已解决。原服已安全登出，监控保留维修状态。

15:55 隔离服新会话实测三次上升 1 格，均由官方移动 API 返回后独立确认稳定落点；合计 22 次定位成功，2 次发现树叶/坡地阻挡在写前拒绝，0 个移动 unknown。住所目标执行 82 次选址（71 个不同中心，11 次跨目标重复），没有合格的完整场地；期间 9 次串行模型响应，没有逐块问 AI。由此修复跨目标负向选址缓存，并加入内部天然土块准备链。16:00 一次采木虽然方块已移除，却未拾取下坡掉落，正确报告 `gather_unverified`；没有把挖掉当作拿到原木。黄昏制作被本地安全规则拦截，16:01 安全登出，生命/饥饿仍为 20/20。

上述台阶与选址版本完整回归为 **1553 项 / 166.383 秒：1548 通过、5 项实服专用跳过**。之后新增的负缓存与土块准备有各自专项回归；土块准备先独立读计划、每步最多一挖、随后重新勘测，不能把离线“准备→首块施工”通过当作实服已建屋。最终全套和实服结果另补，不混用此中间版本数字。

加入跨目标/重启负缓存、内部天然土块准备及其调度后的完整回归：**1592 项 / 160.881 秒，1587 通过、5 项实服专用跳过**，日志为本机 `.test-runtime/shelter-preparation-final-regression-20261117.log`。命令仍为 `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests -q`。172 个受版本管理或待提交 Python 文件 AST 通过，示例/隔离配置有效，`git diff --check` 通过；私有配置、世界、日志没有纳入 Git，mc-agent-api 跟踪源码未修改。准备技能 19 项专项另经独立复审；真实快照缺失邻格时正确拒绝，仍须自然白天补读并做实服验收。

## 原计划被软限制挡住后的续做（2026-11-21）

基线为 `dev-aure 064989a` 加本地改动。Windows / Python 3.12，用 Leaves Java 1.21.11 和官方 mc-agent-api 1.3.14 启动独立测试存档。用控制台在靶场准备站位、材料和时间，以固定工具调用响应复现拦截时机，实际方块和库存通过游戏 API 核验。

| 场景 | 预期与实测 |
| --- | --- |
| 模型返回采木目标前入夜 | `sleep_policy: strict` 下继续同一目标。最终轮原地挖除 1 块橡木原木，背包净增 1，目标 `completed`，共消费 1 次固定模型响应。 |
| 原有制作目标在低血时受阻 | 独立实心落脚点周围无可用觅食路线。生命 6、饥饿 15 时原地制作木板，净增 4，目标 `completed`。 |
| 模型返回原子制作前入夜 | 原地执行原 `craft_item`，木板净增 4，保留原始工具调用反馈。 |
| 夜间采木目标旁出现岩浆块 | 返回 `safety_changed`，`executed=false`，原木保持，检查点无 `pending`。 |

前两轮采木出现方块已挖除、掉落未入包。掉落离开原地拾取范围时仍返回 `gather_unverified` 并保留方块与掉落证据。测试验证了隔离实服的单步状态变化和目标反馈，真实模型推理及长期比赛运行未纳入本次。测试机器人登出，临时服务保存后退出。

最终代码关闭实服开关后运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`，共 1561 项，1556 通过、5 项跳过。回归覆盖同一目标的多步续做、既有低血开局、延迟入包、执行前发现敌情，以及未知写入保留 `pending`。

## 掉落物与投眼回收（2026-11-21）

在独立临时 Leaves 1.21.11 存档、API 1.3.14 上验证：普通掉落物移动后延迟入包会在短暂稳定窗口内重新读库存并成功确认；末影之眼投掷采样完成后，先等待新眼实体消失/掉落实体落到实心支撑，再通过无敌人走廊的 `collect_drops` 拾取，背包从投掷后的 0 恢复到 1。旧掉落不会被误认，多只新眼/状态变化会放弃回收。临时 API、游戏服和测试账号已退出；原有 G:\ww 进程未修改。定向离线回归 159 项通过。

## 赛事计分项计划覆盖与新增工具路线（2026-11-21）

基线为 `dev-aure 064989a` 加本地变更；规则 JSON 记录的 SHA-256 与本机上游 v2 草案一致。Windows / Python 3.12，`BOTSLEEP_RUN_LIVE_TESTS=0` 下运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`：1553 项，1548 通过、5 跳过。示例配置与 `git diff --check` 通过。

回归核对 99 个可能计分项没有遗漏、重复或混入不计分项：13 项有工具路线，86 项只有不可选的蓝图；条件 override 不会解锁缺失能力。新增用例验证钻石和钻石靴候选门禁、铁级镐采集路径的既有覆盖、钻石靴材料净变化、岩浆桶目标进入后才向默认模式开放取液工具，以及弓弩目标根据武器和敌情选择。模拟装入岩浆并未给分；仅服务端证据改变分数。**未运行实服**，不能把新增路线或未接入蓝图算作比赛完成。

## 已持有骨头转骨粉（2026-11-21，未提交改动）

基线 `dev-aure 064989a`。Windows / Python 3.12，禁用实服用例；骨块保护加入前，全套 1546 项，1541 通过、5 跳过。最终版定向回归 `test_autonomous_tasks`、`test_task_harness`、`test_combat`、`test_llm_planner` 共 200 项通过：有骨头原地制作、只认背包增量、缺料不追掉落、有骨块不选择歧义配方，且原生目标调用只反馈一次。实服未运行，验收见 [C01](COMBAT_LIVE_TEST.md)。

## dev-aure 整合基线（2026-11-21 核对）

`dev-aure 064989a` 已包含 `origin/main 27b11d9`。整合后的代码此前在 Windows / Python 3.12、`BOTSLEEP_RUN_LIVE_TESTS=0` 下运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -q`，共 1543 项，1538 通过、5 跳过；示例配置校验通过。本次核对没有改运行代码或重新运行测试。Starter 反击和脱险恢复仍待按 [人工实服手册](COMBAT_LIVE_TEST.md) 验收，不用下文和平难度压测代替。

## Starter 本地自保（2026-11-19）

基线为 `dev-aure 9febf5b` 加本次自保改动。Windows / Python 3.12，设置 `BOTSLEEP_RUN_LIVE_TESTS=0` 后运行 `py -3.12 -X utf8 -B -m unittest discover -s tests`。共 1470 项，1465 项通过，5 项实服专用跳过。新增回归覆盖孤立僵尸单击、武器等级选择、挥击前新增威胁、撤退冷却优先、装备观测失败保留撤退证据、已知失败可重新规划以及未知攻击保留 `pending`。模拟反击全程零模型请求。实服验证待进行。

主线历史复核：2026-11-19（Asia/Shanghai），`develop-tianya/ai-iron-diamond-loop`（合入 `origin/main cab309d` 并包含该分支提交 `e76597b`～`46bae7e` 及当时的文档交接更新）。

## 浅水脱困、多炉批炼与树冠/侦察阻塞修复回归（`e338ea7`、`062d8ef`、`f1d9fe6`）

在 `v2` 与 `v3` 两轮 9 Bot 并行实服暴露出非深矿水域卡死、单炉/逐锭 `smelt_collect(1)` 轮询拖慢、高树干树冠死循环及 `scout` 原点冷却阻塞后，连续完成两轮靶向修复并进行了干净世界 9 Bot 并行验证：

- **Sprint 2 修复（`e338ea7`、`062d8ef`）**：
  - **非深矿河岸脱困（`water_escape`）**：`skills/survival.py`、`core/daily_policy.py`、`core/local_recovery_runtime.py` 与 `core/survival_harness.py` 新增内部安全技能 `water_escape`，在 `in_water=True` 时优先上浮换气、扫描并登岸干燥地面；`water_recovery` 限制 24 步与停滞退避，离开水域立即清理。
  - **双/三炉并行烧铁与前置石镐保护**：`core/autonomous_tasks.py` 与 `agent/daily_survival.py` 在 `raw_iron >= 8 / 16` 时部署 2～3 座熔炉，优先扫描并启动全部空闲熔炉再等待；`raw_iron` 深矿前按可用圆石与石块补充至多 3 把 `stone_pickaxe`；`_run_task_deep_mine` 对 `diamond` 跳过浅层地表洞窟直接下探（保留深层溶洞子图）；`DAILY_SYSTEM_PROMPT` 收紧为钻石前跳过 `stone_axe`/`stone_sword`/`iron_axe`/`iron_sword`。
  - **树冠雪层与陡坡树干列冷却**：`skills/survival.py` 将薄雪 `"snow"` 纳入 `RETREAT_PASSABLE`；`core/autonomous_tasks.py`（修复 `(*PLANK_NAMES, *LOG_NAMES)` 元组拼接）与 `core/autonomy_runtime.py` 对寻路失败的原木排除整根 `(x, z)` 树干列并优先低高差树木。
- **Sprint 3 修复（`f1d9fe6`）**：
  - **批炼采集合并（消除 1 锭/次开窗刷屏）**：`agent/daily_survival.py` 的 `_smelt` 在熔炉仍 `burning=True` 且 `input.count > 0`、输出 `< 6` 时延后采集并等待 `10s`（全部燃烧结束或 `output >= 6` 时整批收取）；`core/autonomous_tasks.py` 的 `_smelt` 计入原木折算木板燃料（`4 * logs`），允许仅持原木时立即放置第 2/3 座熔炉并在无煤时一次转换 8 块木板。
  - **`scout`/`nether_portal` 原点冷却豁免与地下工作台防跑偏**：`core/autonomous_tasks.py` 豁免 `scout_surface` / `nether_portal` 占位 `origin` 坐标的 `blocked` 校验（修复海岸开局首次 `scout` 即报错 `selected_target_is_cooling_down`）；地下合成若近处已有被阻塞工作台则不再触发远距 `scout_logs`。
  - **高树干 4～5 格安全落差与树干僵局释放**：`skills/survival.py` 的 `canopy_escape` 在常规 `0..-3` 与清叶/中继均无解且 `health >= 16` 时启用 `-4..-5` 格纯实体地面脱困兜底；`core/local_recovery_runtime.py` 在同一 `RETREAT_TRUNKS` 木干位置连续 3 次返回 `unsafe` 时自动释放树冠锁定交回模型寻路。

### 离线回归与静态检查（合入 `origin/main cab309d` + `f1d9fe6` 及本次文档交接基线）

- Python 3.13.7 离线全套（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'; .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q`）：在合入 `origin/main cab309d` 后实跑 **1530 项 / 68.763 秒：1520 通过、10 项跳过（2 项 `test_cave_matrix` 与 3 项 `test_speedrun_portal` 实服专用跳过，5 项 `test_stronghold.EngineTests` 因未安装 ninjabrain JAR 跳过），`OK (skipped=10)`**（仅改文档后将在最终提交前复跑核验）。
- `compileall -q core skills agent scripts tests`、`main.py --check-config`、`git diff --check` 均通过；相邻 `mc-agent-api` 保持零本地修改。

### 干净世界 9 Bot 并行压测对比（`multi_20261119_v3` @ `062d8ef` & `multi_20261119_v4` @ `f1d9fe6`）

两次测试均在同一本地 Leaves 1.21.11（`difficulty=peaceful`、每次开测前重置 `world*`）、9 个独立 `mc-agent-api`（`18901..18909`）、共享本地串行 `ModelRequestGate`、单 Bot 40 分钟（`2400s` / `768` 步）预算下完成，全部 **0 死亡、0 内部报错锁死、9/9 正常 `rc=2` 退出**。

#### 轮次 v3（`multi_20261119_v3`，`062d8ef`，最小出生间距 `1657.0` 格）

| Bot | 出生点 | 步数 / 死亡 | 关键进展与指标 |
| --- | --- | --- | --- |
| **Bot 1** | `[166.5, 127.0, 209.5]` | 122 / 0 | `logs 274s` → `stone_pickaxe 711s` → `furnace 734s` → `raw_iron 2050s (3)` → `iron_ingot 2145s (3)` |
| **Bot 2** | `[2019.5, 75.0, -19.5]` | 498 / 0 | `[2021.6, 73.0, -19.5]` 金合欢树干无 `-3` 内落脚点，触发 `canopy_escape` `unsafe: 124` + `waits=370` 耗尽时间 |
| **Bot 3** | `[-1994.5, 102.0, 9.5]` | 131 / 0 | **`24 raw_iron 1430s`** → `24 iron_ingot 1495s..1811s` → `bucket 1832s` → `shield 1883s` → `3 iron_pickaxe 1908s` → `1925s (32.1m)` 起切入 `gather(diamond, 3)`，于 `Y=-54` 采 `244 cobble + 59 cobbled_deepslate` |
| **Bot 4** | `[26.5, 64.0, 2011.5]` | 125 / 0 | `logs 81s` → `stone_pickaxe 655s` → `furnace 1411s` → `6 coal`（缺铁未炼出） |
| **Bot 5** | `[-230.5, 96.0, -1881.5]` | 84 / 0 | `logs 68s` → `stone_pickaxe 265s` → `9 coal (surface_caves:target_reached 413s)`；洞内 `craft(furnace)` 因地表工作台冷却反复触发 `selected_target_is_cooling_down` 5 次 |
| **Bot 6** | `[3989.5, 85.0, 31.5]` | 194 / 0 | 部署 **3 座熔炉**，获取 `8 raw_iron 2252s` → `7 iron_ingot 2321s` → `bucket 2378s` |
| **Bot 7** | `[2030.5, 119.0, -1993.5]` | 183 / 0 | 浅洞 `surface_caves` 18.9m 内直采 **`24 raw_iron`**（峰值 `29`），**2 炉** `1156s..1636s (480s)` 炼得 `29 iron_ingot` → `3 iron_pickaxe 1793s` → `1804s (30.1m)` 切入 `diamond`，于 `Y=-54` 采 `310 cobble + 108 cobbled_deepslate` |
| **Bot 8** | `[-2039.5, 63.0, 1892.5]` | 72 / 0 | 海岸开局 **`water_escape` 8/8 成功登岸**（0 水域卡死）；无树海滩 `scout` 因原点冷却触发 `selected_target_is_cooling_down` |
| **Bot 9** | `[-1884.5, 64.0, -1782.5]` | 101 / 0 | `17 raw_iron 1101s (18.4m)` → **2 炉** `1157s..1478s (321s)` 炼得 `17 iron_ingot` → `3 iron_pickaxe 1630s` → **`1642s (27.4m)` 切入 `diamond`**，于 `Y=-54` 采 **`321 cobbled_deepslate + 107 cobblestone + 4 redstone + 8 lapis + 5 coal`**（超时前尚未撞见钻石矿脉） |

#### 轮次 v4（`multi_20261119_v4`，`f1d9fe6`，最小出生间距 `1792.7` 格）

| Bot | 出生点 | 步数 / 死亡 | 峰值资源与里程碑（含 Sprint 3 修复验证） | 终态与地形原因 |
| --- | --- | --- | --- | --- |
| **Bot 1** | `[27.5, 65, -28.5]` | 67 / 0 | — | 红树林根（`mangrove_roots`）地面无可放置工作站点位，`paused=True (llm_repeated_failure)` |
| **Bot 2** | `[1994.5, 68, 10.5]` | 54 / 0 | `logs 65.2s` → `wooden_pickaxe 150.1s` → `stone_pickaxe 379.0s` → `furnace 502.8s` → `8 coal` | 深矿仅采铜/煤（`0 raw_iron`），模型误反复请求 `smelt` 触发 `paused (budget_exhausted)` |
| **Bot 3** | `[-1990.5, 69, 0.5]` | 103 / 0 | `water_escape` 完成 `4` 次脱困 | 海岸移动后受浅水/对岸寻路反复失败触发 `paused (llm_repeated_failure)` |
| **Bot 4** | `[230.5, 75, 2157.5]` | 81 / 0 | `wooden_pickaxe 183.4s` → `stone_pickaxe 631.6s` → `furnace 778.9s` → **`24 raw_iron` + `2 coal`** | 于 `Y=19` 流水处滞留未完成返程烧铁，`paused (observation_changed)` |
| **Bot 5** | `[-126.5, 71, -2152.5]` | 36 / 0 | `paused=False` | 外部模型端点多次返回 `HTTP 500` 退避重试至 `2400s` |
| **Bot 6** | `[4009.5, 65, 29.5]` | 142 / 0 | `logs 65.3s` → `wooden_pickaxe 132.2s` → `stone_pickaxe 288.4s` → `furnace 338.5s` → **`24 raw_iron 1107.0s`** → **`17 iron_ingot`（2 炉批炼：`smelt_start=4, smelt_collect=5`）** → `bucket 1298.9s` → `shield 1382.3s` → **`iron_pickaxe 1404.4s (23.4m)`** | **批炼加速验证**：`1404.4s..1607.7s (203.3s)` 仅用 `smelt_start=4 / smelt_collect=5` 完成双炉烧制（较 `v3` `321s–480s` 明显压缩），但模型在 `1622s–2385s` 主动绕去 `iron_axe`/`iron_sword`/`coal`/`logs` 未发起 `gather(diamond)` |
| **Bot 7** | `[1996.5, 64, -2015.5]` | 31 / 0 | — | 沙漠出生无木，`paused (llm_invalid_arguments)` |
| **Bot 8** | `[-2248.5, 63, 1774.5]` | 113 / 0 | `logs 98.1s` → `wooden_pickaxe 264.8s` → `stone_pickaxe 501.4s` → `furnace 696.6s` → **`10 raw_iron 963.2s`** → **2 炉 `11 iron_ingot 1084.3s`** → `bucket 2216.5s` → `shield 2246.3s` | 二次深矿获 `24 lapis + 7 raw_copper` 并安全 `on_surface=True` 返程（`paused=False`） |
| **Bot 9** | `[-2103.5, 64, -2077.5]` | 142 / 0 | **树冠脱困（`canopy=6`）恢复** → `logs 127.0s` → `wooden_pickaxe 549.6s` → `stone_pickaxe 710.1s` → `furnace 735.3s` | 摆脱了 `v3` Bot 2 式 498 步树冠死循环；后续入水淹洞穴（低氧）反复挖掘同块石头触发 `paused (llm_repeated_failure)` |

- **v3 + v4 实服阶段结论**：
  - `v3`（3/9 到达 `Y=-54` 采钻：`Bot 3/7/9`）与 `v4`（**0 死亡**、`Bot 6` 双炉批炼将 `17` 铁锭耗时压至 `203.3s`、`Bot 9` 脱出树冠至石器/熔炉、`water_escape` 稳定脱岸）验证了矿洞采铁、批炼合并与树冠/浅水止冻的有效性。
  - **当前未达成项（如实记录）**：40 分钟预算内多地形实服仍为 **`0/9` 获钻、0/9 完成 `nether_portal` 实服搭建**；原因包括（1）`Bot 6` 合出铁镐后大模型主动分心补 `iron_axe`/`iron_sword`/`coal`/`logs` 延误了下探 `Y=-54`；（2）`v3` 下探 `Y=-54` 的 3 个 Bot 于 `27.4m–32.1m` 起步，仅挖得 `59–321` 块深板岩尚未撞见钻石脉；（3）红树林根（`mangrove_roots`）、纯无木沙漠与含水洞穴下模型反复调用同一动作仍是后续提升全地形首小时到达率的主要方向。

---


## 9 Bot 并行多地形实服压测与洞穴优先回归（2026-11-19）

本轮围绕“矿洞/含水峡谷优先 + 洞内冶炼、24～32+ 粗铁批量采炼、石器耐久保护、饱食降级抢占、跨进程串行模型门禁、多 Bot 只读超时/扫描止冻”完成实现，并于同一 Peaceful 世界开展 **9 个独立进程并行实测**：

- **实现与止冻修复摘要（`aedae0b`、`92afc02`、`6093ad9`）**：
  - **矿洞/含水峡谷优先与洞内营地**：`skills/cave_explore.py`、`skills/mining.py` 与 `core/autonomy_runtime.py` 对 `raw_iron`/`coal`/`diamond` 启用洞穴优先阶段（`explore_timeout_seconds: 220.0`、`cave_search_radius=40`、`max_caves=3`），支持水底峡谷在落脚处干燥时入洞、采满 `raw_iron >= 8` 时洞内临时放置工作台/熔炉并把 `iron_ingot` 计入 `raw_iron` 配额，同时将 `raw_iron` 默认采集目标下限提升至 `24`、深层矿井换向采矿；`find_cave_openings` 增加硬超时 `timeout_seconds=15.0`、`max_reads=600`、取消信号检查及径向近优先+地下层优先偏移扫描，避免单洞扫描阻塞。
  - **石器耐久保护与优先级调整**：`agent/llm_planner.py` 延后 `iron_pickaxe` 制作至成批烧铁之后，以规避上游 `mc-agent-api` `/dig` 自动换用背包内高阶镐导致的提前磨损（不修改 `mc-agent-api` 源码）；`agent/daily_survival.py` 在 `food >= 16 && health >= 16` 时下调 `food_reserve`（95 → 35）与 `wood_reserve`（木 ≥ 2 时 65 → 30）抢占并优先输出非储备任务，`core/autonomous_tasks.py` 为狩猎追击增加 2 次失败快速放弃，减少追羊烤肉死循环；自主模型模式下背包已持有 `furnace` 时不再将 `"furnace"` 推上 `active_task_id`，并允许 0 木/无工具且周边无树时重新向不同方向 `scout`（`skills/scouting.py` 旋转航向）。
  - **水域容忍与多 Bot 防锁死**：`core/survival_harness.py` 与 `skills/action_workflow.py` 容忍短时入水（`deep_mine`/`scout_surface` 中 `oxygen > 12`、工作流守卫 `oxygen > 10` 自动上浮）；`core/client.py` 对 `READ_RETRY_ENDPOINTS` 超时不再附加 `action_state="unknown"`，`core/survival_harness.py` 对 `observe` 决策不标记 `uncertain`，避免只读超时引发永久挂起；`agent/brain.py` 将多 Bot 共享 `ModelRequestGate` 等待窗口默认设为 `60.0` 秒（保持全链路严格串行不并发请求模型）；多 Bot 实测为每个 Bot 启动独立官方 `mc-agent-api` 进程（端口 `18901..18909`）以消除单 Node 进程事件循环阻塞。

### 离线回归与静态检查（`6093ad9` 基线）

- Python 3.13.7 离线全套（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'; .\.venv\Scripts\python.exe -B -m unittest discover -s tests -q`）：在 `commit 6093ad9` 实跑 **1481 项 / 73.563 秒：1471 通过、10 项跳过（2 项 `test_cave_matrix` 与 3 项 `test_speedrun_portal` 实服专用跳过，5 项 `test_stronghold.EngineTests` 因未安装 ninjabrain JAR 跳过），`OK (skipped=10)`**。
- `compileall -q core skills agent integrations tests scripts main.py`、`main.py --config config.example.yaml --check-config`、`git diff --check` 均通过；相邻 `mc-agent-api` 工作区保持零本地修改。

### 9 Bot 并行多地形实服压测（`multi_20261119_v2`，commit `6093ad9`）

- **测试环境**：本地 Leaves 1.21.11（`difficulty=peaceful`）、9 个独立官方 `mc-agent-api` 实例（端口 `18901..18909`）、共享本地串行 `ModelRequestGate`、真实模型（日志 `response.model` 实测为 `qwen3.6-35b-a3b`）、单 Bot 预算 40 分钟（`max_runtime_seconds=2400` / `max_steps=768`）；`SleepBot1`～`SleepBot9` 分布于同一世界 9 处不同出生区（最小水平间距 `1969.1` 格，9/9 均为正常超时/步数耗尽退出 `rc=2`，无进程崩溃、无 `v1` 只读超时锁死与 `get_block` 扫描卡死）。

| Bot | 出生点（虚构世界分区） | 步数 / 死亡 | 峰值资源与阶段里程碑（相对开局秒数） | 终态关键库存与观察现象 |
| --- | --- | --- | --- | --- |
| **Bot 1** | `[21.5, 85.0, 1.5]` | 150 / 0 | `logs 37s` → `wooden_pickaxe 291s` → `stone_pickaxe 413s` → `furnace 611s` → `24 raw_iron 1759s` → `24 iron_ingot 2114s` → `bucket 2133s` → `shield 2171s` → `iron_pickaxe 2220s` → `iron_axe 2251s` → `iron_sword 2305s` | 余 `12 iron_ingot` + `2 stone_pickaxe` + 6 原木；两次 `surface_caves` 仅见火把/泥土，`Y=16` 矿井采满 24 粗铁后回地面单炉冶炼 |
| **Bot 2** | `[2002.5, 68.0, 15.5]` | 69 / 0 | `logs 113s` → `wooden_pickaxe 277s` → `stone_pickaxe 424s` → `furnace 569s` → `12 raw_iron 1481s` → `12 iron_ingot 1586s` → `shield 1814s` → `bucket 1849s` | 余 `2 iron_ingot` + `3 stone_pickaxe`；首次 `Y=16` 矿井耗时耗尽预算获 12 粗铁，二轮矿井采得铜矿未及补铁 |
| **Bot 3** | `[-2021.5, 74.0, -18.5]` | 189 / 0 | `logs 47s` → `wooden_pickaxe 345s` → `stone_pickaxe 368s` → `furnace 640s` | `0 iron`；`Y=16` 矿井返程带回 `136 cobblestone`，后续陡坡采木累计 `path_not_found: 53`、`out_of_reach: 27` |
| **Bot 4** | `[-0.5, 63.0, 1970.5]` | 768 / 0 | `logs 100s`（1 原木） | `0 iron`；约 `05:59:41` 落入 `Y=62` 河岸水域 `[17.5, 62.0, 1984.6]`，`in_water=True` 无深矿外自救路由，循环 `wait(1)` 765 步至步数耗尽 |
| **Bot 5** | `[-7.5, 73.0, -2028.5]` | 131 / 0 | `logs 56s` → `wooden_pickaxe 158s` → `stone_pickaxe 361s` → `furnace 421s` → `11 raw_iron 1568s` → `7 iron_ingot 2313s` | 余 `7 iron_ingot + 4 raw_iron`（炉内续炼中）+ `61 raw_copper`；砍树出现 `stalled: 42` 及服务端 `moved wrongly` 告警 |
| **Bot 6** | `[3981.5, 70.0, 27.8]` | 768 / 0 | `logs 68s`（7 原木） | `0 iron`；约 `06:03:06` 落入 `Y=62` 河岸水域 `[4010.0, 62.0, 29.9]`，循环 `wait(1)` 716 步至步数耗尽 |
| **Bot 7** | `[2008.5, 63.0, -2026.5]` | 105 / 0 | `logs 246s` → `wooden_pickaxe 503s` → `stone_pickaxe 610s` | `15 coal + 2 raw_iron`；3 处浅洞探查 `target_reached`（含 7 煤）未见大铁脉，二轮矿井刚采 `2 raw_iron` 触达总预算 |
| **Bot 8** | `[-2028.5, 66.0, 2013.5]` | 122 / 0 | `logs 25s` → `wooden_pickaxe 131s` → `stone_pickaxe 263s` → `24 raw_iron 1167s` → `24 iron_ingot 1505s` → `bucket 1535s` → `shield 1586s` → `iron_pickaxe 1612s` → `3 iron_pickaxe + iron_axe + iron_sword 1814s` → `1839s` 切入 `gather(diamond, 3)` | 终态余 `6 iron_ingot`；该区复用了同一持久化世界中残留工作台/熔炉（`[-1989, 70, 1991]` / `[-1989, 69, 1995]`）；浅洞得 `2 raw_iron` + `Y=16` 矿井 22 粗铁，30m39s 后下探 `Y=-54` 采出 `148 cobbled_deepslate + 101 cobblestone + 4 raw_iron`，40m 超时前尚未见钻石 |
| **Bot 9** | `[-1987.5, 74.0, -1987.5]` | 141 / 1 | `logs 271s` → `wooden_pickaxe 399s` → `stone_pickaxe 591s` | `0 iron`；开局步入深水于 `Y=48` 溺亡，回世界出生点完成石器后触发 `llm_repeated_failure` 6 次 |

- **实服边界与暴露的 3 项主要瓶颈**：
  1. **非深矿河岸/浅水自救缺失（3/9 Bot 受阻）**：`Bot 4`、`Bot 6` 与 `Bot 9` 在地表落水（`in_water=True`）时，因非 `deep_mine` 上下文缺乏主动上浮＋向岸边实体方块登岸的脱离原语，导致原地 `wait(1)` 耗尽步数或溺亡。
  2. **40 分钟内 `0/9` 获钻，速度受串行烧铁与副工具回合拖累**：9/9 均未在 40 分钟内采集到 `diamond` 或进入 `nether_portal` 闭环；且在 600 次只读预算的浅洞扫描下本轮 `surface_caves` 最高仅见 2 粗铁（Bot 8），未在洞内触发 `raw_iron >= 8` 临时营地，主铁源仍依赖 `Y=16` 矿井。单熔炉冶炼 24 铁耗约 `326–343s`、逐轮合成 `stone_axe`/`stone_sword`/`iron_axe`/`iron_sword` 额外消耗模型与采集轮次（如 `Bot 8` 在 `stone_axe`/`stone_sword` 区间 `263s→566s` 与 `iron_axe`/`iron_sword` 区间 `1612s→1781s` 合计耗时 `472s`，近 7.9 分钟），是 `Bot 1` / `Bot 8` 压缩冲钻时间的关键空间。
  3. **陡坡/稀疏林地寻路卡滞**：`Bot 3` 在陡峭地形砍树累计 `path_not_found: 53`、`out_of_reach: 27`，`Bot 5` 出现 `stalled: 42`。

---

历史复核：2026-11-18（Asia/Shanghai），`develop-tianya/ai-iron-diamond-loop`（已提交节点 `db6dbb1`、`28417cf`、`01f22a4`、`8c35c51`、`4eee47e`）。

## 和平模式全新存档实服闭环调测（2026-11-18，Run 1～Run 6）

在本地 Leaves 1.21.11 和平模式（`difficulty=peaceful`）空新存档、`mc-agent-api`（`127.0.0.1:18900`，零本地改动）与真实模型（`qwen3.6-35b-a3b`）环境下共执行 6 轮实服迭代验证（每轮清空 `world`/`world_nether`/`world_the_end` 重生）：

- **Run 1（`live_20261118_1`，commit `496d1a8` 基线）**：开局树顶 `[2.5, 88, -1.3]` 触发 3 格安全 `canopy_escape` 成功脱困并在 ~5 分钟完成基础石器；随后暴露 `craft(stone_pickaxe)` 重复制作 24 把及深矿遇到含水层时 `_wf_deep_fishbone` 掘顶卡死（修复于 `db6dbb1`）。
- **Run 2（`live_20261118_2`，commit `db6dbb1`）**：彻底消除重复石镐循环，且夜间无床状态下继续正常推进；第 126 步 `gather_resource(deep_mine)` 因 `discover_and_explore_caves` 在守卫超时后读取背包触发未捕获 `WorkflowStepError("timeout")` 并经 `_uncertain_boundary` 漏出导致 `error_code="internal"` 与 `paused=True`，同时暴露 `craft(furnace)` 与表层泥土采石零产率问题（修复于 `28417cf`）。
- **Run 3（`live_20261118_3`，commit `28417cf`）**：20 步树冠脱离、全套石器、单次熔炉部署、烧炭与火把一次完成；`gather(coal)` 穿过浅洞探查并下探 `Y=28` 后因仅带 1 把石镐耗尽触发 `no_pickaxe` 安全返程带回 105 圆石；随后因 `SurfaceScoutSkill` 将 16 格内自建工作台/熔炉计入结构及工具目录未屏蔽 `scout`，引发 `scout` 连续调用 17 次及 `coal` 缺备用石镐（修复于 `01f22a4`）。
- **Run 4（`live_20261118_4`，commit `01f22a4`）**：10.5 分钟完成木/石套、27 圆石、3 煤与单炉部署并烤熟羊肉；离开原基地 24 格后受 `daily_tasks.furnace` 影响反复用 `craft_item(furnace)` / `craft(furnace)` 误图放置，随后于 `8c35c51` 在 `agent/llm_planner.py` 硬拦截持炉重复合成并在 `DAILY_SYSTEM_PROMPT` 强化铁器优先级。
- **Run 5（`live_20261118_5`，commit `8c35c51`，45 分钟 / 205 步完整跑完，37 轮模型调用 / 规避 160 次调用）**：**零崩溃、零重复工具/熔炉循环**，完整跑通新档前中期闭环——`scout` 仅执行 1 次并退场 → 约 8 分钟完成全套石器与单炉合成 → 约 13.5 分钟（`06:22:39Z`）完成首次 `Y=16` 深矿带回 `7 raw_iron` 并炼出铁锭 → 约 17.5 分钟（`06:26:57Z`）合出首把 **`iron_pickaxe`** → 后续自主再下矿带回 `8 raw_iron`，于 ~26 分钟（`06:35:25Z`）与 ~37 分钟（`06:46:28Z`）依次合出 **`iron_axe`、`iron_sword`、`shield`、`bucket` 与补充 `iron_pickaxe`**。最后 7 分钟受 `daily_tasks.fuel_reserve` 诱导转去烧木炭与无效 `smelt(copper_ingot)` 直到预算耗尽，未继续切入 `iron_armor` 与 `Y=-54` `diamond`；已在 `4eee47e` 收紧提示词跳过 `fuel_reserve` 直切铁甲/采钻。
- **Run 6（`live_20261118_6`，commit `4eee47e`，45 分钟 / 150 步）**：实服仍暴露两项待继续打磨的问题：（1）第 39 步（`07:13:00Z`）`coal` 深矿在 `[-13.5, 46, 30.5]` 落入水淹洞穴且 `recover` 无已验证脱离路径，于 `07:14:44Z` 溺亡后自动重生；（2）重生后重做木镐并完成 30 格圆石矿井（第 136 步）返回地表落入云杉树冠 `[36.5, 70, 3.5]`，第 137–150 步在树冠放置工作台连续失败并在清除 2 块树叶后因重复调用 `run_survival_task(craft, stone_pickaxe)` 触发 `llm_repeated_failure` 暂停至 45 分钟超时。
- **当前实服边界结论**：新存档从空手到 **`iron_pickaxe` + 全套铁器（铁镐/铁斧/铁剑/盾牌/铁桶）与深层分层 `Y=16` 采铁安全返程**已在 Run 5 完整实服跑通；受 Run 5 后期燃料支线与 Run 6 溺亡/树冠 `llm_repeated_failure` 影响，**`iron_armor` 实服穿戴闭环与 `Y=-54` 真实提取钻石**仍仅由离线单元测试覆盖，尚未在无人工干预的单一新存档实服中完整闭环。

## 装备副手、树冠/夜雨解锁、沙漠取木、200 格前向侦察与阶段决策回归（2026-11-18）

围绕和平模式开局体验、沙漠适应性、装备穿戴与大模型阶段接管完成了下列实现与离线验证：
- **装备与副手管理**：新增 `skills/equipment.py`（`EquipmentSkill`，与 `ContainerSkill` 同层 `WorkflowGuard` + `SkillResult` + 断线 `unknown` 契约），统一管理 `head`/`torso`/`legs`/`feet`/`off-hand`/`hand`（含 API `armor.chest` ↔ `torso` 映射与最佳防具/盾牌自动穿戴），`iron_tools`/`iron_armor` 内部直接联动 `equip_loadout`。
- **树冠脱困、夜/暴雨解锁与沙漠支撑**：`core/config.py` 与 `config.example.yaml` 默认启用 `survival.sleep_policy: "opportunistic"`，`core/daily_policy.py` 与 `core/autonomous_tasks.py` 不再因白天雷暴或无床夜晚硬阻塞生产工作（仅在已有近床/安全庇护所内或 `sleep_policy="strict"` 时阻塞）。`skills/survival.py` 扩展 `sand`/`sandstone`/`terracotta`/`gravel` 等自然地形支撑，将 `dead_bush` 加入 `GATHERABLE`（空手采集可零掉落完成并优先用于沙漠凑木棍），并放宽健康状态下高树冠（`-12 <= dy <= 2`）、3 格安全落差与同层树叶开路。
- **200 格前向低耗侦察与 Stage-Gate 决策**：新增 `skills/scouting.py`（`SurfaceScoutSkill`）在不改动 `mc-agent-api`（`find_blocks radius<=64`）的前提下从出生点单向推进多航点（覆盖 ~200 格跨度），发现结构/绿洲原木立即早停、无果或体力下降果断放弃；更新 `agent/llm_planner.py` 快照与 `DAILY_SYSTEM_PROMPT`，在 `scout` 结束及铁阶段完成后交还大模型自行决断做铁甲还是找钻石。
- **离线验证与边界**：全部改动完成后最终完整回归结果为：**1453 项 / 67.987 秒：1443 通过、10 项跳过（2 项 `test_cave_matrix` 与 3 项 `test_speedrun_portal` 实服专用跳过，5 项 `test_stronghold.EngineTests` 因未安装 ninjabrain JAR 跳过），`OK (skipped=10)`**，命令为 `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v`。`compileall -q main.py agent core skills debug integrations`、`main.py --config config.example.yaml --check-config` 及 `git diff --check` 均通过；相邻 `mc-agent-api` 零改动。因调整 `sand` 至 `SurvivalSkills.SUPPORT`，同步将 `tests/test_survival_skills.py` 中“拒绝非支撑地面”用例中的替代方块由 `"sand"` 更新为 `"glass"`（上方落沙危险检测保持不变）。当前尚无新的实服开局（树顶/沙漠/完整铁甲+钻石）复测结果。

---

历史复核：2026-11-17（Asia/Shanghai），`develop-tianya/ai-iron-diamond-loop`（commit `e76597b`，基于 `origin/main 9018f76`）。

## AI 自主铁套/钻石闭环与矿井优化回归（2026-11-17）

本轮围绕“出生开局 → 铁镐/铁套 → 钻石闭环”与效率/防卡死优化完成了离线实现与分阶段实服调测：
- **策略与规划**：`agent/tools.py`、`agent/llm_planner.py` 与 `core/autonomous_tasks.py` 新增 `diamond` 采集及 `diamond_pickaxe`/`diamond_sword`/`diamond_axe`/`diamond_hoe` 合成目标，保留 starter 9 / daily 35 / competition 40 目录上限。
- **开局与采矿速度优化**：`logs` 采集优先可达主干（`dy <= 2.1`）并过滤树冠高处原木；`raw_iron`/`coal` 采集开启近处矿洞优先探查（半径 24、最多 2 处，单洞超时 65s）后再切换阶梯矿井；`raw_iron` 直下 `Y=16` 峰值矿层。
- **背包与熔炼修复**：`core/client.py` 封装 `/drop`，`core/autonomy_runtime.py` 在深矿前或背包满时主动丢弃花岗岩、闪长岩、安山岩、深板岩圆石、凝灰岩、沙砾、粗铜、多余圆石等杂物（仅附近已有箱子时入箱）；`skills/daily_survival.py` 修复高 2 格熔炉观察距离与 `inspected_furnace` 单步交接，避免反复 `inspect_container`。
- **矿井安全与溶洞防卡死**：`skills/mining.py` 对矿井入口 `_wf_prepare_entry` 与阶梯前移增加精确站位与脚下实心核验、`corridor_only` 跳过冗余工作站开挖、`_wf_deep_fishbone` 增加溶洞多向岩石优先级转向与 24 次转向预算，以及 `_retreat_downsampled` 连续 2 次卡滞即提前交由 3D 寻路返程。

- **离线回归（`e76597b` 基线）**：**1440 项 / 67.756 秒：1430 通过、10 项跳过**，静态检查全通过；相邻 `mc-agent-api` 工作区零改动。
- **实服阶段验证与未闭环阻塞说明**：Run 4（`iron_pickaxe ~17.2m`）、Run 7（`iron_pickaxe ~25m` 有效 21–22m 随后 `8 iron_ingot`）、Run 10 / Run 12（下探至 `Y=-5` 并安全返回地表 `[-125.7, 63, 412.5]`）；后因本地 MC 服务端离线未在本节点运行整程铁甲/采钻基准，当时标注未完待续。

---

## main 与 dev-aure 本地集成（2026-11-18）

基线为 `main 9018f76` 与 `dev-aure 4e0a59e`。沿用主线 `canopy_escape` 和自主任务控制器，不保留并行下降或调度实现。选择性迁入赛事候选投影、单工具请求约束、只读日志补看；可选本地开局复用同一 `starter_tools` 任务入口。

Windows / Python 3.12.10，禁用实服用例后运行 `py -3.12 -X utf8 -B -m unittest discover -s tests -v`：**1457 项，1452 通过、5 项实服专用跳过，191.625 秒**。合成卡树场景沿主线恢复落到 Y=88、未请求模型、无残留 pending。赛事全目录仍用于本地评估；模型已验证只收到阶段候选或活动任务详情。示例配置及本地既有配置均通过 `--check-config`。

合并前主线 `9018f76` 曾在本地真实服务器从 Y=92 经 7 次移动下到 Y=88 草方块，生命/饥饿维持 20，未请求模型；该测试与此次合并后的离线回归是两次独立验证。合并版本未请求真实模型或重跑实服。

---

历史合并复核：2026-11-17（Asia/Shanghai），`main 02343f9` + `develop-tianya/shelter-workflow 39afec8`，在独立 main 工作区合并。下方两侧分支的历史日志与实服记录保留，不替代上述验证。

## shelter-workflow 合并取舍与回归

| 重复或交叉部分 | 合并后的实现与理由 |
| --- | --- |
| 住所规划与施工 | 采用共享 `StructureSpec` 四方向蓝图；保留 main 的单步/有界批量施工、真实库存和几何验收。默认 north 兼容旧检查点，床/箱子/入口随方向旋转，方向写回 `base_project` 并在下一轮重新观察。 |
| 领域常量、注册和退避 | 采用 `core.domain`、`SkillRegistry`、`RetreatController` 去重；完整保留自主目标、战斗、桶类和树冠/觅食恢复。starter/daily/competition 仍为 9/35/40，危险目的地检查不误拦截战斗目标。 |
| 模型与长任务 | 保留 main 的一次模型授权、多子步执行、按任务收窄修复目录及串行模型门禁；独立深矿/洞穴工作流没有自动接管 daily。 |
| API 与实例管理 | 保留 API 1.3.14 断线未知语义和原参数兼容；吸收实例锁、只读 `botctl`、显式会话复用。只读重连最多一次并共用原截止时间；开窗和写入不重试。competition 默认仍登出。 |
| 结构/矿井/门户未知结果 | 未知写入跨子流程立即返回，不能换站、新建 guard 返程、追加搭柱或姿态清理；有 journal 的矿井入口须保存动作意图，未知结果阻止自动续跑。 |
| 容器与导航 | 独立容器保留批量能力，四公开入口统一返回未知 `SkillResult`；开窗按副作用记账，缺数据不当空，没有足量产出不宣称熔炼完成。导航安全中止不作为几何障碍吞掉，返程须实际到达。 |

新增回归涵盖旋转住所 native call→检查点→新观察、主线战斗反馈与即时退避、实例/退出默认、客户端超时预算、工作流跨层未知传播、容器真实产出及两项洞穴实服测试的离线隔离。首次全套发现战斗目标被误当生产危险目的地拦截，已修正而非放宽原有测试断言。最终完整回归 **1425 项 / 124.967 秒：1420 通过、5 项实服专用跳过，`OK (skipped=5)`**，命令为 `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests -v`。159 个 Python 文件 AST、两个入口的示例配置检查及 `git diff --check` 均通过。

新增分支的离线矿井/洞穴测试原先会创建默认 `MemoryEngine` 并写入受跟踪的历史记忆文件；合并时改为显式注入测试替身，生成的记录已恢复，未纳入提交。全套通过后仅调整这三份测试的记忆依赖注入，相关 41 项用例另以默认记忆构造器拒绝调用的方式验证隔离，全部通过。

本次仅离线测试及本地假服务，不登录游戏、不请求真实模型，不使用 RCON、不更改原存档。洞穴/门户实服用例显式跳过。新分支中的独立 3D 记忆和缓存不代替主线新鲜观察；持久化应注入包含服务器、账号、world_id、dimension 的 `VoxelWorld3D.for_runtime(...)`，便利参数的默认作用域不能作为跨世界隔离保证。普通地图下的深矿返程、完整建屋与完整生存仍需后续实服验收。


## main 分支历史验证

最近复核：2026-11-16（Asia/Shanghai），源码基线为 `dev-ink 402cc50` 上的当前未提交修改，包含目标程序、动态模型工具路由及既有狩猎/战斗改动。进程状态只对下述采样时间有效。

## 树冠与骷髅避险的实服回归（2026-11-16，后续轮次）

本轮继续使用原普通世界、官方 API 和串行模型门禁，只修改 BotSleep。修复包含：脚下支撑的新鲜观察、逐步树冠中继、原木顶部识别、单叶开口、最多 1.5 秒的只读落稳确认、多敌人退避、低血量觅食死锁与受限生产目标，以及 `operator_goal` 和对应动态请求目录。API 的死亡标记可能为空，因此本地生命序号也参与恢复证据失效处理。

17:19 会话的真实日志中有 35 个非等待动作、1 次成功清叶、8 次经落稳确认的移动，`LLM_REQUEST=0`。其中 17:21:43 清除 `[5,121,5]`，下一轮到达 `[5.5,121,5.4]`，生命/饥饿保持 6/17；这证明了内部清叶和重新观察后的移动，没有证明已经到达地面。随后服务器于 **17:25:36** 记录 `SleepTestBot was shot by Skeleton`，暴露单敌方向策略会靠近另一射手的问题。未知动作保持 pending，开发期间机器人登出，监控继续运行。失败证据没有删除，也不能把自然重生的满血当作成功避险。

之后补上多敌退避、上台阶出口、生命序号失效、威胁消失后的完整观察与恢复、监控状态新鲜度及生存主循环调度。最终离线检查为 **1263 项 / 27.899 秒，1260 通过、3 实服专用跳过，`OK (skipped=3)`**，命令为 `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests`；128 个 Python 文件 AST、示例配置与 `git diff --check` 均通过。两份真实地形提炼为 `tests/fixtures/canopy_progressive_exit.json` 与 `canopy_trunk_exit.json`，离线地形可达性不代替实服当前视线、敌人和库存证据。

后续 17:47 会话仍发生蜘蛛和骷髅击杀，API 的 5 分钟死亡循环冷却没有绕过；17:57 会话暴露健康状态下仍沿用短观察、无法确认威胁消失的问题。修复后 **18:02:49** 读到脚下 `stone [-3,115,9]`，记录 `RETREAT_THREAT_CLEARED mode=solid_footing` 并恢复正常调度。这个地面状态发生在先前自然重生之后，不能算作从最初树冠无伤脱困。

**核心生产验收（18:09–18:10）**：`default` 路由只请求一次，实际响应 `model=qwen3.6-35b-a3b`，授权 `run_survival_task(task=craft,item=wooden_pickaxe,count=1)`，任务 `task-1794823753312-1`。程序完成 **12 个子步骤（10 成功、2 已知失败）**：实际采集 3 根橡木原木，制作木板、木棍和工作台；两次工作台放置被判不安全后换候选，在 `[-7,119,9]` 放置成功，最终制作木镐。18:10:00 记录 `TASK_COMPLETED`，`local_recoveries=2`、`ai_escalations=0`。新鲜库存为木镐 1、木板 3、木棍 2，生命/饥饿 20/20。目标执行期间 **0 次额外模型请求**，原始 call ID 仅有一次工具结果和一次任务反馈；下一次正式请求带上该配对结果且模型正常响应。木料数量按木镐及工作台前置需求计算，没有测试采集 16 根或更大批量。

后续模型选择圆石 8，程序先完成 8 次有界探索，仍未找到安全采集候选才报告 `needs_ai`。修复规划当时因全量工具目录导致 52580 字节超过 48000 上限，**没有发送 HTTP 请求**，最终暂停。现已按任务与新鲜证据收窄原子修复目录；预算回归中相同上下文由全目录 48188 字节减至 30161 字节，仍保留当前状态和最近原生反馈。126 项相关测试通过并已重启加载；最新会话处于夜间本地等待，实际修复模型请求仍待后续白天验证，不能说圆石目标已经完成。

本机忽略目录中的原始证据：`.test-runtime/daily-20261116T091915Z.stdout.log`、`tree-recovery-validation-20261116.json`、`canopy-live-second-watch.json`、`canopy-live-third-watch.json`；生产日志为 `daily-20261116T100817Z.stdout.log`，独立汇总为 **`autonomy-one-request-live-20261116.json`** 与 `production-live-fourth-watch.json`。监控累计计数包含旧检查点，本次请求数按当前会话日志核对。最终源码还补齐了已发写入动作的 `executed` 标记；旧日志未回写，生产成功以实际库存与方块变化为证据。

本轮仅为传达用户验收目标而新增私有配置的 `survival.operator_goal`，模型凭据与服务地址未改变；相邻 mc-agent-api 跟踪文件及原有 lockfile 未修改。没有给予物品、传送、调整世界时间/天气、召唤实体或用管理命令布置地形。机器人正常采木、挖路和制作产生的变化保留在原存档中。18:23 采样，最新机器人已加载修复、满血满饥饿持有木镐，监控继续开启；此前夜间死亡记录不被本次生产成功覆盖。

## 目标程序与减少模型调用（2026-11-16）

`run_survival_task` 已连接原生模型协议、持久化检查点、逐步执行与实时面板。默认正常 daily 请求只有 6 个目标/安全工具，competition 为 11 个；完整能力目录仍为 9/35/40。目标遇到 `needs_ai` 时最多接受两次生产原子修复提案，之后收回该授权，不能因旧失败快照长期退回逐步模型规划。详见 [AUTONOMOUS_TASKS.md](AUTONOMOUS_TASKS.md)。

| 检查 | 本轮结果 |
|---|---|
| `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests -q` | **1090 项 / 29.281 秒：1087 通过、3 实服专用跳过，`OK (skipped=3)`**。 |
| 目标控制器 | 35 项专项：4 类资源、常用配方前置、熔炼等待/收取、换目标/清叶、有限探索、未知结果、生命周期与终止边界。 |
| 真实 harness/skills + 内存游戏 | 17 项专项：混合木头净增 4 只调用一次模型并最终配对一次反馈；空背包到木镐；炉子连续等待无重复投料或模型请求；路径失败换目标；进食/撤退抢占恢复；unknown/restart 不重放；全局预算/死亡上限结清反馈；最后允许子步恰好完成时仍如实 completed。 |
| 模型工具路由 | 21 项专项：正常日常 6 / 赛事 11 个实际请求工具；隐藏的原子提案拒绝并有界格式修复；每目标最多两次原子修复；unknown 不解锁；关闭 autonomy 保留单步模式。旧原子协议测试显式关闭 autonomy，新目标集成保持默认开启。 |
| 监控 | 新增 8 项专项；任务快照、未知值、脱敏、重复事件与实际页面脚本渲染覆盖。没有浏览器视觉验收。 |
| 配置与语法 | 示例配置有效；当前 117 个 Python 文件 AST 解析通过；`git diff --check` 通过。 |
| 修改范围 | 仅 BotSleep；相邻官方 API 跟踪文件无修改，原未跟踪 lockfile 及私有模型配置 SHA-256 与本轮前一致。 |

内存游戏测试会实际扣除材料、放置工作台、改变方块/背包/熔炉槽位，不以固定成功回包替代产出；这些仍是离线证据，不等于 12 类目标均已在真实普通地图验收。

实服首轮验证发现仅在提示词中建议长任务仍会被模型忽略：15:36 的进程继续返回 `move_to/clear_foliage`，低血量清叶被正确拒绝。因此增加按阶段限制实际工具目录及当次解析白名单，安全停止旧机器人后于 **15:44** 重新启动新版；仍使用原世界、官方 API 与本机只读监控，没有为测试给予物品、传送、改时间/天气或生成地形。最终实服观察见下方补充记录。

### 新版实服观察：15:44–15:50

最终进程使用新动态工具路由启动；到 **15:50:03**，真实只读监控完整保留本次会话事件 `seq=1..459`，累计完成 **54 个本地循环，新增 `LLM_REQUEST=0`**。这一时段实际处于夜间/近敌应急，不是采木目标。日志证实一次撤退移动（约 0.8 格、relay 未完成），随后被僵尸击杀并自然恢复；此后树冠周边安全落点不足，程序有界搜索、冷却和复查，没有调用模型重复规划退路。

白天采样：机器人 `[-4.1,124,5.7]`，生命 10、饥饿 17、附近骷髅约 7.1 格，`ready/alive=true`、未暂停、`pending=null`。服务器/API/机器人/监控保持运行，游戏 `127.0.0.1:25585`，面板 `http://127.0.0.1:18930`。没有后端异常输出。**本轮实服证实本地应急不依赖模型；没有证实新版生产长任务实际采集或制作成功。** 树冠路线与附近威胁仍是实服阻碍，不能用离线产出替代这个结论。

面板 `model_planning_rounds=5` 是旧检查点累计值，不是这次登录新增请求数；本次事件序列中请求确为 0。模型实际名称在 15:36 的正式响应中自报 `qwen3.6-35b-a3b`，新进程尚无模型响应，不能当作新进程重新核验。最终 HTML 累计计数说明调整后补跑 8 项任务监控专项通过（0.194 秒）。本机脱敏证据在 Git 忽略的 `.test-runtime/autonomy-live-final.json`、`autonomy-live-summary.json`，进程及日志路径见 `.test-runtime/processes.json`。

## 此前实服启动：日常生存，不以末影龙为目标（2026-11-16 14:57–15:06）

用户明确授权真实服务器测试。沿用 `.test-runtime/leaves` 中原 `botsleep-survival-world` 普通地图，Leaves Java 1.21.11，生存/普通难度；游戏 `127.0.0.1:25585`、官方 API 1.3.14 `127.0.0.1:18920`、只读监控 `127.0.0.1:18930`。没有更换存档、给物、传送、改变天气/时间或召唤实体。无需末影龙完成条件，配置为 daily + intent=survival。

实际登录 `SleepTestBot`，站在树冠 `[4,124,6.6]`，生命约 19.33、饥饿 17、空库存。模型槽检查为空闲后只通过 harness 发请求；10 次正式响应自报 `qwen3.6-35b-a3b`，请求路由 `default`。没有旁路模型探测或并发请求。

实测发现：模型反复选择 `clear_foliage(oak_leaves,[4,123,7])`，经一次修复仍重复。该坐标仅来自雷达类型汇总，不在当前 `blocks` 候选中，且低于脚部；本地拒绝正确，**没有执行这次清叶**。修复 `agent/llm_planner.py`，将汇总明确输出为只读 `terrain_summary`、代表位置命名 `nearest_pos`，保留数量/距离与真实 blocks/站位候选；错误反馈解释授权来源和下方层限制。没有放松挖掘门禁。新增 2 项回归，80 项定向测试通过；随后全套 **1007 项 / 23.934 秒，1004 通过、3 实服跳过**。

15:05 在模型槽 idle、后端动作空闲时替换机器人进程，未清模型锁或重放动作。新进程已重新登录，监控恢复，仍为 daily 生存、未暂停、pending=null。截至 15:06，处于夜间本地等待/撤退复查；新进程尚未发送生产规划请求，**不能说上述提示修复已在真实生产行动中奏效**。

三次初始退避都没有发出移动，`target=null`、`solid_nodes=0`；首次 33 节点/248 方块读达到预算，后两次 15 节点/111 与117读仍无安全落点。这不是已发移动的寻路超时，也不足以证明整棵树无路。当前算法需先证明完整地面路线才走叶顶中继；真实可安全下树路径尚未验证。**采集、制作、狩猎、战斗和岩浆回收均未在本次普通世界验收通过。** 服务保持运行，后续需继续观察或补足地形证据。

本地脱敏证据（均被 Git 忽略、不随拉取分发）：`.test-runtime/live-daily-20261116-observer.json`、`live-20261116-before-prompt-fix.json`、`live-20261116-after-prompt-fix.json`；进程及日志位置更新于 `.test-runtime/processes.json`。其中 PID/健康状态是采样值，使用前必须重新核对。

## 离线基线：狩猎、战斗、液体操作与阶段建议（2026-11-16）

环境为 Windows、Python 3.10.9、requests 2.33.1、PyYAML 6.0.2、JDK/javac 24.0.2；沿用已校验的 Ninjabrain 1.5.2 缓存。本轮不安装依赖、不启动游戏/API/机器人，不调用真实模型或 RCON。只有离线替身、临时本机假 HTTP 服务与 Java 计算进程。

| 检查 | 本轮结果 |
| --- | --- |
| `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -B -m unittest discover -s tests -q` | **1005 项，17.781 秒：1002 项通过、3 项跳过，`OK (skipped=3)`**。3 项为门户实服测试；要塞计算引擎用例实际执行。相对前轮 874 项增加 131 项。 |
| Python 语法 | 当前 113 个 Python 文件通过 `ast.parse`。 |
| 示例配置 | `python -X utf8 -B main.py --config config.example.yaml --check-config` 返回 `Configuration valid.`；默认 `survival.intent=survival`，非法 intent 拒绝。 |
| 监控 | 1 段页面脚本通过 `node --check`；全套含真实脚本离线 DOM 渲染、状态脱敏与只读接口测试。没有浏览器视觉验收。 |
| 修改范围 | 相邻官方 API 仍为 `37be500 / 1.3.14`，无跟踪文件修改；原未跟踪 `package-lock.json` 和私有 `.test-runtime/llm.yaml` 的 SHA-256 与本轮前一致。 |

新增验证重点：

- **23 项狩猎专项**：猪/牛/羊/鸡、原肉/熟肉库存证据，最多 4 击与内部 8 秒预算；移动动物使用最终位置瞄准，最新扫描中消失、超距、改身份、重复 ID 或饱和拒绝攻击。慢读/取消/断线后的未知写保持 pending。
- **31 项战斗专项及客户端合同**：有盾/无盾近战、弓弩单发、苦力怕只远射或退避；身体/射线/旁观实体检查、最后位置和时间预算复核。发射、伤害、击杀分开，连续无证伤害触发撤退冷却；盾释放独立记录。
- **18 项桶专项**：水/岩浆源核验、容量和桶数量变化、容纳坑/可燃物/旁观者拒绝、明确放置后的源回收、未知放置或回收不重放。测试替身模拟官方倒桶 reference/face 射线，原中心站位被坑壁挡住时零写拒绝，合法内缘站位才允许放置。
- **24 项阶段建议专项**：初期工具/食物、盾桶铁器、日常设施、速通前置与版本限制；只有已绑定技能产生候选，后段缺适配保持 blocked；最多 2 KB 模块结果，未知动作优先恢复。
- **主流程与监控回归**：模型和规则规划共用战斗撤退门禁，远动物/远羊先接近；既有生产失败接近熔断阈值时，已知 `combat_no_progress` 保留真实原生工具反馈并实际派发下一轮撤退，不被暂停吞掉。未知/fatal 仍暂停；短安全观察不授权生产，旧阶段提示标 stale；48 KB 赛事上下文预算、完整目录及反馈配对继续通过。监控不从成功或实体消失推导击杀。

这些结果不证明真实服务器已经击杀、格挡箭、回收岩浆或持续产出食物。新增能力尚未进行普通世界长时验收；苦力怕近战、自动繁殖/剪毛、下界导航/交易、自动绑定门户和要塞、末影龙战斗仍有明确缺口，见 [COMBAT_AND_HUNTING.md](COMBAT_AND_HUNTING.md) 与 [SURVIVAL_PLAYBOOK.md](SURVIVAL_PLAYBOOK.md)。

## 历史：官方 API 更新与 dev-ink 同步（2026-11-16）

相邻 `mc-agent-api` 按用户要求从官方 `1cfecc3`（1.3.7）快进至 `37be500`（1.3.14），无本地源码补丁。BotSleep 从 `8ae68e9` 快进至主线 `c53f70a`，保留主线新增的赛事任务、独立门户/合成/伐木/雷达及实服测试门禁。

环境：Windows、Python 3.10.9、requests 2.33.1、PyYAML 6.0.2、JDK/javac 24.0.2。固定 Ninjabrain 1.5.2 JAR 已校验；本轮不安装或更换依赖，不启动实际 API、机器人或游戏，不连接模型、RCON 或 Minecraft。监控 HTTP 测试只使用本机临时服务。

| 检查 | 本轮结果 |
| --- | --- |
| `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -X utf8 -B -m unittest discover -s tests -q` | **874 项，16.446 秒：871 项通过、3 项跳过，`OK (skipped=3)`**。3 项均为门户实服测试；Ninjabrain 引擎/离线 CLI 用例实际执行。 |
| `python -m compileall -q main.py agent core skills debug integrations` | 通过。 |
| `python -X utf8 -B main.py --config config.example.yaml --check-config` | `Configuration valid.`；私有配置另以 `load_config(..., environ={})` 检查通过，文件 SHA-256 与更新前一致。 |
| 监控页面 JavaScript | 提取 `debug/monitor.html` 的 1 段脚本，以 `node --check` 解析通过；未做浏览器视觉验收。 |
| 官方 API `npm run check` / `npm ls --depth=0` | 源码语法与已安装依赖检查通过；跟踪文件无本地修改，原有未跟踪的锁文件保持不变。 |

新增 29 项回归验证本次同步发现的问题：

- **18 项 API 兼容回归**：新版独立 worker 可能在写动作执行后返回 `not_connected`；客户端和技能将写请求或写后验证断线标为 `action_unconfirmed`，保留原 API 错误与 pending，暂停且不补发动作或 `stop`。普通前置读取断线保持原语义；睡眠、清叶、住所、远处容器的接近移动和批量技能子步骤均覆盖。`dig(pos, False)` 的旧拾取参数与新版 `dig(x, y, z)` 均保留。
- **6 项赛事预算回归**：`--max-steps` 作用于当前 objective，模型收到的剩余步数/时间与实际执行门禁一致；一步耗尽退出 `2`，最后一步完成赛事仍退出 `0`。
- **5 项赛事上下文回归**：保留当前熔炉、容器、护甲、住所及证据；仅去除与原生工具结果完全相同的副本，并无损压缩 JSON。48,000 字节预算、125 项完整目录和最新工具事务不变；四轮离线请求为 44,367 / 45,791 / 47,384 / 47,270 字节，超限用例拒绝发送且保留反馈供后续使用。

主线提供 starter/daily/competition 9/31/36 个模型工具，赛事 45 个明确计分项目中仅 7 个有行动计划；独立门户、整树伐木、配方合成和雷达没有自动绑定到模型执行链。本轮离线通过不等于新增实服采集、制作、门户或完整生存验收。

下方 Python 3.11.3 的 SQLite 清理 ERROR 在本机 Python 3.10.9 未复现；本轮未修改该测试或记忆模块，不能据此宣称跨环境问题已经修复。

## 历史：拉取后复核（2026-11-15，3801be9）

## shelter-workflow 分支历史验证（原分支记录）

最近独立复核：2026-11-17（Asia/Shanghai），分支 `develop-tianya/shelter-workflow`。首节为最新状态与验证记录；后续各节为历史证据，不代表当前进程在线。

## 分层 Y 带地表下矿、防卡死回地表与掉落物/连续步态验证（2026-11-17）

继 Git 检查点 `2744ccc` 后完成主世界分层矿脉规划与地表-深层闭环加固（相邻 `mc-agent-api` 未作任何修改；`starter 9 / daily 31 / competition 36` 模型目录与既有契约保持不变）：① [`core/mining_targets.py`](../core/mining_targets.py) 新增 `ORE_SPAWN_Y_BANDS`、`target_spawns_at_y`、`unmet_spawnable_targets_at_y` 与 `recommended_mining_bands`（遵循 `coal` 仅 `Y=0..192` 下层不生成、`diamond` 在 `Y=-64..15`、`iron` 在 `Y=16` 峰值与全层分布）；② [`skills/mining.py`](../skills/mining.py) 扩展 `build_mine_shaft(..., target_ys=...)` 与 `mine_targets_from_surface`：单条连续阶梯贯通 `Y=28 -> Y=-54 -> Y=16`（若浅层独占矿物如 `coal` 已达标则跳过冗余 `Y>=20` 鱼骨支线；阶梯遇暗河/洞腔支持最多 10 格水平跨步绕行并避开已有 `trail` 轨迹；`_wf_prepare_entry` 改为先清入口头部与脚部方块再严格站位），新增 `_ensure_returned_to_surface` 与 `deep_retreat_done` / `_retreat_downsampled` 异常收敛护栏；③ [`skills/action_workflow.py`](../skills/action_workflow.py) 将 `escape_to_surface` 与 `pillar_up` 加固至 `max_ascend=160`（覆盖深板岩/矿石/壁炉火把自清理、落沙砂砾占格自挖脱困及 `tolerance=0.35` 烟囱单次迁移防抖动）；④ 新增离线回归 `test_ore_spawn_bands_and_stratified_planning`（[`tests/test_mining_targets.py`](../tests/test_mining_targets.py)）、`test_deep_band_exits_band_complete_when_only_shallow_coal_unmet_and_returns_to_surface` 与 `test_deep_retreat_done_prevents_re_descent_on_branch_retry`（[`tests/test_mining_workflow.py`](../tests/test_mining_workflow.py)）、`test_escape_to_surface_handles_wall_torch_coal_ore_and_falling_gravel`（[`tests/test_action_workflow.py`](../tests/test_action_workflow.py)）。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 专项离线回归（`test_action_workflow` 6 项、`test_mining_workflow` 11 项、`test_mining_targets` 4 项、`test_world_3d` 8 项） | **29 项全部通过**（含 2 轮实测前缀 `2744ccc` 的 4 种地形捡矿及疾跑合并步态回归）。 |
| 全仓离线 `unittest`（最后一次 `.py` 代码修改后复跑，`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **963 项运行，OK（`skipped=10`，59.117s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例、需连实服的 `test_speedrun_portal.py` 及 `test_cave_matrix.py`，不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，字节码编译全部通过；`git -C ..\mc-agent-api status -s` 无任何改动。 |
| **MCP 辅助真机排障与地表-深层闭环实测（`task-5561`，`[-159.5, 70, -859.5]` 出发）** | **通过（`success=True`，`stop=branch_done`，耗时 `848.6s`，`END POS=[-159.5, 70, -859.5]`，`on_surface=True`，`HP=20, Food=20`）**：先探浅洞并回到地表；随后开挖单条主斜井在 `Y=53` 提前采满 **`coal: 17/16`** 后于 `Y=28` 自动跳过冗余浅层支线直降至 **`Y=-54`**（沿途于 `[-56, -30, -860]` 挖获首颗钻石），在 `Y=-54` 完成左右鱼骨支线采矿并沿原阶梯直接疾跑步态走回地表起点，全程零漏捡与零死伤，净入包 **`diamond: 6, coal: 17, raw_copper: 16`**；此前对照轮次（`task-5427`）亦在 `[-130, 5, -893]` 一次性采齐 **`raw_iron: 17, coal: 17`**，并通过 `minecraft-debug` MCP 实测定位修复了 `Y=57` 暗河绕行、`coal_ore` / `wall_torch` / 落砂 `occupied` 阻断 `escape_to_surface` 等真机边界。 |

## 历史：通用 3D 空间世界记忆、A* 寻路、导航与采矿分层重构验证（2026-11-16）

继 Git 检查点 `615bba4` 后完成空间记忆与洞穴探索架构四层解耦重构（相邻 `mc-agent-api` 未作任何修改；`starter 9 / daily 31 / competition 36` 模型目录与既有公开契约保持不变）：① [`core/world_3d.py`](../core/world_3d.py) 提供可持久化的通用 `VoxelWorld3D`（chunk-zlib SQLite 存储、visited_stances、scanned_cells 前沿裁剪、open_frontiers、ore_registry 与 blocked_edges，严格遵循 Windows `contextlib.closing` AST 契约）；② [`core/pathfinder_3d.py`](../core/pathfinder_3d.py) 提供 `Pathfinder3D`（局部 horizon 扩展 + `find_path` 有向 3D A* 跨分支寻路 + `find_ore_vantage_path`）；③ [`skills/world_navigator.py`](../skills/world_navigator.py) 提供 `WorldNavigator`（统一移动/搭柱/搭桥/掉落执行、自主微掘清障、`blocked_edges` 记录与四级 `retreat_to_entry`）；④ [`skills/ore_harvester.py`](../skills/ore_harvester.py) 提供 `OreHarvester`（矿脉追踪、`collect=False` 实体提示踩捡及 cache invalidation 同步）；⑤ [`core/cave_probe.py`](../core/cave_probe.py) 与 `Pathfinder3D` 新增**锚定搭桥约束**（桥端必须落在真实实心方块前缘或安全矿点旁 2 格内，杜绝向悬崖虚空无限延伸天桥）与 `blocked_edges` 过滤，重构 [`skills/cave_explore.py`](../skills/cave_explore.py) 与 [`skills/mining.py`](../skills/mining.py)；⑥ 新增 [`tests/test_world_3d.py`](../tests/test_world_3d.py) 专项覆盖 SQLite 往返、A* 避障攀爬、锚定搭桥对比空洞零天桥，以及双分支矿洞穷尽采集与撤回。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| [`tests/test_world_3d.py`](../tests/test_world_3d.py) 离线专项 | **4 项全部通过（0.998s）**，验证 `VoxelWorld3D` SQLite chunk 读写与覆盖裁剪、`Pathfinder3D` 绕开 `blocked_edges` 与 2 格高台 `pillar` / 1 格台阶纯 `walk`、跨岩浆锚定搭桥 vs 悬崖虚空 0 天桥、以及 Y 型多分支矿洞铁+钻石全部采出并安全返回入口。 |
| 关联模块专项回归（`test_cave_probe`、`test_cave_explore`、`test_mining_workflow`、`test_contracts`） | **36 项全部通过（38.905s）**，包括深层鱼骨 30 铁配额、AST 无裸 `with sqlite3.connect` 检查与工具目录同步校验。 |
| 全仓离线 `unittest`（最后一次 `.py` 代码修改后复跑，`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **955 项运行，OK（`skipped=10`，61.015s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例、需连实服的 `test_speedrun_portal.py` 及 `test_cave_matrix.py`，不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，字节码编译全部通过；`git -C ..\mc-agent-api status -s` 无任何改动。 |
| **大矿洞实服架构联调 A（`task-4780`，`[-99.3, -42, -982]`，`240s` 窗口，真实未重置地形） | 零失败安全返回（`stop=cave_done`，`HP=20, Food=20`，`END POS=[-99.4, -42, -981.5]`）：在 `VoxelWorld3D` 内累计记忆 **`30,594` 个体素**、访问 **`499` 处站位**（探索 `467` 格）、覆盖 `6,861` 格扫描空间与 `225` 处待探前沿，`551` 步移动单步耗时约 `0.21–0.49s`、**0 次向虚空凌空搭天桥（`PLACE=0`）** 并正确记入 `blocked_edges: 1`；因主区早先实测已采尽铁/钻，本轮记录附近红石脉为 `seen`。 |
| **大矿洞实服采矿捡矿联调 B（`task-4834`，`150s` 窗口，RCON 恢复 4 处原矿点后重测） | **通过（`stop=cave_done`，`HP=20, Food=20`，`END POS=[-99.5, -42, -981.5]`）**：`VoxelWorld3D` 记录 **`26,015` 个体素**、`219` 站位、`3,612` 格覆盖与 `158` 前沿（`blocked_edges=0`），先导航 17 步抵达 `[-64, -40, -985]` 挖出并踩捡 `[-66, -37, -985]` `deepslate_iron_ore`，随后自主垫脚搭柱 `PILLAR_UP` 至 `[-66, -39, -985]` 采收 `[-67, -36, -983]` `deepslate_iron_ore`，再跟踪寻路至 `[-61, -42, -991]` 连续挖取并实地踩捡 `[-59, -43, -992]` 与 `[-59, -43, -993]` 两块 `deepslate_diamond_ore`（实测入包 **`HARVESTED={'raw_iron': 2, 'diamond': 2}`，4/4 目标矿点全部 `mined`**），最后 5.12s 直跳返回入口并保持 `SleepBot` 在线。 |
| **大矿洞持续 30 铁矿目标实服联调 C（`task-4954`，`targets={"iron": 30}`，`150.3s` 一轮达标） | **通过（`stop=target_reached`，`HP=20, Food=20`，`END POS=[-99.5, -42, -981.5]`）**：全程共走 `123` 步依次收割并踩捡 5 组岩壁矿脉（挖出 `29` 块深板岩铁矿、净增 **`raw_iron=30/30`**），其中本地前沿清空后主动触发两次 `VoxelWorld3D` 记忆内跨洞 `Pathfinder3D` 3D A* 定向跳点（`23` 步与 `29` 步直达剩余已知未采矿脉，途中零兜圈、零多余搭天桥、`blocked_edges=0`）；配额达标后立刻中止后续盲探并在 9.26s 内直接返回入口，`VoxelWorld3D` 共记录 `16,974` 体素、`1,447` 覆盖格与 `83` 处后续可续探前沿。 |

## 历史：大型复杂矿洞 3D 连通穷尽探索、锚点边界与两级扩图验证（2026-11-16）

本轮根据 `-99.5, -42, -982.5` 深层大型多连通矿洞多轮实测定位到 `173` 格提前止步的根因，并完成两级 3D 穷尽探索、消搭高与踩捡捡矿闭环优化（相邻 `mc-agent-api` 未作任何修改；`starter 9 / daily 31 / competition 36` 模型目录保持不变）：① 通过 `4000` 节点全洞可达性探测（`task-4546`：`X=-111..-45, Y=-54..-25, Z=-1011..-929`）确认旧版在靠近 `explore_radius` 边界时 `frontiers[:16]` 会被越界节点占满，且局部 BFS 在支路死胡同处无法跨洞够到 40 格外的分叉口与上层缝隙；② [`core/cave_probe.py`](../core/cave_probe.py) 将邻接评估拆为“先自由步行（`dy in 0,+1,-1`）、后微掘/跌落/搭桥”消除 1 格台阶无意义 `pillar_up`，新增 `anchor_pos` / `anchor_radius` 硬边界过滤并将 `frontiers` 增至 32 个；③ [`skills/cave_explore.py`](../skills/cave_explore.py) 引入**按剩余读预算自适应的两级 3D 洪水扩图**（日常 ≤700 节点；局部前沿耗尽且 `remaining_reads >= 12000` 时在缓存内存中升级至最多 `4500` 节点跨洞重扫 `path[1:48]`，同时按 `remaining_reads // 12` 对共享小预算守护封顶避免 `MineShaftSkill` `max_reads=6000` 超限），新增 `_collect_mined_drop` 实地踩捡并将独立读预算提至 `150000/200000`；④ [`core/structure_spec.py`](../core/structure_spec.py)、[`core/config.py`](../core/config.py) 与 [`config.example.yaml`](../config.example.yaml) 将默认探洞尺度调为 `explore_radius=48`、`explore_max_visited=600`、`explore_timeout_seconds=360.0`；⑤ 新增 [`test_anchor_radius_preserves_inside_frontiers`](../tests/test_cave_probe.py#L285)、[`test_flood_graph_steps_one_block_ledge_without_meaningless_pillar`](../tests/test_cave_probe.py#L259) 与 [`test_mine_vein_picks_up_lower_floor_ore_drops`](../tests/test_cave_explore.py#L486)。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 全仓离线 `unittest`（最后一次代码修改后复跑，`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **951 项运行，OK（`skipped=10`，66.041s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例、需连实服的 `test_speedrun_portal.py` 及 `test_cave_matrix.py`，不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，字节码编译通过；`git -C ..\mc-agent-api status -s` 无任何改动。 |
| **深层大矿洞实服递进对照**（`SleepBot` 传送至 `[-99.5, -42, -982.5]`） | ① 初轮（`task-4397`）：131 格，3 次无意义 `pillar_up`，仅拾得 `raw_iron: +1, diamond: +2`；② 中轮（`task-4514`）：消搭高并走 173 格，但触及 `explore_radius=34` 后因越界前沿占满前 16 位而止步；③ **最终两级 4500 节点穷尽实测（`task-4570`，`explore_radius=55, timeout=300s`）**：零卡顿遍历 **`477` 格（横跨至 `X=-46, Z=-1030`）**，主动凌空搭桥跨越峡谷并搭柱攀采 `[-66, -37, -985]` / `[-67, -36, -983]` 深层铁矿与 `[-59, -43, -993..-992]` 双钻石矿（新增入包 `diamond: +2, raw_iron: +1`），至 300s 时间窗口收尾后经 `_recover_step_with_graph` 稳步走回起点 `[-99.5, -42, -982.3]`（`HP=20, Food=20`）。 |

## 历史：大型复杂矿洞 3D 连通探索、消除无意义搭高与实地捡矿验证（2026-11-16）

本轮针对实服洞穴探索“宽大厅原地打转兜圈、单格搭柱后全盘禁用快速撤退、不可达洞口空跑与连续脚本断连”问题完成排查与修复（相邻 `mc-agent-api` 未作任何修改；`starter 9 / daily 31 / competition 36` 模型目录保持不变）：① 在本机配置并接入只读/侵入调试 MCP 服务 `minecraft-debug`（`mc_list_players`、`mc_inspect_player`、`mc_watch_motion`、`mc_voxel_map` 等），通过共享 RCON 与只读会话复用零干扰采集实服玩家 XYZ/Yaw/NBT 与 3D 方块视图；② [`core/cave_probe.py`](../core/cave_probe.py) 与 [`skills/cave_explore.py`](../skills/cave_explore.py) 新增 `covered_cells` 空间覆盖过滤、`goal_hints` 主动矿脉提示、近端 `frontiers` 长路径（`path[1:16]`）优先推进及 `oy in (-2..5)` 矿脉壳层扫描；③ 修复 `pillar_undo` 非空后禁用环路剪枝、禁直接 `stand_cell(entry_cell)` 及 `explore_cave` 内部多步空退的缺陷；④ `navigate_with_ops` 扩图至 `420` 节点并在 `best_dist > 3.5` 且无有效收敛时零步快速失败；⑤ [`tests/test_cave_explore.py`](../tests/test_cave_explore.py) 新增 `test_wide_chamber_avoids_circling_and_shortcuts_retreat` 与 `test_navigate_with_ops_fails_fast_on_unconnected_pocket`。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 全仓离线 `unittest`（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **948 项运行，OK（`skipped=10`，33.187s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例、需连实服的 `test_speedrun_portal.py` 及 `test_cave_matrix.py`，不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，字节码编译全部通过；`git -C ..\mc-agent-api status -s` 无任何改动。 |
| **实服对比复测**（`SleepBot`，`attach_or_login` 全程在线 + `mc_watch_motion` 采样） | 修复前首轮被困 7×10 洞角走 `91` 步（45 步前探+45 步折返）且 Cave 1 后因 `low_torch` 早退；中期修改虽突围至 `[183, 53, -674]`，但因一处 1 格 `pillar_up` 导致 `pillar_undo` 禁用直跳，仍消耗 `106` 步（含 `43` 步逐格撤退与 `8` 步误入 Cave 1 朝向 Cave 2）；最终实测（`task-4332`）全程仅 **`46` 步、覆盖 `43` 个唯一坐标点**（仅 3 处边界格路过 2 次、无局部转圈），**`STEP 44` 以单次 `stand_cell` 直接从洞深返回洞口 `[186, 52, -672]`（2.4s）**，不可达的 Cave 2 `[180, 39, -666]` 经 `420` 节点图判定后 **0 冗余步直接跳过**，`SleepBot` 保持在线（`HP=20`）。 |

## 洞穴稳健探索、防退游戏/防轻伤弃洞与在线会话复用验证（2026-11-16）

本轮针对实服探洞暴露的 `missing_torch` 拒入、每转角密集插火把、1~2 点擦伤触发 `damage_taken`/`hurt` 退洞以及多脚本退出断连问题完成改造（相邻 `mc-agent-api` 未作任何修改；`starter 9 / daily 31 / competition 36` 模型目录保持不变）：① [`core/structure_spec.py`](../core/structure_spec.py)、[`core/config.py`](../core/config.py) 与 [`config.example.yaml`](../config.example.yaml) 将 `CAVE_LIMITS` 调整为 `torch_interval=24`、`min_enter_torches=0`、`explore_radius=16`、`explore_max_visited=120`、`explore_timeout_seconds=180.0`，并增加 `mc_api.keep_session_on_exit` / `session_file`；② [`core/client.py`](../core/client.py) 与 [`main.py`](../main.py) 为 `move_to`/`place_block`/`use_item` 增加可选 `stop_on`，新增 `MinecraftAgentClient.attach_or_login`/`save_session`/`load_session` 及 `--keep-connected`（`competition` 模式默认保持在线不调 `logout`）；③ [`skills/action_workflow.py`](../skills/action_workflow.py) 为 `WorkflowGuard` 增加 `damage_tolerance`/`critical_health=6.0` 与 `stop_on=["death"]` 转发，并新增 `scaffold_drop` 与 `escape_to_surface`；④ [`core/cave_probe.py`](../core/cave_probe.py) 与 [`skills/cave_explore.py`](../skills/cave_explore.py) / [`skills/mining.py`](../skills/mining.py) 实现无火把可入洞、自动合火把与洞内进食回血、`lateral_air_clearance` 洞穴中线优先、搭石过岩浆 `bridge`、垫方块安全降落差 `scaffold_drop`、单步卡死循环内重规划、撤退受阻回地面 `escape_to_surface`，并将 `allow_damage=True` 设为默认。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 专项离线回归（`test_cave_probe`、`test_cave_explore`、`test_mining_workflow`、`test_client`、`test_runtime`） | **76 项全部通过（14.856s）**，覆盖 0 火把入洞、显式 `min_enter_torches=1` 门禁、24 格火把稀疏间隔、2 点擦伤不弃洞、洞穴中线评分高于贴墙格、`bridge` 搭石跨岩浆、`scaffold_drop` 分段垫脚下落、撤退阻塞时 `escape_to_surface` 搭柱脱困回地面、`attach_or_login` 会话复用与 `--keep-connected` 退出不登出（均为离线/内存模拟）。 |
| 全仓离线 `unittest`（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **946 项运行，OK（`skipped=10`，37.474s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例（5 项）、需连实服的 `test_speedrun_portal.py`（3 项）及需连实服 RCON 的 `test_cave_matrix.py`（2 项），未计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，`UNIT=0 CHECK=0 COMPILE=0`。 |

## 原地柱搭高、洪水子图规划与优先探洞验收（2026-11-16）

本轮在不修改 `mc-agent-api` 的前提下实现并验证了：① [`skills/action_workflow.py`](../skills/action_workflow.py) 的原地柱上升 `pillar_up`（`WorkflowGuard.set_jump` + `place_block` + `finally` 复位）与安全下降 `pillar_down`；② [`core/cave_probe.py`](../core/cave_probe.py) 的安全可达子图洪水规划 `flood_safe_cave_graph`（含步行、`opens_to_air` 约束微掘与受保护原地柱，同时以 `feet_corner_dist <= 3.95` 对齐 `mc-agent-api` `goNear(3.5)` 挖矿距离）；③ [`skills/cave_explore.py`](../skills/cave_explore.py) 的大洞安全子图（`allow_tall_cave_subgraph`）、岩石顶板洞口检索 `find_cave_openings` 与陡坡 `navigate_with_ops`、`discover_and_explore_caves`；④ [`skills/mining.py`](../skills/mining.py) `MineShaftSkill.run_with_journal(..., prefer_caves_first=True)`。模型工具目录（`starter 9 / daily 31 / competition 36`）保持不变。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 专项离线回归（`test_cave_probe`、`test_cave_explore`、`test_mining_workflow`、`test_container_skill`、`test_mining_targets`） | **27 项全部通过（10.888s）**，覆盖高顶含岩浆隔断洞穴 `tall_subgraph` 原地柱上下、`opens_to_air` 穿墙微掘与防掘断柱基座保护、陡坡 `stalled` 恢复与全图洪水路径。 |
| **实服 RCON 原地柱稳定性专项**（5 轮 × 4 格连续搭高，共 20 步） | **`ok=20/20`、`first_try=18/20`、`fail=0`、平均耗时 `847ms`/格**，验证了仅靠 `posture(jump=True)` + `place_block` 无需改动 `mc-agent-api` 即可稳定搭柱。 |
| **实服 RCON 洞内微掘与原地柱采高矿专项**（`doMobSpawning false`） | ① 微掘穿石墙阻隔并避开岩浆角安全采回 `raw_iron=2`（`47.02s`，`HEALTH=20`）；② 黑曜石高台强制触发 `pillar_up` 上攀采下 `[255, 74..75, -97]` 共 `raw_iron=2` 后由 `pillar_down` 安全拆柱回到起点（`HEALTH=20`）。修复了高处矿块因 `feet_corner_dist > 4.0` 引发 `mc-agent-api` `dig` 调用 `goNear` 报 `path_not_found` 的边界问题。 |
| **实服自然地形优先探洞检验与边界说明** | 修复前 `[150.5, 120, -244.5]` 与 `[264.5, 96, -232.5]` 分别耗时 `119.4s`（3 处）与 `112.33s`（2 处）均零伤通过陡坡地形但 `HARVESTED={}`（原因：无露头铁矿且树冠叶片误判为洞口）；增加 `rock_roof_blocks` 岩石顶板校验后复测 `[150.5, 120, -244.5]` 精确过滤树冠（`0` 误报），`[264.5, 96, -232.5]` 精确锁定唯一石顶山洞 `[240, 88, -245]`（`160` 格）。注：自然随机地表若本身无露头铁矿，仍需 `prefer_caves_first=True` 自动衔接下挖并切入地下大洞。 |

## 容器存取熔炼与随机地形 30 铁目标验证（2026-11-16）

本轮新增独立容器与熔炉技能 [`skills/container.py`](../skills/container.py)（`ContainerSkill`：双箱/木桶 `inspect`/`deposit`/`withdraw` 与自动配燃料、清既有产物及支持 `>16` 组轮询的 `smelt`），将其接入 `MineShaftSkill.rest_at_workstation`，并将 `MineShaftSkill` / `CaveExploreSkill` 扩展为支持 `target_y=16` 安全深梯、`mining_mode="fishbone"`（3 格间隔左右肋道）、保留转向角点的 `deep_trail`、时间片预留退回 `timeout_checkpoint`、物理背包增量对账与矿滴靠近拾取（移除按块虚增 `max(gained, 1)`）。相邻 `mc-agent-api` 仓库保持完全未修改；`starter 9 / daily 31 / competition 36` 模型工具目录保持不变。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 专项离线回归（`test_cave_probe`、`test_mining_targets`、`test_cave_explore`、`test_mining_workflow`、`test_container_skill`） | **24 项全部通过（5.011s）**，覆盖双箱批量存取、满箱 `partial`、30 粗铁配煤轮询熔炼、鱼骨 30 铁配额停机、不安全洞穴封口与检查点恢复（模拟环境）。 |
| 全仓离线 `unittest`（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **939 项运行，OK（`skipped=10`，28.119s）**；跳过的 10 项为需本地 Ninjabrain JAR 的要塞用例（5 项）、需连实服的 `test_speedrun_portal.py`（3 项）及需连实服 RCON 的 `test_cave_matrix.py`（2 项），不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，`UNIT=0 CHECK=0 COMPILE=0`。 |
| **实服容器与熔炉专项**（双箱 + 熔炉直接验收，`doMobSpawning false`） | `DEPOSIT`（`cobblestone: 32, dirt: 12`）、`INSPECT_DOUBLE_CHEST`（54 槽全量读回）、`WITHDRAW`（`dirt: 5`）、`SMELT`（`3 raw_iron -> 3 iron_ingot`，实际背包确认 `iron_ingot=3`）全部通过。注：工作站大箱子上方必须留空，否则 `mc-agent-api` 返回 `no_window`。 |
| **实服随机未改地形 30 铁目标终验**（`[338.5, 69, -246.5]`，3 轮检查点循环，共 `1080.95s`） | **完成（`STOP=target_reached`）**：下探至 `Y=16` 鱼骨主干推进 `TRUNK=52`（`[346, 16, -145]`），安全处理/封口 `CAVES=7`；第 1 轮存入大箱 `cobblestone x287` 等杂物，第 2 轮存入 `cobblestone x269` 并起炉熔炼 `raw_iron x16`，第 3 轮在 `242.72s` 内凑齐剩余 `raw_iron x14` 并触发 `target_reached`。最终 `FINAL_SMELT` 炼完并验证 `FINAL_INV iron_ingot=30`、`FINAL_CHEST cobblestone=556`（含 `dirt=16, andesite=101, diorite=66, granite=7, gravel=8`），零死亡。 |
| 实服过程发现与边界说明（诚实记录） | 早期实测曾暴露 4 类问题：① `[140.5, 121, -249.5]` 高山陡坡在 `move_to_start` 阶段出现 `stalled`（`10.12s` 中止）；② `[281.5, 92, -175.5]` 仅单轮 `540.66s` 未到 30 铁（`raw_iron=4`）；③ `[309.5, 70, -248.5]` 因旧版 `max(gained, 1)` 虚增在实收 `19 iron_ingot` 时提前停机（已修复并重跑验证 30 铁）；④ `[56.5, 90, -154.5]` 多转向深梯因 `deep_trail[::6]` 丢角点在第 2 轮 `stalled`（已改为保留转向角点并按路径长度动态预留退回时间）。 |

## Plan v2：矿道遇洞穴处理、独立洞穴探索、目标挖矿与检查点续探（2026-11-16）

本轮新增并验证了纯逻辑探测/分类/可达扫矿 [`core/cave_probe.py`](../core/cave_probe.py)、目标与回家阈值解析 [`core/mining_targets.py`](../core/mining_targets.py)、独立洞穴探索技能 [`skills/cave_explore.py`](../skills/cave_explore.py) 及其与 [`skills/mining.py`](../skills/mining.py)（`MineShaftSkill`）的联动，同步补充了 `SurvivalJournal.mining_progress` 检查点、`core/config.py` / `config.example.yaml` 的 `mining` 配置段，以及 `DailySurvivalGoals.mining_rest_action`。相邻 `mc-agent-api` 仓库保持未修改；`starter 9 / daily 31 / competition 36` 模型工具目录保持不变。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 离线专项回归（`test_cave_probe`、`test_mining_targets`、`test_cave_explore`、`test_mining_workflow`、`test_config`） | **51 项全部通过**（`0` 失败、`0` 错误、`0` 跳过），覆盖水洞/高洞/深落差/岩浆/刷怪笼封口换向与 3 次放弃、矮宽洞不按空气格数误拒、废弃矿井与蜘蛛网/矿车规则、8 面扫矿/配额/镐级/危险邻格、`collect=False`、`return_home_requested` 与 `pending` 禁止恢复；以上均基于内存模拟世界。 |
| 离线全仓 `unittest`（`$env:BOTSLEEP_RUN_LIVE_TESTS='0'`） | **934 项运行，OK（`skipped=9`）**，耗时约 `25s`；跳过的 9 项为未安装本地 Ninjabrain JAR 的要塞用例（5 项）、需连实服的 `test_speedrun_portal.py`（3 项）及需连实服 RCON 的 `test_cave_matrix.py`（1 项 / 后续扩展为 2 项），不计作实服通过。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，`UNIT=0 CHECK=0 COMPILE=0`。 |
| **实服 RCON 矩阵验收**（`$env:BOTSLEEP_RUN_LIVE_TESTS='1'`，`tests/test_cave_matrix.py`，`doMobSpawning false`） | **2/2 全部通过（108.107s）**：① `[250, 72, -120]` 主干撞水洞（`water_cave`）与侧支撞高洞（`tall_cave`）后均用实心 `cobblestone` 成功封口、原路退回并自动切换方向完成安全分支；② `[210, 72, -120]` 完成 5 层楼梯 + 4×3×2 平台 + 工作站（床与右键重生绑定、工作台+顶部熔炉、2 宽大箱子合并、墙火把），进入废弃矿井后成功联动 `CaveExploreSkill` 插火把、挖 `iron_ore`（`collect=False`）、跳过 `copper_ore` 记为 `seen`，并在地下工作站执行存箱与起炉熔炼 `rest_at_workstation`。修复了实服中暴露的两处真实问题：整数格 `stand_at` 目标偏移 `+0.5` 引发的微距偏差（新增 `stand_cell`）及回归分支对 `CaveExploreSkill` 所插 `wall_torch` 的误报（改用 `is_passable` 并缓存已探洞穴体素避免重复入洞）。 |

## 历史：`develop-tianya` 速通传送门架构与自然岩浆池实测（2026-11-16）

本轮新增并验证了通用结构规约 [`core/structure_spec.py`](../core/structure_spec.py)、动作工作流 [`skills/action_workflow.py`](../skills/action_workflow.py) 以及速通地狱门技能 [`skills/portal_speedrun.py`](../skills/portal_speedrun.py)（含 `keep-alive` 只读重连保护 [`core/client.py`](../core/client.py)）。相邻 `mc-agent-api` 仓库保持完全未修改。

| 检查 / 实测轮次 | 结果与说明 |
| --- | --- |
| 离线专项回归（`test_structure_spec`、`test_action_workflow`、`test_portal_workflow`、`test_client`、`test_contracts`） | **96 项全部通过**（`0` 失败、`0` 错误、`0` 跳过）。 |
| 离线全仓 `unittest`（`PYTHONPATH=.;tests`，排除需连活服的 `test_speedrun_portal.py`） | **901 项运行，OK（skipped=5）**；跳过的 5 项均为缺少本地 Ninjabrain JAR 的要塞引擎/校准用例。 |
| `main.py --config config.example.yaml --check-config` + `compileall` | 输出 `Configuration valid.`，字节码编译无误。 |
| R7 实服自然岩浆池基准（Batch 7 代码，12 处全新未改地形：6 地表 + 6 地下） | **9/12（75.0%）**，其中地下洞穴 `6/6（100%）`、地表 `3/6`；3 处失败均为底座倾倒前缘 `damage_taken`。 |
| R8 实服自然岩浆池基准（Batch 8 修复 `GoalNearXZ` 前缘微调，12 处全新未改地形：6 地表 + 6 地下） | **9/12（75.0%）**，地表 `4/6`、地下 `5/6`，**全部 12 处 `health=20`、`on_fire=False`**（零受伤、零着火）；3 处失败为 `dig_unconfirmed`、`unreachable_stance` 与 `radius=24` 截断导致 `no_portal_site_found`。 |
| R9 实服自然岩浆池基准（Batch 9 扩展安全清障与 `radius>=32` 探测，12 处全新未改地形：6 地表 + 6 地下） | **4/12（33.3%）**；清障与选址探测正常，但 6/8 失败源于侧壁倾倒保护阈值 `max_back=0.46` 过严误拦 `0.50` / `0.70` 常规贴边站位。收尾阶段已将侧壁安全阈值修正为基于射线几何截断的 `0.52`（离线单测已重跑验证；尚未重新全量跑 12 池活服）。 |

> 说明：R7–R9 尚未达到此前设定的 ≥ 90%（≥ 11/12）自然岩浆池绝对通过率目标，后续如继续冲刺 >90%，重点需针对斜坡落差站位（`dy > 1` 接近/搭坡）及路径寻路贴边停在 `0.70` 时的垫脚/侧向绕行补强。

## 历史：`develop-tianya` 多人协作结构与稳定性验证（2026-11-15）

本轮只跑离线测试与静态契约校验，没有连接 Minecraft、mc-agent-api、RCON 或模型。实服速通用例与缺少本地 JAR 的 Ninjabrain 引擎用例按规范显式跳过（`skipped=8`），不伪装为实服或引擎完整验收。

| 检查 | 本轮结果 |
| --- | --- |
| `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -p "test_contracts.py" -v` | **8 项通过**，覆盖全仓 AST 语法与 `with sqlite3.connect` 句柄泄漏静态拦截、starter/daily/competition 工具目录与技能 `ARGUMENTS` / `SKILL_REGISTRY` 一致性、`core/domain.py` 纯函数，以及 `SurvivalJournal.instance_lock()` 跨进程互斥与 `main.py` 重复启动拦截。 |
| `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -p "test_botctl.py" -v` | **3 项通过**，覆盖 `scripts/botctl.py` 离线只读检查（空闲可替换、实例锁/`pending` 阻塞、`ModelRequestGate` `uncertain` 阻塞与确认后放行）。 |
| `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -p "test_survival_memory.py" -v` | **30 项通过（0 错误，0 `ResourceWarning`）**；修复 `test_corrupt_and_future_schema_databases_are_preserved` 中裸 `with sqlite3.connect(...)` 未关闭文件句柄导致的 Windows `WinError 32`。 |
| `.\.venv\Scripts\python.exe -X utf8 -B main.py --config config.example.yaml --check-config` | 输出 `Configuration valid.`，退出码 `0`。 |
| `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -q` | **853 项运行，0 失败，0 错误，8 项显式跳过（`OK (skipped=8)`）**；其中 5 项为未安装本地 Ninjabrain JAR 的引擎/校准跳过，3 项为离线环境下 `test_speedrun_portal.py` 未连接实服的显式跳过。 |

## 历史：拉取后复核（3801be9）

环境：Windows、Python 3.11.3、requests 2.34.2、PyYAML 6.0.3、Temurin OpenJDK/javac 25.0.2。已有虚拟环境，本轮未安装依赖。只使用离线测试和本机临时假 HTTP 服务，没有连接 Minecraft、实际 mc-agent-api、RCON 或模型，也未修改相邻 API 仓库。

| 检查 | 本轮结果 |
| --- | --- |
| `$env:BOTSLEEP_RUN_LIVE_TESTS='0'; python -X utf8 -B -m unittest discover -s tests -q` | **845 项，39.857 秒：841 项通过、3 项跳过、1 项 ERROR**；`FAILED (errors=1, skipped=3)`，不能报告全绿。 |
| `python -B -m unittest discover -s tests -p test_live_test_isolation.py -v`（门禁关闭） | 3 项通过；子进程禁止网络连接与 mcrcon/core.rcon 导入，验证门户 unittest 跳过、独立合成/随机地形脚本拒绝执行。 |
| `python -X utf8 -B main.py --config config.example.yaml --check-config` | `Configuration valid.`；只核对示例配置，不读取私有服务状态。 |
| 工具、目录与配方读取 | starter/daily/competition 为 9/31/36 个模型工具；125 项赛事目录、7 个行动计划；RecipeBook 加载 886 个产物，并读取木镐/木板配方及网格分类。不代表全部配方执行正确。 |
| Python AST / 文档链接 | 101 个受版本控制或新增 Python 文件语法通过；69 个文档相对链接有效，未发现合并冲突标记或本机绝对路径，`git diff --check` 通过。 |

唯一 ERROR 仍是 `test_survival_memory.SurvivalMemoryTests.test_corrupt_and_future_schema_databases_are_preserved` 清理临时 `memory.sqlite3` 时的 WinError32，后续 WinError267。首轮 842 项（39.024 秒）与最终复跑均出现同类错误；不是业务断言失败，但根因与修复仍未完成。本轮不删除原数据、不忽略清理异常，也不改记忆模块掩盖错误。

3 项跳过全部来自 `tests/test_speedrun_portal.py`，不是缺少 Ninjabrain JAR；5 项 Ninjabrain 引擎/离线 CLI 用例实际执行且未跳过。本轮没有新的实服门户验收。`test_crafting.py` 和 `test_random_lava_matrix.py` 是直接运行的脚本，默认 discover 只导入，不包含 unittest 用例；不能把被发现或导入当作这些能力测试通过。旧代码中的“已验证”、零伤害、20 轮/90% 成功率描述是目标或历史主张，没有本轮新日志支撑。

最新源码增加的实服测试若直接 discover 原会登录并用 RCON 改世界。本轮加 `BOTSLEEP_RUN_LIVE_TESTS=1` 门禁，RCON 依赖延后导入；显式执行还需 `MC_AGENT_API`、`MC_AGENT_PASSWORD`、`MC_RCON_PASSWORD`，可选 `MC_RCON_HOST/MC_RCON_PORT`。固定坐标命令针对 SleepBot，其他 `MC_AGENT_USER` 被拒绝。只在已授权的专用测试世界启用；运行命令及限制见 [DEBUG_GUIDE.md](DEBUG_GUIDE.md)。

模型主链仍没有绑定 `PROCEDURAL_TOOL_DEFINITIONS`，独立传送门/整树伐木/配方合成/雷达不是新增计分行动计划。`PortalTelemetryRecorder` 主动读取与 JSON 导出也未接入 EventMonitor，见 [ARCHITECTURE.md](ARCHITECTURE.md) 和 [MONITORING.md](MONITORING.md)。

## 历史：赛事任务工作区验证（2026-11-15，c21d623 → 783e152）

该轮只跑离线测试，没有连接 Minecraft、mc-agent-api、RCON 或模型。当时的工作区改动后经 `783e152` 提交并已合并；下表只作历史基线，不代表当前结果。

| 检查 | 本轮结果 |
| --- | --- |
| `python -B -m unittest discover -s tests -p 'test_competition_*.py' -q` | **67 项通过**，覆盖规则目录、服务器计分、缓存过期、任务生命周期、终态恢复、赛事预算、配置、客户端与赛事面板。 |
| `python -B -m unittest discover -s tests -p test_monitor.py -q` | **23 项通过**，覆盖事件监控与只读 HTTP。 |
| `python -X utf8 -B -m unittest discover -s tests -q` | **839 项，25.143 秒，1 项 ERROR**；唯一错误为 SQLite 临时文件清理 WinError32，后续 WinError267。不是业务断言失败，但不能报告全绿。 |

赛事边界：45 项明确计分目标中只有 7 项有显式行动计划，其余 scored 项虽可由服务器 advancement 评估和计分，但当前标记 unsupported、不可选择。54 项 conditional 默认不计分，只有显式 eligibility override 才启用；规则来源是 draft v2。score 只纳入服务器确认，不推算 normalized。结束检测评估 120 个非根目标；未知值可被记录为 unknown，但不能得分。

## 历史独立复核（2026-11-14）

旧虚拟环境缺少 PyYAML；安装 `requirements.txt` 后为 PyYAML 6.0.3，再进行全量验证。缺依赖时的首次运行含导入错误，不作为有效全量结果。

| 检查 | 本轮结果 |
| --- | --- |
| `python -X utf8 -B -m unittest discover -s tests -q` | **772 项，17.131 秒，0 跳过，`FAILED (errors=1)`；未全绿。** |
| `python -X utf8 -B -m unittest discover -s tests -p test_survival_memory.py -k corrupt_and_future_schema -v` | 1 项，0.049 秒，ERROR；定向复跑再次出现同类清理错误。 |
| `python -X utf8 -B main.py --config config.example.yaml --check-config` | 明确输出 `Configuration valid.`，通过；仅配置检查，不连接游戏。 |
| `python -m integrations.ninjabrain calculate --input data/examples/stronghold_throws.json` | 合成示例 CLI 成功，首选区块 `[128,0]`；不是实际世界定位或投眼验收。 |
| 工具目录与任务图实际导入核对 | starter 9项工具、daily 31项工具、daily 13项任务；`calculate_stronghold` 不在两工具目录中。 |
| 固定 Ninjabrain JAR 校验 | 通过。 |
| Python AST 语法检查 | 83个 Python 文件通过 `ast.parse`；不替代运行或行为验收。 |
| 相对 Markdown 链接核对 | 当前60个相对链接无损；不代表忽略目录中的私有证据已随 Git 分发。 |

全套唯一错误为 `test_survival_memory.SurvivalMemoryTests.test_corrupt_and_future_schema_databases_are_preserved`：Windows `tempfile` 清理临时目录中的 `memory.sqlite3` 时报告文件占用（WinError32），随后出现 WinError267。定向复跑再次出现同类错误。这不是业务断言失败，但仍使测试结果为 ERROR；尚未证实占用来源和根因，不能宣称已解决。更早一次单例尝试遇到 Python 标准库 TypeError，未取得有效隔离结果，不作为根因证据。

本轮仅更新文档，不修代码、不追加测试；未运行游戏、API、模型或真实投眼。代码核对确认配置驱动 sleep/starter/daily、单动作执行、独立单模型 worker、原生工具反馈、starter 9项/daily 31项工具及 SQLite 记忆已接入。游戏动作 `pending` 需 `--resume` 后重新观察，模型跨进程门禁的未知请求则需确认远端空闲后显式 `--acknowledge-model-idle`，两者独立。要塞仍仅独立 Skill/schema/CLI；完整赛事接口、Pi/OMP 式语义 compact、通用 reflex 任务恢复和水面导航等提案见 [HARNESS_INTERFACES.md](HARNESS_INTERFACES.md)，不能由日常运行时已接通推断全部落地。

以下历史报告中的 `.test-runtime/`、`.survival-test-runtime/`、`logs/` 及引擎缓存均受 Git 忽略，不随拉取分发。缺少原始证据时需获取脱敏副本或重新验证，不能仅凭路径认定接收端已有文件。

## 历史：2026-11-14 dev-ink 与 main 合并验证

在隔离工作区合并 `dev-ink 8ae68e9` 与远端 `main 65478da`，保留日常生存实现和上游要塞计算、投眼采样、接口设计文档。运行中的原工作区、API与游戏服务未重启或替换。下方15:40–16:35的实服记录属于原 `dev-ink` 运行，不代表合并后重新做过实服验收。

- 历史合并记录 `python -B -m unittest discover -s tests -q`：**772项通过，17.137秒，0跳过**；不替代其他环境的 ERROR 记录或本文首节的新结果。包含740项日常/原有回归、31项要塞模块测试及1项合并工具目录回归。
- Ninjabrain 1.5.2 官方JAR按固定SHA-256校验；JDK24.0.2下全部5项引擎/离线CLI测试运行通过。缓存JAR与编译产物受Git忽略，不纳入提交。
- `python -m compileall -q main.py agent core skills debug integrations`、示例配置 `--check-config`、监控JavaScript语法检查通过。
- 保留新版统一HTTP及未知动作处理；兼容 `MinecraftAPIError` 旧异常名称，投眼采样通过 `inventory()["result"]` 读取经验证的背包。7项新增回归覆盖实际客户端与模拟HTTP的返回结构、offhand、业务失败、非法库存、超时不重投及异常兼容。
- `calculate_stronghold` 的原schema保存为独立 `STRONGHOLD_TOOL_DEFINITION`；独立Python技能和CLI保留。生存模型目录仍为starter9项、daily31项，不广告尚未绑定调度器的动作。

历史合并验证没有登录采样、投眼、修改存档、调用模型探测或恢复死亡预算。18:32历史只读监控记录为HTTP200，原进程已因 `death_limit` 安全暂停；这不是当前在线状态声明。

## 历史：2026-11-14 日常生存实现与验证

### 修复后的加载与回归（16:26，Asia/Shanghai）

740项全套离线测试通过（15.126秒），较15:40版本增加28项：对角清叶3项、局部遮挡规划2项、失败状态恢复6项、紧急撤退观察15项、部分观察模型反馈2项。监控JavaScript语法检查通过，完整测试包含本机监控HTTP检查。

16:26:21在跨进程模型门禁确认 `idle`、游戏动作空闲后仅替换BotSleep进程，stdout `.test-runtime/daily-20261114T082621Z.stdout.log`。当时API/Java源码和进程未改；没有清除模型未知台账。监控 `http://127.0.0.1:18930/` 已恢复，初始生命/饥饿17、位置 `[1.7,122,0.5]`，夜间本地安全阶段。16:27实际触发短安全观察与近敌撤退检查；未发现合规终点时返回 `unsafe` 后等待新观察，没有把零位移算成脱困。

前一会话完整快照归档于 `.test-runtime/`，11步反馈链另见下节报告。新进程自己的清叶与采集证据须单独登记，不能把前一会话成功算作新补丁已通过实服验收。

16:35继续核验：新会话已80步、未暂停、监控HTTP200、stderr空；生命/饥饿17，仍在 `[1.7,122,0.5]`。白天 `time_of_day=8250`，但 `thundering=true` 且最近苦力怕6.5格，因此安全逻辑仍阻止生产。前两次模型请求分别于08:28:36/08:29:59 UTC发出，近敌抢占后等待返回并丢弃，最终 `llm_cancelled`；未并发，也没有可用 `LLM_RESPONSE`，本会话实际模型名仍未确认。08:32:49 UTC前的固定观察窗口内33次等待、27次撤退，撤退全为 `unsafe/executed=false`；新对角清叶、采集、制作均未实际执行。不能将其称为新补丁已经脱困，也不能把本地取消称为模型服务失败。限定窗口报告位于 `.test-runtime/`；当时运行快照 `.test-runtime/live-daily-verification-20261114.json`。当时机器人、API、游戏和实时监控继续运行，未改变天气或地图；此处不推断当前状态。

### 清叶、采集、制作与失败反馈实测（15:50–16:03，Asia/Shanghai）

当时官方 API 为 `1cfecc3` / 1.3.7。同一会话的 stdout 为 `.test-runtime/daily-20261114T074005Z.stdout.log`；以下均来自同一自然生存世界，没有给物、传送、修改时间或布置测试场。

| 北京时间 | 实际结果 |
| --- | --- |
| 15:50:46 | `clear_foliage` 清除 `[6,115,-5]` 橡树叶，目标复核为空气；原位操作、`collect=false`。 |
| 15:51:23 | `gather_block` 移除 `[6,115,-4]` 橡木，库存原木 `+1`。 |
| 15:51:53 / 15:52:21 | 木板 `+4`、木棍 `+4`，均按真实库存变化确认。 |
| 15:52:46 | 制作工作台返回后端 `missing_ingredients`；当时仅剩木板2个。API 的示例配方木种不代表必须使用该木种。 |
| 15:53:26 / 15:54:11 | 首次移动无位移，返回 `move_unverified`；模型随后改去已有工作台，实际从 `[7.7,115,-4.3]` 到 `[7.5,111.9,-3.5]`，之后观察 Y=111。 |
| 15:54:45 / 15:55:14 | 补采原木 `+1`，再次制板实际 `+4`。 |
| 15:56:09 | 制成木镐，库存 `wooden_pickaxe +1`。 |
| 16:03:19–16:03:26 | 夜间撤退只完成第一段树叶中继；两次完整观察因位置或生命变化失效，未出现第二段移动。游戏服务日志明确记录 `SleepTestBot was slain by Zombie`，随后重生。 |

完整响应自报 `qwen3.6-35b-a3b`。步骤84–94的11个动作均核对了模型调用、实际结果、下一请求中相同 `tool_call_id` 的反馈及后续响应，11/11配对正确。对应脱敏报告位于 `.test-runtime/`，含原日志行号。缺料后的下一请求15:52:53带上真实失败，15:53:23模型改选移动；移动失败后再次收到配对反馈并改换落点、补采，最终借助已有工作台制出木镐。当时不能计作成功自制工作台。

清叶、采木、制作均有后验，不再仅是模型提议；初始树冠已有实际下降，但一次清叶和下降不能证明所有树冠可安全退出。16:03:32重生后当时库存为空，不能把死亡前木镐继续记为持有。夜间死亡也说明长期生存尚未通过。`dig_unconfirmed` 本次未自然触发，仍只能引用离线覆盖。

重生后发现并修复：可见对角叶片被四邻限制拒绝；近处有遮挡的原木被远处未知可见性的资源挤出模型快照；清障后旧寻路失败未及时失效；撤退续段被完整生产观察拖延。清叶改为八邻身体高度，仍禁止自身整列和支撑，不盲挖或追掉落物；短撤退观察仍需新鲜状态和实体，技能逐段重新验证地形。

### 历史代码加载点（15:40，Asia/Shanghai）

15:40加载版本的整合测试 **712 项全部通过（12.008 秒）**，包含草取种和局部清叶。15:40:05 在跨进程模型锁确认 `idle`、游戏动作空闲后替换旧机器人，stdout `.test-runtime/daily-20261114T074005Z.stdout.log`。当时API/Java未改源码或重启。新进程已加载 31 工具版本，夜间本地安全处理运行，HP/food20，位置 `[7.7,115,-4.3]`；未清除任何模型未知台账或游戏历史。

此前同一天的新 API 会话中，07:29:03 UTC 的请求带上夜间拒绝的原生工具反馈；模型改选远树，07:31:48 后端真实返回 `stalled`，随后模型改为移动到工作台，07:32:41 仍 `stalled`。第二会话于07:33:50明确读到近木 `[6,115,-4]` 被 `[6,115,-5]` 遮挡，因而补齐局部清叶与可见性变化后重新规划。不能将“改选行动”记成采集或制作成功，也不能把零移动的安全拒绝记成脱困成功。

截至15:40的历史检查点，这些先前会话完整响应均自报 `qwen3.6-35b-a3b`；新进程当时刚处于夜间安全阶段，尚未有自己的模型响应。后续同会话清叶、采集、制作及死亡见本文顶部实测表，完整日常链仍待验收。报告保留为 `.test-runtime/live-daily-first-session-20261114.json`、`live-daily-second-session-20261114.json` 和最新 `live-daily-verification-20261114.json`。

### 新日常会话的真实检查点（15:23，Asia/Shanghai）

15:17:06 已结束只读维护进程并启动新 daily 机器人；当时官方 API、Java 未重启或修改。监控 `http://127.0.0.1:18930/` 已加载日常任务板。实际配置采用 `default`、180 秒模型超时、1000 步/4 小时预算；这只是有界运行，不是长期生存完成。

15:18:47 首次完整模型响应耗时 94.906 秒，`response.model=qwen3.6-35b-a3b`，提议采集 `[6,115,-4]` 的橡木。15:18:48 重新观察已到黄昏，返回 `safety_changed / night_requires_verified_sleep_or_shelter_route / executed=false`，生成配对工具反馈；随后仅本地等待。15:21–15:22 近敌触发多次撤退检查，有限搜索没有发现安全实地终点，返回 `unsafe / executed=false` 并冷却重新观察；没有移动请求挂起，也不能据有限样本声称整棵树物理上无路。15:23 生命/饥饿仍 20，位置 `[7.5,115,-4.5]`。

此检查点只有实际模型响应、新鲜状态拒绝旧动作和本地避险检查证据，尚无本会话采集、制作或完整日常生产链成功。未给物、传送、改时间或布置靶场。私有现场报告为 `.test-runtime/live-daily-verification-20261114.json`，stdout 为 `.test-runtime/daily-20261114T071706Z.stdout.log`；后续实测须按此会话追加。

### 离线验收范围

日常模式说明见 [DAILY_SURVIVAL.md](DAILY_SURVIVAL.md)。新增任务图、当前设施观察、安全策略、生产技能、逐块住所建造、长期记忆与单模型门禁；本段表示离线实现和回归范围，不表示普通世界已完成长期日常生存。

**历史日常整合命令：`python -B -m unittest discover -s tests -q`，740 项全部通过，15.126 秒。** 示例与实际私密配置均通过 `--check-config`；监控 JavaScript 通过 Node 语法解析，新增日常任务板/模型槽状态通过本机 HTTP 测试，未做浏览器视觉验收。未忽略源码与文档扫描未发现实际配置凭据；官方 API `1cfecc3b92210b1fe15a0d315850e3446e556f6a` 跟踪文件及参考项目保持未修改。

新增端到端离线证据：实际 collector、技能、harness、原生模型协议与本机假 HTTP 联通；12 项日常 runtime 覆盖熔炼装填→当前槽位→产物取出、未知转移不再观察/重放、开门→重新观察→入屋→关门、前侧精确站位→侧边两格床→实际库存减少。另 3 项低血测试从真实 collector 取得完整近邻证据，稳定低血可收获直接可食作物，继续掉血或近敌则抢占；2 项模型取消测试确认排队取消不发送请求，已发出的请求需排空后才能继续。

以下模块在当时的实现验证中分别实际执行并通过，暂不与历史测试数相加作为最终全套总数：

| 命令（仓库根目录） | 结果 | 主要证据边界 |
| --- | --- | --- |
| `python -B -m unittest discover -s tests -p test_daily_observation.py -q` | 46 项通过 | 窗口最多两个且近距落地串行读；未知槽不当空；读取不确定立即结束；住所门路线；低血食物最多14格邻域；草独立采样最多48额外读；相邻叶体最多32额外读。 |
| `python -B -m unittest discover -s tests -p test_shelter.py -q` | 21 项通过 | 假世界逐次补完 55 格；每次仅一格与一件消耗；门上下半格/朝向/闭合；保持出口、身体净空及读取预算。 |
| `python -B -m unittest discover -s tests -p test_survival_memory.py -q` | 30 项通过 | API/账号/世界隔离、同名多地点、TTL、死亡/维度失效、未知观察、事务、容量、总 JSON 字节预算和脱敏。 |
| `python -B -m unittest discover -s tests -p test_model_gate.py -q` | 7 项通过 | 线程/本机进程互斥、超时或进程中断后的持久未知状态、损坏台账拒绝、明确确认空闲前不重发。 |

观察与住所的源码/测试文件通过 AST 和尾随空白检查，`git diff --check` 通过。独立模块数是上述全套总数的子集，不应再次累加；独立模块通过不代替整条生产链的游戏验证。

当时还新增 `tests/test_daily_survival.py`、`tests/test_daily_skills.py`、`tests/test_daily_policy.py`、`tests/test_daily_runtime.py`，覆盖任务依赖、实际增减验算、本地安全与模型反馈整合。回归应检查：熔炼开始不等于产出、未知/部分转移保留 pending、模型返回后当前窗口已变化时不执行旧决策、开门后重新观察再进屋再关门、模型通道未知时仅继续本地安全行为。测试使用假世界/假模型，不能称为已在真实服务器完成这些动作。

**当前行为对历史模型超时记录的补充：** 下文 14:14 的自动退避重试是当时版本行为。当时单模型门禁把超时/网络中断视为远端请求可能未结束，重启和 `--resume` 不自动清锁；确认服务端空闲后才可显式 `--acknowledge-model-idle`。完整 HTTP 429/5xx 响应仍可按策略退避，二者不能混淆。

真实日常验收还需覆盖食物、熔炼/铁器、建屋/返家/关门、储物、耕种后续产出及自然失败恢复。`maintenance_ready` 只说明当前任务板条件，4 株活作物的 `renewable` 只说明可维护生产点，均不证明长期产量或夜间安全。运行中的运维 `maintenance` 也不是日常任务板已达到 `maintain`。

历史开发检查点由 HTTP 核验为`paused_for_development`、0 步、`pause_reason=daily_survival_implementation`；`ready=false`、`connected=false`、`maintenance=true`，最后游戏观察仍为 `2026-11-14T06:19:29Z`。新增 daily 代码当时尚未加载到自主机器人。本段没有新增真实成功声明；正式恢复后须按新进程与新会话补充，不能把旧观察或维护页在线当成当前游戏验收。

## 历史：2026-11-14 树冠分段撤退与失败重规划

当时仍只修改 BotSleep，API 保持官方 1.3.7（`1cfecc3`）。只读采样确认旧树冠并非物理无路：存在上升1格、下降1格、下降1格、下降2格到草地的路线；原先单步最多下降1格和最终三维距离增加的约束排除了它。真实地形中规划实际读取的71个体素已提炼到 `tests/fixtures/retreat_canopy_steps.json`，不含账号、密钥或服务器标识；未采样坐标作为未知处理。

`python -B -m unittest discover -s tests -q`：**390 项通过，5.868秒**。新回归覆盖四次逐格重新规划（前三次 relay、最后 ground）、两格下降净空、未知地形、失败落点排除、无路等待后重搜、威胁暂时离开仍持续撤离、死亡/维度变化清理，以及最后一次动作前状态已被推动或不再落地时不发送移动。另外6项边缘起点回归检查碰撞箱确定接触、未知或水浸支撑、扫掠空间侧向遮挡、威胁限制、完整实地路线缺失及发送前接触变化。假 API 的路线闭环证明规划与验收逻辑，不代替真实路径执行。

13:47:40 和 13:49:41，只读检查期间机器人自然被蜘蛛击杀，随后重生到新的位置。因此旧现场四步路线仅作为离线回归，恢复后必须按新位置重新观察。13:59:58 仅替换 BotSleep 进程并显式 `--resume`，API 与游戏服务器未重启；会话从夜晚无床等待开始，21步包含16次等待和5次撤退拒绝，均无实际位移。新现场中心脚下为空，但角色在相邻白桦树叶边缘获得支撑；API 的一位小数位置与整个人物碰撞箱落地判定解释了这项差异。14:02 在空闲边界切换只读局部采样，14:05:28 检查期间又被骷髅自然击杀并重生；这些事件均不是撤退或模型技能成功。现场证据继续记录在忽略目录 `.test-runtime/live-canopy-verification-20261114.json`，过程没有改地图、发物、传送或调整时间/难度。

### 恢复运行后的模型服务阻塞（14:14）

14:09:40 当时加载全部修复并启动新会话。新位置 `[7.5,115,-4.5]`，生命和饥饿值均20；14:09:45 开始请求模型。至14:14，前三次正式请求均在60秒后返回 `llm_timeout`，第四次请求进行中。每次明确 `executed=false`，harness 自动退避、重新观察后重试，没有伪造工具结果或回退到规则采集。监控 HTTP 可访问，运行中且未暂停。14:15 复查时第4次请求也已超时，机器人仍未暂停，监控HTTP200。

为区分上下文过大与外部链路问题，一次仅32输出 token 的小文本探测在TLS1.2下也于20秒超时，自动TLS探测连接失败；同一配置下只读 `/models` 在0.421秒返回HTTP200，仅列出 `default`。这证明模型列表可达，但不能保证推理后端可用，也无法取得当前 `response.model`；没有改密钥、模型路由或 TLS 配置。

当时修复的390项离线回归已通过，历史记录中监控和自主进程保留运行并遵守既有预算继续重试；该自动重试行为已被后续模型门禁替代。**这段新会话尚无真实模型响应、库存增长、采集/制作成功或同会话技能失败后的模型调整；真实树冠分段退出也尚未验收。** 不能把之前版本的成功记录移作本次证明。旧树冠四段地形回归、边缘支撑判断与当前服务阻塞应分别评估。

## 历史：2026-11-14 API 1.3.7 适配与真实运行

相邻 API 保持官方 `1cfecc3`，没有本地源码补丁或依赖变更。13:16 重启 API 后，日志出现 `WORLD ready after 3675 ms`，BotSleep 轮询至 ready 后继续；真实 `/status` 已返回 `speed=0`、`velocity=[0,0,0]`，只读监控 HTTP 200，页面包含格/秒的速度显示。后台进程及日志入口见本地忽略文件 `.test-runtime/processes.json`。

离线覆盖包括：`dig_unconfirmed` 延迟确认并入库、已移除但未拾取、缓存原方块仍未知、必要读取和 stop 失败、取消、死亡变化、复核预算、原生失败反馈配对、暂停与 pending 持久化，以及 `--resume` 只重新观察、不重放意图。真实技能与 harness 联合回归还确认不会重复 stop 阻塞主循环。新错误码的离线模拟不等于真实服务器自然触发。

`python -B -m unittest discover -s tests -q`：**362 项通过，6.868 秒**。其中包括撤退时短草/落叶通行、有限台阶与树冠退出候选、跳跃/下降头部净空、读取/节点预算、终点变化和真实位置验证；原版 API 的路径执行仍不能由离线测试代替验收。

实际运行的限制也如实记录：最初新版会话受近敌避险门禁接管，6 次撤退均未找到同层安全通道，随后暂停，没有模型请求。服务器在 13:21:58 和 13:22:30 记录被骷髅击杀；重启 BotSleep 后的新会话从树冠 `[9.6,113,-9.7]` 登录，实际库存为空。之前在旧 API 下做出的木镐、石镐均不再持有。第二会话的阻挡诊断确认存在树叶支撑和缺地，不能把这两段运行计作新版采集成功，也不能把新登录的 `last_death=null` 当作没有死亡。

继续验收的脱敏证据写入 `.test-runtime/live-api137-verification-20261114.json`，按会话区分 API 版本、模型响应、库存增长、失败反馈及安全暂停。整个过程沿用普通世界，没有测试布场、发物、传送、改时间或难度。

### 前一轮现场结果：安全撤退阻塞（13:39）

13:36:37 只重启 BotSleep 加载有界台阶/树冠退出候选搜索，API 进程保持官方 1.3.7。新会话仍未找到满足支撑、净空和远离威胁要求的终点：每次搜索 13 个站位、91 次方块读取，`termination=no_safe_destination`，有限阻挡诊断含身体空间中的橡树叶和白桦树叶。13:39:15 第6次 `unsafe` 后自动暂停，没有执行未经核验的移动。

三段新版会话共18次撤退失败，均由本地近敌安全门禁触发，没有模型请求，不能计作模型根据失败反馈自主调整。最终位置仍 `[9.6,113,-9.7]`、背包为空，当时监控可访问，API 和机器人进程在线但自动行动暂停。**新版下自主采集、制作和模型失败恢复尚未通过实测**；仍需解决当前树冠上的安全脱困路线。日志未自然出现 `dig_unconfirmed`，该错误的恢复分支目前仅有离线和本机模拟证据，不能声称已在真实游戏触发并恢复。

诊断边界：`no_safe_destination` 表示不满足当前搜索条件，不能证明游戏中物理无路。当前威胁比机器人低约6.9格，要求最终三维距离再增加2格会排斥部分下降路线；现有诊断未区分“没有连通实地”和“实地被距离条件排除”。后续需先补充该分歧的证据，再决定路线策略，不能仅据4个阻挡格放宽净空或落脚检查。

## 历史：2026-11-14 原版 API 与天然地图继续验证

当时仅修改 BotSleep，验收使用 **`mc-agent-api` 提交 `e11f2f3` 的原版源码**，未修改其配置或依赖。后续检查或拉取的官方更新不属于本段已验证版本，更新后的兼容性与行为需另行核验。继续使用已有普通世界与生存模式，没有为验收发放物品、传送、改时间、改难度或布置人工采集场。

- 离线回归：`python -B -m unittest discover -s tests -q`，**317 项通过**（5.597秒）。新增保守体素视线、原版字段兼容、掉落位置反馈及制作未知响应等回归。
- 12:49:22 自主采集橡木原木成功，方块消失且库存 `oak_log` 增加1；12:50:05 制作木板0→4；12:50:41 制作木棍0→4、木板4→2。
- 12:51:28 再次制作木板因没有原木返回 `missing_ingredients`，没有虚增库存。随后在动作完成且 `pending=null` 的边界重启机器人加载 BotSleep 侧修复，API 进程保持不变。
- 新运行继承检查点中的失败上下文，12:53:38 模型选择补采另一块原木，库存0→1；12:54:15 制作木板2→6；12:54:35 合成工作台0→1；12:55:09 放置工作台 `[7,111,-5]`，世界方块匹配且工作台库存消耗1。
- 同一运行内，各次成功技能结果均以匹配 `tool_call_id` 回传下一轮，无孤立或未闭合调用。重启不恢复旧原生消息历史，因此材料不足→补采属于**检查点失败上下文恢复后的调整**，不声称这段跨进程记录是同一原生工具事务。

### 同一会话内的真实后端失败恢复

以下记录均来自新会话，中途没有重启。表中 UTC 时间加 8 小时即 Asia/Shanghai 当地时间。

| 时间（2026-11-14，UTC） | 事件与验证证据 |
| --- | --- |
| 04:56:40 | `craft_item wooden_pickaxe` 实际返回 `missing_ingredients`；库存为木板 2、木棍 4，没有虚报木镐增加。 |
| 04:56:47 | 下一模型请求包含与原调用匹配的失败 `tool_call_id` 结果，错误码仍为 `missing_ingredients`，无孤立或未闭合调用。 |
| 04:57:19 | 模型改选 `gather_block oak_log [6,114,-4]`，没有重复缺材料的制作操作。 |
| 04:57:27 | 采集成功：原木库存 0→1，`block_removed=true`，目标方块为 `air`。 |

这证明了**真实技能失败→同会话原生工具反馈→模型换行动→实际库存增加**。与之区分，04:55:43 的 `move_to [7,111,-5]` 因目标已在容差内，被本地以 `llm_no_progress` 在执行前拒绝；对应失败反馈后，04:56:36 模型改选制作木镐。这后一段证明的是本地调用校验与有界修复，不能计作后端动作失败恢复。

脱敏报告 `.test-runtime/live-survival-verification-20261114.json` 覆盖前后两次会话，共检查 12 个模型请求，原生工具消息配对均正确，并分别标注跨进程检查点恢复、本地调用修复和同会话后端失败恢复。

上述证据覆盖模型自主采集、基本制作、工作台放置与失败后调整；**完整石器工具链、食物获取及长期生存仍未验收**。模型名采用服务返回的 `qwen3.6-35b-a3b`，不保证 `default` 路由以后固定指向该型号。该历史会话的脱敏原始证据在忽略目录 `.test-runtime/llm-20261114T044359Z.stdout.log` 和 `.test-runtime/llm-20261114T045216Z.stdout.log`，不提交私密运行数据。

## 历史：22:52 寻路与模型反馈修复暂停点

- `python -B -m unittest discover -s tests -q`：293 项通过，4.456 秒；输出保存在忽略目录 `.test-runtime/navigation-offline-tests.log`。
- 当时实验性的 API 补丁通过了 13 项导航测试与语法检查；**2026-11-14 按用户要求已全部撤回，未提交或推送，当前不再包含该测试文件**。仅保留 BotSleep 侧适配和回归测试。
- 真实运行已确认 `default` 返回 `model=qwen3.6-35b-a3b`，模型调用了 move_to/gather_block，失败结果已进入反馈。原有寻路多次 stalled；原地 range 内移动未产生位移；历史膨胀后的请求实测 51,524 tokens 超过服务 43,776 上限并返回 400。
- 实际地形读取确认 `[6,112,-4]` 原木从机器人 `[4.3,109,-5.5]` 几何可触达但被土墙遮挡。修复增加可见性、站位候选、结果诊断与上下文预算；当前测试覆盖这些回归，**尚未完成修复后的真实自主采集、制作验收**。
- 用户准备断电，停止后续真机测试。机器人、监控和 API 已停；Minecraft 保存全部维度后正常退出。下次须由用户明确恢复，再使用原版 API 与机器人观察真实库存增长；原版 API 未提供的视线等元数据仍属观察限制。

## 历史：离线自动化回归

```powershell
python -B -m unittest discover -s tests -v
```

前一轮睡眠模块验收结果：**101 项通过**。后续生存新增回归与真实验收记录见本文后续章节。原测试包括：

- 配置文件、环境变量与 CLI 优先级、类型和范围校验、凭据不回显。
- API 路由、响应结构、业务错误、网络超时、不重发写动作、出生前暂态就绪错误。
- 床头脚去重、占用/消失/不可达床、危险维度、怪物、死亡、取消、超时。
- 入睡和醒来证据，单人瞬时跳夜、多人等待、起床包先于时间或天气包到达。
- 单任务调度、停止后暂停、线程清理、聊天名单与格式解析。
- 配置到主入口的真实 HTTP 请求链：测试连接本机临时假 API，验证成功、无床和登录失败后的退出及清理。

离线测试不连接游戏、不调用模型、不执行 RCON。29 个 Python 文件也通过 AST 解析；`git diff --check` 通过。正常入口能在没有 mcrcon 的环境中导入和运行配置检查。

运行环境：Python 3.10.9、requests 2.33.1、PyYAML 6.0.2。离线结果保存在本地忽略目录 `.test-runtime/offline-tests.log`。

## 历史：独立真实游戏验收

当时使用 `.test-runtime/leaves` 内的独立世界，复制原目录的服务端二进制和依赖，不使用硬链接，不修改原服务器配置或存档。

| 项目 | 配置 |
|---|---|
| 游戏/服务端 | Minecraft Java 1.21.11 / Leaves |
| Java / Node | Java 24.0.2 / Node 24.20.0 |
| 游戏地址 | `127.0.0.1:25585` |
| 测试 API | `http://127.0.0.1:18920/api/v1` |
| 测试 RCON | `127.0.0.1:25595` |
| 世界 | `botsleep-test-world`，独立超平坦世界 |
| 测试机器人 | `SleepTestBot`，offline + direct |
| 测试平台 | 主世界 `(0,100,0)` 附近；红床位于 `(3,100,0)` / `(4,100,0)` |

API/RCON 使用独立随机口令，保存在被 Git 忽略的测试配置中。测试脚本检查隔离目录、端口、世界、机器人和进程身份，拒绝指向其他环境。

以下为历史测试命令。**用户随后将 25585 服改成了正常生存世界，现已不再是可破坏测试场地；该脚本会因世界名不符拒绝运行，请不要修改校验绕过。** 恢复专用旧测试世界后才可重现：

```powershell
python scripts/live_sleep_smoke.py --runtime .test-runtime
```

此脚本**会改动独立测试世界**：布置平台、设置午夜、放置/移除床，并启动真实 `main.py --once`。不要在用户正在查看或操作测试世界时运行。

最终三个场景均通过：

| 场景 | 结果 | 游戏内证据 |
|---|---|---|
| 夜间有床，第 1 次 | 主入口退出 0；`observed_sleep_then_wake` | RCON 观察到真实睡眠，时间 `18000 → 18` |
| 夜间有床，第 2 次 | 主入口退出 0；`observed_sleep_then_wake` | RCON 观察到真实睡眠，时间 `18000 → 20` |
| 夜间无床 | 主入口退出 1；`no_bed_nearby` | 未观察到睡眠，时间 `18000 → 18040`，没有跳夜 |

每次运行后机器人均自动登出。最终脱敏报告：`.test-runtime/live_sleep_report.json`；技能证据日志位于 `.test-runtime/logs/`。

首轮曾暴露“起床包先于时间包”的竞态：实际已经跳夜却误报中断。已补有界醒后确认窗口及回归测试，以上两次成功均来自修复后的源码；首轮报告保留为 `.test-runtime/live_sleep_report.initial-failure.json`。

用户随后要求进入查看、启动机器人并改成普通世界。当时 `.test-runtime/leaves/botsleep-survival-world` 为新随机种子 normal 世界，默认 survival、normal 难度、结构生成开启；原 `botsleep-test-world` 及下界/末地目录完整保留。Ink_bai 的 OP4 保留，未搬移旧玩家数据。生成器已经通过新 level.dat 确认是 `minecraft:noise` / `minecraft:overworld`，并非仅改 properties 的文字。迁移记录在 `.test-runtime/world_migration_report.json`，进程在 `.test-runtime/processes.json`。

## 验证范围

真实游戏验证了登录、正确床位查询、接近、交互、入睡、跳夜、醒来确认、无床失败和登出。

取消、危险维度、怪物、多床、断线、延迟状态包等边界已由离线测试覆盖，当时没有逐一在游戏中制造这些场景；没有验证长期生存、多人真实睡眠、插件自定义聊天或模型决策。

同步 HTTP 请求无法被 Python 取消信号即时打断；后端 `/stop` 也不保证所有动作立刻停止。当前控制器会停止后续动作，等待请求返回或超时，并在退出时登出。

## 历史：初期生存新增验证（同日）

当时源码 **197 项 unittest 全部通过**（历史结果）。新增覆盖六个生存动作的真实结果判断、材料扣除的规划模拟、参数/危险门禁、单动作互斥、执行前持久化意图、未知结果暂停与重启不重放、死亡回退与延迟包、扫描中死亡导致快照失效、手动请求忙态保护、步骤/运行时间预算、断线复用会话、世界隔离与损坏存档保护。37 个项目 Python 文件通过 AST 解析，`git diff --check` 通过。

真实游戏测试另建 `.survival-test-runtime`，使用 **25586 / RCON 25596 / API 18921**，账号 `SurvivalTestBot`，世界 `survival-smoke-world`。这是白天、和平难度的可破坏平坦测试场，泥土地板、24 个原木和24 个侧面石块。机器人从空背包开始，不授予物品；工作台必须自行合成并放置。运行真实 `main.py --mode survival --max-steps 80`，完成后以服务端保存的玩家 NBT 背包独立验算目标物品。

| 运行 | 结果 | 证据与恢复 |
|---|---|---|
| 首次预检 | 登录阶段失败，没有进入采集 | 暴露出生前 status 的精确 toFixed 初始化错误；客户端现于原登录 deadline 内重试该暂态，不泛化重试 internal |
| 初次完整流程 | 41步，120.92秒，退出0 | 石镐、石斧、石剑、熔炉各1；4次接近失败与1次未收集到掉落，调度器自行换目标，无补发材料 |
| 收紧寻路半径后的最终源码 | **38步，99.86秒，退出0** | 四件目标各1，工作台当时自制自放；原接近失败点直接成功，1次禁止挖自身上下列的保护拒绝后自行换目标完成 |

寻路修复将接近半径从3缩到2，保留实际距离不超过3.5的判断。原因是上游 GoalNear 按整格节点判断距离，合法终点的实际脚坐标可能超过技能交互门槛；未放宽成功标准。

完整报告：`.survival-test-runtime/live_survival_report.json`；每轮历史保存在带时间戳的同名前缀文件，stdout/stderr、决策和检查点也保留。两次成功后机器人均自动登出；专用 Java/API 已实际退出，25586/25596/18921 已释放。最终只读确认25585普通世界仍有 SleepTestBot 与 Ink_bai 在线，Normal 难度、Ink_bai OP4 保持。

脚本必须显式运行，不属于 unittest：

```powershell
# --prepare 仅允许不存在的新目录，拒绝覆盖旧场地。
python scripts/live_survival_smoke.py --runtime .survival-test-runtime --prepare
python scripts/live_survival_smoke.py --runtime .survival-test-runtime --start
python scripts/live_survival_smoke.py --runtime .survival-test-runtime --run
python scripts/live_survival_smoke.py --runtime .survival-test-runtime --shutdown
```

脚本固定校验目录、端口、世界、账号和进程所有者；不要绕过这些限制指向用户世界。现场测试依赖当前 Windows Java/Node 安装、相邻服务端缓存与 mc-agent-api 的本地依赖。

**这次 197 项版本的验收没有验证普通自然地图的长期自主生存**。当时食物获取、熔炼、建屋、战斗尚未实现；后续日常模块的实现及离线范围见本文顶部新增章节。饥饿/撤退/死亡恢复等边界主要由离线测试验证，不能将上述工具链测试视为这些能力的真实游戏验收。

悬空矿石回收测试同时检查中央承托、朝干燥深坑一侧的接物台及邻水面的保留，每个 tick 只放置一个方块。

复现实服斜下方两格的粗铁掉落。首轮普通寻路受阻后，下一轮清理同一列挡路岩石，保留脚下方块。

模拟角色在死亡后重新拥有石镐、空桶和打火石，附近有水源与熔岩。完整运行取水、浇筑、点火、进入下界，并检查全程无需重新制作铁镐。

在 Y=58、上方仍是实心岩层的矿道内放置角色，将上方水塘和已知地表入口分开放置。取水任务按已知地表高度完成出井，保留在干燥巷道原地装水的路径。

持续赛事可用 `python main.py --resume --unlimited` 启动。应用沿用现有账号与世界，将本次赛事的总用时和总步数设为无限，人工停止在当前拍结束后生效。回归用模拟服务器验证超出两个配置上限后仍执行三拍、可响应停止，并拒绝模型在仍有任务时提前结束。

山地熔岩点和死亡掉落回收用例覆盖两种长距离地表目标。低生命值携水者按八格接近井口，复活后的角色按十二格接近远处掉落，每段移动后重新观察角色状态。
暂时无法寻路至实际死亡点时，回收分支让出执行权。模拟另一个目标把角色带近后，只有角色实际看到掉落、且比上次明显更近，才重新尝试回收。

复现取水后仍只有 6.5 点生命的门户角色，用随身的一块粗铁、煤、两根白桦原木和工作台冶炼制盾，并核对水桶仍在背包。

实服山地复活点的逃生路线既有裸石，也有草皮和泥土。模拟夜间空手、7 点生命、僵尸相距 7 格：在侧壁封闭的两层土上实际挖出泥土，再用它封顶。以石地重跑，脚下石块完整保留。

下界任务的实服记录显示，开始后约 480 秒首次装水，约 630 秒因累计用时超时。模拟重放这两个时间点，确认首次取得水桶使任务继续。熔岩桶也计一次进展，死亡后重复获得同种物品不再延时，长时间停滞仍会退出。

实服 Y=48 矿道内重新炼铁并造桶后，旧取熔岩任务因 448.5 秒累计用时退出。回归覆盖首次造桶延长一次取熔岩阶段，并重建 Y=48 到 Y=−20、水平约 75 格的旧熔岩源：实际方块仍为源头时朝池边开凿台阶，坐标已变成石头时重新探索。

实服 Y=48 的打火石任务反复对七至十格外的砾石寻路失败。模拟在闪长岩墙后布置距角色七格的干燥砾石，验证机器人沿当前高度开凿两格高的通道，实际从砾石取得燧石。

实服矿道内，装备盾牌的角色在骷髅贴身时向下挖掘，挖掘屡遭射击中断，随后死亡。模拟夜间 5.3 点生命、背后不足一格的骷髅：逐拍实际执行举盾、转身面对射手与一次反击，脚下岩石保留。

实服复活点的地形采样显示，两格外低一格的石阶能遮断骷髅视线。按现场相对坐标重建地面、挡箭石块与射手，模拟验证空手受伤时移动到有遮挡的台阶，并核对目标位置的射线。

实服空手角色用挖出的泥土在 Y=69 过夜，黎明清除掩体状态后仍有泥土封在头顶。模拟实测离开时实际回收自己放置的顶盖，并核对开放的上方、无液体的侧面以及单拍写入数。

复核 4a86e4e 的评审报告后，在当前分支验证已执行的模拟挖掘分别收到数组、缺少 ok 的对象或非布尔 ok 时，事务进入未知状态且服务只收到一次动作。恢复进食已发写后报错时，本拍保留在恢复分支；采煤和出井改道也会让出已消费的写入拍。

实服 Y40 的矿工已采到粗铁，探测到 Y31、水平相隔约 11 格的熔炉。寻路失败和窗口冷却连续中断了多个制桶目标。回归用岩层阻断第一座炉子，模拟角色改用圆石制作并放置本地熔炉，熔出 3 个铁锭，核对每拍的写操作数。包含此用例的全量回归为 331 项通过。

### 山地矿井的成批取铁

实服在 Y26 装入 6 份粗铁后，单锭订单取走首锭便离开。模拟炉改为可逐锭出铁，分别验证角色在同一燃烧炉前收齐 6 锭、炉火提前熄灭时取走现货，以及超过等待期限后取走现货。

### 掩体内备盾

复现实服 Y=-7 掩体处的背包和生命值。角色用桦木补足 6 块木板，在掩体内制作并装备盾牌，收回工作台，顶盖仍在。同一场景的远距离骷髅不会触发用铁。

### 相同掉落物的重复寻路

实服的采铁父任务与矿道子任务从同一格走向同一掉落物，两次寻路分别用了 20.92 秒和 17.87 秒。专项回归验证两个采集器共享失败路线的短时冷却，角色换格后能重新尝试。

### 竖井内的工作台摆放

实服的桶和鱼桶目标先后因同一竖井里的工作台摆放被拒而退出。回归让自动选址及两个显式坐标先后得到 no_support 或 blocked_by_self，要求在下一拍尝试不同位置，最终做出熔炉，每拍至多一次写操作。

### 深层废弃矿井的洞穴蜘蛛

实服退路地形快照显示，角色和洞穴蜘蛛之间隔着多格深板岩，角色却多次从 Y=-25 左右退回上层。专项回归用相邻两条通道验证，只有身体上下都被厚岩层隔断的远处洞穴蜘蛛被忽略；出现能供蜘蛛通过的低矮通道、距离变近或角色受伤时恢复避险。

### 门户制桶时铁镐损坏

实服中铁镐报废后，背包仍有两把石镐和两锭铁，门户任务却切换到补铁镐。回归给角色两锭铁、一份粗铁和两把备用石镐，在已开始的取水任务中移除旧铁镐，验证三锭铁实际用于制桶并装水。

### 深层矿工上方的铁矿

角色在 Y=-26 三次看到 Y=-18 至 Y=-16 的铁矿，采矿目标却一直为空。回归仅在起点上方 8 格放置铁矿，验证采铁任务向上开阶、保留脚下踏步，并真实取得粗铁。

### 地表着火时的贴身敌人

实服记录中，复活后的角色被僵尸击中并着火，逃离熔岩的跳跃动作持续抢占防御。回归在草方块上同时触发燃烧与贴身攻击，核对角色能击退敌人；进入熔岩后仍优先脱离。

### 水流中的浇筑与黑曜石回执

独立生存测试服中，站在浅水里的角色反复游向另一处站位。回归从偏离格心的实际眼位验证射程、脚下支撑和支撑顶面的视线，另用石块遮住视线验证会重新选位。取回淬火水时，流过的浅水可透视，另一格静止水源会截住空桶。熔岩桶浇筑用例分别检查服务端明确报告黑曜石和仅报告桶消耗两种情况，两者都要读到实际生成的黑曜石。

2026-11-29 在独立 Leaves 1.21.11 和平难度生存服复核。平地预置水池、熔岩池、一个空桶、两把石镐、打火石、64 块圆石和 8 个面包。从空门框开始，155 拍、184.5 秒后换维度到 the_nether，服务端逐格确认主世界 10 格黑曜石与 6 格 nether_portal。角色模式为生存。原配置赛服的下界进度另行以其返回的维度验收。

### 山腹内与井顶骷髅的射线

实服 Y=72 的角色上方有闪长岩与石头，Y=78 的骷髅隔顶触发了撤退。回归复现这组相对位置，同时放入同层弓手。检查头顶和射线穿过的两层岩石，保留同层弓手、出现缺口和近期受伤时的防御判断。

独立普通难度服务器的实体与方块复核中，角色位于 (0.5,72,0.5)，固定骷髅位于 (-0.4,78,-1.7)。两层顶盖完整时未选中骷髅，移去射线穿过的上层方块后重新选中。另向判断函数传入近期受伤标志也可恢复选中。三次判定均无游戏写入。

### 门户工具共用一批铁

实服在 Y=39 的已探明铁矿取得一份粗铁，前往 Y=18 烧制打火石，随后又开始为桶采三份铁。回归从空工具包和四块铁矿开始，角色使用石镐采齐四份粗铁，一次装炉，分别做出打火石和空桶。

独立本地生存服从四块铁矿、煤、燧石、石镐、木材和工作设施起步。服务端于 17:58:13 收到一次装料，四份粗铁加一份煤，17:58:57 制成打火石，17:58:58 制成空桶。

### 在悬空岩壁下补矿道踏步

赛服在 Y=14 和 Y=8 的矿道碰到缺失地板的石壁，曾在相邻踏步之间来回绕行。独立 Leaves 1.21.11 生存世界复现两格断层，基线 `2460bce` 第一拍返回 mine:all_directions_blocked。修复版先放好两块圆石踏步，再开挖各自上方的岩壁，23 拍、19.4 秒后服务端确认一份粗铁入包并保留两块踏步。离线回归检查放置和挖掘顺序，另检查开放断层、不稳定顶块和旁侧熔岩时不放置。

### 地下寻路时保留挡水岩壁

赛服角色从 Y=6 往熔炉寻路，挖开一块障碍后，服务器记录了溺水死亡。现场没有保留被挖方块背面的读数。独立 Leaves 1.21.11 普通难度存档用头高石壁挡住侧方水源，基线 `7708cdd` 挖开石壁，服务端确认水流入矿道。修复后同一块石壁保持完整，把侧方水换成石头后仍能开路。另一次在读取路线期间让水没过头部，机器人在生命仍为 20 时交还控制，挖掘写入为零。

在 Y=6 的水池把角色生命设为 2。基线见到头部入水且氧气显示 20，第一拍仍停在水下。修复版在氧气字段尚未返回的第一拍向邻格空气游动，服务端确认角色出水且仍有 2 点生命。离线用例同时覆盖氧气为 20 和字段缺失两种起始状态。

### Y=50 铁矿断层脱困

赛服在 Y=50 的闪长岩断层三面受阻，此处高于原来的 Y=48 找铁门槛。独立本地生存复测分别布置了七格外的铁矿和无可见铁矿的断层。基线 `625cbad` 在两种地形都第一拍退出。修复版在有铁的巷道补好两格踏步，服务端确认取得一份粗铁（25 拍，19.5 秒）。在无矿地形先尝试常规下行，随后借完整岩壁补两格踏步，13 拍、11.4 秒后从 Y=50 走回可下行的 Y=49。另一次把矿石放在窄台外沿，成功挖开铁矿，但在 64 拍观测内没有收到粗铁。

窄台掉落另做了固定位置的对照。角色在 X=5.45，粗铁在 X=7.5，两者之间头高处有一格闪长岩。基线 `c810555` 在第二拍放弃回收，12 拍后背包仍空。把刚采出的掉落物接到已有的可开路回收逻辑后，机器人第二拍挖掉头顶障碍，下一次观测和服务端背包都确认粗铁入包。相同修复也在窄台采矿流程的 26 拍内收到一份粗铁。

### 在深板岩封顶的熔岩池取一桶熔岩

原服在 Y=−28 找到熔岩池后，最近两个源头都返回 no_clear_or_clearable_stance。只读采样保留了池岸 8×6×9 格方块，在独立 Leaves 1.21.11 世界还原同一地形。从原有矿道站位和空桶开始，基线 `131307a` 没有取得熔岩桶。修复允许持镐者从高出液面一格的实心岸上开凿干燥岩盖。模拟检查实际装桶、每拍至多一次写入、岸脚保留，以及岩盖侧面有水时保留岩盖。

最终树在复制的池岸用 11 拍、15.4 秒打开岩盖并取得熔岩桶。服务端背包确认一桶，生命 20，未进入熔岩。另一个从同地形启动的完整建门试验选择了采样范围以外的实体岩壁，寻路终止，门框为零。

在采样范围外加一间能施工的干燥岩室，再以水桶、空桶与打火石启动建门。旧版离开存水点后多次选择上层仍有熔岩的源块，连续两轮都未取到熔岩。取桶和建门现在共用近处源块选择，先检查角色伸手可及的直视源，再找表层或可安全开启的池顶。离线用例覆盖优先干燥池顶，以及侧面已有通路时直接取最近的源块。

### 深层取燧石的上行台阶

赛服在 Y=−53 为打火石取燧石，对水平约 18 格、垂直约 15 格之外的砾石多次执行约 25 秒的三维寻路。离线场景按相对坐标重建，用石镐沿已探明的砾石方向开凿上行台阶，抵达砾石后确认燧石入包。上行仍逐格核验落脚处和头顶。

独立 Leaves 服将砾石布在与现场相同的相对坐标。前 20 拍中，基线从 Y=−53 到 Y=−52，批读 924 格，耗时 29.0 秒；修复后到 Y=−49，批读 123 格，耗时 18.6 秒。开出台阶后还需拾取掉落的砾石，首次实测缺少这一步，180 拍内未得到燧石。为燧石优先回收已掉落的砾石后，89 拍、82.8 秒取得一枚燧石，服务端背包复核通过。

### 深层熔岩台阶改用身边的源块

赛服到达 Y=−54 时，原定源块距角色约六格。同一片岩层的扫描记录还有多个更近的源块。旧版沿原坐标继续开路，最终返回 `lava_bucket:no_safe_approach`。现在在靠近原目标后重新检查五格内、接近当前高度的源块，沿用取桶原语对岸脚和视线的检查。新候选动作没有进展时继续原有台阶。

独立 Leaves 1.21.11 服按现场相对坐标布置两处源块和可行走的矿道，基线六拍装桶，修复版三拍装桶。在原方向被封、侧面另有露头的对照矿道中，基线五拍后退出，修复版两拍装桶。两处均由游戏服务端清点背包。矿道和阻挡物为试验布置，赛服下界及该池实际装桶仍需独立观察。

### 山地窄路躲避苦力怕

赛服在 Y=78 的草坡遇到距离 5.6 格的苦力怕。旧版花 5.85 秒查找较长的退路，返回无路可走。现场在角色北边相邻两格已经记录到连续草地与两格净空。修复后，长直路被挡时可以沿两格干燥窄路先拉开距离，两步都须远离附近怪物并有可站立的地面。

在独立 Leaves 1.21.11 服还原当时已知的 37 列方块，将未知区域留空，并在原相对位置放置静止苦力怕。同步确认两格草地后，基线读取 184 格，角色未动；修复版读取 36 格并向北移动约两格，生命 20。该对照验证地形选择与实际移动，活动苦力怕的爆炸结果仍以赛服事件为准。

### 浮水采铁与受伤中断

赛服在 20:00 的下界准备阶段漂浮于水面，脚未着地，初始氧气 20。采岸上铁矿的请求持续 15.5 秒，其间发生溺水，官方 API 返回 `dig/interrupted`。旧版将整项下界任务判作失败并进入冷却。现在浮水角色先游上干燥岸脚，再采矿；已明确因受伤中断的敲矿请求会让下一拍重新观察方块、掉落和背包，未确认结果仍走原有事务冻结流程。

独立 Leaves 1.21.11 水岸场景中，旧版在浮水状态开始采矿。修复版游泳、开出岸脚，在 Y=65 干地站稳后采铁，服务端盘点一份粗铁。另在干地采铁过程中由服务器施加一次伤害，基线第一拍中断并退出；修复版第三拍完成，服务端同样盘点一份粗铁。

### 无限时出井任务按已攀升高度记录进展

赛服角色带着熔岩桶和空桶从 Y=4 攀至 Y=40。取水子任务仍在开挖时，赛事管理器在 262.8 秒终止了外层目标，当时记录的空闲时间为零。现在无限时模式只采信出井任务当拍观测到的主世界落脚高度。每累计 16 个不同的新高才打开下一阶段时间窗，重复走同一级台阶不会延长窗口。停滞超时和限时赛事使用原有时限。

独立 Leaves 1.21.11 角色实际开凿并从 Y=4 上升到 Y=32，共 112 拍、61.3 秒。同一串游戏观测给两个管理器并排回放，用加速的任务计时重现长途出井耗时。基线在第 92 拍、Y=27 超时，修复版保留目标直到第 112 拍，服务端坐标复核为 Y=32。

### 同时携带熔岩桶和空桶时的下界准备

角色死亡后重建物资，可能先取得熔岩，再拿到第二个空桶。在尚未选择铸门位置时，若已同时携带熔岩桶和空桶，下界任务会先补水，然后继续制作打火石。已发现的完整门框仍可直接点火。

独立 Leaves 1.21.11 的干岸场景中，角色持石镐、铁锭、熔岩桶与空桶，水源位于两格外。基线先找燧石，四拍后只有熔岩桶。修复版首拍装水，第二拍开始找燧石，游戏服务端分别清点到一个水桶和一个熔岩桶。

### 仍有耐久的主镐与下井备用镐

赛服角色在 Y=72 拥有一把铁镐、两枚铁锭和两份粗铁，准备再造铁镐。此前每拍都把两把的目标降为一把，导致反复摆下并拆回工作台。现在只有已有镐确实减少时才下调数量，原镐在筹备期间损坏仍能完成工具和工作台回收。

独立 Leaves 1.21.11 复现使用磨损 76 的铁镐和同批铁料。旧版 24 拍摆放工作站 12 次，服务端仍只有一把铁镐。修复版摆放两次，实际熔铁并合成，第 53 拍服务端确认两把铁镐。

### 矿道内从煤矿石岸脚取到封顶水源

赛服在 Y=53 站于煤矿石上，水源位于 Y=52。沿眼睛到源块的实际视线有两格石头，水源正上方及侧上方均为干岩。新逻辑只在角色站稳、持镐，且源块在下一层并可触及时，从原地按顺序挖开至多两格薄岩盖。每次开口前检查侧面和上方的液体与掉落方块，保持脚下方块不动。

在独立 Leaves 1.21.11 服还原现场 648 格方块及起始站位。基线 12 拍后向上离开、背包只有熔岩桶；修复版头两拍各挖一格石头，第三拍装水，第四拍确认完成。2.3 秒后服务端分别清点到一桶水和一桶熔岩，角色仍站在原煤矿石上。试验装备和生命值由本地场景设置。

### 已有双桶原料时先防备路上的骷髅

赛服角色在 Y=72 时能观测到 20 格外、比自己高三格的骷髅，背包同时有熔岩桶、空桶、铁锭两枚、工作台和木料。角色当时先朝水源前进，在路上受到多次箭伤。修复后在这个补给状态下，可先用一枚铁锭做盾，仍为打火石保留一枚；只有一枚铁锭时继续取水。

独立 Leaves 1.21.11 服在相同相对方向放置静止骷髅。基线前三拍先取水和找燧石；修复版第三拍做盾，第四拍执行装备动作。服务端清点一面盾、一枚铁锭和一桶熔岩。静止骷髅用于测量备装时机，活动骷髅的射击结果仍由赛服记录。

### 地下受伤时就地制作工作台和盾牌

赛服角色带着木料和五枚铁锭，在地下 6.53 点血时去取石壁另一侧的旧工作台，制盾前遭骷髅射杀。现在地下生命值不超过八点、且能补出工作台时，会检查旧工作台与眼睛之间的遮挡。视线通畅时仍可使用原工作台。

独立 Leaves 1.21.11 在 Y=5 设置石壁，两次从 6.5 点血、八根白桦原木和五枚铁锭开始。旧版先移动到墙后，拆旧台再摆台，9.5 秒装备盾。修复版在墙这一侧先做木板和工作台，第五拍制盾，第六拍装备，共 4.8 秒。服务端盘点为一面盾、四枚铁锭，原工作台与石壁仍在。本组未放置会攻击的骷髅，两次试验过程中的自然回血不同。对应版本全量 370 项通过，用时 195.273 秒。

### 受伤时从树冠走侧面落脚点

赛服从 Y=76 落到 Y=72 的过程中先后出现四次一点摔伤。树冠下方有干地时，受伤角色现在只会主动下落至多三格。原地挖树叶和侧移到邻列使用相同的落差判断。

独立 Leaves 1.21.11 在四格高的白桦树叶旁设置低三格的石台。两次均从 Y=76、14 点生命值开始。旧版挖掉脚下树叶，落到 Y=72，一秒后为 13.17 点生命值。修复版一步侧移，服务端确认 Y=73、生命值仍为 14，脚下原树叶保留。完整回归 371 项通过，195.632 秒。

### 蜘蛛绕过遮挡后恢复避敌

赛服夜间树冠记录先后观测到同一只蜘蛛从较低处爬到比角色高 1.1 格、距离 3.9 格，随后近身攻击。先前由于墙挡住视线而临时忽略的怪物，现在只在角色和怪物都处于原方块时沿用该判断，任一方换格即重新判断。

独立 Leaves 1.21.11 使用静止蜘蛛和一列白桦树叶。设置一次已知撤退失败，确认起始视线被挡，再把同一实体移到可见的较高位置。旧版仍未识别它，修复版立即重新识别并发出撤退动作。两次均未发生攻击。完整回归 372 项通过，196.326 秒。

### 挖到的原木落在两排土壁后面

赛服取白桦原木时，掉落物在高一格的地面上，上方还有一截树干。角色连续对物品所在格寻路失败。已知落物在同一排、相隔二至四格且脚下有支撑时，现在会逐格打开泥土，保留脚下台阶，走到物品旁边完成拾取。

独立 Leaves 1.21.11 按现场相对坐标还原记录到的土壁、树干和掉落物。基线尝试 18 拍，仍站在原处，未捡到原木；修复版第 6 拍完成拾取，耗时 4.6 秒。服务端确认背包有一根白桦原木，原树干和用于落脚的土块仍在。在此修改的独立源码快照上，373 项完整回归通过，195.942 秒。

### 树冠寻路失败后短距离移动的朝向

连续两次没到达同一落脚点后，BotSleep 会短按前进。官方 control 接口的 yaw 单位是弧度。修复了这个分支误传角度的问题，并按目标距离缩短按键时间。

独立 Leaves 1.21.11 的目标为正东一格、低三格的一块石台。复现两次未到达的状态后，旧版向东南偏移，最终在 [2.24,72,1.37] 落地；修复版发出 180 毫秒的正东短按，服务端确认最终站在 [1.40,73,0.50] 的目标石台。两次从 14 点血起步，最终采样分别为 14 和 13。此项验证的是朝向与最终站位。对应源码快照的 372 项完整回归通过，196.510 秒。

### 在深层岩体中开出施工面、封顶并进下界

建门位置埋在岩体中时，从矿道开出干燥通道，保留脚下岩层和侧面的石模。确认有水或落砂风险的开口会中止。双桶在回熔岩池时保留冷却水，在高处先浇上梁再冷却。门点燃后，从施工侧填平冷却沟、清掉入口上方模板，走进已激活的门。重新启动时，从本地存档读取施工位置，并先用实际门框下梁核验。

独立 Leaves 1.21.11 还原赛服实测的 720 格深层熔岩池和岩体，周围补深板岩。角色从 Y=-54 的原始矿道出发，预置钻石镐、水桶、空桶、打火石和施工材料。旧版没有挖出门框。修复版在 272 拍、241.3 秒内完成开道、补液、浇铸、点火、入门，服务端验证 10 格黑曜石及维度 minecraft:the_nether，角色满血。

另一次从相同原始场景开始，运行 229 拍、210.0 秒后，服务端确认已成形 8 格。退出客户端和 Python 进程，保留世界、背包和 SQLite。新进程重新登录，自动找到原施工位，再用 53 拍、48.6 秒完成剩余两格并进入下界，结束满血。上述三段逐拍计数均未超过一次写入。独立回归 378 项通过；合并本轮树冠和土坡修复后 379 项通过，用时 199.821 秒。

### 在水中返回高处矿井前先找干岸

赛服采铁途中，矿井入口在 Y=75，角色在 Y=59 至 62 的水中仍反复朝入口游动。多次溺水伤害令生命从 16.73 降至 6.73。矿井入口高出当前水面站位至少四格时，现在先由现有上岸逻辑寻找附近可落脚的干岸，落地后再恢复前往矿口。

独立 Leaves 1.21.11 按相对高度搭建水池、近岸和高处矿口。旧版 34 拍、23.9 秒后仍在水里；修复版 6 拍、2.8 秒内连续两拍在 Y=63 的干地上站稳，结束满血满氧。两次试验均未发生溺水伤害。这个受控水池验证寻路选择，地形与赛服原池不同。对应源码快照完整回归 374 项通过，197.592 秒。

### 已点燃的门口按实际动作让出下一拍

入口仍有圆石时，如果本拍已经向服务端发送移动操作，等待下一拍再拆入口。三维寻路在本地找不到路线时可以立即挖一格。独立 Leaves 1.21.11 在基岩短通道旁放置有效门及一格圆石，逐拍比对黑板计数与 SQLite 写前日志的调用。旧版第二拍只发出一次挖掘却计为两次。修复后第一拍只有移动，第二拍只有挖掘，计数与写前日志逐拍吻合，服务端确认圆石消失。离线回归另覆盖移动失败后保留圆石的分支，381 项完整回归通过，200.544 秒。

### 重伤矿工提前避开迎面僵尸

赛服有一次角色剩余 6.73 点生命、只有镐可用，在挖下一阶时僵尸由 12 格逼近，最终连续受到三次近战伤害。现在生命不超过 8、手边无盾或近战武器时，会在撤离半径内提早回应同层且没有遮挡的僵尸类敌人。

独立 Leaves 1.21.11 同场对照，满 7 点生命上限的矿工和启用原版 AI 的僵尸相隔 11 格。旧版先挖两拍，在第 3 拍、相距 5.4 格时撤退；修复版在第 1 拍、相距 11 格时撤退。两次有限时长测试均未受伤。另在静止僵尸前以 8 点生命起步，修复版一步退开四格。离线另检查有盾、生命恢复和有整道岩壁时保持原触发距离。382 项完整回归通过，201.760 秒。

### 转向能用斜井抵达的铁矿

赛服在 Y=48 和 Y=32 均发现侧下方暴露的铁矿；旧采铁逻辑忽略十格以下的矿脉，继续向东。石层中观测到的铁矿若能按每前进一格、下降一层的台阶抵达，现有斜井会转向矿脉，保留逐步检查岩层、支撑和液体的要求。

独立 Leaves 1.21.11 重建第一处的相对高差与位移，用均匀岩体和一个暴露面作对照。相同起点、石镐及背包下，旧版第 21 拍才选中矿脉，第 110 拍（87.3 秒）取得粗铁。修复版第 1 拍就转向，第 77 拍（63.2 秒）取得粗铁。两次均由服务端确认入包并满血结束。离线另核对优先选择可抵达的矿脉、保留正下方远矿，以及在 Y=16 时能向 Y=2 的侧下方铁矿转向。383 项完整回归通过，202.291 秒。

### 自动放置误选火把时换一个位置

赛服在两格高矿道里先后将随身工作台、炉子自动放向同一支火把。服务端两次明确返回 `place_failed`，并报告火把仍在原位。现在收到已确认的选点拒绝后，任务在下一拍检查附近有支撑的空格；显式选中的格子也被拒绝时再换一个位置。写入状态未知时仍由事务日志冻结。

独立 Leaves 1.21.11 重建相同高度的窄矿道和距角色两格的原位火把，初始携带粗铁、煤、工作台及圆石。旧版第一拍返回相同拒绝并结束任务。修复版另选格子放台、合成炉子并放置，在 44 拍、26.3 秒内取得 1 铁锭。服务端确认火把保留，角色满血。另用虚拟接口连续拒绝自动选点及第一个显式格，核对三拍各只有一次写入、第三拍在另一格放置成功。384 项完整回归通过，202.838 秒。

### 为合成器保留配方里的工作台

赛服地下准备制作合成器时，制作铁镐的子任务摆下唯一的工作台，上层配方随即为取回原料拆台。在没有可复用工作台时，现在会多备一张供制作使用。独立 Leaves 1.21.11 矿室中预置一张工作台、八个铁锭、原木、木板、手柄和一处红石矿。旧版在 11 拍内摆台 6 次，背包始终没有铁镐或合成器。修复版摆台一次，采红石、制投掷器和合成器，并回收工作台；10 拍、12.4 秒后任务完成，服务端确认铁镐、合成器、工作台各一个。每拍最多一次写入，结束满血。完整回归 385 项通过，203.313 秒。

### 从矿道下到另一层的砂砾带

赛服 Y=7 到 Y=-19 的砂砾隔着岩体，直接寻路连续六次失败，角色原地停留约 156 秒。采砂砾时现在也会选择下方 32 格内已探明的干燥砂砾，用保留回程踏面的斜井接近；挖掘进度按实际目标高度计量。

独立 Leaves 1.21.11 在均匀深板岩内放置相同高差、相近水平偏移的砂砾层。基线第 7 拍返回 NEEDS_AI，仍在起点。修复版首拍选定砂砾，沿台阶降至 Y=-19，并在 131 拍、163.7 秒内取得打火石，满血结束。一次较早的独立试验也挖到砂砾，反复放置、挖取后被重复动作检测中断。离线另外覆盖较近但贴熔岩的砂砾以及原地踏面。386 项完整回归通过，203.616 秒。

### 给砂砾的随机掉落留出实际重试次数

为了制作打火石，角色可能需要在同一格反复放下砂砾、挖掘并捡回。重复动作检测现在只在同一目标刚放下的砂砾经成功挖掘、背包数量也恢复时清除重复记录，最多认可 44 次放置。挖掘失败、未收回砂砾，以及超出次数后的原地重复仍可触发恢复。

独立 Leaves 1.21.11 准备两块砂砾和一把精准采集铁锹，令前 14 次回收稳定产生砂砾。旧版在挖到第 5 次后误报并退出。修复版完成 14 次，测试夹具将铁锹换成普通铁锹，第 15 次挖到燧石；第 32 拍、19.8 秒完成打火石，结束满血。387 项完整回归通过，用时 203.880 秒。

### 井内断镐后补制石镐再出井取水

赛服取水时两把石镐先后耗尽。角色抵达 Y=26，背包有圆石、木棍和木料，原出井任务在硬岩前退出。现在仍优先走已开的路；需要挖硬岩且没有镐时，先检查随身材料与可用工作台，补镐并收回随身工作台。井壁有圆石可用时优先做石镐，保留铁料。

独立 Leaves 1.21.11 矿室按赛服断镐后的物资配备。旧版三拍返回 surface_escape:no_pickaxe，仍在 Y=26。修复版在同一起点用背包材料制台、制镐、收回工作台并向上挖通。另在较高的封闭岩层内挂载完整取水目标，从 Y=26 到 Y=65，167 拍、153.9 秒后服务端确认取得水桶；石镐、工作台各一，原有 3 铁锭保留，全程位于搭建的场地内，每拍至多一次写入，结束满血。完整回归 388 项通过，用时 204.372 秒。

### 出井时保留砂砾下挡水的岩层

赛服在 Y=50 的事前扫描依次看到闪长岩、砂砾和水。挖开头顶闪长岩后水灌进井道，角色经九次溺水伤害死亡。出井台阶现在会先看下一落脚点的顶盖和覆盖层，避开需要站在砂砾或积水正下方拆除顶盖的路线。若已站在砂砾顶盖下，可沿相邻干燥踏面横移或退一阶。

独立 Leaves 1.21.11 按 1,344 格赛服水底与上层采样重建，按事前岩柱和放置记录还原顶盖与后方两格通道，测区以外补岩。每拍至少间隔 1.85 秒，旧版挖掉顶盖，在 Y=50 的水流中滞留，47 拍后以 7.67 生命触发测试停止。修复版从同一干燥起点起步，50 拍、90.8 秒到达能直接看到天空的位置，服务端确认顶盖闪长岩保留，全程满血、满氧。取消拍间隔的旧版另一次也挖掉了顶盖，但赶在掉血前游出水面。此对照记录实际差异。389 项完整回归通过，204.911 秒。

### 在无顶盖的深水柱内持续上浮

赛服低氧时连续记录已上浮，但服务端连续多拍仍报告角色潜水，Y 约为 50.4。现在根据动作回包里的离水状态报告是否已出水；在低氧且头顶四格均为水或空气时，延长向上的单次按键，减少两次操作之间被下降水流推回井底的距离。顶盖、邻近气穴和动作状态未知仍分别走原有处理。

独立 Leaves 1.21.11 还原同一处已贯通的水柱，两个角色均以满血在 Y=50 起步，每拍至少间隔 1.85 秒。旧版 44 拍、80.2 秒仍在井底，生命降到 7.83，触发测试停止。修复版 9 拍、15.3 秒到 Y=61.7，服务端首次确认头部脱离水面，最低氧气 2、全程满血。比较止于第一次能呼吸；行走上岸由其他试验覆盖。389 项完整回归通过，204.069 秒。

### 出生点连续死亡时保留远处的装备掉落

赛服带铁镐和桶在井下死亡，随后又在约 80 格外的出生区域连续空手死亡。现在只在重复死亡区域与原装备位置相符时放弃该处掉落。出生区连续遇险时先推迟远处回收，之后确实靠近、能看到物品时再恢复。死亡事件逐条消耗前一条生命的背包快照，并按所在方块向下取整保存位置。同批事件各有独立地标。服务端报告世界尚未就绪时保留死亡与背包观测，等可以行动后再评估寻路。

独立 Leaves 1.21.11 用三次真实死亡分别重建携装备死亡和出生区的两次空手死亡。旧版在第三次死亡后丢弃原目标。仅修地点选择时，可以保留目标，但世界还在加载的六拍被计成寻路受阻。完整修复后，由夹具把角色带到原掉落点约十格外，角色在世界就绪后自行走近拾取；服务端确认铁镐、桶各一，SQLite 留有三个不同的地标。另在离线测试中一次性投递三个死亡事件，检验负坐标、原区域再遇险和加载期零写入。390 项完整回归通过，205.609 秒。

### 无时限赛制中的深井采矿进度

赛服采铁一路从 Y=76 下降到 Y=22，旧监督器只在 Y=60 给过一次时间。任务最终被切换时，距离最近一次有效进展仅 34.4 秒。无时限运行现在每开拓 16 个新的更低高度便重置当前目标的用时计量，折返和原地停留无法增加额度。限时赛制仍按原规则只认可一次，总比赛计时独立。

独立 Leaves 1.21.11 让角色从 Y=76 开挖，两套监督器读取同一次真实行程的每拍状态。夹具把单任务超时设为 55 秒。旧版在第 134.9 秒放弃，修复版在 Y=60、44、28 三次记录进展，保持目标直至服务端确认取得一个粗铁。全程 245 拍、210.4 秒，结束满血。离线另验证持续停在 Y=22 仍会超时。391 项完整回归通过，用时 205.727 秒。

### 从干燥平台封住铁矿旁唯一的进水口

赛服在 Y=22 的贴水矿脉取得三块粗铁，剩余矿石临水，旧版转向另一处更深的矿脉。现在站在干燥踏面时可以用随身垫块封住可触及的单个侧面或上方水口。采矿仍需下一拍按正常条件重新检查矿石。遇到多面进水、熔岩、砂砾顶盖、含水方块或未探明的邻格时跳过。

独立 Leaves 1.21.11 按赛服 1,080 格采样、已挖三块铁和已铺平台记录还原同一干燥落脚点，起始背包有三块粗铁。旧版 120 拍、92.1 秒后仍只有三块；修复版先封水再挖，5 拍、3.0 秒，服务端确认四块，生命 20。另从更早的空背包状态起步，两次旧版各取得一块，新版一次取得两块，在狭窄矿柱上中断。该较早起点仍待改善。392 项完整回归通过，用时 206.038 秒。

### 洞外怪物守住掩体时沿干燥岩层撤离

赛服 Y=15 的角色带着三块粗铁，遭爆炸后躲入掩体。生命 13.42、饥饿 17，天亮后洞外仍有五至八格内的怪物，角色继续等待，进入下界的目标在等待中超时。现在井下持续受围至少 45 秒、角色已站稳且近期没有受伤时，检查远离最近怪物的侧向岩层。每拍只挖一格或前进一步，原顶盖保留。四周和踏面均需有稳定岩石支撑；一步之后仍在警戒范围时，先确认再下一步的岩层。服务端确认角色进入已挖出的侧道后再更新掩护位置。

独立 Leaves 1.21.11 按赛服 968 格地形重建，将僵尸、苦力怕固定在现场相近距离，背包放三块粗铁。白天对照中，旧版 205 拍、75.2 秒始终原地，未制桶。只检查下一格的中间版本走一格后受砂砾阻挡，134.5 秒仍在等待。完整版本沿侧道远离怪物，重新执行熔炼，213 拍、106.0 秒取得桶，全程满血，原顶盖仍是圆石，每拍至多一次写入。另一次夜间试验从生命 13.5 和未消费的受伤事件起步，角色先重新下挖设防，再沿侧道脱困；209 拍、105.9 秒取得桶，生命保持 13.5。393 项完整回归通过，用时 207.842 秒。

### 怪物挡在斜前方时沿封闭岩道侧移

赛服洞门外的怪物移动后，向东第一步的最近距离曾从 5.94 降至 5.92 格，沿同方向四步则可增至 6.41 格。先前版本只认可第一步拉开距离，需要等怪物换位置。现可核验四步的全部侧壁、踏面、顶盖和前壁，每一步与最近敌人的预测距离都须达到 5 格，最大允许接近 0.4 格，终点必须更远。井道缺块、末端积水、过于靠近目标时跳过。

独立 Leaves 1.21.11 保留 968 格赛服地形，把两只驻守怪物移到侧路斜前方。满血起步旧版 205 拍、75.3 秒，仍在原掩体，没有桶。修复版 218 拍、112.0 秒撤出，熔三块粗铁并制成桶，满血、原顶盖保留。394 项完整回归通过，用时 208.655 秒。

### 工作台留在炉边时继续使用仍有足够耐久的铁镐

赛服刚从掩体撤离，制成一把铁镐后从 Y=15 下到 Y=5。工作台留在炉边，背包还有七个白桦原木、五个木板、木棍、煤和两把石镐。此前每次深挖都要求携带成品工作台，铁镐耐久略低于 220 后便折返去做第二把。现在可另做工作台的四块木板和下井备用的十六块木板都充足时，按持有工作台的矿工计算当前路段所需耐久。木棍不能折算为工作台原料。

独立 Leaves 1.21.11 从 Y=5 以一把已消耗 32 耐久的铁镐和相同木料起步，另放置可探明的钻石矿脉。旧版第一拍即要求第二把铁镐，49 拍后仍在 Y=5，零钻石。修复版用原镐下到 Y=-2，49 拍、34.2 秒取得三颗钻石；服务端确认满血和一把铁镐。离线另外比较仅有四个原木和大量木棍的情况。395 项完整回归通过，用时 209.160 秒。

### 没有井口地标时从石顶下接近高处水塘

独立 Leaves 1.21.11 从 Y=55、两把石镐与木料起步，没有铁、桶或打火石。角色自行采铁、熔炼并制成打火石和空桶，爬到 Y=68 后，旧版向 Y=75 的水源反复直接寻路。上方仍有数层岩石，旧井口也没有地标。现在，当最近可见水源高于角色且水平距离不超过 16 格时，用其高度复核周围的石顶，满足地下条件便继续走安全台阶。平地和露天仍按原取水路径处理。

从停滞时的同一份实际井道地形单独比较，旧版 9 拍后报告 NEEDS_AI，服务端背包无水桶。修复版 28 拍、22.1 秒，从 Y=68 抵达岸边，服务端确认水桶，生命 20。从初始矿室重新开跑也已经自行装水。396 项完整回归通过，用时 209.736 秒。

### 下井前补给与低血量出井

独立 Leaves 1.21.11 的同一处露天矿口有三只鸡，角色满血，持石镐、石剑，无食物。旧版第六拍到达 Y=70，背包没有鸡肉。修复版第七拍到达同一高度，服务端确认携有两份鸡肉。另从白天 Y=52 封闭矿室、生命 1、饥饿 17、无食物起步。旧版 23 拍下降到 Y=48，饥饿仍为 17。修复版先开上行台阶，猎取并吃下牛肉，45 拍、40.1 秒后饥饿回到 20，生命开始恢复，每拍最多一次写入。本次完整回归 398 项通过，用时 266.579 秒。

### 从山体矿室取水、浇筑并进入下界

独立 Leaves 1.21.11 从 Y=55 的封闭矿室起步，提供石镐、石剑、木料、煤和垫块，场景内布有铁矿、砂砾、山顶水塘与岩浆池。该角色自行挖铁、熔炼、取燧石、制作打火石和空桶，第 357 拍取得水桶，第 361 拍取得岩浆桶。此前门框的下层立柱附近曾在门洞内意外生成黑曜石，原石镐挖了 30 秒后超时。现在浇筑前先用模具保护门洞，两种朝向都从门洞外送冷却水；已有黑曜石阻塞时先取得足够等级的镐。放置上层模具前也会处理身体跨格与远离施工台阶的情况。

含岩浆落水逃生改进的连续复测在同一原门框位置完成。服务端分别在门框八块、九块、十块时确认门洞内没有黑曜石，随后读取到六个传送门方块。第 540 拍、389.5 秒角色实际处于 minecraft:the_nether，生命最低 20，每拍最多一次写入。本次完整回归 401 项通过，用时 212.331 秒。这是独立测试世界内从石器和原材料到下界的验证，赛服分数根据赛服记录单独统计。

### 跌进岩浆和近身遇袭时的逃生方向

独立 Leaves 1.21.11 复现装桶后跌入六格宽岩浆池、镜头朝池心的情况。旧版在 3.37 秒内死亡。修复版核对刚才站立的干燥岸格，转身跳泳，6 拍、1.62 秒上岸，最低观测生命 11。三格外的受伤矿工撤退另用真实僵尸伤害事件和一格向下的窄台阶验证。旧版查 146 格、三批地形，选路结束后仍留在原处。现版本先看直通的长路线，受阻时检查两步可走的近路，两批共查 25 格，发出一次移动并到达低一格的平台。空旷平地继续优先走较远的直路。包含上述改动的完整回归 401 项通过，用时 212.331 秒。

### 深水湖面返回远岸

独立 Leaves 1.21.11 从水面起步，最近的草地距起点约十三格。旧版游了 110 拍、47.1 秒，仍未登岸。首版能找到岸边，但在头部已经露出水面、氧气尚未回满时丢失方向，110 拍后仍在水中。现版本验证水线附近有两格净空的陆地，持续游向该处。潜入深处或水下低氧时仍先上浮。相同地形下第 82 拍、36.1 秒踏上草地，生命与最低氧气均为 20，每拍最多一次写入。402 项完整回归通过，用时 224.808 秒。

既有门框维修另以实际受阻存档复测。开局提供三颗钻石、木材、打火石及原有石镐，角色先制作工作台和钻石镐，再挖去门洞内的黑曜石。第 19 拍、28.4 秒服务端确认进入下界。

### 2026-11-30 暂停时的比赛服和空手开局记录

比赛服从 11 月 29 日 13:44 运行至 11 月 30 日 00:05。起始 110 分，停止时 125 分、10 项成就，角色在主世界。赛服记录确认过山地出井、装水、取得岩浆桶。23:33:34，下界任务累计计时 613.4 秒，距上次进展 47 秒，触发单任务超时并推迟 1800 秒。当时已取得四块粗铁，正在准备燧石。23:34:25 角色在地下死亡。随后调度器一度转向获取黑曜石，走的是制作钻石镐的材料链。00:03:34 下界目标恢复资格，00:04 重新接回用桶浇筑的路线。暂停时角色满血，正在开采制桶和打火石所需的铁，尚无赛服进入下界的维度或成就记录。

另在独立服用空背包从山顶起步，区域内布置树木及矿物。角色自行获得白桦木、工作台、木镐、石镐、粗铁和铁锭。第 350 拍、290.2 秒，采燧石返回 `gather_flint:nothing_to_dig`，该拍记录到两次写入。这两项现象留待恢复测试后排查。此前从石器和基础物资起步的独立服验证已实际进入下界。
