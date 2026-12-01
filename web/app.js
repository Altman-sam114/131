function readStoredUser() {
  try {
    const user = JSON.parse(localStorage.getItem('codexUser') || 'null');
    return user && typeof user.name === 'string' && typeof user.role === 'string' ? user : null;
  } catch { return null; }
}

const state = {
  config: null,
  settings: null,
  users: [],
  gitAccounts: [],
  groups: [],
  alertRules: [],
  alertEvents: [],
  ops: null,
  tasks: [],
  metrics: null,
  auditRows: [],
  auditContext: { type: 'platform', taskId: null },
  currentUser: readStoredUser() || { name: 'admin', role: 'admin', group: 'platform' },
  userTab: localStorage.getItem('codexUserTab') || 'members',
  settingsTab: localStorage.getItem('codexSettingsTab') || 'base',
  monitorProblemOnly: localStorage.getItem('codexMonitorProblemOnly') === 'true',
  settingsDirty: false,
  terminalTaskId: null,
  terminalTimer: null,
  terminalRefreshing: false,
  monitorQuery: '',
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));
const fmt = new Intl.NumberFormat('zh-CN');
let workspacePickerState = { current: '', kind: 'workspace' };
let localImportItems = [];
let localImportSequence = 0;
const busyTasks = new Set();
const taskFilters = { query: '', status: '', owner: '', sort: localStorage.getItem('codexTaskSort') || 'updated_desc' };
const userFilters = {
  query: localStorage.getItem('codexUserFilterQuery') || '',
  role: localStorage.getItem('codexUserFilterRole') || '',
  group: localStorage.getItem('codexUserFilterGroup') || '',
};
const TASK_ACTIONS = {
  pending: { start: true, stop: true, edit: true, delete: true },
  queued: { start: false, stop: true, edit: false, delete: true },
  running: { start: false, stop: true, edit: false, delete: true },
  waiting_recovery: { start: true, stop: true, edit: true, delete: true },
  succeeded: { start: false, stop: false, edit: false, delete: true },
  failed: { start: false, stop: false, edit: false, delete: true },
  canceled: { start: false, stop: false, edit: false, delete: true },
};
// Fixed series identity; values come from --chart-* tokens so dark mode gets its own validated steps.
const SERIES_COLORS = { throughput: 'var(--chart-1)', rx: 'var(--chart-2)', tx: 'var(--chart-3)', disk: 'var(--chart-4)' };

const STATUS_LABELS = {
  running: '运行中',
  waiting_recovery: '等待恢复',
  pending: '待启动',
  queued: '排队中',
  succeeded: '已完成',
  failed: '失败',
  canceled: '已取消',
  rate_limited: '限流任务',
  service_unavailable: '服务不可用',
  active_sessions: '活跃会话',
  total_tasks: '任务总数',
};
const GROUP_BLOCKING_STATUSES = new Set(['pending', 'queued', 'running', 'waiting_recovery']);
const USER_TAB_META = {
  members: ['成员目录', '管理管理员、普通用户和任务所有权范围。'],
  groups: ['分组策略', '控制团队并发额度和用户工作区隔离策略。'],
  git: ['Git 连接', '登记多用户 Git 凭据引用、仓库范围和连接状态。'],
  alerts: ['告警规则', '维护平台级告警条件和严重级别。'],
  ops: ['运维状态', '查看数据库、调度器、API 和容量健康。'],
};
const SETTINGS_TAB_META = {
  base: ['基础', '任务默认值'],
  auth: ['认证', 'Codex / API'],
  throughput: ['吞吐调度', '本地 Docker 并发'],
  recovery: ['恢复调度', '拥塞窗口'],
  governance: ['统计审计', '治理开关'],
};

function headers(extra = {}) {
  return {
    'Content-Type': 'application/json',
    'X-Codex-User': state.currentUser.name,
    'X-Codex-Role': state.currentUser.role,
    'X-Codex-Group': state.currentUser.group || 'default',
    ...extra,
  };
}

