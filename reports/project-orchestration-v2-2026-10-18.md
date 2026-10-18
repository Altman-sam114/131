# 项目与任务智能调度重构方案

日期：2026-10-18，用户界面时区 Asia/Taipei。状态：设计与交接稿，尚未修改生产实现。

**最新交接约束：实施 agent 应完成 P0–P4 及可离线完成的 P5 验证，只使用 fake CLI、mock provider、fixture 和 simulator；禁止调用真实模型、真实推理 API、真实 Codex 编程会话或计费探测，不消耗用户模型额度。功能完成后交付独立测试清单，逐项标明模拟已验证、未验证、操作步骤和预期结果；后续真实验证由其他 agent 在用户另行安排后执行。**

本方案基于当前工作区实际代码、OpenAI 官方文档、官方 `openai/codex` 源码，以及本机 CLI 的只读元数据验证。交互原型见同目录下 `prototypes/project-orchestration.html`；原型使用演示数据，不执行 CLI。

## 1. 建议采纳的核心设计

把产品的中心从“定时启动一个提示词”改为“持续推进一个项目里的工作”。用户只需要选择项目、写好目标或任务队列、选择运行环境，再启动项目。程序负责选任务、开会话、保存交接、判断完成、续跑、切换任务和等待恢复。

建立五个明确概念：

| 概念 | 含义 | 生命周期 |
| --- | --- | --- |
| 项目 Project | 一份工作目录及其长期规则、默认模型、运行策略 | 长期存在 |
| 任务 Task | 用户想完成的一件事，包含目标、范围、验收条件 | 可以跨很多会话 |
| 会话 Session | 一段 Codex 对话，绑定真实 CLI thread/session ID | 可结束、续接或换新 |
| 执行 Run | 程序发起的一次 CLI 执行尝试，含结果、原因和证据 | 一次启动到彻底结束 |
| 计划 Schedule | 项目什么时候允许工作，以及最晚什么时候收尾 | 只管时间，不复制任务 |

**必须区分：进程退出、会话结束、任务完成、项目结束。四者不是同一个状态。**

建议的产品行为：

- **无监督项目：**默认只有一个持续任务。每轮读交接、继续目标、更新交接。阶段完成后推进该目标中尚未完成的下一步。
- **半监督项目：**有一个可排序的任务队列。当前任务未完成就继续，完成并通过规则验证后才推进下一项。用户可以随时补充任务。
- **有监督：**作为半监督项目的“完成后需我验收”选项，支持项目默认值与单任务覆盖；第一版不再增加一种几乎重复的项目类型。
- **运行环境单独选择：**稳定持续、周期额度、故障重试。这三个策略可用于任一项目类型。
- **新会话是默认交接方式：**符合本次需求；也保留精确续接原会话的可选策略。项目、任务和文件都不会因为换会话而重新创建。
- **权限：**平台管理的 Codex CLI 启动统一采用用户已要求的 `--yolo`，覆盖首次、续接、自动计划、恢复启动。
- **模型：**使用实际执行主机、实际 CLI、实际配置的 Codex 模型目录。Claude、Gemini 等只要在该 Codex 目录中出现，就原样展示，不维护品牌白名单。

“智能”应主要来自可靠的状态机、可追溯的完成规则和自动恢复，而不是让另一个模型随意决定什么时候切换任务。

## 2. 当前实现与需要改动的位置

工作区：`/Users/a114514/Desktop/codex/k8scodex`。检查时 Git HEAD 为 `d7ba251df1109b2d529447e848a81f83e7bb7af9`，同时存在未提交改动，因此以下描述以工作区内容为准，不等同于该提交。

| 现有模块 | 已具备 | 缺口与改法 |
| --- | --- | --- |
| `app/database.py:24` | `workspace_projects(owner,path,name)` | 项目只是目录登记；增加稳定 project ID、项目类型、默认策略与版本 |
| `app/workbench.py:48` | 按目录和 conversation_id 聚合项目/会话 | 新增业务任务层；原会话归到任务下面 |
| `app/models.py:143` | Task 是启动指令与运行态的结合 | 不直接把旧 Task 当新业务 Task；过渡期作为 legacy execution record |
| `app/automations.py:29` | 单次、间隔、每日、每周、时区、漏执行规则 | 计划目前携带 prompt/model/project_dir；新计划改为指向 project_id |
| `app/automations.py:105` | SQLite 触发记录、唯一索引 | 复用持久化、幂等思想；新任务推进需和完成结算在同一工作流数据库事务内 |
| `app/server.py:260` | 自动计划到点创建 CLI Task | 明确设置 `auto_restart=False`、`auto_continue_goal=False`；目前不是持续工作流 |
| `app/server.py:219` | 到点启动与截止停止 | 目前直接停止任务；新增 checkpoint/drain 的收尾阶段 |
| `app/server.py:411,512` | 吞吐调度、异常恢复 | 新工作流任务只能由一个调度器负责，避免三套循环同时拉起 |
| `app/runner.py:75` | 参数拼装、JSONL、模型与强度注入 | 权限路径不统一；模型能力固定；字符串拼接应逐步换为 argv 构建 |
| `app/runner.py:142` | macOS Worker 命令改写 | 会将完全访问改回 workspace-write，或移除恢复命令的 bypass 标志 |
| `app/session_policy.py:163` | 根据自然语言识别“完成” | 可保留为提示，不能作为串行队列推进依据 |
| `app/runner.py:603` | goal 正常结束后继续，不消耗错误重试次数 | 保留这个区分，但新流程不要依赖 `/goal` 文本指令的解释 |
| `app/event_stream.py` | JSONL 对话/工具展示适配 | 提升为执行事件适配器，向状态机输出明确事件 |
| `app/server.py:1950` | 内置模型列表加 `models_cache.json` | 没有完整配置、身份、新鲜度和能力过滤；用 Codex discovery 替换 |
| `web/workbench.js` / `web/automations.js` | 会话工作台、日历、计划编辑、历史 | 合并为以项目为中心的导航；日历排项目工作窗口 |

已有的文件夹选择、权限检查、用户归属、终端日志、停止与准入、时区处理、触发去重、容量接口可以复用。无需更换 Python 标准库后端与原生 Web 技术栈。

检查开始时已有改动：`app/automations.py`、`app/server.py`、`web/automations.css`、`web/automations.js`、`web/index.html`，以及未跟踪的 `tests/automation_time.cjs`、`tests/automation_ui.cjs`、`tests/test_automations.py`、`web/automation-time.js`、`web/release.css`。后续会话应先重读 `git status`，不要覆盖、回滚或误归属这些工作。

## 3. 项目和任务的产品规则

### 3.1 无监督项目：一个长期目标

创建流程：选择已有目录 → 选择“长期推进” → 写目标 → 选环境策略 → 启动。

默认只暴露：长期目标、当前进展、下次动作、暂停、修改目标、交接记录。任务卡片内可有里程碑和待办，不另造一串顶层任务。

规则：

1. 一个项目最多有一个未归档的持续任务。
2. 任务可以跨任意多个 Run 和 Session；每轮都读取最新目标版本与已接受的交接。
3. 修改目标生成新 revision，默认下一轮生效；可选择“收尾后立即应用”。正在运行的旧版本不会被偷偷改写。
4. 阶段完成只记录 milestone，不把长期项目标为永久结束。
5. 如果长期目标中确实已无可执行工作，进入 `waiting_direction`（等待新目标），不编造需求、重复提交或空转。用户补充目标后继续。
6. 用户可以主动“结束长期目标”，或对有明确终点的长期目标选 `finish_on_goal`。这是结束条件，不是进程退出条件。

