/* Verify the saved Review preview and both clipboard paths on a mounted app. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn, spawnSync} = require('node:child_process');
const {chromium} = require('playwright');

const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'mws-completion-browser-'));
const prefix = process.env.MWS_BASE_PATH || '';
const base = 'http://127.0.0.1:8804' + prefix;
const env = {...process.env, MARE_EDITOR_BROWSER_TEST: '1', MARE_DATA_DIR: temporary,
  MARE_EDITOR_TEST_PORT: '8804', MARE_EDITOR_TEST_SCRIPT_PREFIX: prefix};
const server = spawn('.venv/bin/python', ['tests/browser/server.py'], {env, stdio: ['ignore', 'ignore', 'pipe']});
let browser, log = '';
server.stderr.on('data', data => { log += data; });

(async () => {
  for (let i = 0; ; i++) {
    try { if ((await fetch(base + '/login')).ok) break; } catch {}
    if (i > 100 || server.exitCode !== null) throw Error('Fixture server did not start');
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  browser = await chromium.launch({headless: true,
    executablePath: process.env.MARE_BROWSER_EXECUTABLE || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
      writeText: async text => { window.copiedSummary = text; },
    }});
  });
  await page.goto(base + '/login');
  await page.locator('[name=username]').fill('editor-test');
  await page.locator('[name=password]').fill('temporary-editor-test-123');
  await Promise.all([page.waitForURL(base + '/'), page.getByRole('button', {name: 'Sign in', exact: true}).click()]);
  const {cid, template} = await (await page.request.get(base + '/__editor_test__')).json();
  await page.goto(base + '/settings/general');
  await page.locator('input[name=template]').setInputFiles(template);
  await Promise.all([page.waitForResponse(response => response.url().endsWith('/account/templates')),
    page.getByRole('button', {name: 'Upload & select template'}).click()]);
  await page.goto(base + '/cases/' + cid + '?tab=report');
  assert.equal(await page.locator('#completion-summary').isHidden(), true);
  const generate = page.getByRole('button', {name: 'Generate Word Report'});
  const generationStatus = page.locator('#report-generation-status');
  await page.route('**/report-job', route => route.abort(), {times: 1});
  await generate.click();
  await generationStatus.getByText('Could not reach MWS.', {exact: false}).waitFor();
  await page.locator('#generate-report-pdf').uncheck();
  // A report data refresh can finish while the job is being polled.
  await page.route('**/report-job', async route => {
    if (await page.locator('#report-job-status').textContent() === 'queued') {
      await page.evaluate(() => window.MareReport.refresh());
    }
    await route.continue();
  });
  await generate.click();
  await generationStatus.getByText('The Word report is saved in reports', {exact: false}).waitFor();
  await page.unroute('**/report-job');
  assert.equal(await generate.isEnabled(), true);
  const closed = spawnSync('.venv/bin/python', ['-c', 'from app import app, run\nwith app.app_context():\n run("UPDATE cases SET stage=3")'], {env});
  assert.equal(closed.status, 0, closed.stderr.toString());

  const caseURL = base + '/cases/' + cid + '?tab=review';
  await page.goto(caseURL);
  const section = page.locator('#completion-summary');
  const preview = section.getByRole('textbox', {name: 'Plain-text preview'});
  const copy = section.getByRole('button', {name: 'Copy summary'});
  await copy.waitFor();
  await page.getByRole('tab', {name: 'Report', exact: true}).click();
  assert.equal(await generate.isDisabled(), true);
  await page.getByRole('tab', {name: 'Review & Export', exact: true}).click();
  assert.equal(await copy.isDisabled(), true);
  assert.match(await preview.inputValue(), /PDF Report: Not configured/);
  await Promise.all([page.waitForURL(base + '/settings/general#completion-destinations'),
    section.getByRole('link', {name: 'Open Settings → General'}).click()]);
  await page.getByLabel('PDF report destination').fill('https://example.test/Shared Documents/Reports/');
  const share = '\\\\server\\MIP Packages\\R&D #1';
  await page.getByLabel('Standard MIP destination').fill(share);
  await Promise.all([page.waitForResponse(response => response.url().endsWith('/settings/completion-destinations')),
    page.getByRole('button', {name: 'Save completion summary destinations'}).click()]);
  await page.getByText('Completion summary destinations saved.', {exact: true}).waitFor();

  await page.goto(caseURL);
  await page.waitForFunction(() => !document.querySelector('#case-data-status').hasAttribute('aria-busy'));
  const text = await preview.inputValue();
  const heading = '=== MARE CASE COMPLETION NOTICE ===';
  const lines = text.split('\n');
  assert.equal(lines.length, 8);
  assert.deepEqual(lines.slice(0, 2), [heading, '']);
  assert.equal(lines.filter(line => line === heading).length, 1);
  assert.match(lines[2], /^Case number: /);
  assert.match(text, /https:\/\/example\.test\/Shared%20Documents\/Reports\//);
  assert.ok(lines[7].startsWith('MIP Package: ' + share + '\\'));
  assert.equal(await section.getByRole('link', {name: 'Open PDF Report'}).getAttribute('href'),
    lines[6].slice('PDF Report: '.length));
  assert.equal(await section.getByRole('link', {name: 'Open MIP Package'}).count(), 0);
  await copy.click();
  await section.getByText('Summary copied.', {exact: true}).waitFor();
  assert.equal(await page.evaluate(() => window.copiedSummary), text);

  await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', {value: undefined}));
  await copy.click();
  await section.getByText('Summary selected. Use your copy shortcut.', {exact: true}).waitFor();
  assert.deepEqual(await preview.evaluate(field => [field.readOnly, field.selectionStart, field.selectionEnd]),
    [true, 0, text.length]);
  const acknowledge = page.locator('#panel-review [name=acknowledge]');
  if (await acknowledge.isVisible()) await acknowledge.check();
  const [download] = await Promise.all([page.waitForEvent('download'),
    page.getByRole('button', {name: 'Download Standard MIP Archive'}).click()]);
  assert.ok(download.suggestedFilename().endsWith('.zip'));
  assert.equal(await download.failure(), null);
  await context.close();
  console.log('PASS: Report generation and recovery, completed summary, clipboard fallback, and Standard MIP download at ' + (prefix || '/'));
})().catch(error => {
  console.error(error);
  console.error(log);
  process.exitCode = 1;
}).finally(async () => {
  if (browser) await browser.close();
  server.kill('SIGTERM');
  if (server.exitCode === null && server.signalCode === null) await new Promise(resolve => server.once('exit', resolve));
  fs.rmSync(temporary, {recursive: true, force: true});
});