async function api(path, options = {}) {
  const signal = options.signal || (!options.method || options.method === 'GET' ? AbortSignal.timeout(20000) : undefined);
  const res = await fetch(path, { ...options, signal, headers: headers(options.headers || {}) });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function saveUser(user) {
  state.currentUser = user;
  localStorage.setItem('codexUser', JSON.stringify(user));
}

function envFromText(text) {
  const env = {};
  String(text || '').split('\n').map((line) => line.trim()).filter(Boolean).forEach((line) => {
    const idx = line.indexOf('=');
    if (idx > 0) env[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
  });
  return env;
}

function kvFromText(text) {
  const env = {};
  String(text || '').replace(/\n/g, ',').split(',').map((line) => line.trim()).filter(Boolean).forEach((line) => {
    const idx = line.indexOf('=');
    if (idx > 0) env[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
  });
  return env;
}

function runtime(task) { return (task.metadata && task.metadata.runtime) || {}; }
function workspace(task) { return (task.metadata && task.metadata.workspace) || {}; }
function owner(task) { return (task.metadata && task.metadata.user) || { name: 'admin', role: 'admin', group: 'platform' }; }
function gitAccount(task) {
  const account = task.metadata && task.metadata.git_account;
  return account && typeof account === 'object' ? account : {};
}
function commandOf(task) { return (task.metadata && task.metadata.command) || ''; }
function networkOf(task) { return (task.metadata && task.metadata.network) || {}; }
function canAdmin() { return state.currentUser.role === 'admin'; }

function fmtBytes(value) {
  const n = Number(value || 0);
  if (n >= 1073741824) return `${(n / 1073741824).toFixed(1)} GiB`;
  if (n >= 1048576) return `${(n / 1048576).toFixed(1)} MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${fmt.format(n)} B`;
}

function fmtTime(value) {
  if (!value) return '-';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false });
}

function fmtDuration(seconds) {
  const n = Math.max(0, Number(seconds || 0));
  if (n >= 3600) return `${(n / 3600).toFixed(1)}h`;
  if (n >= 60) return `${Math.round(n / 60)}m`;
  return `${Math.round(n)}s`;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
}

function setView(name, options = {}) {
  $$('.view').forEach((view) => view.classList.toggle('active', view.id === `view-${name}`));
  $$('[data-view]').forEach((btn) => {
    const active = btn.dataset.view === name;
    btn.classList.toggle('active', active);
    if (active) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  $('#current-page').textContent = { monitor: '运行总览', tasks: '控制台', storage: '存储空间', 'local-import': '导入本地任务', stats: '统计分析', audit: '审计记录', users: '成员与权限', settings: '平台设置' }[name] || '运行总览';
  if (name === 'monitor') { renderMonitorTable(); renderMonitorInsights(); }
  if (name === 'tasks') { renderTaskOwnerFilter(); renderTaskTable(); }
  if (name === 'stats') refreshStats().catch((err) => showDetail('统计刷新失败', err.message));
  if (name === 'audit' && !options.skipAuditRefresh) {
    renderAuditIndex();
    refreshPlatformAudit().catch((err) => showDetail('审计刷新失败', err.message));
  }
  if (name === 'users') refreshPlatformPanels().catch((err) => showDetail('管理数据刷新失败', err.message));
  if (name === 'settings') setSettingsTab(state.settingsTab);
  document.body.dataset.page = name;
  document.body.classList.remove('show-workspace-nav');
  $('#workspace-menu-toggle').setAttribute('aria-expanded','false');
  $('#workspace-nav-backdrop').hidden=true;
  if(['users','settings'].includes(name))$('#workspace-management').open=true;
  history.replaceState(null,'','#'+name);
  window.scrollTo(0,0);
  document.dispatchEvent(new CustomEvent('fleet:view', {detail:name}));
  const extraTitles = {orchestration:'项目工作台', projects:'项目与会话', prompts:'提示词库', terminal:'CLI 实时查看器', automations:'自动任务'};
  if (extraTitles[name]) $('#current-page').textContent = extraTitles[name];
}

function setUserTab(name) {
  state.userTab = USER_TAB_META[name] ? name : 'members';
  localStorage.setItem('codexUserTab', state.userTab);
  $$('[data-user-tab-target]').forEach((button) => {
    const active = button.dataset.userTabTarget === state.userTab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
    button.setAttribute('tabindex', active ? '0' : '-1');
  });
  $$('[data-user-tab-panel]').forEach((panel) => {
    const active = panel.dataset.userTabPanel === state.userTab;
    panel.classList.toggle('active', active);
    panel.hidden = !active;
  });
  const meta = USER_TAB_META[state.userTab] || USER_TAB_META.members;
  const copy = $('#user-hero-copy');
  if (copy) copy.textContent = meta[1];
  const active = $('#user-active-scope');
  if (active) active.textContent = meta[0];
}

function focusUserTab(name) {
  setUserTab(name);
  $(`[data-user-tab-target="${name}"]`)?.focus();
}

function setSettingsTab(name) {
  state.settingsTab = SETTINGS_TAB_META[name] ? name : 'base';
  localStorage.setItem('codexSettingsTab', state.settingsTab);
  $$('[data-settings-tab]').forEach((button) => {
    const active = button.dataset.settingsTab === state.settingsTab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
    button.setAttribute('tabindex', active ? '0' : '-1');
  });
  $$('[data-settings-panel]').forEach((panel) => {
    const active = panel.dataset.settingsPanel === state.settingsTab;
    panel.classList.toggle('active', active);
    panel.hidden = !active;
  });
}

function focusSettingsTab(name) {
  setSettingsTab(name);
  $(`[data-settings-tab="${name}"]`)?.focus();
}

function renderSelectUsers() {
  const users = state.users.length ? state.users : [{ name: 'admin', role: 'admin', group: 'platform' }];
  const active = $('#active-user');
  const ownerSelect = $('#task-owner');
  active.innerHTML = users.map((user) => `<option value="${escapeHtml(user.name)}">${escapeHtml(user.name)} · ${escapeHtml(user.role)}</option>`).join('');
  if (!users.some((user) => user.name === state.currentUser.name)) saveUser(users[0]);
  active.value = state.currentUser.name;
  ownerSelect.innerHTML = users.map((user) => `<option value="${escapeHtml(user.name)}">${escapeHtml(user.name)} · ${escapeHtml(user.group || 'default')}</option>`).join('');
  ownerSelect.value = canAdmin() ? state.currentUser.name : state.currentUser.name;
  ownerSelect.disabled = !canAdmin();
  const gitOwner = $('#git-owner');
  if (gitOwner) {
    gitOwner.innerHTML = users.map((user) => `<option value="${escapeHtml(user.name)}">${escapeHtml(user.name)} · ${escapeHtml(user.group || 'default')}</option>`).join('');
    gitOwner.value = state.currentUser.name;
    gitOwner.disabled = !canAdmin();
  }
  renderGitAccountSelects();
  renderWorkspacePreview();
}

function renderGitAccountSelects() {
  const options = ['<option value="">未绑定 Git 账号</option>'].concat((state.gitAccounts || []).map((account) => {
    const label = `${account.label || account.provider} · ${account.owner} · ${account.status}`;
    return `<option value="${escapeHtml(account.id)}">${escapeHtml(label)}</option>`;
  })).join('');
  ['#task-git-account', '#edit-git-account'].forEach((selector) => {
    const select = $(selector);
    if (!select) return;
    const current = select.value;
    select.innerHTML = options;
    if ([...select.options].some((option) => option.value === current)) select.value = current;
  });
}

function renderTaskOwnerFilter() {
  const select = $('#task-owner-filter');
  if (!select) return;
  const current = taskFilters.owner;
  const owners = [...new Set(state.tasks.map((task) => owner(task).name).filter(Boolean))].sort();
  select.innerHTML = '<option value="">全部用户</option>' + owners.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join('');
  select.value = owners.includes(current) ? current : '';
  taskFilters.owner = select.value;
}

async function loadConfig() {
  const cfg = await api('/api/config');
  state.config = cfg;
  state.settings = cfg.ui_settings || (await api('/api/settings')).settings;
  state.users = Array.isArray(state.settings.users) ? state.settings.users : [{ name: 'admin', role: 'admin', group: 'platform' }];
  const known = state.users.find((user) => user.name === state.currentUser.name);
  if (known) saveUser(known);
  renderSelectUsers();
  await refreshGitAccounts().catch(() => {});
  renderGitAccountSelects();
  window.CodexCatalog?.refresh();
  $('#cluster-meta').textContent = `${cfg.mode === 'simulator' ? '模拟环境 · 数据不代表真实上游负载' : cfg.mode} · ${cfg.namespace}`;
  $('#workspace-mode').textContent = cfg.mode === 'simulator' ? '模拟环境' : cfg.mode.toUpperCase();
  $('#command-input').value = state.settings.default_command || cfg.default_command;
  window.CodexCatalog.setValue('task-model', state.settings.default_model);
  $('#task-custom-model').closest('label').hidden = $('#task-model').value !== 'custom';
  window.CodexCatalog.tune('task-model', 'task-reasoning', true, state.settings.default_reasoning_effort);
  $('#task-fast-mode').checked = Boolean(state.settings.default_fast_mode);
  $('#task-auto-create').checked = Boolean(state.settings.auto_create_project_dir ?? true);
  $('#node-provision-mode').value = cfg.node_provision_mode || 'disabled';
  $('#node-provision-command').value = cfg.node_provision_command || '';
  const localImportEnabled = cfg.local_task_import_enabled && canAdmin();
  $('#local-import-nav').hidden = !localImportEnabled;
  $('#import-local-task-btn').hidden = !localImportEnabled;
  fillSettings(cfg, state.settings);
  await refreshAuth(false).catch(() => {});
}

function fillSettings(cfg, settings) {
  $('#settings-default-command').value = settings.default_command || cfg.default_command;
  window.CodexCatalog.setValue('settings-default-model', settings.default_model);
  window.CodexCatalog.tune('settings-default-model', 'settings-default-reasoning', true, settings.default_reasoning_effort);
  $('#settings-default-fast').checked = Boolean(settings.default_fast_mode);
  $('#settings-project-root').value = settings.default_project_root || cfg.workspace_root || '';
  $('#settings-user-root').value = settings.user_workspace_root || '';
  $('#settings-auto-create').checked = Boolean(settings.auto_create_project_dir ?? true);
  $('#settings-stats').checked = Boolean(settings.statistics_enabled);
  $('#settings-audit').checked = Boolean(settings.audit_enabled);
  $('#settings-users-enabled').checked = Boolean(settings.users_enabled ?? true);
  $('#settings-codex-enabled').checked = Boolean(settings.use_external_codex_config);
  $('#settings-codex-path').value = settings.external_codex_path || '';
  $('#settings-codex-mount').value = settings.codex_mount_path || '/root/.codex';
  $('#settings-api-monitor').checked = Boolean(settings.api_key_monitor_enabled ?? true);
  $('#settings-api-interval').value = settings.api_probe_interval || '5m';
  window.CodexCatalog.setValue('settings-api-model', settings.api_probe_model);
  $('#settings-mac-mode-row').hidden = cfg.mode !== 'local-mac';
  $('#settings-mac-mode').value = settings.local_mac_execution_mode || (settings.recovery_beast_mode ? 'beast' : 'normal');
  $('#settings-auto-recover').checked = Boolean(settings.auto_recover_enabled ?? true);
  $('#settings-beast-mode').checked = Boolean(settings.recovery_beast_mode ?? false);
  $('#settings-recover-delay').value = settings.recover_delay_seconds ?? 60;
  $('#settings-recovery-max-window').value = settings.recovery_max_window || 16;
  $('#settings-recovery-confirm').value = settings.recovery_confirm_seconds || 20;
  $('#settings-recovery-backoff').value = settings.recovery_backoff_seconds ?? 60;
  $('#settings-session-stall-timeout').value = settings.session_stall_timeout_seconds ?? cfg.session_stall_timeout_seconds ?? 300;
  $('#settings-local-docker-mode').checked = Boolean(settings.local_docker_mode ?? true);
  $('#settings-local-docker-row').hidden = ['local-mac', 'local-win'].includes(cfg.mode);
  $('#settings-throughput-title').textContent = cfg.mode === 'local-win' ? 'Windows Beast 吞吐调度' : '本地 Docker 吞吐调度';
  $('#settings-throughput-sched').checked = Boolean(settings.throughput_scheduler_enabled ?? true);
  $('#settings-keep-one-running').checked = Boolean(settings.local_keep_one_running ?? true);
  $('#settings-throughput-beast').checked = Boolean(settings.throughput_beast_mode ?? false);
  $('#settings-throughput-max').value = settings.throughput_max_concurrent ?? 8;
  $('#settings-throughput-min').value = settings.throughput_min_concurrent ?? 1;
  $('#settings-throughput-probe').value = settings.throughput_probe_interval ?? 5;
  $('#settings-stats-window').value = settings.stats_window || '5m';
  $('#stats-window').value = settings.stats_window || '5m';
  $('#config-dump').textContent = JSON.stringify(cfg, null, 2);
  renderSettingsSummary(cfg, settings);
  renderMacWorkerStatus(cfg);
  $('#settings-form').querySelectorAll('input,select,button').forEach((el) => {
    const isNavigation = Boolean(el.dataset.settingsTab);
    el.disabled = !canAdmin() && !isNavigation;
  });
  if (cfg.mode === 'local-win') {
    ['#settings-auto-recover', '#settings-beast-mode', '#settings-throughput-sched', '#settings-throughput-beast'].forEach((selector) => {
      const control = $(selector);
      if (control) control.disabled = true;
    });
  }
  setSettingsDirty(false);
  renderSchedulerMode(settings.throughput_beast_mode ? 'beast' : 'normal', cfg.mode === 'local-win');
}

function renderSchedulerMode(mode, locked = false) {
  $$('[data-scheduler-mode]').forEach((button) => {
    button.classList.toggle('active', button.dataset.schedulerMode === mode);
    button.setAttribute('aria-pressed', button.dataset.schedulerMode === mode ? 'true' : 'false');
    button.disabled = !canAdmin() || locked;
    button.title = locked ? 'Windows 本地版固定使用 Beast 模式' : `切换到${button.textContent}`;
  });
}

async function setSchedulerMode(mode) {
  try {
    const data = await api('/api/scheduler-mode', { method: 'POST', body: JSON.stringify({ mode }) });
    state.settings.local_mac_execution_mode = data.mode;
    state.settings.recovery_beast_mode = data.mode === 'beast';
    state.settings.throughput_beast_mode = data.mode === 'beast';
    renderSchedulerMode(data.mode, Boolean(data.locked));
    await refreshMetrics();
  } catch (err) {
    showDetail('调度模式切换失败', err.message);
  }
}

function renderMacWorkerStatus(cfg) {
  const root = $('#mac-worker-status');
  if (!root) return;
  if (cfg.mode !== 'local-mac') {
    root.hidden = true;
    root.innerHTML = '';
    return;
  }
  const worker = cfg.mac_worker || {};
  root.hidden = false;
  root.innerHTML = renderSettingsSummaryItems([
    ['Mac Worker', worker.ok ? (worker.upgrade_required ? 'needs upgrade' : 'online') : 'offline', worker.mock ? 'mock mode' : 'native process', worker.upgrade_required ? 'warn' : worker.ok ? 'recovery' : 'warn'],
    ['运行账号', worker.worker_user || '-', worker.platform || 'unknown platform', 'mode'],
    ['活动任务', worker.active_tasks || 0, worker.socket || '-', 'model'],
  ]) + (worker.upgrade_required && canAdmin() ? '<div class="mac-worker-upgrade"><span>当前 Worker 不支持临时授权新目录。</span><button id="mac-worker-upgrade" class="primary" type="button">升级并重启 Worker</button></div>' : '');
  const upgrade = $('#mac-worker-upgrade');
  if (upgrade) upgrade.onclick = upgradeMacWorker;
}

async function refreshMacWorker() {
  if (state.config?.mode !== 'local-mac') return;
  const data = await api('/api/mac-worker');
  state.config.mac_worker = data.worker || {};
  renderMacWorkerStatus(state.config);
}

async function upgradeMacWorker() {
  const button = $('#mac-worker-upgrade');
  if (button) setBusy(button, true);
  try {
    const result = await api('/api/mac-worker/upgrade', { method: 'POST', body: '{}' });
    state.config.mac_worker = result.worker || {};
    renderMacWorkerStatus(state.config);
    showDetail('Mac Worker 已升级', 'Worker 已重启，可以重新选择任意本地项目目录。');
  } catch (err) {
    showDetail('Mac Worker 升级失败', err.message);
  } finally {
    if (button?.isConnected) setBusy(button, false);
  }
}

function renderSettingsSummaryItems(items) {
  return items.map(([label, value, sub, tone]) => `<div class="settings-summary-item ${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(sub)}</small></div>`).join('');
}

function renderSettingsSummary(cfg, settings) {
  const root = $('#settings-summary-strip');
  if (!root) return;
  const command = settings.default_command || cfg.default_command || '-';
  const auth = cfg.auth || {};
  const items = [
    ['运行模式', cfg.mode || '-', cfg.namespace || 'namespace', 'mode'],
    ['默认模型', settings.default_model || 'gpt-5.6-luna', command.includes('codex exec') ? 'exec' : 'custom command', 'model'],
    ['API 监测', (settings.api_key_monitor_enabled ?? true) ? 'on' : 'off', settings.api_probe_interval || '5m', (settings.api_key_monitor_enabled ?? true) ? 'ok' : 'muted'],
    ['自动恢复', (settings.auto_recover_enabled ?? true) ? 'on' : 'off', settings.recovery_beast_mode ? 'beast mode' : `window ${settings.recovery_max_window || 16}`, settings.recovery_beast_mode ? 'warn' : 'recovery'],
    ['外部 Codex', settings.use_external_codex_config ? 'enabled' : 'off', settings.external_codex_path ? 'path configured' : 'default', settings.use_external_codex_config ? 'auth' : 'muted'],
    ['认证状态', auth.ok ? 'ok' : (auth.configured ? 'check' : 'missing'), auth.source || auth.provider || '-', auth.ok ? 'ok' : 'warn'],
  ];
  root.innerHTML = renderSettingsSummaryItems(items);
}

async function refreshAuth(runProbe = false) {
  const model = $('#settings-api-model')?.value || state.settings?.api_probe_model || 'gpt-5.6-luna';
  const data = runProbe ? await api('/api/auth-probe', { method: 'POST', body: JSON.stringify({ model }) }) : await api('/api/auth-status');
  const auth = data.auth || {};
  $('#auth-state').textContent = auth.ok ? '可用' : '不可用';
  $('#auth-state').className = auth.ok ? 'auth-ok' : 'auth-bad';
  renderAuthDetail(auth, model);
}

function renderAuthDetail(auth, fallbackModel) {
  const target = $('#auth-detail');
  if (!target) return;
  const providerLine = [auth.provider || '-', auth.base_url || ''].filter(Boolean).join(' · ');
  const rows = [
    ['配置', auth.configured ? '已配置' : '未配置', auth.configured ? 'ok' : 'warn'],
    ['来源', auth.source || 'missing', ''],
    ['凭据', auth.masked || '未配置', auth.auth_file ? 'ok' : 'warn'],
    ['模型', auth.model_name || auth.model || fallbackModel || '-', ''],
    ['Provider', providerLine || '-', ''],
    ['HTTP', auth.http_status ? String(auth.http_status) : '-', auth.ok ? 'ok' : 'warn'],
    ['耗时', auth.duration_seconds != null ? `${Number(auth.duration_seconds).toFixed(2)}s` : '-', ''],
    ['最近检测', auth.last_check_at || '-', ''],
  ];
  const detail = rows.map(([label, value, tone]) => `<div class="${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
  const error = auth.last_error ? `<div class="auth-error"><span>错误</span><strong>${escapeHtml(auth.last_error)}</strong></div>` : '';
  target.innerHTML = `<div class="auth-status-grid">${detail}</div>${error}`;
}

async function refreshMetrics() {
  const data = await api('/api/metrics');
  state.metrics = data;
  const sched = data.recovery_scheduler || {};
  $('#scheduler-pill').textContent = `恢复窗口 ${Number(sched.cwnd || 1).toFixed(1)} · ${sched.state || 'idle'}`;
  const auth = data.auth_probe || {};
  const healthPill = $('#monitor-health-pill');
  if (healthPill) {
    healthPill.textContent = `${auth.http_status ? `API ${auth.http_status}` : auth.ok ? '配置已检测 · API 未探测' : 'API 待检查'}`;
    healthPill.className = `scheduler-pill ${auth.ok ? 'ok' : 'warn'}`;
  }
  renderKpis(data);
  renderMonitorInsights();
  renderAlerts(data);
}

function renderKpis(data) {
  const disk = data.disk || {};
  const speed = data.task_speed || {};
  const rootFree = disk.root && !disk.root.error ? `${Math.round((disk.root.free_ratio || 0) * 100)}%` : '-';
  const cards = [
    ['正在执行', data.running || 0, '当前运行中的任务', 'accent'],
    ['等待恢复', data.waiting_recovery || 0, '需要关注的恢复队列', 'warning'],
    ['已完成', data.status_counts?.succeeded || 0, `近 5 分钟 ${speed.completion_rate_per_min || 0} 个 / 分钟`, 'success'],
    ['任务总数', data.total_tasks || state.tasks.length || 0, `根盘可用空间 ${rootFree}`, 'neutral'],
  ];
  $('#kpi-grid').innerHTML = renderKpiCards(cards);
}

function renderKpiCards(cards) {
  const tones = ['accent', 'warning', 'success', 'cyan', 'violet', 'neutral'];
  return cards.map(([label, value, detail, requestedTone], index) => {
    const tone = requestedTone || tones[index % tones.length];
    return `<div class="kpi tone-${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(detail)}</small></div>`;
  }).join('');
}

function renderAlerts(data) {
  const generated = [];
  if ((data.rate_limited || 0) > 0) generated.push({ severity: 'critical', message: '检测到 429 限流任务，调度窗口应回退。', status: 'active' });
  if ((data.service_unavailable || 0) > 0) generated.push({ severity: 'warning', message: '上游 502/503 不稳定，建议保持低并发。', status: 'active' });
  if ((data.waiting_recovery || 0) > 0) generated.push({ severity: 'info', message: `${data.waiting_recovery} 个任务等待恢复。`, status: 'active' });
  const sched = data.recovery_scheduler || {};
  if (sched.state === 'no_api') generated.push({ severity: 'critical', message: 'API 探测不可用，自动恢复暂停。', status: 'active' });
  const alerts = [...(state.alertEvents || []), ...generated];
  $('#alert-count').textContent = alerts.length;
  if (!alerts.length) {
    $('#alerts').innerHTML = '<div class="alert ok"><strong>ok</strong><span>当前没有需要处理的告警。</span></div>';
    return;
  }
  $('#alerts').innerHTML = alerts.map((alert) => `<div class="alert ${escapeHtml(alert.severity || 'info')}" data-id="${escapeHtml(alert.id || '')}"><strong>${escapeHtml(alert.severity || 'info')}</strong><span>${escapeHtml(alert.message || '')}<small>${escapeHtml(alert.status || 'active')}</small></span>${alert.id && alert.status !== 'acknowledged' ? '<button class="ack-alert" type="button">确认</button>' : ''}</div>`).join('');
  $('#alerts').querySelectorAll('button.ack-alert').forEach((button) => button.onclick = async () => {
    const id = button.closest('[data-id]')?.dataset.id;
    if (!id) return;
    await api(`/api/alerts/${id}/ack`, { method: 'POST' });
    await refreshPlatformPanels();
  });
}

async function refreshTasks() {
  const user = state.currentUser.name;
  const data = await api('/api/tasks?limit=500');
  if (user !== state.currentUser.name) return;
  state.tasks = data.tasks || [];
  $('#summary').textContent = `${state.tasks.length} 个任务`;
  if ($('#view-monitor').classList.contains('active')) { renderMonitorTable(); renderMonitorInsights(); }
  if ($('#view-tasks').classList.contains('active')) { renderTaskOwnerFilter(); renderTaskTable(); }
  if ($('#view-audit').classList.contains('active')) renderAuditIndex();
}

function statusBadge(status) { return `<span class="status ${escapeHtml(status)}">${escapeHtml(STATUS_LABELS[status] || status)}</span>`; }

function badge(value, tone = '') {
  const text = value || '-';
  const cls = String(tone || text).toLowerCase().replace(/[^a-z0-9_-]+/g, '-');
  return `<span class="badge ${escapeHtml(cls)}">${escapeHtml(text)}</span>`;
}

function httpBadge(status) {
  const value = status || '-';
  const code = Number(value);
  let tone = 'muted';
  if (code === 429 || code === 401 || code === 403) tone = 'critical';
  else if (code >= 500) tone = 'warning';
  else if (code >= 200 && code < 300) tone = 'configured';
  return badge(value, tone);
}

function secretBadge(account) {
  if (account.secret_ref) return badge('secret configured', 'configured');
  return badge('missing secret', 'missing_secret');
}

function taskActionPolicy(task) { return TASK_ACTIONS[task.status] || { start: false, stop: false, edit: false, delete: false }; }
function canStartTask(task) { return Boolean(taskActionPolicy(task).start); }
function canStopTask(task) { return Boolean(taskActionPolicy(task).stop); }
function canEditTask(task) { return Boolean(taskActionPolicy(task).edit); }
function canDeleteTask(task) { return Boolean(taskActionPolicy(task).delete); }
function actionLabel(task, action) {
  if (action === 'start') return task.status === 'waiting_recovery' ? '恢复' : '启动';
  if (action === 'stop') return task.status === 'running' ? '停止' : '取消';
  return action;
}

function actionTitle(task, action) {
  const label = actionLabel(task, action);
  const allowed = action === 'start' ? canStartTask(task)
    : action === 'stop' ? canStopTask(task)
      : action === 'edit' ? canEditTask(task)
        : action === 'delete' ? canDeleteTask(task)
          : true;
  if (allowed) return `${label}任务`;
  if (action === 'start') return '当前状态不能启动或恢复';
  if (action === 'stop') return '当前状态不能停止或取消';
  if (action === 'edit') return '运行中任务不能编辑提示词';
  if (action === 'delete') return '当前用户无权删除该任务';
  return '当前操作不可用';
}

function actionButton(label, cls, disabled = false, title = '') {
  return `<button class="${cls}" type="button" ${disabled ? 'disabled' : ''} ${title ? `title="${escapeHtml(title)}"` : ''}>${label}</button>`;
}

function monitorSeverity(task) {
  const code = Number(task.last_http_status || 0);
  if (code === 429) return 100;
  if (code === 401 || code === 403) return 95;
  if (code >= 500) return 90;
  if (task.status === 'failed') return 80;
  if (task.status === 'waiting_recovery') return 70;
  if (task.status === 'running') return 40;
  if (task.status === 'queued' || task.status === 'pending') return 30;
  return 0;
}

function isProblemTask(task) {
  return monitorSeverity(task) >= 70;
}

function renderMonitorInsights() {
  const root = $('#monitor-insights');
  if (!root) return;
  const data = state.metrics || {};
  const speed = data.task_speed || {};
  const diskIo = data.disk_io || {};
  const sched = data.recovery_scheduler || {};
  const auth = data.auth_probe || {};
  const counts = taskCounts();
  const running = state.tasks.filter((task) => task.status === 'running').length;
  const recoverable = state.tasks.filter((task) => task.status === 'waiting_recovery').length;
  const problemCount = state.tasks.filter(isProblemTask).length;
  const traffic = state.tasks.reduce((acc, task) => {
    const rt = runtime(task);
    acc.rx += Number(rt.traffic_rx_bytes || 0);
    acc.tx += Number(rt.traffic_tx_bytes || 0);
    return acc;
  }, { rx: 0, tx: 0 });
  const cards = [
    ['API', auth.ok ? '可用' : '需检查', `${auth.provider || 'provider'} · ${auth.http_status || '-'}`, auth.ok ? 'ok' : 'warn'],
    ['调度窗口', Number(sched.cwnd || 0).toFixed(1), `ssthresh ${Number(sched.ssthresh || 0).toFixed(1)} · max ${sched.max_window || '-'}`, sched.state === 'no_api' ? 'critical' : 'accent'],
    ['任务流速', `${Number(speed.completion_rate_per_min || 0).toFixed(2)}/min`, `${speed.completed_sample_size || 0} completed · ${speed.failed_recent_5m || 0} failed`, 'violet'],
    ['运行压力', `${running}/${counts.total || 0}`, `${recoverable} recovery · ${problemCount} alerts`, problemCount ? 'warn' : 'teal'],
    ['网络累计', `${fmtBytes(traffic.rx)} / ${fmtBytes(traffic.tx)}`, 'rx / tx', 'cyan'],
    ['磁盘写入', `${fmtBytes(diskIo.write_bytes_per_sec || 0)}/s`, `${fmtBytes(diskIo.write_bytes || 0)} total`, 'pink'],
  ];
  root.innerHTML = cards.map(([label, value, sub, tone]) => `<div class="monitor-insight ${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(sub)}</small></div>`).join('');
}

function renderMonitorTable() {
  const problemCount = state.tasks.filter(isProblemTask).length;
  const problemCountEl = $('#monitor-problem-count');
  if (problemCountEl) problemCountEl.textContent = `${problemCount} 异常`;
  const problemToggle = $('#monitor-problem-only');
  if (problemToggle) problemToggle.checked = state.monitorProblemOnly;
  const monitorTasks = state.tasks
    .filter((task) => (!state.monitorProblemOnly || isProblemTask(task)) && `${task.title} ${task.prompt} ${task.id}`.toLowerCase().includes(state.monitorQuery))
    .sort((a, b) => monitorSeverity(b) - monitorSeverity(a) || String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  const grid = $('#monitor-grid');
  if (!grid) return;
  if (!monitorTasks.length) {
    const filtered = state.monitorProblemOnly || state.monitorQuery;
    grid.innerHTML = `<div class="tv-empty"><strong>${filtered ? '没有匹配的任务' : '开始你的第一个任务'}</strong><p>${filtered ? '调整搜索关键词或关闭异常筛选。' : '将目标写成任务，执行进展将在这里展示。'}</p>${filtered ? '' : '<button class="primary" data-create-task type="button">＋ 创建任务</button>'}</div>`;
    return;
  }
  const markup = monitorTasks.map((task) => {
    const rt = runtime(task);
    const git = gitAccount(task);
    const busy = busyTasks.has(task.id);
    const stopLabel = actionLabel(task, 'stop');
    const isProblem = isProblemTask(task);
    const isBeast = task.metadata && task.metadata.runtime && task.metadata.runtime.recovery_restarting;
    const cardClass = [isProblem ? 'problem' : '', isBeast ? 'beast' : ''].filter(Boolean).join(' ');
    const tokens = (rt.tokens || 0);
    const traffic = `${fmtBytes(rt.traffic_rx_bytes || 0)} / ${fmtBytes(rt.traffic_tx_bytes || 0)}`;
    const modelName = (task.metadata || {}).model_name || (task.metadata || {}).model || '-';
    const httpDisplay = task.last_http_status ? `<span class="tv-metric-value ${task.last_http_status >= 400 ? 'red' : ''}">${task.last_http_status}</span>` : '<span class="tv-metric-value">-</span>';

    return `<div class="tv-card ${cardClass}" data-id="${task.id}">
      <div class="tv-screen">
        <div class="tv-header">
          <div class="tv-status-dot ${task.status}"></div>
          <span class="tv-title" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}</span>
          ${statusBadge(task.status)}
        </div>
        <p class="tv-prompt" title="${escapeHtml(task.prompt)}">${escapeHtml(task.prompt)}</p>
        <div class="tv-metrics">
          <div class="tv-metric"><span class="tv-metric-label">tokens</span><span class="tv-metric-value ${tokens > 0 ? 'accent' : ''}">${fmtCompact(tokens)}</span></div>
          <div class="tv-metric"><span class="tv-metric-label">rx/tx</span><span class="tv-metric-value">${traffic}</span></div>
          <div class="tv-metric"><span class="tv-metric-label">model</span><span class="tv-metric-value">${escapeHtml(modelName)}</span></div>
          <div class="tv-metric"><span class="tv-metric-label">http</span>${httpDisplay}</div>
        </div>
      </div>
      <div class="tv-footer">
        <span class="tv-footer-meta">${escapeHtml(owner(task).name)} · ${fmtTime(task.updated_at)}</span>
        <div class="tv-actions">
          ${canStartTask(task) ? `<button data-action="start" data-id="${task.id}" class="ok" ${busy ? 'disabled' : ''}>${task.status === 'waiting_recovery' ? '恢复' : '启动'}</button>` : ''}
          <button data-action="stop" data-id="${task.id}" ${busy || !canStopTask(task) ? 'disabled' : ''} title="${actionTitle(task, 'stop')}">${stopLabel}</button>
          <button data-action="delete" data-id="${task.id}" class="danger" ${busy || !canDeleteTask(task) ? 'disabled' : ''} title="${actionTitle(task, 'delete')}">删除</button>
          <button data-action="terminal" data-id="${task.id}" class="terminal-launch">❯_ 查看 CLI</button>
          <button data-action="logs" data-id="${task.id}" ${busy ? 'disabled' : ''}>日志</button>
        </div>
      </div>
    </div>`;
  }).join('');
  // Keep unchanged cards (and focused controls) in place across polling cycles.
  const template = document.createElement('template');
  template.innerHTML = markup;
  const existing = new Map(Array.from(grid.children).map((card) => [card.dataset.id, card]));
  const active = document.activeElement;
  const focusedId = active?.dataset.id;
  const focusedAction = active?.dataset.action;
  const restoreFocus = grid.contains(active);
  const next = Array.from(template.content.children).map((card) => {
    const old = existing.get(card.dataset.id);
    return old && old.outerHTML === card.outerHTML ? old : card;
  });
  next.forEach((card, index) => { if (grid.children[index] !== card) grid.insertBefore(card, grid.children[index] || null); });
  const keep = new Set(next);
  Array.from(grid.children).forEach((card) => { if (!keep.has(card)) card.remove(); });
  if (restoreFocus && !grid.contains(active)) {
    Array.from(grid.querySelectorAll('[data-action]')).find((button) => button.dataset.id === focusedId && button.dataset.action === focusedAction)?.focus({ preventScroll: true });
  }

}

function fmtCompact(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
}

function taskCounts() {
  return state.tasks.reduce((acc, task) => {
    acc[task.status] = (acc[task.status] || 0) + 1;
    acc.total += 1;
    return acc;
  }, { total: 0 });
}

function renderTaskSummaryStrip() {
  const root = $('#task-summary-strip');
  if (!root) return;
  const counts = taskCounts();
  const traffic = state.tasks.reduce((acc, task) => {
    const rt = runtime(task);
    acc.rx += Number(rt.traffic_rx_bytes || 0);
    acc.tx += Number(rt.traffic_tx_bytes || 0);
    return acc;
  }, { rx: 0, tx: 0 });
  const items = [
    ['全部', counts.total || 0, 'total', ''],
    ['运行', counts.running || 0, 'running', 'running'],
    ['待恢复', counts.waiting_recovery || 0, 'waiting_recovery', 'waiting_recovery'],
    ['可启动', counts.pending || 0, 'pending', 'pending'],
    ['排队', counts.queued || 0, 'queued', 'queued'],
    ['失败', counts.failed || 0, 'failed', 'failed'],
    ['网络', `${fmtBytes(traffic.rx)} / ${fmtBytes(traffic.tx)}`, 'network', null],
  ];
  root.innerHTML = items.map(([label, value, tone, status]) => {
    const clickable = status !== null;
    const active = clickable && taskFilters.status === status;
    const attrs = clickable ? ` role="button" tabindex="0" data-status="${escapeHtml(status)}" title="按${escapeHtml(label)}筛选任务"` : '';
    return `<div class="task-summary-item ${escapeHtml(tone)} ${active ? 'active' : ''}"${attrs}><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`;
  }).join('');
  root.querySelectorAll('[data-status]').forEach((item) => {
    item.onclick = () => applyTaskStatusFilter(item.dataset.status || '');
    item.onkeydown = (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      applyTaskStatusFilter(item.dataset.status || '');
    };
  });
}

function applyTaskStatusFilter(status) {
  taskFilters.status = status || '';
  const select = $('#task-status-filter');
  if (select) select.value = taskFilters.status;
  renderTaskTable();
}

function taskMatchesFilters(task) {
  const query = taskFilters.query.trim().toLowerCase();
  if (taskFilters.status && task.status !== taskFilters.status) return false;
  if (taskFilters.owner && owner(task).name !== taskFilters.owner) return false;
  if (!query) return true;
  const ws = workspace(task);
  const git = gitAccount(task);
  const haystack = [
    task.title,
    task.id,
    task.status,
    task.prompt,
    owner(task).name,
    owner(task).group,
    ws.project_dir,
    git.label,
    git.provider,
    git.repo_scope,
  ].map((value) => String(value || '').toLowerCase()).join('\n');
  return haystack.includes(query);
}

function taskSortValue(task, key) {
  if (key === 'severity') return monitorSeverity(task);
  if (key === 'updated') return new Date(task.updated_at || 0).getTime() || 0;
  if (key === 'status') return task.status || '';
  if (key === 'owner') return owner(task).name || '';
  if (key === 'title') return task.title || '';
  return '';
}

function sortedFilteredTasks() {
  const [key, direction] = String(taskFilters.sort || 'updated_desc').split('_');
  const desc = direction === 'desc';
  return state.tasks.filter(taskMatchesFilters).sort((a, b) => {
    const av = taskSortValue(a, key);
    const bv = taskSortValue(b, key);
    if (typeof av === 'number' && typeof bv === 'number') return desc ? bv - av : av - bv;
    const result = String(av).localeCompare(String(bv), 'zh-CN');
    return desc ? -result : result;
  });
}

function renderTaskTable() {
  renderTaskSummaryStrip();
  const sortSelect = $('#task-sort-filter');
  if (sortSelect && sortSelect.value !== taskFilters.sort) sortSelect.value = taskFilters.sort;
  const filteredTasks = sortedFilteredTasks();
  const count = $('#task-filter-count');
  if (count) count.textContent = `${filteredTasks.length} / ${state.tasks.length}`;
  const rows = filteredTasks.map((task) => {
    const ws = workspace(task);
    const git = gitAccount(task);
    const rt = runtime(task);
    const gitText = git.id ? `${escapeHtml(git.label || git.provider)}<small>${escapeHtml(git.owner || '-')} · ${escapeHtml(git.status || '-')}</small>` : '-';
    const busy = busyTasks.has(task.id);
    const startLabel = actionLabel(task, 'start');
    const stopLabel = actionLabel(task, 'stop');
    const traffic = `${fmtBytes(rt.traffic_rx_bytes)} / ${fmtBytes(rt.traffic_tx_bytes)}`;
    const projectPath = ws.project_dir || '-';
    const projectName = projectPath.split(/[\\/]/).filter(Boolean).slice(-2).join('/') || projectPath;
    return `<tr data-id="${task.id}" class="${busy ? 'row-busy' : ''}">
      <td>${statusBadge(task.status)}</td>
      <td class="task-main"><strong>${escapeHtml(task.title)}</strong><small class="task-path" title="${escapeHtml(projectPath)}">${escapeHtml(projectName)}</small><small title="${escapeHtml(task.id)}">${escapeHtml(task.id.slice(0, 8))} · ${traffic}</small></td>
      <td>${escapeHtml(owner(task).name)}<small>${escapeHtml(owner(task).group || 'default')}</small>${git.id ? `<small>${gitText}</small>` : ''}</td>
      <td>${fmtTime(task.updated_at)}</td>
      <td><div class="row-actions">${actionButton(startLabel, 'start', busy || !canStartTask(task), actionTitle(task, 'start'))}${actionButton(stopLabel, 'stop', busy || !canStopTask(task), actionTitle(task, 'stop'))}${actionButton('编辑', 'edit', busy || !canEditTask(task), actionTitle(task, 'edit'))}${actionButton('❯_ CLI', 'terminal-launch', busy, '查看实时终端')}${actionButton('日志', 'logs', busy, '查看任务日志')}${actionButton('审计', 'audit', busy, '查看任务审计')}${actionButton('删除', 'delete danger', busy || !canDeleteTask(task), actionTitle(task, 'delete'))}</div></td>
    </tr>`;
  }).join('');
  $('#task-table').innerHTML = `<thead><tr><th>状态</th><th>任务 / 工作目录</th><th>用户</th><th>更新时间</th><th>操作</th></tr></thead><tbody>${rows || '<tr><td colspan="5" class="empty-cell">没有匹配任务</td></tr>'}</tbody>`;
  bindRowActions($('#task-table'));
}

function taskByRow(button) {
  const id = button.closest('[data-id]')?.dataset.id;
  return state.tasks.find((task) => task.id === id);
}

function setBusy(button, busy) {
  button.disabled = busy;
  button.classList.toggle('busy', busy);
}

function setSettingsSaveState(text, tone = '') {
  const el = $('#settings-save-state');
  if (!el) return;
  el.textContent = text;
  el.className = `save-state ${tone}`.trim();
}

function setSettingsDirty(dirty) {
  state.settingsDirty = Boolean(dirty);
  setSettingsSaveState(dirty ? '有未保存修改' : '未修改', dirty ? 'dirty' : '');
}

function setTaskBusy(taskId, busy) {
  if (!taskId) return;
  if (busy) busyTasks.add(taskId);
  else busyTasks.delete(taskId);
  renderMonitorTable();
  renderTaskTable();
}

function csvCell(value) {
  return `"${String(value ?? '').replace(/"/g, '""')}"`;
}

function exportFilteredTasks() {
  const rows = sortedFilteredTasks();
  const headers = ['id', 'title', 'status', 'owner', 'group', 'git', 'workspace', 'http_status', 'updated_at'];
  const csvRows = [headers.map(csvCell).join(',')].concat(rows.map((task) => {
    const taskOwner = owner(task);
    const git = gitAccount(task);
    const ws = workspace(task);
    return [
      task.id,
      task.title,
      task.status,
      taskOwner.name,
      taskOwner.group || 'default',
      git.id ? `${git.label || git.provider} / ${git.status || '-'}` : '',
      ws.project_dir || ws.host_path || '',
      task.last_http_status || '',
      task.updated_at || '',
    ].map(csvCell).join(',');
  }));
  const blob = new Blob([csvRows.join('\n')], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `codex-tasks-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function bindRowActions(root) {
  root.querySelectorAll('button.start').forEach((button) => button.onclick = () => runTaskAction(button, 'start'));
  root.querySelectorAll('button.stop').forEach((button) => button.onclick = () => runTaskAction(button, 'stop'));
  root.querySelectorAll('button.delete').forEach((button) => button.onclick = () => deleteTask(button));
  root.querySelectorAll('button.terminal-launch').forEach((button) => button.onclick = () => terminalViewer.open(taskByRow(button)));
  root.querySelectorAll('button.logs').forEach((button) => button.onclick = () => showLogs(taskByRow(button)));
  root.querySelectorAll('button.audit').forEach((button) => button.onclick = () => showTaskAudit(taskByRow(button)));
  root.querySelectorAll('button.edit').forEach((button) => button.onclick = () => openEdit(taskByRow(button)));
}

async function refreshAfterMutation(context) {
  try {
    await refreshAll(true);
  } catch (err) {
    showDetail(`${context}已提交，刷新失败`, err.message);
  }
}

async function runTaskAction(button, action) {
  const task = taskByRow(button);
  if (!task) return;
  if (action === 'start' && !canStartTask(task)) return;
  if (action === 'stop' && !canStopTask(task)) return;
  const label = actionLabel(task, action);
  const confirmed = await confirmRun({
    ...confirmDetailsFromTask(task, label),
    message: action === 'start' ? '该操作会创建或恢复运行实例，请确认任务上下文。' : '该操作会改变任务运行状态，请确认任务上下文。',
  });
  if (!confirmed) return;
  setBusy(button, true);
  setTaskBusy(task.id, true);
  try {
    await api(`/api/tasks/${task.id}/${action}`, { method: 'POST', body: JSON.stringify({ reason: 'operator' }) });
  } catch (err) {
    showDetail(`${label}失败`, err.message);
    return;
  } finally {
    setTaskBusy(task.id, false);
    setBusy(button, false);
  }
  await refreshAfterMutation(label);
}

function taskFromActionTarget(value) {
  if (!value) return null;
  if (typeof value === 'string') return state.tasks.find((task) => task.id === value) || null;
  if (value.id && value.status) return value;
  return taskByRow(value);
}

async function deleteTask(button) {
  const task = taskFromActionTarget(button);
  if (!task || !canDeleteTask(task)) return;
  const confirmed = await confirmRun({
    ...confirmDetailsFromTask(task, '删除'),
    heading: '删除任务',
    id: task.id,
    status: task.status,
    message: '删除会移除任务记录；如果任务仍在运行，系统会先提交停止操作。请确认目标任务无误。',
    approveLabel: '删除任务',
    danger: true,
  });
  if (!confirmed) return;
  if (typeof button !== 'string') setBusy(button, true);
  setTaskBusy(task.id, true);
  try {
    await api(`/api/tasks/${task.id}`, { method: 'DELETE' });
  } catch (err) {
    showDetail('删除失败', err.message);
    return;
  } finally {
    setTaskBusy(task.id, false);
    if (typeof button !== 'string') setBusy(button, false);
  }
  await refreshAfterMutation('删除');
}

async function showLogs(task) {
  task = taskFromActionTarget(task);
  if (task) sessionConsole.open(task);
}

async function refreshTerminal() {
  return sessionConsole.refresh();
}

async function continueTerminalTask(event) {
  event.preventDefault();
  const taskId = state.terminalTaskId;
  const prompt = $('#terminal-prompt').value.trim();
  if (!taskId || !prompt) return;
  const submit = event.currentTarget.querySelector('button[type="submit"]');
  setBusy(submit, true);
  try {
    const result = await api(`/api/tasks/${taskId}/continue`, { method: 'POST', body: JSON.stringify({ prompt }) });
    sessionConsole.open(result.task);
    $('#terminal-title').textContent = result.task.title;
    $('#terminal-prompt').value = '';
    await refreshAfterMutation('继续任务');
    await refreshTerminal();
  } catch (err) {
    showDetail('继续任务失败', err.message);
  } finally {
    setBusy(submit, false);
  }
}

function eventText(events) {
  return (events || []).map((ev) => `${ev.timestamp} [${ev.level || ev.type}] ${ev.type || 'log'} ${ev.message}`).join('\n') || 'no events';
}

function showDetail(title, text, summary = []) {
  $('#detail-title').textContent = title;
  const logTable = $('#detail-log-table');
  if (logTable) {
    logTable.hidden = true;
    logTable.innerHTML = '';
  }
  const summaryEl = $('#detail-summary');
  if (summaryEl) {
    const rows = (summary || []).filter(([, value]) => value !== undefined && value !== null && value !== '');
    summaryEl.hidden = !rows.length;
    summaryEl.innerHTML = rows.map(([label, value]) => `<div><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
  }
  $('#detail-text').textContent = text || '';
  $('#detail-dialog').showModal();
}

function logLevelTone(level) {
  const value = String(level || '').toLowerCase();
  if (['error', 'critical', 'failed'].includes(value)) return 'critical';
  if (['warning', 'warn'].includes(value)) return 'warning';
  if (['success', 'ok', 'info'].includes(value)) return 'configured';
  return 'info';
}

function showLogDetail(task, events) {
  const rows = Array.isArray(events) ? events : [];
  const errors = rows.filter((ev) => logLevelTone(ev.level || ev.type) === 'critical').length;
  const warnings = rows.filter((ev) => logLevelTone(ev.level || ev.type) === 'warning').length;
  const httpHits = rows.filter((ev) => ev.http_status || /\b(401|403|429|50\d)\b/.test(String(ev.message || ''))).length;
  const summary = [
    ['任务', task.title || task.id],
    ['事件数', rows.length],
    ['错误', errors],
    ['警告', warnings],
    ['HTTP 线索', httpHits],
    ['更新时间', fmtTime(task.updated_at)],
  ];
  showDetail(`${task.title} 日志`, eventText(rows), summary);
  const logTable = $('#detail-log-table');
  if (!logTable) return;
  logTable.hidden = false;
  const tableRows = rows.map((ev, index) => {
    const level = ev.level || ev.type || 'log';
    const type = ev.type || '-';
    const http = ev.http_status || '-';
    return `<tr><td>${index + 1}</td><td>${escapeHtml(ev.timestamp || '-')}</td><td>${badge(level, logLevelTone(level))}</td><td>${escapeHtml(type)}</td><td>${escapeHtml(http)}</td><td>${escapeHtml(ev.message || '')}</td></tr>`;
  }).join('');
  logTable.innerHTML = `<div class="table-wrap detail-log-wrap"><table class="detail-log-grid"><thead><tr><th>#</th><th>时间</th><th>级别</th><th>事件</th><th>HTTP</th><th>消息</th></tr></thead><tbody>${tableRows || '<tr><td colspan="6" class="empty-cell">暂无日志事件</td></tr>'}</tbody></table></div>`;
}

function runConfirmRows(details) {
  const rows = details.rows || [
    ['动作', details.action],
    ['任务', details.title],
    ['ID', details.id],
    ['状态', details.status],
    ['用户', `${details.user || '-'} / ${details.group || 'default'}`],
    ['模型', details.model || '-'],
    ['工作目录', details.workspace || '自动创建用户隔离目录'],
    ['Git', details.git || '未绑定'],
    ['网络', details.network || '-'],
    ['命令', details.command || '-'],
  ];
  return rows.filter(([, value]) => value !== undefined && value !== null && value !== '').map(([key, value]) => `<dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value)}</dd>`).join('');
}

function confirmRun(details) {
  const dialog = $('#run-confirm-dialog');
  if (!dialog) return Promise.resolve(false);
  $('#run-confirm-title').textContent = details.heading || '确认运行';
  $('#run-confirm-message').textContent = details.message || '该操作会创建或恢复运行实例，请确认上下文无误。';
  $('#run-confirm-details').innerHTML = runConfirmRows(details);
  const approve = $('#run-confirm-approve');
  const cancel = $('#run-confirm-cancel');
  approve.textContent = details.approveLabel || '确认执行';
  approve.classList.toggle('danger', Boolean(details.danger));
  dialog.returnValue = '';
  return new Promise((resolve) => {
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      approve.onclick = null;
      cancel.onclick = null;
      dialog.onclose = null;
      approve.classList.remove('danger');
      resolve(ok);
    };
    approve.onclick = () => {
      dialog.close('approve');
      finish(true);
    };
    cancel.onclick = () => {
      dialog.close('cancel');
      finish(false);
    };
    dialog.onclose = () => finish(dialog.returnValue === 'approve');
    dialog.showModal();
    cancel.focus();
  });
}

function confirmDetailsFromTask(task, label) {
  const ws = workspace(task);
  const net = networkOf(task);
  const git = gitAccount(task);
  const taskOwner = owner(task);
  return {
    heading: `${label}任务`,
    action: label,
    title: task.title || task.id,
    user: taskOwner.name,
    group: taskOwner.group || 'default',
    model: (task.metadata || {}).model_name || (task.metadata || {}).model || '-',
    workspace: ws.project_dir || ws.host_path || '',
    git: git.id ? `${git.label || git.provider} / ${git.status || '-'}` : '',
    network: `${net.mode || '-'}${net.proxy ? ` / ${net.proxy}` : ''}`,
    command: commandOf(task),
    approveLabel: `${label}任务`,
  };
}

function confirmDetailsFromPayload(payload) {
  return {
    heading: '创建并启动任务',
    action: '创建并启动',
    title: payload.title,
    user: payload.user?.name,
    group: payload.user?.group || 'default',
    model: payload.model,
    workspace: payload.workspace?.project_dir || '',
    git: payload.git_account_id || '',
    network: `${payload.network?.mode || '-'}${payload.network?.proxy ? ` / ${payload.network.proxy}` : ''}`,
    command: payload.command,
    approveLabel: '创建并启动',
  };
}

function confirmDangerAction({ heading, message, action, rows, approveLabel }) {
  return confirmRun({
    heading,
    message,
    action,
    rows: [['动作', action], ...rows],
    approveLabel,
    danger: true,
  });
}

function openEdit(task) {
  if (!task) return;
  const form = $('#edit-form');
  const taskOwner = owner(task);
  const ws = workspace(task);
  const git = gitAccount(task);
  const rt = runtime(task);
  const context = [
    ['状态', task.status || '-'],
    ['任务 ID', task.id || '-'],
    ['用户', `${taskOwner.name || '-'} / ${taskOwner.group || 'default'}`],
    ['模型', (task.metadata || {}).model_name || (task.metadata || {}).model || '-'],
    ['工作目录', ws.project_dir || ws.host_path || '-'],
    ['Git', git.id ? `${git.label || git.provider} / ${git.status || '-'}` : '未绑定'],
    ['网络', `${fmtBytes(rt.traffic_rx_bytes)} / ${fmtBytes(rt.traffic_tx_bytes)}`],
    ['更新时间', fmtTime(task.updated_at)],
  ];
  const contextEl = $('#edit-context');
  if (contextEl) {
    contextEl.innerHTML = context.map(([label, value]) => `<div><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
  }
  form.elements.id.value = task.id;
  form.elements.title.value = task.title || '';
  form.elements.prompt.value = task.prompt || '';
  form.elements.command.value = commandOf(task);
  renderGitAccountSelects();
  form.elements.git_account_id.value = gitAccount(task).id || '';
  $('#edit-dialog').showModal();
}

async function saveEdit(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (!form.reportValidity()) return;
  const submit = form.querySelector('button.primary');
  setBusy(submit, true);
  const payload = {
    title: form.elements.title.value,
    prompt: form.elements.prompt.value,
    command: form.elements.command.value,
    git_account_id: form.elements.git_account_id.value,
  };
  try {
    await api(`/api/tasks/${form.elements.id.value}`, { method: 'PATCH', body: JSON.stringify(payload) });
    $('#edit-dialog').close();
  } catch (err) {
    showDetail('保存失败', err.message);
    return;
  } finally {
    setBusy(submit, false);
  }
  await refreshAfterMutation('保存');
}

function selectedOwnerPayload(ownerName) {
  const user = state.users.find((item) => item.name === ownerName) || state.currentUser;
  return { name: user.name, role: user.role || 'user', group: user.group || 'default' };
}

function renderWorkspacePreview() {
  const root = $('#workspace-preview');
  if (!root) return;
  const ownerName = $('#task-owner')?.value || state.currentUser.name;
  const selectedUser = selectedOwnerPayload(ownerName);
  const selectedGroup = (state.groups || []).find((group) => group.name === selectedUser.group) || {};
  const settings = state.settings || {};
  const cfg = state.config || {};
  const defaultRoot = settings.default_project_root || cfg.workspace_root || 'workspace root';
  const groupRoot = selectedGroup.workspace_root || '';
  const userRoot = settings.user_workspace_root || `${defaultRoot}/users`;
  const rootLabel = groupRoot ? groupRoot : `${userRoot}/${selectedUser.name}`;
  const projectDir = ($('#project-dir')?.value || '').trim();
  const autoCreate = Boolean($('#task-auto-create')?.checked);
  const pathLabel = projectDir || (autoCreate ? `${rootLabel}/<auto task directory>` : rootLabel);
  root.innerHTML = `<span>工作区预估</span><strong>${escapeHtml(pathLabel)}</strong><small>${escapeHtml(selectedUser.name)} / ${escapeHtml(selectedUser.group || 'default')} · ${groupRoot ? 'group root' : 'user isolated root'} · ${autoCreate ? 'auto create' : 'manual only'}</small>`;
}

function openTaskComposer() {
  const option = $('#task-terminal-mode option[value="pty"]');
  const win = state.config?.mode === 'local-win';
  option.disabled = win && !state.config?.windows_terminal_available;
  option.textContent = win ? (option.disabled ? '原生终端（需安装 pywinpty）' : 'Windows ConPTY 原生终端') : '原生 PTY 终端';
  if (option.disabled && $('#task-terminal-mode').value === 'pty') {
    $('#task-terminal-mode').value = '';
    $('#task-terminal-mode').dispatchEvent(new Event('change'));
  }
  setView('tasks');
  if (!$('#task-create-dialog').open) $('#task-create-dialog').showModal();
}

async function submitTaskForm(event, startImmediately = false) {
  event.preventDefault();
  const form = $('#task-form');
  if (!form.reportValidity()) return;
  const submit = startImmediately ? $('#create-and-start') : form.querySelector('button.primary');
  setBusy(submit, true);
  const fd = new FormData(form);
  const selModel = fd.get('model');
  const customModel = fd.get('custom_model');
  const effectiveModel = (selModel === 'custom' && customModel && customModel.trim()) ? customModel.trim() : selModel;
  if (selModel === 'custom' && !customModel) {
    showDetail('模型错误', '选择了自定义模型但未输入模型名称');
    setBusy(submit, false);
    return;
  }
  const payload = {
    title: fd.get('title'),
    prompt: fd.get('prompt'),
    command: fd.get('command'),
    terminal_mode: fd.get('terminal_mode') === 'pty',
    auto_continue_goal: fd.get('terminal_mode') !== 'pty' && fd.get('auto_continue_goal') === 'on',
    model: effectiveModel,
    reasoning_effort: fd.get('reasoning_effort') || 'high',
    fast_mode: fd.get('fast_mode') === 'on',
    git_account_id: fd.get('git_account_id') || '',
    start_immediately: startImmediately,
    user: selectedOwnerPayload(fd.get('owner') || state.currentUser.name),
    workspace: { project_dir: fd.get('project_dir'), auto_create: $('#task-auto-create').checked },
    network: { mode: fd.get('network_mode'), proxy: fd.get('proxy'), env: envFromText(fd.get('env') || '') },
    node: { provision_mode: fd.get('node_provision_mode'), provision_command: fd.get('node_provision_command'), selector: kvFromText(fd.get('node_selector') || '') },
    cpu_limit: fd.get('cpu_limit'),
    memory_limit: fd.get('memory_limit'),
  };
  try {
    if (startImmediately) {
      const confirmed = await confirmRun(confirmDetailsFromPayload(payload));
      if (!confirmed) return;
    }
    await api('/api/tasks', { method: 'POST', body: JSON.stringify(payload) });
    form.reset();
    $('#task-auto-goal').disabled = false;
    $('#task-create-dialog').close();
    await loadConfig();
  } catch (err) {
    showDetail('创建失败', err.message);
    return;
  } finally {
    setBusy(submit, false);
  }
  await refreshAfterMutation(startImmediately ? '创建并启动' : '创建');
}

async function refreshStats() {
  const windowValue = $('#stats-window').value;
  let data;
  try {
    data = await api(`/api/stats?window=${encodeURIComponent(windowValue)}`);
  } catch (err) {
    renderStatsError(err);
    return;
  }
  renderStatsCards(data);
  renderStatsQuality(data);
  drawStats(data);
  renderStatsTables(data);
  renderStatsSampleTable(data);
  renderStatsDetailTables(data);
}

function renderStatsError(err) {
  const message = err?.message || '统计接口请求失败';
  const banner = $('#stats-quality-banner');
  if (banner) {
    banner.className = 'stats-quality-banner warn';
    banner.innerHTML = `<strong>统计刷新失败</strong><span>${escapeHtml(message)}</span>`;
  }
  $('#stats-summary').innerHTML = '';
  $('#stats-chart-pills').innerHTML = '';
  renderEmptyChart('#stats-chart', 'stats unavailable');
  ['#throughput-chart', '#task-speed-chart', '#network-chart', '#disk-chart', '#status-distribution-chart'].forEach((selector) => renderEmptyChart(selector, 'stats unavailable'));
  ['#stats-sample-table', '#throughput-table', '#network-table', '#disk-table', '#task-metrics-table'].forEach((selector) => {
    const target = $(selector);
    if (target) target.innerHTML = '';
  });
  ['#throughput-meta', '#network-meta', '#disk-meta', '#task-metrics-meta'].forEach((selector) => {
    const target = $(selector);
    if (target) target.innerHTML = '';
  });
}

function renderStatsCards(data) {
  const summary = data.summary || {};
  const diskIo = summary.disk_io || {};
  const speed = summary.task_speed || {};
  const series = data.series || [];
  const cards = [
    ['状态', data.enabled ? '已启用' : '默认关闭', data.data_quality || 'stats', data.enabled ? 'success' : 'neutral'],
    ['完成速率', `${speed.completion_rate_per_min || 0}/min`, 'last 5m', 'green'],
    ['平均耗时', fmtDuration(speed.avg_completed_duration_seconds), `${speed.completed_sample_size || 0} samples`, 'violet'],
    ['运行耗时', fmtDuration(speed.avg_running_duration_seconds), `${speed.running_sample_size || 0} running`, 'amber'],
    ['实时吞吐', `${fmtBytes((series.at(-1) || {}).throughput_bytes_per_sec || 0)}/s`, 'latest', 'blue'],
    ['磁盘写入', `${fmtBytes(diskIo.write_bytes_per_sec || 0)}/s`, `${fmtBytes(diskIo.write_bytes || 0)} total`, 'rose'],
  ];
  $('#stats-summary').innerHTML = renderKpiCards(cards);
}

function drawStats(data) {
  const series = data.series || [];
  if (!data.enabled) {
    renderEmptyChart('#stats-chart', 'statistics disabled');
    $('#stats-chart-pills').innerHTML = '';
    return;
  }
  const lines = [
    { key: 'throughput_bytes_per_sec', label: '吞吐', color: SERIES_COLORS.throughput, format: (v) => `${fmtBytes(v)}/s`, fill: true },
    { key: 'traffic_rx_bytes_per_sec', label: 'RX', color: SERIES_COLORS.rx, format: (v) => `${fmtBytes(v)}/s` },
    { key: 'traffic_tx_bytes_per_sec', label: 'TX', color: SERIES_COLORS.tx, format: (v) => `${fmtBytes(v)}/s` },
    { key: 'ssd_write_bytes_per_sec', label: '磁盘写入', color: SERIES_COLORS.disk, format: (v) => `${fmtBytes(v)}/s`, dash: '7 5' },
  ];
  const latest = series.at(-1) || {};
  $('#stats-chart-pills').innerHTML = lines.map((line) => {
    const value = Number(latest[line.key] || 0);
    return `<span class="chart-pill"><i style="background:${line.color};color:${line.color}"></i>${escapeHtml(line.label)} <strong>${escapeHtml(line.format(value))}</strong></span>`;
  }).join('');
  renderInteractiveChart('#stats-chart', series, lines, { width: 960, height: 320, top: 18, bottom: 32, yFormat: (v) => `${fmtBytes(v)}/s`, footerExtra: data.data_quality || '' });
}

function table(headers, rows) {
  return `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.join('') || `<tr><td colspan="${headers.length}" class="empty-cell">暂无数据</td></tr>`}</tbody>`;
}

function renderStatsQuality(data) {
  const banner = $('#stats-quality-banner');
  if (!banner) return;
  const sampleCount = (data.series || []).length;
  const quality = data.enabled ? (data.data_quality || 'sampled') : 'disabled';
  const tone = quality === 'sampled' ? 'ok' : quality === 'insufficient_history' ? 'warn' : 'muted';
  const label = quality === 'sampled' ? '采样稳定' : quality === 'insufficient_history' ? '采样不足' : '统计关闭';
  const detail = quality === 'insufficient_history'
    ? '当前窗口历史样本较少，速率和峰值会随下一轮采样收敛。'
    : quality === 'sampled'
      ? '当前窗口已形成连续采样，图表、表格和峰值可用于判断趋势。'
      : '统计采集未启用，图表和明细表只显示空状态。';
  banner.className = `stats-quality-banner ${tone}`;
  banner.innerHTML = `<strong>${escapeHtml(label)}</strong><span>${escapeHtml(data.window || '-')} · ${fmt.format(sampleCount)} samples · ${escapeHtml(detail)}</span>`;
}

function renderStatsMeta(selector, items) {
  const target = $(selector);
  if (!target) return;
  target.innerHTML = items.map(([label, value, tone = '']) => `<div class="${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
}

function fmtChartTime(ts) {
  if (!ts) return '-';
  const date = new Date(Number(ts) * 1000);
  return Number.isNaN(date.getTime()) ? String(ts) : date.toLocaleString('zh-CN', { hour12: false });
}

function shortChartTime(ts) {
  const full = fmtChartTime(ts);
  return full.includes(' ') ? full.split(' ').at(-1) : full;
}

function compactValue(value) {
  const n = Number(value || 0);
  if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}K`;
  return String(Math.round(n * 10) / 10);
}

function placeTooltip(tooltip, svg, svgX, clientY) {
  const container = tooltip.parentElement;
  const svgRect = svg.getBoundingClientRect();
  const containerRect = container.getBoundingClientRect();
  const box = svg.viewBox.baseVal;
  const viewWidth = box && box.width ? box.width : svgRect.width;
  const matrix = svg.getScreenCTM();
  let renderedX;
  if (matrix) {
    const point = svg.createSVGPoint();
    point.x = svgX;
    point.y = 0;
    renderedX = point.matrixTransform(matrix).x - containerRect.left;
  } else {
    renderedX = svgRect.left - containerRect.left + (svgX / Math.max(viewWidth, 1)) * svgRect.width;
  }
  const renderedY = clientY - containerRect.top;
  const tooltipRect = tooltip.getBoundingClientRect();
  const margin = 12;
  const rightSide = renderedX + 16;
  const leftSide = renderedX - tooltipRect.width - 16;
  const left = rightSide + tooltipRect.width <= container.clientWidth - margin ? rightSide : Math.max(margin, leftSide);
  const top = Math.min(container.clientHeight - tooltipRect.height - margin, Math.max(margin, renderedY - tooltipRect.height / 2));
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

function clearChartBindings(svg) {
  if (svg && svg._chartAbort) {
    svg._chartAbort.abort();
    svg._chartAbort = null;
  }
  const tooltip = svg?.closest('.stats-chart-shell, .stat-card')?.querySelector('.chart-tooltip');
  if (tooltip) tooltip.classList.remove('show');
}

function renderEmptyChart(selector, message) {
  const svg = $(selector);
  if (!svg) return;
  clearChartBindings(svg);
  const box = svg.viewBox.baseVal;
  const width = box && box.width ? box.width : 420;
  const height = box && box.height ? box.height : 150;
  svg.innerHTML = `<rect x="0" y="0" width="${width}" height="${height}" class="chart-bg"></rect><text x="${width / 2}" y="${height / 2}" text-anchor="middle" class="chart-label">${escapeHtml(message)}</text>`;
}

function chartPoint(series, idx, key, maxValue, dims) {
  const x = dims.left + idx * ((dims.width - dims.left - dims.right) / Math.max(series.length - 1, 1));
  const y = dims.height - dims.bottom - (Number(series[idx]?.[key] || 0) / maxValue) * (dims.height - dims.top - dims.bottom);
  return { x, y };
}

function svgPointer(svg, event) {
  const rect = svg.getBoundingClientRect();
  const matrix = svg.getScreenCTM();
  if (matrix) {
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const local = point.matrixTransform(matrix.inverse());
    return { x: local.x, y: local.y };
  }
  const box = svg.viewBox.baseVal;
  const width = box && box.width ? box.width : rect.width;
  const height = box && box.height ? box.height : rect.height;
  return {
    x: ((event.clientX - rect.left) / Math.max(rect.width, 1)) * width,
    y: ((event.clientY - rect.top) / Math.max(rect.height, 1)) * height,
  };
}

function chartSmoothPath(points, tension = 0.28) {
  if (!points.length) return '';
  if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  const parts = [`M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`];
  for (let index = 0; index < points.length - 1; index += 1) {
    const current = points[index];
    const next = points[index + 1];
    const previous = points[index - 1] || current;
    const after = points[index + 2] || next;
    const cp1x = current.x + (next.x - previous.x) * tension;
    const low = Math.min(current.y, next.y), high = Math.max(current.y, next.y);
    const cp1y = Math.max(low, Math.min(high, current.y + (next.y - previous.y) * tension));
    const cp2x = next.x - (after.x - current.x) * tension;
    const cp2y = Math.max(low, Math.min(high, next.y - (after.y - current.y) * tension));
    parts.push(`C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${next.x.toFixed(1)} ${next.y.toFixed(1)}`);
  }
  return parts.join(' ');
}

function renderInteractiveChart(selector, series, lines, options = {}) {
  const svg = $(selector);
  if (!svg) return;
  const width = options.width || 420;
  const height = options.height || 150;
  const dims = {
    width,
    height,
    left: options.left || (width > 500 ? 56 : 42),
    right: options.right || 18,
    top: options.top || (width > 500 ? 38 : 30),
    bottom: options.bottom || (width > 500 ? 34 : 24),
  };
  const cleanSeries = (series || []).filter(Boolean);
  if (!cleanSeries.length) {
    renderEmptyChart(selector, '暂无统计采样');
    return;
  }
  const palette = [SERIES_COLORS.throughput, SERIES_COLORS.rx, SERIES_COLORS.tx, SERIES_COLORS.disk];
  const maxValue = Math.max(1, ...cleanSeries.flatMap((p) => lines.map((line) => Number(p[line.key] || 0))));
  const plotWidth = width - dims.left - dims.right;
  const plotHeight = height - dims.top - dims.bottom;
  const safeId = selector.replace(/[^a-z0-9_-]+/gi, '-');
  const defs = `<defs>${lines.map((line, index) => {
    const color = line.color || palette[index % palette.length];
    return `<linearGradient id="chart-fill-${safeId}-${index}" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" style="stop-color:${color}" stop-opacity=".22"></stop><stop offset="100%" style="stop-color:${color}" stop-opacity="0"></stop></linearGradient>`;
  }).join('')}</defs>`;
  const yTicks = [0, .25, .5, .75, 1].map((ratio) => {
    const y = height - dims.bottom - ratio * plotHeight;
    const value = maxValue * ratio;
    const label = options.yFormat ? options.yFormat(value) : compactValue(value);
    return `<line x1="${dims.left}" y1="${y.toFixed(1)}" x2="${width - dims.right}" y2="${y.toFixed(1)}" class="chart-grid"></line><text x="${dims.left - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="chart-axis">${escapeHtml(label)}</text>`;
  }).join('');
  const xTickIndexes = [...new Set([0, Math.floor((cleanSeries.length - 1) / 2), cleanSeries.length - 1])];
  const xTicks = xTickIndexes.map((idx) => {
    const point = chartPoint(cleanSeries, idx, lines[0].key, maxValue, dims);
    return `<text x="${point.x.toFixed(1)}" y="${height - 8}" text-anchor="${idx === 0 ? 'start' : idx === cleanSeries.length - 1 ? 'end' : 'middle'}" class="chart-axis">${escapeHtml(shortChartTime(cleanSeries[idx].ts))}</text>`;
  }).join('');
  const lineMarkup = lines.map((line, index) => {
    const color = line.color || palette[index % palette.length];
    const pointList = cleanSeries.map((_, idx) => chartPoint(cleanSeries, idx, line.key, maxValue, dims));
    const first = pointList[0];
    const last = pointList.at(-1);
    const path = chartSmoothPath(pointList, line.tension ?? .32);
    const area = line.fill ? `<path d="${path} L ${last.x.toFixed(1)} ${(height - dims.bottom).toFixed(1)} L ${first.x.toFixed(1)} ${(height - dims.bottom).toFixed(1)} Z" class="chart-area" fill="url(#chart-fill-${safeId}-${index})"></path>` : '';
    return `${area}<path d="${path}" class="chart-series" style="stroke:${color};stroke-dasharray:${line.dash || 'none'}"></path>${pointList.length === 1 ? `<circle cx="${last.x}" cy="${last.y}" r="3" style="fill:${color}"></circle>` : ''}`;
  }).join('');
  const legend = options.showLegend ? lines.map((line, index) => {
    const color = line.color || palette[index % palette.length];
    const latest = cleanSeries.at(-1) || {};
    const format = line.format || ((v) => compactValue(v));
    return `<g transform="translate(${dims.left + index * (width > 500 ? 138 : 102)},${width > 500 ? 20 : 17})"><circle cx="0" cy="0" r="4" style="fill:${color}"></circle><text x="9" y="4" class="chart-label">${escapeHtml(line.label)}</text><text x="9" y="19" class="chart-axis">${escapeHtml(format(Number(latest[line.key] || 0)))}</text></g>`;
  }).join('') : '';
  const hitWidth = Math.max(12, plotWidth / Math.max(cleanSeries.length, 1));
  const title = options.title ? `<text x="${width - dims.right}" y="${width > 500 ? 22 : 18}" text-anchor="end" class="chart-title">${escapeHtml(options.title)}</text>` : '';
  const hoverDots = lines.map((line, index) => `<circle class="chart-hover-dot" data-key="${escapeHtml(line.key)}" r="${width > 500 ? 5 : 4}" style="fill:${line.color || palette[index % palette.length]}"></circle>`).join('');
  svg.innerHTML = `${defs}<rect x="0" y="0" width="${width}" height="${height}" class="chart-bg"></rect><rect x="${dims.left}" y="${dims.top}" width="${plotWidth}" height="${plotHeight}" class="chart-plot"></rect>${title}<g>${yTicks}${xTicks}</g>${lineMarkup}${legend}<rect class="chart-x-band" style="fill:var(--accent)" fill-opacity="0.07" x="${dims.left}" y="${dims.top}" width="${hitWidth.toFixed(1)}" height="${plotHeight}"></rect><line class="chart-hover-line" x1="${dims.left}" y1="${dims.top}" x2="${dims.left}" y2="${height - dims.bottom}"></line><text class="chart-crosshair-label" x="${dims.left}" y="${height - dims.bottom + 18}" text-anchor="middle"></text>${hoverDots}<rect class="chart-hit-surface" x="${dims.left}" y="${dims.top}" width="${plotWidth}" height="${plotHeight}" fill="transparent"></rect>`;
  bindChartTooltip(svg, cleanSeries, lines, dims, maxValue, { showShare: Boolean(options.showShare), hitWidth, footerExtra: options.footerExtra || '' });
}

