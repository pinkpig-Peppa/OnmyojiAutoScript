# OnmyojiAutoScript 渐进式升级路线图 (P0 → P3)

本文档记录参考 `zzliux/assttyys_autojs` 拟人防封细节与实战稳定性经验制定的 **P0 → P3 (#1 ~ #17)** 升级清单，供人工开发与后台定时自动化任务按优先级依次推进。

> **自动化执行约定**
> 1. 每次自动化运行仅认领**排在最前面的 1~2 个未完成项 (`[ ]`)**，按最小侵入原则实现代码与单测。
> 2. 涉及 `tasks/*.py` 中 `while` 循环行号变动时，必须同步执行：
>    `python -B dev_tools/audit_task_loops.py . --md-only docs/task-loop-inventory.md`
> 3. 提交前必须通过：
>    - `python -B -m compileall -q module tasks dev_tools deploy script.py server.py`
>    - `python -B dev_tools/audit_task_loops.py . --check`
>    - 全量单元测试 (`tests/`)
> 4. 完成后将对应条目改为 `[x]` 并创建独立分支/PR（绝不暂存 `config/` 下的本地用户配置与数据库文件）。

---

## P0：核心防封拟人 & 突破保级 & OCR 形近字容错（已完成）

- [x] **#1 账号级习惯点击热点偏移 (`Habitual Hotspot Bias`)**
  - 目标模块：`module/device/human_click.py`、`module/atom/click.py`、`module/device/device.py`、`script.py`
  - 说明：基于 `config_name:serial` + 控件名/ROI 生成确定性 SHA-256 均值偏移（落在安全区 `[0.28..0.72]` 内），使不同账号形成各自稳定的点击习惯，告别全员死盯几何正中心。
- [x] **#2 回合/任务安全边界微休 (`Burst Micro-Break`) + 调度时间正向随机抖动 (`Schedule Jitter`)**
  - 目标模块：`tasks/Script/config_antiban.py`、`module/config/anti_ban.py`、`tasks/Component/GeneralBattle/general_battle.py`、`script.py`、`module/config/config.py`
  - 说明：连续活跃 `15~30` 分钟后仅在单局结算完成或任务切换的安全边界自动微休 `2~5` 分钟（同步清理 `stuck_record` 并确认回合进度，绝不在点击流中途打断）；任务成功延迟 `next_run` 自动叠加正向随机抖动（上限不超过间隔的 25%）。
- [x] **#3 战斗结算双侧拇指人体工学带加权采样 (`RuleClickErgonomic`)**
  - 目标模块：`module/atom/click.py`、`tasks/Component/GeneralBattle/battle_wait.py`
  - 说明：替代全屏均匀撒点，按横屏双手握持习惯在右侧拇指弧带（50%）、左侧中上带（25%）、左侧中下带（25%）加权高斯采样并严格避开战利品/聊天/右上悬浮按钮。
- [x] **#4 拟人三次贝塞尔变速曲线滑动 (`plan_bezier_swipe`)**
  - 目标模块：`module/device/human_click.py`、`module/device/method/minitouch.py`、`module/device/method/windows_impl.py`、`tasks/RyouToppa/script_task.py`
  - 说明：双随机控制点三次贝塞尔弧线 + minimum-jerk 起步慢、中段快、收尾减速驻留参数化 + 生理微颤；修复寮突 `flush_area_cache` 硬编码直线 `swipe_adb` 问题。
- [x] **#5 零外部依赖汉字字形相似度容错 (`hanzi_similarity`)**
  - 目标模块：`module/ocr/hanzi_similarity.py`、`module/ocr/text_validation.py`、`tasks/Exploration/base.py`、`tasks/Component/SwitchSoul/switch_soul.py`、`tasks/DemonEncounter/data/answer.py`
  - 说明：覆盖阴阳师毛笔字体高频形近字簇与偏旁结构特征，严格保护独立数字冲突（如二十七章绝不误配二十八章），提升探索选章、按名切御魂与逢魔答题鲁棒性。
- [x] **专项：个人结界突破自动降级与保持 57 级对手 (`keep_level_enable` / `target_level=57`)**
  - 目标模块：`tasks/RealmRaid/config.py`、`tasks/RealmRaid/script_task.py`、`tasks/Component/GeneralBattle/general_battle.py`
  - 说明：每页识别 9 格对手等级；高于 57 级自动执行 0 耗票「退 8 + 刷新」降级（长冷却自动挂起让出调度器）；单卡微升 58 级自动「退 6 打 9」拉回；同级页不依赖第 1 格，在当页首攻目标稳定执行「退 4 打 9」保级。

---

## P1：战斗感知增强 & 体力/奖励闭环优化（已完成）

- [x] **#6 战斗绿标/红标点击落点拟人化与式神受击框动态微偏**
  - 目标模块：`tasks/Component/GeneralBattle/general_battle.py`、`tasks/Component/GeneralBattle/battle_wait.py`
  - 验收标准：绿标/红标点击不再固定落于单一像素点，支持式神脚底/躯干安全区内按账号习惯采样并带检测重试保护；补充离线单测。
- [x] **#7 结界突破（个人/寮突）勋章优先级与失败冷却黑名单记忆**
  - 目标模块：`tasks/RealmRaid/script_task.py`、`tasks/RyouToppa/script_task.py`
  - 验收标准：同一页/同一轮寮突对单次战败目标记录页面内局部跳过掩码（不仅限于 `WhenAttackFail.CONTINUE` 的模板识别），避免因战败标志遮挡重复撞同一硬骨头；补充单测。
- [x] **#8 探索狗粮满级检测多帧投票防闪烁误判**
  - 目标模块：`tasks/Exploration/script_task.py`、`tasks/Exploration/base.py`
  - 验收标准：准备界面 `满` 字图标受特效闪烁影响易单帧漏检或误检，引入 2 帧确认机制并在换狗粮拖拽时采用贝塞尔拟人拖拽节奏；补充单测。
- [x] **#9 悬赏封印协作弹窗智能过滤与战斗外延迟处理优化**
  - 目标模块：`tasks/base_task.py`、`tasks/WantedQuests/`
  - 验收标准：记录近期已拒接/忽略的协作特征摘要与冷却窗口，避免短时间同特征动画抖动触发重复截图校验开销；补充单测。

---

## P2：场景鲁棒性与资源调度精细化（已完成）

- [x] **#10 御魂/觉醒/业原火加成（Buff）开关状态精确校验与防漏关兜底**
  - 目标模块：`tasks/Component/GeneralBuff/general_buff.py`、`script.py`
  - 验收标准：任务因异常或次数耗尽退出前，若任务声明了开加成且开关仍处于开启态，确保安全关闭加成并记录日志；补充单测。
- [x] **#11 庭院卷轴展开/收起与镜头左右偏移自适应复位**
  - 目标模块：`tasks/GameUi/game_ui.py`、`tasks/GameUi/navigator.py`
  - 验收标准：庭院处于最左（町中侧）或最右（宠物侧）镜头偏移导致常规入口不可见时，支持水平拟人轻扫自动找回探索灯笼与底部卷轴；补充单测。
- [x] **#12 地鬼 / 逢魔之时集结与首领战阶段自适应截图节流**
  - 目标模块：`tasks/DemonEncounter/`、`tasks/AreaBoss/`
  - 验收标准：集结倒计时等待阶段动态放宽截图间隔降低 CPU/GPU 占用，进战后立即恢复常规帧率并刷新 `stuck_timer`；补充单测。
- [x] **#13 百鬼夜行豆子数量自适应调节与高优式神概率撒豆策略**
  - 目标模块：`tasks/Hyakkiyakou/`
  - 验收标准：支持根据飞行位置与冻住/加速 Buff 状态调整撒豆节奏与点击横向预判偏移，避免无脑连点固定坐标；补充单测。

---

## P3：长期运维可观测性与体验打磨（已完成）

- [x] **#14 每日任务运行耗时、胜率与掉率本地轻量统计汇总**
  - 目标模块：`module/logger.py` 或 `module/script/daily_stats.py`
  - 验收标准：按日期与配置名汇总各任务执行轮数、胜负场次、防封微休次数与异常恢复次数，零外部依赖持久化 JSON 摘要；补充单测。
- [x] **#15 绘卷/活动爬塔通用体力与门票耗尽平滑降级切任务**
  - 目标模块：`tasks/ActivityShikigami/`、`tasks/base_task.py`
  - 验收标准：门票或体力不足弹窗出现时立即优雅收尾并按恢复周期重排 `next_run`，不触发 3 次连续失败告警；补充单测。
- [ ] **#16 寮突破进攻节奏动态拥塞退避（根据剩余突破进度调节间隔）**
  - 目标模块：`tasks/RyouToppa/script_task.py`
  - 验收标准：突破进度较高且剩余目标较少时平滑调整随机等待区间，减少多人同时抢同一结界导致的空点冲突；补充单测。
- [x] **#17 错误自愈经验库 (`error_learning`) 过期样本定期衰减清理**
  - 目标模块：`module/device/error_learning.py`
  - 验收标准：对长期未命中或版本更新后失效的历史恢复记录增加容量上限与时间衰减清理，保持 SQLite 库轻量高效；补充单测。
