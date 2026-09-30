/* Run against scripts/preview_console.py only; requires Playwright and Chrome. */
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require('playwright');
(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  const page = await browser.newPage({viewport: {width: 1536, height: 1080}});
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  const base = process.env.CONSOLE_TEST_URL || 'http://127.0.0.1:18086';
  const config = await (await page.request.get(`${base}/api/config`)).json();
  assert.equal(config.mode, 'simulator', 'UI tests must not run against live runners');
  assert.equal(config.ui_settings.auto_recover_enabled, false, 'Use the isolated preview fixture');
  assert.match(config.ui_settings.default_project_root, /k8scodex-preview-/, 'Refuse production data');
  await page.addInitScript(() => localStorage.setItem('codexUser', '{broken json'));
  await page.goto(base);
  await page.waitForSelector('.tv-card');
  await page.waitForFunction(() => document.querySelector('#connection-status').textContent.startsWith('已同步'));
  assert.equal(await page.locator('.tv-card').count(), 6);
  assert.equal(await page.locator('#kpi-grid .kpi').nth(2).locator('strong').innerText(), '2');
  const screenshot = async name => {
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.mouse.move(0, 0);
    await page.screenshot({path: path.join(__dirname, '../reports/ui', `${name}.png`), fullPage: true, animations: 'disabled'});
  };
  const nav = async view => {
    await page.locator(`.tabs [data-view="${view}"]`).click();
    await page.waitForSelector(`#view-${view}.active`);
  };
  await screenshot('overview');
  await page.locator('#monitor-search').fill('数据管道');
  assert.equal(await page.locator('.tv-card').count(), 1);
  await page.locator('#monitor-search').fill('');
  await page.locator('#monitor-problem-only').check();
  assert.equal(await page.locator('.tv-card').count(), 1);
  await page.locator('#monitor-problem-only').uncheck();
  await page.locator('.tv-card').filter({hasText: 'API 服务'}).locator('[data-action="logs"]').click();
  await page.waitForFunction(() => document.querySelector('#terminal-output').textContent.includes('模拟演示'));
  await screenshot('terminal');
  await page.locator('#terminal-dialog [data-dialog-close]').click();
  // Regression: card stop previously referenced a missing stopTask function.
  await page.locator('.tv-card').filter({hasText: 'API 服务'}).locator('[data-action="stop"]').click();
  await page.waitForSelector('#run-confirm-dialog[open]');
  await page.locator('#run-confirm-cancel').click();
  for (const view of ['tasks', 'stats', 'audit', 'users', 'settings']) {
    await nav(view);
    if (view === 'stats') await page.waitForSelector('#stats-chart .chart-bg');
    if (view === 'users') await page.waitForSelector('.user-row');
    await screenshot(view);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${view} desktop overflow`);
  }
  for (const tab of ['auth', 'throughput', 'recovery', 'governance', 'base']) {
    await page.locator(`[data-settings-tab="${tab}"]`).click();
    assert(await page.locator(`#settings-panel-${tab}`).isVisible());
  }
  await nav('monitor');
  await page.locator('#theme-toggle').click();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
  await screenshot('overview-dark');
  await page.locator('#theme-toggle').click();
  await page.setViewportSize({width: 390, height: 844});
  for (const view of ['monitor', 'tasks', 'stats', 'audit', 'users', 'settings']) {
    await nav(view);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${view} mobile overflow`);
    if (view === 'monitor' || view === 'tasks' || view === 'settings') await screenshot(`${view}-mobile`);
  }
  await page.setViewportSize({width: 1536, height: 1080});
  await nav('monitor');
  await page.route('**/api/metrics', route => route.abort('failed'));
  await page.locator('#refresh-btn').click();
  await page.waitForSelector('#connection-banner:not([hidden])');
  assert((await page.locator('#connection-banner').innerText()).includes('最近一次数据'));
  await page.unroute('**/api/metrics');
  await page.locator('#refresh-btn').click();
  await page.waitForFunction(() => document.querySelector('#connection-banner').hidden);
  // Create and edit a draft via the UI, then run the simulator and delete it.
  await nav('tasks');
  await page.locator('#task-create-button').click();
  const title = `UI regression ${Date.now()}`;
  await page.locator('#task-form [name="title"]').fill(title);
  await page.locator('#task-form [name="prompt"]').fill('UI verification in simulator');
  await page.locator('#task-form button[type="submit"]').click();
  const row = page.locator('#task-table tr').filter({hasText: title});
  await row.waitFor();
  await row.locator('button.edit').click();
  await page.locator('#edit-form [name="prompt"]').fill('Edited simulator task');
  await page.locator('#edit-form button[value="save"]').click();
  await page.waitForFunction(() => !document.querySelector('#edit-dialog').open);
  await row.locator('button.start').click();
  await page.locator('#run-confirm-approve').click();
  await page.waitForFunction(title => Array.from(document.querySelectorAll('#task-table tr')).some(row => row.textContent.includes(title) && row.textContent.includes('已完成')), title);
  await row.locator('button.delete').click();
  await page.locator('#run-confirm-approve').click();
  await row.waitFor({state:'detached'});
  assert.deepEqual(errors, []);
  console.log('UI smoke OK: six pages, light/dark/mobile, filters, logs, confirmation, outage recovery, create/edit/start/delete. No page errors.');
  await browser.close();
})().catch(err => {console.error(err);process.exit(1)});