function ensureChartTooltip(svg) {
  const container = svg.closest('.stats-chart-shell, .stat-card') || svg.parentElement;
  let tooltip = container.querySelector('.chart-tooltip');
  if (!tooltip) {
    tooltip = document.createElement('div');
    tooltip.className = 'chart-tooltip';
    container.appendChild(tooltip);
  }
  return tooltip;
}

function bindChartTooltip(svg, series, lines, dims, maxValue, options = {}) {
  clearChartBindings(svg);
  const controller = new AbortController();
  svg._chartAbort = controller;
  const tooltip = ensureChartTooltip(svg);
  const hoverLine = svg.querySelector('.chart-hover-line');
  const hoverBand = svg.querySelector('.chart-x-band');
  const hoverLabel = svg.querySelector('.chart-crosshair-label');
  const hoverDots = Array.from(svg.querySelectorAll('.chart-hover-dot'));
  const plotWidth = dims.width - dims.left - dims.right;
  const hide = () => {
    tooltip.classList.remove('show');
    if (hoverLine) hoverLine.style.opacity = 0;
    if (hoverBand) hoverBand.style.opacity = 0;
    if (hoverLabel) hoverLabel.style.opacity = 0;
    hoverDots.forEach((dot) => { dot.style.opacity = 0; });
  };
  const showAt = (event) => {
    const pointer = svgPointer(svg, event);
    const outside = pointer.x < dims.left || pointer.x > dims.width - dims.right || pointer.y < dims.top || pointer.y > dims.height - dims.bottom;
    if (outside) {
      hide();
      return;
    }
    const ratio = (pointer.x - dims.left) / Math.max(plotWidth, 1);
    const idx = Math.max(0, Math.min(series.length - 1, Math.round(ratio * (series.length - 1))));
    const sample = series[idx] || {};
    const x = chartPoint(series, idx, lines[0].key, maxValue || 1, dims).x;
    if (hoverLine) {
      hoverLine.setAttribute('x1', x.toFixed(1));
      hoverLine.setAttribute('x2', x.toFixed(1));
      hoverLine.style.opacity = 1;
    }
    if (hoverBand) {
      hoverBand.setAttribute('x', (x - (options.hitWidth || 12) / 2).toFixed(1));
      hoverBand.style.opacity = 1;
    }
    if (hoverLabel) {
      hoverLabel.setAttribute('x', x.toFixed(1));
      hoverLabel.textContent = shortChartTime(sample.ts);
      hoverLabel.style.opacity = 1;
    }
    hoverDots.forEach((dot, dotIndex) => {
      const line = lines[dotIndex];
      if (!line) return;
      const point = chartPoint(series, idx, line.key, maxValue || 1, dims);
      dot.setAttribute('cx', point.x.toFixed(1));
      dot.setAttribute('cy', point.y.toFixed(1));
      dot.style.opacity = 1;
    });
    const total = lines.reduce((sum, line) => sum + Math.max(0, Number(sample[line.key] || 0)), 0);
    const rows = lines.map((line) => {
      const value = Number(sample[line.key] || 0);
      const format = line.format || ((v) => compactValue(v));
      const share = options.showShare && total > 0 ? ` · ${((Math.max(0, value) / total) * 100).toFixed(1)}%` : '';
      return `<div><span style="background:${line.color || SERIES_COLORS.throughput}"></span><strong>${escapeHtml(line.label)}</strong><em>${escapeHtml(format(value))}${share}</em></div>`;
    }).join('');
    const footer = [`采样点 ${idx + 1} / ${series.length}`, options.footerExtra].filter(Boolean).join(' · ');
    tooltip.innerHTML = `<header>${escapeHtml(fmtChartTime(sample.ts))}</header>${rows}<footer>${escapeHtml(footer)}</footer>`;
    tooltip.classList.add('show');
    placeTooltip(tooltip, svg, x, event.clientY);
  };
  hide();
  svg.addEventListener('pointermove', showAt, { signal: controller.signal });
  svg.addEventListener('pointerleave', hide, { signal: controller.signal });
}

