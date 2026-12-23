// Browser smoke for the paged folder review UI. Only folder page API responses are mocked.
import { chromium } from 'playwright-core';
import assert from 'node:assert/strict';

const [url, browserPath] = process.argv.slice(2);
if (!url || !browserPath) throw new Error('usage: node folder-page-smoke.mjs <core-url> <browser-path>');

const browser = await chromium.launch({ executablePath: browserPath });
try {
  const page = await browser.newPage({ viewport: { width: 1380, height: 1000 } });
  const errors = [];
  const folderRequests = [];
  page.on('pageerror', error => errors.push(String(error)));
  let waitingFetch = 0;
  const waiting = Array.from({ length: 81 }, (_, i) => makeCard(`waiting-${String(i + 1).padStart(3, '0')}`));
  const accepted = Array.from({ length: 6 }, (_, i) => makeCard(`accepted-${i + 1}`, 'accepted'));
  await page.route(url => url.pathname.startsWith('/api/folders'), async route => {
    const pathname = new URL(route.request().url()).pathname;
    folderRequests.push(pathname);
    if (pathname !== '/api/folders/page') return route.continue();
    const requestUrl = new URL(route.request().url());
    const status = requestUrl.searchParams.get('status');
    if (status === 'accepted') return route.fulfill({ json: response(accepted, 6, 6, '') });
    waitingFetch++;
    if (waitingFetch === 1) return route.fulfill({ json: response(waiting.slice(0, 50), 81, 6, 'cursor-one') });
    if (requestUrl.searchParams.get('cursor') === 'cursor-one') {
      return route.fulfill({ json: response(waiting.slice(50, 75), 81, 6, 'cursor-two') });
    }
    if (requestUrl.searchParams.get('cursor') === 'cursor-two') {
      return route.fulfill({ status: 409, json: { error: 'FOLDER_PAGE_STALE: fixture changed' } });
    }
    // Stale-cursor recovery reloads the first page with the current snapshot.
    return route.fulfill({ json: response(waiting.slice(0, 50), 81, 6, '') });
  });

  await page.goto(url);
  await page.getByRole('tab', { name: 'Staging', exact: true }).click();
  await page.getByRole('button', { name: /^Folders/ }).click();
  await page.getByRole('heading', { name: 'Folder purposes' }).waitFor();
  const cards = page.locator('article[aria-label^="waiting-"], article[aria-label^="accepted-"]');
  try { await assertEventually(async () => assert.equal(await cards.count(), 50)); }
  catch (error) {
    throw new Error(`${error.message}\nFolder requests: ${folderRequests.join(', ')}\nUI: ${(await page.locator('body').innerText()).slice(0, 1200)}\nPage errors: ${errors.join(' | ')}`);
  }
  await page.getByText('Showing 50 of 81 folders.').waitFor();
  assert.equal(await page.getByRole('article', { name: 'waiting-050' }).count(), 1);
  assert.equal(await page.getByRole('article', { name: 'waiting-051' }).count(), 0);

  await page.getByRole('button', { name: 'Show next 50 folders' }).click();
  await page.getByRole('article', { name: 'waiting-075' }).waitFor();
  assert.equal(await cards.count(), 75);
  await page.getByText('Showing 75 of 81 folders.').waitFor();

  await page.getByRole('button', { name: 'Show next 50 folders' }).click();
  await page.getByText('Folder cards changed; the list was refreshed.').waitFor();
  await page.getByText('Showing 50 of 81 folders.').waitFor();
  assert.equal(await cards.count(), 50);
  assert.equal(await page.getByRole('article', { name: 'waiting-075' }).count(), 0);

  await page.getByLabel('Which folders').selectOption('accepted');
  await page.getByRole('article', { name: 'accepted-1' }).waitFor();
  assert.equal(await cards.count(), 6);
  await page.getByText('Showing 6 of 6 folders.').waitFor();

  assert.equal(folderRequests.includes('/api/folders'), false,
    `folder review fetched legacy endpoint: ${folderRequests.join(', ')}`);
  assert.deepEqual(errors, []);
  console.log('PASS: 50-card first page, next page, stale-cursor refresh, accepted filter/counts, no legacy folders fetch');
} finally {
  await browser.close();
}

function makeCard(path, status = 'waiting') {
  return {
    id: path, path, source_root: 'C:/fixture', status,
    folder_fingerprint: `fingerprint-${path}`, bytes: 0, file_counts: {}, reasons: [],
    suggested_purpose: 'research-docs', suggested_graph: 'Fixture', description: { state: 'awaiting', text: '' },
    decision: status === 'accepted' ? { purpose: 'research-docs', graph: 'Fixture' } : null,
    state_label: status === 'accepted' ? 'Decided and applied by a person' : 'Waiting for a decision',
    sensitivity: { sensitivity: 'ordinary' }, queueable: false,
  };
}

function response(cards, waitingCount, acceptedCount, nextCursor) {
  return {
    enabled: true, geo_enabled: false, drafting_available: false, cards, next_cursor: nextCursor,
    counts: { waiting: waitingCount, accepted: acceptedCount, total: waitingCount + acceptedCount },
    credential_refusals: { count: 0, paths: [] },
  };
}

async function assertEventually(check, attempts = 30) {
  for (let i = 0; i < attempts; i++) {
    try { await check(); return; } catch (error) { if (i === attempts - 1) throw error; }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
}
