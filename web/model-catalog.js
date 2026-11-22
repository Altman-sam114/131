/* Shared catalog for editors that run in the current execution context. */
(() => {
  const empty = () => ({models:[], available:false});
  let snapshot = empty(), pending, failure = false;
  const pairs = [['bench-model','bench-effort'], ['task-model','task-reasoning'], ['settings-default-model','settings-default-reasoning']];
  const byId = id => document.getElementById(id);
  const user = () => byId('active-user')?.value || 'admin';
  const efforts = modelId => snapshot.models.find(m => m.model === modelId || m.id === modelId)?.efforts || [];

  function setValue(id, value) {
    const select = byId(id);
    if (value && !Array.from(select.options).some(option => option.value === value)) {
      select.add(new Option(value + '（已保存）', value));
    }
    select.value = value || '';
  }

  function tune(modelId, effortId, preserve = false, savedValue) {
    const model = byId(modelId), select = byId(effortId);
    if (!model || !select) return;
    const current = savedValue ?? select.value, values = efforts(model.value);
    select.replaceChildren(new Option('使用模型默认值',''), ...values.map(v => new Option(v,v)));
    setValue(effortId, (preserve || values.includes(current)) ? current : '');
    select.disabled = !values.length && !select.value;
  }

  function hydrate() {
    const models = [...new Map(snapshot.models.map(m => [m.model,m])).values()];
    for (const id of ['bench-model','task-model','settings-default-model','settings-api-model']) {
      const select = byId(id);
      if (!select) continue;
      const value = select.value;
      select.replaceChildren(new Option('使用 Codex 默认模型',''), ...models.map(m => new Option(m.name,m.model)));
      if (id === 'task-model') select.add(new Option('自定义（手动输入）','custom'));
      setValue(id, value);
    }
    pairs.forEach(([model, effort]) => tune(model, effort, true));
    document.dispatchEvent(new CustomEvent('codex:catalog', {detail:snapshot}));
  }

  function status() {
    const count = snapshot.models.length;
    if (pending) return '正在读取模型…';
    if (failure || snapshot.stale) return count ? '同步失败 · 显示上次目录' : '暂时无法读取模型，可手动输入 ID';
    if (snapshot.warning === 'provider_catalog_unavailable') return '网关目录暂不可用 · 显示 Codex 目录';
    if (!snapshot.available) return '暂时无法读取模型，可手动输入 ID';
    if (!count) return '当前目录没有模型，可手动输入 ID';
    if (snapshot.semantics === 'provider_catalog') return `当前网关 · ${count} 个模型`;
    return `${snapshot.source === 'simulator_fixture' ? '模拟目录' : 'Codex 目录'} · ${count} 个模型`;
  }

  function updateStatus() {
    document.querySelectorAll('[data-codex-catalog-status]').forEach(node => {
      if (node.textContent !== status()) node.textContent = status();
    });
    document.querySelectorAll('[data-codex-catalog-refresh]').forEach(node => { node.disabled = Boolean(pending); });
  }

  function refresh(force = false) {
    const owner = user();
    if (pending?.owner === owner) return pending.promise;
    const request = {owner};
    pending = request;
    updateStatus();
    request.promise = (async () => {
      try {
        const path = '/api/v2/execution-contexts/current/models' + (force ? '/refresh' : '');
        const response = await fetch(path, {
          method:force ? 'POST' : 'GET', headers:{'X-Codex-User':owner}, signal:AbortSignal.timeout(22000),
        });
        if (!response.ok) throw new Error('Model catalog unavailable');
        const data = await response.json();
        if (pending !== request || user() !== owner) return;
        failure = false;
        const changed = data.default_model !== snapshot.default_model
          || data.available !== snapshot.available
          || JSON.stringify(data.models) !== JSON.stringify(snapshot.models);
        snapshot = data;
        if (changed) hydrate();
      } catch {
        if (pending === request) failure = true;
      } finally {
        if (pending === request) {
          pending = null;
          updateStatus();
        }
      }
    })();
    return request.promise;
  }

  window.CodexCatalog = {get models(){return snapshot.models;}, get snapshot(){return snapshot;}, efforts, tune, setValue, refresh};
  document.addEventListener('change', event => {
    for (const [model, effort] of pairs) if (event.target.id === model) tune(model, effort);
  });
  document.addEventListener('click', event => {
    if (event.target.closest('[data-codex-catalog-refresh]')) refresh(true);
  });
  byId('active-user')?.addEventListener('change', () => {
    pending = null;
    snapshot = empty();
    hydrate();
    refresh();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  window.addEventListener('focus', () => { if (!document.hidden) refresh(); });
  setInterval(() => { if (!document.hidden) refresh(); }, 30000);
})();
