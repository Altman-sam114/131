/* A separate xterm screen, not an event/log renderer. One bounded writer. */
const terminalViewer = (() => {
  let term=null, task=null, tasks=[], cursor=0, epoch='', timer=null, busy=false, version=0, failures=0;
  const $id = id=>document.getElementById(id);
  const visible=()=>!document.hidden && $id('view-terminal').classList.contains('active');
  function renderList() {
    $id('live-task-list').innerHTML=tasks.map(t=>`<button class="live-task ${task?.id===t.id?'selected':''}" data-id="${escapeHtml(t.id)}"><span class="tv-status-dot ${escapeHtml(t.status)}"></span><span><strong>${escapeHtml(t.title)}</strong><small>${escapeHtml(STATUS_LABELS[t.status]||t.status)} · ${t.metadata?.terminal_mode?'PTY':'标准执行'}</small></span></button>`).join('')||'<p class="live-empty">还没有进程。创建一个原生终端任务开始查看。</p>';
  }
  async function load() {
    const user=state.currentUser.name;
    const data=await api('/api/tasks?limit=500');
    if(user!==state.currentUser.name)return;
    tasks=data.tasks;
    if(task&&!tasks.some(t=>t.id===task.id)) tasks.unshift(task);
    renderList();
  }
  function mount() {
    if(term) term.dispose();
    $id('live-screen').replaceChildren();
    term=new Terminal({cols:120,rows:32,disableStdin:true,scrollback:1500,cursorBlink:false,
      fontFamily:'"SFMono-Regular", Menlo, Consolas, monospace',fontSize:12,lineHeight:1.25,
      theme:{background:'#101729',foreground:'#dce4f5',cursor:'#a5b4fc',selectionBackground:'#5364a766',black:'#101729',red:'#ff7e90',green:'#5ee3ad',yellow:'#f7cd76',blue:'#89a9ff',magenta:'#ce9cff',cyan:'#71d6eb',white:'#e9eefb'}});
    term.open($id('live-screen'));
    if(term.textarea){term.textarea.readOnly=true;term.textarea.setAttribute('aria-label','只读 CLI 终端');}
    resize();
  }
  function resize() { if(term) term.options.fontSize=Math.max(9,Math.min(14,Math.floor(($id('live-screen').clientWidth-32)/(120*.62)))); }
  async function open(next) {
    if(!next)return;
    task=next; version++; cursor=0;epoch='';failures=0;clearTimeout(timer);
    setView('terminal');mount();
    $id('live-title').textContent=task.title;
    $id('live-notice').textContent='连接后台终端…';
    $id('live-process').textContent='PTY · 120 × 32';
    await load().catch(()=>{}); schedule(0);
  }
  function schedule(delay) {clearTimeout(timer);if(visible()&&task)timer=setTimeout(poll,delay);}
  async function poll() {
    if(!visible()||!task)return;
    if(busy){schedule(100);return;}
    const id=task.id, current=version;busy=true;let delay=700;
    try{
      const data=await api(`/api/tasks/${encodeURIComponent(id)}/terminal?cursor=${cursor}&epoch=${encodeURIComponent(epoch)}`);
      if(current!==version||!visible())return;
      if(!data.available){$id('live-notice').textContent=data.reason;$id('live-connection').textContent='未采集';delay=3000;return;}
      if(data.reset||data.gap){term.reset();$id('live-notice').textContent='输出已超过保留窗口或进程已重启，当前从可用尾部继续；部分屏幕上下文可能缺失。';}
      else $id('live-notice').textContent='';
      const bytes=Uint8Array.from(atob(data.data),ch=>ch.charCodeAt(0));
      const screen=term;
      if(bytes.length) await new Promise(resolve=>screen.write(bytes,resolve));
      if(current!==version)return;
      cursor=data.cursor;epoch=data.epoch;failures=0;
      $id('live-process').textContent=`${data.kind==='conpty'?'Windows ConPTY':data.kind==='pty'?'原生 PTY':data.kind==='simulator'?'模拟输出':'原始输出流'} · PID ${data.pid||'—'} · ${data.cols} × ${data.rows}`;
      $id('live-connection').textContent=`${data.closed?'进程已退出':'实时连接'} · ${STATUS_LABELS[data.status]||data.status}`;
      $id('live-badge').textContent=data.closed?'已结束':'LIVE · 只读';
      delay=cursor<data.end?0:bytes.length?120:data.closed?3000:700;
    }catch(err){if(current===version){failures++;$id('live-connection').textContent='连接中断 · 自动重连';$id('live-notice').textContent=err.message;}delay=Math.min(15000,700*2**failures);}
    finally{busy=false;schedule(delay);}
  }
  $id('live-task-list').onclick=event=>{const button=event.target.closest('[data-id]');if(button)open(tasks.find(t=>t.id===button.dataset.id));};
  $id('live-refresh').onclick=()=>load().catch(err=>showDetail('进程列表加载失败',err.message));
  $id('live-follow').onclick=()=>term?.scrollToBottom();
  $id('live-fullscreen').onclick=async()=>{try{if(document.fullscreenElement)await document.exitFullscreen();else await document.querySelector('.live-terminal').requestFullscreen();}catch(err){$id('live-notice').textContent=err.message;}};
  $id('terminal-new-task').onclick=()=>{openTaskComposer();$id('task-terminal-mode').value=$id('task-terminal-mode').querySelector('option[value=pty]').disabled?'':'pty';$id('task-terminal-mode').dispatchEvent(new Event('change'));document.querySelector('#task-form [name=title]').focus();};
  document.addEventListener('fleet:view',event=>{clearTimeout(timer);if(event.detail==='terminal'){load().catch(()=>{});schedule(0);}});
  document.addEventListener('visibilitychange',()=>{clearTimeout(timer);if(visible())schedule(0);});
  $id('active-user').addEventListener('change',()=>{version++;task=null;tasks=[];clearTimeout(timer);term?.dispose();term=null;$id('live-screen').replaceChildren();renderList();});
  new ResizeObserver(resize).observe($id('live-screen'));
  return {open};
})();
