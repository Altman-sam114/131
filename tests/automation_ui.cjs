/* Run with a Codex browser tab binding; all UI operations use its documented API.
 * Requires an isolated scripts/preview_workbench.py server, never a live CLI server.
 * Example in cua_repl: (await import('/absolute/path/tests/automation_ui.cjs')).default(tab)
 */
const assert = require('node:assert/strict');

module.exports = async function automationUI(tab) {
  const page = tab.playwright;
  assert.match(await page.locator('#auto-service').innerText(), /模拟环境/);
  const title = `UI contract ${Date.now()}`;
  const inputValue = selector => page.evaluate(selector => document.querySelector(selector).value, selector);
  const values = () => page.evaluate(() => Array.from(document.querySelectorAll('.auto-relay-slot'), row => ({
    prompt: row.querySelector('[data-slot-field="prompt"]').value,
    at: row.querySelector('[data-slot-field="at"]').value,
  })));
  const closed = id => page.locator(id).waitFor({state:'hidden'});

  await page.locator('#auto-new').click();
  assert.match(await inputValue('#auto-project'), /fleet-workbench-demo-/);
  await page.locator('#auto-prompt').fill(title);
  await page.locator('[data-auto-quick="tomorrow"][data-target="auto-start"]').click();
  await page.locator('#auto-enabled').uncheck();
  await page.locator('[data-auto-close="auto-editor"]').first().click();
  await page.locator('#auto-new').click();
  assert.equal(await inputValue('#auto-prompt'), title, 'new-task draft must survive closing');
  await page.locator('#auto-save').click();
  await closed('#auto-editor');
  await page.locator('[data-auto-tab="library"]').click();
  await page.locator('#auto-filter').selectOption('paused');
  await page.locator('#auto-search').fill(title);
  await page.locator('#auto-cards .auto-card').waitFor({state:'visible'});
  assert.equal(await page.locator('#auto-cards .auto-card').count(), 1);
  assert.equal(await page.locator('#auto-cards .auto-card-title').innerText(), title, 'title should derive from prompt');
  await page.locator('#auto-cards [data-auto-reschedule]').click();
  await page.locator('[data-auto-quick="hour"][data-target="auto-reschedule-at"]').click();
  const target = await inputValue('#auto-reschedule-at');
  await page.locator('#auto-reschedule-save').click();
  await closed('#auto-reschedule');
  await page.locator('#auto-cards [data-auto-edit]').first().click();
  assert.equal(await inputValue('#auto-start'), target);
  assert.equal(await inputValue('#auto-prompt'), title);
  assert.equal(await page.evaluate(()=>document.querySelector('#auto-enabled').checked), false);
  await page.locator('[data-auto-close="auto-editor"]').first().click();

  await page.locator('#auto-relay').click();
  assert.equal(await page.locator('.auto-relay-slot').count(), 3);
  await page.locator('[data-slot-field="prompt"]').nth(0).fill(title+' A');
  await page.locator('[data-slot-field="prompt"]').nth(1).fill(title+' B');
  await page.locator('[data-auto-slot="remove"][data-index="2"]').click();
  assert.equal(await page.locator('.auto-relay-slot').count(), 2);
  await page.locator('#auto-relay-add').click();
  await page.locator('[data-slot-field="prompt"]').nth(2).fill(title+' C');
  await page.locator('#auto-relay-night').click();
  const before = await values();
  assert(before[0].at.endsWith('T01:00'));
  assert(before[1].at.endsWith('T06:00'));
  await page.locator('[data-auto-slot="down"][data-index="0"]').click();
  const moved = await values();
  assert.deepEqual(moved.map(s=>s.at), before.map(s=>s.at));
  assert.equal(moved[0].prompt, before[1].prompt);
  await page.locator('[data-auto-slot="copy"][data-index="1"]').click();
  assert.equal(await page.locator('.auto-relay-slot').count(), 4);
  const copied = await values();
  assert.equal(copied[3].prompt, copied[1].prompt);
  assert(copied[3].at > copied[2].at);
  await page.locator('[data-auto-close="auto-relay-dialog"]').first().click();
  await page.locator('#auto-relay').click();
  assert.deepEqual(await values(), copied, 'batch draft preserves contents and order');
  await page.locator('#auto-relay-save').click();
  await closed('#auto-relay-dialog');
  assert.match(await page.locator('#auto-feedback').innerText(), /4 个任务已安排/);

  await page.locator('[data-auto-calendar="month"]').click();
  await page.locator('#auto-calendar.month').waitFor({state:'visible'});
  assert.equal(await page.locator('#auto-calendar .auto-day').count(), 42);
  await page.locator('#auto-calendar .auto-more-events').first().click();
  await page.locator('#auto-day-dialog').waitFor({state:'visible'});
  assert.equal(await page.locator('#auto-day-list .auto-agenda-item').count(), 4);
  await page.locator('[data-auto-close="auto-day-dialog"]').click();
  await page.locator('[data-auto-calendar="list"]').click();
  await page.locator('#auto-calendar.list').waitFor({state:'visible'});
  assert.equal(await page.locator('#auto-calendar .auto-day').count(), 7);
  await page.locator('[data-auto-calendar="week"]').click();
  await page.locator('#auto-calendar.week').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth), true);
  return {passed: true, title, checks: 'create, automatic title, pause, single/batch drafts, reschedule, add/remove/copy/reorder, night preset, batch save, three calendar views, full day list, overflow'};
};
