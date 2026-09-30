/* One observer for the visible session; no CLI input or extra log persistence. */
const sessionConsole = (() => {
  const sessions = new Map();
  let current = null, timer = null, refreshing = false, generation = 0;
  let mode = 'timeline', follow = true, failures = 0;
  const el = id => document.getElementById(id);
  const labels = {user:'你 · 任务指令', assistant:'Codex · 回复', tool:'工具执行', reasoning:'CLI 推理摘要', error:'运行错误', status:'状态变化', output:'CLI 输出'};
  const phases = {pending:0, queued:1, running:2, waiting_recovery:2, succeeded:3, failed:3, canceled:3};
  function activate(id) {
    generation++;
    current = id;
    state.terminalTaskId = id;
    follow = true;
    failures = 0;
    el('terminal-output').replaceChildren();
    delete el('terminal-output').dataset.signature;
    const session = sessions.get(id);
    el('terminal-title').textContent = session.task.title;
    renderTabs();
    render(session);
    schedule(0);
  }
  function renderTabs() {
    el('session-tabs').replaceChildren();
    for (const [id, session] of sessions) {
      const button = document.createElement('button');
      button.textContent = session.task.title;
      button.title = session.task.title;
      button.className = id === current ? 'active' : '';
      button.setAttribute('role', 'tab');
      button.setAttribute('aria-selected', String(id === current));
      button.onclick = () => activate(id);
      el('session-tabs').append(button);
    }
  }
  function open(task) {
    if (!sessions.has(task.id)) {
      if (sessions.size >= 4) sessions.delete(sessions.keys().next().value);
      sessions.set(task.id, {task, events:[], cursor:'', gap:false});
    }
    const dialog = el('terminal-dialog');
    if (!dialog.open) dialog.show();
    activate(task.id);
  }
  function schedule(delay = 1500) {
    clearTimeout(timer);
    if (current && el('terminal-dialog').open && !document.hidden) timer = setTimeout(refresh, delay);
  }
  async function refresh() {
    if (refreshing) { schedule(); return; }
    if (!current || document.hidden || !el('terminal-dialog').open) return;
    const id = current, version = generation, session = sessions.get(id);
    refreshing = true;
    try {
      const data = await api(`/api/tasks/${encodeURIComponent(id)}/stream?cursor=${encodeURIComponent(session.cursor)}`);
      if (version !== generation || id !== current || document.hidden) return;
      session.task = data.task;
      session.idle = data.events.length ? 0 : (session.idle || 0) + 1;
      session.cursor = data.cursor;
      session.gap ||= data.gap;
      const seen = new Set(session.events.map(event => event.id));
      session.events.push(...data.events.filter(event => !seen.has(event.id)));
      if (session.events.length > 80) { session.events = session.events.slice(-80); session.gap = true; }
      failures = 0;
      el('session-connection').textContent = '已连接 · 增量同步';
      render(session);
      const capacity = await api('/api/capacity');
      if (version === generation) {
        el('session-capacity').textContent = `${capacity.active} / ${capacity.maximum} CLI · ${capacity.reason}`;
      }
    } catch (error) {
      if (version === generation) {
        failures++;
        el('session-connection').textContent = `连接中断 · 自动重试：${error.message}`;
      }
    } finally {
      refreshing = false;
      schedule(failures ? Math.min(30000, 1500 * 2 ** failures) : session.idle > 3 ? 5000 : 1500);
    }
  }
  function render(session) {
    const task = session.task;
    el('terminal-status').textContent = STATUS_LABELS[task.status] || task.status;
    el('terminal-status').dataset.status = task.status;
    el('session-goal').textContent = task.prompt;
    el('session-id').textContent = task.session_id || '等待创建会话';
    el('session-runtime').textContent = `${Number(task.metadata?.runtime?.tokens || 0).toLocaleString()} tokens`;
    el('session-last-active').textContent = task.updated_at ? new Date(task.updated_at).toLocaleString() : '暂无活动';
    el('session-error').textContent = task.last_error_message || (task.status === 'waiting_recovery' ? '等待后台恢复条件满足' : '暂无运行错误');
    const latest = session.events.filter(event => !['status'].includes(event.kind)).at(-1);
    el('session-activity').textContent = latest ? latest.text.slice(0, 220) : '等待输出；不根据静默推断任务失败。';
    el('session-gap').textContent = session.gap ? '输出出现保留缺口，已显示可用尾部；完整内容请查看 CLI 原始会话。' : '节省空间模式 · 最近 80 条 / 256 KiB 尾部；不保证完整历史。';
    el('session-steps').replaceChildren();
    ['已创建', '等待启动', '执行中', '已结束'].forEach((label, index) => {
      const step = document.createElement('span');
      step.className = index <= (phases[task.status] ?? 0) ? 'reached' : '';
      step.textContent = `${index + 1}  ${label}`;
      el('session-steps').append(step);
    });
    const output = el('terminal-output');
    output.classList.toggle('raw-mode', mode === 'raw');
    const signature = `${mode}:${session.events.map(event => event.id).join(',')}`;
    if (output.dataset.signature !== signature) {
      const oldTop = output.scrollTop;
      output.dataset.signature = signature;
      if (output.dataset.mode !== mode || !output.querySelector('.session-event')) output.replaceChildren();
      output.dataset.mode = mode;
      const retained = new Set(session.events.map(event => event.id));
      for (const node of output.querySelectorAll('.session-event')) if (!retained.has(node.dataset.id)) node.remove();
      const existing = new Set(Array.from(output.children, node => node.dataset.id));
      if (!session.events.length) output.textContent = '等待 CLI 输出。任务由后台执行，关闭窗口不影响运行。';
      for (const event of session.events) {
        if (existing.has(event.id)) continue;
        const node = document.createElement('article');
        node.className = `session-event kind-${event.kind}`;
        node.dataset.id = event.id;
        const header = document.createElement('div');
        header.className = 'event-heading';
        const time = new Date(event.timestamp).toLocaleTimeString();
        header.textContent = `${labels[event.kind] || 'CLI 输出'}  ·  ${time}`;
        const body = document.createElement('pre');
        body.textContent = mode === 'raw' ? event.message : event.text;
        node.append(header);
        if (mode !== 'raw' && (event.kind === 'tool' || body.textContent.length > 1600)) {
          const details = document.createElement('details');
          const summary = document.createElement('summary');
          summary.textContent = body.textContent.slice(0, 140) || '展开输出';
          details.append(summary, body);
          node.append(details);
        } else node.append(body);
        output.append(node);
      }
      output.scrollTop = follow ? output.scrollHeight : oldTop;
    }
    document.querySelector('#terminal-continue-form button[type="submit"]').disabled = !task.session_id || !['succeeded','failed','canceled'].includes(task.status);
  }
  function close() {
    generation++;
    clearTimeout(timer);
    current = null;
    state.terminalTaskId = null;
  }
  function init() {
    el('session-view').onclick = () => {
      mode = mode === 'raw' ? 'timeline' : 'raw';
      el('session-view').textContent = mode === 'raw' ? '切换对话视图' : '查看原始输出';
      if (current) render(sessions.get(current));
    };
    el('session-live').onclick = () => { follow = true; el('terminal-output').scrollTop = el('terminal-output').scrollHeight; };
    el('terminal-output').addEventListener('scroll', () => {
      const node = el('terminal-output');
      follow = node.scrollHeight - node.scrollTop - node.clientHeight < 50;
      el('session-live').textContent = follow ? '跟随实时 ↓' : '回到实时 ↓';
    });
    el('session-dock').onclick = () => {
      const dialog = el('terminal-dialog');
      dialog.classList.toggle('docked');
      dialog.style.left = ''; dialog.style.top = '';
      el('session-dock').textContent = dialog.classList.contains('docked') ? '浮动窗口' : '停靠展开';
    };
    el('session-forget').onclick = () => {
      sessions.delete(current);
      if (sessions.size) activate(sessions.keys().next().value);
      else el('terminal-dialog').close();
    };
    el('terminal-dialog').addEventListener('close', close);
    document.addEventListener('visibilitychange', () => { clearTimeout(timer); if (!document.hidden) schedule(0); });
    let drag = null;
    el('session-handle').addEventListener('pointerdown', event => {
      if (event.target.closest('button') || el('terminal-dialog').classList.contains('docked')) return;
      const rect = el('terminal-dialog').getBoundingClientRect();
      drag = {x:event.clientX - rect.left, y:event.clientY - rect.top};
      event.currentTarget.setPointerCapture(event.pointerId);
    });
    el('session-handle').addEventListener('pointermove', event => {
      if (!drag) return;
      const dialog = el('terminal-dialog');
      dialog.style.left = `${Math.max(0, Math.min(innerWidth - dialog.offsetWidth, event.clientX - drag.x))}px`;
      dialog.style.top = `${Math.max(0, Math.min(innerHeight - 64, event.clientY - drag.y))}px`;
    });
    el('session-handle').addEventListener('pointerup', () => { drag = null; });
  }
  function reset() {close();sessions.clear();el('terminal-dialog').close();el('terminal-output').replaceChildren();}
  return {open, refresh, init, reset};
})();
sessionConsole.init();