### 3.2 半监督项目：一个持续维护的任务队列

任务必须有：标题、目标、验收标准。目录、模型、强度、运行策略从项目继承；单任务可以覆盖模型与验收方式。

默认串行，不要求用户为每个任务估算开始时间。队列顺序决定下一项，运行窗口决定何时允许开始。

- 完成自动验收的任务自动推进。
- 需要人工验收的任务进入 `waiting_review`，队列停在这里；其他项目可以继续。
- 缺信息、需要重新登录、条件不满足等进入 `blocked`，默认不越过。用户可选择补充、跳过或取消。
- 排序只改变尚未执行的任务；运行中的任务固定在当前位置。若要插队，明确执行“当前任务收尾后插入”。
- 用户停止、暂停、取消都具有持久语义，后台不能将其当作故障再拉起。
- 队列清空后项目进入“全部完成”，停止新增运行；加新任务后按已保存策略继续。

第一版只支持线性串行，预留 `depends_on` 字段但不立即实现 DAG、跨项目依赖或同目录并行。

### 3.3 项目类型切换

单任务切为队列：保留原任务及历史，允许追加新任务。

多任务切为长期：先选择保留为长期目标的任务，其余只移到“已搁置”，不删除。活动 Run 先收尾后切换。

项目分类只影响工作组织和自动推进，不改变 CLI 的审批权限。

## 4. 完成与交接协议：Markdown 负责记忆，JSON 负责机器判定

### 4.1 为什么不直接寻找 Markdown 中的 DONE

自然语言、勾选框和“已完成”可能出现在引用、日志、旧任务、否定句中。进程也可能 exit 0 但工作只做了一半。只有一个 `DONE` 文件还会出现旧文件残留、跨任务误用、写入半截、旧版本目标已过时等问题。

推荐每个 Run 返回有版本的结构化结果，程序独立校验，Markdown 保留详细交接。JSON 中的 `complete` 是模型的完成声明，不自动等于任务已完成。

### 4.2 文件布局与权威来源

```text
<project>/.codex-orchestrator/
  project.md                         # 项目长期背景、约束，用户可编辑
  tasks/<task_id>/
    task.md                          # 由任务 revision 渲染的目标与验收标准
    handoff.md                       # 最近一次已接受交接的便捷副本
    runs/<run_id>/
      request.json                   # 程序生成的本轮身份、revision、deadline
      handoff.md                     # 本轮交接候选快照
      agent-result.json              # CLI 最终结构化输出，尚未被信任
      runner-receipt.json            # 程序记录：退出、校验、验收、文件摘要
      events.jsonl                   # 有界、可分卷的执行事件
```

程序的 SQLite 状态是任务完成与队列推进的唯一权威。目录中的文件是交接及诊断材料；模型不能靠编辑一个状态文件直接启动下一个任务。

- Run 路径永不复用；每次启动生成新的 `run_id` 和随机 `run_nonce`。
- `task.md` 由任务 revision 生成；用户在 UI 修改，不与模型同时覆写。
- 交接先写本轮文件，模型可用同目录临时文件 + 原子 rename；程序接受后才更新 `handoff.md` 便捷副本。
- 数据库记录被接受的交接快照路径和 hash。文件成功写入、数据库未提交时可对账；数据库提交后便捷副本未更新时可重建。
- 交接副本不是恢复依据的唯一来源，防止原子 rename 与数据库事务之间崩溃造成误读。
- 路径解析限定在项目任务目录，不跟随越界符号链接。nonce 用于避免串单和旧报告误认，并不是 YOLO 同用户环境下的防恶意安全边界。
- 默认不把运行日志加入 Git，不擅自改用户全局 ignore；安装工作流时提供项目级忽略建议。用户希望版本化的 `project.md` 可独立保存。

### 4.3 交接 Markdown 模板

```markdown
# 任务交接

任务：task_auth；目标版本：7；本轮：run_003

## 当前目标与范围
修复平台管理的 CLI 权限参数，覆盖首次、续接、计划和恢复路径。

## 本轮完成
- 已检查命令构建器和 macOS Worker 的命令改写。
- 已统一首次启动的 argv 生成，尚未验收恢复路径。

## 文件与现场
- 关键修改：app/runner.py。
- 工作区存在用户原有未提交改动；不要覆盖。
- 当前未运行后台测试进程。

## 验收证据
- CLI 参数契约测试通过；恢复路径集成测试待做。

## 尚未完成
- 检查自动计划与恢复是否仍添加冲突的 sandbox 参数。

## 下一轮第一步
读取恢复命令构造，补齐恢复路径契约测试，再验证 macOS Worker 传参。

## 阻塞与需要用户处理的事项
无。
```

交接必须具体到下一步与证据。每次工具阶段完成后保存小检查点，不等到整个会话最后；但无法保证突然断电或进程被杀时还能生成一份新的总结。此时使用最后一次有效交接，加上工作区现场和 runner 事件摘要恢复，并显示交接的实际时间。

### 4.4 最小结果契约

```json
{
  "schema_version": 1,
  "project_id": "prj_k8s",
  "task_id": "task_auth",
  "task_revision": 7,
  "run_id": "run_003",
  "run_nonce": "program_generated_random_value",
  "outcome": "incomplete",
  "summary": "首次启动已修复，恢复路径尚待验证",
  "handoff_path": ".codex-orchestrator/tasks/task_auth/runs/run_003/handoff.md",
  "next_action": "验收自动计划和恢复路径",
  "checks": [
    {"criterion_id": "argv-contract", "claimed_status": "passed", "evidence": "tests/test_cli_launch_policy.py"}
  ],
  "blocker": null
}
```

`outcome` 仅允许 `incomplete | complete | blocked`。`checks` 是声明与线索，程序自己的 verifier 记录保存在 receipt / 数据库中。任务验收项 ID 来自任务定义，不能由模型增删或修改通过条件。

可交给 `--output-schema` 的初版 Schema：

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["schema_version", "project_id", "task_id", "task_revision", "run_id", "run_nonce", "outcome", "summary", "handoff_path", "next_action", "checks", "blocker"],
  "properties": {
    "schema_version": {"type": "integer", "enum": [1]},
    "project_id": {"type": "string"},
    "task_id": {"type": "string"},
    "task_revision": {"type": "integer"},
    "run_id": {"type": "string"},
    "run_nonce": {"type": "string"},
    "outcome": {"type": "string", "enum": ["incomplete", "complete", "blocked"]},
    "summary": {"type": "string"},
    "handoff_path": {"type": "string"},
    "next_action": {"type": "string"},
    "checks": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["criterion_id", "claimed_status", "evidence"],
        "properties": {
          "criterion_id": {"type": "string"},
          "claimed_status": {"type": "string", "enum": ["passed", "failed", "not_run"]},
          "evidence": {"type": "string"}
        }
      }
    },
    "blocker": {"type": ["string", "null"]}
  }
}
```

长度上限、真实 ID 匹配、revision 一致、路径约束、交接存在、文件大小和验收项集合等由本地校验器强制检查；不要因为 JSON Schema 成功就省略业务校验。特定模型不支持结构化输出时，适配器可采用严格的结果文件协议，并标记该能力；失败不能静默降级为自然语言“完成”。

### 4.5 何时真正完成

```text
有效任务完成 =
  当前 Run 已结束，且其子进程/工具已停止
  AND 结构化结果完整且属于该 project/task/revision/run/nonce
  AND outcome == complete
  AND 本轮没有未解决的执行故障或过期租约
  AND 验收规则通过
  AND （无需人工验收 OR 用户已通过该版本）
