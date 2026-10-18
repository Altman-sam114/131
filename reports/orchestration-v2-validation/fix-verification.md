# 本轮发现并关闭的问题

最终状态以同目录完整输出为准。以下为早期失败的实际断言或可复现现象；均未通过调用真实模型解决。

| 问题 | 修复前证据 | 修复与复验 |
| --- | --- | --- |
| 旧恢复成功仍算失败 | baseline 109 项中 `test_429_restarts_same_fake_cli_session_with_goal_resume`：期望 succeeded，实际 failed | 每轮启动重置上一轮 unresolved_execution_error；fake CLI 恢复测试及完整套件通过 |
| 窗口与故障参数不生效 | UI 提交 failure_cooldown_seconds/window_duration_seconds，后端读取其他字段 | 规范字段与兼容别名，HTTP 断言 70 分钟=4200 秒、90 分钟=5400 秒；浏览器与 API 复验 |
| 审核、任务动作、排序未对齐 | UI decision 未被后端识别；action 被当目标编辑；排序包含已运行任务；明细重复返回裸 tasks 导致 movable 丢失 | 明确 task_action/review 字段与版本；仅重排可移动 ID；HTTP 与浏览器审核、取消、排序通过 |
| 超输出验收被错误接受 | `print("x"*100000)` 进程快速退出时 verify_acceptance 返回 passed=True | 退出后仍核对输出文件大小，并检查遗留子进程组；有界输出/超时测试通过 |
| 强度丢失 | 浏览器首次保存 Gemini low 后实际 effort=null | 模型输入 blur 的第二次 change 不再清空有效已选 effort；UI 保存与 API 内容比对通过 |
| 小屏复选框文案竖排、页头遮挡 | 最初 390px 截图：checkbox width:100% 挤压文本，固定 topbar 遮住标题 | 限定 checkbox 自动宽度与 flex，移动 main 增加页头空间；320/390px 截图人工复查通过 |
| 旧 smoke 依赖 --last/固定 tuning | import-local 断言要求 --last、service_tier 与固定 low | 改为明确保存的 fixture session ID；能力未知时不注入 effort/tier；smoke 29 项通过 |
| 非 Codex shell 被 argv 重排 | smoke 的 `if ...; then ...; fi` 经 shlex.join 后出现 shell syntax error | managed_command 对非 Codex 字符串保持原命令；原生确定性测试进程恢复通过 |
| 无 reset 的配额等待死锁 | 已知 blocked 但 reset=None 会返回永不启动 | 按保存的冷却和窗口安排重试，标注 quota_unknown；专项通过 |
| 精确续接不可用后未换新 | 新增 fallback 测试期望 new，实际 resume | Simulator 续接保留精确 session ID；选择器排除失败 Run 及失效 session；新会话读取已接受交接；专项及最终套件复验 |

无未解决的离线测试失败。Windows 原生 ConPTY 跳过和其他真实环境待验项列在独立清单；不能据此报告真实 OS/provider 通过。
