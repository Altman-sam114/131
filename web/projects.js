/* Project state comes from v2. Dialog drafts are never replaced by polling. */
(() => {
  'use strict';
  const el = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const flow = {projects:[], selected:'', project:null, catalog:null, options:{}, cursor:0, timer:null,
    busy:false, generation:0, projectEdit:null, taskEdit:null, review:null, migration:null, calendarOffset:0,
    renderKey:'', rulesKey:'', rulesDirty:false, rulesProject:'', queueOffset:0, drafts:new Map()};
  const labels = {user_pause:'项目已暂停',user_stop:'已停止',user_interrupt:'已中断',user_drain:'正在收尾',normal_continuation:'等待正常续接',provider_cooldown:'等待路由冷却',workspace_busy:'等待目录空闲',capacity:'等待运行容量',quota_unknown:'额度未知，按计划等待',schedule_paused:'项目窗口已暂停',execution_unknown:'执行状态待确认',acceptance_failed:'等待修复验收失败项',legacy_workspace_busy:'等待旧执行停止',provider_probe:'等待路由恢复探测',draft:'草稿',ready:'待执行',active:'正在工作',verifying:'独立验收中',done:'已完成',blocked:'需要处理',
    waiting_review:'等待你验收',waiting_direction:'等待新目标',paused:'已暂停',canceled:'已取消',skipped:'已跳过',shelved:'已搁置',
    running:'正在推进',enabled:'已启用',idle:'待启动',completed:'全部完成',draining:'正在收尾',stopped:'已停止',
    waiting_retry:'等待故障冷却',waiting_window:'等待工作窗口',waiting_capacity:'等待资源',needs_auth:'需要重新登录',
    needs_configuration:'需要修正配置',unknown:'执行状态待确认',starting:'进程启动中',connected:'会话已连接',working:'正在工作',
    claimed:'已领取',ended:'已结束',failed:'执行失败',interrupted:'已中断',lost:'执行失联',no_progress:'需要调整目标',
    handoff_invalid:'交接协议需要修复',continuous:'稳定持续',windowed:'周期窗口',resilient:'故障重试'};
  const label = value => labels[value] || value || '待启动';
  const terminal = new Set(['done','canceled','skipped','shelved','archived']);
  const activeStates = new Set(['claimed','starting','running','draining','unknown']);
  const time = value => value ? new Date(Number(value)*1000).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false}) : '尚未安排';
  const visible = () => document.body.dataset.page === 'orchestration';
  function feedback(message, error=false) { const node=el(error?'flow-error':'flow-feedback'); node.textContent=message;node.hidden=!message;if(!error&&message)setTimeout(()=>{node.hidden=true;},7000); }
  async function request(path, body, method='POST') {
    const response=await fetch('/api/v2'+path,{method:body===undefined?'GET':method,headers:headers(body===undefined?{}:{'Idempotency-Key':crypto.randomUUID()}),body:body===undefined?undefined:JSON.stringify(body),signal:AbortSignal.timeout(20000)});
    const data=await response.json();if(!response.ok){const err=new Error(data.error||'请求失败');err.status=response.status;err.code=data.code;throw err;}return data;
  }
  async function mutation(fn, message) {
    if(flow.busy)return;flow.busy=true;el('flow-error').hidden=true;
    try { const result=await fn();if(message)feedback(message);await refresh(true);return result; }
    catch(err){feedback((err.status===409?'其他窗口已更新；你的编辑草稿仍保留。\n':'')+err.message,true);await refresh(true);throw err;}
    finally{flow.busy=false;}
  }
  function selectedTasks(){return flow.project?.tasks||[];}
  function movableTasks(){return (flow.project?.movable_task_ids||selectedTasks().filter(t=>t.movable).map(t=>t.id)).map(id=>({id}));}
  function waitText(project) {
    const run=project.active_run;
    const reason=project.wait_reason||project.waiting_reason||project.next_action||project.status;
    const task=(project.tasks||[]).find(t=>t.id===run?.task_id)||(project.tasks||[]).find(t=>!terminal.has(t.status));
    return `${task?.title?task.title+' · ':''}${label(run?.phase||run?.status||reason)}${project.next_at?' · '+time(project.next_at)+' 继续':''}`;
  }
  function renderRail() {
    const query=el('flow-search').value.trim().toLowerCase();
    const items=flow.projects.filter(p=>(p.name+' '+p.canonical_workspace).toLowerCase().includes(query));
    el('flow-project-list').innerHTML=items.map(p=>`<button class="flow-project ${p.id===flow.selected?'selected':''}" data-flow-project="${esc(p.id)}"><strong>${esc(p.name)}</strong><small>${esc(label(p.status))}<span class="flow-tag">${p.mode==='queue'?'队列':'长期'}</span></small><small>${esc(p.wait_reason?label(p.wait_reason):p.next_at?time(p.next_at):'')}</small></button>`).join('')||'<p class="flow-muted">还没有项目</p>';
    const picker=el('flow-mobile-project');picker.innerHTML='<option value="">选择项目</option>'+flow.projects.map(p=>`<option value="${esc(p.id)}">${esc(p.name)} · ${esc(label(p.status))}</option>`).join('');picker.value=flow.selected;
  }
  function taskCard(task,index) {
    const project=flow.project, active=project.active_run?.task_id===task.id;
    const criteria=Array.isArray(task.acceptance)?task.acceptance:[];
    return `<article class="flow-task ${active?'active-task':''}" data-flow-task="${esc(task.id)}" draggable="${!!task.movable}"><div class="flow-task-top"><div><h4>${esc(task.title)}</h4><span class="flow-tag ${['blocked','waiting_review','waiting_direction'].includes(task.status)?'attention':active?'working':''}">${esc(active?label(project.active_run.phase||project.active_run.status):label(task.status))}</span> <span class="flow-meta">v${task.revision} · ${esc({rules:'规则验收',manual:'人工验收',self_report:'自报完成'}[task.review_policy]||task.review_policy)}</span></div><div class="flow-order"><button data-flow-move="${esc(task.id)}" data-direction="-1" aria-label="上移 ${esc(task.title)}" ${!task.movable||movableTasks()[0]?.id===task.id?'disabled':''}>↑</button><button data-flow-move="${esc(task.id)}" data-direction="1" aria-label="下移 ${esc(task.title)}" ${!task.movable||movableTasks().at(-1)?.id===task.id?'disabled':''}>↓</button></div></div><p>${esc(task.objective)}</p><div class="flow-meta">${criteria.map(c=>esc(c.description||c.title||c.id)).join(' · ')}</div>${task.next_action?`<p class="flow-meta">下一步：${esc(task.next_action)}</p>`:''}<div class="flow-task-actions"><button data-flow-edit-task="${esc(task.id)}">${project.mode==='queue'?'编辑任务':'修改目标'}</button><button data-flow-history="${esc(task.id)}">交接与记录</button>${task.status==='waiting_review'?`<button class="primary" data-flow-review="${esc(task.id)}">查看证据并验收</button>`:''}${['blocked','paused','waiting_direction'].includes(task.status)?`<button data-flow-task-action="${esc(task.id)}" data-action="retry">重新执行</button>`:''}${!terminal.has(task.status)?`<button data-flow-task-action="${esc(task.id)}" data-action="skip">跳过</button><button data-flow-task-action="${esc(task.id)}" data-action="cancel">取消</button>`:''}</div></article>`;
  }
  function renderProject(force=false) {
    const project=flow.project;
    if(!project){el('flow-project-content').innerHTML='<div class="flow-empty"><strong>把下一步留给项目。</strong>新建项目，选择工作目录，再添加一个明确的目标。</div>';el('flow-calendar').hidden=true;return;}
    const key=JSON.stringify([project.id,project.revision,project.status,project.wait_reason,project.next_at,project.active_run,(project.tasks||[]).map(t=>[t.id,t.revision,t.status,t.next_action])]);
    if(!force&&key===flow.renderKey)return;
    flow.renderKey=key;
    const opened=[...el('flow-project-content').querySelectorAll('details[open]')].map(n=>n.dataset.key);
    const count=project.task_total??project.tasks?.length??0;
    flow.queueOffset=Math.min(flow.queueOffset,Math.max(0,Math.floor((count-1)/200)*200));
    const tasks=selectedTasks();
    el('flow-project-content').innerHTML=`<header class="flow-head"><div><h3>${esc(project.name)}</h3><div class="flow-meta">${esc(project.canonical_workspace)} · ${project.mode==='queue'?'任务队列':'长期目标'} · 项目 v${project.revision}</div></div><div class="flow-actions"><button id="flow-edit-project">设置</button><button class="primary" data-flow-action="${['paused','stopped','idle','draft','completed'].includes(project.status)?'start':'pause'}">${['paused','stopped','idle','draft','completed'].includes(project.status)?'开始项目':'暂停项目'}</button><button data-flow-action="stop">立即中断</button>${project.mode!=='queue'?'<button data-flow-action="finish_goal">结束长期目标</button>':''}</div></header><div class="flow-next" aria-live="polite">${esc(waitText(project))}</div><div class="flow-head"><strong>${project.mode==='queue'?`任务队列 · ${count} 项`:'当前长期目标'}</strong>${project.mode==='queue'||!selectedTasks().some(t=>!terminal.has(t.status))?'<button id="flow-add-task" class="flow-compact">＋ 添加任务</button>':''}</div><div id="flow-task-list">${tasks.map(taskCard).join('')||'<div class="flow-empty">写下目标与验收标准，项目就有了下一步。</div>'}</div>${count>200?`<div class="flow-actions"><button id="flow-page-prev" ${!flow.queueOffset?'disabled':''}>上一页</button><span class="flow-muted">${flow.queueOffset+1}–${Math.min(flow.queueOffset+200,count)} / ${count}</span><button id="flow-page-next" ${flow.queueOffset+200>=count?'disabled':''}>下一页</button></div>`:''}<p class="flow-muted">项目暂停禁止新的运行，并让当前运行收尾。关闭网页不会停止后台调度；服务与电脑需要持续运行。</p>`;
    opened.forEach(key=>{const item=[...el('flow-project-content').querySelectorAll('details')].find(n=>n.dataset.key===key);if(item)item.open=true;});
    renderCalendar();
  }
  function renderRules(force=false) {
    const p=flow.project;if(!p)return;
    if(flow.rulesDirty&&flow.rulesProject===p.id&&!force)return;
    flow.rulesProject=p.id;
    const key=p.id+':'+p.revision+':'+(p.schedule?.revision||0);
    if(!force&&flow.rulesKey===key)return;
    if(el('flow-rules').contains(document.activeElement)&&!force)return;
    flow.rulesKey=key;
    const policy=p.policy||p.policy_json||{}, ref=p.default_model_ref||{}, schedule=p.schedule||{};
    const mode=policy.mode||policy.environment||'continuous';
    el('flow-rules').innerHTML=`<h3>运行规则</h3><form id="flow-rules-form"><label><span>运行环境</span><select name="mode"><option value="continuous">稳定持续</option><option value="windowed">周期额度 / 工作窗口</option><option value="resilient">故障重试</option></select></label><p id="flow-policy-help" class="flow-policy-help"></p><label><span>模型（来自当前执行上下文）</span><input name="model" id="flow-model" list="flow-model-list" placeholder="留空使用 Codex 配置默认值"></label><div id="flow-catalog-meta" class="flow-meta" role="status">正在读取目录…</div><button type="button" id="flow-refresh-models" class="flow-compact">重新读取 Codex</button><label class="flow-check-label"><input type="checkbox" name="manual"> 明确使用未验证模型 ID</label><label><span>推理强度</span><select name="effort" id="flow-effort"><option value="">使用模型默认值</option></select></label><div class="flow-grid2"><label><span>正常续接间隔（秒）</span><input name="continuation_delay_seconds" type="number" min="0" value="${Number(policy.continuation_delay??10)}"></label><label><span>故障等待（分钟）</span><input name="retry_minutes" type="number" min="5" max="180" value="${Number(policy.failure_cooldown??3600)/60}"></label></div><label><span>最长单轮（分钟，0 为不限）</span><input name="max_run_minutes" type="number" min="0" value="${Number(policy.max_run_seconds||0)/60}"></label><label class="flow-check-label"><input type="checkbox" name="next_window"> 下一窗口才启动下一任务</label><button class="primary">保存运行规则</button></form><fieldset><legend>项目工作时间 · Asia/Taipei</legend><form id="flow-schedule-form"><label><span>计划时区</span><input name="timezone" required value="Asia/Taipei"></label><label><span>重复规则</span><select name="kind"><option value="interval">按间隔</option><option value="once">单次</option><option value="daily">每天</option><option value="weekly">每周</option></select></label><label><span>每周日期（0 周一至 6 周日，逗号分隔）</span><input name="weekdays" placeholder="0,1,2,3,4"></label><label class="flow-check-label"><input type="checkbox" name="enabled"> 启用项目窗口</label><label><span>首次窗口</span><input name="anchor_at" type="datetime-local" required></label><div class="flow-grid2"><label><span>间隔（小时）</span><input name="interval_hours" type="number" min="0.0167" step="any" value="5" required></label><label><span>窗口（分钟）</span><input name="duration_minutes" type="number" min="1" value="60" required></label></div><label><span>漏执行</span><select name="missed_policy"><option value="latest">合并补跑一次</option><option value="skip">跳过已错过的窗口</option></select></label><button class="flow-compact">保存工作窗口</button></form></fieldset><p class="flow-meta">额度未知；计划不会重置或保证账号额度。暂停此窗口仅停止这个时间来源；暂停项目会禁止所有自动启动。</p><details><summary>执行诊断与事件</summary><pre id="flow-diagnostics"></pre></details>`;
    const form=el('flow-rules-form');form.elements.mode.value=mode;form.elements.model.value=typeof ref==='string'?ref:ref.model_id||ref.id||'';form.elements.manual.checked=!!ref.manual;form.elements.next_window.checked=!!policy.next_task_next_window;
    const sf=el('flow-schedule-form'),rule=schedule.rule||schedule.rule_json||schedule;
    sf.elements.timezone.value=schedule.timezone||'Asia/Taipei';sf.elements.kind.value=rule.kind||'interval';sf.elements.weekdays.value=(rule.weekdays||[0,1,2,3,4]).join(',');
    sf.elements.enabled.checked=!!schedule.enabled;
    sf.elements.anchor_at.value=automationTime.dateField(rule.anchor_at||rule.start_at||Date.now()/1000,sf.elements.timezone.value);
    sf.elements.interval_hours.value=Number(rule.interval_seconds||18000)/3600;
    sf.elements.duration_minutes.value=Number(rule.window_duration||3600)/60;
    sf.elements.missed_policy.value=rule.missed_policy||'latest';
    updatePolicyHelp();updateEfforts(ref.effort||'');showCatalog();
    el('flow-diagnostics').textContent=JSON.stringify({active_run:p.active_run,wait_reason:p.wait_reason,next_at:p.next_at,controller_owner:p.controller_owner,timezone:'Asia/Taipei',catalog:flow.catalog?.context},null,2);
  }
  function updatePolicyHelp(){const mode=el('flow-rules-form')?.elements.mode.value;el('flow-policy-help').textContent={continuous:'未完成时继续同一任务；验收通过才推进。连续无新进展会等待调整目标。',windowed:'启动间隔与每次工作时长独立。到期先收尾，确认旧进程退出后才允许下次运行。',resilient:'可恢复故障确认停止后等待；登录与模型配置问题需要处理。CLI 内部重连期间不重复拉起。'}[mode]||'';}
  function updateEfforts(selected='') {
    const select=el('flow-effort');if(!select)return;
    const model=flow.catalog?.models?.find(m=>m.id===el('flow-model').value);
    const efforts=model?.efforts||[];
    select.innerHTML='<option value="">使用模型默认值</option>'+efforts.map(v=>`<option value="${esc(v)}">${esc(v)}</option>`).join('');
    select.disabled=!efforts.length;if(efforts.includes(selected))select.value=selected;
  }
  function showCatalog() {
    const catalog=flow.catalog;if(!catalog)return;
    el('flow-model-list').innerHTML=(catalog.models||[]).map(m=>`<option value="${esc(m.id)}">${esc(m.name)}</option>`).join('');
    const meta=el('flow-catalog-meta');if(meta)meta.textContent=`${catalog.source==='simulator_fixture'?'模拟目录':catalog.available?'来自当前 Codex':'加载失败'} · ${catalog.freshness==='stale'?'上次目录':catalog.freshness==='fresh'?'已更新':'不可用'}${catalog.observed_at?' · '+time(catalog.observed_at):''}${catalog.error?' · '+(catalog.error.message||catalog.error):''}`;
  }
  async function readCatalog(force=false) {
    const gen=flow.generation, project=flow.selected;
    try{const path='/execution-contexts/current/models'+(force?'/refresh':'')+(project?'?project_id='+encodeURIComponent(project):'');const data=await request(path,force?{project_id:project}:undefined);if(gen!==flow.generation||project!==flow.selected)return;flow.catalog=data;showCatalog();updateEfforts(el('flow-effort')?.value||flow.project?.default_model_ref?.effort||'');}
    catch(err){feedback('目录读取失败：'+err.message,true);}
  }
  function localDateTime(epoch){const date=new Date(Number(epoch)*1000+8*3600000);return date.toISOString().slice(0,16);}
  function fromLocalDate(value){return Date.parse(value+':00+08:00')/1000;}
  async function renderCalendar(){
    const p=flow.project, schedule=p?.schedule, node=el('flow-calendar');node.hidden=!schedule?.enabled;if(node.hidden)return;
    const rule=schedule.rule||schedule.rule_json||schedule, anchor=Number(rule.anchor_at||rule.start_at||0),interval=Number(rule.interval_seconds||18000),duration=Number(rule.window_duration||3600);
    const now=new Date(Date.now()+8*3600000),month=new Date(Date.UTC(now.getUTCFullYear(),now.getUTCMonth()+flow.calendarOffset,1));
    const begin=new Date(month);begin.setUTCDate(begin.getUTCDate()-begin.getUTCDay());let html='';
    const generation=flow.generation, projectId=p.id, offset=flow.calendarOffset;
    const after=begin.getTime()/1000-28800;
    let windows=[];
    try{const data=await request('/projects/'+p.id+'/schedule?after='+after+'&before='+(after+42*86400));windows=data.windows||[];}catch(error){feedback(error.message,true);}
    if(generation!==flow.generation||projectId!==flow.selected||offset!==flow.calendarOffset)return;
    for(let i=0;i<42;i++){const day=new Date(begin.getTime()+i*86400000),start=day.getTime()/1000-28800,end=start+86400;let events='';
      for(const window of windows.filter(w=>w.start_at>=start&&w.start_at<end)){const at=window.start_at;events+=`<button class="flow-calendar-event" data-flow-window="${at}" title="查看当前任务">${new Date((at+28800)*1000).toISOString().slice(11,16)} · ${window.deadline_at?Math.round((window.deadline_at-at)/60)+'m':'持续'}</button>`;if(events.length>1600)break;}
      html+=`<div class="flow-calendar-day">${day.getUTCDate()}${events}</div>`;
    }
    node.innerHTML=`<header><strong>项目工作窗口 · ${month.getUTCFullYear()} / ${month.getUTCMonth()+1}</strong><div><button data-flow-month="-1" aria-label="上个月">‹</button><button data-flow-month="1" aria-label="下个月">›</button></div></header><p class="flow-meta">点击窗口查看当前任务；调整右侧首次窗口时间即可移动计划。窗口只引用本项目。</p><div class="flow-calendar-grid">${['日','一','二','三','四','五','六'].map(d=>`<span class="flow-calendar-weekday">${d}</span>`).join('')}${html}</div>`;
  }
  async function refresh(force=false){
    const gen=flow.generation;
    try{
      const data=await request('/projects');if(gen!==flow.generation)return;flow.projects=data.projects||[];
      if(!flow.projects.some(p=>p.id===flow.selected))flow.selected=flow.projects[0]?.id||'';
      renderRail();
      if(flow.selected){const detail=await request('/projects/'+flow.selected+'?offset='+flow.queueOffset+'&limit=200');if(gen!==flow.generation)return;flow.project={...detail.project,tasks:detail.tasks||detail.project.tasks||[]};flow.queueOffset=flow.project.tasks_offset||0;}
      else flow.project=null;
      renderProject(force);renderRules();
      el('flow-service').textContent=`${flow.options.simulator?'SIMULATOR · 模拟执行，不调用模型':'项目控制器已连接'} · ${flow.projects.length} 个项目 · 时间 Asia/Taipei · 关闭网页后后台继续，服务停止或电脑休眠会影响调度`;
    }catch(err){if(gen===flow.generation)feedback(err.message,true);}
  }
  async function poll(){clearTimeout(flow.timer);if(!visible())return;try{const data=await request('/events?cursor='+flow.cursor);flow.cursor=data.cursor??data.next_cursor??flow.cursor;if(data.events?.length)await refresh();}catch(err){feedback('状态连接中断，正在重试：'+err.message,true);}if(visible())flow.timer=setTimeout(poll,1600);}
  async function activate(){clearTimeout(flow.timer);await refresh();request('/options').then(data=>{flow.options=data;if(!flow.catalog)flow.catalog=data.catalog;showCatalog();refresh();}).catch(err=>feedback(err.message,true));readCatalog();poll();}
  async function selectProject(id){if(id===flow.selected)return;flow.generation++;flow.selected=id;flow.queueOffset=0;flow.renderKey='';flow.rulesKey='';flow.rulesDirty=false;await refresh(true);readCatalog();}
  function openProject(edit=false){
    const form=el('flow-project-form');form.reset();flow.projectEdit=edit?{...flow.project}:null;el('flow-project-dialog-title').textContent=edit?'项目设置':'新建项目';
    const p=flow.projectEdit;
    if(p){form.elements.name.value=p.name;form.elements.canonical_workspace.value=p.canonical_workspace;form.elements.canonical_workspace.readOnly=true;form.elements.mode.value=p.mode==='queue'?'queue':'continuous';form.elements.review_policy.value=p.review_policy||'rules';form.elements.session_strategy.value=p.session_strategy||'new';}
    else form.elements.canonical_workspace.readOnly=false;
    form.elements.retained_task_id.innerHTML='<option value="">当前任务</option>'+selectedTasks().filter(t=>!['canceled','skipped','shelved','archived'].includes(t.status)).map(t=>`<option value="${esc(t.id)}">${esc(t.title)}</option>`).join('');el('flow-project-dialog').showModal();
  }
  function openTask(id=''){
    const task=selectedTasks().find(t=>t.id===id),form=el('flow-task-form');form.reset();flow.taskEdit=task?{...task}:null;
    el('flow-task-dialog-title').textContent=task?'修改目标 · 下一版本':'添加任务';
    form.elements.review_policy.value=task?.review_policy||flow.project.review_policy||'rules';
    if(task){form.elements.title.value=task.title;form.elements.objective.value=task.objective;form.elements.criteria.value=(task.acceptance||[]).map(c=>c.description||c.title||c.id).join('\n');form.elements.acceptance_json.value=JSON.stringify(task.acceptance||[],null,2);form.elements.model.value=(task.model_ref||task.overrides)?.model_id||'';form.elements.effort.value=(task.model_ref||task.overrides)?.effort||'';form.elements.finish_on_goal.checked=!!task.finish_on_goal;form.elements.auto_continue_goal.checked=!!task.auto_continue_goal;}
    el('flow-task-dialog').showModal();
  }
  async function historyFor(id){
    el('flow-history-content').textContent='正在读取…';el('flow-history-dialog').showModal();
    try{const data=await request('/tasks/'+id+'/runs');el('flow-history-content').innerHTML=(data.runs||[]).slice(0,100).map(run=>`<article class="flow-history"><strong>${esc(label(run.status))} · 目标 v${run.task_revision}</strong><span>${esc(run.id)} · ${esc(time(run.created_at))}</span><div>${esc(label(run.end_reason))}</div><div>${esc(run.summary||run.result?.summary||'')}</div><button data-flow-artifact-task="${esc(id)}" data-run="${esc(run.id)}" data-ref="handoff">查看交接</button> <button data-flow-artifact-task="${esc(id)}" data-run="${esc(run.id)}" data-ref="receipt">验收回执</button><pre hidden></pre></article>`).join('')||'<p class="flow-muted">尚无运行；进程启动后会记录真实阶段。</p>';}
    catch(err){el('flow-history-content').textContent=err.message;}
  }
  async function reviewFor(id){const task=selectedTasks().find(t=>t.id===id);flow.review={...task};const data=await request('/tasks/'+id+'/runs');const run=(data.runs||[])[0];flow.review.run_id=run?.id;el('flow-review-evidence').textContent=JSON.stringify(run?.receipt||run?.verification||run?.result||{message:'请先查看交接与运行记录'},null,2);el('flow-review-dialog').showModal();}
  async function taskAction(id,action){const t=selectedTasks().find(t=>t.id===id);await mutation(()=>request('/tasks/'+id,{action,expected_revision:t.revision},'PATCH'),'任务状态已保存');}
  async function moveTask(id,direction){const tasks=movableTasks(),from=tasks.findIndex(t=>t.id===id),to=from+direction;if(to<0||to>=tasks.length)return;const ids=tasks.map(t=>t.id);[ids[from],ids[to]]=[ids[to],ids[from]];await mutation(()=>request('/projects/'+flow.selected+'/queue',{task_ids:ids,expected_revision:flow.project.revision}),'队列顺序已保存');}
  document.addEventListener('click',async event=>{
    const button=event.target.closest('button');if(!button)return;
    try{
      if(button.hasAttribute('data-flow-close'))return button.closest('dialog').close();
      if(button.dataset.flowProject)return await selectProject(button.dataset.flowProject);
      if(button.id==='flow-new-project')return openProject();
      if(button.id==='flow-edit-project')return openProject(true);
      if(button.id==='flow-add-task')return openTask();
      if(button.dataset.flowEditTask)return openTask(button.dataset.flowEditTask);
      if(button.dataset.flowHistory)return await historyFor(button.dataset.flowHistory);
      if(button.dataset.flowReview)return await reviewFor(button.dataset.flowReview);
      if(button.dataset.flowTaskAction)return await taskAction(button.dataset.flowTaskAction,button.dataset.action);
      if(button.dataset.flowMove)return await moveTask(button.dataset.flowMove,Number(button.dataset.direction));
      if(button.dataset.flowAction)return await mutation(()=>request('/projects/'+flow.selected+'/actions',{action:button.dataset.flowAction,expected_revision:flow.project.revision}),button.dataset.flowAction==='pause'?'项目已暂停新运行，当前运行正在收尾。':'项目操作已保存');
      if(button.id==='flow-refresh-models')return await readCatalog(true);
      if(button.dataset.flowArtifactTask){const target=button.parentNode.querySelector('pre');const data=await request('/tasks/'+button.dataset.flowArtifactTask+'/artifacts?run_id='+encodeURIComponent(button.dataset.run)+'&ref='+button.dataset.ref);target.textContent=data.content||JSON.stringify(data,null,2);target.hidden=false;return;}
      if(button.dataset.flowMonth){flow.calendarOffset+=Number(button.dataset.flowMonth);renderCalendar();return;}
      if(button.dataset.flowWindow){el('flow-task-list')?.scrollIntoView({behavior:'smooth',block:'center'});return;}
      if(button.id==='flow-page-prev'||button.id==='flow-page-next'){flow.queueOffset+=button.id==='flow-page-prev'?-200:200;await refresh(true);return;}
      if(button.id==='flow-migrate'){flow.migration=await request('/migration/preview');const items=[...(flow.migration.legacy_tasks||[]).map(t=>({id:t.id,title:t.title,objective:t.prompt,source:'task',path:t.metadata?.workspace?.project_dir,status:t.status})),...(flow.migration.automations||[]).map(p=>({id:p.id,title:p.title,objective:p.prompt,source:'automation',path:p.project_dir,status:p.enabled?'计划启用':'计划暂停'}))];flow.migration.items=items;el('flow-migration-content').innerHTML=items.map((item,i)=>`<div class="flow-migration-item"><input type="checkbox" id="flow-migration-${i}" name="items" value="${i}" ${['running','queued','waiting_recovery','pending'].includes(item.status)?'disabled':''}><label for="flow-migration-${i}"><strong>${esc(item.title)}</strong><br>${esc(item.path)} · ${esc(label(item.status))}<br>${esc(item.objective?.slice(0,180))}</label></div>`).join('')||'<p>没有可迁移的旧记录。</p>';el('flow-migration-dialog').showModal();return;}
    }catch(err){feedback(err.message,true);}
  });
  el('flow-project-form').addEventListener('submit',async event=>{event.preventDefault();const form=event.target,edit=flow.projectEdit;const body={name:form.elements.name.value,canonical_workspace:form.elements.canonical_workspace.value,mode:form.elements.mode.value,default_review_policy:form.elements.review_policy.value,session_strategy:form.elements.session_strategy.value,retained_task_id:form.elements.retained_task_id.value};if(edit)body.expected_revision=edit.revision;try{const data=await mutation(()=>request('/projects'+(edit?'/'+edit.id:''),body,edit?'PATCH':'POST'),'项目已保存');flow.selected=data.project.id;flow.rulesKey='';el('flow-project-dialog').close();await refresh(true);readCatalog();}catch{}});
  el('flow-task-form').addEventListener('submit',async event=>{event.preventDefault();const form=event.target,t=flow.taskEdit;try{let acceptance=form.elements.acceptance_json.value.trim()?JSON.parse(form.elements.acceptance_json.value):form.elements.criteria.value.split('\n').filter(s=>s.trim()).map((description,i)=>({id:'criterion-'+(i+1),kind:'manual',description}));const body={title:form.elements.title.value,objective:form.elements.objective.value,acceptance,review_policy:form.elements.review_policy.value,finish_on_goal:form.elements.finish_on_goal.checked,auto_continue_goal:form.elements.auto_continue_goal.checked,apply_after_drain:form.elements.apply_after_drain.checked,insert_after_current:form.elements.insert_after_current.checked,model_ref:form.elements.model.value?{model_id:form.elements.model.value,effort:form.elements.effort.value||null}:null};if(t)body.expected_revision=t.revision;await mutation(()=>request(t?'/tasks/'+t.id:'/projects/'+flow.selected+'/tasks',body,t?'PATCH':'POST'),t?'目标已保存为新版本，下一轮应用。':'任务已加入队列');el('flow-task-dialog').close();}catch(err){feedback(err.message,true);}});
  el('flow-review-form').addEventListener('submit',async event=>{event.preventDefault();const f=event.target,t=flow.review;try{await mutation(()=>request('/tasks/'+t.id+'/review',{decision:f.elements.decision.value,feedback:f.elements.feedback.value,expected_revision:t.revision,task_revision:t.revision,run_id:t.run_id}),'验收结论已保存');el('flow-review-dialog').close();}catch{}});
  el('flow-migration-form').addEventListener('submit',async event=>{event.preventDefault();const indices=[...event.target.querySelectorAll('input:checked')].map(n=>Number(n.value));const items=indices.map(i=>{const item=flow.migration.items[i];return{[item.source==='task'?'legacy_task_id':'automation_id']:item.id,canonical_workspace:item.path,title:item.title,objective:item.objective,mode:'queue'};});try{await mutation(()=>request('/migration/apply',{items}),'已迁入暂停项目，旧历史已保留。');el('flow-migration-dialog').close();}catch{}});
  el('flow-rules').addEventListener('input',()=>{flow.rulesDirty=true;});
  el('flow-rules').addEventListener('change',event=>{flow.rulesDirty=true;if(event.target.name==='mode')updatePolicyHelp();if(event.target.id==='flow-model')updateEfforts(el('flow-effort')?.value||'');});
  el('flow-rules').addEventListener('submit',async event=>{event.preventDefault();const form=event.target,p=flow.project;try{if(form.id==='flow-rules-form'){const model=form.elements.model.value,body={expected_revision:p.revision,policy:{...(p.policy||{}),mode:form.elements.mode.value,continuation_delay:Number(form.elements.continuation_delay_seconds.value),failure_cooldown:Number(form.elements.retry_minutes.value)*60,max_run_seconds:Number(form.elements.max_run_minutes.value)*60,next_task_next_window:form.elements.next_window.checked},default_model_ref:{model_id:model,effort:form.elements.effort.value||null,manual:form.elements.manual.checked}};await mutation(()=>request('/projects/'+p.id,body,'PATCH'),'运行规则已保存，下一轮生效。');}else{const interval=Number(form.elements.interval_hours.value)*3600,duration=Number(form.elements.duration_minutes.value)*60;if(form.elements.kind.value==='interval'&&duration>interval)throw new Error('窗口时长不能超过启动间隔');await mutation(()=>request('/projects/'+p.id+'/schedule',{enabled:form.elements.enabled.checked,timezone:form.elements.timezone.value,expected_revision:p.schedule?.revision,rule:{kind:form.elements.kind.value,weekdays:form.elements.weekdays.value.split(',').filter(Boolean).map(Number),anchor_at:automationTime.timestamp(form.elements.anchor_at.value,form.elements.timezone.value),interval_seconds:interval,window_duration:duration,missed_policy:form.elements.missed_policy.value}},'PATCH'),'项目工作窗口已保存');}flow.rulesDirty=false;flow.rulesKey='';renderRules(true);}catch(err){feedback(err.message,true);}});
  let dragged='';el('flow-project-content').addEventListener('dragstart',event=>{const card=event.target.closest('[data-flow-task]');dragged=card?.dataset.flowTask||'';});el('flow-project-content').addEventListener('dragover',event=>{if(event.target.closest('[data-flow-task]'))event.preventDefault();});el('flow-project-content').addEventListener('drop',async event=>{event.preventDefault();const target=event.target.closest('[data-flow-task]')?.dataset.flowTask;const ids=movableTasks().map(t=>t.id);if(!ids.includes(dragged)||!ids.includes(target)||target===dragged)return;ids.splice(ids.indexOf(dragged),1);ids.splice(ids.indexOf(target),0,dragged);try{await mutation(()=>request('/projects/'+flow.selected+'/queue',{task_ids:ids,expected_revision:flow.project.revision}),'队列顺序已保存');}catch{}dragged='';});
  el('flow-search').addEventListener('input',renderRail);el('flow-mobile-project').addEventListener('change',event=>selectProject(event.target.value));
  document.addEventListener('fleet:view',event=>{if(event.detail==='orchestration')activate();else clearTimeout(flow.timer);});
  el('active-user')?.addEventListener('change',()=>{flow.generation++;clearTimeout(flow.timer);flow.projects=[];flow.project=null;flow.selected='';flow.cursor=0;flow.renderKey='';flow.rulesKey='';document.querySelectorAll('.flow-dialog[open]').forEach(d=>d.close());if(visible())activate();});
  if(visible())activate();
})();