```

三种验收方式，创建任务时清楚展示：

| 方式 | 适用 | 自动推进 |
| --- | --- | --- |
| 规则验收（推荐） | 有测试命令、产物、格式或结果约束 | 由 runner 独立执行/核验通过后推进 |
| 人工验收 | 视觉效果、产品决策、难以客观检测的结果 | 等用户通过 |
| 自报完成 | 用户明确选择、不方便自动验证的低风险工作 | 完整声明 + 交接后推进，并显示“自报完成” |

验收命令由用户/任务模板预先配置，按 argv、cwd、超时与输出大小限制执行，不执行 `agent-result.json` 临时提供的命令。针对确定性检查，无需另开模型评审。测试通过也不证明所有业务质量，UI 展示具体证据和验收方式。

判定分支：

- 正常 exit 0 + `incomplete`：仍是同一任务；根据环境策略安排下一 Run。
- 正常 exit 0 + 缺失/坏格式结果：`handoff_invalid`；不推进。有限次数尝试补齐协议，反复失败转“需要处理”。
- 非零退出、被停止或断线：记录故障或停止原因；即使磁盘存在 `complete` 也不能自动完成。恢复后重新核验。
- 旧 revision 的完整结果：保存历史，可作参考，但不能完成新 revision。
- 新任务不得使用旧任务的 `complete`；旧 Run 的迟到事件不能改变新 Run 状态。
- 同一个有效结果被读两次：事务幂等，只生成一次完成事件和一次后继调度意图。
- 用户改了需求导致验收失效：回到待执行，历史完成版本保留。

长期任务的 `complete` 表示本阶段完成；若还有已声明范围内的工作，继续该长期任务。若没有剩余工作，进入 `waiting_direction` 或按 `finish_on_goal` 结束，不自动扩大范围。

## 5. 会话的创建、续接和交接

### 5.1 默认：新会话接力

每个 Run 新建 CLI 会话，任务身份不变。Prompt 由程序按顺序生成：

1. 项目约束与用户 AGENTS.md；不把未信任的日志内容当系统指令。
2. 当前任务 revision 的目标、范围和验收条件。
3. 最近已接受交接、上一轮失败原因、需要优先核对的工作区现场。
4. 当前 Run 身份、交接输出路径、结果契约与可用工作时间。
5. 明确要求：不要把会话结束等同于任务完成；仅处理当前任务；不要自行启动下一任务。

保持交接短而准确：最新摘要 + 相关证据路径，完整日志按需读取。长期任务定期整理交接，避免无限增长。

### 5.2 可选：优先续接

稳定环境下用户可以选择复用指定 session。必须使用保存的精确 session ID，禁止用 `--last` 代替任务身份。源会话不可用、历史太长、模型/路由改变或用户要求换新时，以同一任务交接新建会话。

session ID 作为 opaque string 存储；当前本地实现只接受 UUID，后续 adapter 按实际 CLI 能力处理，不能在业务层永久写死格式。切换到下一业务任务默认一定开新会话，避免目标混杂。

### 5.3 截止前收尾

周期窗口或限时时，提前进入 `draining`：停止安排下一轮，让当前运行保存检查点并收尾。`exec` 不是通用交互输入接口，不能假设向它的 stdin 随时追加文本就能改变正在执行的任务。

第一阶段：启动时将截止时间写进 prompt；周期性检查点；到软截止仍未结束就发受控中断，等待宽限期，再终止该 Run 的进程组。中断不会保证模型生成最终总结，系统必须容忍结果缺失。

后续若统一使用 app-server，可用 `turn/steer` 请求保存交接，再在需要时 `turn/interrupt`；仍需处理断网、工具未退出、保存失败等情况。程序不能把“发送了停止请求”当作“进程已经关闭”。

## 6. 三种环境策略

### 6.1 稳定持续：continuous

适合账号与网络稳定，可持续工作。

- 正常会话结束后，若未完成，保存交接并在短间隔后启动下一轮，默认 10 秒。
- 当前任务通过验收后，立刻选择队列下一项；长期模式继续唯一目标。
- 默认不强制每小时中断运行中的会话；可配置最长单轮运行时长与换新策略。
- 一个项目同一时间只有一个活动执行。同主机不同项目按全局并发与公平策略分配。
- 连续若干轮没有新的有效进展时暂停自动续跑，显示“需要调整目标”，避免无限重复空转。建议初值 3 轮，结合证据变化/下一步变化判断，不能只看文件 diff（调研任务可能无代码差异）。

这里的“一直跑”是控制器持续负责推进，不承诺单个 CLI 进程永远不结束。

### 6.2 周期额度：windowed

适合每 5～6 小时安排一轮的环境。界面必须把两件事分开：

- **启动间隔**：例如每 5 小时一次，锚定首次计划时间。
- **每次工作窗口**：例如运行最多 60 分钟，剩余时间等待下一次。

计划示例（仅演示，不代表额度规则）：每天从 00:00 起，每 5 小时开一个 60 分钟窗口。01:00 前收尾，05:00 再开始。用户也可以将窗口长度调整得更长；验证 `window_duration <= interval`，相邻窗口不能让旧进程与新进程重叠。

如果当前窗口内 A 完成且还有时间，默认可以启动 B；也提供“下一窗口再启动下一任务”。A 未完成则下次窗口继续 A，不会因为窗口次数变化就盲目换任务。

真实额度与计划分开：

1. 如果当前 provider 提供 `account/rateLimits/read`、`account/rateLimits/updated`，使用适用 bucket 的 `resetsAt`、`windowDurationMins`，保留来源与更新时间。[S2]
2. 同时受多个额度限制时，等待所有阻塞 bucket 恢复；不能只读一个 primary 值。周额度也可能仍阻塞。
3. 用户 5 小时计划不会重置账号额度，也不保证下一窗口一定可用。
4. 自定义路由不一定有 ChatGPT 额度信息。没有数据就显示“按计划重试，额度未知”，不画伪造剩余额度。
5. 确认额度耗尽后，优先遵守可信的重置时间或 Retry-After，再寻找下一个允许的工作时间。窗口策略不能被故障重试绕过。

为了获得额度状态而启动 app-server 只能读取元数据，不自动消费额度重置权益或购买额度。

### 6.3 故障重试：resilient

适合路由或网络经常失效的环境。成功运行时持续推进；出现可恢复中断时，关闭本轮、保留任务，等待后再启动。

建议默认值：每次确认中断后等待 **60 分钟**，允许在 5～180 分钟内调整；抖动默认 0，便于用户理解准确时间。多项目大量共用一个 provider 时可选增加不提前的正抖动，避免同时重连。

只有下列情况进入自动重试：传输失败、临时服务不可用、可恢复流中断、进程异常丢失等。永久错误不能一直按小时浪费重试。

| 情况 | 动作 |
| --- | --- |
| 明确 429，含有效 Retry-After / reset | 遵守服务端等待时间，并结合计划窗口 |
| 502/503/504、连接失败、流最终失败 | 结束本轮后按冷却策略重试 |
| CLI 内部正在正常重连 | 等待其有限重试；避免外层与内层同时反复重启 |
| 401/403、登录失效 | `needs_auth`，等待重新登录或明确配置修正；不当普通网络错误无限重试 |
| 模型不存在、参数不支持、坏配置 | `needs_configuration`；不静默切成另一个模型 |
| 测试没通过、功能没做完 | 任务不完成，由下一正常工作轮修复；不计为网络中断 |
| 缺少需求、必须用户选择 | `blocked`，暂停该项目队列 |
| 用户手动停止/暂停 | 保存停止意图，不自动复活 |

可恢复网络故障默认长期重试，不以三次失败直接放弃用户的长期项目；连续失败达到阈值后采用 provider 级“熔断 + 单个探测运行”，降低影响。状态显示下一次探测时间。用户可选每日次数/时长/费用上限。反复协议错误、无进展与永久故障有独立上限，不能用“网络无限重试”覆盖它们。

### 6.4 下一次运行的统一计算

```text
eligible_after = max(
  now,
  current_run_fully_stopped_at,
  normal_continuation_delay_or_failure_cooldown,
  provider_retry_after,
  applicable_quota_reset_at,
  operator_not_before
)
next_run_at = next_allowed_instant(project_schedule, eligible_after)
```

上述各项都是绝对时间；缺失项不参与。先检查项目是否仍启用、任务是否可运行，再执行计算。到点但没有容量是“等待资源”，不额外累加一次网络冷却。

周期触发用 `anchor + n * period`，不要以每次实际结束时间加 5 小时造成漂移。恢复晚到时默认只合并补跑一次，不补齐全部错过窗口。用户暂停期间错过的计划不在恢复时全部补跑。

数据库存 UTC 时间戳和 IANA 时区；展示使用用户时区。每日/每周的夏令时语义沿用现有实现并单独测试。单机计时使用 monotonic，持久化调度使用 UTC；系统时钟跳变后重新对账。

## 7. 如何识别“已经开始”和“突然中断”

### 7.1 明确执行阶段

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> starting: 已取得执行资格
    starting --> connected: 收到 thread.started
    connected --> working: turn.started + 工作项活动
    starting --> failed: 启动失败/超时确认
    working --> checking: 回合结束并收到结果
    working --> quiet_suspect: 长时间无可见活动
    quiet_suspect --> working: 新活动到达
    quiet_suspect --> draining: 多信号确认失效
    working --> draining: 到期/停止/最终错误
    draining --> stopped: 确认进程及子进程退出
    stopped --> [*]
    failed --> [*]
    checking --> [*]
```