function renderMiniChart(selector, series, lines) {
  renderInteractiveChart(selector, series, lines, { width: 420, height: 150, top: 18, bottom: 25, left: 44 });
}

function polarPoint(cx, cy, radius, angle) {
  return {
    x: cx + radius * Math.cos(angle),
    y: cy + radius * Math.sin(angle),
  };
}

function donutPath(cx, cy, outerRadius, innerRadius, startAngle, endAngle) {
  const large = endAngle - startAngle > Math.PI ? 1 : 0;
  const outerStart = polarPoint(cx, cy, outerRadius, startAngle);
  const outerEnd = polarPoint(cx, cy, outerRadius, endAngle);
  const innerStart = polarPoint(cx, cy, innerRadius, endAngle);
  const innerEnd = polarPoint(cx, cy, innerRadius, startAngle);
  return [
    `M ${outerStart.x.toFixed(2)} ${outerStart.y.toFixed(2)}`,
    `A ${outerRadius} ${outerRadius} 0 ${large} 1 ${outerEnd.x.toFixed(2)} ${outerEnd.y.toFixed(2)}`,
    `L ${innerStart.x.toFixed(2)} ${innerStart.y.toFixed(2)}`,
    `A ${innerRadius} ${innerRadius} 0 ${large} 0 ${innerEnd.x.toFixed(2)} ${innerEnd.y.toFixed(2)}`,
    'Z',
  ].join(' ');
}

