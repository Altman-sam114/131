# 项目编排 v2 实现与离线交接

交付日期：2026-10-18，Asia/Taipei。设计依据：`reports/project-orchestration-v2-2026-10-18.md`。

P0–P4 已实现，并完成本轮可离线完成的 P5 验证。实现基于接手时已有的未提交改动继续补齐，没有重置、覆盖或提交用户已有工作。没有创建子 agent，没有删除项目文件，没有运行 iOS 项目。

本轮没有调用真实模型、推理 API、真实 Codex 编程会话或计费探测。模型目录、配额与故障全部使用 fake CLI、mock、fixture 或 simulator。唯一文档网络读取为 OpenAI 官方 CLI/app-server 文档，不是模型调用。生产数据库、账号与全局 Codex 配置未被修改。

## 交付内容

| 阶段 | 实现 | 主要位置 |
| --- | --- | --- |
| P0 | 单一受管 argv 构建器；统一一个 `--yolo`，清除审批、sandbox、full-auto 与配置别名冲突；精确 session ID；Windows argv；脱敏执行诊断；保留非 Codex shell 命令原语义 | `app/codex_adapter/launch.py`、`app/runner.py`、`app/kubernetes.py`、`app/docker_runner.py`、`app/mac_worker_service.py` |
| P1 | 只读 initialize → initialized → model/list 分页；按 binary/config/auth/profile/cwd/env 隔离缓存；hidden/default/effort/第三方模型原样保留；显式 stale/unavailable；不替换消失的模型；Worker 执行端发现；旧编辑器动态目录 | `app/codex_adapter/catalog.py`、`app/mac_worker.py`、`app/mac_worker_service.py`、`web/model-catalog.js` |
| P2 | Project/业务 Task/Run/Session 分离；任务 revision 历史；严格结果身份与 nonce 校验；交接摘要；程序独立规则验收/人工验收/明确自报；旧 revision 不推进；可选精确续接失败后交接新会话 | `app/orchestration/models.py`、`store.py`、`results.py`、`prompts.py`、`service.py` |
| P3 | 唯一协调器；continuous/windowed/resilient；固定锚点窗口；DST；停止确认；outbox；目录租约；单数据目录锁；崩溃对账；公平与容量；provider 冷却及单探测；故障分类；工具/重连与静默分离 | `app/orchestration/policy.py`、`service.py`、`runner.py`、`app/orchestration_runner.py` |
| P4 | 项目首页；长期目标/队列编辑与模式切换；排序、插入、取消、重试、验收、交接与回执；模型/强度联动；项目工作窗口日历；迁移入口；版本冲突草稿保留；200 项分页；桌面及 320/390px 布局 | `app/orchestration_api.py`、`app/server.py`、`web/projects.js`、`projects.css`、`web/index.html` |

后端保持 Python 标准库与 SQLite，前端保持原生 JavaScript/CSS。`server.py` 仅增加初始化、路由、控制器归属过滤等胶水，状态机在独立模块。

## 运行与完成语义

SQLite 是任务完成和队列推进的权威。exit 0、终端文本中的 DONE/429、会话结束都不能完成业务任务。只有进程树确认停止、结果身份与 revision 有效、交接有效、验收条件通过且人工审核条件满足，才推进一次后继。

正常 incomplete 继续同一业务任务；错误重试、额度等待、协议修复与正常续接分别计数。长期目标的 complete 记录里程碑：有 next_action 则继续原任务，没有则 waiting_direction；项目/任务 finish_on_goal 或用户主动结束才结束目标。

每次 Run 生成独立目录、ID、nonce、generation、request、schema、结果、交接、回执和有界 events.jsonl。恢复只读取数据库已接受的交接路径与 hash；便捷副本及落盘回执可从数据库重建。结果/交接路径拒绝越界、符号链接、旧 run/nonce/revision、重复字段和不匹配的验收项。

规则验收只运行预先保存的 argv、cwd、超时、退出码或产物/JSON 约束。模型不能从结果里提供新命令。验收输出和文件大小有上限；文字标准应选择人工验收或明确自报，不能冒充独立规则。

默认新会话接力。选择优先续接时只使用已保存的精确 CLI 身份；配置或路由变化、结构化的 session unavailable 反馈会转为同任务的新会话交接，不使用 `--last`。旧“导入本机会话”接口也要求明确 session_id 或已保存的精确 CLI 身份；无法识别时返回 409，允许用户选择新会话。

## 调度、停止和恢复

每项目最多一个活动 Run，同一执行主机的规范目录只有一个租约。新 Run 和 dispatch outbox 同事务提交；完成结算、完成事件和后继意图也在一个事务中。重复回执、重复验收和幂等请求不会重复推进。旧 Run/generation 的事件不能改写新 Run。

