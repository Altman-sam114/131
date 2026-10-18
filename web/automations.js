/* Scheduling stays on the server. This workspace only edits durable plans. */
const automationPanel = (() => {
  const $ = id => document.getElementById(id), e = escapeHtml;
  const {zone, dayKey, dateField, timestamp, quickTime, initialTime, reschedule, reorderSlots} = automationTime;
  const effortNames = {none:'None', minimal:'Minimal', low:'Low', medium:'Medium', high:'High', xhigh:'Extra High', max:'Max', ultra:'Ultra'};
  const runNames = {claimed:'等待执行', submitted:'已启动', skipped:'已跳过', pending:'待启动', queued:'启动中', running:'运行中', waiting_recovery:'等待恢复', succeeded:'已完成', failed:'失败', canceled:'已停止'};
  let snapshot = {automations:[], runs:[], events:[]}, options = {projects:[],models:[]};
  let anchor = new Date(), selectedDay = dayKey(anchor), calendarMode = 'week';
  let generation = 0, loading = false, queuedLoad = false, refreshTimer, previewTimer, previewVersion = 0;
  let editing = null, editingVersion = null, mutating = false, moving = null, dragId = null, slots = [];
  let folderTarget = null, folderPath = '', folderParent = '', folderVersion = 0;
  const visible = () => document.body.dataset.page === 'automations' && !document.hidden;
  const timeText = (value,tz=zone) => new Date(value*1000).toLocaleTimeString('zh-CN',{timeZone:tz,hour:'2-digit',minute:'2-digit',hour12:false});
  const dateText = (value,tz=zone) => new Date(value*1000).toLocaleString('zh-CN',{timeZone:tz,month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
  const shortPath = path => path.split(/[\\/]/).filter(Boolean).pop() || path;
  const specFor = id => snapshot.automations.find(s=>s.id===id);
  const getDraft = key => {try{return JSON.parse(sessionStorage.getItem(draftKey(key))||'null');}catch{return null;}};
  function draftKey(key) {return `fleet:automation-draft:${state.currentUser.name}:${key}`;}
  function storeDraft(key,value) {try{sessionStorage.setItem(draftKey(key),JSON.stringify(value));}catch{}}
  function clearDraft(key) {try{sessionStorage.removeItem(draftKey(key));}catch{}}
  function error(message) {$('auto-error').textContent=message;$('auto-error').hidden=!message;}
  function feedback(message) {$('auto-feedback').textContent=message;$('auto-feedback').hidden=!message;}
  function rule(spec) {
    if(spec.kind==='once')return '单次任务';
    if(spec.kind==='interval')return `每 ${spec.interval_hours} 小时`;
    if(spec.kind==='daily')return `每天 ${timeText(spec.start_at,spec.timezone)}`;
    return `每周${spec.weekdays.map(d=>'一二三四五六日'[d]).join('、')} · ${timeText(spec.start_at,spec.timezone)}`;
  }
  function badge(status) {return `<span class="auto-badge ${e(status)}">${e(runNames[status]||status)}</span>`;}
  function calendarRange() {
    const first=new Date(anchor.getFullYear(),anchor.getMonth(),calendarMode==='month'?1:anchor.getDate());
    first.setDate(first.getDate()-(first.getDay()+6)%7);
    const end=new Date(first);end.setDate(end.getDate()+(calendarMode==='month'?42:7));
    return {first,end};
  }
  function allEvents() {
    return [...snapshot.events.map(x=>({...x,kind:'planned'})), ...snapshot.runs.map(r=>({automation_id:r.automation_id,at:r.scheduled_at,title:r.title,kind:'record',run:r}))].sort((a,b)=>a.at-b.at);
  }
  function eventsFor(day) {return allEvents().filter(x=>dayKey(new Date(x.at*1000))===day);}
  function switchTab(name) {
    for(const tab of ['schedule','library','history'])$( `auto-${tab}-view`).hidden=tab!==name;
    document.querySelectorAll('[data-auto-tab]').forEach(b=>{b.classList.toggle('selected',b.dataset.autoTab===name);b.setAttribute('aria-pressed',String(b.dataset.autoTab===name));});
  }
  function focusDay(ts) {anchor=new Date(ts*1000);selectedDay=dayKey(anchor);generation++;}
  async function load() {
    if(!visible())return;
    if(loading){queuedLoad=true;return;}
    // Do not replace the focused control or a card during drag / keyboard interaction.
    if(dragId){scheduleRefresh();return;}
    loading=true;const request=generation,{first,end}=calendarRange();$('auto-refresh').disabled=true;
    try {
      const data=await api(`/api/automations?start=${first.getTime()/1000}&end=${end.getTime()/1000}`);
      if(request!==generation)return;
      snapshot=data;error('');render();
    } catch(err) {
      if(request===generation){error(err.message);$('auto-service').textContent='连接失败 · 正在重试';$('auto-service').className='offline';}
    } finally {
      loading=false;$('auto-refresh').disabled=false;
      if(queuedLoad){queuedLoad=false;load();}else scheduleRefresh();
    }
  }
  function scheduleRefresh() {clearTimeout(refreshTimer);if(visible())refreshTimer=setTimeout(load,15000);}
  async function loadOptions() {
    const user=state.currentUser.name,data=await api('/api/automations/options');if(user!==state.currentUser.name)return;
    options=data;
    $('auto-project-options').innerHTML=data.projects.map(p=>`<option value="${e(p.path)}">${e(p.name)}</option>`).join('');
    $('auto-model-options').innerHTML=data.models.map(m=>`<option value="${e(m.id)}">${e(m.name)}</option>`).join('');
  }
  function render() {
    const focused=document.activeElement, focusKey=focused?.closest('#view-automations')&&focused.tagName==='BUTTON'?JSON.stringify(focused.dataset):null;
    const specs=snapshot.automations,enabled=specs.filter(s=>s.enabled&&s.next_at),next=[...enabled].sort((a,b)=>a.next_at-b.next_at)[0];
    const running=snapshot.runs.filter(r=>['running','queued'].includes(r.status)).length;
    $('auto-stats').innerHTML=`<article><span class="auto-stat-symbol" aria-hidden="true">↗</span><div><span>下一次启动</span><strong>${next?e(dateText(next.next_at)):'还没有安排'}</strong><small>${next?e(next.title):'从一个小任务开始'}</small></div>${next?`<button data-auto-reschedule="${e(next.id)}" aria-label="调整下一次启动时间">改期</button>`:''}</article><article><span class="auto-stat-symbol" aria-hidden="true">▦</span><div><span>已启用的计划</span><strong>${enabled.length}<small> / ${specs.length}</small></strong><small>一切按你的节奏</small></div></article><article><span class="auto-stat-symbol" aria-hidden="true">◉</span><div><span>正在执行</span><strong>${running}<small> 个任务</small></strong><small>每次执行都有迹可循</small></div></article>`;
    $('auto-library-count').textContent=specs.length;
    const health=snapshot.scheduler||{},healthy=health.last_tick_at&&health.server_time-health.last_tick_at<30;
    $('auto-service').textContent=health.mode==='simulator'?'模拟环境 · 不消耗额度':healthy?'调度器在线':'调度器等待响应';
    $('auto-service').className=healthy?'online':'';$('auto-zone-label').textContent=zone+' · 日历时区';
    renderCalendar();renderAgenda();renderCards();renderHistory();
    if(focusKey&&focused!==document.activeElement&&document.activeElement===document.body){
      [...$('view-automations').querySelectorAll('button')].find(b=>JSON.stringify(b.dataset)===focusKey)?.focus({preventScroll:true});
    }
  }
  function eventButton(x) {
    const spec=specFor(x.automation_id),draggable=x.kind==='planned'&&spec?.kind==='once';
    const action=x.run?.task_id?`data-auto-task="${e(x.run.task_id)}"`:`data-auto-edit="${e(x.automation_id)}"`;
    return `<button class="auto-calendar-event ${x.kind==='record'?'record':''}" ${action} ${draggable?`draggable="true" data-auto-drag="${e(x.automation_id)}"`:''} title="${e(x.title)} · ${timeText(x.at)}${draggable?' · 可拖动改期':''}"><span class="auto-event-time">${timeText(x.at)}${spec?.kind!=='once'&&x.kind==='planned'?'<i aria-hidden="true">↻</i>':''}</span><strong>${e(x.title)}</strong><small>${e(x.run?runNames[x.run.status]||x.run.status:shortPath(spec?.project_dir||''))}</small></button>`;
  }
  function renderCalendar() {
    const {first,end}=calendarRange(),today=dayKey(new Date()),count=calendarMode==='month'?42:7;
    const last=new Date(end);last.setDate(last.getDate()-1);
    $('auto-month-label').textContent=calendarMode==='month'?`${anchor.getFullYear()} 年 ${anchor.getMonth()+1} 月`:`${first.getMonth()+1} 月 ${first.getDate()} 日 — ${last.getMonth()+1} 月 ${last.getDate()} 日`;
    $('auto-calendar').className='auto-calendar '+calendarMode;
    const byDay=new Map();for(const event of allEvents()){const key=dayKey(new Date(event.at*1000));if(!byDay.has(key))byDay.set(key,[]);byDay.get(key).push(event);}
    let html=calendarMode==='list'?'':Array.from('一二三四五六日',(d,i)=>`<div class="auto-weekday ${i>4?'weekend':''}">周${d}</div>`).join('');
    for(let i=0;i<count;i++) {
      const day=new Date(first);day.setDate(day.getDate()+i);
      const key=dayKey(day),events=byDay.get(key)||[],limit=calendarMode==='month'?2:calendarMode==='week'?5:100;
      html+=`<div class="auto-day ${day.getMonth()!==anchor.getMonth()?'outside':''} ${key===today?'today':''} ${key===selectedDay?'selected':''}" data-auto-drop="${key}"><div class="auto-day-top"><button class="auto-day-number" data-auto-day="${key}" aria-pressed="${key===selectedDay}" aria-label="${key}，${events.length} 项安排">${calendarMode==='list'?`<small>周${'日一二三四五六'[day.getDay()]}</small>`:''}${day.getDate()}${key===today?'<em>今天</em>':''}</button><button class="auto-day-add" data-auto-create-day="${key}" aria-label="在 ${key} 添加任务">＋</button></div><div class="auto-day-events">${events.slice(0,limit).map(eventButton).join('')}${events.length>limit?`<button class="auto-more-events" data-auto-day="${key}">还有 ${events.length-limit} 项 →</button>`:''}${!events.length&&calendarMode==='list'?'<span class="auto-unscheduled">暂无安排</span>':''}</div>${events.length?`<button class="auto-mobile-dot" data-auto-day="${key}" aria-label="查看 ${key} 的 ${events.length} 项安排">${events.length} 项</button>`:''}</div>`;
    }
    $('auto-calendar').innerHTML=html;
  }
  function renderAgenda() {
    const day=new Date(selectedDay+'T12:00:00');$('auto-day-label').textContent=day.toLocaleDateString('zh-CN',{month:'long',day:'numeric',weekday:'short'});
    const events=eventsFor(selectedDay);
    $('auto-agenda').innerHTML=events.length?`<p class="auto-agenda-count">${events.length} 项安排 · 按时间排序</p>`+events.map(x=>{
      const spec=specFor(x.automation_id);
      return `<article class="auto-agenda-item"><time>${timeText(x.at)}</time><div><button ${x.run?.task_id?`data-auto-task="${e(x.run.task_id)}"`:`data-auto-edit="${e(x.automation_id)}"`}>${e(x.title)}</button><p>${e(spec?shortPath(spec.project_dir):'执行记录')}</p>${x.run?badge(x.run.status):'<span class="auto-badge planned">计划启动</span>'}${spec&&x.kind==='planned'?`<button class="auto-inline-action" data-auto-reschedule="${e(spec.id)}">改期</button>`:''}${x.run?.message?`<small>${e(x.run.message)}</small>`:''}</div></article>`;
    }).join(''):`<div class="auto-empty-day"><div class="auto-empty-art" aria-hidden="true">＋</div><h4>这一天，留给新的可能</h4><p>选好时间，写下目标。<br>到点后自动开始。</p><button data-auto-create-day="${selectedDay}">安排一个任务</button></div>`;
    $('auto-agenda').insertAdjacentHTML('beforeend','<div class="auto-agenda-tip"><strong>灵活安排，不用从头填写</strong><p>点击「改期」单独调整时间。重复计划的改期会更新后续规则。</p></div>');
  }
  function renderCards() {
    const q=$('auto-search').value.trim().toLowerCase(),filter=$('auto-filter').value,sort=$('auto-sort').value;
    const specs=snapshot.automations.filter(s=>(`${s.title} ${s.prompt} ${s.project_dir}`.toLowerCase().includes(q))&&(filter==='all'||filter==='enabled'&&s.enabled&&s.next_at||filter==='paused'&&!s.enabled||filter==='done'&&s.enabled&&!s.next_at));
    specs.sort((a,b)=>sort==='title'?a.title.localeCompare(b.title,'zh-CN'):sort==='created'?b.created_at-a.created_at:((a.enabled&&a.next_at)||Infinity)-((b.enabled&&b.next_at)||Infinity)||b.created_at-a.created_at);
    $('auto-cards').innerHTML=specs.length?specs.map(s=>{
      const status=!s.enabled?'已暂停':s.next_at?'已启用':'已结束';
      return `<article class="auto-card ${s.enabled?'':'paused'}"><header><span class="auto-card-icon" aria-hidden="true">${s.kind==='once'?'◷':'↻'}</span><div><button class="auto-card-title" data-auto-edit="${e(s.id)}">${e(s.title)}</button><span>${e(rule(s))}</span></div><button class="auto-toggle ${s.enabled?'on':''}" data-auto-toggle="${e(s.id)}" role="switch" aria-checked="${s.enabled}" aria-label="${s.enabled?'暂停':'启用'} ${e(s.title)}"><i></i></button></header><p class="auto-card-prompt">${e(s.prompt)}</p><div class="auto-card-tags"><span title="${e(s.project_dir)}">${e(shortPath(s.project_dir))}</span><span>${e(s.model)}</span><span>${e(effortNames[s.reasoning_effort]||s.reasoning_effort)}</span></div><div class="auto-card-next"><span>${status}</span><strong>${s.enabled&&s.next_at?e(dateText(s.next_at)):'—'}</strong></div><footer><button data-auto-reschedule="${e(s.id)}">改期</button><button data-auto-edit="${e(s.id)}">编辑</button><button data-auto-copy="${e(s.id)}">复制</button><details class="auto-card-more"><summary aria-label="${e(s.title)} 的更多操作">•••</summary><div><button data-auto-run="${e(s.id)}">立即运行</button><button data-auto-archive="${e(s.id)}">归档计划</button></div></details></footer></article>`;
    }).join(''):`<div class="auto-empty-library"><span aria-hidden="true">▦</span><h3>${snapshot.automations.length?'没有找到匹配的计划':'让下一步，准时发生。'}</h3><p>${snapshot.automations.length?'试试其他关键词，或清除筛选条件。':'从一次安排开始，也可以批量规划一整天。'}</p>${snapshot.automations.length?'<button id="auto-clear-filter">清除筛选</button>':'<button class="primary" data-auto-create>＋ 新建任务</button>'}</div>`;
  }
  function renderHistory() {
    $('auto-history').innerHTML=snapshot.runs.length?`<div class="auto-history-scroll"><table><thead><tr><th>任务</th><th>计划时间</th><th>状态</th><th>触发方式 / 详情</th><th></th></tr></thead><tbody>${snapshot.runs.map(r=>`<tr><td><strong>${e(r.title)}</strong>${r.session_id?`<small>会话 ${e(r.session_id.slice(0,12))}…</small>`:''}</td><td>${e(dateText(r.scheduled_at))}</td><td>${badge(r.status)}</td><td>${r.trigger==='manual'?'手动运行':'定时触发'}${r.message?`<small>${e(r.message)}</small>`:''}</td><td>${r.task_id?`<button data-auto-task="${e(r.task_id)}">查看会话 ↗</button>`:'—'}</td></tr>`).join('')}</tbody></table></div>`:'<div class="auto-empty-library"><span aria-hidden="true">↗</span><h3>每一次执行，都有回音</h3><p>任务启动后，在这里查看状态、结果和完整会话。</p></div>';
  }

  const quickButtons = target => `<div class="auto-quick-times" role="group" aria-label="快捷选择启动时间">${[['hour','一小时后'],['tonight','下个 22:00'],['tomorrow','明早 09:00']].map(([v,n])=>`<button type="button" data-auto-quick="${v}" data-target="${target}">${n}</button>`).join('')}</div>`;
  document.body.insertAdjacentHTML('beforeend', `
    <datalist id="auto-project-options"></datalist><datalist id="auto-model-options"></datalist>
    <datalist id="auto-timezones"><option value="${e(zone)}"><option value="Asia/Taipei"><option value="Asia/Shanghai"><option value="UTC"><option value="America/Los_Angeles"></datalist>
    <dialog id="auto-editor" class="auto-dialog" aria-labelledby="auto-editor-title"><form id="auto-form">
      <header class="auto-dialog-header"><div><span class="eyebrow">A LITTLE PLANNING GOES A LONG WAY</span><h2 id="auto-editor-title">安排一个新任务</h2><p>写下目标，选好时间。无需守在屏幕前。</p></div><button type="button" data-auto-close="auto-editor" aria-label="关闭编辑器">×</button></header>
      <div class="auto-editor-layout"><div class="auto-editor-main">
        <div class="auto-form-section-title"><span>01</span><h3>要做什么</h3></div>
        <label>任务提示词<textarea id="auto-prompt" rows="5" required maxlength="50000" autofocus placeholder="例如：检查登录流程，修复发现的问题，并补上回归测试。完成后给我一份变更说明。"></textarea></label>
        <label>任务名称 <span class="auto-optional">可选，留空从提示词生成</span><input id="auto-title" maxlength="120" placeholder="给这项任务起个名字"></label>
        <label>项目文件夹<div class="auto-input-action"><input id="auto-project" list="auto-project-options" required placeholder="选择项目，或粘贴绝对路径"><button type="button" data-auto-folder="auto-project">浏览</button></div></label>
        <div class="auto-form-grid"><label>模型<input id="auto-model" list="auto-model-options" required placeholder="模型 ID"></label><label>思考强度<select id="auto-effort"></select></label></div>
        <details class="auto-advanced" id="auto-execution-options"><summary>执行选项 <span>会话、时长与并发保护</span></summary><p class="auto-help">候选模型来自本机缓存，实际可用性由账号决定。</p><div class="auto-form-grid"><label>每轮会话<select id="auto-session-mode"><option value="new">每次新开会话</option><option value="continue">延续此计划上一轮会话</option></select></label><label>最长运行<select id="auto-duration"><option value="0">不限时</option><option value="1200">20 分钟</option><option value="1800">30 分钟</option><option value="3600">1 小时</option><option value="14400">4 小时</option><option value="custom">自定义分钟</option></select></label></div><label id="auto-duration-custom-wrap" hidden>最多运行分钟<input id="auto-duration-custom" type="number" min="1" max="10080" value="20"></label><label class="auto-check"><input id="auto-overlap" type="checkbox" checked><span>保护同一项目，避免并行修改<small>同项目仍在运行时，跳过本轮</small></span></label></details>
      </div><aside class="auto-editor-schedule">
        <div class="auto-form-section-title"><span>02</span><h3>什么时候开始</h3></div>
        ${quickButtons('auto-start')}<label>启动时间<input id="auto-start" type="datetime-local" required></label>
        <span class="auto-field-title">重复规则</span><div class="auto-rule-picker" role="group" aria-label="重复规则"><button type="button" data-auto-kind="once">单次</button><button type="button" data-auto-kind="interval">间隔</button><button type="button" data-auto-kind="daily">每天</button><button type="button" data-auto-kind="weekly">每周</button></div><input id="auto-kind" type="hidden" value="once">
        <label id="auto-interval-wrap" hidden>每隔多少小时<div class="auto-input-action"><input id="auto-interval" type="number" min="0.016667" max="8760" step="any" value="5"><button type="button" id="auto-five-hours">5h</button></div></label>
        <fieldset id="auto-weekdays" hidden><legend>执行日期 <button type="button" id="auto-workdays">工作日</button></legend>${Array.from('一二三四五六日',(d,i)=>`<label><input type="checkbox" value="${i}" ${i<5?'checked':''}><span>${d}</span></label>`).join('')}</fieldset>
        <div class="auto-preview"><strong>接下来的启动时间</strong><ol id="auto-preview-list" aria-live="polite"></ol></div>
        <details class="auto-advanced" id="auto-timing-options"><summary>时区与结束条件 <span id="auto-timezone-summary"></span></summary><label>时区<input id="auto-timezone" required list="auto-timezones"></label><label>计划结束时间（可选）<input id="auto-end" type="datetime-local"></label><label>服务离线错过任务时<select id="auto-missed"><option value="latest">恢复后补跑一次</option><option value="skip">跳过，等待下一次</option></select></label><p class="auto-help">晚于计划 5 分钟以上视为漏执行。重新启用只安排未来时间。</p></details>
        <label class="auto-check"><input id="auto-enabled" type="checkbox" checked><span>保存后启用<small>关闭则保存为暂停的计划</small></span></label>
      </aside></div><footer class="auto-dialog-footer"><p id="auto-editor-error" role="alert"></p><span class="auto-save-hint" id="auto-draft-hint">草稿自动保留在此标签页</span><button type="button" data-auto-close="auto-editor">取消</button><button class="primary" id="auto-save" type="submit">保存安排</button></footer>
    </form></dialog>
    <dialog id="auto-reschedule" class="auto-dialog auto-reschedule-dialog" aria-labelledby="auto-reschedule-title"><form id="auto-reschedule-form"><header class="auto-dialog-header"><div><span class="eyebrow">MAKE ROOM FOR CHANGE</span><h2 id="auto-reschedule-title">调整启动时间</h2><p id="auto-reschedule-name"></p></div><button type="button" data-auto-close="auto-reschedule" aria-label="关闭改期窗口">×</button></header><div class="auto-reschedule-body"><p id="auto-reschedule-before"></p>${quickButtons('auto-reschedule-at')}<label>新的启动时间<input id="auto-reschedule-at" type="datetime-local" required></label><p id="auto-reschedule-note" class="auto-callout"></p><p id="auto-reschedule-preview" aria-live="polite"></p></div><footer class="auto-dialog-footer"><p id="auto-reschedule-error" role="alert"></p><button type="button" data-auto-close="auto-reschedule">取消</button><button id="auto-reschedule-save" class="primary">确认改期</button></footer></form></dialog>
    <dialog id="auto-relay-dialog" class="auto-dialog auto-relay-dialog" aria-labelledby="auto-relay-title"><form id="auto-relay-form">
      <header class="auto-dialog-header"><div><span class="eyebrow">ONE PLAN. MORE POSSIBILITIES.</span><h2 id="auto-relay-title">把接下来的工作，一次安排好。</h2><p>1–12 个独立任务，自由增减、排序，也可以为每轮设置不同项目。</p></div><button type="button" data-auto-close="auto-relay-dialog" aria-label="关闭批量安排">×</button></header>
      <div class="auto-relay-body"><div class="auto-relay-settings"><label>默认项目文件夹<div class="auto-input-action"><input id="auto-relay-project" list="auto-project-options" required placeholder="选择项目目录"><button type="button" data-auto-folder="auto-relay-project">浏览</button></div></label><div class="auto-form-grid"><label>默认模型<input id="auto-relay-model" list="auto-model-options" required></label><label>思考强度<select id="auto-relay-effort"></select></label><label>重复<select id="auto-relay-repeat"><option value="once">仅执行这一批</option><option value="daily">每天按各轮时间重复</option></select></label><label>每轮最长运行<select id="auto-relay-duration"><option value="0">不限时</option><option value="1200">20 分钟</option><option value="1800">30 分钟</option><option value="3600">1 小时</option></select></label></div></div>
      <div class="auto-batch-timing"><label>第一轮时间<input id="auto-relay-first" type="datetime-local" required></label><label>间隔（小时）<input id="auto-relay-gap" type="number" min="0.016667" max="8760" step="any" value="5" required></label><button type="button" id="auto-relay-space">按间隔排列</button><div class="auto-batch-presets"><span>快捷排期</span><button type="button" id="auto-relay-night">夜间接力 · 01:00 起，每 5 小时</button><span>仅调整时间，保留任务内容</span></div></div>
      <div class="auto-batch-heading"><strong>任务清单 <span id="auto-relay-count"></span></strong><span>上下移动只交换任务内容，保留时间顺序</span></div>
      <div class="auto-relay-slots" id="auto-relay-slots"></div><button type="button" id="auto-relay-add" class="auto-add-slot">＋ 添加一轮</button>
      <p class="auto-callout">按设定时间独立启动，不等待上一轮完成。同一项目未结束时跳过下一轮；每轮新开会话，出错不立即重试。时间使用 ${e(zone)}。</p></div>
      <footer class="auto-dialog-footer"><p id="auto-relay-error" role="alert"></p><button type="button" data-auto-close="auto-relay-dialog">取消</button><button class="primary" id="auto-relay-save">保存 3 个任务</button></footer>
    </form></dialog>
    <dialog id="auto-folders" class="auto-dialog auto-folder-dialog" aria-labelledby="auto-folder-title"><header class="auto-dialog-header"><div><span class="eyebrow">PROJECT FOLDER</span><h2 id="auto-folder-title">选择项目文件夹</h2></div><button data-auto-close="auto-folders" aria-label="关闭文件夹浏览器">×</button></header><div class="auto-folder-body"><label>可用根目录<select id="auto-folder-roots"></select></label><div class="auto-folder-toolbar"><button id="auto-folder-up">↑ 上一级</button><code id="auto-folder-current"></code></div><div id="auto-folder-list"></div><p id="auto-folder-error" role="alert"></p></div><footer class="auto-dialog-footer"><span>选择服务所在电脑上的文件夹</span><button id="auto-folder-select" class="primary">使用此文件夹</button></footer></dialog>
    <dialog id="auto-confirm" class="auto-dialog auto-confirm-dialog" aria-labelledby="auto-confirm-title"><h2 id="auto-confirm-title"></h2><p id="auto-confirm-description"></p><form method="dialog"><button value="cancel">取消</button><button value="ok" class="primary">确认</button></form></dialog>
  `);

  function updateEfforts(prefix) {
    const model=$(prefix+'model').value,select=$(prefix+'effort'),previous=select.value;
    const levels=options.models.find(m=>m.id===(model==='5.5'?'gpt-5.5':model))?.efforts?.filter(v=>v in effortNames);
    select.innerHTML=(levels?.length?levels:['low','medium','high','xhigh']).map(v=>`<option value="${v}">${e(effortNames[v])}</option>`).join('');
    select.value=[...select.options].some(o=>o.value===previous)?previous:'high';if(!select.value)select.selectedIndex=0;
  }
  function selectEffort(id,value) {
    const select=$(id);if(![...select.options].some(o=>o.value===value))select.add(new Option(`${effortNames[value]||value}`,value));select.value=value;
  }
  function formValues(form) {
    const values={};$(form).querySelectorAll('input[id],textarea[id],select[id]').forEach(n=>{values[n.id]=n.type==='checkbox'?n.checked:n.value;});
    if(form==='auto-form')values.weekdays=[...document.querySelectorAll('#auto-weekdays input:checked')].map(n=>Number(n.value));
    return values;
  }
  function restoreValues(form,values) {
    if(!values)return;
    for(const [id,value] of Object.entries(values)){const n=$(id);if(!n||!$(form).contains(n))continue;if(n.type==='checkbox')n.checked=!!value;else if(n.tagName!=='SELECT'||[...n.options].some(o=>o.value===String(value)))n.value=value;}
    if(form==='auto-form'&&values.weekdays)document.querySelectorAll('#auto-weekdays input').forEach(n=>n.checked=values.weekdays.includes(Number(n.value)));
    const prefix=form==='auto-form'?'auto-':'auto-relay-';updateEfforts(prefix);if(values[prefix+'effort'])selectEffort(prefix+'effort',values[prefix+'effort']);
  }
  function setKind(kind) {
    $('auto-kind').value=kind;
    document.querySelectorAll('[data-auto-kind]').forEach(b=>{b.classList.toggle('selected',b.dataset.autoKind===kind);b.setAttribute('aria-pressed',String(b.dataset.autoKind===kind));});
    $('auto-interval-wrap').hidden=kind!=='interval';$('auto-weekdays').hidden=kind!=='weekly';
    if($('auto-editor').open)editorChanged();
  }
  function openEditor(spec=null,copy=false,date=null) {
    editing=copy?null:spec?.id||null;editingVersion=editing?spec.updated_at:null;$('auto-form').reset();$('auto-editor-error').textContent='';
    $('auto-editor-title').textContent=copy?'复制为新任务':spec?'编辑任务安排':'安排一个新任务';
    $('auto-title').value=spec?spec.title+(copy?' · 副本':''):'';$('auto-prompt').value=spec?.prompt||'';
    $('auto-project').value=spec?.project_dir||options.projects[0]?.path||'';
    $('auto-model').value=spec?.model||options.default_model||state.settings.default_model||'gpt-5.6-luna';
    updateEfforts('auto-');selectEffort('auto-effort',spec?.reasoning_effort||options.default_effort||'high');
    const tz=spec?.timezone||zone;$('auto-timezone').value=tz;
    $('auto-start').value=dateField(spec&&!copy?spec.start_at:initialTime(date),tz);$('auto-end').value=spec&&!copy?dateField(spec.end_at,tz):'';
    $('auto-interval').value=spec?.interval_hours||5;$('auto-session-mode').value=spec?.session_mode||'new';$('auto-missed').value=spec?.missed_policy||'latest';
    $('auto-overlap').checked=spec?.avoid_overlap!==false;$('auto-enabled').checked=spec?.enabled!==false;
    document.querySelectorAll('#auto-weekdays input').forEach(n=>n.checked=(spec?.weekdays||[0,1,2,3,4]).includes(Number(n.value)));
    const duration=spec?.run_for_seconds||0;$('auto-duration').value=[0,1200,1800,3600,14400].includes(duration)?String(duration):'custom';$('auto-duration-custom').value=duration/60||20;
    $('auto-kind').value=spec?.kind||'once';
    if(!spec&&!date)restoreValues('auto-form',getDraft('auto-form'));
    setKind(spec?.kind||$('auto-kind').value||'once');
    $('auto-duration-custom-wrap').hidden=$('auto-duration').value!=='custom';
    $('auto-execution-options').open=duration>0||spec?.session_mode==='continue'||spec?.avoid_overlap===false;
    $('auto-timing-options').open=!!spec?.end_at;$('auto-timezone-summary').textContent=$('auto-timezone').value;
    $('auto-draft-hint').hidden=false;
    $('auto-draft-hint').title=editing?'保存后更新此计划':'新任务草稿自动保留在此标签页';
    $('auto-editor').showModal();$('auto-editor').scrollTop=0;queuePreview();
  }
  function editorPayload(preview=false) {
    const tz=$('auto-timezone').value.trim(),prompt=$('auto-prompt').value.trim();
    return {title:$('auto-title').value.trim()||prompt.split('\n')[0].slice(0,60)||(preview?'预览':''),prompt:prompt||(preview?'预览':''),project_dir:$('auto-project').value.trim()||(preview?'预览':''),
      model:$('auto-model').value.trim(),reasoning_effort:$('auto-effort').value,session_mode:$('auto-session-mode').value,
      kind:$('auto-kind').value,start_at:timestamp($('auto-start').value,tz),end_at:$('auto-end').value?timestamp($('auto-end').value,tz):0,
      timezone:tz,interval_hours:Number($('auto-interval').value),weekdays:[...document.querySelectorAll('#auto-weekdays input:checked')].map(n=>Number(n.value)),
      run_for_seconds:$('auto-duration').value==='custom'?Number($('auto-duration-custom').value)*60:Number($('auto-duration').value),
      enabled:$('auto-enabled').checked,avoid_overlap:$('auto-overlap').checked,missed_policy:$('auto-missed').value,...(editing?{expected_updated_at:editingVersion}:{})};
  }
  function editorChanged() {
    if(!editing)storeDraft('auto-form',formValues('auto-form'));
    $('auto-timezone-summary').textContent=$('auto-timezone').value;queuePreview();
  }
  function queuePreview() {
    clearTimeout(previewTimer);const request=++previewVersion;
    $('auto-preview-list').innerHTML='<li>正在计算启动时间…</li>';
    $('auto-draft-hint').textContent=$('auto-enabled').checked?'正在预览启动时间…':'保存为暂停计划，不自动执行';
    previewTimer=setTimeout(async()=>{
      if(!$('auto-editor').open)return;
      try {
        const data=await api('/api/automations/preview',{method:'POST',body:JSON.stringify(editorPayload(true))});
        if(request!==previewVersion)return;
        $('auto-preview-list').innerHTML=data.upcoming.length?data.upcoming.slice(0,3).map((t,i)=>`<li><span>${i===0?'下一次':String(i+1).padStart(2,'0')}</span><time>${e(dateText(t,$('auto-timezone').value))}</time></li>`).join(''):'<li class="auto-preview-warning">没有未来时间，请调整规则。</li>';
        if($('auto-enabled').checked)$('auto-draft-hint').textContent=data.upcoming.length?`下次启动 · ${dateText(data.upcoming[0],$('auto-timezone').value)}`:'没有未来时间，请调整规则';
      }catch(err){if(request===previewVersion){$('auto-preview-list').innerHTML=`<li class="auto-preview-warning">${e(err.message)}</li>`;$('auto-draft-hint').textContent='请检查时间规则';}}
    },250);
  }
  function openReschedule(spec,date=null) {
    moving=spec;
    $('auto-reschedule-name').textContent=spec.title;$('auto-reschedule-error').textContent='';
    const previous=spec.next_at||spec.start_at;
    let at=previous>Date.now()/1000?previous:quickTime('hour',spec.timezone);
    if(date)at=timestamp(date+'T'+dateField(previous).slice(11),zone);
    $('auto-reschedule-at').value=dateField(at,spec.timezone);
    $('auto-reschedule-before').textContent=`原安排：${dateText(previous,spec.timezone)} · ${rule(spec)}`;
    $('auto-reschedule-note').textContent=(spec.kind==='once'?'只调整此任务的启动时间。':'这会调整整条重复计划的后续安排，不是只移动一次。每周计划的执行星期也会一起平移。')+` 时区：${spec.timezone}。`+(spec.end_at?'结束时间保持不变。':'')+(!spec.enabled?'此计划仍将保持暂停。':'');
    updateReschedulePreview();$('auto-reschedule').showModal();
  }
  function updateReschedulePreview() {
    try {
      const patch=reschedule(moving,timestamp($('auto-reschedule-at').value,moving.timezone));
      $('auto-reschedule-preview').textContent=`新安排：${dateText(patch.start_at,moving.timezone)} · ${rule({...moving,...patch})}`;
      $('auto-reschedule-preview').className='';
    }catch(err){$('auto-reschedule-preview').textContent=err.message;$('auto-reschedule-preview').className='auto-preview-warning';}
  }
  function confirmAction(title,description) {
    return new Promise(resolve=>{const dialog=$('auto-confirm');$('auto-confirm-title').textContent=title;$('auto-confirm-description').textContent=description;dialog.returnValue='cancel';dialog.addEventListener('close',()=>resolve(dialog.returnValue==='ok'),{once:true});dialog.showModal();});
  }
  async function mutate(action,success) {
    if(mutating)return;mutating=true;error('');feedback('');
    try{await action();feedback(success);await load();}catch(err){error(err.message);}finally{mutating=false;}
  }
  async function openTask(id) {try{const data=await api('/api/tasks/'+encodeURIComponent(id));setView('tasks');await taskWorkbench.load();await taskWorkbench.select(data.task);}catch(err){error(err.message);}}
  async function browse(path='') {
    const request=++folderVersion;$('auto-folder-select').disabled=true;$('auto-folder-error').textContent='';$('auto-folder-list').innerHTML='<p class="auto-help">正在读取目录…</p>';
    try {
      const data=await api('/api/automations/folders?path='+encodeURIComponent(path));if(request!==folderVersion)return;
      folderPath=data.current;folderParent=data.parent;
      $('auto-folder-roots').innerHTML=data.roots.map(r=>`<option value="${e(r)}">${e(r)}</option>`).join('');$('auto-folder-roots').value=data.root;
      $('auto-folder-current').textContent=folderPath;$('auto-folder-up').disabled=!folderParent;
      $('auto-folder-list').innerHTML=data.dirs.map(d=>`<button type="button" data-auto-folder-path="${e(d.path)}"><span aria-hidden="true">▱</span>${e(d.name)}<i>›</i></button>`).join('')||'<p class="auto-help">没有子文件夹，可以选择当前目录。</p>';
      $('auto-folder-select').disabled=false;
    }catch(err){if(request!==folderVersion)return;$('auto-folder-list').replaceChildren();$('auto-folder-error').textContent=err.message+'。也可返回直接填写项目路径。';}
  }

  function readSlots() {
    slots=[...$('auto-relay-slots').querySelectorAll('.auto-relay-slot')].map(row=>Object.fromEntries([...row.querySelectorAll('[data-slot-field]')].map(n=>[n.dataset.slotField,n.value])));
  }
  function saveBatchDraft() {readSlots();storeDraft('batch-v2',{values:formValues('auto-relay-form'),slots});}
  function renderSlots(focusIndex=null) {
    $('auto-relay-slots').innerHTML=slots.map((s,i)=>`<section class="auto-relay-slot"><header><span class="auto-slot-index">${String(i+1).padStart(2,'0')}</span><strong>第 ${i+1} 轮</strong><div class="auto-slot-actions"><button type="button" data-auto-slot="up" data-index="${i}" aria-label="第 ${i+1} 轮上移" ${i===0?'disabled':''}>↑</button><button type="button" data-auto-slot="down" data-index="${i}" aria-label="第 ${i+1} 轮下移" ${i===slots.length-1?'disabled':''}>↓</button><button type="button" data-auto-slot="copy" data-index="${i}" ${slots.length>=12?'disabled':''}>复制</button><button type="button" data-auto-slot="remove" data-index="${i}" aria-label="移除第 ${i+1} 轮" ${slots.length===1?'disabled':''}>×</button></div></header><div class="auto-slot-content"><div><label>任务名称 <span class="auto-optional">可选</span><input data-slot-field="title" maxlength="120" value="${e(s.title||'')}" placeholder="从提示词自动生成"></label><label>启动时间<input data-slot-field="at" type="datetime-local" required value="${e(s.at)}"></label></div><label>任务提示词<textarea data-slot-field="prompt" rows="3" required maxlength="50000" placeholder="这一轮希望完成什么？">${e(s.prompt||'')}</textarea></label></div><details ${s.path||s.model||s.effort?'open':''}><summary>此轮独立配置 <span>留空使用默认</span></summary><div class="auto-slot-overrides"><label>项目<div class="auto-input-action"><input id="auto-relay-path-${i}" data-slot-field="path" list="auto-project-options" value="${e(s.path||'')}"><button type="button" data-auto-folder="auto-relay-path-${i}">浏览</button></div></label><label>模型<input data-slot-field="model" list="auto-model-options" value="${e(s.model||'')}"></label><label>思考强度<select data-slot-field="effort"><option value="">使用默认</option>${Object.entries(effortNames).map(([v,n])=>`<option value="${v}" ${s.effort===v?'selected':''}>${n}</option>`).join('')}</select></label></div></details></section>`).join('');
    $('auto-relay-count').textContent=`${slots.length} / 12`;$('auto-relay-save').textContent=`保存 ${slots.length} 个任务`;$('auto-relay-add').disabled=slots.length>=12;
    if(focusIndex!==null)$('auto-relay-slots').children[focusIndex]?.querySelector('textarea').focus();
  }
  function openRelay() {
    $('auto-relay-form').reset();$('auto-relay-error').textContent='';$('auto-relay-project').value=options.projects[0]?.path||'';
    $('auto-relay-model').value=options.default_model||state.settings.default_model||'gpt-5.6-luna';updateEfforts('auto-relay-');selectEffort('auto-relay-effort',options.default_effort||'high');
    const first=quickTime('hour');$('auto-relay-first').value=dateField(first);
    slots=[0,1,2].map(i=>({at:dateField(first+i*5*3600),title:'',prompt:'',path:'',model:'',effort:''}));
    const draft=getDraft('batch-v2');if(draft?.slots?.length){slots=draft.slots.slice(0,12);restoreValues('auto-relay-form',draft.values);}
    renderSlots();$('auto-relay-dialog').showModal();
  }
  function batchSpacing() {
    const gap=Number($('auto-relay-gap').value);if(!Number.isFinite(gap)||gap<1/60||gap>8760)throw new Error('间隔需为 1 分钟至 8760 小时');return gap*3600;
  }
  $('auto-relay-add').onclick=()=>{
    try{readSlots();if(slots.length>=12)return;const last=slots[slots.length-1];slots.push({at:dateField(timestamp(last.at)+batchSpacing()),title:'',prompt:''});renderSlots(slots.length-1);saveBatchDraft();$('auto-relay-error').textContent='';}catch(err){$('auto-relay-error').textContent=err.message;}
  };
  $('auto-relay-space').onclick=()=>{
    try{const first=timestamp($('auto-relay-first').value),gap=batchSpacing();readSlots();slots=slots.map((s,i)=>({...s,at:dateField(first+i*gap)}));renderSlots();saveBatchDraft();$('auto-relay-error').textContent='';}catch(err){$('auto-relay-error').textContent=err.message;}
  };
  $('auto-relay-night').onclick=()=>{
    const first=new Date();first.setHours(1,0,0,0);if(first.getTime()<=Date.now())first.setDate(first.getDate()+1);
    $('auto-relay-first').value=dateField(first.getTime()/1000);$('auto-relay-gap').value=5;$('auto-relay-space').click();
  };
  $('auto-form').onsubmit=async ev=>{
    ev.preventDefault();if(mutating)return;mutating=true;$('auto-save').disabled=true;$('auto-editor-error').textContent='';
    try {
      const payload=editorPayload();
      const data=await api(editing?'/api/automations/'+editing:'/api/automations',{method:editing?'PATCH':'POST',body:JSON.stringify(payload)});
      if(!editing)clearDraft('auto-form');$('auto-editor').close();focusDay(data.automation.next_at||payload.start_at);feedback('安排已保存。'+(!payload.enabled?'计划处于暂停状态，不会自动执行。':''));await load();
    }catch(err){$('auto-editor-error').textContent=err.message;}finally{mutating=false;$('auto-save').disabled=false;}
  };
  $('auto-reschedule-form').onsubmit=async ev=>{
    ev.preventDefault();if(mutating)return;mutating=true;$('auto-reschedule-save').disabled=true;$('auto-reschedule-error').textContent='';
    try{const patch=reschedule(moving,timestamp($('auto-reschedule-at').value,moving.timezone));await api('/api/automations/'+moving.id,{method:'PATCH',body:JSON.stringify({...patch,expected_updated_at:moving.updated_at})});$('auto-reschedule').close();focusDay(patch.start_at);feedback('启动时间已更新。'+(moving.enabled?'':'计划仍保持暂停。'));await load();}catch(err){$('auto-reschedule-error').textContent=err.message;}finally{mutating=false;$('auto-reschedule-save').disabled=false;}
  };
  $('auto-relay-form').onsubmit=async ev=>{
    ev.preventDefault();if(mutating)return;mutating=true;$('auto-relay-save').disabled=true;$('auto-relay-error').textContent='';
    try {
      readSlots();const items=slots.map((s,i)=>({title:s.title.trim()||s.prompt.trim().split('\n')[0].slice(0,60)||`第 ${i+1} 轮`,prompt:s.prompt.trim(),project_dir:s.path?.trim()||$('auto-relay-project').value.trim(),model:s.model?.trim()||$('auto-relay-model').value.trim(),reasoning_effort:s.effort||$('auto-relay-effort').value,kind:$('auto-relay-repeat').value,start_at:timestamp(s.at),timezone:zone,run_for_seconds:Number($('auto-relay-duration').value),session_mode:'new',enabled:true,avoid_overlap:true,missed_policy:'latest'}));
      if(items.some((s,i)=>s.start_at<=Date.now()/1000||i&&s.start_at<=items[i-1].start_at))throw new Error('请按先后顺序设置未来时间，也可点击「按间隔排列」自动调整');
      await api('/api/automations/batch',{method:'POST',body:JSON.stringify({items})});clearDraft('batch-v2');$('auto-relay-dialog').close();focusDay(items[0].start_at);switchTab('schedule');feedback(`${items.length} 个任务已安排，到点后独立启动。`);await load();
    }catch(err){$('auto-relay-error').textContent=err.message;}finally{mutating=false;$('auto-relay-save').disabled=false;}
  };
  for(const event of ['input','change']){$('auto-form').addEventListener(event,editorChanged);$('auto-relay-form').addEventListener(event,saveBatchDraft);}
  $('auto-model').onchange=()=>{updateEfforts('auto-');editorChanged();};$('auto-relay-model').onchange=()=>{updateEfforts('auto-relay-');saveBatchDraft();};
  $('auto-duration').onchange=()=>{$('auto-duration-custom-wrap').hidden=$('auto-duration').value!=='custom';};
  $('auto-five-hours').onclick=()=>{$('auto-interval').value=5;editorChanged();};
  $('auto-workdays').onclick=()=>{document.querySelectorAll('#auto-weekdays input').forEach(n=>n.checked=Number(n.value)<5);editorChanged();};
  $('auto-reschedule-at').oninput=updateReschedulePreview;
  $('auto-search').oninput=renderCards;$('auto-filter').onchange=renderCards;$('auto-sort').onchange=renderCards;
  $('auto-new').onclick=()=>openEditor();$('auto-relay').onclick=openRelay;$('auto-add-day').onclick=()=>openEditor(null,false,selectedDay);
  $('auto-refresh').onclick=load;$('auto-today').onclick=()=>{anchor=new Date();selectedDay=dayKey(anchor);generation++;load();};
  function moveCalendar(delta) {if(calendarMode==='month')anchor=new Date(anchor.getFullYear(),anchor.getMonth()+delta,1);else anchor.setDate(anchor.getDate()+delta*7);selectedDay=dayKey(anchor);generation++;load();}
  $('auto-prev').onclick=()=>moveCalendar(-1);$('auto-next').onclick=()=>moveCalendar(1);
  $('auto-folder-up').onclick=()=>browse(folderParent);$('auto-folder-roots').onchange=()=>browse($('auto-folder-roots').value);
  $('auto-folder-select').onclick=()=>{if(folderTarget){$(folderTarget).value=folderPath;$(folderTarget).dispatchEvent(new Event('input',{bubbles:true}));}$('auto-folders').close();};
  document.addEventListener('click',async ev=>{
    const b=ev.target.closest('button');if(!b)return;const d=b.dataset;
    if(d.autoClose){if(!mutating)$(d.autoClose).close();return;}
    if(d.autoTab){switchTab(d.autoTab);return;}
    if(d.autoKind){setKind(d.autoKind);return;}
    if(d.autoQuick){try{const tz=d.target==='auto-start'?$('auto-timezone').value:moving.timezone;$(d.target).value=dateField(quickTime(d.autoQuick,tz),tz);$(d.target).dispatchEvent(new Event('input',{bubbles:true}));}catch(err){$(d.target==='auto-start'?'auto-editor-error':'auto-reschedule-error').textContent=err.message;}return;}
    if(d.autoCalendar){calendarMode=d.autoCalendar;document.querySelectorAll('[data-auto-calendar]').forEach(x=>{x.classList.toggle('selected',x===b);x.setAttribute('aria-pressed',String(x===b));});generation++;load();return;}
    if(d.autoDay){selectedDay=d.autoDay;renderCalendar();renderAgenda();document.querySelector(`[data-auto-day="${selectedDay}"]`)?.focus({preventScroll:true});return;}
    if(d.autoCreateDay){openEditor(null,false,d.autoCreateDay);return;}
    if(d.autoFolder){folderTarget=d.autoFolder;$('auto-folders').showModal();browse($(folderTarget).value.trim());return;}
    if(d.autoFolderPath){browse(d.autoFolderPath);return;}
    if(d.autoTask){openTask(d.autoTask);return;}
    if('autoCreate' in d){openEditor();return;}
    if(b.id==='auto-clear-filter'){$('auto-search').value='';$('auto-filter').value='all';renderCards();return;}
    if(d.autoSlot){
      readSlots();const i=Number(d.index);let focus=i;
      if(d.autoSlot==='up'||d.autoSlot==='down'){focus=i+(d.autoSlot==='up'?-1:1);slots=reorderSlots(slots,i,focus);}
      if(d.autoSlot==='remove'&&slots.length>1){slots.splice(i,1);focus=Math.min(i,slots.length-1);}
      if(d.autoSlot==='copy'&&slots.length<12){try{slots.push({...slots[i],title:slots[i].title?slots[i].title+' · 副本':'',at:dateField(timestamp(slots[slots.length-1].at)+batchSpacing())});focus=slots.length-1;}catch(err){$('auto-relay-error').textContent=err.message;return;}}
      renderSlots(focus);saveBatchDraft();return;
    }
    const id=d.autoEdit||d.autoCopy||d.autoToggle||d.autoRun||d.autoArchive||d.autoReschedule;if(!id)return;
    const spec=specFor(id);if(!spec){feedback('此计划已归档，执行记录仍然保留。');return;}
    if(d.autoEdit||d.autoCopy){openEditor(spec,!!d.autoCopy);return;}
    if(d.autoReschedule){openReschedule(spec);return;}
    if(d.autoToggle){
      if(!spec.enabled&&(!spec.next_at||spec.kind==='once'&&spec.next_at<=Date.now()/1000)){openReschedule(spec);$('auto-reschedule-note').textContent+=' 请先设置未来时间，再启用计划。';return;}
      await mutate(()=>api('/api/automations/'+id,{method:'PATCH',body:JSON.stringify({enabled:!spec.enabled})}),spec.enabled?'计划已暂停，已启动的任务继续执行。':'计划已启用，将从下一次未来时间开始。');return;
    }
    if(d.autoRun&&await confirmAction(`立即运行「${spec.title}」？`,'这会立即调用 Codex CLI 并消耗账号额度，原有定时安排不变。'))await mutate(()=>api(`/api/automations/${id}/run`,{method:'POST',body:'{}'}),'已提交执行，请在执行记录中查看结果。');
    if(d.autoArchive&&await confirmAction(`归档「${spec.title}」？`,'停止后续触发，保留执行记录；已经启动的任务不会停止。'))await mutate(()=>api('/api/automations/'+id,{method:'DELETE'}),'计划已归档，执行记录已保留。');
  });
  $('auto-calendar').addEventListener('dragstart',ev=>{
    const card=ev.target.closest('[data-auto-drag]');if(!card||mutating)return ev.preventDefault();
    dragId=card.dataset.autoDrag;ev.dataTransfer.effectAllowed='move';ev.dataTransfer.setData('text/plain',dragId);card.classList.add('dragging');
  });
  $('auto-calendar').addEventListener('dragover',ev=>{const day=ev.target.closest('[data-auto-drop]');if(!dragId||!day)return;ev.preventDefault();ev.dataTransfer.dropEffect='move';document.querySelectorAll('.auto-day.drop-target').forEach(n=>n.classList.remove('drop-target'));day.classList.add('drop-target');});
  function endDrag(){dragId=null;document.querySelectorAll('.drop-target,.dragging').forEach(n=>n.classList.remove('drop-target','dragging'));}
  $('auto-calendar').addEventListener('drop',ev=>{ev.preventDefault();const day=ev.target.closest('[data-auto-drop]'),spec=specFor(dragId);endDrag();if(!day||!spec)return;try{openReschedule(spec,day.dataset.autoDrop);}catch(err){error(err.message);}});
  $('auto-calendar').addEventListener('dragend',endDrag);
  for(const id of ['auto-editor','auto-relay-dialog','auto-reschedule','auto-folders'])$(id).addEventListener('cancel',ev=>{if(mutating)ev.preventDefault();});
  $('auto-editor').addEventListener('close',()=>{clearTimeout(previewTimer);previewVersion++;});
  function activate() {
    const allowed=state.currentUser.role==='admin';for(const id of ['auto-new','auto-relay','auto-add-day'])$(id).disabled=!allowed;
    if(!allowed){error('任务安排仅供本机管理员使用。');return;}
    loadOptions().catch(err=>error(err.message));load();
  }
  document.addEventListener('fleet:view',ev=>{clearTimeout(refreshTimer);if(ev.detail==='automations')activate();});
  document.addEventListener('visibilitychange',()=>{clearTimeout(refreshTimer);if(visible())load();});
  $('active-user').addEventListener('change',()=>{generation++;snapshot={automations:[],runs:[],events:[]};options={projects:[],models:[]};clearTimeout(refreshTimer);document.querySelectorAll('.auto-dialog[open]').forEach(d=>d.close());render();if(visible())activate();});
  render();if(visible())activate();
  return {load};
})();
