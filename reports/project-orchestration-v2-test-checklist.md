# 项目编排 v2 独立验收清单

日期：2026-10-18，Asia/Taipei。供后续其他 agent 独立复跑；不需要了解前一会话。

**本轮及默认后续验收只允许 fake CLI、mock、fixture、simulator 和本地确定性测试进程。禁止真实模型、真实推理 API、真实 Codex 编程会话或计费探测。本文“待真实验证”是交接记录，不构成执行授权；必须等用户另行安排。**

实现说明：`reports/project-orchestration-v2-implementation.md`。原始设计：`reports/project-orchestration-v2-2026-10-18.md`。本仓库继续遵守用户 AGENTS：删除默认 trash；不覆盖原有改动；不多开子 agent；若后续涉及 iOS，唯一允许本机模拟器 UDID 前缀 FAC4325D，本任务无需 iOS。

## 从干净的独立验收现场开始

1. 在 `/Users/a114514/Desktop/codex/k8scodex` 先读 `git status --short`，保留全部已有修改，不 reset/clean。用 Python 3.11+ 和 Node；浏览器用已安装的 Playwright/Chrome。
2. 不启动现有生产任务服务，不修改现有数据目录。Python 套件自行创建临时数据库和项目目录；使用下面的离线入口，避免误触真实 CLI 或外部网络。
3. 执行：

```sh
python3 tests/run_offline.py
python3 tests/run_offline.py --smoke
node tests/automation_time.cjs
python3 -m compileall -q app
node --check web/projects.js
node --check web/model-catalog.js
node --check web/workbench.js
node --check web/app.js
node --check web/automations.js
git diff --check
```

预期：155 个 Python 用例中 154 通过、Windows 实机用例跳过 1 个；smoke 输出 `smoke ok`（29 个函数）；Node 时间测试 7/7；语法及 diff 检查退出 0。失败时保存完整命令、退出码、stdout/stderr、平台/Python 版本；不要改用真实模型重试。

专项可独立运行：

```sh
python3 tests/run_offline.py tests.test_cli_launch_policy tests.test_model_catalog tests.test_codex_adapter_events
python3 tests/run_offline.py tests.test_orchestration tests.test_orchestration_api
```

Python 的下列每一行均可用完整 test method 名复跑，例如：

```sh
python3 tests/run_offline.py tests.test_orchestration.WorkflowTests.test_three_incomplete_turns_then_exactly_one_successor
```

这些用例的前置条件均由 setUp 自动建立：临时项目、SQLite、可控时钟和 SimulatorRunner；测试完成不会改动用户项目。

## P0 / P1：权限、目录与上下文

| ID / 状态 | 前置与步骤 | 预期结果 | 已验证证据 / 失败时保留 |
| --- | --- | --- | --- |
| C01 模拟已验证 | 运行 `tests.test_cli_launch_policy`，覆盖 new/resume/automation/recovery/local-mac/local-win，以及短别名、config 覆盖 | 最终 argv 恰好一个 --yolo，无冲突审批/sandbox/full-auto；无 --last | `python-unittest.txt`；失败保留 fake CLI 捕获的 argv |
| C02 模拟已验证 | 同套件执行含中文、空格、%PATH%、绝对 Windows 可执行文件与 profile 的启动 | 参数逐项不变，无 shell 展开；Worker 不降回 workspace-write | 同上；实际 Windows OS 待 O02 |
| C03 模拟已验证 | 运行 `test_handshake_paginates_and_never_creates_a_session` | 仅 initialize、initialized、分页 model/list；不发送 thread/turn/start | fake RPC capture；失败保存方法序列 |
| C04 模拟已验证 | 运行 `tests.test_model_catalog` 的字段、hidden、default、effort、第三方路由测试 | Claude/Gemini 及扩展能力保留；picker id 与提交 model 分开；不使用 GPT 白名单 | 28 个目录用例输出；失败保存 fixture 和目录 JSON |
| C05 模拟已验证 | 同套件切换 home/profile/auth/config/catalog 引用/binary/env、TTL 和 refresh | 缓存不串上下文；失效有 freshness/source/error；旧观察时间不被伪造更新 | 同上；失败保留 context fingerprint 与脱敏响应 |
| C06 模拟已验证 | 同套件模拟缺命令、旧协议、分页重复、坏 JSON、超时、鉴权错误 | 仅明确协议缺失才走显式 raw debug 降级；不静默填官方菜单；无无限等待 | 同上；真实版本矩阵待 R01 |
| C07 模拟已验证 | 运行 `test_dynamic_catalog_fixture_and_task_model_override` 和 `test_missing_model_stops_and_manual_model_requires_explicit_selection` | 单任务模型/强度覆盖到 wire ID；消失模型不自动替换；手动 ID 必须明确选择 | HTTP 测试输出；失败保存 Run.config_snapshot |
| C08 模拟已验证 | 运行两个 `test_worker_*`（在 WorkflowAPITests） | 控制面通过 Worker 发现；返回 Worker 实际 cwd/用户上下文；RPC 只有只读方法，registry.tasks 为空 | HTTP/Worker fixture capture；真实账号待 O01 |
| C09 模拟已验证 | 运行 `tests.test_codex_adapter_events`，将 DONE/429/error 放进工具与模型文本 | 文本保持普通输出；仅结构化执行错误/配额触发状态；内部 retry 不作为最终失败 | 6 个事件测试输出 |

