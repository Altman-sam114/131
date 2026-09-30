const assert = require('node:assert/strict');
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 const page=await browser.newPage({viewport:{width:1536,height:1080}});
 const base=process.env.CONSOLE_TEST_URL||'http://127.0.0.1:18087';
 const config=await(await page.request.get(base+'/api/config')).json();
 assert.equal(config.mode,'simulator');assert.match(config.ui_settings.default_project_root,/k8scodex-preview-/);
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const nav=async name=>{await page.locator(`.tabs [data-view=${name}]`).click();await page.waitForSelector(`#view-${name}.active`);};
 const shot=async name=>{await page.mouse.move(0,0);await page.screenshot({path:`reports/ui/v3-${name}.png`,fullPage:true,animations:'disabled'});};
 await page.goto(base);await page.locator('.tv-card').first().waitFor();await shot('overview');
 const backgrounds=await page.locator('#kpi-grid .kpi').evaluateAll(nodes=>nodes.map(n=>getComputedStyle(n).backgroundColor));assert(new Set(backgrounds).size===4);
 await nav('projects');await page.locator('.project-item').first().waitFor();assert.equal(await page.locator('.project-item').count(),3);
 await page.locator('.history-item').first().waitFor();assert(await page.locator('.prompt-message pre').innerText());await shot('projects');
 await page.locator('[data-conversation=save]').click();await page.locator('#prompt-editor-form [name=title]').fill('Browser prompt verification');await page.locator('#prompt-editor-form [name=content]').fill('Validate persistent prompts and task reuse.');await page.locator('#prompt-editor-form button[type=submit]').click();await page.waitForFunction(()=>!document.querySelector('#prompt-editor').open);
 await nav('prompts');const card=page.locator('.prompt-card').filter({hasText:'Browser prompt verification'});await card.waitFor();await card.locator('[data-prompt=edit]').click();await page.locator('#prompt-editor-form [name=content]').fill('Updated persistent prompt.');await page.locator('#prompt-editor-form button[type=submit]').click();await page.waitForFunction(()=>!document.querySelector('#prompt-editor').open);await card.locator('[data-prompt=favorite]').click();
 await page.reload();await nav('prompts');await card.waitFor();assert((await card.innerText()).includes('Updated persistent prompt.'));await shot('prompts');await card.locator('[data-prompt=use]').click();assert.equal(await page.locator('#task-form [name=prompt]').inputValue(),'Updated persistent prompt.');await page.locator('#task-create-dialog [data-dialog-close]').click();await nav('prompts');await card.locator('[data-prompt=archive]').click();await card.waitFor({state:'detached'});
 await nav('monitor');await page.locator('.tv-card').filter({hasText:'API 服务'}).locator('[data-action=terminal]').click();await page.waitForFunction(()=>document.querySelector('.xterm-screen')?.innerText.includes('TERMINAL TRANSPORT DEMO'));
 const first=await page.locator('.xterm-screen').innerText();await page.waitForFunction(old=>document.querySelector('.xterm-screen').innerText!==old,first);assert.equal(await page.locator('.xterm').count(),1);assert((await page.locator('.xterm-screen').innerText()).includes('✓ Workspace inspected'));
 await shot('terminal');
 let requests=0;page.on('request',req=>{if(req.url().includes('/terminal?'))requests++;});await nav('projects');await page.waitForTimeout(1000);const stopped=requests;await page.waitForTimeout(1200);assert.equal(requests,stopped,'hidden terminal page must stop polling');
 await nav('stats');await page.locator('#stats-chart .chart-series').first().waitFor();const chart=page.locator('#stats-chart');const box=await chart.boundingBox();await page.mouse.move(box.x+box.width*.5,box.y+box.height*.5);await page.waitForSelector('.chart-tooltip.show');const tooltipBox=await page.locator('.chart-tooltip.show').first().boundingBox();assert(tooltipBox.y >= box.y-80, 'tooltip must stay attached to chart');const band=await page.locator('#stats-chart .chart-x-band').evaluate(el=>({fill:getComputedStyle(el).fill,opacity:getComputedStyle(el).fillOpacity}));assert.notEqual(band.fill,'rgb(0, 0, 0)');assert(Number(band.opacity)<.15);await page.screenshot({path:'reports/ui/v3-stats-hover.png',fullPage:true,animations:'disabled'});await shot('stats');
 for(const view of ['tasks','audit','users','settings']){await nav(view);await shot(view);}
 await nav('projects');await page.locator('#theme-toggle').click();await shot('projects-dark');await nav('stats');await shot('stats-dark');await page.locator('#theme-toggle').click();
 await page.setViewportSize({width:390,height:844});
 for(const view of ['monitor','projects','prompts','terminal','tasks','stats','audit','users','settings']){await nav(view);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`${view} mobile overflow`);await shot(`${view}-mobile`);}
 assert.deepEqual(errors,[]);await browser.close();console.log('Workspace UI OK: nine views, semantic color, project history, persistent prompt CRUD/reuse, true ANSI terminal redraw, inactive polling, chart hover, mobile and dark.');
})().catch(e=>{console.error(e);process.exit(1)});
