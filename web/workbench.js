/* One project/conversation workbench; CLI and scheduled execution stay on server. */
const taskWorkbench = (() => {
  const $b = id => document.getElementById(id), e = escapeHtml;
  let projects = [], selected = null, turns = [], selectedPath = '', filter = 'all', tab = 'conversation', scope = 'active', studio = 'prompt';
  let version = 0, cursor = '', timer, busy = false, loading = false, reloadPending = false, policyDirty = false, failures = 0, selecting = false;
  let tuningSave=Promise.resolve(), controlsOpen=true;
  let historyEvents=[], olderCursor='', historyBusy=false, sourceFilter='all', catalogRevision='';
  const treeLimits=new Map(), scrollPositions=new Map();
  const external = t => !!t?.metadata?.external_history;
  let terminal = null, terminalCursor = 0, terminalEpoch = '', folderStates = new Map(), initialized = false;
  const active = t => ['running', 'queued', 'waiting_recovery', 'pending'].includes(t?.status);
  const visible = () => !document.hidden && document.body.dataset.page === 'tasks';
  const draftKey = () => `fleet:draft:${state.currentUser.name}:${selected?.metadata?.conversation_id || selected?.id || selectedPath || 'new'}`;
  const displayTime = v => v ? new Date(v*1000).toLocaleString('zh-CN',{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '未设置';
  const dateInput = v => {if(!v)return '';const d=new Date(v*1000);return new Date(d-d.getTimezoneOffset()*60000).toISOString().slice(0,19);};
  function error(err) {$b('bench-error').textContent=err.message || String(err);}
  function saveDraft() {sessionStorage.setItem(draftKey(),$b('bench-prompt').value);}
  function loadDraft() {$b('bench-prompt').value=sessionStorage.getItem(draftKey()) || '';}
  function allGroups() {return projects.flatMap(p=>p.conversations);}
  async function load() {
    if(!visible())return;
    if(loading){reloadPending=true;return;}
    loading=true;const user=state.currentUser.name, requestedScope=scope;
    try {
      const data=await api('/api/workbench?scope='+scope+'&revision='+encodeURIComponent(initialized?catalogRevision:''));if(user!==state.currentUser.name||requestedScope!==scope){reloadPending=true;return;}
      if(data.unchanged)return;catalogRevision=data.revision||'';
      projects=data.projects;
      if(external(selected)){const refreshed=allGroups().find(g=>g.task.id===selected.id);if(refreshed){selected=refreshed.task;renderHeader();}}
      $b('bench-sync-card').hidden=!data.history_access;
      const sync=data.history||{};$b('bench-sync-info').title=`上次同步：${displayTime(sync.synced_at)}。略过 ${sync.skipped_subagents||0} 个子任务；${sync.remote_projects||0} 个远程项目需在对应主机同步。`; $b('bench-sync-info').textContent=sync.synced_at?`${sync.threads} 会话 · ${sync.projects.length} 项目`:'按需读取本机项目与会话';
      const val=$b('bench-project').value;
      $b('bench-project').innerHTML='<option value="">默认工作目录</option>'+projects.filter(p=>p.path).map(p=>`<option value="${e(p.path)}">▱ ${e(p.name)}</option>`).join('');
      $b('bench-project').value=val || selectedPath;
      if(!initialized){initialized=true;const remembered=sessionStorage.getItem('fleet:selected:'+user);const group=allGroups().find(g=>g.id===remembered);const initial=group || allGroups().sort((a,b)=>b.task.updated_at.localeCompare(a.task.updated_at))[0];if(initial)await select(initial.task);else newConversation(projects[0]?.path || '',false);}
      renderTree();
    } catch(err){error(err);} finally{loading=false;if(reloadPending){reloadPending=false;load();}}
  }
  function renderTree() {
    const query=$b('bench-search').value.toLowerCase();let count=0;
    $b('bench-tree').innerHTML=projects.map(p=>{
      const groups=p.conversations.filter(g=>{
        const t=g.task;const matches=`${p.name} ${p.path} ${g.title} ${t.prompt}`.toLowerCase().includes(query);
        return matches && (sourceFilter==='all'||sourceFilter==='local'&&!external(t)||sourceFilter==='codex'&&external(t)||sourceFilter==='pinned'&&t.metadata?.pinned) && (filter==='all'||filter==='active'&&active(t)||filter==='attention'&&['failed','waiting_recovery'].includes(t.status));
      });count+=groups.length;
      if(!groups.length && (query||filter!=='all'||scope!=='active'||sourceFilter!=='all'))return '';
      const focused=p.conversations.some(g=>g.task.id===selected?.id);
      const closed=query?false:folderStates.has(p.path)?!folderStates.get(p.path):!(focused||p.path===selectedPath||p.running||projects.length<=4),limit=treeLimits.get(p.path)||5;
      return `<section class="bench-project-group"><div class="bench-folder-row"><button data-folder="${e(p.path)}" aria-expanded="${!closed}" title="${e(p.path)}"><span>${closed?'›':'⌄'}</span> ▱ <strong>${e(p.name)}</strong><small>${groups.length}</small></button><button data-new-path="${e(p.path)}" title="在此项目新建会话">＋</button></div><div ${closed?'hidden':''}>${groups.slice(0,limit).map(g=>`<div class="bench-thread-row"><button class="bench-thread ${selected?.id===g.task.id?'selected':''}" data-bench-task="${e(g.task.id)}"><span class="bench-dot ${e(g.task.status)}"></span><span><strong>${g.task.metadata?.pinned?'⌑ ':''}${e(g.title)}</strong><small>${e(external(g.task)?'App 历史':g.task.status==='pending'&&g.task.metadata?.start_at>Date.now()/1000?'已预约':STATUS_LABELS[g.task.status])}${external(g.task)?'':' · '+g.turns+' 轮'}</small></span><time>${new Date(g.task.updated_at).toLocaleDateString('zh-CN',{month:'numeric',day:'numeric'})}</time></button><button class="bench-thread-more" data-organize-task="${e(g.task.id)}" aria-label="管理 ${e(g.title)}">•••</button></div>`).join('')||'<p class="bench-folder-empty">暂无会话，点 ＋ 开始</p>'}${groups.length>limit?`<button class="bench-show-more" data-more-project="${e(p.path)}">更多 ${groups.length-limit} 个</button>`:''}</div></section>`;
    }).join('')||'<div class="bench-folder-empty">没有匹配的会话。添加项目或开始一个新任务。</div>';
    $b('bench-total').textContent=`${count} 会话`;
  }
  function welcome() {
    $b('bench-feed').innerHTML='<div class="bench-welcome"><div class="bench-orbit">✦</div><h2>从想法，到完成。</h2><p>写下任务，选择目标和时间安排。<br>这里是你与 CLI 协作的工作空间。</p><div class="bench-suggestions"><button data-bench-suggest="梳理这个项目的结构，说明入口、运行方式和需要关注的问题。">⌘ 了解项目</button><button data-bench-suggest="检查当前修改，找出潜在问题并提出具体修复建议。">◇ 审查代码</button><button data-bench-suggest="">◎ 设定长期目标</button></div></div>';
  }
  function newConversation(path=selectedPath,activate=true) {
    if(activate&&scope!=='active'){scope='active';document.querySelectorAll('[data-bench-scope]').forEach(x=>x.classList.toggle('selected',x.dataset.benchScope===scope));load();}
    saveDraft();version++;selected=null;turns=[];cursor='';selectedPath=path;policyDirty=false;selecting=false;$b('bench-live').textContent='准备就绪';$b('bench-error').textContent='';$b('view-tasks').classList.remove('show-projects');
    $b('bench-project').value=path;$b('bench-project').disabled=false;$b('bench-model').disabled=false;$b('bench-effort').disabled=false;syncSettingPicker();
    $b('bench-policy').reset();setPolicy({});loadDraft();welcome();renderHeader();renderTree();switchTab('conversation');
    sessionStorage.removeItem('fleet:selected:'+state.currentUser.name);$b('bench-compose-hint').textContent='⌘ / Ctrl + Enter 发送 · 提示词草稿自动保留';$b('bench-prompt').focus();
  }
  function setPolicy(m) {
    $b('bench-goal').value=m.goal||'';$b('bench-auto-goal').checked=selected?!!m.auto_continue_goal:true;$b('bench-auto-restart').checked=m.auto_restart!==false;
    $b('bench-retry-delay').value=m.recover_delay_seconds??30;setSelect('bench-retry-limit',String(m.max_restart_attempts??3));
    const future=Number(m.start_at)>Date.now()/1000;
    $b('bench-policy').elements['bench-timing'].value=future?'at':'now';$b('bench-start-at').value=dateInput(m.start_at);
    $b('bench-stop-at').value=dateInput(m.stop_at);
    const duration=Number(m.run_for_seconds||0), standard=[0,900,1800,3600,7200,14400].includes(duration);
    $b('bench-duration').value=standard?String(duration):'custom';$b('bench-duration-minutes').value=duration/60||60;
    $b('bench-save-policy').hidden=!selected;$b('bench-policy-feedback').textContent='';timingChanged();
  }
  function setSelect(id,value) {const select=$b(id);if(!Array.from(select.options).some(o=>o.value===value))select.add(new Option(value,value));select.value=value;}
  function policy() {
    const timing=selected&&!policyDirty&&!active(selected)?'now':$b('bench-policy').elements['bench-timing'].value;
    let start_at=timing==='at'?new Date($b('bench-start-at').value).getTime()/1000:timing==='delay'?Date.now()/1000+Number($b('bench-delay').value)*60:0;
    if(timing!=='now' && (!Number.isFinite(start_at)||start_at<=Date.now()/1000))throw new Error('请选择未来的启动时间');
    const stop_at=$b('bench-stop-at').value?new Date($b('bench-stop-at').value).getTime()/1000:0;
    if(stop_at && stop_at<=(start_at||Date.now()/1000))throw new Error('最晚停止时间必须晚于开始时间');
    return {goal:$b('bench-goal').value.trim(),auto_continue_goal:$b('bench-auto-goal').checked,auto_restart:$b('bench-auto-restart').checked,recover_delay_seconds:Number($b('bench-retry-delay').value),max_restart_attempts:Number($b('bench-retry-limit').value),start_at,stop_at,run_for_seconds:$b('bench-duration').value==='custom'?Number($b('bench-duration-minutes').value)*60:Number($b('bench-duration').value)};
  }
  function timingChanged(){const timing=$b('bench-policy').elements['bench-timing'].value;$b('bench-delay-wrap').hidden=timing!=='delay';$b('bench-at-wrap').hidden=timing!=='at';$b('bench-duration-wrap').hidden=$b('bench-duration').value!=='custom';renderHeader();}
  async function select(task) {
    if(selected)scrollPositions.set(selected.id,$b('bench-feed').scrollTop);saveDraft();clearTimeout(timer);selecting=true;const request=++version;selected=task;selectedPath=projects.find(p=>p.conversations.some(g=>g.task.id===task.id||g.id===(task.metadata?.conversation_id||task.id)))?.path||task.metadata?.conversation_project||task.metadata?.workspace?.project_dir||'';cursor='';policyDirty=false;
    terminalCursor=0;terminalEpoch='';terminal?.reset();$b('bench-feed').replaceChildren();$b('bench-error').textContent='';
    setPolicy(task.metadata||{});loadDraft();renderHeader();renderTree();
    $b('bench-project').value=selectedPath;$b('bench-project').disabled=true;
    setSelect('bench-model',task.metadata?.model||'gpt-5.6-luna');$b('bench-model').disabled=false;$b('bench-effort').value=task.metadata?.reasoning_effort||'high';$b('bench-effort').disabled=false;syncSettingPicker();
    sessionStorage.setItem('fleet:selected:'+state.currentUser.name,task.metadata?.conversation_id||task.id);
    try {
      if(external(task)){switchTab('conversation');historyEvents=[];olderCursor='';await readHistory(false,request);return;}
      const data=await api(`/api/tasks/${task.id}/conversation`);if(request!==version)return;
      turns=data.turns;
      const prior=turns.filter(t=>t.id!==task.id).slice(-20);
      for(const old of prior){
        const stream=await api(`/api/tasks/${old.id}/stream`);if(request!==version)return;
        appendTurn(old);appendEvents(stream.events,old.id);
      }
      if(turns.length>21){const note=document.createElement('p');note.className='bench-stream-note';note.textContent='当前展示最近 21 轮；完整任务索引见批量管理。';$b('bench-feed').prepend(note);}
      appendTurn(task);await readCurrent(request);$b('bench-feed').scrollTop=$b('bench-feed').scrollHeight;
    }catch(err){if(request===version)error(err);}finally{if(request===version){selecting=false;const pos=scrollPositions.get(task.id);if(pos!==undefined)$b('bench-feed').scrollTop=pos;}}schedule();
  }
  function appendTurn(task) {
    const node=document.createElement('section');node.className='bench-turn';node.dataset.turn=task.id;
    node.innerHTML=`<div class="bench-turn-divider"><span>${e(fmtTime(task.created_at))}</span></div><article class="bench-message user"><div class="bench-author">你 <span>${e(task.title)}</span></div><div class="bench-message-text">${e(task.prompt)}</div></article><div class="bench-turn-events"></div>`;
    $b('bench-feed').append(node);
  }
  function appendEvents(events,id) {
    const box=Array.from($b('bench-feed').querySelectorAll('[data-turn]')).find(n=>n.dataset.turn===id)?.querySelector('.bench-turn-events');if(!box)return;
    for(const event of events){if(event.kind==='user'||box.querySelector(`[data-event="${CSS.escape(event.id)}"]`))continue;
      const node=document.createElement('article');node.dataset.event=event.id;node.className='bench-message '+event.kind;
      const text=event.text||event.message||'';
      if(['tool','reasoning','output'].includes(event.kind)){node.innerHTML=`<details><summary>${event.kind==='tool'?'⌘ 工具活动':event.kind==='reasoning'?'✧ 执行思路':'› CLI 输出'} <span>${e(text.split('\n')[0].slice(0,95))}</span></summary><pre>${e(text)}</pre></details>`;}
      else if(event.kind==='assistant')node.innerHTML=`<div class="bench-author"><span class="bench-agent-avatar">✦</span> Codex</div><div class="bench-message-text bench-markdown">${historyTools.markdown(text)}</div>`;
      else node.innerHTML=`<div class="bench-event-line"><span>${event.kind==='error'?'!':'·'}</span><pre>${e(text)}</pre></div>`;
      box.append(node);
    }
    while(box.children.length>100)box.firstElementChild.remove();
  }
  async function readCurrent(request=version){if(!selected||external(selected))return;const taskId=selected.id;const data=await api(`/api/tasks/${taskId}/stream?cursor=${encodeURIComponent(cursor)}`);if(request!==version)return;
    const feed=$b('bench-feed'),bottom=feed.scrollHeight-feed.scrollTop-feed.clientHeight<100;
    selected=data.task;cursor=data.cursor;appendEvents(data.events,taskId);if(bottom)feed.scrollTop=feed.scrollHeight;
    if(data.gap)$b('bench-live').textContent='已补拉最近记录 · 更早内容已过期';else $b('bench-live').textContent=active(selected)?'● 实时同步':'本轮已结束';
    failures=0;renderHeader();
  }
  function renderHeader(){
    const t=selected,m=t?.metadata||{},running=active(t),future=Number(m.start_at)>Date.now()/1000;
    $b('bench-title').textContent=t?.title||'今天想完成什么？';$b('bench-path').textContent=selectedPath?`▱ ${selectedPath.split(/[\\/]/).filter(Boolean).pop()||selectedPath}`:'新会话 · 默认工作目录';$b('bench-path').title=selectedPath||'';
    $b('bench-status').innerHTML=t?statusBadge(t.status):'<span class="bench-new-label">NEW SESSION</span>';
    $b('bench-stop').hidden=!running;$b('bench-stop').textContent=future?'取消预约':'■ 停止';
    $b('bench-start').hidden=!t||!['pending','waiting_recovery'].includes(t.status);$b('bench-start').textContent=future?'立即启动':'▶ 启动';
    $b('bench-send').disabled=busy||running||!!m.archived||!!m.deleted_at;$b('bench-draft').hidden=!!t;$b('bench-prompt').disabled=busy;
    $b('bench-auto-goal').disabled=busy||!!m.terminal_mode||running&&t.status!=='pending';
    const planned=$b('bench-policy').elements['bench-timing'].value!=='now';
    $b('bench-send').textContent='↑';
    $b('bench-compose-context').textContent=t?running?'任务正在执行 · 可先写好下一步要求':t.session_id&&!/^(local|win|mac|docker|sim)-/.test(t.session_id)?'继续当前 CLI 会话':'继续此任务 · 尚无 CLI 会话，将新建执行':'新会话';
    $b('bench-retries').textContent=`${m.runtime?.error_retry_count??m.runtime?.restart_count??0} 次重连${m.runtime?.continuation_count?' · '+m.runtime.continuation_count+' 轮推进':''}`;
    $b('bench-runtime').innerHTML=t?`<div><span>执行方式</span><strong>${e(state.config?.mode||'CLI')}</strong></div><div><span>CLI 会话</span><code title="${e(t.session_id||'')}">${e(t.session_id||'等待生成')}</code></div><div><span>本轮执行</span><code>${e(t.id.slice(0,12))}</code></div><div><span>运行进展</span><strong>${m.runtime?.last_progress_at?displayTime(m.runtime.last_progress_at):'等待输出'}</strong></div>`:'';
    $b('bench-organize-open').disabled=!t;
    $b('bench-mode-badge').textContent=state.config?.mode==='simulator'?'● 模拟 · 零调用':'● CLI';
    $b('bench-goal-summary').hidden=!m.goal;
    $b('bench-goal-summary').innerHTML=`<span class="bench-goal-symbol">◎</span><div><small>当前目标${m.auto_continue_goal?' · 持续推进':''}</small><p>${e(m.goal||'')}</p></div><button id="bench-goal-edit" type="button">编辑目标 ↗</button>`;
    $b('bench-goal-edit').onclick=()=>openStudio('goal');
    if(state.config?.mode==='simulator'){$b('bench-compose-context').textContent=t?(active(t)?(t.status==='pending'?'等待模拟启动 · 不消耗 token':'模拟运行中 · 不消耗 token'):'继续模拟会话 · 不消耗 token'):'新模拟会话 · 不消耗 token';$b('bench-composer').querySelector('.bench-composer-foot span:last-child').textContent='模拟执行';}
    if(m.archived||m.deleted_at)$b('bench-compose-context').textContent=m.deleted_at?'回收站中的会话 · 恢复后可继续':'已归档 · 恢复后可继续';
    const imported=external(t);
    $b('bench-history-bar').hidden=!imported;$b('bench-history-navigation').hidden=!imported;$b('bench-history-reuse').hidden=!imported;
    $b('bench-composer').hidden=imported;$b('bench-prompt-open').hidden=imported;
    document.querySelector('[data-bench-tab="terminal"]').hidden=imported;
    if(imported){
      $b('bench-goal-summary').hidden=true;$b('bench-status').innerHTML='<span class="history-status">历史记录</span>';
      $b('bench-live').textContent='只读历史 · 按需刷新';
      const h=m.history||{};$b('bench-history-info').textContent=[m.model,h.provider,h.tokens?Number(h.tokens).toLocaleString()+' tokens':'',fmtTime(t.updated_at)].filter(Boolean).join(' · ');
      $b('bench-history-info').title=`会话 ${t.session_id}\n原工作目录 ${h.cwd||''}`;
      $b('bench-history-pin').textContent=m.pinned?'★ 已置顶':'☆ 置顶';
      $b('bench-history-new').textContent=state.config?.mode==='simulator'?'复用到模拟工作区 ↗':'在此项目新建会话 ↗';
    }
    $b('bench-policy').hidden=imported;$b('bench-history-control-note').hidden=!imported;
    if(imported)$b('bench-runtime').innerHTML=`<div><span>模型</span><strong>${e(m.model||'未记录')}</strong></div><div><span>会话 ID</span><code title="${e(t.session_id)}">${e(t.session_id)}</code></div><div><span>更新</span><strong>${e(fmtTime(t.updated_at))}</strong></div>`;
    showControls(controlsOpen);
    countdown();
  }
  function countdown(){const t=selected,m=t?.metadata||{},now=Date.now()/1000;let text='';
    const remaining=seconds=>{const s=Math.max(0,Math.ceil(seconds));return `${Math.floor(s/3600).toString().padStart(2,'0')}:${Math.floor(s%3600/60).toString().padStart(2,'0')}:${(s%60).toString().padStart(2,'0')}`;};
    if(t?.status==='pending'&&m.start_at){text=m.start_at>now?`◷ ${remaining(m.start_at-now)} 后自动开始 · ${displayTime(m.start_at)}`:'◷ 已到预约时间，等待执行资源';}
    const deadlines=[m.stop_at,m.runtime?.deadline_at].filter(Boolean);if(active(t)&&deadlines.length)text+=(text?'　·　':'')+`运行剩余 ${remaining(Math.min(...deadlines)-now)}，到点停止`;
    if(t?.status==='waiting_recovery')text=`↻ 等待自动重连 · ${t.last_http_status||t.last_error_code||'执行中断'} · ${m.runtime?.next_retry_at>now?remaining(m.runtime.next_retry_at-now)+' 后可重试':'等待调度'}${m.goal?' · /goal resume':''}`;
    if(m.runtime?.cancel_reason==='schedule_deadline')text='◷ 已按时间安排停止，自动恢复已退出';
    $b('bench-schedule-banner').hidden=!text;$b('bench-schedule-banner').textContent=text;
  }
  async function send(draft=false){if(busy||external(selected))return;if(!$b('bench-policy').reportValidity())return;const prompt=$b('bench-prompt').value.trim();if(!prompt){$b('bench-prompt').focus();return;}
    busy=true;renderHeader();$b('bench-error').textContent='';
    try {
      const p=policy();if(selected&&policyDirty)await api(`/api/tasks/${selected.id}/control`,{method:'PATCH',body:JSON.stringify(p)});
      let data;
      if(selected){data=await api(`/api/tasks/${selected.id}/continue`,{method:'POST',body:JSON.stringify({prompt,auto_continue_goal:p.auto_continue_goal,model:$b('bench-model').value,reasoning_effort:$b('bench-effort').value,start_at:p.start_at,stop_at:p.stop_at,run_for_seconds:p.run_for_seconds})});}
      else {const path=$b('bench-project').value;data=await api('/api/tasks',{method:'POST',body:JSON.stringify({...p,start_at:draft?0:p.start_at,workbench:true,title:prompt.replace(/^\/goal\s*/, '').split('\n')[0].slice(0,64),prompt,model:$b('bench-model').value,reasoning_effort:$b('bench-effort').value,workspace:{project_dir:path,auto_create:!path},start_immediately:!draft&&!p.start_at,launch_mode:draft?'draft':p.start_at?'scheduled':'now'})});}
      sessionStorage.removeItem(draftKey());$b('bench-prompt').value='';scope='active';document.querySelectorAll('[data-bench-scope]').forEach(x=>x.classList.toggle('selected',x.dataset.benchScope===scope));await select(data.task);await load();return true;
    }catch(err){error(err);return false;}finally{busy=false;renderHeader();}
  }
  async function action(name){if(!selected||busy)return;busy=true;renderHeader();try{await tuningSave;if(name==='start'&&selected.status==='pending'&&policyDirty){await api(`/api/tasks/${selected.id}/control`,{method:'PATCH',body:JSON.stringify(policy())});policyDirty=false;}const config=name==='start'&&selected.status==='pending'?{model:$b('bench-model').value,reasoning_effort:$b('bench-effort').value}:{};const data=await api(`/api/tasks/${selected.id}/${name}`,{method:'POST',body:JSON.stringify(config)});selected=data.task;renderHeader();await load();}catch(err){error(err);}finally{busy=false;renderHeader();}}
  function switchTab(next){tab=next;$b('bench-feed').hidden=next!=='conversation';$b('bench-terminal').hidden=next!=='terminal';document.querySelectorAll('[data-bench-tab]').forEach(b=>b.classList.toggle('selected',b.dataset.benchTab===next));
    if(next==='terminal'&&!terminal){terminal=new Terminal({cols:120,rows:32,disableStdin:true,scrollback:1200,fontSize:11,theme:{background:'#111a16',foreground:'#dbe6df',cursor:'#7fc6a2',selectionBackground:'#7fc6a240'}});terminal.open($b('bench-terminal-screen'));if(terminal.textarea)terminal.textarea.readOnly=true;}
    schedule(0);
  }
  async function readTerminal(request){if(external(selected))return;if(!selected){$b('bench-terminal-notice').textContent='启动任务后，CLI 输出将出现在这里。';return;}
    const data=await api(`/api/tasks/${selected.id}/terminal?cursor=${terminalCursor}&epoch=${encodeURIComponent(terminalEpoch)}`);if(request!==version)return;
    $b('bench-terminal-notice').textContent=data.available?`${data.kind==='pty'||data.kind==='conpty'?'原生终端':'CLI 输出流'} · ${data.closed?'进程已结束':'实时采集'}${data.gap?' · 缓冲已截断':''}`:data.reason||'暂无终端采集';
    if(!data.available)return;if(data.reset||data.gap)terminal.reset();terminalEpoch=data.epoch;terminalCursor=data.cursor;
    if(data.data)await new Promise(resolve=>terminal.write(Uint8Array.from(atob(data.data),c=>c.charCodeAt(0)),resolve));
  }
  function schedule(ms=1000){clearTimeout(timer);if(visible()&&!external(selected))timer=setTimeout(tick,ms);}
  async function tick(){if(!visible())return;if(selecting){schedule();return;}const request=version;try{if(selected&&!external(selected)){await readCurrent(request);if(tab==='terminal')await readTerminal(request);}}catch(err){if(request===version){failures++;$b('bench-live').textContent='连接中断 · 正在自动重连';}}finally{schedule(Math.min(15000,1000*2**failures));}}
  async function browseFolder(path=''){try{const endpoint=state.config.local_task_import_enabled&&state.currentUser.role==='admin'?'/api/local-folders':'/api/workspaces';const data=await api(`${endpoint}?path=${encodeURIComponent(path)}`);const folders=data.entries||data.directories||data.dirs||[];$b('bench-folder-list').innerHTML=(data.parent?`<button type="button" data-browse="${e(data.parent)}">↰ 上一级</button>`:'')+folders.filter(f=>f.is_dir!==false).map(f=>`<button type="button" data-browse="${e(f.path)}">▱ ${e(f.name)}</button>`).join('');if(data.path||data.current)$b('bench-project-path').value=data.path||data.current;}catch(err){$b('bench-project-error').textContent=err.message;}}
  $b('bench-new').onclick=()=>newConversation();$b('bench-search').oninput=renderTree;
  document.querySelectorAll('[data-bench-filter]').forEach(b=>b.onclick=()=>{filter=b.dataset.benchFilter;document.querySelectorAll('[data-bench-filter]').forEach(x=>x.classList.toggle('selected',x===b));renderTree();});
  $b('bench-tree').onclick=async event=>{const more=event.target.closest('[data-more-project]');if(more){const path=more.dataset.moreProject;treeLimits.set(path,(treeLimits.get(path)||5)+30);renderTree();return;}const menu=event.target.closest('[data-organize-task]');if(menu){const group=allGroups().find(g=>g.task.id===menu.dataset.organizeTask);if(group){await select(group.task);openOrganizer();}return;}const t=event.target.closest('[data-bench-task]'),n=event.target.closest('[data-new-path]'),f=event.target.closest('[data-folder]');if(t){const group=allGroups().find(g=>g.task.id===t.dataset.benchTask);if(group)select(group.task);$b('view-tasks').classList.remove('show-projects');}if(n)newConversation(n.dataset.newPath);if(f){folderStates.set(f.dataset.folder,f.getAttribute('aria-expanded')!=='true');renderTree();}};
  $b('bench-feed').onclick=event=>{const b=event.target.closest('[data-bench-suggest]');if(!b)return;if(b.dataset.benchSuggest){$b('bench-prompt').value=b.dataset.benchSuggest;saveDraft();$b('bench-prompt').focus();}else{showControls(true);$b('bench-goal').focus();}};
  $b('bench-project').onchange=()=>{saveDraft();selectedPath=$b('bench-project').value;loadDraft();renderHeader();};
  $b('bench-prompt').oninput=saveDraft;$b('bench-prompt').onkeydown=ev=>{if(ev.key==='Enter'&&!ev.shiftKey&&!ev.isComposing){ev.preventDefault();if(!active(selected))send();}};
  $b('bench-composer').onsubmit=ev=>{ev.preventDefault();send();};$b('bench-draft').onclick=()=>send(true);$b('bench-stop').onclick=()=>action('stop');$b('bench-start').onclick=()=>action('start');
  function markPolicyDirty(){policyDirty=true;$b('bench-policy-feedback').textContent=selected?'有未保存设置，保存后生效':'';timingChanged();}
  $b('bench-auto-goal').oninput=()=>{if($b('bench-auto-goal').checked)$b('bench-auto-restart').checked=true;markPolicyDirty();};
  $b('bench-policy').oninput=ev=>{if(ev.target.id==='bench-auto-restart'&&!ev.target.checked)$b('bench-auto-goal').checked=false;markPolicyDirty();};
  $b('bench-policy').onsubmit=async ev=>{ev.preventDefault();if(!selected)return;try{const data=await api(`/api/tasks/${selected.id}/control`,{method:'PATCH',body:JSON.stringify(policy())});selected=data.task;policyDirty=false;$b('bench-policy-feedback').textContent='已保存 · 目标用于下一轮，恢复设置即时生效';renderHeader();}catch(err){error(err);}};
  document.querySelectorAll('[data-bench-tab]').forEach(b=>b.onclick=()=>switchTab(b.dataset.benchTab));
  function showControls(open){controlsOpen=open;$b('bench-control-panel').hidden=!open;$b('bench-controls-toggle').setAttribute('aria-expanded',String(open));}
  $b('bench-controls-close').onclick=()=>showControls(false);
  $b('bench-controls-toggle').onclick=()=>{showControls(!controlsOpen);if(controlsOpen&&matchMedia('(max-width:980px)').matches)$b('bench-control-panel').scrollIntoView({behavior:'smooth',block:'start'});};
  $b('bench-projects-close').onclick=()=>$b('view-tasks').classList.remove('show-projects');
  $b('bench-mobile-projects').onclick=()=>$b('view-tasks').classList.toggle('show-projects');
  $b('bench-table-toggle').onclick=()=>{$b('bench-legacy-table').hidden=!$b('bench-legacy-table').hidden;$b('bench-legacy-table').open=!$b('bench-legacy-table').hidden;if($b('bench-legacy-table').open)$b('bench-legacy-table').scrollIntoView({behavior:'smooth'});};
  $b('bench-add-project').onclick=()=>{$b('bench-project-dialog').showModal();$b('bench-project-error').textContent='';browseFolder();};
  $b('bench-folder-list').onclick=ev=>{const b=ev.target.closest('[data-browse]');if(b)browseFolder(b.dataset.browse);};
  $b('bench-project-form').onsubmit=async ev=>{ev.preventDefault();try{const data=await api('/api/projects',{method:'POST',body:JSON.stringify({path:$b('bench-project-path').value,create:$b('bench-project-create').checked})});$b('bench-project-dialog').close();await load();newConversation(data.project.path);}catch(err){$b('bench-project-error').textContent=err.message;}};
  function openOrganizer(){if(!selected)return;$b('bench-rename').value=selected.title;
    $b('bench-move-project').innerHTML=projects.filter(p=>p.path).map(p=>`<option value="${e(p.path)}">${e(p.name)}</option>`).join('');$b('bench-move-project').value=selectedPath;
    $b('bench-rename-save').disabled=active(selected);$b('bench-archive').hidden=!!selected.metadata?.archived||!!selected.metadata?.deleted_at;
    $b('bench-archive').textContent=active(selected)?'停止并归档':'归档会话';$b('bench-delete').textContent=active(selected)?'停止并移入回收站':'移入回收站';$b('bench-delete').hidden=!!selected.metadata?.deleted_at;
    $b('bench-restore').hidden=!selected.metadata?.archived&&!selected.metadata?.deleted_at;$b('bench-organize-error').textContent='';$b('bench-organizer').showModal();}
  async function organize(data,method='PATCH') {try{
    if(active(selected))await api(`/api/tasks/${selected.id}/stop`,{method:'POST',body:'{}'});
    if(external(selected))await api(`/api/codex-history/${selected.id}/organize`,{method:'PATCH',body:JSON.stringify(method==='DELETE'?{delete:true}:data)});
    else await api(`/api/tasks/${selected.id}/organize`,{method,body:JSON.stringify(data)});
    if(data.restore){scope='active';document.querySelectorAll('[data-bench-scope]').forEach(x=>x.classList.toggle('selected',x.dataset.benchScope===scope));}
    $b('bench-organizer').close();initialized=false;selected=null;version++;await load();
  }catch(err){$b('bench-organize-error').textContent=err.message;}}
  $b('bench-organize-open').onclick=openOrganizer;
  $b('bench-organize-form').onsubmit=ev=>{ev.preventDefault();const data={title:$b('bench-rename').value};if($b('bench-move-project').value!==selectedPath)data.project=$b('bench-move-project').value;organize(data);};
  $b('bench-archive').onclick=()=>organize({archived:true});$b('bench-delete').onclick=()=>organize({},'DELETE');$b('bench-restore').onclick=()=>organize({restore:true});
  document.querySelectorAll('[data-bench-scope]').forEach(b=>b.onclick=()=>{scope=b.dataset.benchScope;document.querySelectorAll('[data-bench-scope]').forEach(x=>x.classList.toggle('selected',x===b));initialized=false;saveDraft();selected=null;version++;load();});
  async function readHistory(older=false,request=version){
    const task=selected;if(!external(task))return;
    historyBusy=true;$b('bench-error').textContent='';$b('bench-history-older').disabled=true;$b('bench-history-refresh').disabled=true;
    try{
      const page=await api(`/api/codex-history/${task.id}/page?cursor=${encodeURIComponent(older?olderCursor:'')}`);if(request!==version)return;selected=page.task;renderHeader();
      const feed=$b('bench-feed'),height=feed.scrollHeight,top=feed.scrollTop;
      const known=new Set(historyEvents.map(x=>x.id));historyEvents=older?[...page.events.filter(x=>!known.has(x.id)),...historyEvents]:page.events;
      if(historyEvents.length>300)historyEvents=older?historyEvents.slice(0,300):historyEvents.slice(-300);
      olderCursor=page.older_cursor;
      feed.innerHTML=historyEvents.map((event,index)=>{
        const body=event.kind==='user'?`<div class="bench-message-text">${e(event.text)}</div><button class="bench-reuse-message" data-reuse-event="${index}">复用为新任务 ↗</button>`:event.kind==='assistant'?`<div class="bench-markdown">${historyTools.markdown(event.text)}</div>`:`<details><summary>${event.kind==='tool'?'⌘ 工具调用':event.kind==='context'?'◈ 会话环境与指令':'› 工具输出'} <span>${e(event.text.split('\n')[0].slice(0,90))}</span></summary><pre>${e(event.text)}</pre></details>`;
        return `<article class="bench-message ${event.kind}">${['user','assistant'].includes(event.kind)?`<div class="bench-author">${event.kind==='user'?'你':'✦ Codex'}<time>${e(fmtTime(event.timestamp))}</time></div>`:''}${body}${event.truncated?'<small>此条过长，仅展示前 24,000 字符。</small>':''}</article>`;
      }).join('')||'<p class="bench-stream-note">这一页没有可展示的用户/助手消息，可继续加载更早记录。</p>';
      if(page.notice){const note=document.createElement('p');note.className='bench-stream-note';note.textContent=page.notice;feed.prepend(note);}
      feed.scrollTop=older?feed.scrollHeight-height+top:feed.scrollHeight;
      $b('bench-history-count').textContent=`已载入 ${historyEvents.length} 条（最多 300 条） · 源日志 ${historyTools.bytes(page.file_bytes)}`;
      $b('bench-history-older').hidden=!olderCursor;
    }catch(err){if(request===version)error(err);}finally{if(request===version){historyBusy=false;$b('bench-history-older').disabled=false;$b('bench-history-refresh').disabled=false;}}
  }
  $b('bench-source').onchange=()=>{sourceFilter=$b('bench-source').value;renderTree();};
  $b('bench-sync').onclick=async()=>{const user=state.currentUser.name;$b('bench-sync').disabled=true;$b('bench-sync-info').textContent='正在读取本机记录…';try{const result=await api('/api/codex-history/sync',{method:'POST',body:'{}'});if(user!==state.currentUser.name)return;await load();$b('bench-error').textContent=result.warnings.length?result.warnings.join('；'):'';}catch(err){error(err);$b('bench-sync-info').textContent='同步失败，原有索引已保留';}finally{$b('bench-sync').disabled=false;}};
  $b('bench-history-older').onclick=()=>{if(!historyBusy)readHistory(true);};
  $b('bench-history-refresh').onclick=()=>{if(!historyBusy)readHistory();};
  $b('bench-history-bottom').onclick=()=>$b('bench-feed').scrollTo({top:$b('bench-feed').scrollHeight,behavior:'smooth'});
  $b('bench-history-pin').onclick=async()=>{const request=version;try{const data=await api(`/api/codex-history/${selected.id}/organize`,{method:'PATCH',body:JSON.stringify({pinned:!selected.metadata.pinned})});if(request!==version)return;selected=data.task;renderHeader();await load();}catch(err){error(err);}};
  $b('bench-history-export').onclick=()=>{if(!external(selected))return;historyTools.download(selected.title+'.md',`# ${selected.title}\n\n会话：${selected.session_id}\n\n范围：当前已载入 ${historyEvents.length} 条，可能不是完整历史。过长消息按页面显示截断。\n\n`+historyEvents.map(x=>`## ${x.kind==='user'?'用户':x.kind==='assistant'?'Codex':x.kind} · ${x.timestamp}\n\n${x.text}${x.truncated?'\n\n[此条已截断]':''}`).join('\n\n---\n\n'));};
  function draftFromHistory(text=''){const source=selectedPath,simulated=state.config?.mode==='simulator';newConversation(simulated?'':source);$b('bench-prompt').value=text;saveDraft();if(simulated)$b('bench-compose-hint').textContent='来自 Codex 历史 · 将在模拟目录运行，不执行原项目';}
  $b('bench-history-new').onclick=()=>draftFromHistory();
  $b('bench-history-control-new').onclick=()=>draftFromHistory();
  $b('bench-feed').addEventListener('click',event=>{const b=event.target.closest('[data-reuse-event]');if(!b)return;const text=historyEvents[Number(b.dataset.reuseEvent)]?.text||'';draftFromHistory(text);});
  $b('bench-width').onclick=()=>{const wide=$b('bench-feed').classList.toggle('wide');$b('bench-width').textContent=wide?'舒适阅读':'宽屏阅读';localStorage.setItem('fleet:wide',String(wide));};
  if(localStorage.getItem('fleet:wide')==='true'){$b('bench-feed').classList.add('wide');$b('bench-width').textContent='舒适阅读';}
  function openStudio(kind='prompt') {studio=kind;$b('bench-studio-text').value=kind==='goal'?$b('bench-goal').value:(selected?.prompt||$b('bench-prompt').value);
    document.querySelectorAll('[data-studio]').forEach(b=>b.classList.toggle('selected',b.dataset.studio===kind));
    $b('bench-studio-model').textContent=`${$b('bench-model').selectedOptions[0]?.textContent||'默认模型'} · ${$b('bench-effort').selectedOptions[0]?.textContent||'High'}`;
    $b('bench-studio-save').textContent=kind==='goal'?'保存目标':selected?.status==='pending'?'保存提示词':'放入输入框';
    $b('bench-studio-hint').textContent=kind==='goal'?'编辑后的目标会用于下一次 CLI 执行；也可在本轮结束后立即发送 /goal edit。':selected?.status==='pending'?'任务尚未启动，可直接修改本轮提示词。':'保留已执行的提示词记录。编辑后放入输入框，可作为下一轮继续发送。';
    $b('bench-goal-apply').hidden=kind!=='goal'||!selected;$b('bench-goal-apply').disabled=active(selected);$b('bench-studio-error').textContent='';studioCount();if(!$b('bench-prompt-studio').open)$b('bench-prompt-studio').showModal();}
  function studioCount(){$b('bench-studio-count').textContent=$b('bench-studio-text').value.length+' 字';}
  $b('bench-studio-text').oninput=studioCount;$b('bench-prompt-open').onclick=()=>openStudio();
  document.querySelectorAll('[data-studio]').forEach(b=>b.onclick=()=>openStudio(b.dataset.studio));
  $b('bench-studio-copy').onclick=async()=>{try{await navigator.clipboard.writeText($b('bench-studio-text').value);$b('bench-studio-hint').textContent='已复制';}catch(err){$b('bench-studio-error').textContent=err.message;}};
  $b('bench-studio-library').onclick=async()=>{try{const content=$b('bench-studio-text').value.trim();if(!content)throw new Error('请先填写内容');await api('/api/prompts',{method:'POST',body:JSON.stringify({title:selected?.title||'工作台提示词',content,project:selectedPath,model:$b('bench-model').value,effort:$b('bench-effort').value})});$b('bench-studio-hint').textContent='已保存到提示词库';}catch(err){$b('bench-studio-error').textContent=err.message;}};
  async function saveStudio(apply=false){try{const text=$b('bench-studio-text').value.trim();if(!text)throw new Error('请填写内容');
    if(studio==='goal') {if(selected){const data=await api(`/api/tasks/${selected.id}/control`,{method:'PATCH',body:JSON.stringify({goal:text})});selected=data.task;}$b('bench-goal').value=text;renderHeader();
      if(apply){$b('bench-prompt').value='/goal edit '+text;if(!await send())throw new Error($b('bench-error').textContent||'请检查输入后重新发送');}
    }else if(selected?.status==='pending'){const data=await api(`/api/tasks/${selected.id}/prompt`,{method:'PATCH',body:JSON.stringify({prompt:text})});await select(data.task);}
    else{$b('bench-prompt').value=text;saveDraft();$b('bench-prompt').focus();}
    $b('bench-prompt-studio').close();
  }catch(err){$b('bench-studio-error').textContent=err.message;}}
  $b('bench-studio-save').onclick=()=>saveStudio();$b('bench-goal-apply').onclick=()=>saveStudio(true);
  let effortValues=[];
  const effortLabels={low:'Low',medium:'Medium',high:'High',xhigh:'Extra High',max:'Max',ultra:'Ultra'};
  let modelLabels={};
  function syncSettingPicker(){
    const model=$b('bench-model'), effort=$b('bench-effort');
    if(!model||!effort)return;
    const modelName=modelLabels[model.value]||model.value||'Codex 默认模型';
    $b('bench-model-trigger').textContent=modelName+'⌄';
    $b('bench-effort-trigger').textContent=(effortLabels[effort.value]||effort.value||'模型默认值')+'⌄';
    effortValues=['',...(window.CodexCatalog?.efforts(model.value)||[])];
    $b('bench-effort-range').max=Math.max(0,effortValues.length-1);$b('bench-effort-range').disabled=effortValues.length<=1;
    document.querySelector('.bench-effort-scale').textContent=effortValues.filter(Boolean).join(' · ')||'当前模型未声明强度';
    const index=Math.max(0,effortValues.indexOf(effort.value));
    $b('bench-effort-range').value=index;$b('bench-effort-value').textContent=effortLabels[effort.value]||effort.value||'模型默认值';
    document.querySelectorAll('#bench-model-options button').forEach(button=>button.classList.toggle('selected',button.dataset.model===model.value));
  }
  function closeSettingPicker(){const popover=$b('bench-settings-popover');popover.hidden=true;$b('bench-model-trigger').setAttribute('aria-expanded','false');$b('bench-effort-trigger').setAttribute('aria-expanded','false');}
  function toggleSettingPicker(){const popover=$b('bench-settings-popover'),open=popover.hidden;popover.hidden=!open;$b('bench-model-trigger').setAttribute('aria-expanded',String(open));$b('bench-effort-trigger').setAttribute('aria-expanded',String(open));if(open)syncSettingPicker();}
  const modelOptions=$b('bench-model-options');
  const renderCatalogOptions=()=>{modelLabels=Object.fromEntries((window.CodexCatalog?.models||[]).map(m=>[m.model,m.name]));modelOptions.innerHTML='<button type="button" data-model=""><span>使用 Codex 默认模型</span><i>›</i></button>'+Object.entries(modelLabels).map(([value,label])=>`<button type="button" data-model="${e(value)}"><span>${e(label)}</span><i>›</i></button>`).join('');syncSettingPicker();};
  document.addEventListener('codex:catalog',renderCatalogOptions);renderCatalogOptions();
  $b('bench-model-trigger').onclick=toggleSettingPicker;$b('bench-effort-trigger').onclick=toggleSettingPicker;$b('bench-settings-close').onclick=closeSettingPicker;
  modelOptions.addEventListener('click',event=>{const button=event.target.closest('[data-model]');if(!button)return;$b('bench-model').value=button.dataset.model;$b('bench-model').dispatchEvent(new Event('change',{bubbles:true}));syncSettingPicker();});
  $b('bench-effort-range').oninput=()=>{$b('bench-effort').value=effortValues[Number($b('bench-effort-range').value)]||'';$b('bench-effort').dispatchEvent(new Event('change',{bubbles:true}));syncSettingPicker();};
  document.addEventListener('click',event=>{if(!$b('bench-settings-popover').hidden&&!event.target.closest('#bench-settings-popover,#bench-model-trigger,#bench-effort-trigger'))closeSettingPicker();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!$b('bench-settings-popover').hidden){closeSettingPicker();$b('bench-model-trigger').focus();}});
  for(const id of ['bench-model','bench-effort'])$b(id).onchange=()=>{
    if(id==='bench-model')window.CodexCatalog?.tune('bench-model','bench-effort');
    syncSettingPicker();
    if(selected?.status==='pending'){
      const taskId=selected.id, config={model:$b('bench-model').value,reasoning_effort:$b('bench-effort').value};
      tuningSave=tuningSave.then(async()=>{
        try{const data=await api(`/api/tasks/${taskId}/control`,{method:'PATCH',body:JSON.stringify(config)});if(selected?.id===taskId){selected=data.task;$b('bench-compose-hint').textContent='执行配置已保存，将用于本次启动';}}
        catch(err){if(selected?.id===taskId)error(err);}
      });
    }else $b('bench-compose-hint').textContent=selected?'模型与推理强度已选择，将用于下一轮执行':'已选择执行配置';
  };
  document.addEventListener('fleet:view',ev=>{clearTimeout(timer);if(ev.detail==='tasks'){load();schedule(0);}});
  document.addEventListener('fleet:sync',()=>{if(visible())load();});
  document.addEventListener('visibilitychange',()=>{clearTimeout(timer);if(visible()){load();schedule(0);}});
  $b('active-user').addEventListener('change',()=>{version++;selected=null;turns=[];projects=[];cursor='';initialized=false;folderStates.clear();controlsOpen=true;historyEvents=[];olderCursor='';scrollPositions.clear();terminal?.reset();welcome();renderHeader();load();});
  setInterval(()=>{if(visible())countdown();},1000);
  return {load,select,newConversation};
})();