## P2：完成协议与任务组织

以下方法位于 `tests.test_orchestration.WorkflowTests`，除另有注明。

| ID / 状态 | 前置与步骤 | 预期结果 | 已验证证据 / 失败时保留 |
| --- | --- | --- | --- |
| S01 模拟已验证 | `test_three_incomplete_turns_then_exactly_one_successor`：A 三轮 incomplete，第四轮 complete，随后 B | 前三轮始终 A；验收后仅一个 B；重复结算不重复推进；每轮 nonce/session 不同 | 事件中的两次 task.completed 与 5 个 launch；失败保留数据库和 requests |
| S02 模拟已验证 | `test_invalid_result_variants_never_advance` 和 `test_missing_result_bounded_protocol_repair` | 缺失/半截/重复字段/旧 ID/nonce/revision/越界/错验收集均不推进；协议修复有上限 | receipt.validation 与 handoff_invalid；失败保存原始结果文件 |
| S03 模拟已验证 | `test_nonzero_exit_cannot_complete_and_auth_is_permanent` | 非零退出即使有 complete 也不完成；401 等待登录，不定时复活 | Run 失败原因及项目 needs_auth |
| S04 模拟已验证 | `test_acceptance_is_independent_from_claims`；TimeAndVerifierTests 的 command pass/fail/timeout/output bound | 模型报 passed 不能覆盖失败规则；只运行预设 argv；超时/超输出失败；不计网络重试 | receipt.verification；失败保留 argv 与有界输出 |
| S05 模拟已验证 | `test_manual_review_revision_and_duplicate_protection`、`test_review_changes_and_skip` | waiting_review 前不推进；通过一次、修改后续原任务、跳过可推进；旧审核拒绝 | 绑定 run/revision 的审核事件 |
| S06 模拟已验证 | `test_long_term_milestone_waits_for_direction_and_finish_option` | 阶段完成续原长期任务；无下一步 waiting_direction；新目标恢复；finish_on_goal 才结束 | task.milestone、任务状态及 revision |
| S07 模拟已验证 | `test_goal_edit_during_run_rejects_old_revision` | 旧结果保留但不完成新目标；下一轮 prompt 是新 revision | stale_revision、后继 request.prompt |
| S08 模拟已验证 | `test_modes_preserve_history_and_validate_before_drain`、`test_mode_switch_and_cancel_before_launch_finalize_without_deadlock` | 活动 Run 先停止；保留任务选择有效；其余已搁置；未发出启动的 Run 也能完成切换 | 历史 Run 数量、mode 与 stop_intent |
| S09 模拟已验证 | `test_exact_resume_and_queue_next_window`、`test_unavailable_exact_session_falls_back_to_handoff_new_session` | 精确续接；不可用时同任务新会话读取交接；下一业务任务新会话；下一窗口选项生效 | request.session_strategy/session_id，不含 --last |
| S10 模拟已验证 | `test_handoff_tamper_and_symlink_rejected`、`test_result_written_before_settlement_and_receipt_repair` | 篡改摘要被拒绝；不跟随越界链接；崩溃后从 DB 修复便捷副本和回执 | artifact_changed/unsafe_path、重建文件 hash |