function renderStatusDistribution(data) {
  const svg = $('#status-distribution-chart');
  if (!svg) return;
  clearChartBindings(svg);
  const detail = $('#status-distribution-detail');
  const counts = (data.summary || {}).status_counts || {};
  const entries = Object.entries(counts).filter(([, value]) => Number(value || 0) > 0);
  const total = entries.reduce((sum, [, value]) => sum + Number(value || 0), 0);
  $('#status-distribution-value').textContent = `${fmt.format(total)} tasks`;
  if (!total) {
    renderEmptyChart('#status-distribution-chart', '暂无任务状态');
    if (detail) detail.innerHTML = '<div class="empty compact-empty">暂无任务状态</div>';
    return;
  }
  const colors = {
    running: 'var(--chart-1)',
    waiting_recovery: 'var(--amber)',
    pending: 'var(--muted)',
    queued: 'var(--chart-3)',
    succeeded: 'var(--green)',
    failed: 'var(--red)',
    canceled: 'var(--border-bright)',
  };
  const sortedEntries = entries.sort((a, b) => Number(b[1] || 0) - Number(a[1] || 0));
  let angle = -Math.PI / 2;
  const cx = 88;
  const cy = 76;
  const outer = 54;
  const inner = 31;
  const slices = sortedEntries.map(([status, value]) => {
    const count = Number(value || 0);
    const nextAngle = angle + (count / total) * Math.PI * 2;
    const path = donutPath(cx, cy, outer, inner, angle, nextAngle);
    angle = nextAngle;
    return `<path class="donut-slice" data-status="${escapeHtml(status)}" data-count="${count}" data-total="${total}" d="${path}" data-color="${colors[status] || 'var(--muted)'}" style="fill:${colors[status] || 'var(--muted)'}"></path>`;
  }).join('');
  const legend = sortedEntries.slice(0, 6).map(([status, value], index) => {
    const color = colors[status] || 'var(--muted)';
    const x = 168 + (index % 2) * 118;
    const y = 40 + Math.floor(index / 2) * 24;
    const pct = total ? ((Number(value || 0) / total) * 100).toFixed(0) : '0';
    return `<g transform="translate(${x},${y})"><circle cx="0" cy="0" r="4" style="fill:${color}"></circle><text x="9" y="4" class="chart-label">${escapeHtml(STATUS_LABELS[status] || status)} ${escapeHtml(value)}</text><text x="9" y="18" class="chart-axis">${pct}%</text></g>`;
  }).join('');
  svg.innerHTML = `<rect x="0" y="0" width="420" height="150" class="chart-bg"></rect>${slices}<circle cx="${cx}" cy="${cy}" r="${inner - 2}" style="fill:var(--panel)"></circle><text x="${cx}" y="${cy - 2}" text-anchor="middle" class="chart-title">${fmt.format(total)}</text><text x="${cx}" y="${cy + 15}" text-anchor="middle" class="chart-axis">tasks</text>${legend}`;
  if (detail) {
    detail.innerHTML = sortedEntries.map(([status, value]) => {
      const count = Number(value || 0);
      const pct = total ? (count / total) * 100 : 0;
      const color = colors[status] || 'var(--muted)';
      return `<div class="status-detail-row" data-status="${escapeHtml(status)}"><span><i style="background:${color}"></i>${escapeHtml(STATUS_LABELS[status] || status)}</span><strong>${fmt.format(count)}</strong><em>${pct.toFixed(1)}%</em><b style="--bar:${pct.toFixed(2)}%;--bar-color:${color}"></b></div>`;
    }).join('');
  }
  const tooltip = ensureChartTooltip(svg);
  const controller = new AbortController();
  svg._chartAbort = controller;
  svg.querySelectorAll('.donut-slice').forEach((slice) => {
    slice.setAttribute('tabindex', '0');
    slice.setAttribute('role', 'img');
    slice.setAttribute('aria-label', `${STATUS_LABELS[slice.dataset.status] || slice.dataset.status}: ${fmt.format(Number(slice.dataset.count || 0))}`);
    const showSlice = (event) => {
      const status = slice.dataset.status || '-';
      const count = Number(slice.dataset.count || 0);
      const pct = total ? ((count / total) * 100).toFixed(1) : '0.0';
      const color = slice.dataset.color || 'var(--muted)';
      tooltip.innerHTML = `<header>任务状态</header><div><span style="background:${color}"></span><strong>${escapeHtml(STATUS_LABELS[status] || status)}</strong><em>${fmt.format(count)} · ${pct}%</em></div>`;
      tooltip.classList.add('show');
      const rect = slice.getBoundingClientRect();
      const clientX = event.clientX || rect.left + rect.width / 2;
      const clientY = event.clientY || rect.top + rect.height / 2;
      const pointer = svgPointer(svg, { clientX, clientY });
      placeTooltip(tooltip, svg, pointer.x, clientY);
    };
    slice.addEventListener('pointermove', showSlice, { signal: controller.signal });
    slice.addEventListener('focus', showSlice, { signal: controller.signal });
    slice.addEventListener('pointerleave', () => tooltip.classList.remove('show'), { signal: controller.signal });
    slice.addEventListener('blur', () => tooltip.classList.remove('show'), { signal: controller.signal });
  });
  svg.addEventListener('pointerleave', () => tooltip.classList.remove('show'), { signal: controller.signal });
}

function renderStatsTables(data) {
  const series = data.series || [];
  const latest = series.at(-1) || {};
  const summary = data.summary || {};
  const diskIo = summary.disk_io || {};
  $('#throughput-value').textContent = `${fmtBytes(latest.throughput_bytes_per_sec || 0)}/s`;
  $('#task-speed-value').textContent = `${latest.task_completion_rate_per_min || 0}/min`;
  $('#network-value').textContent = `RX ${fmtBytes(latest.traffic_rx_bytes_per_sec || 0)}/s · TX ${fmtBytes(latest.traffic_tx_bytes_per_sec || 0)}/s`;
  $('#disk-value').textContent = `${fmtBytes(diskIo.write_bytes_per_sec || latest.ssd_write_bytes_per_sec || 0)}/s`;
  renderMiniChart('#throughput-chart', series, [{ key: 'throughput_bytes_per_sec', label: '吞吐', color: SERIES_COLORS.throughput, format: (v) => `${fmtBytes(v)}/s`, fill: true }]);
  renderMiniChart('#task-speed-chart', series, [{ key: 'task_completion_rate_per_min', label: '完成/min', color: SERIES_COLORS.throughput, format: (v) => `${Number(v || 0).toFixed(2)}/min`, fill: true }]);
  renderMiniChart('#network-chart', series, [{ key: 'traffic_rx_bytes_per_sec', label: 'RX', color: SERIES_COLORS.rx, format: (v) => `${fmtBytes(v)}/s`, fill: true }, { key: 'traffic_tx_bytes_per_sec', label: 'TX', color: SERIES_COLORS.tx, format: (v) => `${fmtBytes(v)}/s` }]);
  renderMiniChart('#disk-chart', series, [{ key: 'ssd_write_bytes_per_sec', label: '写入', color: SERIES_COLORS.disk, format: (v) => `${fmtBytes(v)}/s`, fill: true }, { key: 'ssd_read_bytes_per_sec', label: '读取', color: 'var(--chart-5)', format: (v) => `${fmtBytes(v)}/s` }]);
  renderStatusDistribution(data);
}

