const storagePanel = (() => {
  const $=id=>document.getElementById(id),e=escapeHtml,b=historyTools.bytes;
  let snapshot=null,loading=false,revision=0;
  async function open(){
    const request=revision,previous=$('storage-location').value;
    if(state.currentUser.role!=='admin'){$('storage-error').textContent='此页面仅供本机管理员使用。';$('storage-scan').disabled=true;return;}
    try{
      const data=await api('/api/storage');if(request!==revision)return;
      $('storage-location').innerHTML=data.locations.map(x=>`<option value="${e(x.path)}">${x.protected?'◈ ':'▱ '}${e(x.name)}</option>`).join('');
      if(data.locations.some(x=>x.path===previous))$('storage-location').value=previous;
      $('storage-scan').disabled=loading||!data.locations.length;showPath();
    }catch(err){if(request===revision){$('storage-error').textContent=err.message;$('storage-scan').disabled=true;}}
  }
  function showPath(){$('storage-path').textContent=$('storage-location').value;}
  function render(){
    const s=snapshot,partial=s.partial||s.skipped;
    $('storage-result').innerHTML=`<div class="storage-stats"><div><small>逻辑大小${s.partial?' · 部分统计':''}</small><strong>${b(s.bytes)}</strong><span>${s.files.toLocaleString()} 个文件</span></div><div><small>分配大小</small><strong>${b(s.allocated_bytes)}</strong><span>硬链接与压缩可能影响统计</span></div><div><small>磁盘可用</small><strong>${b(s.disk.free)}</strong><span>总容量 ${b(s.disk.total)}</span></div></div><div class="storage-disk"><i style="width:${Math.min(100,s.disk.used/s.disk.total*100)}%"></i></div><p class="storage-note">${partial?'本次有未扫描项或跳过项，统计可能不完整。':'扫描完成。'}耗时 ${s.duration} 秒 · 跳过 ${s.skipped} 项 · 不跟随符号链接</p><h3>目录占用分布</h3><div class="storage-buckets">${s.buckets.map(x=>`<div><span>${e(x.name)}</span><div><i style="width:${Math.max(1,x.bytes/(s.bytes||1)*100)}%"></i></div><strong>${b(x.bytes)}</strong></div>`).join('')||'<p>目录内没有可统计的文件。</p>'}</div><section class="storage-cleanup"><h3>缓存整理</h3><p>只列出识别出的依赖与工具缓存。移入系统回收站后可恢复，重新运行项目可能需要安装依赖或重建缓存。Codex 原始历史和工作台状态不会出现在清理列表。</p>${s.candidates.length?`<div class="storage-candidates">${s.candidates.map((x,i)=>`<label><input type="checkbox" data-cache="${i}"><span>${e(x.path)}</span><strong>${b(x.bytes)}</strong></label>`).join('')}</div><button id="storage-preview" ${!s.trash_available?'disabled':''}>预览清单</button>${!s.trash_available?'<p>当前系统没有 trash 命令，清理操作不可用。</p>':''}`:'<p class="storage-note">没有可整理目录，或本次扫描不满足完整性要求。</p>'}<div id="storage-confirm" hidden></div></section>`;
    if($('storage-preview'))$('storage-preview').onclick=preview;
  }
  async function scan(){if(loading)return;loading=true;const request=revision;$('storage-scan').disabled=true;$('storage-location').disabled=true;$('storage-scan').textContent='扫描中…';$('storage-error').textContent='';$('storage-result').innerHTML='<div class="storage-empty">正在统计目录占用…<p>单次最多扫描 8 秒；大项目会标明部分统计。</p></div>';try{const data=await api('/api/storage/scan',{method:'POST',body:JSON.stringify({path:$('storage-location').value})});if(request!==revision)return;snapshot=data;render();}catch(err){if(request===revision)$('storage-error').textContent=err.message;}finally{loading=false;$('storage-location').disabled=false;$('storage-scan').disabled=state.currentUser.role!=='admin'||!$('storage-location').options.length;$('storage-scan').textContent='扫描';}}
  function preview(){const chosen=Array.from(document.querySelectorAll('[data-cache]:checked')).map(x=>snapshot.candidates[Number(x.dataset.cache)]);if(!chosen.length){$('storage-error').textContent='请先选择缓存目录';return;}$('storage-error').textContent='';const box=$('storage-confirm');box.hidden=false;box.innerHTML=`<h4>将 ${chosen.length} 个目录移入系统回收站</h4><p>合计 ${b(chosen.reduce((n,x)=>n+x.bytes,0))}。清空系统回收站前，磁盘空闲空间通常不会增加。请先关闭使用这些目录的外部程序。</p><ul>${chosen.map(x=>`<li>${e(x.path)}</li>`).join('')}</ul><button id="storage-trash" class="danger">确认移入回收站</button><button id="storage-cancel">取消</button>`;$('storage-cancel').onclick=()=>box.hidden=true;$('storage-trash').onclick=async()=>{const button=$('storage-trash'),request=revision;button.disabled=true;try{const data=await api('/api/storage/trash',{method:'POST',body:JSON.stringify({plan_id:snapshot.plan_id,paths:chosen.map(x=>x.path)})});if(request!==revision)return;await scan();$('storage-error').textContent=data.error||data.message;}catch(err){if(request===revision){$('storage-error').textContent=err.message;button.disabled=false;}}};}
  $('storage-form').onsubmit=ev=>{ev.preventDefault();scan();};
  $('storage-location').onchange=()=>{snapshot=null;showPath();$('storage-error').textContent='';$('storage-result').innerHTML='<div class="storage-empty">点击扫描查看此目录占用。</div>';};
  function access(){$('storage-nav').hidden=state.currentUser.role!=='admin';}
  document.addEventListener('fleet:view',ev=>{if(ev.detail==='storage')open();});
  document.addEventListener('fleet:sync',access);
  $('active-user').addEventListener('change',()=>{revision++;snapshot=null;access();$('storage-location').replaceChildren();$('storage-path').textContent='';$('storage-result').innerHTML='<div class="storage-empty">选择项目后扫描。</div>';$('storage-error').textContent='';if(document.body.dataset.page==='storage')open();});
  access();
  return {open};
})();