## P3：调度、故障与对账

| ID / 状态 | 前置与步骤 | 预期结果 | 已验证证据 / 失败时保留 |
| --- | --- | --- | --- |
| D01 模拟已验证 | `test_window_deadline_waits_until_old_process_stopped`：推进可控时钟至 60 分钟窗口截止，再至 5 小时锚点 | 先收尾并确认停止；新旧不重叠；下窗口继续原任务 | stops、launches 和 next_at |
| D02 模拟已验证 | `test_provider_retry_after_and_all_quota_buckets`、`test_unknown_quota_reset_retries_after_policy_instead_of_deadlock` | Retry-After/短与周 reset 取最晚；未知不画伪造额度，也不永久等待 | quota_waits 与 next_at；真实读数待 R03 |
| D03 模拟已验证 | `test_provider_circuit_only_one_probe_then_recovers` | 连续故障触发同 provider 熔断；到期仅一个探测；成功后释放 | provider_state.probe_run_id、活动 Run 数 |
| D04 模拟已验证 | `test_health_long_tool_and_internal_retry_then_bounded_stop` | 长工具与内部重连不被 5 分钟静默直接杀死；结束重连后硬上限可收尾；冷却后才重试 | active_tool/internal_retry/stop/failure_retries |
| D05 模拟已验证 | `test_pause_survives_restart_and_unknown_stop_keeps_lease`、`test_pause_before_dispatch_cancels_durable_intent` | 暂停跨重启有效；未确认停止不能 resume/释放目录；未 dispatch 不调用 CLI | lease 表与 launch 数 |
| D06 模拟已验证 | `test_recover_outbox_and_lost_launch_ack_without_duplicate`、`test_result_written_before_settlement_and_receipt_repair` | outbox 提交、启动回执、结果结算各崩溃点可重放对账；不重复启动 | 真实 OS crash 窗口另见 O04；失败保留 outbox/request/launch receipt |
| D07 模拟已验证 | `test_late_and_duplicate_activity_is_fenced_and_log_bounded`、`test_stale_receipt_cannot_stop_a_new_generation` | 旧 Run/generation 不改新状态；重复事件不刷新活动时间；events.jsonl ≤512KiB 且每行有效 JSON | DB cursor、activity timestamps、日志文件 |
| D08 模拟已验证 | `test_shared_directory_fairness_capacity_and_leases`、`test_registered_directory_has_one_controller` | 同目录互斥、公平轮换；旧 controller 与 workflow 不同时拉起；活动旧执行阻止迁移 | owner/workspace/lease/HTTP 409 |
| D09 模拟已验证 | `test_reorder_actions_acl_revision_and_idempotency`、`test_same_revision_edit_race_has_one_winner`、`test_two_controllers_excluded_and_schema_repeated` | 仅重排未执行任务；取消未来任务不停止当前；并发同版本只有一个胜者；目录锁阻止第二控制器 | 409、最终 order/revision、controller_locked |
| D10 模拟已验证 | TimeAndVerifierTests 的 DST、跨午夜、skip 与窗口内续接测试；Node automation_time 7 项 | DST gap 跳过、fold 取首次；窗口不漂移；漏执行不回放；正常窗口续接不被 skip 误跳过 | Python/Node 输出；真实时钟休眠待 O03 |
| D11 模拟已验证 | `test_no_progress_limit_and_blocked_are_distinct` | 无进展有上限并进入 needs_attention；正常轮次不耗尽网络重试 | no_progress_count、launch 数和 counters |

## P4 / 迁移 / API / 界面

