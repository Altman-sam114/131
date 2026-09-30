/* Project history and a server-persisted, per-user prompt library. */
const projectWorkspace = (() => {
  let projects = [], sessions = [], prompts = [], selected = null, selectedTask = null;
  let total = 0, generation = 0, favoriteOnly = false;
  const e = escapeHtml;
  const error = err => showDetail('操作未完成', err.message);
  const $id = id => document.getElementById(id);
  const pathOf = task => task.metadata?.workspace?.project_dir || '';
  async function loadProjects() {
    const version = ++generation;
    const data = await api('/api/projects');
    if (version !== generation) return;
    projects = data.projects;
    if (selected === null || !projects.some(item => item.path === selected)) selected = projects[0]?.path ?? null;
    renderProjects();
    if (selected !== null) await loadSessions(false);
    else { sessions = []; renderHistory(); }
  }
  function renderProjects() {
    const query = $id('project-search').value.toLowerCase();
    $id('project-count').textContent = projects.length;
    $id('project-list').innerHTML = projects.filter(p => `${p.name} ${p.path}`.toLowerCase().includes(query)).map((p, i) => `<button class="project-item ${selected === p.path ? 'selected' : ''}" data-path="${e(p.path)}"><span class="project-symbol color-${i % 4}">▱</span><span><strong>${e(p.name)}</strong><small>${p.total} 个会话${p.running ? ` · ${p.running} 运行中` : ''}</small></span><b>›</b></button>`).join('') || '<div class="workspace-empty"><h3>还没有项目</h3><p>创建一个带工作目录的任务，项目会自动出现在这里。</p></div>';
    $id('project-name').textContent = projects.find(p => p.path === selected)?.name || '会话';
  }
  async function loadSessions(more = false) {
    const version = ++generation, path = selected;
    const data = await api(`/api/project-sessions?project=${encodeURIComponent(path || '')}&offset=${more ? sessions.length : 0}&q=${encodeURIComponent($id('history-search').value)}`);
    if (version !== generation || path !== selected) return;
    sessions = more ? sessions.concat(data.tasks) : data.tasks;
    total = data.total;
    renderHistory();
    const task = sessions.find(t => t.id === selectedTask) || sessions[0];
    if (task) selectTask(task);
    else { selectedTask = null; $id("conversation-detail").innerHTML = '<div class="workspace-empty"><h3>没有匹配的会话</h3><p>调整关键词，搜索此项目的全部历史。</p></div>'; }
  }
  function renderHistory() {
    const query = $id('history-search').value.toLowerCase();
    const filtered = sessions.filter(t => `${t.title} ${t.prompt}`.toLowerCase().includes(query));
    $id('history-list').innerHTML = filtered.map(t => `<button class="history-item ${selectedTask === t.id ? 'selected' : ''}" data-task="${e(t.id)}"><span class="history-meta">${statusBadge(t.status)}<time>${e(new Date(t.updated_at).toLocaleDateString())}</time></span><strong>${e(t.title)}</strong><p>${e(t.prompt.slice(0,140))}</p><small>${e(t.metadata?.model || '默认模型')} · ${e(t.session_id ? '已有会话' : '待创建会话')}</small></button>`).join('') || '<div class="workspace-empty"><h3>暂无匹配会话</h3><p>试试其他关键词，或为这个项目创建任务。</p></div>';
    $id('history-more').hidden = sessions.length >= total;
  }
  function selectTask(task) {
    selectedTask = task.id;
    renderHistory();
    $id('conversation-detail').innerHTML = `<header><span class="eyebrow">SESSION CONTEXT</span><h2>${e(task.title)}</h2><div class="conversation-meta">${statusBadge(task.status)}<span>${e(task.metadata?.model || '默认模型')}</span></div><code title="${e(pathOf(task))}">${e(pathOf(task) || '未指定项目目录')}</code></header><div class="conversation-actions"><button class="primary" data-conversation="terminal">❯_ 查看 CLI</button><button data-conversation="logs">会话记录</button><button data-conversation="reuse">复用为新任务</button></div><div class="prompt-message"><div class="prompt-message-title"><span class="author-avatar">你</span><strong>原始提示词</strong><button data-conversation="copy">复制</button></div><pre>${e(task.prompt)}</pre></div><div class="conversation-bottom"><button data-conversation="save">✦ 存入提示词库</button><span>修改模板不会改变已运行任务</span></div><div class="session-facts"><div><small>创建时间</small><strong>${e(fmtTime(task.created_at))}</strong></div><div><small>最后更新</small><strong>${e(fmtTime(task.updated_at))}</strong></div><div><small>会话 ID</small><code>${e(task.session_id || '尚未产生')}</code></div></div>`;
    $id('conversation-detail').querySelectorAll('[data-conversation]').forEach(button => button.onclick = async () => {
      try {
        const action = button.dataset.conversation;
        if (action === 'terminal') terminalViewer.open(task);
        if (action === 'logs') await showLogs(task);
        if (action === 'copy') { await navigator.clipboard.writeText(task.prompt); button.textContent = '已复制'; }
        if (action === 'reuse') usePrompt({title:task.title,content:task.prompt,project:pathOf(task),model:task.metadata?.model,effort:task.metadata?.reasoning_effort});
        if (action === 'save') editPrompt({title:task.title,content:task.prompt,project:pathOf(task),model:task.metadata?.model});
      } catch (err) { error(err); }
    });
  }
  function usePrompt(prompt) {
    openTaskComposer();
    const form = $id('task-form');
    form.elements.title.value = prompt.title || '';
    form.elements.prompt.value = prompt.content || '';
    form.elements.project_dir.value = prompt.project || '';
    if (prompt.project) form.elements.auto_create_project_dir.checked = false;
    if (prompt.model) {
      const options = Array.from(form.elements.model.options).map(option => option.value);
      form.elements.model.value = options.includes(prompt.model) ? prompt.model : 'custom';
      $id('task-custom-model').value = options.includes(prompt.model) ? '' : prompt.model;
      form.elements.model.dispatchEvent(new Event('change'));
    }
    if (prompt.effort) form.elements.reasoning_effort.value = prompt.effort;
    renderWorkspacePreview();
    form.elements.prompt.focus();
  }
  async function loadPrompts() {
    const user = state.currentUser.name;
    const data = await api('/api/prompts');
    if (state.currentUser.name !== user) return;
    prompts = data.prompts;
    renderPrompts();
  }
  function renderPrompts() {
    const query = $id('prompt-search').value.toLowerCase();
    const filtered = prompts.filter(p => (!favoriteOnly || p.favorite) && `${p.title} ${p.content} ${p.project}`.toLowerCase().includes(query));
    $id('prompt-count').textContent = `${filtered.length} 个提示词`;
    $id('prompt-library').innerHTML = filtered.map((p, i) => `<article class="prompt-card color-${i % 4}"><header><span class="prompt-card-icon">✦</span><button data-prompt="favorite" data-id="${e(p.id)}" aria-label="${p.favorite ? '取消收藏' : '收藏'}">${p.favorite ? '★' : '☆'}</button></header><h3>${e(p.title)}</h3><p>${e(p.content.slice(0, 600))}</p><div class="prompt-tags"><span>${e(p.model || '默认模型')}</span><span>${e(p.project ? p.project.split(/[\\/]/).filter(Boolean).at(-1) : '通用')}</span></div><footer><button class="primary" data-prompt="use" data-id="${e(p.id)}">使用提示词 ↗</button><button data-prompt="edit" data-id="${e(p.id)}">编辑</button><button data-prompt="archive" data-id="${e(p.id)}" title="归档提示词">归档</button></footer></article>`).join('') || '<div class="workspace-empty"><span>✦</span><h3>让好用的指令留下来</h3><p>新建提示词，或从项目历史会话中一键保存。</p><button class="primary" id="prompt-empty-create">＋ 新建提示词</button></div>';
    $id('prompt-empty-create')?.addEventListener('click', () => editPrompt());
  }
  function editPrompt(prompt = {}) {
    const form = $id('prompt-editor-form');
    form.reset();
    for (const key of ['id','title','content','project','model','effort']) form.elements[key].value = prompt[key] || (key === 'effort' ? 'high' : '');
    form.elements.favorite.checked = !!prompt.favorite;
    $id('prompt-editor-title').textContent = prompt.id ? '编辑提示词' : '新建提示词';
    $id('prompt-editor-error').textContent = '';
    $id('prompt-editor').showModal();
  }
  $id('project-list').onclick = event => {
    const button = event.target.closest('[data-path]'); if (!button) return;
    selected = button.dataset.path; selectedTask = null; $id('history-search').value = ''; renderProjects(); loadSessions().catch(error);
  };
  $id('history-list').onclick = event => { const button = event.target.closest('[data-task]'); if (button) selectTask(sessions.find(t => t.id === button.dataset.task)); };
  $id('project-search').oninput = renderProjects;
  let historySearchTimer;
  $id('history-search').oninput = () => {clearTimeout(historySearchTimer);historySearchTimer=setTimeout(()=>loadSessions().catch(error),180);};
  $id('project-refresh').onclick = () => loadProjects().catch(error);
  $id('history-more').onclick = () => loadSessions(true).catch(error);
  $id('prompt-search').oninput = renderPrompts;
  $id('prompt-new').onclick = () => editPrompt();
  $id('prompt-favorites').onclick = event => { favoriteOnly = !favoriteOnly; event.currentTarget.setAttribute('aria-pressed', favoriteOnly); renderPrompts(); };
  $id('prompt-library').onclick = async event => {
    const button = event.target.closest('[data-prompt]'); if (!button) return;
    const prompt = prompts.find(p => p.id === button.dataset.id); if (!prompt) return;
    try {
      if (button.dataset.prompt === 'use') usePrompt(prompt);
      if (button.dataset.prompt === 'edit') editPrompt(prompt);
      if (button.dataset.prompt === 'archive') { await api('/api/prompts/'+prompt.id, {method:'DELETE'}); await loadPrompts(); }
      if (button.dataset.prompt === 'favorite') { await api('/api/prompts/'+prompt.id, {method:'PATCH',body:JSON.stringify({...prompt,favorite:!prompt.favorite})}); await loadPrompts(); }
    } catch (err) { error(err); }
  };
  $id('prompt-editor-form').onsubmit = async event => {
    event.preventDefault(); const form = event.currentTarget, data = Object.fromEntries(new FormData(form)); data.favorite = form.elements.favorite.checked;
    const button = form.querySelector('[type=submit]'); button.disabled = true;
    try { await api('/api/prompts'+(data.id ? '/'+data.id : ''), {method:data.id?'PATCH':'POST',body:JSON.stringify(data)}); $id('prompt-editor').close(); await loadPrompts(); }
    catch (err) { $id('prompt-editor-error').textContent = err.message; }
    finally { button.disabled = false; }
  };
  $id('task-terminal-mode').onchange = event => { $id('command-input').value = event.target.value === 'pty' ? 'codex --no-alt-screen' : (state.config?.default_command || 'codex exec --sandbox danger-full-access --skip-git-repo-check'); };
  document.addEventListener('fleet:view', event => {
    if (event.detail === 'projects') loadProjects().catch(error);
    if (event.detail === 'prompts') loadPrompts().catch(error);
  });
  $id('active-user').addEventListener('change', () => { generation++; projects=[];sessions=[];prompts=[];selected=null;selectedTask=null; $id('conversation-detail').replaceChildren(); renderHistory();renderPrompts(); if ($id('view-projects').classList.contains('active')) loadProjects().catch(error); if ($id('view-prompts').classList.contains('active')) loadPrompts().catch(error); });
  return {loadProjects, loadPrompts};
})();