界面分别显示“进程启动中”“会话已连接”“正在工作”。仅检测到 PID、日志横幅或 `thread.started` 不代表已经开始编程。工作项包括模型输出、工具执行或文件操作，不能强制必须写代码才算工作。

### 7.2 信号分层

优先读取 `codex exec --json` 的结构化事件：`thread.started`、`turn.started`、`item.*`、`turn.completed`、`turn.failed`、`error`。[S3]

app-server 的名字是斜线形式，如 `turn/started`、`turn/completed`，不能和 exec 的点号事件混用。两种 transport 都转换成平台内部统一事件。

分别记录：

- `last_transport_event_at`：通道最后活动。
- `last_work_event_at`：模型/工具的可识别工作活动。
- `active_tool_started_at`：长时间工具是否仍在运行。
- `runner_heartbeat_at`：本机 runner 是否存活。
- `last_checkpoint_at`：最近有效交接。
- `internal_retry_state`：CLI 是否已声明正在有限重连。

runner 心跳只说明 runner 活着，不证明上游模型正在工作。长推理、编译或测试期间没有输出，也不能直接当作断网。

初始参数建议（需真实环境测量后调整）：启动握手 120 秒；5 分钟无可见工作进入疑似状态；再检查进程、活动工具、通道与 CLI 重试状态。只有明确退出、最终传输错误、工具超时或达到可配置的无活动硬上限才中断。长工具使用独立期限；疑似状态本身不立即杀进程。保守初始硬上限可设 20 分钟，并允许任务覆盖。

不要在业务日志里简单匹配字符串“429”“done”“error”。工具可能正在阅读一份含这些词的文件。文本适配只能用于旧 CLI 兼容，且保留信号来源和置信度。

### 7.3 关闭与重启

关闭步骤：持久化停止原因 → 撤销后续启动意图 → 请求收尾/中断 → 等待宽限期 → 终止所属进程组或 Windows Job Object → 确认关闭 → 释放槽位 → 排下一轮。

只操作该 Run 记录的进程身份与进程树，验证 PID 出生时间，避免 PID 复用误杀。lease 过期不能直接意味着旧进程死亡。Worker 无法确认时显示“执行状态待确认”，不并发启动第二份写同一目录的任务。

## 8. 调度器与数据模型

### 8.1 一个工作流协调器

增加 `ProjectOrchestrator`，负责业务任务选择、状态推进、时间资格与结果结算。现有 TaskManager 继续负责实际启动、日志、停止与容量准入。

```text
项目工作台 / 日历
        ↓ 用户意图
ProjectOrchestrator + SQLite 事务
        ↓ 持久化 dispatch outbox
RunnerAdapter（exec / worker / future app-server）
        ↓ 结构化事件、退出回执、交接
ResultValidator + AcceptanceVerifier
        ↓ 幂等结算
同任务续跑 / 下一任务 / 等待窗口 / 等待处理
```

新 Run 标记 `controller_owner=project_orchestrator`。旧 `_recovery_tick`、`_throughput_tick`、goal 自动继续逻辑不得自行重启这些 Run。所有入口共用 runner 的准入边界。

任务层最小状态：`draft → ready → active → verifying → done`，辅以 `blocked / waiting_review / waiting_direction / paused / canceled`。`waiting_retry`、`waiting_window`、`waiting_capacity` 是调度等待原因；不要把等待资源当任务失败。

Run 层最小状态：`claimed / starting / running / draining / ended / failed / interrupted / lost`。数据库单独保存 `end_reason`，例如 `normal_incomplete`、`window_deadline`、`network_failure`、`user_pause`。

### 8.2 建议表结构

在现有 `platform.db` 增加工作流表，单机一个控制平面；不引入 Redis/Celery 等新服务。

| 表 | 关键字段 |
| --- | --- |
| `workflow_projects` | id, owner, name, execution_host_id, canonical_workspace, mode, status, default_model_ref, policy_json, revision |
| `workflow_tasks` | id, project_id, kind, title, objective, acceptance_json, position, status, revision, current_run_id, accepted_handoff_ref, review_policy |
| `project_schedules` | id, project_id, timezone, rule_json, enabled, next_at, revision |
| `execution_runs` | id, task_id, task_revision, trigger_key, nonce, controller_generation, runner_ref, session_id, config_snapshot_ref, status, end_reason, deadline_at, retry_at, result_ref |
| `runner_leases` | workspace_key, run_id, generation, holder_id, heartbeat_at, expires_at |
| `dispatch_outbox` | id, run_id, operation, idempotency_key, state, created_at, acknowledged_at |
| `workflow_events` | sequence, project_id, task_id, run_id, type, payload, created_at |
| `model_catalog_snapshots` | context_key, cli_version, source, models_json, observed_at, freshness_status |