| ID / 状态 | 前置与步骤 | 预期结果 | 已验证证据 / 失败时保留 |
| --- | --- | --- | --- |
| U01 模拟已验证 | WorkflowAPITests 的 HTTP ACL/idempotency/review/actions/schedule 用例 | 跨 owner 不可见；重试幂等；旧 revision 409；浏览器字段与后端一致 | python-unittest.txt；失败保留脱敏请求体/响应码 |
| U02 模拟已验证 | `test_local_fake_cli_argv_result_and_exact_session_bridge` | 本地确定性 fake CLI 跑完两项；wire model/effort 正确；真实 fake thread ID 保存；原 TaskManager 不自动复活 | fake-cli-capture.jsonl、Run receipt；不证明原生 Codex 已验收 |
| U03 模拟已验证 | `test_large_queue_paginates_and_calendar_uses_server_rules` | 205 项返回 200+5；项目清单不发送全队列；每日日历由后端规则生成 | HTTP payload task_total/tasks_offset/windows |
| U04 模拟已验证 | `test_migration_preserves_sources_schedule_backup_and_deduplicates`、`test_backup_includes_wal_and_preserves_source` | WAL 一致备份；旧来源保留；迁入 ready/manual 且项目暂停；旧计划停用；时间规则保留；重复不复制 | backup manifest 和源/新 DB；生产恢复待 O05 |
| U05 模拟已验证 | 按下节启动专用预览，运行 orchestration_ui.cjs | 17 组 UI 检查，1440/390/320 无横向溢出，无脚本错误；复选框文本正常；草稿保留、动态模型、日历、排序、验收与暂停可用 | browser-ui.json、3 张截图；视觉实机和读屏待 O06 |
| U06 模拟已验证 | 临时 SQLite：205 队列项，30 次 revision 读取+项目保存+响应构建 | 本次 p50=9.34ms、p95=12.95ms、max=13.92ms；只说明 fixture 本机样本 | performance.json；生产 p95 和大日志压力待 O07 |

### 独立浏览器步骤

终端 A（只启动专用隔离 fixture，每次 UI 验收都重启一次）：

```sh
CONSOLE_PREVIEW_PORT=18089 python3 scripts/preview_orchestration.py
```

该脚本安装离线保护，只创建临时 simulator 数据；会打印 URL、临时目录与两个 fixture 项目 ID。**不要把测试 URL 指向正常运行的生产服务。**

终端 B：

```sh
CONSOLE_TEST_URL=http://127.0.0.1:18089 node tests/orchestration_ui.cjs
```

若 Playwright 在 Codex 运行时依赖目录，先使用应用的 `load_workspace_dependencies` 找到当前路径，再用该目录设置 NODE_PATH。本轮路径为 `/Users/a114514/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules`。

脚本会校验 mode=simulator、恢复关闭、临时目录前缀，拒绝外站资源；操作运行规则/模型/强度、草稿、计划、任务顺序、启动、人工通过、交接、暂停、新项目，并输出 17 组结果。截图覆盖 `reports/ui/orchestration/{1440,390,320}.png`。人工复查长文案、复选框、页头、按钮与对话框布局。结束用 Ctrl-C 停止预览，保留需要的诊断材料；不要运行真实 CLI。

## 后续待验项：本轮没有声称完成

