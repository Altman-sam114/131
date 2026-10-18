/* Shared dynamic catalog for the legacy editors; project runs use their own context. */
(() => {
  let snapshot={models:[],available:false};
  const pairs=[['bench-model','bench-effort'],['task-model','task-reasoning'],['settings-default-model','settings-default-reasoning']];
  function efforts(modelId){return snapshot.models.find(m=>m.id===modelId||m.model===modelId)?.efforts||[];}
  function tune(modelId,effortId){
    const model=document.getElementById(modelId),select=document.getElementById(effortId);if(!model||!select)return;
    const current=select.value,values=efforts(model.value);
    select.replaceChildren(new Option('使用模型默认值',''),...values.map(v=>new Option(v,v)));
    select.value=values.includes(current)?current:'';select.disabled=!values.length;
  }
  function hydrate(){
    for(const id of ['bench-model','task-model','settings-default-model','settings-api-model']){
      const select=document.getElementById(id);if(!select)continue;const value=select.value;
      select.replaceChildren(new Option('使用 Codex 默认模型',''),...snapshot.models.map(m=>new Option(m.name,m.model)));
      if(value&&!snapshot.models.some(m=>m.model===value)&&value!=='custom')select.add(new Option(value+'（已保存，当前目录未验证）',value));
      if(id==='task-model')select.add(new Option('自定义（手动输入）','custom'));
      select.value=value;
    }
    pairs.forEach(pair=>tune(...pair));document.dispatchEvent(new CustomEvent('codex:catalog',{detail:snapshot}));
  }
  window.CodexCatalog={get models(){return snapshot.models;},get snapshot(){return snapshot;},efforts,tune,
    async refresh(){try{const response=await fetch('/api/v2/execution-contexts/current/models',{headers:{'X-Codex-User':document.getElementById('active-user')?.value||'admin'},signal:AbortSignal.timeout(20000)});if(!response.ok)return;snapshot=await response.json();hydrate();}catch{/* Keep the saved value; never fabricate models. */}}
  };
  document.addEventListener('change',event=>{for(const pair of pairs)if(event.target.id===pair[0])tune(...pair);});
  document.getElementById('active-user')?.addEventListener('change',()=>{snapshot={models:[],available:false};hydrate();window.CodexCatalog.refresh();});
})();