`config_snapshot` 记录有效模型 ID、努力等级、provider 引用、CLI 版本、profile/config 指纹与权限策略，不复制 token 或完整凭据。

项目 UUID 与目录身份分离。默认用 `(owner, execution_host_id, canonical_workspace)` 防止重复项目；执行租约基于主机和真实工作目录，同一个物理目录即使被两个项目引用也不能同时自动写入。

任务顺序使用稳定 rank/position + revision。队列重排、目标编辑、通过验收、取消都带 expected_revision，冲突返回 409，让 UI 展示更新差异。

第一版：SQLite WAL、busy timeout、事务、活动目录唯一约束、单数据目录进程锁即可。未来多主机时再做真正的分布式租约与远程 fencing，不把进程内锁描述成跨机器保证。

### 8.3 事务、去重和崩溃恢复

1. 在事务中检查项目启用、队首任务、时间资格和目录互斥，生成 Run + outbox；事务内不调用 CLI。
2. dispatcher 以 run_id/idempotency_key 启动 runner。runner 使用持久启动回执，重复请求返回同一执行身份。
3. 启动前后都可崩溃，因此恢复时先找 runner 回执、PID 出生时间、Worker 记录及会话，不直接再启动。
4. 结果结算与队列推进在一个数据库事务完成；唯一键阻止重复接受同一结果和重复后继意图。
5. 旧 Run 迟到输出按 run_id + generation 拒绝，不能覆盖新运行。
6. 旧进程仍可能活着时必须确认退出或由 runner 撤销写入资格，不能仅凭租约到期启动替身。
7. 已写业务文件但还没提交结果的崩溃，不可能保证外部副作用 exactly-once。恢复 prompt 必须先检查工作区和现有产物，避免重复创建/发布。第一版不自动重复非幂等外部动作。

状态落库是控制器幂等，不能宣称模型对所有外部系统的操作都实现了 exactly-once。

### 8.4 多项目公平与容量

单项目并发固定 1；跨项目保持已有全局和用户并发上限。用 round-robin + 等待时长防止长期项目一直占据唯一槽位。正在运行的长轮默认不强制抢占；可选单轮时间片。

同一个 provider 的共享故障设置 provider 级冷却，避免十个项目同时做相同失败重试。只有一个探测 Run 成功后，逐步恢复其他项目；不要把所有模型/provider 都视为同一配额池。

## 9. 权限统一为用户要求的 YOLO

### 9.1 已验证事实

OpenAI 官方文档把 `--yolo` 定义为 `--dangerously-bypass-approvals-and-sandbox` 的别名，跳过 Codex 的审批与沙箱。[S1]

本机 `/opt/homebrew/bin/codex` 为 `codex-cli 0.160.0`。已执行 `codex exec --yolo --help`，解析成功，未发起模型任务。`exec` 和 `exec resume` 的帮助均有 bypass、JSON 与输出 Schema 能力。

当前代码并非完全没有相关配置：新 exec 会追加 `--sandbox danger-full-access`，resume 会追加完整 bypass，但 macOS Worker 会改回或移除。且命令构造没有统一识别短别名 `--yolo`，有机会追加冲突参数。这是需要统一治理的原因。

### 9.2 目标命令与权限策略

交互终端用户入口：`codex --yolo`。

平台自动执行建议使用等价的非交互形式，保留可观测性：

```bash
codex exec --yolo --json --skip-git-repo-check \
  --output-schema /absolute/path/result.schema.json \
  --output-last-message /absolute/path/runs/<run_id>/agent-result.json -
```

实际实现用 `subprocess.Popen(argv, cwd=project_dir, ...)`，prompt 从 stdin 传入；上面只是命令展示。使用当前选定且实际解析到的 Codex binary；模型/强度/profile 按其能力追加。精确续接形式通过当前 CLI 的 resume 能力构造，禁止 `--last`。新会话模式无需 resume。

新增一个 `LaunchPolicy`，显式包含 `approval=never`、`sandbox=danger-full-access`、`cli_bypass=true`。所有受管启动入口调用同一构建器。移除冲突的旧 `--sandbox`、`--ask-for-approval`、自动审核标志及其等价 config override，再输出一种规范形式，避免重复标志靠顺序碰运气。

`local_mac_codex_command` 不再暗中降级本次用户指定的权限。独立 macOS 账号、容器挂载、文件系统所有权和 macOS 隐私权限仍由操作系统决定，YOLO 不会改变 OS 权限。若仍不能访问目录，UI 应报告实际 OS 错误，不能假称已完全解除。

如果后续使用 app-server 运行任务，按其实际版本 schema 设置 `approvalPolicy="never"` 与 `sandboxPolicy.type="dangerFullAccess"`（thread 默认与 turn 覆盖均需检查），不是给 app-server 硬塞不支持的 `--yolo`。[S2]

YOLO 不等于自动处理第三方登录、MCP 的交互输入或系统级弹窗。此类明确需要用户信息的情况进入“需要处理”，而不是后台无声卡住或擅自批准所有外部动作。

这项权限策略用户已经明确要求，后续实现不要再重复要求批准；本轮只写方案，并未修改其全局 Codex 配置。

## 10. 模型加载：直接复用 Codex 的目录链路

### 10.1 结论

首选调用同一 Codex 可执行文件的 **app-server `model/list`**，而不是复制官方 Rust 代码，也不是抓终端选择菜单，更不是直接读取缓存后拼一组固定 GPT。[S2]

本机只读探测已经完成：启动 app-server → initialize → model/list → 退出。没有调用 `thread/start` 或 `turn/start`。返回 8 个可见模型，默认 `gpt-6.1-sol`；本次目录没有 Claude/Gemini。这里只证明该路径可用，不证明用户路由的第三方模型已经配置或可实际推理。

返回的 `gpt-6-luna` 与 `gpt-5.6-luna` 在该上下文仅到 `max`，而当前内置表包含 `ultra`；`gpt-5.5` 的差异也说明强度不应硬编码。

### 10.2 官方源码实际做法

核查的 `openai/codex` main 提交：`ce0323f2f2d3b25e82806cd555237da3db4e1897`，提交时间 2026-10-17T04:02:21Z。以下是该快照行为，不承诺所有旧版 CLI 一样。

1. app-server 的 `ModelCatalog` 根据有效 config/provider 创建 models manager，并在账号变动后处理失效与配置重载。[G1]
2. `models-manager` 管理 bundled catalog、远端 catalog、刷新策略和缓存；`OnlineIfUncached` 使用有效缓存，否则获取远端；可见性/身份过滤后形成选择器模型。[G2]
3. 缓存不仅有 models，还包含 `fetched_at`、`client_version`、`identity`、ETag。官方会检查匹配关系，不能随意把某账号缓存混给另一个路由。[G3]
4. 配置支持 `model_catalog_json` 静态目录；此时由 Codex 读取其配置路径。[S4][S5]
5. 当前上游 provider 结构还有 `model_catalog_url`；远端发现受认证方式、provider 能力和 feature 开关影响，不是所有自定义 `base_url` 都会自动 GET `/v1/models`。[G2][G4]
6. `codex debug models` 是 raw catalog 的诊断入口，当前实现使用同一个 models manager；`--bundled` 仅显示二进制内置目录，不能用于满足路由模型发现。[G5]

