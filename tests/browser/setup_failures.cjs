// Run against a fresh isolated Compose instance: NODE_PATH=<playwright node_modules> node tests/browser/setup_failures.cjs <base-url>
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
(async () => {
 const browser = await chromium.launch({headless:true});
 try {
  const page = await browser.newPage({httpCredentials:{username:'fixture-admin',password:'fixture-password-123'}});
  await page.goto(process.argv[2]);
  if (await page.locator('[name=username]').count()) {
  await page.locator('[name=username]').fill('fixture-admin');
  await page.locator('[name=password]').fill('fixture-password-123');
  await page.locator('[name=confirm]').fill('fixture-password-123');
  await page.getByRole('button', {name:'Create account'}).click();
  await page.getByRole('button', {name:'Continue to dashboard'}).click();
  await page.locator('.card[data-card=addon]').waitFor();
  }
  assert.equal(await page.locator('#retrysetup').isVisible(), false);
  // Network boundaries simulate a partial source failure and rejected restart.
  let applyAttempts = 0;
  await page.route('**/api/setup/apply', route => {
   if (++applyAttempts === 1) return route.fulfill({status:500,json:{detail:'fixture save failure'}});
   return route.fulfill({json:{ok:true,results:{addon:{ok:true},tmdb:{ok:false,detail:'Check the API key'}}}});
  });
  await page.route('**/api/settings/restart', route => route.fulfill({status:409,json:{detail:'configuration cannot restart: invalid settings'}}));
  const addon = page.locator('.card[data-card=addon]');
  await addon.locator('.swi').check();
  await addon.locator('[data-key="url"]').fill('http://example.test/manifest.json');
  await page.locator('#publicurl').fill('');
  await page.locator('#gobtn').click();
  assert.match(await page.locator('#gomsg').innerText(), /server address/i);
  assert.equal(applyAttempts, 0);
  await page.locator('#publicurl').fill('http://192.168.1.50:8011');
  await page.locator('#gobtn').click();
  await page.getByText(/Could not save:.*fixture save failure/).waitFor();
  assert.equal(await addon.locator('[data-key="url"]').inputValue(), 'http://example.test/manifest.json');
  assert.equal(await page.locator('#gobtn').isEnabled(), true);
  await page.locator('#gobtn').click();
  await page.getByText('Check the API key').waitFor();
  assert.match(await page.locator('#gomsg').innerText(), /retry/i);
  assert.equal(await page.locator('#retrysetup').isVisible(), true);
  await page.getByRole('button', {name:'Finish →'}).click();
  await page.getByText(/configuration cannot restart/).waitFor({timeout:3000});
  assert.equal(await page.locator('#gobtn').isEnabled(), true);
  // Error payloads, incomplete statuses and the old boot cannot confirm a restart.
  for (const [status, json] of [
   [503,{detail:'unavailable'}], [200,{}], [200,{boot_id:'next'}],
   [200,{boot_id:'old',restart_pending:false}], [200,{boot_id:'next',restart_pending:true}],
   [200,{boot_id:'next',restart_pending:false}]
  ]) {
   await page.route('**/api/settings/status.json',r=>r.fulfill({status,json}),{times:1});
   const applied=await page.evaluate(async()=>{
    try {return await restartApplied({boot_id:'old'});} catch {return false;}
   });
   assert.equal(applied, json.boot_id==='next' && json.restart_pending===false);
  }
  await page.goto(new URL('/tune#sec-identity', process.argv[2]).href);
  await page.route('**/api/settings/save', route => route.fulfill({
   status:400, json:{detail:'fixture validation error'}
  }));
  await page.locator('[data-key=ADDON_NAME]').fill('Example picker');
  assert.equal(await page.locator('.restartbtn').first().isVisible(), false);
  await page.locator('.savebtn').first().click();
  await page.getByText(/fixture validation error/).first().waitFor();
  await page.unroute('**/api/settings/save');
  await page.route('**/api/settings/save', route => route.fulfill({
   json:{restart_needed:true,changed:['ADDON_NAME']}
  }));
  await page.locator('.savebtn').first().click();
  page.once('dialog', dialog => dialog.accept());
  await page.locator('.restartbtn').first().click();
  await page.getByText(/configuration cannot restart/).first().waitFor();
  assert.equal(await page.locator('.restartbtn').first().isEnabled(), true);
  console.log('Wizard and Tune save failure, retry, partial failure and rejected restart passed');
 } finally { await browser.close(); }
})().catch(e=>{ console.error(e); process.exit(1); });
