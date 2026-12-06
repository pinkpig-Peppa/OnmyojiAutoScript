# 任务失败间隔、有界预算与循环治理约定

GUI 的「执行任务失败后设定」（`scheduler.failure_interval`）决定一次任务失败后的下次重试时刻；任务内部与公共辅助层的有界预算则保证失控循环能够在确定时间内退出并交回调度器。两者共同构成 OAS 的防卡死与恢复基线。

## 1. 失败调度与检查点隔离

- **业务失败间隔守恒**：任务真实失败时，从失败结束时刻起按该任务的 `scheduler.failure_interval`（`server=False`）计算 `retry_at`，不再被服务器刷新时间、旧任务启动时间或固定短间隔覆盖。
- **未完成任务检查点（`TaskCompletionGate`）**：在 `log/task_retry/<config>.json` 中持久化未完成业务任务的 `not_before`。配置热重载、后台重启或其他任务触发均不会提前已推迟的重试时间；但未完成任务处于等待窗口时，其他已到期任务仍可正常调度，只有该任务到期后才优先重试。检查点仅在该任务完成、被用户在配置中关闭或手动把 `next_run` 提前（如“立即运行”）时释放。损坏的检查点会自动重置，不阻断调度。
- **环境恢复隔离**：`GotoMain` 采用独立的 5 分钟短退避周期；`Restart` 与 `GotoMain` 的重试下限记录在 `recovery_not_before` 中，绝不覆盖当前固定的未完成业务任务名称。
- **防风控与多实例协同**：`TaskCompletionGate` 选出候选任务后，仍依次遵守 `AntiBanGuard` 作息唤醒窗口与 `InstanceGuard` 跨进程排队令牌。

## 2. 全局与公共层流程上限

- **任务流守卫（`TaskFlowGuard`）**：所有经 `Device.screenshot()` 的 `/tasks/` 调用栈受双层时间上限保护——默认无进展上限 `420s`、硬上限 `1800s`。普通点击、动画或清空检测记录均不续期；仅经确认的页面进展可续期无进展预算，仅战斗计数推进可重置硬上限。可在 `GlobalGame.Battle.battle_timeout` 配置更长的等待（或无进展上限），Nian/DemonEncounter/Dokan 等任务还声明了各自的 `flow_limit_seconds` 预算。调试模式调用 `disable_stuck_detection()` 时同步暂停该守卫。
- **导航累计有界预算（`_NavigationBudget`）**：`GameUi.goto_page` 默认限制累计 `max_steps=64`、`total_timeout=180s`、`max_recoveries=2`、`max_polls=256`；页面来回切换与未知页恢复均**不重置**总预算。
- **公共等待与弹窗动作有界化（`BaseTask`）**：
  - `wait_until_appear`、`wait_until_disappear`、`wait_animate_stable` 未显式传入超时时默认受 `_default_wait_timeout()`（至少 `420s`，不短于配置的战斗超时）约束，超时抛出 `TaskRecoveryFailed`；显式传入超时参数时保持返回 `False` 的布尔语义。
  - `ui_reward_appear_click` 与 `ui_get_reward` 通过 `click_confirm_once` 与单次领取源触发避免对领奖源按钮重复连点。
  - `_burst`（协战突发弹窗）限制在 `12s` 内单次点击并通过连续两帧新截图验证弹窗消失或发送方横幅替换，且在 `finally` 中无条件恢复调用方的 `detect_record`。
  - `ui_click`、`ui_clicks`、`ui_click_until_disappear`、`ui_click_until_smt_disappear`、`ui_click_multi_scale` 均采用有限时间窗 + `_ui_verify` 双新鲜帧确认。
- **点击响应校验与确认重试**：`click_verification` 在点击前后比对局部像素，拦截对无响应控件的盲目连点；`click_confirm_once` 仅允许非消费类确认/关闭按钮在连续两帧上下文未变时消耗唯一许可重试一次。
- **多尺度模板搜索网格上限（`module/image/scales.py` & `RuleImage.match_multi_scale`）**：本地与图像服务统一限制单次多尺度网格最多 `2048` 个采样点，拒绝非有限边界与无法推进浮点数的极小步长。
- **有界 ESC 恢复与失败现场安全重入（`recover_by_escape` & `failed_task_recovery`）**：
  - 单任务最多发送 3 次回退动作（模拟器走 ADB `KEYCODE_BACK`，桌面客户端走 `VK_ESCAPE`），第 4 次直接抛出 `TaskRecoveryFailed`。
  - 恢复后若已回到庭院或离开原失败页面，主动回退旧任务调用栈，避免陈旧中间态继续执行；跨任务切换前强制校验庭院落点。
- **低端机性能预算与对弈重复点击策略（`PerformanceProfile` & `repeat_policy`）**：
  - 开启 `low_spec_mode` 后，普通等待预算按 3 倍放宽（空闲等待 `180s`、登录总预算 `900s`），战斗长等待保持 `300s`，截图最小间隔放宽至 `0.8s`（战斗 `1.5s`），操作最小间隔 `1.2s`，并同步启用图像帧缓存 `10s` 与 OCR `30s` 超时重连保护。
  - `chess_repeat_unrestricted` 仅在活动 `TaskFlowGuard(command='Chess')` 且非协战弹窗期间豁免对弈竞猜重复押注点击限制。
- **拟人点击与本地错误经验学习（`human_click` & `error_learning`）**：
  - `RuleClick` 统一采用截断高斯区域采样；`Control.click` 在 `window_message`（含桌面客户端与模拟器）上注入最小急动度三次贝塞尔悬停轨迹并在异常中断时保证按键释放，在触摸后端仅保持驻留按压而不产生滑动。
  - `error_learning` 以本机 SQLite 记录有界恢复经验（最多 5000 条、单上下文上限 200 条、30 天硬过期、14 天未命中衰减与版本更新失效定期清理，绝不存储可执行动作或点击坐标），仅在同一任务/设备/模式连续两次恢复后任务明确成功时复用稳定等待时长与首选页面识别顺序；可通过 `python dev_tools/error_learning.py show|export|prune|clear --all` 审计、手动清理或清空。
- **跨进程 RPC 与部署安全基线**：
  - OCR 与图像 RPC 服务统一采用无 `pickle` 的有界二进制数组编解码器（`module/base/array_codec.py`），彻底拒绝任意 `pickle` 载荷；单机默认监听 `127.0.0.1`，WebUI 未配置口令时自动拒绝非回环来源请求。

## 3. 静态循环盘点与回归门禁

仓库提供可复现的 AST 静态盘点脚本 `dev_tools/audit_task_loops.py`，扫描全部 `tasks/`、`module/` 与 `script.py` 中的 `while` 循环及 `success=False` 调用，并生成 [task-loop-inventory.md](task-loop-inventory.md) 清单。表中的“无显式终止候选”仅表示局部语法未检出显式计时器/计数器退出分支（运行时仍受外层 `TaskFlowGuard` 与 `_NavigationBudget` 兜底），用于指导后续逐任务精细化改造。

常用命令：

```powershell
# 更新 Markdown 循环盘点表
python -B dev_tools/audit_task_loops.py . --md-only docs/task-loop-inventory.md

# 输出完整 JSON + Markdown 盘点产物
python -B dev_tools/audit_task_loops.py . log/task-loop-inventory.json

# CI 门禁检查（校验全库零语法解析错误且 tasks/base_task.py 零无界 while 循环）
python -B dev_tools/audit_task_loops.py . --check
```
