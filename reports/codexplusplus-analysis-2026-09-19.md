# Codex Fleet：优化报告与新 agent 交接记忆

**接手入口：** 本文汇总当前实现与本会话的累计工作。普通/Beast 的实际逻辑见第 7 节，完整交接记忆见第 8 节，最新界面调整见第 9 节。旧报告是阶段快照；与本文冲突时，以本次核验的代码和最新说明为准。

前一轮完成了 Codex App 本机项目/会话同步、历史阅读工作台、存储占用与可恢复整理功能。执行侧继续复用已有 CLI、目标、异常恢复、预约与容量适配框架；验证只使用模拟执行或假进程，没有调用真实模型生成。

## 1. 参考项目究竟是什么

参考仓库：[BigPizzaV3/CodexPlusPlus](https://github.com/BigPizzaV3/CodexPlusPlus)，本次检查的提交为 `b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6`。

Codex++ 是官方 Codex/ChatGPT App 的**外部启动器、配置管理工具和界面增强层**。它通过 CDP、本地辅助服务与注入脚本增强官方界面，另有 Tauri 管理界面。它并不是完整重写了官方 Codex App；README 明确说不修改 `app.asar`、不向安装目录打补丁。因此，我们适合参考它的数据适配、管理交互和设计语言，不需要在现有 Python 服务外再套一个官方 App 启动器。

证据：[README 架构说明](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/README.md#L19)、[功能清单](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/README.md#L180)。本次进行了源码静态分析，没有运行或构建参考仓库，也没有修改官方 App。

## 2. 已完成的功能

### 本机历史同步

- 来源默认 `~/.codex`，服务端可用 `CODEX_HISTORY_HOME` 指定目录。
- 检测 SQLite 表结构，兼容当前 `threads/projects/project_roots` 和缺少新字段的旧 `threads` 表；结合 App 项目名称、目录映射与置顶信息组织记录。
- 本机实测：**545 个主会话、32 个本地项目/目录分组**；过滤 **5399 个子任务**，避免子任务占满列表。另检测到 1 个远程项目，只显示统计提示，不声称读到了远程主机的日志。
- 原会话 ID、模型、供应商、累计 token、更新时间、归档与置顶状态保留。同步幂等，重复同步不创建重复会话。
- 索引保存在工作台 `platform.db` 的独立表；原始日志不复制，不放进 `tasks.json`，不进入 TaskManager 的启动、恢复或定时队列。
- 工作台重命名、移动、置顶、归档、回收站与恢复保存为按用户区分的覆盖层；再次同步不会覆盖这些本地整理结果，也不向 Codex App 回写。
- 找不到兼容数据库时保留原索引并报错；部分数据库读取失败会返回警告。源侧消失的记录保留在索引中，避免误删；日志不可用时会明确提示重新同步。

正式工作台默认数据目录 `~/.local/share/k8scodex/workbench/platform.db` 已完成一次同步。正在展示的模拟预览也有独立的同步索引。两者不共享任务执行状态。

独立入口：

```bash
python3 scripts/sync_codex_history.py
python3 scripts/sync_codex_history.py --codex-home /path/to/.codex --data-dir /path/to/workbench-data
```

该脚本仅初始化工作台数据库和读取历史，不启动服务器、任务管理器或 Codex 进程。

### 工作台与阅读体验

参考 Codex++ 管理界面的深蓝黑分层、低对比度分隔线、紫色操作强调和清晰的设置卡片，独立调整现有网页，没有直接搬运其 React/Tauri 代码或素材。

- 项目树按项目分组，当前初始每组最多展示 5 个会话，无关项目默认折叠，再按 30 个展开；支持标题、项目和提示词摘要搜索。
- 新增“工作台任务 / Codex App 历史 / 已置顶的历史”来源筛选。历史明确标记为历史记录，不推断为正在运行或执行成功。
- 历史有独立信息栏、置顶、手动刷新、加载更早记录、回到底部和宽屏阅读。
- 助手内容支持受限 Markdown：标题、列表、引用、代码块、表格和 HTTP(S) 链接；原始 HTML 会转义，不自动加载远程图片。
- 工具输入/输出默认折叠，注入到用户消息中的环境说明折叠为“会话环境与指令”。不展示 system/developer 消息、加密 reasoning 或内部世界状态。
- 使用 `response_item` 作为内容来源，避免再从 `item_completed` 展示同一份内容。
- 用户消息可“复用为新任务”，先放进新会话输入框；不会自动启动，也不会并发接管 App 正在使用的会话。模拟预览复用时改用独立模拟目录，避免把真实项目路径交给模拟目录校验。
- “导出已载入”生成 Markdown，明确包含当前加载范围和截断说明；并非整份日志导出。
- 切换会话保留本页中的阅读位置，宽度偏好保存在本地；手机使用项目抽屉；存储现为独立页面。

性能约束：每次历史请求最多读取 2 MiB，最多返回 40 条可见事件；单条正文最多 24,000 字符。浏览器最多保留 300 条历史事件，继续向前加载时舍弃较新的已加载事件，刷新可回到最新部分。未变化的工作台目录返回短版本确认，本机验证 JSON 约 55 字节，避免每隔数秒传输整份索引。历史页面不运行逐秒任务输出轮询。

### 存储管理

当前入口：工作空间主导航 **存储**，独立页面 `/#storage`，已从任务页移出。可选择已登记项目、Codex 数据目录或工作台数据目录。

| 能力 | 当前行为 |
| --- | --- |
| 查看占用 | 文件逻辑大小、磁盘分配大小、文件数、所在磁盘剩余容量 |
| 定位大目录 | 第一层目录/文件占用分布，按大小排序，显示前 24 项 |
| 控制扫描成本 | 手动扫描，单次上限 8 秒或约 20 万文件；超限标为部分结果 |
| 路径处理 | 不跟随符号链接；不可读项计数并提示，避免目录循环 |
| 缓存识别 | `node_modules`、`__pycache__`、`.pytest_cache`、`.mypy_cache`、`.ruff_cache`、`.next`、`.nuxt` |
| 清理过程 | 选目录 → 展示路径与大小清单 → 用户确认 → 调用系统 `trash` |
| 清理计划 | 仅接受服务端扫描产生的目录，10 分钟有效期，目录身份变化后拒绝执行 |
| 保护措施 | 不清理 Codex 数据、工作台数据、Git 跟踪文件；工作台有活动任务的相关项目不能整理 |
| 恢复 | 使用系统回收站恢复；不提供永久删除、清空回收站或自动清理 |
| 不支持的环境 | 没有 `trash` 时只提供统计，不能退化为不可恢复删除 |

本项目实测约 **130.7 MiB 逻辑大小、140.0 MiB 磁盘分配大小、4200 余个文件**，扫描约 **0.14–0.15 秒**。这些是验证时的快照，会随日志、构建和文件修改变化。

扫描仅统计大小，不读取项目文件正文。清理预览测试没有执行真实文件清理；命令分支由测试桩验证。移入回收站通常不增加可用空间，清空系统回收站才可能释放容量；本工具不执行该操作。分配大小也不是“保证可回收容量”，硬链接、APFS 克隆和压缩可能影响实际释放量。

外部 IDE、终端或 App 的写入状态无法全部识别，用户整理前仍需关闭使用目录的外部程序。当前只检测工作台自己的活动任务与扫描目录身份，不承诺完整的跨进程文件租约。

## 3. Codex++ 功能可以如何纳入

| 参考能力 | 对本项目的价值与处理 | 阶段 |
| --- | --- | --- |
| 本地会话扫描、分页、搜索 | 已接入只读目录索引和懒加载历史；加入当前 App 新项目表适配 | 本轮完成 |
| 会话操作、项目移动、置顶 | 已有工作台组织能力；本轮给导入历史增加独立覆盖层 | 本轮完成 |
| Markdown 导出 | 已支持当前加载范围；大日志完整导出需要流式任务、取消与大小预算 | 部分完成，P1 |
| 会话宽度、滚动恢复、深色皮肤 | 已加入宽度偏好、当前页面滚动位置和分层视觉；无需 CDP 注入 | 本轮完成 |
| Token 用量历史 | 本轮显示源索引累计值；后续按 turn 的 usage 记录建立可选账本，不由 token 数推算未经配置的费用 | P1 |
| Goals | 项目已有目标、目标续跑、取消与重连框架；今后可通过 App Server 显式读取 goal 状态 | 现有能力 + P1 |
| Stepwise 下一步建议 | 可做成消息后的建议卡片，点击后进入草稿；需要独立预算、超时、取消和用户触发，不能默默增加模型调用 | P2，未接入 |
| Provider Doctor / 环境诊断 | 适合增加 CLI 版本、配置可读性、目录权限、协议能力与错误分类；模型探测应显式触发 | P1 |
| 模型目录、上下文与推理强度 | 现有选择器可接动态模型目录，按供应商返回支持的参数，保留未知字段适配层 | P1 |
| 多供应商与协议转换 | 可基于现有 capacity provider 与执行适配器扩展；需定义凭据隔离、能力协商、失败分类与观测，不应直接写官方 App auth/config | P2 |
| 聚合供应商、轮转和故障转移 | 先接服务器真实配额与并发规则，再做可解释的调度。不能把所有 429 当并发不足，也不能用轮转规避服务限制 | 待服务器接口 |
| MCP / Skills / Plugins 管理 | 优先做清单、版本与启用状态查看；安装、配置写入和权限扩大需要独立工作流 | P2 |
| Upstream worktree | 有利于隔离并行任务；需确认工作区状态、分支来源、清理恢复与磁盘预算。现阶段不需要自动 fetch 或移动用户目录 | P2 |
| Zed Remote / 远程项目 | 展示主机与项目来源，后续通过每台主机的读取代理同步；不要把远程路径当本机可执行目录 | P2 |
| Watcher、健康诊断、更新 | 复用现有后台监督，增加本地诊断包与版本兼容报告；避免再常驻一套浏览器进程 | P1/P2 |
| 中文界面、粘贴修复 | 网页原生实现即可；现有中文标签和普通文本输入无需注入补丁 | 已具备基础 |
| 白名单/插件市场“解锁”、官方界面注入 | 不建议作为本项目方向：依赖官方私有实现，升级脆弱，可能跨越权限和授权边界 | 不纳入 |
| 图片覆盖层、用户任意脚本 | 与任务执行和空间管理关联较弱，增加维护与权限成本 | 暂不纳入 |

源码依据：

- [本地 SQLite 定位与兼容](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/crates/codex-plus-core/src/codex_sqlite.rs)
- [管理器会话列表、跨数据库去重与分页](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/apps/codex-plus-manager/src-tauri/src/commands.rs#L2551)
- [本地会话存储适配](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/crates/codex-plus-data/src/storage.rs#L229)
- [Markdown 导出](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/crates/codex-plus-data/src/markdown.rs)
- [管理器视觉样式](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/apps/codex-plus-manager/src/styles.css)
- [Stepwise 请求与建议生成](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/crates/codex-plus-core/src/stepwise.rs#L203)
- [Watcher](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/crates/codex-plus-core/src/watcher.rs)

## 4. 接口与下一阶段设计

新代码集中在 `app/codex_history.py`、`app/storage.py`、`web/history-tools.js`、`web/storage.js`，并通过 `server.py` 和工作台接入。只读历史与执行任务在存储、路由和状态上分离。

```text
Codex SQLite / JSONL（只读）
           ↓ CodexHistory 版本适配
platform.db 历史索引 + 用户整理覆盖层
           ↓ workbench / history page API
网页项目树、历史阅读、复用草稿
           ↓ 用户提交新任务
现有 TaskManager / CLI / capacity provider

已登记目录 → 按需 StorageManager 扫描
          → 清单预览 → 显式确认 → 系统 trash
```

新增 API：`POST /api/codex-history/sync`、`GET /api/codex-history/status`、`GET /api/codex-history/{id}/page`、`PATCH /api/codex-history/{id}/organize`；存储为 `GET /api/storage`、`POST /api/storage/scan`、`POST /api/storage/trash`。

当前本机历史和存储接口要求管理员身份且连接来自回环地址。现有 `X-Codex-User`/用户选择器不是生产级身份认证，因此没有把本机历史暴露给网络客户端。远程多用户上线应先加入认证、服务端会话、CSRF/来源校验和主机级授权。

官方 [Codex App Server 文档](https://learn.chatgpt.com/docs/app-server) 已提供 `thread/list`、只读 `thread/read`、模型目录以及 goal 等协议，适合成为后续首选读取网关。`thread/resume` 与 `turn/start` 属于执行路径，必须有单写入者与会话状态核对。本轮没有启动 App Server，也没有执行历史会话恢复。SQLite 是当前本地离线兼容实现，其私有字段可能随版本变化。

建议顺序：

1. **P1：稳定读取与诊断。** 给历史适配器增加 App Server 实现和能力探测；增加测试覆盖的真实 schema 样本、源日志迁移提示、可取消完整导出、可选 FTS 搜索。
2. **P1：更大目录的存储管理。** 对超时目录做后台可继续扫描任务，保存扫描进度与文件数预算；为工作台自己的历史索引设置明确容量/保留策略。不能自动清理 Codex 原始日志、auth、config 或任务恢复状态。
3. **P2：服务器策略。** 待服务器接口确定后，将账号、单位、配额范围、有效期、并发和重试信息映射到现有 capacity provider；界面显示调度理由和数据新鲜度。
4. **P2：增强功能。** 在预算、授权与故障路径完善后再加 Stepwise、用量图、远程主机、MCP/Skill 清单和 worktree 工作流。

## 5. 许可证与实施边界

参考仓库使用 [GNU AGPL v3](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/LICENSE)。其 [第三方声明](https://github.com/BigPizzaV3/CodexPlusPlus/blob/b1ed92e5e4a2d74095d4b8db5af43cef7acba9c6/THIRD_PARTY_NOTICES.md) 还说明部分皮肤逻辑来自 MIT 项目，图片素材有各自权利限制。

本轮独立实现 Python/原生 JS 功能与 CSS，参考设计思路、功能划分和可观察的数据格式，未复制参考项目实现文件或图片。若后续直接移植其代码，需要逐项确认许可证、保留声明并履行适用的源码提供义务。

当前限制明确保留：远程主机日志未同步；不直接控制官方 App 会话；不宣称历史页面是实时终端；Markdown 导出为已加载片段；大行和未完成写入会有跳过提示；大目录扫描可返回部分统计。正式运行仍需 CLI 配置和持续运行的后台服务。

## 6. 验证记录

- 全量 Python 单元/集成测试：56 项，55 通过，1 项 Windows ConPTY 专用测试在 macOS 跳过。
- `python3 tests/smoke.py`：`smoke ok`。
- 新增历史/存储针对性用例：只读源、幂等、整理层、旧字段、子任务过滤、倒序分页、重复事件排除、目录逃逸、游标替换/截断、大行、残缺行、权限、执行隔离、占用统计、活动任务/跟踪文件保护及 trash 命令桩。
- 浏览器：桌面与 390×844，真实索引同步、来源/项目搜索、历史分页、置顶切换、环境折叠、提示词复用后模拟任务启动/完成、存储扫描与清理预览均已查看；深色、浅色布局均检查，控制台未观察到脚本错误。Markdown 下载文件已在本机确认其内容与范围说明，测试导出物随后移入系统回收站。
- 实际约 23 MB 会话日志单页读取正常；重复同步保持 545 个主会话，无重复添加。
- JS 语法检查、Markdown HTML/链接转义检查、`git diff --check` 通过。
- 正式数据目录只写入工作台索引；未修改 Codex 源 SQLite、auth、config、App 安装文件或会话日志。未运行真实模型任务，未清理真实项目文件，未创建提交。

## 7. 普通模式和 Beast 模式：当前代码实际如何运行

这两个模式改变**调度节奏和恢复策略**。模型、推理强度、任务目标、运行截止时间仍由任务本身配置。右侧“智能管控”是单任务控制；总览的“普通 / Beast”是平台调度模式，两者是不同层级。

### 7.1 先看当前运行状态

本次通过 `GET /api/scheduler-mode` 核验，18084 预览处于 `normal`，没有模式锁定，吞吐自动扩容关闭，本机硬上限为 8，吞吐调度器的目标并发显示为 1。**目标并发 1 不等于所有手动启动都被限制成单任务**：吞吐调度器关闭时，自动扩容分支不会执行，手动任务仍走中央硬上限准入。

正式入口 `scripts/run_workbench.py` 的默认设置也关闭 `throughput_scheduler_enabled`、`local_docker_mode` 和 `api_key_monitor_enabled`，开启自动恢复。本次只读取其已有设置，没有启动正式执行服务。模拟预览为了验收，将全局恢复确认/退避设为 1 秒；这不是生产默认值。

### 7.2 两套调度机制需分开理解

| 维度 | 普通模式 | Beast 模式 |
| --- | --- | --- |
| 吞吐目标 | 从小窗口开始，成功后逐渐增加；根据近期 token/s 决定增加、保持或缩减 | 目标直接设为 `throughput_max_concurrent`，积极填充剩余槽位 |
| 吞吐拥塞处理 | `on_congestion` 将窗口降至最小值附近，并设置 30 秒暂停 | 吞吐调度器不因该信号缩窗或暂停，保持填槽策略 |
| 吞吐下降 | 最近均值低于前段约 70% 时，窗口乘 0.75，可暂停超出的新近运行任务 | 不执行该吞吐缩减逻辑 |
| 恢复批次 | `cwnd` 从 1 开始；确认成功后，在慢启动区翻倍，随后每次加 1，最多 `recovery_max_window` | 每批按最大恢复窗口计算可用数量 |
| 批次确认 | 默认等待 20 秒，或批次已有明确结束/进展条件后继续 | 跳过普通确认等待；部分非拥塞失败允许继续推进 |
| 全局恢复退避 | 记录拥塞/错误并缩窗，默认退避 60 秒 | 每轮恢复循环会清除既有全局暂停；新错误本轮仍可能触发一次退避，不能把它理解为完整遵守 60 秒等待 |
| 工作台的异常等待 | 恢复入口检查该任务 `next_retry_at`、重试上限和 `auto_restart` | 已适配的恢复入口仍检查工作台任务 `next_retry_at`；旧非工作台任务可跳过延迟。另有下述旧路径限制 |
| 共同启动约束 | 与 Beast 相同，使用中央准入 | 最终都经过 `TaskManager.start_task` 的进程内准入：运行/排队去重、终态不重启、本机硬上限、容量快照检查、草稿/预约和截止时间、归档/回收站检查 |

上表最后一行适用于两种模式；容量快照目前默认 `disconnected`，实际只保证本控制平面内的 CLI 进程上限。恢复窗口默认 16、本机硬上限默认 8，窗口大于 8 也不能越过中央准入启动超过 8 个执行单元。

更具体的数值来源：

- 吞吐调度：默认上限 8、下限 1、采样周期 5 秒。`ThroughputScheduler.on_success()` 在阈值以下加 1，阈值以上加 0.5；应以代码为准，不能直接照搬它的“慢启动”注释理解为每次翻倍。
- 恢复调度：循环约每 5 秒一次；默认最大窗口 16、确认 20 秒、全局退避 60 秒。普通模式的恢复窗口才采用翻倍后线性增加。
- 工作台新任务 UI 默认异常等待 30 秒、最多 3 次；`0` 表示不限次数。上游给出的 Retry-After 会用于计算 `next_retry_at`。正常目标回合与异常重试分开计数。
- API 监控是独立开关。普通恢复可周期探测；Beast 跳过周期探测路径，但在监控开启且出现新错误时仍可能强制探测，不能宣称 Beast 永不发探测请求。本次两个启动配置均关闭该监控。

### 7.3 生效条件和平台差异

- `/api/scheduler-mode` 的模式切换同时修改 `local_mac_execution_mode`、`recovery_beast_mode`、`throughput_beast_mode`，并重置窗口/确认状态。它**不会自动开启**已关闭的吞吐调度开关。
- `_throughput_tick` 只在 `local`、`docker`、`local-mac`、`local-win` 执行；其中 `local`/`docker` 还要求 `local_docker_mode=true`。独立原生工作台默认关闭此分支；`simulator` 本身也跳过它。
- `local-mac` 由 `local_mac_execution_mode` 派生两个 Beast 开关。
- `local-win` 是现有特殊策略：加载和保存设置时强制 Beast、自动恢复和吞吐调度开启，模式切换被锁定。Windows ConPTY 真实主机仍未完成端到端验收。
- 手工编辑旧设置可以把恢复 Beast 和吞吐 Beast 分开；当前模式显示主要读取吞吐标志。新 agent 诊断时要同时核对两个标志和调度开关，不能只看总览按钮。

### 7.4 必须保留给新 agent 的已知边界

1. **旧本地 Docker 吞吐路径的等待检查不统一。** 在 `local`/`docker` 且吞吐分支启用时，候选包含 `waiting_recovery`，分支可直接调用 `start_task`；中央准入目前没有统一检查 `next_retry_at`。因此，该路径可能绕过恢复入口对工作台等待时间的保护。本次原生默认入口和模拟器未启用这条路径，且本轮没有修改调度策略。下一次调度专项优化应把等待约束收敛到中央准入，同时明确“用户立即恢复”的例外契约。不能将前一阶段的恢复用例通过扩大成“任何入口都绝不绕过等待”。
2. Beast 的全局恢复暂停清理和非拥塞处理较积极；需要大量任务持续推进时才应在明确容量与预算后使用。日常任务建议保持普通模式。
3. 自动调度部分仍读取最多 500 条任务，恢复项目去重还含 `项目N-` 标题规则。这些是旧批量工作流遗留，尚未全部迁移到稳定项目 ID。
4. 当前没有分布式租约、跨控制器的硬上限或服务器预算预留/结算。Beast 不改变这些边界。
5. 默认展开智能管控只改变显示状态，不会自动开启“持续推进目标”、启动待办、恢复历史或修改平台模式。

核验入口：`app/server.py` 的 `set_scheduler_mode`、`_throughput_tick`、`_recovery_tick`、`_recover_waiting_project_window`、`load_ui_settings`；`app/throughput_scheduler.py`；`app/runner.py` 的 `start_task` 和 `_mark_waiting_recovery`。

## 8. 本会话累计工作与新 agent 接手记忆

### 8.1 用户目标和持续约束

项目实际目录：`/Users/a114514/Desktop/codex/k8scodex`。聊天环境偶尔显示 `/Users/codex/workspace`，本机该目录可能不存在，不要在错误目录重建项目。

用户希望：网页直观看到 CLI 的执行过程，后台独立运行；目标、恢复、时间安排和项目会话组织都可操作；服务器配额/账号接口以后才给，现阶段先留适配层；兼顾 Windows；后来追加 Codex App 记录同步、参考 Codex++ 的 UI/交互，以及项目存储管理。最新要求为管控默认展开、存储独立放到工作空间、缩短左栏，并维护本交接文档。

持续遵守：

- 不主动开子 agent，除非用户明确要求。
- 删除默认用 `trash <path>`；保留原有未提交改动、备份文件和用户目录，不使用 `git reset/clean` 扫掉工作区。
- 后续调试仅用 simulator、确定性假 CLI 或测试进程，**不使用真实 Codex token 调用**。不要因为是“探测”就开启真实 API 心跳。
- 本机 Codex 历史读取已获授权，源 App SQLite、会话日志、auth/config 和安装文件保持只读，不为同步而改写。
- 浏览器操作使用 `mcp__cua_repl`，不从 shell 启动 Playwright/AppleScript 做 UI 操作。仓库里旧 `.cjs` UI 测试是早期产物，不代表本会话后续可以绕过这个约束。
- 若后续确实涉及 iOS，编译/运行必须且只能使用 UDID 以 `FAC4325D` 开头的唯一模拟器；本项目当前工作不需要 iOS。
- 本会话没有要求提交或部署；迄今没有创建 Git 提交，也没有替用户重启真实任务服务。

### 8.2 按阶段汇总，避免重复实现

| 阶段 | 已完成工作 | 详细记录 |
| --- | --- | --- |
| 既有重构基础 | Codex Fleet 全站视觉；轮询合并/退避、隐藏暂停、DOM 复用；修正吞吐样本、并发、配置合并、持久化尾部和权限/路径问题 | `reports/refactor-2026-09-19.md`，第 80 行起另有长期方案 |
| 会话框架首版 | 浮动、多标签、拖动/缩放/停靠的会话查看器；结构化事件与原始输出；事件游标/缺口；本机准入锁；未来服务器容量适配层 | `reports/session-framework-2026-09-19.md` |
| 原生终端与工作空间 | POSIX PTY、xterm.js、本地 raw-byte 采集、终端只读；独立 CLI 页；项目历史分页、提示词库；全站功能色与统计图修复 | `reports/ui-terminal-workspace-v3.md` |
| Windows 兼容 | 去 Unix 硬依赖、Windows 命令/路径/BOM/编码；可选 ConPTY；进程树停止；PowerShell 启动和部署说明 | `reports/windows-compatibility-2026-09-19.md`、`md/windows-deployment.md` |
| 项目聊天工作台 | 项目→会话→轮次；新建/重命名/移动/归档/软删除/恢复；模型与强度；提示词工作室；目标编辑；准确 UUID 恢复；目标续跑与异常次数分离；预约、倒计时和运行截止 | `reports/workbench-v5-2026-09-19.md` |
| Codex App 同步与空间管理 | 只读索引、项目/归档/置顶映射、过滤子任务、倒序历史分页、Markdown 阅读/导出、复用草稿；独立整理覆盖层；存储扫描和 trash 预览 | 本文第 1–6 节 |
| 本次收尾 | 管控默认展开；历史显示只读详情；存储独立页面；导航简写/管理折叠；项目默认收起；手机工作空间导航；模式核验与累计交接 | 本文第 7–9 节 |

这些阶段是累计交付；各旧报告中的测试数与“尚未支持”描述只代表当时。例如首版“没有 PTY”已被后续终端实现取代；v3“没有外部 Codex 历史”已被只读同步取代；旧报告里的存储弹窗已被本次独立页面取代。

早期曾进行无初始提示词的真实 Codex TUI 启动检查，并有一次真实联调用于定位插件警告误判。用户随后明确要求只模拟；从该约束生效后，验收采用模拟器和假进程。不得把“当前测试全为模拟”写成“整个会话从未运行过真实 CLI”，也不得据早期试跑宣称最终版本已通过真实上游全链路验收。

### 8.3 当前代码地图

| 文件 | 职责 |
| --- | --- |
| `app/server.py` | HTTP、鉴权范围、设置、调度循环、预约、历史/存储路由 |
| `app/runner.py` | 所有执行入口的准入、执行生命周期、目标与恢复、native/worker/docker/k8s 边界 |
| `app/state.py` / `app/models.py` | JSON 任务状态、事件尾部、原子/定时持久化、转换约束 |
| `app/database.py` | SQLite 用户/项目/提示词/平台元数据 |
| `app/workbench.py` | 会话分组、控制参数、准确恢复会话 ID |
| `app/session_policy.py` / `app/event_stream.py` | 输出检测、错误归因、对外事件适配 |
| `app/terminal_runtime.py` | PTY/ConPTY/raw-byte 有界内存缓冲 |
| `app/capacity_provider.py` | 与未来服务器格式隔离的容量契约；默认未连接 |
| `app/codex_history.py` | Codex 源格式兼容、只读索引、覆盖层、日志分页 |
| `app/storage.py` | 按需磁盘扫描、保护与回收站计划 |
| `web/app.js` / `web/index.html` | 共享状态、API、主导航和页面骨架 |
| `web/workbench.js` / `web/workbench.css` | 当前主任务聊天页、管控与布局 |
| `web/storage.js` / `web/history-tools.js` | 独立存储页与受限 Markdown |
| `web/terminal-viewer.js` / `web/workspace.js` | 独立终端、项目/提示词功能 |
| `web/session-console.js` | 旧日志浮窗仍作为诊断入口，不要误删 |

### 8.4 数据、启动和可重复验证

- 正式工作台状态：`~/.local/share/k8scodex/workbench`。其中 `platform.db` 已写入历史索引，来源 `~/.codex`，本次同步快照 545 主会话 / 32 本地目录分组。源数量会变化，应重新读取状态，不把数字当常量。
- 模拟预览：18084，入口 `scripts/preview_workbench.py`。当前数据目录：`/private/var/folders/l1/d94q360s65q4lqwzvk97px9w0000gn/T/fleet-workbench-demo-juvtpans`。预览命令与 PID 需要接手时重新确认，不能盲杀旧 PID。
- 保留现有预览数据的重启方式：

```bash
CONSOLE_PREVIEW_DATA_DIR=/private/var/folders/l1/d94q360s65q4lqwzvk97px9w0000gn/T/fleet-workbench-demo-juvtpans python3 scripts/preview_workbench.py
```

- 实际执行入口 `scripts/run_workbench.py` 会启动可运行真实 CLI 的服务，仅在用户要实际使用时运行，不拿它调试；默认端口也为 18084，和预览不能同时占用同一端口，可显式指定 18085。
- 只同步索引：`python3 scripts/sync_codex_history.py`，不启动 runner。
- 旧 18086/18087 预览为早期版本，已在前阶段停止；不把旧 URL 当最新交付。
- Python 验证：`python3 -m unittest discover -s tests -p 'test_*.py' -v`；集成验证：`python3 tests/smoke.py`；JS 可用 `node --check`。真实 Windows ConPTY 用例在 macOS 跳过，不代表 Windows 实机验收。
- CLI 缓冲和历史都有界，网页关闭不停止任务；机器休眠期间本机不能持续执行。不要承诺无限历史、跨进程恢复整个终端屏幕、真实服务配额或分布式并发上限。

### 8.5 接手时先做什么

1. 读本文与用户最新要求，查看 `git status`；大量未提交变更横跨各阶段，不要只看最后一次 diff 就覆盖旧实现。
2. 核对当前目录、预览进程/端口与数据路径；优先复用当前模拟预览。新 UI 测试通过 CUA，真实数据仅读取。
3. 依据任务选择文件，不为读取文档启动真实工作台或开启 API 监控。
4. 服务器接口仍待用户提供。后续可扩展适配器、原子配额/租约/账本，不能自行假定账号规则。
5. 维护本报告的“当前状态”和验证记录；发现旧文档与代码冲突时明确纠正，不重复实现已有能力。

## 9. 本次界面调整与验证

- 智能管控默认展开，允许手动收起；刷新后恢复默认展开。新任务/现有工作台任务显示控制表单，导入历史显示只读详情和复用入口，防止把历史记录当可调度任务。
- 桌面使用项目栏、会话、管控三列；窄屏管控放到会话下方，保持展开且不覆盖聊天。无需增加浮层确认。
- 存储从任务页弹窗移到工作空间主导航，独立 `/#storage` 页面；刷新和直接访问均可进入，不依赖先加载任务页。
- 左栏标签缩短为总览、CLI、提示词、任务、存储、统计、审计；成员/设置放入可展开的“管理”。手机增加工作空间导航按钮。
- 项目默认只展开当前项目、运行中的项目或搜索命中项；每组先显示 5 条。完整会话标题仍保留，长标题省略显示；同步时间和略过子任务等详情放在提示信息中。
- 存储选择器仅显示项目名，完整路径单独显示；切换目录清空旧扫描结果，扫描中锁定选择器，用户切换使旧请求失效。扫描、清理保护与回收站后端语义保持不变。
- 本轮没有改动普通/Beast 算法，没有切换实际调度模式，没有调用真实模型，也没有清理真实项目文件。


本轮验收：

- `python3 -m unittest tests.test_regressions tests.test_workbench -q`：29 项通过。用于核对当前调度/恢复契约及工作台 API；本轮未调整后端算法。
- `node --check` 检查 `web/app.js`、`web/workbench.js`、`web/storage.js`；`git diff --check` 通过。
- CUA 浏览器验证：桌面三列默认展开、手机下方管控、手动收起/展开、历史只读详情、精简项目搜索、工作空间导航、独立存储页直接访问/刷新、真实目录只读扫描、管理员/普通用户切换；控制台没有脚本错误。
- 预览仍为 `http://127.0.0.1:18084/#tasks`；独立存储页为 `http://127.0.0.1:18084/#storage`。本轮未重启模拟后台或真实执行服务，页面刷新即可加载 UI 改动。
