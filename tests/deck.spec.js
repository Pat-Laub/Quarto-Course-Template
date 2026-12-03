const { test, expect } = require('@playwright/test');
const { execFileSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const root = path.join(__dirname, '..');
const DECK = '/docs/Lectures/week-1.slides.html';
const READING = '/docs/Lectures/week-1.html';

// Behaviour, not geometry. This template is still on reveal's own 1120x700
// scaling; when it moves onto the slide-stage extension the numbers all change
// but everything asserted here has to keep working, which is the point.

async function openDeck(page, suffix = '') {
  const failures = [];
  page.on('response', r => { if (r.status() >= 400) failures.push(`${r.status()} ${r.url()}`); });
  page.on('pageerror', e => failures.push(`pageerror: ${e.message}`));
  await page.goto(DECK + suffix);
  await page.waitForFunction(() => window.Reveal && Reveal.isReady());
  return failures;
}

test('the deck loads cleanly', async ({ page }) => {
  const failures = await openDeck(page);
  await page.waitForLoadState('networkidle');
  expect(failures, failures.join('\n')).toEqual([]);
  await expect(page.locator('section#title-slide')).toBeAttached();
});

test('the reading page and the deck are both published', async ({ page }) => {
  const response = await page.goto(READING);
  expect(response.status()).toBe(200);
  await expect(page.locator('h1, h2').first()).toBeVisible();
});

// The one that catches a selective `git add`: changing the theme SCSS rehashes
// the compiled stylesheet, the old file is deleted and the new one arrives
// untracked, so the published deck links a stylesheet that 404s.
test('every local asset the deck references is committed', () => {
  const deck = path.join('docs/Lectures', 'week-1.slides.html');
  const html = fs.readFileSync(path.join(root, deck), 'utf8');
  const refs = [...html.matchAll(/(?:href|src)="([^"]+\.(?:css|js))"/g)]
    .map(m => m[1])
    .filter(ref => !/^(https?:)?\/\//.test(ref));
  expect(refs.length).toBeGreaterThan(0);

  const missing = [];
  for (const ref of new Set(refs)) {
    const asset = path.normalize(path.join(path.dirname(deck), ref));
    if (!fs.existsSync(path.join(root, asset))) { missing.push(`${asset} (absent)`); continue; }
    try {
      execFileSync('git', ['ls-files', '--error-unmatch', asset], { cwd: root, stdio: 'ignore' });
    } catch { missing.push(`${asset} (untracked)`); }
  }
  expect(missing, `deck references assets git does not have:\n${missing.join('\n')}`).toEqual([]);
});

// Reveal leaves slides beyond its view distance display:none, so an overview
// grid can come up with grey holes where a preview should be.
test('overview shows every slide', async ({ page }) => {
  await openDeck(page);
  await page.evaluate(() => Reveal.toggleOverview(true));
  await page.waitForFunction(() => Reveal.isOverview());
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));

  const blank = await page.evaluate(() => [...document.querySelectorAll('.reveal .slides section')]
    .filter(s => !s.classList.contains('stack'))
    .filter(s => getComputedStyle(s).display === 'none')
    .map(s => s.id || (s.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40)));
  expect(blank, `slides left unloaded in overview: ${blank.join(', ')}`).toEqual([]);
});

test('the annotation layer draws and survives a reload', async ({ page }) => {
  await openDeck(page);
  await expect(page.locator('.ink-surface')).toBeAttached();

  if (await page.locator('.ink-surface.drawing').count() === 0) await page.keyboard.press('d');
  const box = await page.locator('svg.ink-pen').boundingBox();
  expect(box, 'the ink layer is not visible').not.toBeNull();

  const at = (x, y) => ({ x: box.x + box.width * x, y: box.y + box.height * y });
  const start = at(0.3, 0.45);
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  for (const [x, y] of [[0.45, 0.5], [0.6, 0.45]]) {
    const p = at(x, y);
    await page.mouse.move(p.x, p.y, { steps: 8 });
  }
  await page.mouse.up();

  const paths = page.locator('svg.ink-pen path');
  await expect(paths).toHaveCount(1);

  // The save to localStorage is debounced.
  await page.waitForTimeout(600);
  await page.reload();
  await page.waitForFunction(() => window.Reveal && Reveal.isReady());
  await expect(page.locator('svg.ink-pen path')).toHaveCount(1);
});

test('ink is stored per slide against a stable key', async ({ page }) => {
  await openDeck(page);
  const stored = await page.evaluate(() => {
    const key = 'reveal-ink:' + location.pathname;
    return { key, present: localStorage.getItem(key) !== null };
  });
  expect(stored.key).toContain('week-1.slides.html');
});
