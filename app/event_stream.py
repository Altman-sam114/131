"""Read-only presentation adapter; unrecognized CLI output stays raw text."""
import json
import re

ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


def present_event(event: dict) -> dict:
    raw = event.get("message", "")
    kind = {"input": "user", "error": "error", "status": "status"}.get(event.get("type"), "output")
    text = ANSI.sub("", raw)
    labels = {
        'task created': '任务已创建', 'runner started': '执行已开始',
        'conversation organized': '会话信息已更新', 'pending prompt edited': '提示词已更新',
        'simulated task completed': '模拟执行完成', 'codex cli boot': '正在启动 CLI',
        'network probe ok': '连接检查通过', 'stream opened': '输出通道已连接',
        'task running': '正在执行任务', 'status changed to running': '执行已开始',
        'recoverable error retry limit reached': '已达到重试上限，请检查后继续',
        'simulated goal turn completed; scheduling /goal resume': '模拟回合结束，等待继续目标',
    }
    if raw in labels:
        kind, text = 'status', labels[raw]
    if event.get('type') == 'started':
        kind, text = 'status', 'CLI 已启动，正在等待输出'
    elif raw == 'task created':
        kind, text = 'status', '任务已创建'
    elif raw == 'runner started':
        kind, text = 'status', '执行已开始'
    elif 'cli exited with code 0' in raw:
        kind, text = 'status', '本轮执行结束'

    if event.get("level") == "error":
        kind = "error"
    # Codex exec JSONL item events. Unknown versions retain original output.
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            event_type = payload.get('type')
            if event_type in {'thread.started','turn.started','turn.completed'}:
                kind = 'status'
                text = {'thread.started':'CLI 会话已连接', 'turn.started':'正在执行', 'turn.completed':'本轮执行结束'}[event_type]
            elif event_type in {'error','turn.failed'}:
                kind = 'error'
                detail = payload.get('error') or payload.get('message') or 'CLI 执行失败'
                text = detail.get('message', str(detail)) if isinstance(detail,dict) else str(detail)
            item = payload.get("item")
            if isinstance(item, dict):
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    kind, text = "assistant", item["text"]
                elif item.get("type") == "command_execution":
                    kind = "tool"
                    text = str(item.get("command", "")) + "\n" + str(item.get("aggregated_output", ""))
                elif item.get('type') == 'file_change':
                    kind = 'tool'
                    text = '文件修改\n' + '\n'.join(str(change.get('path',''))+' · '+str(change.get('kind','')) for change in item.get('changes',[]))
                elif item.get('type') == 'todo_list':
                    kind = 'assistant'
                    text = '\n'.join(('✓ ' if step.get('completed') else '○ ')+str(step.get('text','')) for step in item.get('items',[]))
                elif item.get("type") == "reasoning" and isinstance(item.get("text"), str):
                    kind, text = "reasoning", item["text"]
    except (ValueError, TypeError):
        pass
    return {**event, "kind": kind, "text": text}