服务重启后先 inspect 已登记执行或启动回执；无法确定是否已启动/停止时保留目录租约，显示执行状态待确认。租约超时本身不释放写入资格。暂停、停止、取消的意图持久化。模式切换和启动前取消也会在无进程时正确完成收尾，不留下永久 draining。

窗口采用固定锚点，启动间隔与工作时长分开；软截止收尾、宽限期与硬停止分开。计划可选单次、间隔、每日、每周、IANA 时区、漏执行和每周日期。正常窗口内续接不会被 skip 漏执行策略跳到下一窗口；恢复不重放全部错过的窗口。

resilient 默认冷却 60 分钟，可配置 5–180 分钟。Retry-After 和所有阻塞 bucket 的 reset 取更晚时间；未知 reset 按保存的冷却及窗口重试，不伪造额度，也不永久死锁。401/403 与模型/参数错误等待用户处理；测试失败按任务修复处理。CLI 内部重连、活动长工具与仅无输出不会被立即当作断线。

旧 controller 的恢复、吞吐和 goal 继续逻辑跳过 workflow-owned Run。已登记的工作流目录由统一准入边界阻止旧入口再启动；迁移前已有旧执行则阻止新工作流抢占目录。旧历史继续可读。

## 模型与执行上下文

每轮启动前解析项目默认值与任务覆盖，保存不可变的模型 wire ID、picker ID、能力、上下文指纹、权限与目录来源。实际提交使用 model 字段而非误用展示 id；不支持的 effort/service tier 不被强加。

模型发现和执行共享 cwd、binary、profile、配置覆盖及 CODEX_HOME 约定。Worker 通过认证的 `/v1/models` 在执行端读取目录，返回脱敏上下文；控制面不会把本机目录冒充 Worker。模拟 Worker 及真实本地 fake JSON-RPC 子进程均已验证。旧 Worker 没有接口时明确不可用，需要升级；不会退回固定 GPT 列表。

容器/K8s 的执行端模型发现与容器路径映射仍属原方案 P5 适配扩展。当前无法取得匹配目录时明确阻止自动启动；不以控制面目录代替。真实 CLI 版本兼容、路由和 OS 行为必须继续按独立清单验收。

## 迁移与回退

首次安装或 schema 升级前自动备份 tasks.json、settings、platform.db 和 automations.db；SQLite 使用 Connection.backup，包含 WAL。当前 workflow schema 为 2，迁移可重复执行。

迁移必须明确选中旧来源；活动旧执行阻止迁移。prompt 变为 ready 的人工验收业务任务，旧 succeeded 不会被认定为已验收。关联旧计划暂停；项目保持暂停，时间规则转为项目窗口。相同来源重试不会复制任务。一个项目只保留一份窗口规则，迁入更多同目录计划时保留首次已选窗口，其他 prompt 加入队列；调整窗口可在项目工作台完成。

备份在数据目录的 `backups/workflow-*`，含 manifest。回退步骤：暂停项目、确认所有所属进程树停止，停止服务，保留当前数据库一致备份，再恢复旧设置/数据库或将新表保留只读。不要重放已错过计划，也不要删除源码目录。真实生产恢复演练尚未执行。

## 验证结果和证据

完整命令、逐项状态与预期见 `reports/project-orchestration-v2-test-checklist.md`。原始输出、性能数据和已修复问题记录在 `reports/orchestration-v2-validation/`。

- Python 离线回归：155 项，154 通过，1 项 Windows 实机 ConPTY 用例跳过。
- 其中新增工作流与 v2 HTTP/Worker 专项：46 项；权限/模型目录/事件适配专项另有 46 项，均使用 fake/mock。
- 兼容性 smoke：29 项通过。
- 时间辅助函数：7 项通过。
- 项目工作台浏览器：17 组检查通过，1440/390/320px，无浏览器脚本错误；截图在 `reports/ui/orchestration/`。
- Python 编译、相关 JavaScript 语法和 git diff --check 通过。
- 临时 SQLite、205 项队列、30 次保存：p50 9.34ms，p95 12.95ms，最大 13.92ms；包含读取 revision、保存与响应构建，不含浏览器和网络，不能当作生产性能保证。

离线入口 `tests/run_offline.py` 在导入应用前拒绝外部 socket 与已安装的真实 Codex 可执行文件，并使用独立临时数据目录。smoke 输出的“api probe recovered”来自 mock 心跳测试，不是计费或真实模型探测。

本轮没有验证真实 provider 推理、真实 CLI 的长工具/中断/配额、独立 macOS 账号权限、Windows 原生进程树、真实网络故障、24 小时运行、生产迁移恢复以及容器/K8s 执行端适配。它们分别列为待验或 P5 待扩展，不能用本轮模拟通过替代。
