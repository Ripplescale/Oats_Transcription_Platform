// Synthetic popup QA. Never opens an audio device or starts a native recording.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');

(async () => {
  const root = process.argv[2] ? path.resolve(process.argv[2]) : path.resolve(__dirname, '../../public');
  const output = process.argv[3] ? path.resolve(process.argv[3]) : path.resolve(__dirname, '../test-results');
  const server = http.createServer((req, res) => {
    const name = req.url.slice(1);
    if (!['meeting-prompt.html', 'meeting-prompt.js', 'meeting-prompt.css', 'oats-buddy.png'].includes(name)) { res.writeHead(404).end(); return; }
    res.setHeader('Content-Type', name.endsWith('.png') ? 'image/png' : name.endsWith('.js') ? 'text/javascript' : name.endsWith('.css') ? 'text/css' : 'text/html');
    res.setHeader('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'");
    res.end(fs.readFileSync(path.join(root, name)));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true, channel: process.env.OATS_BROWSER_CHANNEL });
    for (const { scenario, app } of [
      { scenario: 'record', app: 'Microsoft Teams' },
      { scenario: 'dismiss', app: 'Microsoft Teams' },
      { scenario: 'escape', app: 'Zoom' },
      { scenario: 'keyboard-record', app: 'Zoom' },
      { scenario: 'keyboard-dismiss', app: 'Zoom' },
      { scenario: 'error', app: 'Microsoft Teams' },
      { scenario: 'expired', app: 'Microsoft Teams' },
    ]) {
      const page = await browser.newPage({ viewport: { width: 278, height: 64 } });
      const assertFits = async () => assert.equal(await page.evaluate(() => (
        document.documentElement.scrollHeight <= innerHeight
        && document.documentElement.scrollWidth <= innerWidth
        && [...document.querySelectorAll('button')].every(button => {
          const bounds = button.getBoundingClientRect();
          return bounds.top >= 0 && bounds.left >= 0 && bounds.bottom <= innerHeight && bounds.right <= innerWidth;
        })
        && document.querySelector('h1').getBoundingClientRect().right <= document.querySelector('.actions').getBoundingClientRect().left
      )), true, 'Prompt and actions fit the approved window');
      await page.addInitScript(({ scenario, app }) => {
        window.calls = [];
        window.__TAURI__ = { core: { invoke: async (command, args) => {
          window.calls.push({ command, args });
          if (command === 'meeting_prompt') return scenario === 'expired' ? null : { id: 7, app };
          if (command !== 'respond_to_meeting') throw Error('Unexpected command');
          if (scenario === 'error' && args.record) throw Error('Open oats and finish setup first');
        } } };
      }, { scenario, app });
      await page.goto(`http://127.0.0.1:${server.address().port}/meeting-prompt.html`);
      await page.waitForFunction(() => { const buddy = document.querySelector('.brand img'); return buddy?.complete && buddy.naturalWidth > 0; });
      if (scenario === 'expired') {
        await page.getByText('This call prompt has expired.').waitFor();
        assert.equal(await page.locator('#record').isDisabled(), true);
        assert.equal(await page.locator('#dismiss').isDisabled(), true);
        await assertFits();
      } else {
        await page.getByRole('heading', { name: app === 'Microsoft Teams' ? 'Teams call' : 'Zoom call', exact: true }).waitFor();
        await page.getByText('Detected', { exact: true }).waitFor();
        await assertFits();
        if (scenario === 'record' || scenario === 'keyboard-record') {
          fs.mkdirSync(output, { recursive: true });
          await page.screenshot({ path: path.join(output, scenario === 'record' ? 'meeting-prompt.png' : 'meeting-prompt-zoom.png') });
        }
        if (scenario === 'record') {
          await page.locator('#record').click();
          await page.locator('#record').dispatchEvent('click');
        } else if (scenario === 'dismiss') await page.locator('#dismiss').click();
        else if (scenario === 'escape') await page.keyboard.press('Escape');
        else if (scenario.startsWith('keyboard-')) {
          await page.keyboard.press('Tab');
          assert.equal(await page.evaluate(() => document.activeElement.id), 'record');
          if (scenario === 'keyboard-dismiss') {
            await page.keyboard.press('Tab');
            assert.equal(await page.evaluate(() => document.activeElement.id), 'dismiss');
          }
          await page.keyboard.press('Enter');
        }
        else {
          await page.locator('#record').click();
          await page.getByText('Open oats and finish setup first').waitFor();
          await assertFits();
          await page.locator('#dismiss').click();
        }
        const calls = await page.evaluate(() => window.calls.filter(c => c.command === 'respond_to_meeting'));
        assert.equal(calls.length, scenario === 'error' ? 2 : 1);
        assert.deepEqual(calls[0].args, { id: 7, record: ['record', 'keyboard-record', 'error'].includes(scenario) });
        if (scenario === 'error') assert.deepEqual(calls[1].args, { id: 7, record: false });
      }
      await page.close();
      console.log(`PASS: ${app} ${scenario}`);
    }
  } finally { await browser?.close(); server.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