| ID / 状态 | 前置 | 后续步骤 | 预期与证据 |
| --- | --- | --- | --- |
| R01 待真实验证（未授权） | 用户另行授权原生 Codex/路由验证 | 在执行主机核对 CLI version/help、同 profile/cwd/home 的目录与新建/精确 resume 的结构化结果；限定单任务 | 与原生选择器一致；argv/schema 能力匹配；记录版本、目录、脱敏 argv；本轮无真实推理证据 |
| R02 待真实验证（未授权） | 单独授权的 Claude/Gemini 路由与结构化输出能力 | 核对 picker ID 到 wire ID、effort、模型移除、session unavailable 与结果协议；不自动换模型 | 有效结果或明确协议/配置错误；保留 route/CLI 版本及回执，不保存凭据 |
| R03 待真实验证（未授权） | 真实 provider 配额元数据和合法限流现场 | 不以额外推理或计费探测制造限流；比较多个 bucket、Retry-After、reset 和窗口 | 不提前重启、不伪造配额；本轮仅多 bucket fixture |
| R04 待真实验证（未授权） | 授权的长工具、静默推理与最终传输失败现场 | 检查原生 CLI 内部重连、受控中断、软/硬截止和子进程退出 | 不双重重启、不把中断请求当停止证明；保存过程组/会话/事件时间线 |
| O01 待 OS 集成，可先 fake | 独立 macOS Worker 用户、用户目录许可，仍只用 fake CLI | 在真实 Worker 账号执行 fake discovery/exec；变更 config/home；重启 Worker；检查进程停止与目录写入 | 执行端上下文一致，失联保留租约；旧 Worker 明确要求升级；本轮为 mock 与本地 fake RPC |
| O02 待 OS 集成，可先 fake | Windows 10/11、pywinpty、本地 fake CLI | 运行被跳过的 ConPTY 用例及 Windows argv、中文路径、Job/进程树停止、重启 PID 身份测试 | stdout 字节正确；停止确认后才释放目录；本轮 Windows 仅契约/mock，无原生系统结果 |
| O03 待长时模拟 | 隔离 fixture 服务、系统休眠/校时测试机 | 连续运行 24h；关闭/重开网页、暂停、休眠恢复、UTC 跳变、DST 附近恢复 | 不漂移/重放/复活；只在可允许窗口继续；保存 UTC+monotonic 时间线 |
| O04 待 OS crash 注入，可先 fake | 隔离控制器进程与 fake runner | 在 outbox 提交后、spawn 后回执前、结果写入后和 DB 提交后分别 SIGKILL 控制面，再恢复 | inspect 对账，不并行重启；PID 复用或子进程未知则保留租约；本轮为确定性边界模拟 |
| O05 待生产恢复演练 | 脱敏生产库副本与离线备份目标 | 演练 schema 1→2、WAL 备份、批量迁移半途失败、手动暂停、回退到 legacy | 历史可读、来源不删除、不重复导入、不回放所有旧时间点；本轮仅临时 SQLite |
| O06 待读屏/多标签/触控验收 | 真实浏览器与辅助技术，仍连 simulator | VoiceOver/NVDA、纯键盘、触控拖动、两个标签同时编辑、焦点/滚动保留与深色模式 | 状态可读、冲突可见且不丢草稿；本轮有版本并发自动化与响应式截图，无读屏结果 |
| O07 待性能压力验收 | ≥1,000 项任务、长 Run 历史、长日志、真实预期并发 | 测输入反馈、保存接口 p95、事件增量和页面内存 | 本地交互 <100ms、普通保存 p95<250ms 为目标；本轮只有 205 项/30 保存样本 |
| X01 P5 待适配扩展 | mock 容器/K8s 执行端目录和路径映射 fixture | 实现执行端 discovery、控制面/容器结果路径映射、停止进程树与持久执行回执，再跑同一业务套件 | 不用本机目录冒充执行端、不重复写；现阶段明确 unavailable，不宣称容器/K8s 工作流已集成验收 |
| X02 P5 后续能力 | 用户另行安排 app-server execution adapter | 在 simulator 中接入 steer/interrupt，再经过单独授权验证原生 transport | 保留同一 result/receipt/fencing 契约；本轮只实现 exec 执行与只读 app-server discovery |

## 失败证据与下一 agent 的记录格式

本轮最终套件无未解决失败；早期发现并修复的断言、接口及视觉问题见 `reports/orchestration-v2-validation/fix-verification.md`。唯一跳过为 Windows 原生 ConPTY。

后续每项更新时填：测试 ID、日期/时区、平台/CLI 版本、fixture/context 指纹、精确命令或操作、预期、实际、通过/失败/待验、日志或截图路径、是否触发模型（当前必须为否）。失败不要删现场或覆盖旧证据；默认 trash 处理确需移走的文件。只有真实证据才能把 R/O/X 对应项改成已验收。