### 10.3 最小协议

启动 `codex app-server --listen stdio://`，stdin/stdout 逐行 JSON-RPC；stderr 单独采集诊断，不能混进 RPC 解析器。

```json
{"id":1,"method":"initialize","params":{"clientInfo":{"name":"k8scodex","version":"2.0"}}}
{"method":"initialized","params":{}}
{"id":2,"method":"model/list","params":{"limit":100,"includeHidden":false}}
```

等待 initialize 成功后才能发送 initialized 和后续请求。`nextCursor` 非空则继续分页，不依赖第一页恰好包含所有模型。

典型映射：

| Codex 字段 | 平台使用 |
| --- | --- |
| `id`, `model` | 保留两者；选择键为运行配置 + id，推理提交使用 model |
| `displayName`, `description` | 菜单名称与辅助说明 |
| `isDefault` | 当前目录的默认项；项目显式选择优先 |
| `supportedReasoningEfforts` | 只展示该模型支持的强度 |
| `defaultReasoningEffort` | 未覆盖时使用该模型默认 |
| `inputModalities` | 决定是否允许图像等输入 |
| `hidden` | 默认不展示；诊断可以单独查看 |
| 可选 service tier / upgrade 等 | 能力检测后使用，保留未知扩展，不强制老版本具有 |

`model/list` 的接口 schema 未提供任意 `cwd` / provider 参数，不能假设把项目目录塞进这条请求就切换目录。通过 app-server 进程的有效上下文实现隔离。

### 10.4 保证和用户打开 CLI 时看到一致

建立 `ExecutionContext`，至少包含：实际执行主机/OS 用户、Codex binary 路径与版本、CODEX_HOME、cwd、选定 profile、配置覆盖、代理与必要环境、认证身份变化标识。

- discovery 和真正执行必须使用同一个 context builder，避免网页读控制面用户缓存、Worker 用另一个用户配置。
- 各版本的 profile / override 参数可能不同，通过 CLI help 与协议能力验证后生成，不猜 app-server 支持 `--profile`。
- 远程 Worker / 容器在执行端发现模型，返回去敏感化目录；不把本机模型清单冒充远程结果。
- 不只复制 `config.toml` 与 `auth.json` 后宣称已继承完整配置：profile 文件、catalog 路径、认证命令、引用文件、代理与信任设置也影响行为。优先使用同一个真实配置环境；容器明确映射必要引用并做匹配检查。
- 用户切换本地路由后，监测配置/profile/catalog 变更，标记 snapshot 过期；在下一次打开菜单或启动前重新发现。仅路由服务内部变更而文件未变时，提供“重新读取 Codex”并按 TTL 刷新。
- 菜单显示“来自当前 Codex · 更新时间”；失败显示“上次目录/加载失败”，不默默补上一组可能不可用的官方模型。
- 新 context 首次读取失败且无对应缓存：显示不可用与诊断入口；可显式输入模型 ID，标记“未验证”，不当作发现成功。
- 已选模型消失：保留原 ID 与任务历史，提示需要选择。不要自动换成 GPT，因为行为、费用与数据路由都可能改变。

缓存 key 应按主机、用户、binary/version、CODEX_HOME、cwd、profile、config revision 与认证/路由身份变化分区。平台可以为 key 使用不包含凭据的指纹；不要把 token 写日志、传给前端或直接用明文 token 当 key。

如果需要同时看多个运行配置，逐个读取再按“配置 / provider”分组，唯一键是 `(execution_context_id, model_id)`；不能仅以模型名称去重。

### 10.5 Claude / Gemini 通过路由的实际边界

用户已有路由时，平台无需再独立接入 Claude 或 Gemini SDK。保持与 Codex 同一路径即可。但有两个不同条件：

1. **可发现：**Codex 的有效目录确实包含该模型。
2. **可执行：**路由支持该 CLI 版本所用的协议、流式事件、工具调用、取消和结构化输出等能力。

只有路由推理地址可以接收一个模型名称，不代表 Codex 菜单一定会自动列出它。若原生 CLI 自己没有显示，先按当前版本支持的目录配置解决；平台不伪装已发现。普通 OpenAI `/v1/models` 的简短 ID 列表也不一定满足 Codex-native catalog 所需元数据。

当前核查的上游对兼容 provider 使用 Responses 路径，`wire_api="chat"` 已不支持；不要把只支持 Chat Completions 的代理当作自动兼容。[G4] 具体部署以实际 binary 的能力为准。

不同模型不一定支持 GPT 风格的 reasoning effort 或 service tier。未知能力就省略参数/明确展示未知，禁止固定加 `high`、`ultra` 或 `service_tier="default"` 导致路由报错。

发现接口不做计费推理测试。未来可提供用户主动触发的轻量兼容性检查，分别报告发现、工具、结构化结果与恢复能力。

### 10.6 兼容策略

优先级：`model/list` → 当前 CLI 支持的 `debug models`（需做可见性/能力语义适配）→ 同 context 的平台已验证旧快照 → 明确标识的手动 ID。

`models_cache.json` 只作诊断或受版本与身份校验的旧版降级，不作为权威 API；不要跨 context 读通用缓存。raw catalog 与 picker 语义可能不同，fallback 必须标明来源，不声称天然完全一致。

第一版用 `exec --json` 执行 + 小型 app-server discovery 客户端，变更量最小；后续需要更可靠的实时 steer、interrupt、quota 事件时，再将执行切换到 app-server adapter，业务状态机无需重写。

## 11. 界面：项目工作台成为默认入口

### 11.1 页面布局

保留当前柔和绿色配色与工作台结构，减少在“任务 / 自动任务 / 会话”之间来回跳转。

桌面三栏：

- 左侧项目列表：项目名、长期/队列标签、当前工作或等待原因。按需筛选正在工作、需要处理；不展示大量 session ID。
- 中间工作区：长期目标编辑，或任务队列；点击任务查看目标、验收、交接与运行记录。
- 右侧运行规则：环境策略、下次动作与时间、模型/强度、计划窗口。高级诊断折叠。

窄屏用项目选择器 + 主工作区，运行规则可展开到下方。保留完整操作，不把启动/暂停依赖 hover。

日历保留为“项目工作时间”视图。拖动窗口只修改时间，不复制目标和任务。点击日历事件跳到对应项目当前任务。

### 11.2 最常用动作

| 用户想做 | 界面行为 |
| --- | --- |
| 安排一个长期项目 | 选目录、写一个目标、选环境，开始 |
| 今晚跑三件事 | 选择队列项目，连续添加三项，排序，启用夜间窗口 |
| 修改正在做的目标 | 保存为下一 revision，显示“下一轮应用” |
| 临时加急任务 | 当前任务收尾后插入，已运行任务不悄悄移位 |
| 知道下一步会做什么 | 常驻一句：“任务 A 尚未完成，05:00 继续”；原因可展开 |
| 让它停止 | “暂停项目”默认立即禁止新 Run，并收尾当前；另有明确“立即中断” |
| 处理一个坏任务 | 当前任务卡上补充信息、重新执行、跳过、取消 |
| 验收结果 | 查看具体证据与 diff/产物，点通过或修改要求 |
| 改模型 | 选择当前 Codex 返回的目录，选择后即时联动可用强度 |
| 查看底层原因 | 展开诊断看 CLI 版本、context、权限与错误；普通页面不塞长命令 |

