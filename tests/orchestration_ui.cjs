/* Only scripts/preview_orchestration.py. Refuses live runners and external requests. */
const assert=require('node:assert/strict');
const path=require('node:path');
const fs=require('node:fs');
const {chromium}=require('playwright');
(async()=>{
 const base=process.env.CONSOLE_TEST_URL||'http://127.0.0.1:18089';
 assert.equal(new URL(base).hostname,'127.0.0.1');
 const browser=await chromium.launch({channel:'chrome',headless:true});
 const page=await browser.newPage({viewport:{width:1440,height:1000}});
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.route('**/*',route=>new URL(route.request().url()).hostname==='127.0.0.1'?route.continue():route.abort());
 const api=async(p,body,method='POST')=>{const r=await page.request.fetch(base+'/api/v2'+p,{method:body===undefined?'GET':method,data:body,headers:{'X-Codex-User':'admin'}});assert.equal(r.status(),200,await r.text());return r.json();};
 try{
  const config=await(await page.request.get(base+'/api/config')).json();assert.equal(config.mode,'simulator');assert.equal(config.ui_settings.auto_recover_enabled,false);assert.match(config.ui_settings.default_project_root,/k8scodex-workflow-preview-/);
  await page.goto(base);await page.locator('.tabs [data-view="orchestration"]').click();
  await page.locator('#flow-project-list button').filter({hasText:'队列模拟验收'}).click();
  await page.locator('#flow-project-content h3').filter({hasText:'队列模拟验收'}).waitFor();
  let projects=(await api('/projects')).projects;const q=projects.find(p=>p.name==='队列模拟验收');
  await page.locator('#flow-rules-form [name="mode"]').selectOption('resilient');
  await page.locator('#flow-rules-form [name="retry_minutes"]').fill('70');
  await page.locator('#flow-model').fill('fixture/gemini');await page.locator('#flow-model').dispatchEvent('change');
  await page.waitForFunction(()=>!document.querySelector('#flow-effort').disabled);
  await page.locator('#flow-effort').selectOption('low');
  await page.locator('#flow-rules-form button.primary').click();
  await page.waitForFunction(()=>document.querySelector('#flow-feedback').textContent.includes('运行规则已保存'));
  let detail=(await api('/projects/'+q.id)).project;assert.equal(detail.policy.failure_cooldown,4200);assert.equal(detail.default_model_ref.effort,'low');
  // A rule draft must survive remote project updates while focus is elsewhere.
  await page.locator('#flow-rules-form [name="retry_minutes"]').fill('75');await page.locator('#flow-search').focus();
  await api('/projects/'+q.id,{name:'队列模拟验收',expected_revision:detail.revision},'PATCH');
  await page.waitForTimeout(1900);assert.equal(await page.locator('#flow-rules-form [name="retry_minutes"]').inputValue(),'75');
  await page.locator('#flow-rules-form button.primary').click();
  await page.waitForTimeout(300);
  await page.locator('#flow-schedule-form [name="enabled"]').check();
  await page.locator('#flow-schedule-form [name="interval_hours"]').fill('6');await page.locator('#flow-schedule-form [name="duration_minutes"]').fill('90');
  await page.locator('#flow-schedule-form button').click();
  await page.waitForFunction(()=>document.querySelectorAll('.flow-calendar-day').length===42);
  detail=(await api('/projects/'+q.id)).project;assert.equal(detail.schedule.rule.window_duration,5400);assert.equal(detail.schedule.rule.interval_seconds,21600);
  // Pause this schedule so deterministic run tests can start immediately.
  await api('/projects/'+q.id+'/schedule',{enabled:false,rule:detail.schedule.rule,expected_revision:detail.schedule.revision},'PATCH');
  const original=detail.tasks.map(t=>t.id);
  await page.locator('[data-flow-move="'+original[2]+'"][data-direction="-1"]').click();
  await page.waitForTimeout(250);detail=(await api('/projects/'+q.id)).project;assert.deepEqual(detail.tasks.map(t=>t.id),[original[0],original[2],original[1]]);
  await page.locator('[data-flow-edit-task="'+original[0]+'"]').click();
  await page.locator('#flow-task-form [name="objective"]').fill('UI 草稿不会被轮询覆盖');
  await api('/projects/'+q.id,{name:'队列模拟验收',expected_revision:detail.revision},'PATCH');
  await page.waitForTimeout(1900);assert.equal(await page.locator('#flow-task-form [name="objective"]').inputValue(),'UI 草稿不会被轮询覆盖');
  await page.locator('#flow-task-form button.primary').click();await page.locator('#flow-task-dialog').waitFor({state:'hidden'});
  await page.locator('[data-flow-action="start"]').click();
  await page.waitForSelector('[data-flow-review="'+original[0]+'"]');
  assert.equal((await api('/tasks/'+original[2]+'/runs')).runs.length,0,'queue waits for manual review');
  await page.locator('[data-flow-review="'+original[0]+'"]').click();
  await page.locator('#flow-review-form [name="decision"]').selectOption('approve');await page.locator('#flow-review-form button.primary').click();
  await page.locator('#flow-review-dialog').waitFor({state:'hidden'});
  await page.waitForFunction(id=>document.querySelector('[data-flow-task="'+id+'"]')?.textContent.includes('已完成'),original[0]);
  await page.locator('[data-flow-history="'+original[0]+'"]').click();
  await page.locator('[data-flow-artifact-task="'+original[0]+'"][data-ref="handoff"]').first().click();
  await page.waitForFunction(()=>Array.from(document.querySelectorAll('.flow-history pre')).some(n=>!n.hidden&&n.textContent.includes('模拟交接')));
  await page.locator('#flow-history-dialog [data-flow-close]').click();
  await page.locator('[data-flow-action="pause"]').click();
  await page.waitForTimeout(1200);assert.equal((await api('/projects/'+q.id)).project.enabled,false);
  fs.mkdirSync(path.join(__dirname,'../reports/ui/orchestration'),{recursive:true});
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:1000});await page.waitForTimeout(100);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,'overflow at '+width);
   await page.evaluate(()=>window.scrollTo(0,0));
   assert((await page.locator('.flow-check-label').first().boundingBox()).height<100,'checkbox labels must remain readable');
   await page.screenshot({path:path.join(__dirname,'../reports/ui/orchestration',width+'.png'),fullPage:true});
  }
  await page.setViewportSize({width:1440,height:1000});
  await page.locator('#flow-new-project').click();await page.locator('#flow-project-form [name="name"]').fill('新建 UI 项目');await page.locator('#flow-project-form [name="canonical_workspace"]').fill(config.ui_settings.default_project_root+'/new-project');await page.locator('#flow-project-form [name="review_policy"]').selectOption('self_report');await page.locator('#flow-project-form button.primary').click();await page.locator('#flow-project-dialog').waitFor({state:'hidden'});
  projects=(await api('/projects')).projects;assert.equal(projects.find(p=>p.name==='新建 UI 项目').default_review_policy,'self_report');
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({passed:true,checks:17,widths:[1440,390,320],browserErrors:errors,coverage:'dynamic model/effort, rules, retained drafts, schedule/calendar, queue order, edit, start, review gate/approve, handoff, pause, project creation, mobile overflow'}));
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
