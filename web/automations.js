/* Scheduled execution belongs to the server; this page only manages presets. */
const automationPanel = (() => {
  const $ = id => document.getElementById(id), e = escapeHtml;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  const effortNames = {none:'None', minimal:'Minimal', low:'Low', medium:'Medium', high:'High', xhigh:'Extra High', max:'Max', ultra:'Ultra'};
  const runNames = {claimed:'等待执行', submitted:'已启动', skipped:'已跳过', pending:'待启动', queued:'启动中', running:'运行中', waiting_recovery:'等待恢复', succeeded:'已完成', failed:'失败', canceled:'已停止'};
  let snapshot = {automations:[], runs:[], events:[]}, options = {projects:[],models:[]};
  let anchor = new Date(), selectedDay = dayKey(new Date()), calendarMode = 'month';
  let generation = 0, loading = false, queuedLoad = false, refreshTimer, previewTimer, previewVersion = 0;
  let editing = null, mutating = false, folderTarget = null, folderPath = '', folderParent = '', folderVersion = 0;
  const visible = () => document.body.dataset.page === 'automations' && !document.hidden;
  const timeText = (value, tz=zone) => new Date(value*1000).toLocaleTimeString('zh-CN',{timeZone:tz,hour:'2-digit',minute:'2-digit',hour12:false});
  const dateText = (value, tz=zone) => new Date(value*1000).toLocaleString('zh-CN',{timeZone:tz,month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
  const shortPath = path => path.split(/[\/]/).filter(Boolean).pop() || path;
  function dayKey(d) {return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;}
  function partsAt(ts,tz) {return Object.fromEntries(new Intl.DateTimeFormat('en-CA',{timeZone:tz,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date(ts*1000)).map(p=>[p.type,p.value]));}
  function dateField(ts,tz=zone) {if(!ts)return '';const p=partsAt(ts,tz);return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;}
  function timestamp(value,tz) {
    if(!value)throw new Error('请选择日期和时间');
    const target=Date.parse(value+'Z')/1000;if(!Number.isFinite(target))throw new Error('日期格式无效');
    let guess=target;
    for(let i=0;i<4;i++){const shown=Date.parse(dateField(guess,tz)+'Z')/1000;guess+=target-shown;}
    const candidates=[guess-7200,guess-3600,guess,guess+3600,guess+7200].filter(t=>dateField(t,tz)===value);
    if(!candidates.length)throw new Error('此时间在该时区不存在，请避开夏令时跳时');
    return Math.min(...candidates);
  }
  function monthRange() {
    const first=new Date(anchor.getFullYear(),anchor.getMonth(),calendarMode==='week'?anchor.getDate():1);
    first.setDate(first.getDate()-(first.getDay()+6)%7);
    const end=new Date(first);end.setDate(end.getDate()+(calendarMode==='week'?7:42));
    return {first,end};
  }
  function error(message){$('auto-error').textContent=message;$('auto-error').hidden=!message;}
  function feedback(message){$('auto-feedback').textContent=message;$('auto-feedback').hidden=!message;}
  function rule(spec) {
    if(spec.kind==='once')return '仅执行一次';
    if(spec.kind==='interval')return `每 ${spec.interval_hours} 小时`;
    if(spec.kind==='daily')return `每天 ${timeText(spec.start_at,spec.timezone)}`;
    return `每周 ${spec.weekdays.map(d=>'一二三四五六日'[d]).join('、')} · ${timeText(spec.start_at,spec.timezone)}`;
  }
  function badge(status){return `<span class="auto-badge ${e(status)}">${e(runNames[status]||status)}</span>`;}
  function allEvents() {
    const planned=snapshot.events.map(x=>({...x,kind:'planned'}));
    const records=snapshot.runs.map(r=>({automation_id:r.automation_id,at:r.scheduled_at,title:r.title,kind:'record',run:r}));
    return [...planned,...records].sort((a,b)=>a.at-b.at);
  }
  function eventsFor(day) {return allEvents().filter(x=>dayKey(new Date(x.at*1000))===day);}

  async function load(){
    if(!visible())return;
    if(loading){queuedLoad=true;return;}
    loading=true;const request=generation;const {first,end}=monthRange();
    $('auto-refresh').disabled=true;
    try {
      const data=await api(`/api/automations?start=${first.getTime()/1000}&end=${end.getTime()/1000}`);
      if(request!==generation)return;
      snapshot=data;error('');render();
    }catch(err){if(request===generation){error(err.message);$('auto-service').textContent='连接失败 · 自动刷新中';$('auto-service').className='offline';}}
    finally {loading=false;$('auto-refresh').disabled=false;if(queuedLoad){queuedLoad=false;load();}else scheduleRefresh();}
  }
  function scheduleRefresh(){clearTimeout(refreshTimer);if(visible())refreshTimer=setTimeout(load,15000);}
  async function loadOptions(){
    const request=generation;const data=await api('/api/automations/options');if(request!==generation)return;
    options=data;
    $('auto-project-options').innerHTML=data.projects.map(p=>`<option value="${e(p.path)}">${e(p.name)}</option>`).join('');
    $('auto-model-options').innerHTML=data.models.map(m=>`<option value="${e(m.id)}">${e(m.name)}</option>`).join('');
  }
  function render(){
    const specs=snapshot.automations,enabled=specs.filter(s=>s.enabled&&s.next_at),next=[...enabled].sort((a,b)=>a.next_at-b.next_at)[0];
    const running=snapshot.runs.filter(r=>['running','queued'].includes(r.status)).length;
    $('auto-stats').innerHTML=`<article><span>下一次启动</span><strong>${next?e(dateText(next.next_at)):'等待安排'}</strong><small>${next?e(next.title):'创建第一个自动任务'}</small></article><article><span>已启用的计划</span><strong>${enabled.length}<small> / ${specs.length}</small></strong><small>按预设时间自动启动</small></article><article><span>正在执行</span><strong>${running}<small> 个任务</small></strong><small>每轮独立记录，可随时查看</small></article>`;
    const health=snapshot.scheduler||{},healthy=health.last_tick_at&&health.server_time-health.last_tick_at<30;
    $('auto-service').textContent=health.mode==='simulator'?'◌ 模拟模式 · 不调用真实 Codex':healthy?'● 调度器在线 · 关闭网页仍会运行':'◌ 调度器正在启动或等待响应';
    $('auto-service').className=healthy?'online':'';
    $('auto-zone-label').textContent=`日历时区 · ${zone}`;
    renderCalendar();renderAgenda();renderCards();renderHistory();
  }
  function renderCalendar(){
    const {first}=monthRange(),today=dayKey(new Date()),count=calendarMode==='week'?7:42;
    $('auto-month-label').textContent=calendarMode==='week'?`${first.getMonth()+1} 月 ${first.getDate()} 日起 · 一周安排`:`${anchor.getFullYear()} 年 ${anchor.getMonth()+1} 月`;
    $('auto-calendar').classList.toggle('week',calendarMode==='week');
    let html=Array.from('一二三四五六日',d=>`<div class="auto-weekday">${d}</div>`).join('');
    for(let i=0;i<count;i++){
      const d=new Date(first);d.setDate(d.getDate()+i);const key=dayKey(d),events=eventsFor(key),limit=calendarMode==='week'?8:2;
      html+=`<button class="auto-day ${d.getMonth()!==anchor.getMonth()?'outside':''} ${key===today?'today':''} ${key===selectedDay?'selected':''}" data-auto-day="${key}" aria-pressed="${key===selectedDay}" aria-label="${key}，${events.length} 项安排"><span class="auto-day-number">${d.getDate()}</span><span class="auto-day-events">${events.slice(0,limit).map(x=>`<span class="auto-calendar-event ${x.kind==='record'?'record':''}"><b>${timeText(x.at)}</b><span>${e(x.title)}</span></span>`).join('')}${events.length>limit?`<small>＋${events.length-limit} 项</small>`:''}</span>${events.length?`<span class="auto-mobile-dot">${events.length}</span>`:''}</button>`;
    }
    $('auto-calendar').innerHTML=html;
  }
  function renderAgenda(){
    const day=new Date(selectedDay+'T12:00:00');$('auto-day-label').textContent=day.toLocaleDateString('zh-CN',{month:'long',day:'numeric',weekday:'short'});
    const events=eventsFor(selectedDay);
    $('auto-agenda').innerHTML=events.length?events.map(x=>{const spec=snapshot.automations.find(s=>s.id===x.automation_id);return `<article class="auto-agenda-item"><time>${timeText(x.at)}</time><i class="${x.kind}"></i><div><button ${x.run?.task_id?`data-auto-task="${e(x.run.task_id)}"`:`data-auto-edit="${e(x.automation_id)}"`}>${e(x.title)}</button><p>${e(spec?shortPath(spec.project_dir):'执行记录')}</p>${x.run?badge(x.run.status):'<span class="auto-badge planned">计划启动</span>'}${x.run?.message?`<small>${e(x.run.message)}</small>`:''}</div></article>`;}).join(''):`<div class="auto-empty-day"><span>☾</span><h4>留一点空白给自己</h4><p>这一天还没有任务。<br>点右上角 ＋，安排下一步。</p></div>`;
  }
  function renderCards(){
    const q=$('auto-search').value.trim().toLowerCase(),filter=$('auto-filter').value;
    const specs=snapshot.automations.filter(s=>(`${s.title} ${s.prompt} ${s.project_dir}`.toLowerCase().includes(q))&&(filter==='all'||filter==='enabled'&&s.enabled&&s.next_at||filter==='paused'&&!s.enabled||filter==='done'&&s.enabled&&!s.next_at));
    $('auto-cards').innerHTML=specs.length?specs.map(s=>{const last=snapshot.runs.find(r=>r.automation_id===s.id),status=!s.enabled?'已暂停':s.next_at?'已启用':'已结束';return `<article class="auto-card ${s.enabled?'':'paused'}"><header><span class="auto-card-icon">${s.kind==='interval'?'↻':s.kind==='once'?'◷':'▦'}</span><div><button class="auto-card-title" data-auto-edit="${e(s.id)}">${e(s.title)}</button><span>${e(rule(s))}</span></div><button class="auto-toggle ${s.enabled?'on':''}" data-auto-toggle="${e(s.id)}" role="switch" aria-checked="${s.enabled}" aria-label="${s.enabled?'暂停':'启用'} ${e(s.title)}"><i></i></button></header><p class="auto-card-prompt">${e(s.prompt)}</p><div class="auto-card-tags"><span title="${e(s.project_dir)}">▱ ${e(shortPath(s.project_dir))}</span><span>${e(s.model)}</span><span>${e(effortNames[s.reasoning_effort]||s.reasoning_effort)}</span></div><div class="auto-card-next"><span>${status}</span><strong>${s.enabled&&s.next_at?e(dateText(s.next_at)):'—'}</strong></div><small class="auto-card-last">${last?`最近：${e(runNames[last.status]||last.status)} · ${e(dateText(last.created_at))}`:'还没有执行记录'} · ${s.session_mode==='new'?'新会话':'延续此计划会话'}</small><footer><button data-auto-edit="${e(s.id)}">编辑</button><button data-auto-copy="${e(s.id)}">复制</button><button data-auto-archive="${e(s.id)}" aria-label="归档 ${e(s.title)}">归档</button><button data-auto-run="${e(s.id)}" class="auto-run-button">▷ 立即运行</button></footer></article>`;}).join(''):`<div class="auto-empty-library"><span>◷</span><h3>${snapshot.automations.length?'没有匹配的计划':'让下一轮工作，自己开始。'}</h3><p>${snapshot.automations.length?'换个关键词或筛选条件。':'先创建一个任务，或用「三轮接力」安排 01:00、06:00、11:00。'}</p>${snapshot.automations.length?'':'<button class="primary" data-auto-create>＋ 创建第一个任务</button>'}</div>`;
  }
  function renderHistory(){
    $('auto-history').innerHTML=snapshot.runs.length?`<div class="auto-history-scroll"><table><thead><tr><th>任务</th><th>计划时间</th><th>状态</th><th>触发方式 / 详情</th><th></th></tr></thead><tbody>${snapshot.runs.map(r=>`<tr><td><strong>${e(r.title)}</strong>${r.session_id?`<small>会话 ${e(r.session_id.slice(0,12))}…</small>`:''}</td><td>${e(dateText(r.scheduled_at))}</td><td>${badge(r.status)}</td><td><span>${r.trigger==='manual'?'手动运行':'定时触发'}</span>${r.message?`<small>${e(r.message)}</small>`:''}</td><td>${r.task_id?`<button data-auto-task="${e(r.task_id)}">查看 ↗</button>`:'—'}</td></tr>`).join('')}</tbody></table></div>`:'<div class="auto-history-empty">第一次启动后，执行结果和会话会出现在这里。</div>';
  }

  document.body.insertAdjacentHTML('beforeend', `
    <datalist id="auto-project-options"></datalist><datalist id="auto-model-options"></datalist>
    <dialog id="auto-editor" class="auto-dialog" aria-labelledby="auto-editor-title"><form id="auto-form">
      <header class="auto-dialog-header"><div><span class="eyebrow">CREATE YOUR NEXT SHIFT</span><h2 id="auto-editor-title">创建自动任务</h2></div><button type="button" data-auto-close="auto-editor" aria-label="关闭编辑器">×</button></header>
      <div class="auto-editor-layout"><div class="auto-editor-main">
        <label>任务名称<input id="auto-title" required maxlength="120" placeholder="例如：夜间继续完善任务管理器"></label>
        <label>任务提示词<textarea id="auto-prompt" rows="8" required maxlength="50000" placeholder="写清楚目标、范围和完成条件。到点后，这段指令会自动交给 Codex CLI。"></textarea></label>
        <label>项目文件夹<div class="auto-input-action"><input id="auto-project" list="auto-project-options" required placeholder="选择已有项目或输入绝对路径"><button type="button" data-auto-folder="auto-project">浏览…</button></div></label>
        <div class="auto-form-grid"><label>模型<input id="auto-model" list="auto-model-options" required placeholder="模型 ID，可自定义"></label><label>思考强度<select id="auto-effort"></select></label></div>
        <p class="auto-help">候选模型来自本机 Codex 缓存；可填写其他模型 ID。实际可用性由当前登录账号决定。</p>
        <div class="auto-form-grid"><label>每轮会话<select id="auto-session-mode"><option value="new">每次新开会话</option><option value="continue">延续此计划上一轮会话</option></select></label><label>单轮最长运行<select id="auto-duration"><option value="0">不限时，完成或额度耗尽后结束</option><option value="1200">20 分钟</option><option value="1800">30 分钟</option><option value="3600">1 小时</option><option value="14400">4 小时</option><option value="custom">自定义分钟</option></select></label></div><label id="auto-duration-custom-wrap" hidden>最多运行分钟<input id="auto-duration-custom" type="number" min="1" max="10080" value="20"></label>
        <label class="auto-check"><input id="auto-overlap" type="checkbox" checked><span>同一项目仍在运行时，跳过本轮<small>避免两个任务同时修改同一份代码</small></span></label>
      </div><aside class="auto-editor-schedule"><span class="eyebrow">WHEN TO START</span><h3>什么时候开始？</h3>
        <div class="auto-rule-picker" role="group" aria-label="重复规则"><button type="button" data-auto-kind="once">◷ 单次</button><button type="button" data-auto-kind="interval">↻ 间隔</button><button type="button" data-auto-kind="daily">☼ 每天</button><button type="button" data-auto-kind="weekly">▦ 每周</button></div><input id="auto-kind" type="hidden" value="interval">
        <label id="auto-interval-wrap">每隔多少小时<div class="auto-input-action"><input id="auto-interval" type="number" min="0.016667" max="8760" step="any" value="5"><button type="button" id="auto-five-hours">5h</button></div></label>
        <fieldset id="auto-weekdays" hidden><legend>执行日期</legend>${Array.from('一二三四五六日',(d,i)=>`<label><input type="checkbox" value="${i}" ${i<5?'checked':''}><span>${d}</span></label>`).join('')}</fieldset>
        <label>首次启动时间<input id="auto-start" type="datetime-local" required></label><label>时区<input id="auto-timezone" required list="auto-timezones"></label><datalist id="auto-timezones"><option value="${e(zone)}"><option value="Asia/Taipei"><option value="Asia/Shanghai"><option value="UTC"><option value="America/Los_Angeles"></datalist>
        <details class="auto-advanced"><summary>结束时间与漏执行处理</summary><label>计划结束时间（可选）<input id="auto-end" type="datetime-local"></label><label>服务离线错过任务时<select id="auto-missed"><option value="latest">恢复后补跑一次，不堆积历史任务</option><option value="skip">跳过错过的任务，等待下一次</option></select></label><p class="auto-help">晚于计划 5 分钟以上视为漏执行。重新启用暂停计划只安排未来时间。</p></details>
        <div class="auto-preview"><strong>接下来的启动时间</strong><ol id="auto-preview-list"></ol></div><label class="auto-check"><input id="auto-enabled" type="checkbox" checked><span>保存后启用</span></label>
      </aside></div><footer class="auto-dialog-footer"><p id="auto-editor-error" role="alert"></p><button type="button" data-auto-close="auto-editor">取消</button><button class="primary" id="auto-save" type="submit">保存自动任务</button></footer>
    </form></dialog>
    <dialog id="auto-relay-dialog" class="auto-dialog auto-relay-dialog" aria-labelledby="auto-relay-title"><form id="auto-relay-form"><header class="auto-dialog-header"><div><span class="eyebrow">NIGHT SHIFT / THREE TASKS</span><h2 id="auto-relay-title">你休息，任务按时接力。</h2><p>分别写好三段指令，到点自动新开会话。每轮不必跑满 5 小时。</p></div><button type="button" data-auto-close="auto-relay-dialog" aria-label="关闭接力编辑器">×</button></header>
      <div class="auto-relay-body"><div class="auto-relay-settings"><label>默认项目文件夹<div class="auto-input-action"><input id="auto-relay-project" list="auto-project-options" required placeholder="选择项目目录"><button type="button" data-auto-folder="auto-relay-project">浏览…</button></div></label><div class="auto-form-grid"><label>默认模型<input id="auto-relay-model" list="auto-model-options" required></label><label>默认思考强度<select id="auto-relay-effort"></select></label><label>重复<select id="auto-relay-repeat"><option value="once">仅此一轮（3 个任务）</option><option value="daily">每天按这三个时间执行</option></select></label><label>每轮最长运行<select id="auto-relay-duration"><option value="0">不限时，完成或额度耗尽后结束</option><option value="1200">20 分钟</option><option value="1800">30 分钟</option><option value="3600">1 小时</option></select></label></div><p class="auto-help">时间使用 ${e(zone)}。第三轮默认 11:00，可改为你需要的时间。各轮可覆盖默认项目和模型。</p></div>
      <div class="auto-relay-slots">${[0,1,2].map(i=>`<section class="auto-relay-slot"><header><span>0${i+1}</span><div><strong>第 ${i+1} 轮</strong><small>${i===0?'趁夜色，开始第一步':i===1?'五小时后，继续向前':'下一轮，接着完成'}</small></div></header><label>启动时间<input id="auto-relay-at-${i}" type="datetime-local" required></label><label>任务名称<input id="auto-relay-name-${i}" maxlength="120" placeholder="例如：${['实现核心功能','优化交互与界面','检查并收尾'][i]}"></label><label>任务提示词<textarea id="auto-relay-prompt-${i}" rows="6" required maxlength="50000" placeholder="第 ${i+1} 轮希望 Codex 完成什么？"></textarea></label><details><summary>此轮独立配置</summary><label>项目（留空使用默认）<div class="auto-input-action"><input id="auto-relay-path-${i}" list="auto-project-options"><button type="button" data-auto-folder="auto-relay-path-${i}">浏览</button></div></label><label>模型（留空使用默认）<input id="auto-relay-model-${i}" list="auto-model-options"></label><label>思考强度<select id="auto-relay-effort-${i}"><option value="">使用默认</option>${Object.entries(effortNames).map(([v,n])=>`<option value="${v}">${n}</option>`).join('')}</select></label></details></section>`).join('')}</div><div class="auto-relay-note">☾ 每轮使用独立会话；额度耗尽后不立即重试。同一项目未结束时跳过下一轮，服务重启后最多补跑各计划一次。</div></div><footer class="auto-dialog-footer"><p id="auto-relay-error" role="alert"></p><button type="button" data-auto-close="auto-relay-dialog">取消</button><button class="primary" id="auto-relay-save">创建 3 个任务</button></footer></form></dialog>
    <dialog id="auto-folders" class="auto-dialog auto-folder-dialog" aria-labelledby="auto-folder-title"><header class="auto-dialog-header"><div><span class="eyebrow">PROJECT FOLDER</span><h2 id="auto-folder-title">选择项目文件夹</h2></div><button data-auto-close="auto-folders" aria-label="关闭文件夹浏览器">×</button></header><div class="auto-folder-body"><label>可用根目录<select id="auto-folder-roots"></select></label><div class="auto-folder-toolbar"><button id="auto-folder-up">↑ 上一级</button><code id="auto-folder-current"></code></div><div id="auto-folder-list"></div><p id="auto-folder-error" role="alert"></p></div><footer class="auto-dialog-footer"><span>选择服务所在电脑上的文件夹</span><button id="auto-folder-select" class="primary">使用此文件夹</button></footer></dialog>
    <dialog id="auto-confirm" class="auto-dialog auto-confirm-dialog" aria-labelledby="auto-confirm-title"><h2 id="auto-confirm-title"></h2><p id="auto-confirm-description"></p><form method="dialog"><button value="cancel">取消</button><button value="ok" class="primary">确认</button></form></dialog>
  `);

  function updateEfforts(prefix){
    const model=$(prefix+'model').value, select=$(prefix+'effort'), previous=select.value;
    const mapped=model==='5.5'?'gpt-5.5':model;
    const levels=options.models.find(m=>m.id===mapped)?.efforts?.filter(v=>v in effortNames);
    select.innerHTML=(levels?.length?levels:['low','medium','high','xhigh']).map(v=>`<option value="${v}">${e(effortNames[v])}</option>`).join('');
    select.value=[...select.options].some(o=>o.value===previous)?previous:'high';if(!select.value)select.selectedIndex=0;
  }
  function draftKey(form){return `fleet:automation-draft:${state.currentUser.name}:${form}`;}
  function saveDraft(form){
    try{const values={};$(form).querySelectorAll('input[id],textarea[id],select[id]').forEach(n=>{values[n.id]=n.type==='checkbox'?n.checked:n.value;});
      if(form==='auto-form')values.weekdays=[...document.querySelectorAll('#auto-weekdays input:checked')].map(n=>Number(n.value));
      sessionStorage.setItem(draftKey(form),JSON.stringify(values));}catch{}
  }
  function restoreDraft(form){
    try{const values=JSON.parse(sessionStorage.getItem(draftKey(form))||'null');if(!values)return;
      for(const [id,value] of Object.entries(values)){const n=$(id);if(!n||!$(form).contains(n))continue;if(n.type==='checkbox')n.checked=!!value;else if(n.tagName==='SELECT'){if([...n.options].some(o=>o.value===String(value)))n.value=value;}else n.value=value;}
      if(form==='auto-form'&&values.weekdays)document.querySelectorAll('#auto-weekdays input').forEach(n=>n.checked=values.weekdays.includes(Number(n.value)));
      const prefix=form==='auto-form'?'auto-':'auto-relay-';updateEfforts(prefix);if(values[prefix+'effort'])selectEffort(prefix+'effort',values[prefix+'effort']);
    }catch{}
  }
  function clearDraft(form){try{sessionStorage.removeItem(draftKey(form));}catch{}}
  function selectEffort(id,value){const select=$(id);if(![...select.options].some(o=>o.value===value))select.add(new Option(`${effortNames[value]||value} · ${value}`,value));select.value=value;}
  function setKind(kind){$('auto-kind').value=kind;document.querySelectorAll('[data-auto-kind]').forEach(b=>{b.classList.toggle('selected',b.dataset.autoKind===kind);b.setAttribute('aria-pressed',String(b.dataset.autoKind===kind));});$('auto-interval-wrap').hidden=kind!=='interval';$('auto-weekdays').hidden=kind!=='weekly';if($('auto-editor').open&&!editing)saveDraft('auto-form');queuePreview();}
  function openEditor(spec=null,copy=false,date=null){
    editing=copy?null:spec?.id||null;$('auto-form').reset();$('auto-editor-error').textContent='';
    $('auto-editor-title').textContent=copy?'复制自动任务':spec?'编辑自动任务':'创建自动任务';
    $('auto-title').value=spec?spec.title+(copy?' · 副本':''):'';$('auto-prompt').value=spec?.prompt||'';
    $('auto-project').value=spec?.project_dir||options.projects[0]?.path||'';
    $('auto-model').value=spec?.model||options.default_model||state.settings.default_model||'gpt-5.6-luna';updateEfforts('auto-');selectEffort('auto-effort',spec?.reasoning_effort||options.default_effort||'high');
    let initial=Date.now()/1000+3600;if(date){initial=new Date(date+'T01:00:00').getTime()/1000;if(initial<=Date.now()/1000)initial=Date.now()/1000+3600;}
    const tz=spec?.timezone||zone;$('auto-timezone').value=tz;
    $('auto-start').value=dateField(spec&&!copy?spec.start_at:initial,tz);$('auto-end').value=spec&&!copy?dateField(spec.end_at,tz):'';
    $('auto-interval').value=spec?.interval_hours||5;$('auto-session-mode').value=spec?.session_mode||'new';$('auto-missed').value=spec?.missed_policy||'latest';
    $('auto-overlap').checked=spec?.avoid_overlap!==false;$('auto-enabled').checked=spec?.enabled!==false;
    document.querySelectorAll('#auto-weekdays input').forEach(n=>n.checked=(spec?.weekdays||[0,1,2,3,4]).includes(Number(n.value)));
    const duration=spec?.run_for_seconds||0;$('auto-duration').value=[0,1200,1800,3600,14400].includes(duration)?String(duration):'custom';$('auto-duration-custom').value=duration/60||20;$('auto-duration-custom-wrap').hidden=$('auto-duration').value!=='custom';
    setKind(spec?.kind||(date?'once':'interval'));
    if(!spec&&!date){restoreDraft('auto-form');setKind($('auto-kind').value);$('auto-duration-custom-wrap').hidden=$('auto-duration').value!=='custom';}
    $('auto-editor').showModal();queuePreview();
  }
  function editorPayload(preview=false){
    const tz=$('auto-timezone').value.trim();
    return {title:$('auto-title').value.trim()||(preview?'预览':''),prompt:$('auto-prompt').value.trim()||(preview?'预览':''),project_dir:$('auto-project').value.trim()||(preview?'预览':''),
      model:$('auto-model').value.trim(),reasoning_effort:$('auto-effort').value,session_mode:$('auto-session-mode').value,
      kind:$('auto-kind').value,start_at:timestamp($('auto-start').value,tz),end_at:$('auto-end').value?timestamp($('auto-end').value,tz):0,
      timezone:tz,interval_hours:Number($('auto-interval').value),weekdays:[...document.querySelectorAll('#auto-weekdays input:checked')].map(n=>Number(n.value)),
      run_for_seconds:$('auto-duration').value==='custom'?Number($('auto-duration-custom').value)*60:Number($('auto-duration').value),
      enabled:$('auto-enabled').checked,avoid_overlap:$('auto-overlap').checked,missed_policy:$('auto-missed').value};
  }
  function queuePreview(){clearTimeout(previewTimer);const request=++previewVersion;previewTimer=setTimeout(async()=>{if(!$('auto-editor').open)return;try{const data=await api('/api/automations/preview',{method:'POST',body:JSON.stringify(editorPayload(true))});if(request!==previewVersion)return;$('auto-preview-list').innerHTML=data.upcoming.length?data.upcoming.map((t,i)=>`<li><span>${i===0?'下一次':String(i+1).padStart(2,'0')}</span><time>${e(dateText(t,$('auto-timezone').value))}</time></li>`).join(''):'<li>没有未来时间，请调整规则。</li>';}catch(err){if(request===previewVersion)$('auto-preview-list').innerHTML=`<li>${e(err.message)}</li>`;}},300);}
  function confirmAction(title,description){return new Promise(resolve=>{$('auto-confirm-title').textContent=title;$('auto-confirm-description').textContent=description;const dialog=$('auto-confirm');dialog.returnValue='cancel';dialog.addEventListener('close',()=>resolve(dialog.returnValue==='ok'),{once:true});dialog.showModal();});}
  async function mutate(action,success){
    if(mutating)return;mutating=true;error('');feedback('');
    try{await action();feedback(success);await load();}catch(err){error(err.message);}finally{mutating=false;}
  }
  async function openTask(id){try{const data=await api('/api/tasks/'+encodeURIComponent(id));setView('tasks');await taskWorkbench.load();await taskWorkbench.select(data.task);}catch(err){error(err.message);}}

  async function browse(path=''){
    const request=++folderVersion;
    $('auto-folder-select').disabled=true;$('auto-folder-error').textContent='';$('auto-folder-list').innerHTML='<p class="auto-help">正在读取目录…</p>';
    try{const data=await api('/api/automations/folders?path='+encodeURIComponent(path));if(request!==folderVersion)return;folderPath=data.current;folderParent=data.parent;
      $('auto-folder-roots').innerHTML=data.roots.map(r=>`<option value="${e(r)}">${e(r)}</option>`).join('');$('auto-folder-roots').value=data.root;
      $('auto-folder-current').textContent=folderPath;$('auto-folder-up').disabled=!folderParent;
      $('auto-folder-list').innerHTML=data.dirs.map(d=>`<button type="button" data-auto-folder-path="${e(d.path)}"><span>▱</span>${e(d.name)}<i>›</i></button>`).join('')||'<p class="auto-help">没有子文件夹，可以选择当前目录。</p>';$('auto-folder-select').disabled=false;
    }catch(err){if(request!==folderVersion)return;$('auto-folder-list').replaceChildren();$('auto-folder-error').textContent=err.message+'。也可返回直接填写项目路径。';}
  }
  function openRelay(){
    $('auto-relay-form').reset();$('auto-relay-error').textContent='';$('auto-relay-project').value=options.projects[0]?.path||'';
    $('auto-relay-model').value=options.default_model||state.settings.default_model||'gpt-5.6-luna';updateEfforts('auto-relay-');selectEffort('auto-relay-effort',options.default_effort||'high');
    const first=new Date();first.setHours(1,0,0,0);if(first.getTime()<=Date.now())first.setDate(first.getDate()+1);
    for(let i=0;i<3;i++)$('auto-relay-at-'+i).value=dateField(first.getTime()/1000+i*5*3600);
    restoreDraft('auto-relay-form');$('auto-relay-dialog').showModal();
  }

  $('auto-form').onsubmit=async ev=>{ev.preventDefault();if(mutating)return;mutating=true;$('auto-save').disabled=true;$('auto-editor-error').textContent='';
    try{await api(editing?'/api/automations/'+editing:'/api/automations',{method:editing?'PATCH':'POST',body:JSON.stringify(editorPayload())});if(!editing)clearDraft('auto-form');$('auto-editor').close();feedback('自动任务已保存。');await load();}catch(err){$('auto-editor-error').textContent=err.message;}finally{mutating=false;$('auto-save').disabled=false;}};
  $('auto-relay-form').onsubmit=async ev=>{ev.preventDefault();if(mutating)return;mutating=true;$('auto-relay-save').disabled=true;$('auto-relay-error').textContent='';
    try {
      const items=[0,1,2].map(i=>({title:$('auto-relay-name-'+i).value.trim()||`第 ${i+1} 轮 · `+$('auto-relay-prompt-'+i).value.trim().slice(0,40),
        prompt:$('auto-relay-prompt-'+i).value.trim(),project_dir:$('auto-relay-path-'+i).value.trim()||$('auto-relay-project').value.trim(),
        model:$('auto-relay-model-'+i).value.trim()||$('auto-relay-model').value.trim(),reasoning_effort:$('auto-relay-effort-'+i).value||$('auto-relay-effort').value,
        kind:$('auto-relay-repeat').value,start_at:timestamp($('auto-relay-at-'+i).value,zone),timezone:zone,
        run_for_seconds:Number($('auto-relay-duration').value),session_mode:'new',enabled:true,avoid_overlap:true,missed_policy:'latest'}));
      if(items.some((s,i)=>s.start_at<=Date.now()/1000||i&&s.start_at<=items[i-1].start_at))throw new Error('请按先后顺序设置三个未来时间');
      await api('/api/automations/batch',{method:'POST',body:JSON.stringify({items})});clearDraft('auto-relay-form');$('auto-relay-dialog').close();
      anchor=new Date(items[0].start_at*1000);selectedDay=dayKey(anchor);generation++;feedback('三轮接力已安排：到点自动新开会话，执行结果会记录在这里。');await load();
    }catch(err){$('auto-relay-error').textContent=err.message;}finally{mutating=false;$('auto-relay-save').disabled=false;}
  };
  $('auto-form').addEventListener('input',queuePreview);$('auto-form').addEventListener('change',queuePreview);
  for(const form of ['auto-form','auto-relay-form'])for(const event of ['input','change'])$(form).addEventListener(event,()=>{if(form!=='auto-form'||!editing)saveDraft(form);});
  $('auto-model').onchange=()=>updateEfforts('auto-');$('auto-relay-model').onchange=()=>updateEfforts('auto-relay-');
  $('auto-duration').onchange=()=>{$('auto-duration-custom-wrap').hidden=$('auto-duration').value!=='custom';};
  $('auto-five-hours').onclick=()=>{$('auto-interval').value=5;queuePreview();};
  $('auto-search').oninput=renderCards;$('auto-filter').onchange=renderCards;
  $('auto-new').onclick=()=>openEditor();$('auto-relay').onclick=openRelay;$('auto-add-day').onclick=()=>openEditor(null,false,selectedDay);
  $('auto-refresh').onclick=load;$('auto-today').onclick=()=>{anchor=new Date();selectedDay=dayKey(anchor);generation++;load();};
  function moveCalendar(delta){if(calendarMode==='week')anchor.setDate(anchor.getDate()+delta*7);else anchor=new Date(anchor.getFullYear(),anchor.getMonth()+delta,1);selectedDay=dayKey(anchor);generation++;load();}
  $('auto-prev').onclick=()=>moveCalendar(-1);$('auto-next').onclick=()=>moveCalendar(1);
  $('auto-folder-up').onclick=()=>browse(folderParent);$('auto-folder-roots').onchange=()=>browse($('auto-folder-roots').value);
  $('auto-folder-select').onclick=()=>{if(folderTarget){$(folderTarget).value=folderPath;$(folderTarget).dispatchEvent(new Event('input',{bubbles:true}));}$('auto-folders').close();};
  document.addEventListener('click',async ev=>{
    const b=ev.target.closest('button');if(!b)return;const d=b.dataset;
    if(d.autoClose){if(mutating)return;$(d.autoClose).close();return;}
    if(d.autoKind){setKind(d.autoKind);return;}
    if(d.autoCalendar){calendarMode=d.autoCalendar;document.querySelectorAll('[data-auto-calendar]').forEach(x=>{x.classList.toggle('selected',x===b);x.setAttribute('aria-pressed',String(x===b));});generation++;load();return;}
    if(d.autoDay){selectedDay=d.autoDay;renderCalendar();renderAgenda();return;}
    if(d.autoFolder){folderTarget=d.autoFolder;$('auto-folders').showModal();browse();return;}
    if(d.autoFolderPath){browse(d.autoFolderPath);return;}
    if(d.autoTask){openTask(d.autoTask);return;}
    if('autoCreate' in d){openEditor();return;}
    const id=d.autoEdit||d.autoCopy||d.autoToggle||d.autoRun||d.autoArchive;if(!id)return;
    const spec=snapshot.automations.find(s=>s.id===id);if(!spec){feedback('该计划已归档，执行记录仍然保留。');return;}
    if(d.autoEdit||d.autoCopy){openEditor(spec,!!d.autoCopy);return;}
    if(d.autoToggle){await mutate(()=>api('/api/automations/'+id,{method:'PATCH',body:JSON.stringify({enabled:!spec.enabled})}),spec.enabled?'计划已暂停，已启动的任务继续执行。':'计划已启用，将从下一次未来时间开始。');return;}
    if(d.autoRun&&await confirmAction(`立即运行「${spec.title}」？`,'这会立即调用 Codex CLI 并消耗账号额度，原有定时安排不变。'))await mutate(()=>api(`/api/automations/${id}/run`,{method:'POST',body:'{}'}),'已提交本轮执行，具体状态见最近执行。');
    if(d.autoArchive&&await confirmAction(`归档「${spec.title}」？`,'停止此计划的后续触发，保留所有执行记录。已运行的任务不会被停止。'))await mutate(()=>api('/api/automations/'+id,{method:'DELETE'}),'计划已归档，执行记录已保留。');
  });
  for(const id of ['auto-editor','auto-relay-dialog','auto-folders'])$(id).addEventListener('cancel',ev=>{if(mutating)ev.preventDefault();});
  function activate(){const allowed=state.currentUser.role==='admin';for(const id of ['auto-new','auto-relay','auto-add-day'])$(id).disabled=!allowed;if(!allowed){error('自动任务启动器仅供本机管理员使用。');return;}loadOptions().catch(err=>error(err.message));load();}
  document.addEventListener('fleet:view',ev=>{clearTimeout(refreshTimer);if(ev.detail==='automations')activate();});
  document.addEventListener('visibilitychange',()=>{clearTimeout(refreshTimer);if(visible())load();});
  $('active-user').addEventListener('change',()=>{generation++;snapshot={automations:[],runs:[],events:[]};options={projects:[],models:[]};clearTimeout(refreshTimer);document.querySelectorAll('.auto-dialog[open]').forEach(d=>d.close());render();if(visible())activate();});
  render();if(visible())activate();
  return {load};
})();