暂停项目与暂停计划不同：项目暂停禁止该项目所有自动启动；暂停某条计划只暂停该时间来源。UI 用清晰文案显示作用范围。

### 11.3 流畅性标准

以下为实现验收目标，不是本轮已测生产性能：

- 输入、选项切换、拖动等本地反馈目标小于 100ms。
- 本机普通保存接口目标 p95 小于 250ms；不把远程模型发现阻塞在保存事务里。
- 先用已知模型目录渲染，再异步刷新，显示更新时间。
- 使用增量事件与稳定 DOM；编辑中的输入、光标、滚动和已展开详情不因轮询重建而丢失。
- 推荐 SSE + event cursor；断线后增量补齐，服务端状态为准。第一阶段也可沿用带版本的增量轮询。
- 完成、暂停、拖动等操作 optimistic feedback + 版本冲突回滚；启动不能在尚未拿到 runner 回执时显示“正在编程”。
- 显示事实状态和完成的验收项，不用猜测的进度百分比。
- 队列大于约 200 项或日志很长时按需分页/虚拟化；避免每秒序列化全部 tasks.json。
- 通知只在任务/项目完成、需要用户处理、恢复成功或计划异常时出现；普通重试与无变化状态留在时间线。

### 11.4 交互原型范围

原型提供两个示例项目，可体验：长期目标/多任务队列、任务编辑、新增与排序、三种环境、开始/暂停、会话未完成后的续接、完成验收后的推进、断线与时间前进、人工验收、交接及运行记录。模型路由选项明确标记为演示目录，不能用它推断本机已配置的第三方模型。

原型不连接当前服务，不写任务数据库，不打开真实 CLI；只用于确认交互和状态语义。

## 12. API 和模块建议

新增 `/api/v2`，避免现有 `/api/tasks` 的旧运行语义混入新业务 Task。

| 接口 | 作用 |
| --- | --- |
| `GET/POST /api/v2/projects` | 项目清单与创建 |
| `PATCH /api/v2/projects/{id}` | 分类、目标默认值、模型、策略；带 revision |
| `POST /api/v2/projects/{id}/actions` | start/pause/resume/drain/stop；显式动作范围 |
| `GET/POST /api/v2/projects/{id}/tasks` | 业务任务列表与新增 |
| `PATCH /api/v2/tasks/{id}` | 目标、验收、任务级模型覆盖 |
| `POST /api/v2/projects/{id}/queue` | 原子重排待执行任务 |
| `POST /api/v2/tasks/{id}/review` | 通过/要求修改/跳过；绑定 task_revision 与结果 |
| `GET /api/v2/tasks/{id}/runs` | Run 历史、结果与交接引用 |
| `GET/PATCH /api/v2/projects/{id}/schedule` | 项目时间窗口、预览与漏执行策略 |
| `GET /api/v2/execution-contexts/{id}/models` | 有来源、新鲜度和能力的模型目录 |
| `POST /api/v2/execution-contexts/{id}/models/refresh` | 显式重读 Codex 元数据 |
| `GET /api/v2/events?cursor=...` | SSE 或增量事件；保留用户权限过滤 |

所有动作校验 owner/project ACL；context 不暴露凭据；目录沿用已有 allowlist。支持 idempotency key 与 expected_revision。文件内容接口只允许已登记交接/产物引用，不接受任意绝对路径读文件。

建议新增文件：

```text
app/orchestration/models.py          # Project/Task/Run 与状态定义
app/orchestration/store.py           # schema migration、事务、outbox、lease
app/orchestration/policy.py          # 时间资格、重试分类、公平调度
app/orchestration/service.py         # 唯一工作流协调器
app/orchestration/results.py         # JSON/交接/版本校验与验收
app/orchestration/prompts.py         # 任务与交接 prompt 渲染
app/codex_adapter/launch.py          # argv、YOLO、profile、context
app/codex_adapter/catalog.py         # app-server model/list、缓存与降级
app/codex_adapter/events.py          # exec 与 app-server 事件规范化
web/projects.js / web/projects.css   # 项目与任务工作台
```

不要把所有新状态机继续加进已有很大的 `app/server.py`；server 保留路由和权限胶水。

## 13. 迁移与兼容

1. 先备份 `tasks.json`、`platform.db`、`automations.db` 与设置；SQLite 使用 backup API 生成一致快照，不能在运行中只复制主 db 忽略 WAL。
2. 新 schema migration 可重复执行，带版本号与恢复步骤。
3. `workspace_projects` 按目录规范身份生成 project UUID；现有会话保持原 ID 和来源。
4. 旧 Task 默认作为历史执行记录，不凭一个 `succeeded` 自动认定其新业务任务已通过验收。
5. 旧自动计划先保留 legacy 运行路径。提供迁移预览，把 prompt 变为业务任务，把时间变为项目窗口。
6. 同项目三轮接力可能是三个独立事项，也可能是同一目标的接力，不能单靠目录自动合并。迁移页面让用户看清映射；已确认的长期项目才合为单任务。
7. 迁移启用新调度器时先 drain/核对活动旧 Run，按项目切换 controller_owner，再关闭其 legacy 触发。新旧控制器不能同时负责一个项目。
8. 旧 `automations.db` / `tasks.json` 保留历史兼容读取；新项目的 schedule/task/run/advance 意图在同一 SQLite 数据库中，避免跨库事务假设。
9. 首批只开放 simulator，再选择一个真实本机项目试用；稳定后覆盖 local-mac/local-win，最后验证容器/集群映射。
10. 回退时禁用新调度器并确认所属进程停止；回到 legacy 界面，保留新数据只读，不重新播放所有旧时间点。

归档、取消和移除计划均为逻辑操作，不删除项目源码。确需删除文件时遵守用户要求，默认 `trash <path>`；不在迁移中使用破坏性清理。

## 14. 分阶段实施顺序

### P0：权限与执行上下文统一

- 提取受管 Codex argv builder，统一 YOLO；覆盖 new/resume/automation/recovery/local-mac/local-win。
- 修复旧参数和 `--yolo` 别名混用冲突。
- 保存有效执行上下文与可读诊断；不修改用户全局配置。
- 用假 CLI 捕获 argv，证明没有审批/沙箱冲突，没有错误路径被漏掉。

### P1：动态模型目录

- 实现只读 app-server initialize/model/list 分页客户端及 context 缓存。
- 去掉固定 GPT 菜单及固定 effort/service tier 注入。
- 覆盖配置切换、路由、Worker、目录失效、CLI 版本降级。

P0/P1 可先交付，解决当前使用痛点；完成后再实施完整工作流，不需要先重写所有页面。

### P2：项目/业务任务/Run 与结果协议

- 新表、迁移、任务 revision、交接文件、结果校验器。
- 先只做手动启动 + incomplete 续接 + complete 验收，不加复杂定时。
- 用确定性假 CLI 验证两项任务串行推进及旧结果拒绝。

### P3：唯一调度器与三种环境

- continuous/windowed/resilient 的统一资格计算。
- 单目录互斥、outbox、停止确认、进程接管对账、provider 冷却。
- 正常续接、错误重试、额度等待、人工暂停分别计数。