function renderStatsSampleTable(data) {
  const tableEl = $('#stats-sample-table');
  if (!tableEl) return;
  const series = (data.series || []).slice(-12).reverse();
  const rows = series.map((sample) => `<tr><td>${escapeHtml(fmtChartTime(sample.ts))}</td><td>${escapeHtml(`${fmtBytes(sample.throughput_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.traffic_rx_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.traffic_tx_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.ssd_write_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${Number(sample.task_completion_rate_per_min || 0).toFixed(2)}/min`)}</td><td>${escapeHtml(fmtDuration(sample.avg_running_duration_seconds || 0))}</td></tr>`);
  tableEl.innerHTML = table(['时间', '吞吐', 'RX', 'TX', '磁盘写入', '完成速率', '运行耗时'], rows);
}

function renderStatsDetailTables(data) {
  const series = (data.series || []).slice(-8).reverse();
  const allSeries = data.series || [];
  const summary = data.summary || {};
  const latest = allSeries.at(-1) || {};
  const maxThroughput = Math.max(0, ...allSeries.map((sample) => Number(sample.throughput_bytes_per_sec || 0)));
  const maxRx = Math.max(0, ...allSeries.map((sample) => Number(sample.traffic_rx_bytes_per_sec || 0)));
  const maxTx = Math.max(0, ...allSeries.map((sample) => Number(sample.traffic_tx_bytes_per_sec || 0)));
  const maxWrite = Math.max(0, ...allSeries.map((sample) => Number(sample.ssd_write_bytes_per_sec || 0)));
  const maxRead = Math.max(0, ...allSeries.map((sample) => Number(sample.ssd_read_bytes_per_sec || 0)));
  const throughputRows = series.map((sample) => {
    const interval = Number(sample.sample_interval_seconds || 0);
    return `<tr><td>${escapeHtml(shortChartTime(sample.ts))}</td><td>${escapeHtml(`${fmtBytes(sample.throughput_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.traffic_rx_bytes || 0)} / ${fmtBytes(sample.traffic_tx_bytes || 0)}`)}</td><td>${escapeHtml(interval ? `${interval.toFixed(1)}s` : '-')}</td></tr>`;
  });
  const networkRows = series.map((sample) => `<tr><td>${escapeHtml(shortChartTime(sample.ts))}</td><td>${escapeHtml(`${fmtBytes(sample.traffic_rx_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.traffic_tx_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(fmtBytes(sample.traffic_rx_bytes || 0))}</td><td>${escapeHtml(fmtBytes(sample.traffic_tx_bytes || 0))}</td></tr>`);
  const diskRows = series.map((sample) => `<tr><td>${escapeHtml(shortChartTime(sample.ts))}</td><td>${escapeHtml(`${fmtBytes(sample.ssd_write_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(`${fmtBytes(sample.ssd_read_bytes_per_sec || 0)}/s`)}</td><td>${escapeHtml(fmtBytes(sample.ssd_write_bytes || 0))}</td><td>${escapeHtml(fmtBytes(sample.ssd_read_bytes || 0))}</td></tr>`);
  const activeStatuses = new Set(['running', 'waiting_recovery', 'queued', 'pending', 'failed']);
  const activeTasks = state.tasks.filter((task) => activeStatuses.has(task.status));
  const liveTasks = [...(activeTasks.length ? activeTasks : state.tasks)].sort((a, b) => {
    const priority = { running: 5, waiting_recovery: 4, queued: 3, pending: 2, failed: 1 };
    return (priority[b.status] || 0) - (priority[a.status] || 0) || String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
  });
  const taskRows = liveTasks.slice(0, 12).map((task) => {
    const rt = runtime(task);
    const taskOwner = owner(task);
    const started = task.started_at || rt.started_at || rt.restarted_at || '';
    const duration = started ? Math.max(0, (Date.now() - new Date(started).getTime()) / 1000) : 0;
    const node = [task.node_name, task.pod_name].filter(Boolean).join(' / ') || '-';
    const session = task.session_id || rt.session_id || '-';
    const traffic = `${fmtBytes(rt.traffic_rx_bytes || 0)} / ${fmtBytes(rt.traffic_tx_bytes || 0)}`;
    return `<tr><td>${statusBadge(task.status)}</td><td><strong>${escapeHtml(task.title || task.id)}</strong><small>${escapeHtml(task.id)}</small></td><td>${escapeHtml(taskOwner.name)}<small>${escapeHtml(taskOwner.group || 'default')}</small></td><td title="${escapeHtml(node)}">${escapeHtml(node)}</td><td title="${escapeHtml(session)}">${escapeHtml(session)}</td><td>${escapeHtml(duration ? fmtDuration(duration) : '-')}</td><td>${escapeHtml(traffic)}</td><td>${httpBadge(task.last_http_status)}</td><td>${escapeHtml(fmtTime(task.updated_at))}</td></tr>`;
  });
  renderStatsMeta('#throughput-meta', [
    ['最新', `${fmtBytes(latest.throughput_bytes_per_sec || 0)}/s`, 'accent'],
    ['峰值', `${fmtBytes(maxThroughput)}/s`, 'violet'],
    ['定义', 'RX + TX 聚合', 'muted'],
  ]);
  renderStatsMeta('#network-meta', [
    ['RX 最新', `${fmtBytes(latest.traffic_rx_bytes_per_sec || 0)}/s`, 'teal'],
    ['TX 最新', `${fmtBytes(latest.traffic_tx_bytes_per_sec || 0)}/s`, 'cyan'],
    ['峰值', `${fmtBytes(Math.max(maxRx, maxTx))}/s`, 'accent'],
  ]);
  renderStatsMeta('#disk-meta', [
    ['写入最新', `${fmtBytes(latest.ssd_write_bytes_per_sec || 0)}/s`, 'pink'],
    ['读取最新', `${fmtBytes(latest.ssd_read_bytes_per_sec || 0)}/s`, 'amber'],
    ['来源', '节点块设备 I/O', 'muted'],
  ]);
  renderStatsMeta('#task-metrics-meta', [
    ['任务总数', fmt.format(summary.total_tasks || state.tasks.length || 0), 'accent'],
    ['当前显示', fmt.format(Math.min(liveTasks.length, 12)), 'teal'],
    ['优先级', '运行 / 恢复 / 排队', 'muted'],
  ]);
  $('#throughput-table').innerHTML = table(['时间', '吞吐', '本采样 RX / TX', '间隔'], throughputRows);
  $('#network-table').innerHTML = table(['时间', 'RX 速率', 'TX 速率', '本采样 RX', '本采样 TX'], networkRows);
  $('#disk-table').innerHTML = table(['时间', '写入速率', '读取速率', '本采样写入', '本采样读取'], diskRows);
  $('#task-metrics-table').innerHTML = table(['状态', '任务', '用户', '节点 / Pod', 'Session', '运行', 'RX / TX', 'HTTP', '更新'], taskRows);
  renderThroughputScheduler();
}

async function renderThroughputScheduler() {
  const el = $('#throughput-meta');
  if (!el) return;
  try {
    const ts = await api('/api/throughput');
    if (!ts) return;
    const mode = ts.beast_mode ? 'BEAST' : (ts.state || 'idle');
    const tone = ts.beast_mode ? 'pink' : (ts.current_throughput > 0 ? 'accent' : 'muted');
    renderStatsMeta('#throughput-meta', [
      ['Token 吞吐', `${Math.round(ts.current_throughput || 0)}/s`, tone],
      ['峰值', `${Math.round(ts.peak_throughput || 0)}/s`, 'violet'],
      [`调度 ${mode}`, `${ts.desired_concurrency}/${ts.max_concurrent}并发`, ts.beast_mode ? 'pink' : 'teal'],
    ]);
  } catch (e) {}
}

function renderAuditIndex() {
  const list = $('#audit-task-list');
  if (!list) return;
  const sorted = [...state.tasks].sort((a, b) => monitorSeverity(b) - monitorSeverity(a) || String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  list.innerHTML = sorted.map((task) => {
    const taskOwner = owner(task);
    const severity = isProblemTask(task) ? 'problem' : task.status;
    return `<button type="button" class="audit-task-card ${escapeHtml(severity)}" data-id="${task.id}"><strong>${escapeHtml(task.title)}</strong><span>${statusBadge(task.status)} ${escapeHtml(taskOwner.name)} · ${escapeHtml(taskOwner.group || 'default')}</span><small>${escapeHtml(task.id)} · ${fmtTime(task.updated_at)}</small></button>`;
  }).join('') || '<div class="empty">暂无任务</div>';
  list.querySelectorAll('button').forEach((button) => button.onclick = () => showTaskAudit(state.tasks.find((task) => task.id === button.dataset.id)));
}

function auditQueryFromForm() {
  const form = $('#audit-filter-form');
  const params = new URLSearchParams({ limit: '200' });
  if (!form) return params.toString();
  const fd = new FormData(form);
  ['actor', 'action', 'target_type', 'target_id'].forEach((key) => {
    const value = String(fd.get(key) || '').trim();
    if (value) params.set(key, value);
  });
  return params.toString();
}

function auditRowTime(row) {
  const raw = row.timestamp || row.ts || '';
  if (typeof raw === 'number') return fmtTime(raw > 100000000000 ? raw : raw * 1000);
  return raw || '-';
}

function renderAuditRows(headers = ['时间', '来源', '动作/类型', '操作者/级别', '对象', '消息']) {
  const tableEl = $('#audit-table');
  if (!tableEl) return;
  const rows = state.auditRows.map((row, index) => {
    return `<tr class="audit-row" data-index="${index}" title="查看审计详情"><td>${escapeHtml(auditRowTime(row))}</td><td>${escapeHtml(row.source || '-')}</td><td>${escapeHtml(row.action || row.type || '-')}</td><td>${escapeHtml(row.actor || row.level || '-')}</td><td>${escapeHtml(row.target || '-')}</td><td>${escapeHtml(row.message || '-')}</td></tr>`;
  });
  tableEl.innerHTML = table(headers, rows);
  tableEl.querySelectorAll('tr.audit-row').forEach((row) => row.onclick = () => {
    const record = state.auditRows[Number(row.dataset.index)];
    showAuditDetail(record);
  });
  renderAuditSummary();
}

function renderAuditSummary() {
  const root = $('#audit-summary');
  if (!root) return;
  const total = state.auditRows.length;
  const platform = state.auditRows.filter((row) => row.source === 'platform').length;
  const events = state.auditRows.filter((row) => row.source === 'event').length;
  const critical = state.auditRows.filter((row) => ['error', 'warning', 'critical'].includes(String(row.actor || row.level || '').toLowerCase()) || /429|401|403|50\d/.test(String(row.message || ''))).length;
  const latest = state.auditRows[0] ? auditRowTime(state.auditRows[0]) : '-';
  const cards = [
    ['记录', total, '当前结果集', 'accent'],
    ['平台记录', platform, 'database audit', 'violet'],
    ['任务事件', events, 'task packets', 'teal'],
    ['需关注', critical, 'error / http', critical ? 'warn' : 'ok'],
    ['最近时间', latest, 'latest', 'cyan'],
  ];
  root.innerHTML = cards.map(([label, value, sub, tone]) => `<div class="audit-summary-item ${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(sub)}</small></div>`).join('');
}

function showAuditDetail(record) {
  if (!record) return;
  const raw = record.raw || record;
  const summary = [
    ['来源', record.source || '-'],
    ['时间', auditRowTime(record)],
    ['动作/类型', record.action || record.type || '-'],
    ['操作者/级别', record.actor || record.level || '-'],
    ['对象', record.target || '-'],
    ['HTTP', raw.http_status || raw.status_code || '-'],
    ['任务 ID', raw.task_id || raw.target_id || '-'],
  ];
  showDetail('审计详情', JSON.stringify(raw, null, 2), summary);
}

function auditRecordToRow(record) {
  const meta = record.metadata && Object.keys(record.metadata).length ? ` · ${JSON.stringify(record.metadata)}` : '';
  return {
    source: 'platform',
    timestamp: Number(record.timestamp || 0),
    action: record.action || '-',
    actor: record.actor || '-',
    target: `${record.target_type || '-'}:${record.target_id || '-'}`,
    message: (record.message || '-') + meta,
    raw: record,
  };
}

function auditEventToRow(ev) {
  return {
    source: 'event',
    timestamp: ev.timestamp || '',
    action: ev.type || '-',
    actor: ev.level || '-',
    target: ev.task_id || '-',
    message: ev.http_status ? `HTTP ${ev.http_status} · ${ev.message}` : ev.message,
    raw: ev,
  };
}

function exportAuditRows() {
  const headers = ['time', 'source', 'action', 'actor_or_level', 'target', 'message'];
  const csvRows = [headers.map(csvCell).join(',')].concat(state.auditRows.map((row) => [
    auditRowTime(row),
    row.source || '',
    row.action || row.type || '',
    row.actor || row.level || '',
    row.target || '',
    row.message || '',
  ].map(csvCell).join(',')));
  const blob = new Blob([csvRows.join('\n')], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `codex-audit-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

async function refreshPlatformAudit() {
  const tableEl = $('#audit-table');
  if (!tableEl) return;
  const data = await api(`/api/platform-audit?${auditQueryFromForm()}`);
  state.auditContext = { type: 'platform', taskId: null };
  $('#audit-title').textContent = '平台审计';
  $('#audit-state').textContent = `${(data.records || []).length} 条记录`;
  state.auditRows = (data.records || []).map(auditRecordToRow);
  renderAuditRows();
}

async function showTaskAudit(task) {
  if (!task) return;
  const data = await api(`/api/tasks/${task.id}/audit`);
  state.auditContext = { type: 'task', taskId: task.id };
  $('#audit-title').textContent = `${task.title} 审计记录`;
  const records = data.platform_records || [];
  const events = data.packets || [];
  $('#audit-state').textContent = `${records.length} 条数据库记录 · ${events.length} 条任务事件`;
  state.auditRows = [...records.map(auditRecordToRow), ...events.map(auditEventToRow)];
  renderAuditRows();
  setView('audit', { skipAuditRefresh: true });
}

async function refreshAuditContext() {
  if (state.auditContext?.type === 'task' && state.auditContext.taskId) {
    const task = state.tasks.find((item) => item.id === state.auditContext.taskId);
    if (task) {
      await showTaskAudit(task);
      return;
    }
  }
  await refreshPlatformAudit();
}


async function refreshPlatformPanels() {
  const results = await Promise.allSettled([refreshGitAccounts(), refreshGroups(), refreshAlerts(), refreshOps()]);
  state.platformPanelErrors = results
    .map((result, index) => ({ result, label: ['Git 连接', '分组策略', '告警', '运维'][index] }))
    .filter((item) => item.result.status === 'rejected')
    .map((item) => `${item.label}: ${item.result.reason?.message || item.result.reason || '刷新失败'}`);
  renderUsers();
  renderAlerts(state.metrics || {});
}

async function refreshGitAccounts() {
  const data = await api('/api/git-accounts');
  state.gitAccounts = data.accounts || [];
}

async function refreshGroups() {
  const data = await api('/api/groups');
  state.groups = data.groups || [];
}

async function refreshAlerts() {
  const data = await api('/api/alerts');
  state.alertEvents = data.alerts || [];
  state.alertRules = data.rules || [];
}

async function refreshOps() {
  const data = await api('/api/ops');
  state.ops = data || null;
}

function renderUsers() {
  const ops = state.ops || {};
  const db = ops.database || {};
  const health = ops.database_health || {};
  const activeAlerts = (state.alertEvents || []).filter((alert) => alert.status !== 'acknowledged' && alert.status !== 'resolved').length;
  const activePrincipal = $('#user-active-principal');
  if (activePrincipal) {
    activePrincipal.textContent = `${state.currentUser.name} / ${state.currentUser.group || 'default'} · ${state.currentUser.role || 'user'}`;
  }
  const panelErrors = $('#user-panel-errors');
  if (panelErrors) {
    const errors = state.platformPanelErrors || [];
    panelErrors.innerHTML = errors.length ? `<strong>部分数据刷新失败</strong><span>${escapeHtml(errors.join(' · '))}</span>` : '';
    panelErrors.classList.toggle('show', errors.length > 0);
  }
  const userSummary = $('#user-summary-strip');
  if (userSummary) {
    const adminCount = state.users.filter((user) => (user.role || 'user') === 'admin').length;
    const configuredGit = state.gitAccounts.filter((account) => account.status === 'configured' || account.secret_ref).length;
    const items = [
      ['用户', state.users.length, `${adminCount} admin`, 'identity', 'members'],
      ['分组', state.groups.length, 'workspace policy', 'groups', 'groups'],
      ['Git 连接', state.gitAccounts.length, `${configuredGit} configured`, 'git', 'git'],
      ['活跃告警', activeAlerts, activeAlerts ? 'needs ack' : 'clear', activeAlerts ? 'alerts warn' : 'alerts', 'alerts'],
      ['数据库', health.ok ? 'ok' : 'check', fmtBytes(health.size_bytes || 0), 'database', 'ops'],
      ['审计', db.audit_records || 0, 'records', 'audit', 'ops'],
    ];
    userSummary.innerHTML = items.map(([label, value, sub, tone]) => `<div class="user-summary-item ${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(sub)}</small></div>`).join('');
  }
  renderUserFilterControls();
  const taskCounts = new Map();
  state.tasks.forEach((task) => {
    const userName = owner(task).name || 'admin';
    const current = taskCounts.get(userName) || { total: 0, running: 0 };
    current.total += 1;
    if (task.status === 'running') current.running += 1;
    taskCounts.set(userName, current);
  });
  const gitCounts = new Map();
  state.gitAccounts.forEach((account) => {
    const userName = account.owner || '';
    gitCounts.set(userName, (gitCounts.get(userName) || 0) + 1);
  });
  const filteredUsers = state.users
    .map((user, index) => ({ user, index }))
    .filter(({ user }) => {
      const query = userFilters.query.trim().toLowerCase();
      const role = user.role || 'user';
      const group = user.group || 'default';
      const text = `${user.name} ${role} ${group}`.toLowerCase();
      return (!query || text.includes(query)) && (!userFilters.role || role === userFilters.role) && (!userFilters.group || group === userFilters.group);
    });
  const count = $('#user-filter-count');
  if (count) count.textContent = `${filteredUsers.length} / ${state.users.length} users`;
  $('#user-list').innerHTML = filteredUsers.map(({ user, index }) => {
    const role = user.role || 'user';
    const group = user.group || 'default';
    const taskCount = taskCounts.get(user.name) || { total: 0, running: 0 };
    const userGit = gitCounts.get(user.name) || 0;
    return `<div class="user-row"><div class="entity-info"><div class="entity-title"><strong>${escapeHtml(user.name)}</strong>${badge(role, role)}${badge(group, 'group')}</div><div class="entity-tags"><span class="mini-stat">${fmt.format(taskCount.total)} tasks</span><span class="mini-stat">${fmt.format(taskCount.running)} running</span><span class="mini-stat">${fmt.format(userGit)} git</span></div><span>${role === 'admin' ? '可管理所有用户和任务' : '仅管理本人任务与授权资源'}</span></div>${canAdmin() ? `<button class="danger subtle-danger" data-index="${index}" type="button">移除</button>` : ''}</div>`;
  }).join('') || '<div class="empty">暂无匹配用户</div>';
  $('#user-list').querySelectorAll('button').forEach((button) => button.onclick = async () => {
    const target = state.users[Number(button.dataset.index)];
    if (!target) return;
    const confirmed = await confirmDangerAction({
      heading: '移除用户',
      action: '移除用户',
      message: '该操作会更新用户配置。已有任务记录不会删除，但该用户将不再出现在用户列表中。',
      approveLabel: '移除用户',
      rows: [['用户名', target.name], ['角色', target.role || 'user'], ['分组', target.group || 'default']],
    });
    if (!confirmed) return;
    const next = state.users.filter((_, index) => index !== Number(button.dataset.index));
    await saveUsers(next);
  });
  $('#git-list').innerHTML = (state.gitAccounts || []).map((account) => {
    const status = account.status || (account.secret_ref ? 'configured' : 'missing_secret');
    const auth = account.auth_type || 'secret_ref';
    return `<div class="integration-row git-integration-row" data-id="${escapeHtml(account.id)}"><div class="entity-info"><div class="entity-title"><strong>${escapeHtml(account.label || account.provider || 'git')}</strong>${badge(account.provider || 'git', account.provider || 'git')}${badge(status, status)}</div><div class="entity-tags">${badge(account.owner || '-', 'owner')}${badge(auth, auth)}${secretBadge(account)}${badge(account.repo_scope || 'all', 'scope')}</div><span>${escapeHtml(account.username || '-')} · secret reference hidden · ${escapeHtml(account.repo_scope || 'all repositories')}</span></div><div class="button-row"><button class="test-git" type="button">测试</button><button class="delete-git danger subtle-danger" type="button">删除</button></div></div>`;
  }).join('') || '<div class="empty">暂无 Git 账号连接</div>';
  $('#git-list').querySelectorAll('button.test-git').forEach((button) => button.onclick = async () => {
    const id = button.closest('[data-id]')?.dataset.id;
    if (!id) return;
    button.disabled = true;
    button.classList.add('busy');
    try {
      const data = await api(`/api/git-accounts/${id}/test`, { method: 'POST' });
      showDetail('Git 账号连接测试', JSON.stringify(data.result, null, 2));
      await refreshPlatformPanels();
    } catch (err) {
      showDetail('Git 账号连接测试失败', err.message);
    } finally {
      button.disabled = false;
      button.classList.remove('busy');
    }
  });
  $('#git-list').querySelectorAll('button.delete-git').forEach((button) => button.onclick = async () => {
    const id = button.closest('[data-id]')?.dataset.id;
    const account = (state.gitAccounts || []).find((item) => item.id === id);
    if (!id || !account) return;
    const confirmed = await confirmDangerAction({
      heading: '删除 Git 账号连接',
      action: '删除 Git 连接',
      message: '该操作会删除平台内的 Git 账号配置引用，不会展示或删除真实 secret。',
      approveLabel: '删除连接',
      rows: [['显示名', account.label || '-'], ['归属用户', account.owner || '-'], ['平台', account.provider || '-'], ['认证类型', account.auth_type || '-'], ['仓库范围', account.repo_scope || 'all'], ['Secret', account.secret_ref ? 'secret configured' : 'missing secret']],
    });
    if (!confirmed) return;
    button.disabled = true;
    button.classList.add('busy');
    try {
      await api(`/api/git-accounts/${id}`, { method: 'DELETE' });
      await refreshPlatformPanels();
    } catch (err) {
      showDetail('删除 Git 账号连接失败', err.message);
    } finally {
      button.disabled = false;
      button.classList.remove('busy');
    }
  });
  renderGitAccountSelects();
  const tableRows = Object.entries(health.tables || {}).map(([name, count]) => `<tr><td>${escapeHtml(name)}</td><td>${escapeHtml(count)}</td></tr>`).join('');
  const capacityRows = (ops.group_capacity || []).map((item) => `<tr><td>${escapeHtml(item.user || '-')}</td><td>${escapeHtml(item.group || '-')}</td><td>${escapeHtml(item.active || 0)} / ${escapeHtml(item.limit || 0)}</td><td>${escapeHtml(item.remaining || 0)}</td></tr>`).join('');
  const scheduler = ops.scheduler || {};
  const tasks = ops.tasks || {};
  const capacityTotal = (ops.group_capacity || []).reduce((sum, item) => sum + Number(item.limit || 0), 0);
  const capacityActive = (ops.group_capacity || []).reduce((sum, item) => sum + Number(item.active || 0), 0);
  const opsSummary = [
    ['数据库', health.ok ? 'ok' : (health.integrity || 'check'), fmtBytes(health.size_bytes || 0), health.ok ? 'ok' : 'warn'],
    ['调度器', scheduler.state || '-', `cwnd ${Number(scheduler.cwnd || 0).toFixed(1)}`, scheduler.state === 'no_api' ? 'critical' : 'ok'],
    ['API', (ops.auth_probe || {}).ok ? 'ok' : 'check', (ops.auth_probe || {}).http_status || '-', (ops.auth_probe || {}).ok ? 'ok' : 'warn'],
    ['任务', tasks.total || 0, `${tasks.running || 0} running · ${tasks.waiting_recovery || 0} recovery`, tasks.failed || tasks.rate_limited ? 'critical' : 'ok'],
    ['容量', `${capacityActive} / ${capacityTotal}`, 'active / limit', capacityActive >= capacityTotal && capacityTotal ? 'warn' : 'ok'],
  ].map(([label, value, sub, tone]) => `<div class="ops-summary-item ${escapeHtml(tone)}"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><small>${escapeHtml(sub)}</small></div>`).join('');
  const metrics = `<div class="ops-metrics"><div><span>数据库</span><strong>${escapeHtml(db.path || '-')}</strong></div><div><span>健康</span><strong>${health.ok ? 'ok' : escapeHtml(health.integrity || '-')}</strong></div><div><span>大小</span><strong>${fmtBytes(health.size_bytes || 0)}</strong></div><div><span>Journal</span><strong>${escapeHtml(health.journal_mode || '-')}</strong></div><div><span>用户</span><strong>${db.users || 0}</strong></div><div><span>分组</span><strong>${db.groups || 0}</strong></div><div><span>Git 账号</span><strong>${db.git_accounts || 0}</strong></div><div><span>告警规则</span><strong>${db.alert_rules || 0}</strong></div><div><span>活跃告警</span><strong>${db.active_alerts || 0}</strong></div><div><span>平台审计</span><strong>${db.audit_records || 0}</strong></div><div><span>调度状态</span><strong>${escapeHtml(scheduler.state || '-')}</strong></div><div><span>任务</span><strong>${tasks.total || 0}</strong></div></div>`;
  $('#ops-panel').innerHTML = `<div class="ops-summary">${opsSummary}</div>${metrics}<table class="ops-table"><thead><tr><th>用户</th><th>分组</th><th>并发</th><th>剩余</th></tr></thead><tbody>${capacityRows || '<tr><td colspan="4" class="empty-cell">暂无并发容量</td></tr>'}</tbody></table><table class="ops-table"><thead><tr><th>表</th><th>记录</th></tr></thead><tbody>${tableRows || '<tr><td colspan="2" class="empty-cell">暂无数据库表统计</td></tr>'}</tbody></table>`;
  $('#group-policy').innerHTML = (state.groups || []).map((group, index) => {
    const members = state.users.filter((user) => (user.group || 'default') === group.name).length;
    const active = state.tasks.filter((task) => owner(task).group === group.name && GROUP_BLOCKING_STATUSES.has(task.status)).length;
    const disabled = members > 0 || active > 0;
    const title = disabled ? '该分组仍有成员或活跃任务，迁移后再移除' : '移除分组策略';
    return `<div class="policy-row"><div class="entity-info"><div class="entity-title"><strong>${escapeHtml(group.name)}</strong>${badge(`并发 ${group.max_concurrent_tasks || 0}`, 'capacity')}</div><div class="entity-tags"><span class="mini-stat">${fmt.format(members)} members</span><span class="mini-stat">${fmt.format(active)} active</span>${badge(group.workspace_root ? 'custom root' : 'default root', group.workspace_root ? 'configured' : 'default')}</div><span>${escapeHtml(group.description || '未填写描述')}</span></div>${canAdmin() ? `<button class="danger subtle-danger" data-index="${index}" type="button" title="${escapeHtml(title)}"${disabled ? ' disabled' : ''}>移除</button>` : ''}</div>`;
  }).join('') || '<div class="empty">暂无分组</div>';
  $('#group-policy').querySelectorAll('button').forEach((button) => button.onclick = async () => {
    const target = state.groups[Number(button.dataset.index)];
    if (!target) return;
    const members = state.users.filter((user) => (user.group || 'default') === target.name).length;
    const active = state.tasks.filter((task) => owner(task).group === target.name && GROUP_BLOCKING_STATUSES.has(task.status)).length;
    if (members > 0 || active > 0) {
      showDetail('无法移除分组', `分组 ${target.name} 仍有 ${members} 个成员、${active} 个活跃任务。请先迁移成员并停止、完成或取消相关任务。`);
      return;
    }
    const confirmed = await confirmDangerAction({
      heading: '移除分组策略',
      action: '移除分组',
      message: '该操作会更新分组策略。请确认没有依赖该分组并发或工作区根目录的用户。',
      approveLabel: '移除分组',
      rows: [['分组', target.name], ['成员数', members], ['活跃任务', active], ['最大并发', target.max_concurrent_tasks || 0], ['工作区根目录', target.workspace_root || 'default root'], ['描述', target.description || '-']],
    });
    if (!confirmed) return;
    const next = state.groups.filter((_, index) => index !== Number(button.dataset.index));
    await saveGroups(next);
  });
  $('#alert-rule-list').innerHTML = (state.alertRules || []).map((rule) => `<div class="integration-row alert-rule-row" data-id="${escapeHtml(rule.id)}"><div class="entity-info"><div class="entity-title"><strong>${escapeHtml(rule.name)}</strong>${badge(rule.severity || 'info', rule.severity || 'info')}${badge(rule.enabled ? 'enabled' : 'disabled', rule.enabled ? 'configured' : 'disabled')}</div><div class="entity-tags"><span class="mini-stat">${escapeHtml(rule.metric)}</span><span class="mini-stat">${escapeHtml(rule.operator)} ${escapeHtml(rule.threshold)}</span></div><span>命中后进入监控台警告提醒和运维审计。</span></div><button class="delete-rule danger subtle-danger" type="button">删除</button></div>`).join('') || '<div class="empty">暂无告警规则</div>';
  $('#alert-rule-list').querySelectorAll('button.delete-rule').forEach((button) => button.onclick = async () => {
    const id = button.closest('[data-id]')?.dataset.id;
    const rule = (state.alertRules || []).find((item) => item.id === id);
    if (!id || !rule) return;
    const confirmed = await confirmDangerAction({
      heading: '删除告警规则',
      action: '删除告警规则',
      message: '该操作会移除告警规则，后续不会再基于该条件生成告警。',
      approveLabel: '删除规则',
      rows: [['名称', rule.name || '-'], ['级别', rule.severity || 'info'], ['指标', rule.metric || '-'], ['条件', `${rule.operator || '-'} ${rule.threshold ?? '-'}`], ['状态', rule.enabled ? 'enabled' : 'disabled']],
    });
    if (!confirmed) return;
    await api(`/api/alert-rules/${id}`, { method: 'DELETE' });
    await refreshPlatformPanels();
  });
  $('#user-form').querySelectorAll('input,select,button').forEach((el) => { el.disabled = !canAdmin(); });
  $('#git-form').querySelectorAll('input,select,button').forEach((el) => { el.disabled = !canAdmin() && el.name === 'owner'; });
  $('#group-form').querySelectorAll('input,button').forEach((el) => { el.disabled = !canAdmin(); });
  $('#alert-rule-form').querySelectorAll('input,select,button').forEach((el) => { el.disabled = !canAdmin(); });
  setUserTab(state.userTab);
}

function renderUserFilterControls() {
  const query = $('#user-filter-query');
  const role = $('#user-filter-role');
  const group = $('#user-filter-group');
  if (query && query.value !== userFilters.query) query.value = userFilters.query;
  if (role && role.value !== userFilters.role) role.value = userFilters.role;
  if (group) {
    const groups = [...new Set(state.users.map((user) => user.group || 'default').concat(state.groups.map((item) => item.name || '')).filter(Boolean))].sort();
    const current = userFilters.group;
    group.innerHTML = '<option value="">全部分组</option>' + groups.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join('');
    group.value = groups.includes(current) ? current : '';
    if (group.value !== current) {
      userFilters.group = group.value;
      localStorage.setItem('codexUserFilterGroup', userFilters.group);
    }
  }
}

async function saveUsers(users) {
  const data = await api('/api/users', { method: 'POST', body: JSON.stringify({ users }) });
  state.users = data.users || [];
  renderSelectUsers();
  renderUsers();
}

async function saveGroups(groups) {
  const data = await api('/api/groups', { method: 'POST', body: JSON.stringify({ groups }) });
  state.groups = data.groups || [];
  renderUsers();
}

async function loadWorkspacePicker(path = '', kind = workspacePickerState.kind || 'workspace') {
  const ownerName = $('#task-owner')?.value || state.currentUser.name;
  const endpoint = kind === 'local-import'
    ? `/api/local-folders?path=${encodeURIComponent(path)}`
    : `/api/workspaces?path=${encodeURIComponent(path)}&owner=${encodeURIComponent(ownerName)}`;
  const data = await api(endpoint);
  workspacePickerState = { ...data, kind };
  $('#workspace-current').textContent = data.current || data.root || '';
  $('#workspace-parent').disabled = !data.parent;
  const list = $('#workspace-list');
  list.replaceChildren();
  if (!(data.dirs || []).length) {
    list.innerHTML = '<div class="empty">当前目录没有子目录</div>';
    return;
  }
  for (const item of data.dirs) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = item.name;
    button.onclick = () => loadWorkspacePicker(item.path, kind);
    list.appendChild(button);
  }
}

async function openWorkspacePicker() {
  await loadWorkspacePicker($('#project-dir').value || '', 'workspace');
  $('#workspace-dialog-title').textContent = '选择工作目录';
  $('#workspace-use-current').textContent = '使用当前目录';
  $('#workspace-dialog').showModal();
}

async function openLocalTaskPicker() {
  if (state.config.mode === 'local-mac') {
    try {
      const selected = await api('/api/local-folders/choose', { method: 'POST', body: '{}' });
      addLocalImportPaths(selected.paths || [selected.path].filter(Boolean));
    } catch (err) {
      if (/版本过旧/.test(err.message)) {
        await refreshMacWorker().catch(() => {});
        showDetail('Mac Worker 需要升级', '请到“设置”页面的 Mac Worker 卡片中点击“升级并重启 Worker”，完成 macOS 管理员认证后重新选择目录。');
      } else if (!/selection canceled/i.test(err.message)) {
        showDetail('选择本地任务失败', err.message);
      }
    }
    return;
  }
  await loadWorkspacePicker('', 'local-import');
  $('#workspace-dialog-title').textContent = '导入本地 Codex 任务';
  $('#workspace-use-current').textContent = '导入此目录';
  $('#workspace-dialog').showModal();
}

function addLocalImportPaths(paths) {
  const known = new Set(localImportItems.map((item) => item.path));
  for (const rawPath of paths) {
    const path = String(rawPath || '').trim();
    if (!path || known.has(path)) continue;
    known.add(path);
    localImportItems.push({
      id: `local-${++localImportSequence}`,
      path,
      mode: 'latest',
      prompt: '',
      model: state.settings.default_model || 'gpt-5.6-luna',
      reasoning: state.settings.default_reasoning_effort || 'high',
      fast: Boolean(state.settings.default_fast_mode),
      goalEnabled: true,
      status: 'ready',
      message: '等待启动',
    });
  }
  renderLocalImportItems();
  setView('local-import');
}

function localModelOptions(selected) {
  const models = [...new Set([...(window.CodexCatalog?.models||[]).map(m=>m.model),...(selected?[selected]:[])])];
  return models.map((model) => `<option value="${model}"${model === selected ? ' selected' : ''}>${model}</option>`).join('');
}

function renderLocalImportItems() {
  const list = $('#local-import-list');
  const pending = localImportItems.filter((item) => !['running', 'succeeded'].includes(item.status));
  $('#local-import-count').textContent = `${localImportItems.length} 项`;
  $('#local-import-all').disabled = pending.length === 0;
  $('#local-import-clear').disabled = localImportItems.length === 0;
  if (!localImportItems.length) {
    list.innerHTML = '<div class="local-import-empty"><strong>尚未选择文件夹</strong><span>从 Finder 选择一个或多个项目目录。</span></div>';
    return;
  }
  list.innerHTML = localImportItems.map((item) => {
    const name = item.path.split(/[\\/]/).filter(Boolean).at(-1) || item.path;
    const locked = ['running', 'succeeded'].includes(item.status);
    const statusTone = item.status === 'succeeded' ? 'ok' : item.status === 'failed' ? 'error' : '';
    return `<article class="local-import-item ${escapeHtml(item.status)}" data-local-import-id="${escapeHtml(item.id)}">
      <div class="local-import-item-head"><div class="local-import-item-title"><strong>${escapeHtml(name)}</strong><span title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</span></div><button class="local-import-remove" type="button" data-local-action="remove" title="移除此项"${item.status === 'running' ? ' disabled' : ''}>×</button></div>
      <div class="local-import-config">
        <div class="local-session-mode" role="group" aria-label="${escapeHtml(name)} 会话方式"><button type="button" data-local-mode="latest" class="${item.mode === 'latest' ? 'active' : ''}"${locked ? ' disabled' : ''}>恢复最近会话</button><button type="button" data-local-mode="new" class="${item.mode === 'new' ? 'active' : ''}"${locked ? ' disabled' : ''}>新建会话</button></div>
        <label>模型<select data-local-field="model"${locked ? ' disabled' : ''}>${localModelOptions(item.model)}</select></label>
        <label>推理强度<select data-local-field="reasoning"${locked ? ' disabled' : ''}><option value="low"${item.reasoning === 'low' ? ' selected' : ''}>low</option><option value="medium"${item.reasoning === 'medium' ? ' selected' : ''}>medium</option><option value="high"${item.reasoning === 'high' ? ' selected' : ''}>high</option><option value="xhigh"${item.reasoning === 'xhigh' ? ' selected' : ''}>xhigh</option><option value="max"${item.reasoning === 'max' ? ' selected' : ''}>Max</option><option value="ultra"${item.reasoning === 'ultra' ? ' selected' : ''}>Ultra</option></select></label>
        <label class="local-import-fast"><input type="checkbox" data-local-field="fast"${item.fast ? ' checked' : ''}${locked ? ' disabled' : ''}> Fast</label>
      </div>
      <label class="local-import-prompt"${item.mode === 'new' ? '' : ' hidden'}>新会话提示词<textarea data-local-field="prompt" placeholder="输入要在此目录执行的新任务"${locked ? ' disabled' : ''}>${escapeHtml(item.prompt)}</textarea></label>
      <label class="goal-toggle"><input type="checkbox" data-local-field="goalEnabled"${item.goalEnabled ? ' checked' : ''}${locked ? ' disabled' : ''}> /goal 持续推进</label>
      <div class="local-import-item-foot"><span class="local-import-item-status ${statusTone}">${escapeHtml(item.message)}</span><button type="button" data-local-action="start"${locked ? ' disabled' : ''}>${item.status === 'failed' ? '重试' : '创建并启动'}</button></div>
    </article>`;
  }).join('');
}

async function startLocalImportItem(item) {
  if (item.mode === 'new' && !item.prompt.trim()) {
    item.status = 'failed';
    item.message = '新建会话需要填写提示词';
    renderLocalImportItems();
    return false;
  }
  item.status = 'running';
  item.message = '正在加入任务中心...';
  renderLocalImportItems();
  try {
    const result = await api('/api/tasks/import-local', {
      method: 'POST',
      body: JSON.stringify({
        project_dir: item.path,
        session_mode: item.mode,
        prompt: item.prompt,
        model: item.model,
        reasoning_effort: item.reasoning,
        fast_mode: item.fast,
        auto_continue_goal: item.goalEnabled,
      }),
    });
    item.status = 'succeeded';
    item.message = `已加入任务中心 · ${result.task.id.slice(0, 8)}`;
    item.taskId = result.task.id;
    renderLocalImportItems();
    return true;
  } catch (err) {
    item.status = 'failed';
    item.message = err.message;
    renderLocalImportItems();
    return false;
  }
}

async function startLocalImportBatch(items) {
  if (!items.length) return;
  $('#local-import-all').disabled = true;
  await Promise.all(items.map((item) => startLocalImportItem(item)));
  await refreshAfterMutation('导入本地任务');
}

function delay(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

let refreshPromise = null;
let refreshRequested = false;
function refreshAll(force = false) {
  if (refreshPromise) {
    if (force === true) refreshRequested = true;
    return refreshPromise;
  }
  refreshPromise = (async () => {
    do {
      refreshRequested = false;
      // Settle both reads before retrying, so a failed endpoint cannot overlap polls.
      const results = await Promise.allSettled([refreshMetrics(), refreshTasks(), refreshMacWorker()]);
      const failed = results.find((result) => result.status === 'rejected');
      if (failed) throw failed.reason;
      if ($('#view-stats').classList.contains('active')) await refreshStats();
      if ($('#view-audit').classList.contains('active')) await refreshAuditContext();
      if ($('#view-users').classList.contains('active')) await refreshPlatformPanels();
      $('#connection-status').textContent = `已同步 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
      $('#connection-status').classList.remove('error');
      $('#connection-status').classList.add('synced');
      $('#connection-banner').hidden = true;
      document.dispatchEvent(new CustomEvent('fleet:sync'));
    } while (refreshRequested);
  })().catch((err) => {
    $('#connection-status').textContent = '连接异常';
    $('#connection-status').classList.remove('synced');
    $('#connection-status').classList.add('error');
    $('#connection-banner').textContent = `刷新失败，当前显示的是最近一次数据。${err.message}；将自动重试。`;
    $('#connection-banner').hidden = false;
    throw err;
  }).finally(() => { refreshPromise = null; });
  return refreshPromise;
}

let pollTimer;
let pollFailures = 0;
let pollRunning = false;
async function poll() {
  if (pollRunning) return;
  clearTimeout(pollTimer);
  if (document.hidden) return;
  pollRunning = true;
  try { await refreshAll(); pollFailures = 0; }
  catch { pollFailures = Math.min(3, pollFailures + 1); }
  finally {
    pollRunning = false;
    pollTimer = setTimeout(poll, Math.min(30000, 5000 * 2 ** pollFailures));
  }
}
document.addEventListener('visibilitychange', () => {
  clearTimeout(pollTimer);
  if (!document.hidden && state.config) poll();
});
$('#monitor-search').addEventListener('input', (event) => {
  state.monitorQuery = event.target.value.trim().toLowerCase();
  renderMonitorTable();
});
$('#monitor-grid').addEventListener('click', async (event) => {
  if (event.target.closest('[data-create-task]')) { openTaskComposer(); return; }
  const button = event.target.closest('[data-action]');
  if (!button || button.disabled) return;
  try {
    if (button.dataset.action === 'terminal') { terminalViewer.open(taskByRow(button)); return; }
    if (button.dataset.action === 'logs') await showLogs(taskByRow(button));
    else if (button.dataset.action === 'delete') await deleteTask(button);
    else await runTaskAction(button, button.dataset.action);
  } catch (err) { showDetail('操作失败', err.message); }
});

$('#active-user').addEventListener('change', async (event) => {
  const user = state.users.find((item) => item.name === event.target.value) || state.currentUser;
  saveUser(user);
  sessionConsole.reset();
  $('#prompt-editor').close();
  await loadConfig();
  await refreshAll();
});
$('#task-create-button')?.addEventListener('click', openTaskComposer);
$$('button[data-view="tasks"]').filter(button => !button.closest('.tabs')).forEach(button => button.addEventListener('click', openTaskComposer));
$('#task-form').addEventListener('submit', (event) => submitTaskForm(event, false));
$('#task-terminal-mode').addEventListener('change', (event) => {
  $('#task-auto-goal').disabled = event.target.value === 'pty';
});
$('#create-and-start').addEventListener('click', (event) => submitTaskForm(event, true));
$('#task-owner').addEventListener('change', renderWorkspacePreview);
$('#project-dir').addEventListener('input', renderWorkspacePreview);
$('#task-auto-create').addEventListener('change', renderWorkspacePreview);

// Theme toggle + font size
$('#theme-toggle')?.addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  const next = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('codex-theme', next);
  $('#theme-toggle').textContent = next === 'dark' ? '\u263E' : '\u2600';
});
function changeFontSize(delta) {
  const root = document.documentElement;
  const cur = parseFloat(getComputedStyle(root).getPropertyValue('--font-size')) || 13;
  const next = Math.max(11, Math.min(20, cur + delta));
  root.style.setProperty('--font-size', next + 'px');
  localStorage.setItem('codex-font-size', String(next));
}
$('#font-increase')?.addEventListener('click', () => changeFontSize(1));
$('#font-decrease')?.addEventListener('click', () => changeFontSize(-1));
(function initThemeIcon() {
  const theme = document.documentElement.getAttribute('data-theme') || 'dark';
  const btn = $('#theme-toggle');
  if (btn) btn.textContent = theme === 'dark' ? '\u263E' : '\u2600';
})();
$('#task-model').addEventListener('change', () => {
  const sel = $('#task-model');
  const custom = $('#task-custom-model');
  custom.closest('label').hidden = sel.value !== 'custom';
  if (sel.value === 'custom') {
    custom.style.display = '';
    custom.required = true;
    custom.focus();
  } else {
    custom.style.display = 'none';
    custom.required = false;
  }
});
$('#edit-form').addEventListener('submit', saveEdit);
$('#terminal-continue-form').addEventListener('submit', continueTerminalTask);
$('#terminal-dialog').addEventListener('close', () => {
  clearInterval(state.terminalTimer);
  state.terminalTimer = null;
  state.terminalTaskId = null;
});
$$('[data-dialog-close]').forEach((button) => { button.onclick = () => button.closest('dialog')?.close(); });
$('#audit-filter-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  await refreshPlatformAudit();
});
$('#audit-filter-clear').addEventListener('click', async () => {
  $('#audit-filter-form').reset();
  await refreshPlatformAudit();
});
$('#audit-export').addEventListener('click', exportAuditRows);
$('#settings-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const submitButton = $('#settings-save-btn');
  const fd = new FormData(event.currentTarget);
  const payload = {
    default_command: fd.get('default_command'),
    default_model: fd.get('default_model'),
    default_reasoning_effort: fd.get('default_reasoning_effort') || 'high',
    default_fast_mode: $('#settings-default-fast').checked,
    default_project_root: fd.get('default_project_root'),
    user_workspace_root: fd.get('user_workspace_root'),
    auto_create_project_dir: $('#settings-auto-create').checked,
    statistics_enabled: $('#settings-stats').checked,
    audit_enabled: $('#settings-audit').checked,
    users_enabled: $('#settings-users-enabled').checked,
    use_external_codex_config: $('#settings-codex-enabled').checked,
    external_codex_path: fd.get('external_codex_path'),
    codex_mount_path: fd.get('codex_mount_path'),
    api_key_monitor_enabled: $('#settings-api-monitor').checked,
    api_probe_interval: fd.get('api_probe_interval'),
    api_probe_model: fd.get('api_probe_model'),
    local_mac_execution_mode: fd.get('local_mac_execution_mode') || 'normal',
    auto_recover_enabled: $('#settings-auto-recover').checked,
    recovery_beast_mode: $('#settings-beast-mode').checked,
    local_docker_mode: $('#settings-local-docker-mode').checked,
    throughput_scheduler_enabled: $('#settings-throughput-sched').checked,
    local_keep_one_running: $('#settings-keep-one-running').checked,
    throughput_beast_mode: $('#settings-throughput-beast').checked,
    throughput_max_concurrent: parseInt($('#settings-throughput-max').value) || 8,
    throughput_min_concurrent: parseInt($('#settings-throughput-min').value) || 1,
    throughput_probe_interval: parseInt($('#settings-throughput-probe').value) || 5,
    recover_delay_seconds: Number(fd.get('recover_delay_seconds') || 0),
    recovery_max_window: Number(fd.get('recovery_max_window') || 16),
    recovery_confirm_seconds: Number(fd.get('recovery_confirm_seconds') || 20),
    recovery_backoff_seconds: Number(fd.get('recovery_backoff_seconds') || 0),
    session_stall_timeout_seconds: Number(fd.get('session_stall_timeout_seconds') || 300),
    stats_window: fd.get('stats_window'),
    users: state.users,
  };
  setBusy(submitButton, true);
  setSettingsSaveState('保存中...', 'busy');
  try {
    state.settings = (await api('/api/settings', { method: 'POST', body: JSON.stringify(payload) })).settings;
    await loadConfig();
    setSettingsDirty(false);
    setSettingsSaveState('已保存', 'ok');
    showDetail('设置已保存', '平台设置已写入 data/settings.json');
  } catch (err) {
    setSettingsSaveState('保存失败', 'error');
    showDetail('设置保存失败', err.message);
  } finally {
    setBusy(submitButton, false);
  }
});
$('#settings-form').addEventListener('input', (event) => {
  if (event.target?.dataset?.settingsTab) return;
  setSettingsDirty(true);
});
$('#settings-form').addEventListener('change', (event) => {
  if (event.target?.dataset?.settingsTab) return;
  setSettingsDirty(true);
});
$('#user-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const fd = new FormData(event.currentTarget);
  const name = String(fd.get('name') || '').trim();
  const group = String(fd.get('group') || 'default').trim() || 'default';
  const role = String(fd.get('role') || 'user').trim() || 'user';
  if (!name) {
    showDetail('添加用户失败', '用户名不能为空。');
    return;
  }
  if (state.users.some((user) => String(user.name || '').toLowerCase() === name.toLowerCase())) {
    showDetail('添加用户失败', `用户 ${name} 已存在。`);
    return;
  }
  const next = [...state.users, { name, group, role }];
  await saveUsers(next);
  event.currentTarget.reset();
  event.currentTarget.closest('details')?.removeAttribute('open');
});
$('#git-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const fd = new FormData(event.currentTarget);
  await api('/api/git-accounts', {
    method: 'POST',
    body: JSON.stringify({
      owner: fd.get('owner') || state.currentUser.name,
      provider: fd.get('provider'),
      label: fd.get('label') || fd.get('username') || 'git-account',
      username: fd.get('username'),
      auth_type: fd.get('auth_type'),
      secret_ref: fd.get('secret_ref'),
      repo_scope: fd.get('repo_scope') || 'all',
    }),
  });
  event.currentTarget.reset();
  event.currentTarget.closest('details')?.removeAttribute('open');
  renderSelectUsers();
  await refreshPlatformPanels();
});
$('#group-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const fd = new FormData(event.currentTarget);
  const name = String(fd.get('name') || '').trim();
  if (!name) {
    showDetail('添加分组失败', '组名不能为空。');
    return;
  }
  if (state.groups.some((group) => String(group.name || '').toLowerCase() === name.toLowerCase())) {
    showDetail('添加分组失败', `分组 ${name} 已存在。`);
    return;
  }
  const next = [...state.groups, { name, description: String(fd.get('description') || '').trim(), workspace_root: String(fd.get('workspace_root') || '').trim(), max_concurrent_tasks: Number(fd.get('max_concurrent_tasks') || 4) }];
  await saveGroups(next);
  event.currentTarget.reset();
  event.currentTarget.closest('details')?.removeAttribute('open');
});
$('#alert-rule-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const fd = new FormData(event.currentTarget);
  await api('/api/alert-rules', { method: 'POST', body: JSON.stringify({ name: fd.get('name'), metric: fd.get('metric'), operator: fd.get('operator'), threshold: Number(fd.get('threshold') || 0), severity: fd.get('severity'), enabled: true }) });
  event.currentTarget.reset();
  event.currentTarget.closest('details')?.removeAttribute('open');
  await refreshPlatformPanels();
});
$('#user-filter-query').addEventListener('input', (event) => {
  userFilters.query = event.target.value;
  localStorage.setItem('codexUserFilterQuery', userFilters.query);
  renderUsers();
});
$('#user-filter-role').addEventListener('change', (event) => {
  userFilters.role = event.target.value;
  localStorage.setItem('codexUserFilterRole', userFilters.role);
  renderUsers();
});
$('#user-filter-group').addEventListener('change', (event) => {
  userFilters.group = event.target.value;
  localStorage.setItem('codexUserFilterGroup', userFilters.group);
  renderUsers();
});
$('#user-filter-clear').addEventListener('click', () => {
  userFilters.query = '';
  userFilters.role = '';
  userFilters.group = '';
  localStorage.removeItem('codexUserFilterQuery');
  localStorage.removeItem('codexUserFilterRole');
  localStorage.removeItem('codexUserFilterGroup');
  renderUsers();
});
$('#import-codex-btn').onclick = async () => {
  const source = $('#settings-codex-path').value;
  const mountPath = $('#settings-codex-mount').value || '/root/.codex';
  state.settings = (await api('/api/settings/import-codex', { method: 'POST', body: JSON.stringify({ source_path: source, mount_path: mountPath }) })).settings;
  await loadConfig();
};
$('#probe-auth-btn').onclick = async () => { await refreshAuth(true); await refreshAll(); };
$('#browse-workspace-btn').onclick = openWorkspacePicker;
$('#import-local-task-btn').onclick = openLocalTaskPicker;
$('#local-import-clear').onclick = () => {
  localImportItems = localImportItems.filter((item) => item.status === 'running');
  renderLocalImportItems();
};
$('#local-import-all').onclick = () => startLocalImportBatch(localImportItems.filter((item) => !['running', 'succeeded'].includes(item.status)));
$('#local-import-list').onclick = (event) => {
  const itemRoot = event.target.closest('[data-local-import-id]');
  if (!itemRoot) return;
  const item = localImportItems.find((candidate) => candidate.id === itemRoot.dataset.localImportId);
  if (!item) return;
  if (event.target.closest('[data-local-action="remove"]')) {
    localImportItems = localImportItems.filter((candidate) => candidate.id !== item.id);
    renderLocalImportItems();
    return;
  }
  const modeButton = event.target.closest('[data-local-mode]');
  if (modeButton) {
    item.mode = modeButton.dataset.localMode === 'new' ? 'new' : 'latest';
    item.status = 'ready';
    item.message = '等待启动';
    renderLocalImportItems();
    return;
  }
  if (event.target.closest('[data-local-action="start"]')) startLocalImportBatch([item]);
};
$('#local-import-list').onchange = (event) => {
  const itemRoot = event.target.closest('[data-local-import-id]');
  const item = itemRoot && localImportItems.find((candidate) => candidate.id === itemRoot.dataset.localImportId);
  const field = event.target.dataset.localField;
  if (!item || !field) return;
  item[field] = event.target.type === 'checkbox' ? event.target.checked : event.target.value;
};
$('#local-import-list').oninput = (event) => {
  const itemRoot = event.target.closest('[data-local-import-id]');
  const item = itemRoot && localImportItems.find((candidate) => candidate.id === itemRoot.dataset.localImportId);
  if (item && event.target.dataset.localField === 'prompt') item.prompt = event.target.value;
};
$$('[data-scheduler-mode]').forEach((button) => {
  button.onclick = () => setSchedulerMode(button.dataset.schedulerMode);
});
$('#workspace-parent').onclick = async () => { if (workspacePickerState.parent) await loadWorkspacePicker(workspacePickerState.parent, workspacePickerState.kind); };
$('#workspace-use-current').onclick = async () => {
  if (workspacePickerState.kind === 'local-import') {
    const path = workspacePickerState.current || '';
    $('#workspace-dialog').close();
    addLocalImportPaths([path]);
    return;
  }
  $('#project-dir').value = workspacePickerState.current || '';
  renderWorkspacePreview();
  $('#workspace-dialog').close();
};
$('#stats-window').onchange = refreshStats;
$('#refresh-btn').addEventListener('click', () => refreshAll(true).catch(() => {}));
$('#task-search').addEventListener('input', (event) => {
  taskFilters.query = event.target.value || '';
  renderTaskTable();
});
$('#task-status-filter').addEventListener('change', (event) => {
  taskFilters.status = event.target.value || '';
  renderTaskTable();
});
$('#task-owner-filter').addEventListener('change', (event) => {
  taskFilters.owner = event.target.value || '';
  renderTaskTable();
});
$('#task-sort-filter').addEventListener('change', (event) => {
  taskFilters.sort = event.target.value || 'updated_desc';
  localStorage.setItem('codexTaskSort', taskFilters.sort);
  renderTaskTable();
});
$('#task-filter-clear').addEventListener('click', () => {
  taskFilters.query = '';
  taskFilters.status = '';
  taskFilters.owner = '';
  taskFilters.sort = 'updated_desc';
  $('#task-search').value = '';
  $('#task-status-filter').value = '';
  $('#task-owner-filter').value = '';
  $('#task-sort-filter').value = taskFilters.sort;
  localStorage.setItem('codexTaskSort', taskFilters.sort);
  renderTaskTable();
});
$('#task-export').addEventListener('click', exportFilteredTasks);
$('#monitor-problem-only').addEventListener('change', (event) => {
  state.monitorProblemOnly = Boolean(event.target.checked);
  localStorage.setItem('codexMonitorProblemOnly', String(state.monitorProblemOnly));
  renderMonitorTable();
});
$$('[data-view]').forEach((btn) => { btn.onclick = () => setView(btn.dataset.view); if(!btn.title)btn.title=btn.textContent.trim(); });
$('#workspace-menu-toggle').onclick=()=>{const open=document.body.classList.toggle('show-workspace-nav');$('#workspace-menu-toggle').setAttribute('aria-expanded',String(open));$('#workspace-nav-backdrop').hidden=!open;};
function closeWorkspaceNav(){document.body.classList.remove('show-workspace-nav');$('#workspace-menu-toggle').setAttribute('aria-expanded','false');$('#workspace-nav-backdrop').hidden=true;}
$('#workspace-nav-backdrop').onclick=closeWorkspaceNav;
document.addEventListener('keydown',(event)=>{if(event.key==='Escape'&&document.body.classList.contains('show-workspace-nav')){closeWorkspaceNav();$('#workspace-menu-toggle').focus();}});
$$('[data-user-tab-target]').forEach((btn) => {
  btn.onclick = () => setUserTab(btn.dataset.userTabTarget);
  btn.addEventListener('keydown', (event) => {
    const tabs = $$('[data-user-tab-target]');
    const index = tabs.indexOf(btn);
    if (index < 0) return;
    let nextIndex = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
    if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = tabs.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    focusUserTab(tabs[nextIndex].dataset.userTabTarget);
  });
});
$$('[data-settings-tab]').forEach((btn) => {
  btn.onclick = () => setSettingsTab(btn.dataset.settingsTab);
  btn.addEventListener('keydown', (event) => {
    const tabs = $$('[data-settings-tab]');
    const index = tabs.indexOf(btn);
    if (index < 0) return;
    let nextIndex = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
    if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = tabs.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    focusSettingsTab(tabs[nextIndex].dataset.settingsTab);
  });
});

window.addEventListener('hashchange',()=>{const page=location.hash.slice(1);if(document.getElementById('view-'+page)&&page!==document.body.dataset.page)setView(page);});

async function initialize() {
  try {
    await loadConfig();
    setSettingsTab(state.settingsTab);
    const requested=location.hash.slice(1);
    setView(document.getElementById('view-'+requested)?requested:'orchestration');
    await poll();
  } catch (err) {
    $('#connection-banner').hidden = false;
    $('#connection-banner').textContent = `初始化失败：${err.message}，5 秒后重试。`;
    pollTimer = setTimeout(initialize, 5000);
  }
}
initialize();
