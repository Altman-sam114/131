# 验证与回归

后端使用 Python 标准库，无需安装 Python 第三方包。

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 tests/smoke.py
node --check web/app.js
```

`test_regressions.py` 覆盖窗口保留、并发边界、吞吐计数变化、Docker 进展、定时日志写入、快照隔离、设置原子合并和静态目录边界。

`smoke.py` 包含 29 项集成验证：simulator、mock Mac Worker、原生测试进程、会话恢复、Kubernetes fake runner、HTTP API、用户权限、Git 引用、统计与审计。不要求真实 Kubernetes 集群或真实 Codex API。原生测试只执行测试用命令。

## 浏览器验证与截图

先启动隔离预览：

```bash
python3 scripts/preview_console.py
```

在已安装 Playwright 且具备 Chrome 的 Node 环境中运行：

```bash
node tests/ui_smoke.cjs
```

若 Playwright 不在项目依赖目录，使用 `NODE_PATH` 指向已有包目录。无需把它加入应用的生产依赖。测试会拒绝非 simulator、启用了自动恢复或非预览临时工作区的服务。

覆盖六个页面、浅深主题、移动端布局、搜索与异常筛选、日志、停止确认、接口失败后恢复、创建/编辑/启动/删除。截图写入 `reports/ui/`。测试要求预览的六条初始演示任务未被手工修改；需要时重新启动预览。

真实 CLI、容器与集群的长期运行、上游拥塞和控制平面崩溃恢复需要单独的集成环境，未由这些 mock 测试证明。

## 项目与会话工作台

`test_workbench.py` 通过独立 HTTP 服务、模拟器和本机 Python 测试进程验证项目归属、会话分组、并发继续、移动/归档/软删除/恢复、模型与提示词编辑、预约/截止时间、目标恢复和重试上限。429 用例创建临时的假 Codex 可执行文件，检查精确会话 ID、`/goal edit` 和 `/goal resume` 的传递，**不调用真实 Codex API**。

交互验收使用 `python3 scripts/preview_workbench.py`，页面的所有任务都在 simulator 中执行。已通过浏览器检查倒计时自动启动、日历预约/取消、限时停止、待办编辑、模板保存、目标编辑、模型选择、会话管理和 390px 窄屏交互；具体结果见 `reports/workbench-v5-2026-09-19.md`。

## 会话框架

`test_session_framework.py` 增加容量快照协议边界、本机准入并发、取消、事件游标、保留字节上限及事件呈现测试。新会话窗口的浏览器测试同样只运行在隔离预览：

```bash
node --check web/session-console.js
node tests/session_ui.cjs
```

实现与后续适配边界参见 `reports/session-framework-2026-09-19.md`。

## v3 项目工作空间与真实终端

`test_terminal_workspace.py` 使用本机测试子进程验证 POSIX PTY、原始管道输出、字节游标与内存边界，并测试 SQLite 提示词归属和持久化，不调用模型服务。

```bash
CONSOLE_PREVIEW_PORT=18087 python3 scripts/preview_console.py
CONSOLE_TEST_URL=http://127.0.0.1:18087 node tests/workspace_ui.cjs
CONSOLE_TEST_URL=http://127.0.0.1:18087 node tests/ui_smoke.cjs
```

两个浏览器用例应顺序运行，避免同时修改同一份 fixture。新的预览还包含一个实际 PTY 演示进程，仅输出确定性的测试画面。截图及适用边界见 `reports/ui-terminal-workspace-v3.md`。

### Codex App 历史与存储

`python3 -m unittest tests.test_codex_history tests.test_workbench -v`

新增测试使用临时 SQLite/JSONL 验证只读同步、主/子任务过滤、幂等与独立整理层、旧字段兼容、倒序分页、重复事件过滤、文件路径/游标约束、大行与残缺行；HTTP 覆盖管理员权限、索引更新版本、历史与执行队列隔离。存储测试覆盖符号链接、活动项目、Git 跟踪文件保护、目录变化和过期/已消费的清理计划。`trash` 在测试中替换为记录调用的桩，不删除真实项目文件。

## 项目编排 v2（离线保护入口）

```sh
python3 tests/run_offline.py
python3 tests/run_offline.py --smoke
python3 tests/run_offline.py tests.test_orchestration tests.test_orchestration_api
node tests/automation_time.cjs
CONSOLE_PREVIEW_PORT=18089 python3 scripts/preview_orchestration.py
# 在另一终端，Playwright/Chrome 可用时：
CONSOLE_TEST_URL=http://127.0.0.1:18089 node tests/orchestration_ui.cjs
```

`run_offline.py` 在导入应用前限制外部网络和已安装的真实 Codex 可执行文件；模型发现也只用 fake CLI / fixture。预览有独立临时目录，禁止将 UI 测试指向生产服务。每次 UI 测试应从新启动的预览开始。当前功能、原始结果和后续验收步骤见 `reports/project-orchestration-v2-implementation.md`、`reports/project-orchestration-v2-test-checklist.md`。