### P4：项目工作台与迁移入口

- 长期目标编辑、队列、新增、排序、验收、交接、模型动态联动。
- 日历改为项目工作窗口；状态与下一动作常驻。
- 保留旧页面历史入口与迁移预览。

### P5：真实场景验收与运行适配扩展

- 本机 fake runner 故障注入通过后，再在用户已授权的真实环境做有限试运行。
- 验证真实 provider 的结构化输出、长工具、真实中断、配额读数与恢复。
- 用同一业务接口扩展 app-server execution adapter、Worker、容器/K8s。

这一顺序以每阶段可用、可回退为目标。第一版不做跨项目 DAG、多智能体调度、自动跨模型切换或复杂费用预测。

## 15. 验收清单

### 状态与完成

- [ ] exit 0 但 `incomplete`：仍续当前任务，下一任务不启动。
- [ ] 有效 `complete` + 验收通过：恰好启动一个后继；重复事件不会重复启动。
- [ ] 自然语言说“完成”、日志含 DONE/429、任务引用旧完成示例：不误判。
- [ ] 缺失、半截、坏格式、旧 run_id/nonce、旧 revision、越界 handoff：不推进。
- [ ] 验收失败：回到修复；人工验收：等待用户。
- [ ] 长期任务阶段完成继续；没有剩余工作进入等待新目标。
- [ ] 目标运行中修改：旧结果不能完成新 revision；下一轮读取新目标。

### 调度与恢复

- [ ] 稳定环境：A 三轮结束未完成，第四轮通过后转 B。
- [ ] 五小时环境：窗口到期收尾，旧进程退出后下窗口继续；额度未知不伪造读数。
- [ ] Retry-After 比计划间隔长：不得提前重试；周额度仍阻塞时不得只看短额度。
- [ ] 故障环境：工作开始后断线，确认停止、等待 60 分钟、仍续同任务。
- [ ] CLI 内部重连期间外层不同时反复重启；长期工具/静默推理不被过早杀死。
- [ ] 401/模型错误进入需要处理，测试失败进入任务修复，分类互不混用。
- [ ] 手动暂停、停止、取消跨服务重启仍生效。
- [ ] outbox 落盘后崩溃、启动后回执前崩溃、结果写入后结算前崩溃均可对账。
- [ ] lease 失联但旧进程未确认停止时不启动并行写入。
- [ ] 共享目录互斥、全局容量、公平调度、provider 冷却正确。
- [ ] 夏令时、跨日窗口、时钟跳变、漏执行、重复点击与多标签并发正确。

### CLI 和模型

- [ ] 首次、续接、自动计划、异常恢复的最终 argv 全部符合 YOLO 策略。
- [ ] macOS Worker 不再暗中改回 workspace-write；OS 错误单独报告。
- [ ] 模型目录与同 context 原生 Codex 一致，分页、hidden、default 与 effort 正确。
- [ ] Claude/Gemini 路由 fixture 不经过 GPT 白名单；选项能力不足时不强加 effort。
- [ ] 切换 CODEX_HOME/profile/路由/用户后不混用缓存，旧运行快照保持不变。
- [ ] discovery 失败不静默回填官方模型；选中模型消失不自动换模型。
- [ ] Windows、远端 Worker 的路径、argv、环境和停止进程树单独验收。

### 界面与性能

- [ ] 编辑、重排、查看历史不被实时刷新打断；版本冲突有清楚反馈。
- [ ] 每种等待状态显示原因、下次动作、时间；不显示猜测进度。
- [ ] 桌面和 320/390px 小屏可使用，键盘可操作，有意义的动态状态可被读屏读取。
- [ ] 开关网页不会停止/重启后台调度；服务停止与电脑休眠的影响显示准确。

后续实施应运行当前项目回归，再运行新增状态机/协议/故障注入测试。模拟通过不能代替实际 provider 与操作系统集成验收。本轮未运行生产回归，因为没有改生产代码。

## 16. 下一会话交接指令

可直接把下面内容交给实施会话：

> 请阅读 `reports/project-orchestration-v2-2026-10-18.md`，按 P0→P4 完成权限统一、动态模型目录、项目/任务/Run、交接完成协议、三种调度策略和交互界面，并完成 P5 中可离线验证的部分；保留已有未提交改动并遵守 AGENTS.md；整个实施阶段禁止调用真实模型、真实推理 API、真实 Codex 编程会话或计费探测，只使用 fake CLI、mock provider、fixture、simulator 和本地确定性进程验证，模型发现与额度接口也用 fixture；不要多开子智能体；完成后交付实现说明、模拟测试结果及独立的 `reports/project-orchestration-v2-test-checklist.md`，测试清单须逐项写明前置条件、操作步骤、预期结果、已验证/待验证状态与失败证据，明确标注需要后续其他 agent 验证的真实 CLI、路由、网络故障、操作系统和长时运行场景，不得将模拟通过表述为真实环境已验收。

建议默认值已经在本文确定，无需就常规实现选择重复询问：两类项目、三种独立环境、每项目一个活动执行、新会话接力、队列默认自动规则验收、故障冷却 60 分钟。用户后续改变偏好时再更新对应默认值。

## 17. 来源与本轮验证边界

### 官方文档

- [S1 · Codex CLI reference：YOLO、exec、debug models](https://developers.openai.com/codex/cli/reference)
- [S2 · App-server：model/list、turn、审批、rate limits](https://developers.openai.com/codex/app-server)
- [S3 · Non-interactive mode：JSONL 事件、结构化输出](https://developers.openai.com/codex/noninteractive)
- [S4 · Advanced configuration：provider、profile、model catalog](https://developers.openai.com/codex/config-advanced)
- [S5 · Configuration reference](https://developers.openai.com/codex/config-reference)

### 官方源码固定快照

- [G1 · app-server ModelCatalog](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/app-server/src/model_catalog.rs)
- [G2 · models-manager manager.rs](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/models-manager/src/manager.rs)
- [G3 · models-manager cache.rs](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/models-manager/src/cache.rs)
- [G4 · ModelProviderInfo](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/model-provider-info/src/lib.rs)
- [G5 · CLI debug models 实现](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/cli/src/main.rs)
- [G6 · model/list 协议类型](https://github.com/openai/codex/blob/ce0323f2f2d3b25e82806cd555237da3db4e1897/codex-rs/app-server-protocol/src/protocol/v2/model.rs)

已完成的技术验证：本机 CLI 版本与帮助、`--yolo` 参数解析、只读 initialize/model/list；检视了当前代码与官方上述来源。没有创建真实 Codex 编程任务，没有验证用户尚未提供的第三方路由，没有跑 iOS，没有更改账号配置或生产数据库。

交互原型已检查 JavaScript 语法、Markdown 内 JSON 示例、稳定环境的未完成续接与完成切换、旧目标结果拒绝、编辑草稿保留，以及人工验收前不推进。内嵌预览的保存按钮采用本地事件，避免 iframe 的表单提交限制；交互状态增加版本，避免迟到的状态回传覆盖新操作。

根据本轮追加反馈，预览片段开头已明确声明 UTF-8，根节点标明中文语言；已在浏览器页面和截图中确认中文正常显示。原型展示与生产功能实现仍分开，真实 CLI 执行、完整故障注入与各操作系统验收按第 15 节留给实施阶段。
