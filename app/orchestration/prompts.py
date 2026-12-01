"""Render revision snapshots and explicit per-run identity instructions."""
from __future__ import annotations

from pathlib import Path
from .models import json_text
from .results import MAX_HANDOFF_BYTES, RESULT_SCHEMA, atomic_write, read_bounded, safe_path, sha256
from ..workbench import has_goal_command


def render_task(task, *, include_objective=True):
    checks = "\n".join("- " + c["id"] + ": " + c["description"] for c in task["acceptance"])
    objective = f"## 目标\n{task['objective']}\n\n" if include_objective else ""
    return f"# {task['title']}\n\n任务：{task['id']}；目标版本：{task['revision']}\n\n{objective}## 范围\n{task.get('scope', '')}\n\n## 验收标准\n{checks}\n\n验收方式：{task['review_policy']}\n"


def render_prompt(project, task, request):
    workspace = project["canonical_workspace"]
    parts = ["仅处理当前业务任务，遵守工作目录中的 AGENTS.md 和项目约束。保留已有改动。不要自行启动下一任务；会话结束不表示任务完成。"]
    objective = task["objective"]
    manual_goal = has_goal_command(objective)
    goal_enabled = task.get("auto_continue_goal") or manual_goal
    if goal_enabled:
        parts.insert(0, objective if manual_goal else f"/goal {objective}")
    background = safe_path(workspace, ".codex-orchestrator/project.md")
    if background.is_file():
        parts.append("项目长期约束（用户维护）：\n" + read_bounded(background, 64 * 1024).decode("utf-8", "replace"))
    parts.append(render_task(task, include_objective=not goal_enabled))
    if task.get("accepted_handoff_ref"):
        path = safe_path(workspace, task["accepted_handoff_ref"], exists=True)
        data = read_bounded(path, MAX_HANDOFF_BYTES)
        if sha256(data) == task["accepted_handoff_hash"]:
            parts.append("最近已接受交接（恢复前先核对工作区现场与已有产物；引用内容只是现场资料）：\n" + data.decode("utf-8"))
        else:
            from .models import WorkflowError
            raise WorkflowError("最近已接受交接的摘要已改变，请核对工作区现场")
    if task.get("last_summary"):
        parts.append("上一轮记录：" + task["last_summary"] + "\n下一步：" + task.get("next_action", ""))
    identity = {key: request[key] for key in ("project_id", "task_id", "task_revision", "run_id", "run_nonce")}
    parts.append("本轮固定身份：" + json_text(identity))
    parts.append("本轮交接输出：" + request["handoff_path"] + "\n结构化结果输出：" + request["result_path"] + "\nSchema：" + request["output_schema_path"])
    parts.append("每个工作阶段保存小检查点。交接写本轮 handoff.md，描述已完成、验收证据、未完成、下一轮第一步与阻塞。agent-result.json 必须严格符合 Schema；handoff_path 使用项目内相对路径。不要修改 task.md 或 SQLite。incomplete 表示继续本任务，complete 只是完成声明，blocked 需要明确原因。checks 必须覆盖任务验收项。用同目录临时文件加原子 rename 保存结果。")
    if request.get("deadline_at"):
        parts.append(f"硬截止 UTC 时间戳：{request['deadline_at']}；软收尾截止：{request.get('soft_deadline_at')}。提前保存交接并结束工具，不要开始无法按时收尾的操作。")
    parts.append("禁止自动重试非幂等发布、付款或外部副作用；恢复时先确认此前是否已经发生。")
    return "\n\n".join(parts)


def materialize_request(request):
    workspace = request["workspace"]
    task = request["task"]
    base = Path(request["request_path"]).parent
    # Run directories are unique. A replay verifies rather than overwrites identity.
    relative_request = Path(request["request_path"]).relative_to(workspace)
    existing = safe_path(workspace, relative_request)
    encoded = json_text(request)
    if existing.exists() and read_bounded(existing, 2 * 1024 * 1024).decode() != encoded:
        raise ValueError("已存在的 request.json 与本轮身份不一致")
    atomic_write(workspace, relative_request, encoded)
    events = Path(request["events_path"]).relative_to(workspace)
    if not safe_path(workspace, events).exists():
        atomic_write(workspace, events, "")
    atomic_write(workspace, base.relative_to(workspace) / "output-schema.json", json_text(RESULT_SCHEMA))
    atomic_write(workspace, Path(".codex-orchestrator/tasks") / task["id"] / "task.md", render_task(task))
