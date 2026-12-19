/* Fictional transcript and silent audio; OS clipboard, native models and recording are unused. */
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { installFixture } = require('./xx-fixture.cjs');

async function main() {
  const output = path.resolve(process.argv[2] || 'frontend/test-artifacts/xx-transcript-bubbles');
  fs.mkdirSync(output, { recursive: true });
  const root = path.resolve(__dirname, '../../out');
  const mime = { '.html': 'text/html', '.txt': 'text/x-component', '.js': 'application/javascript', '.css': 'text/css', '.ttf': 'font/ttf', '.png': 'image/png', '.svg': 'image/svg+xml' };
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, 'http://localhost');
    let file = path.resolve(root, '.' + (url.pathname === '/' ? '/index.html' : decodeURIComponent(url.pathname)));
    if (!file.startsWith(root + path.sep)) { response.writeHead(403); return response.end(); }
    if (!path.extname(file)) file += '.html';
    if (url.searchParams.has('_rsc') && file.endsWith('.html')) file = file.replace(/\.html$/, '.txt');
    if (!fs.existsSync(file) || !fs.statSync(file).isFile()) { response.writeHead(404); return response.end(); }
    response.setHeader('Content-Type', mime[path.extname(file)] || 'application/octet-stream');
    fs.createReadStream(file).pipe(response);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser, page;
  const report = { fictional_fixture: true, native_execution: false, actual_recording: false, os_clipboard: false, checks: [], screenshots: [], page_errors: [] };
  try {
    browser = await chromium.launch({ channel: 'msedge', headless: true });
    page = await browser.newPage({ viewport: { width: 920, height: 740 } });
    page.on('pageerror', error => report.page_errors.push(error.message));
    await installFixture(page);
    await page.addInitScript(() => {
      const original = window.__TAURI_INTERNALS__.invoke;
      window.qaClipboard = '';
      window.qaBubbleRows = [];
      window.qaRetryRevision = 1;
      window.qaSegmentRetries = [];
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async text => { window.qaClipboard = String(text); } } });
      const extra = [
        { id: 'legacy-source', text: 'An older combined recording keeps a neutral source label.', timestamp: '15:05', audio_start_time: 100, audio_end_time: 120, source_track: 'mixed' },
        { id: 'missing-source', text: 'Source information was not saved.\n\nReference: ' + 'LongReferenceToken'.repeat(40), timestamp: '15:06', audio_start_time: 120, audio_end_time: 140 },
        { id: 'short-source', text: 'Yes.', timestamp: '15:07', audio_start_time: 140, audio_end_time: 142, source_track: 'system' },
      ];
      window.__TAURI_INTERNALS__.invoke = async (command, args = {}) => {
        if (command === 'preview_local_segment_retry') {
          window.qaCalls.push({ command, args });
          const row = window.qaBubbleRows.find(item => item.id === args.segmentId);
          if (args.meetingId !== 'qa-meeting' || !row) throw Error('Unknown fictional retry source');
          return new Promise(resolve => window.qaSegmentRetries.push((previewText, overrides = {}) => resolve({
            state: 'preview', meeting_id: args.meetingId, job_id: 'qa-job', segment_id: row.id,
            original_text: row.text, preview_text: previewText, source_track: row.source_track,
            start_seconds: row.audio_start_time, end_seconds: row.audio_end_time, ...overrides,
          })));
        }
        if (command === 'load_transcript_workspace' && args.meetingId === 'qa-meeting') {
          const workspace = await original(command, args);
          return { ...workspace, segments_revision: window.qaRetryRevision, segment_metadata: { ...workspace.segment_metadata, fifth: {
            source_track: 'system', call_speakers: [{ app: 'Zoom', name: 'Priya', start: 80, end: 98 }],
          } } };
        }
        if (command === 'api_get_meeting_transcripts') {
          const result = await original(command, { ...args, limit: 500, offset: 0 });
          const rows = [...result.transcripts, ...extra];
          window.qaBubbleRows = structuredClone(rows);
          return { transcripts: rows.slice(args.offset, args.offset + args.limit), total_count: rows.length, has_more: args.offset + args.limit < rows.length };
        }
        return original(command, args);
      };
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/meeting-details?id=qa-meeting`);
    await page.getByRole('textbox', { name: 'Meeting notes', exact: true }).waitFor();
    await page.getByRole('button', { name: 'Show transcript', exact: true }).click();
    const transcript = page.getByRole('region', { name: 'Transcript', exact: true });
    await transcript.locator('article[data-segment-id="missing-source"]').waitFor({ state: 'attached' });
    assert.deepEqual(await transcript.locator('article').evaluateAll(rows => rows.map(row => row.dataset.segmentId)), ['first', 'second', 'third', 'fourth', 'fifth', 'legacy-source', 'missing-source', 'short-source']);
    const setMode = async mode => {
      await page.getByRole('button', { name: 'Settings', exact: true }).click();
      await page.getByRole('group', { name: 'Display mode', exact: true }).getByRole('button', { name: mode, exact: true }).click();
      await page.keyboard.press('Escape');
    };
    const label = id => transcript.locator(`article[data-segment-id="${id}"] .xx-transcript-source-label`);
    assert.equal(await label('first').innerText(), 'Maya');
    assert.equal(await label('second').innerText(), 'You');
    assert.equal(await label('fifth').innerText(), 'Priya (Zoom)');
    assert.equal(await label('short-source').innerText(), 'Them');
    assert.equal(await label('missing-source').count(), 0);
    assert.equal(await transcript.getByText('Processing checks', { exact: true }).count(), 0);
    assert.equal(await transcript.getByText('Review suggested', { exact: true }).count(), 0);
    const short = transcript.locator('article[data-segment-id="short-source"]');
    const long = transcript.locator('article[data-segment-id="first"]');
    assert.ok((await short.boundingBox()).width < (await long.boundingBox()).width * 0.6, 'A short User bubble fits its text instead of filling the column');
    await page.screenshot({ path: path.join(output, 'user-mode.png') }); report.screenshots.push('user-mode.png');
    await short.scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(output, 'user-short-bubble.png') }); report.screenshots.push('user-short-bubble.png');
    await setMode('Dev');
    await transcript.getByText('Them marks computer audio on the left. You marks microphone audio on the right. Speaker numbers are estimates.', { exact: true }).waitFor();
    assert.ok((await short.boundingBox()).width < (await long.boundingBox()).width, 'Dev metadata uses natural width without a forced column-wide bubble');
    report.checks.push('User shows saved and observed speaker names plus You and Them; Dev adds diagnostics and keeps chronology');

    for (const [width, height] of [[600, 560], [600, 820], [680, 820], [920, 740]]) {
      await page.setViewportSize({ width, height });
      await page.waitForTimeout(180);
      const layout = await transcript.evaluate(element => {
        const rows = [...element.querySelectorAll('article')];
        return { width: innerWidth, height: innerHeight, scrollWidth: document.documentElement.scrollWidth, scrollHeight: document.documentElement.scrollHeight,
          rows: rows.map(row => { const box = row.getBoundingClientRect(), text = row.querySelector('.xx-transcript-message-text'); return { id: row.dataset.segmentId, channel: row.dataset.sourceChannel,
            x: box.x, right: box.right, width: box.width, background: getComputedStyle(row).backgroundColor, textOverflows: text.scrollWidth > text.clientWidth + 1 }; }) };
      });
      assert.ok(layout.scrollWidth <= width + 1 && layout.scrollHeight <= height + 1, `Window overflow at ${width}x${height}`);
      const system = layout.rows[0], microphone = layout.rows[1];
      assert.equal(system.channel, 'system'); assert.equal(microphone.channel, 'microphone');
      assert.ok(microphone.x > system.x + 12, 'Microphone aligns to the right of computer audio');
      assert.notEqual(system.background, microphone.background, 'Both source colors are distinguishable');
      for (const row of layout.rows) {
        assert.ok(row.x >= 0 && row.right <= width + 1 && row.width > 40, `Bubble fits its content within the window for ${row.id}`);
        assert.equal(row.textOverflows, false, `Long tokens wrap within ${row.id}`);
      }
      for (const row of layout.rows.filter(row => ['legacy-source', 'missing-source'].includes(row.id))) {
        assert.equal(row.channel, 'unknown'); assert.notEqual(row.background, system.background); assert.notEqual(row.background, microphone.background);
        const container = await transcript.locator('.xx-transcript-thread').boundingBox();
        assert.ok(Math.abs((row.x + row.right) / 2 - (container.x + container.width / 2)) < 15, 'Legacy and missing sources remain centered');
      }
      const missing = transcript.locator('article[data-segment-id="missing-source"]');
      await missing.getByText('Source unavailable', { exact: true }).waitFor({ state: 'attached' });
      await missing.scrollIntoViewIfNeeded();
      const unknownShot = `neutral-long-token-${width}x${height}.png`;
      await page.screenshot({ path: path.join(output, unknownShot) }); report.screenshots.push(unknownShot);
      await transcript.locator('article').first().evaluate(row => { row.parentElement.scrollTop = 0; });
      const shot = `source-bubbles-${width}x${height}.png`;
      await page.screenshot({ path: path.join(output, shot) }); report.screenshots.push(shot);
      report.checks.push({ viewport: `${width}x${height}`, layout });
    }

    const microphone = transcript.locator('article[data-segment-id="second"]');
    await microphone.getByText('You', { exact: true }).waitFor();
    await microphone.getByRole('button', { name: 'Edit', exact: true }).click();
    const corrected = 'Checked microphone line. हिंदी and English remain together.';
    await microphone.getByRole('textbox', { name: 'Correct transcript text', exact: true }).fill(corrected);
    await page.evaluate(() => { window.qaDraftElement = document.querySelector('textarea[aria-label="Correct transcript text"]'); window.qaAudioElement = document.querySelector('audio'); });
    await setMode('User');
    assert.equal(await microphone.getByRole('textbox', { name: 'Correct transcript text', exact: true }).inputValue(), corrected);
    assert.equal(await page.evaluate(() => window.qaDraftElement === document.querySelector('textarea[aria-label="Correct transcript text"]') && window.qaAudioElement === document.querySelector('audio')), true);
    await microphone.getByText('You', { exact: true }).waitFor();
    await setMode('Dev');
    await microphone.getByRole('button', { name: 'Apply correction', exact: true }).click();
    await page.waitForFunction(() => window.qaWorkspace().corrections.some(item => item.segment_id === 'second'));
    await microphone.getByText(corrected, { exact: true }).waitFor();
    await microphone.getByText('Original recognition', { exact: true }).click();
    const raw = await page.evaluate(() => window.qaBubbleRows.find(row => row.id === 'second').text);
    await microphone.getByText(raw, { exact: true }).waitFor();
    await page.locator('audio').evaluate(audio => { audio.muted = true; });
    await microphone.getByRole('button', { name: '00:20', exact: true }).click();
    await page.waitForFunction(() => document.querySelector('audio').currentTime >= 20);
    await page.locator('audio').evaluate(audio => audio.pause());
    report.checks.push('Bubble editing retains raw mixed-script recognition and timestamp playback uses the persistent audio player');

    await transcript.getByRole('button', { name: 'Export', exact: true }).click();
    await page.getByRole('menuitem', { name: 'Copy only', exact: true }).click();
    await page.waitForFunction(() => !!window.qaClipboard);
    const evidence = await page.evaluate(() => ({ copied: window.qaClipboard, rows: window.qaBubbleRows, calls: window.qaCalls }));
    let position = -1;
    for (const row of evidence.rows) {
      const text = row.id === 'second' ? corrected : row.text;
      const next = evidence.copied.indexOf(text, position + 1);
      assert.ok(next > position, `Complete copied text retains chronology for ${row.id}`); position = next;
    }
    assert.ok(evidence.copied.includes('LongReferenceToken'.repeat(40)), 'Copy keeps the full unbroken long token');
    assert.ok(!evidence.calls.some(call => /start_.*(recording|transcription|identification)|open_claude|plugin:dialog/.test(call.command)));

    await setMode('User');
    const retryDialog = page.getByRole('dialog', { name: 'Fix this part', exact: true });
    const micRetry = microphone.getByRole('button', { name: 'Fix this part', exact: true });
    const systemRetry = long.getByRole('button', { name: 'Fix this part', exact: true });
    assert.equal(await transcript.locator('[data-segment-id="missing-source"]').getByRole('button', { name: 'Fix this part', exact: true }).count(), 0);
    const replyToRetry = async (index, text, state = 'preview') => {
      await page.waitForFunction(value => window.qaSegmentRetries.length > value, index);
      await page.evaluate(({ index, text, state }) => window.qaSegmentRetries[index](text, { state }), { index, text, state });
    };

    await micRetry.click();
    await retryDialog.getByRole('region', { name: 'Original text' }).getByText(corrected, { exact: true }).waitFor();
    await retryDialog.getByText('Transcribing this part…', { exact: true }).waitFor();
    assert.equal(await retryDialog.getByRole('button', { name: 'Apply', exact: true }).isDisabled(), true);
    await page.keyboard.press('Escape');
    await retryDialog.waitFor({ state: 'hidden' });
    await page.waitForFunction(() => document.activeElement === document.querySelector('[data-segment-id="second"] [title="Retry this part using the saved audio"]'));
    assert.equal(await systemRetry.isDisabled(), true);
    await replyToRetry(0, 'A result from a closed comparison.');
    await page.waitForFunction(() => document.querySelector('[data-segment-id="first"] [title="Retry this part using the saved audio"]').getAttribute('aria-disabled') === 'false');
    assert.equal(await retryDialog.count(), 0);
    assert.equal(await page.evaluate(() => window.qaWorkspace().corrections.find(item => item.segment_id === 'second').text), corrected);

    await micRetry.click();
    const unchosen = 'The retry is ready for comparison.';
    await replyToRetry(1, unchosen);
    await retryDialog.getByRole('region', { name: 'Retried text' }).getByText(unchosen, { exact: true }).waitFor();
    const originalPanel = retryDialog.getByRole('region', { name: 'Original text' });
    const retriedPanel = retryDialog.getByRole('region', { name: 'Retried text' });
    assert.ok((await retriedPanel.boundingBox()).x > (await originalPanel.boundingBox()).x, 'Wide comparison uses two columns');
    await page.setViewportSize({ width: 600, height: 560 });
    assert.ok((await retriedPanel.boundingBox()).y > (await originalPanel.boundingBox()).y, 'Narrow comparison stacks both texts');
    await page.setViewportSize({ width: 920, height: 740 });
    assert.equal(await page.evaluate(() => window.qaWorkspace().corrections.find(item => item.segment_id === 'second').text), corrected);
    await retryDialog.getByRole('button', { name: 'Keep original', exact: true }).click();
    await retryDialog.waitFor({ state: 'hidden' });
    assert.equal(await page.evaluate(() => window.qaWorkspace().corrections.find(item => item.segment_id === 'second').text), corrected);

    await systemRetry.click();
    await replyToRetry(2, 'This candidate belongs to the earlier revision.');
    await retryDialog.getByText('This candidate belongs to the earlier revision.', { exact: true }).waitFor();
    await page.evaluate(() => {
      window.qaRetryRevision++;
      window.dispatchEvent(new CustomEvent('local-transcript-updated', { detail: { meetingId: 'qa-meeting' } }));
    });
    await retryDialog.getByText('This part changed while the comparison was open. Open it again to retry the current text.', { exact: true }).waitFor();
    assert.equal(await retryDialog.getByRole('button', { name: 'Apply', exact: true }).isDisabled(), true);
    await retryDialog.getByRole('button', { name: 'Keep original', exact: true }).click();

    await systemRetry.click();
    const retried = 'This is the replacement chosen after comparing the saved window.';
    await replyToRetry(3, retried);
    await retryDialog.getByText(retried, { exact: true }).waitFor();
    await retryDialog.getByRole('button', { name: 'Play saved audio', exact: true }).click();
    await retryDialog.getByRole('button', { name: 'Pause saved audio', exact: true }).click();
    await retryDialog.getByRole('button', { name: 'Apply', exact: true }).click();
    await long.getByText(retried, { exact: true }).waitFor();
    await page.waitForFunction(text => window.qaWorkspace().corrections.some(item => item.segment_id === 'first' && item.text === text), retried);
    assert.ok(await page.evaluate(() => {
      const correction = window.qaWorkspace().corrections.find(item => item.segment_id === 'first');
      return correction.original_text === window.qaBubbleRows.find(item => item.id === 'first').text;
    }));
    await micRetry.click();
    await replyToRetry(4, raw, 'unchanged');
    await retryDialog.getByRole('region', { name: 'Original text' }).getByText(corrected, { exact: true }).waitFor();
    await retryDialog.getByRole('region', { name: 'Retried text' }).getByText(raw, { exact: true }).waitFor();
    assert.equal(await retryDialog.getByRole('button', { name: 'Apply', exact: true }).isDisabled(), true);
    await retryDialog.getByRole('button', { name: 'Keep original', exact: true }).click();
    await micRetry.click();
    await replyToRetry(5, '', 'no_speech');
    await retryDialog.getByText('The retry found no speech to use.', { exact: true }).waitFor();
    assert.equal(await retryDialog.getByRole('button', { name: 'Apply', exact: true }).isDisabled(), true);
    await retryDialog.getByRole('button', { name: 'Keep original', exact: true }).click();
    report.checks.push('Fix this part compares both texts in User mode, plays the saved clip and applies only an explicit current result');
    report.checks.push('Keeping the original, closing during a retry and a changed transcript revision preserve existing edits and raw recognition');
    report.checks.push('Unchanged recognition can be compared with a manual correction and offers no Apply, as with an empty retry');

    await setMode('Dev');
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Show transcript', exact: true }).click();
    await transcript.getByText('Them marks computer audio on the left. You marks microphone audio on the right. Speaker numbers are estimates.', { exact: true }).waitFor();
    await setMode('User'); await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: 'Show transcript', exact: true }).click();
    await transcript.locator('article[data-segment-id="first"]').waitFor({ state: 'attached' });
    assert.equal(await label('first').innerText(), 'Maya');
    assert.equal(await label('short-source').innerText(), 'Them');
    report.checks.push('Mode changes keep the exact correction editor and audio element mounted; both mode choices persist across reloads');
    assert.deepEqual(report.page_errors, []);
    report.checks.push('Copy uses every complete segment in unchanged order, including correction, unknown sources and the untruncated long token');
    report.passed = true;
  } catch (error) {
    report.failure = error.stack || String(error);
    if (page) { report.debug = await page.evaluate(() => document.body.innerText.slice(-5000)); await page.screenshot({ path: path.join(output, 'failure.png') }); }
    throw error;
  } finally {
    fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify(report, null, 2));
    if (browser) await browser.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
  }
  console.log(JSON.stringify(report));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
