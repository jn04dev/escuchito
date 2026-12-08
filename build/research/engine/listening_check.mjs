// Usage: RESEARCH_PLAYWRIGHT=<playwright/index.mjs> node listening_check.mjs <listening/index.html>
// Both paths are local to the machine that ran the check (README.md).
import { pathToFileURL } from 'node:url';
if (!process.env.RESEARCH_PLAYWRIGHT || !process.argv[2]) {
  console.error('Usage: RESEARCH_PLAYWRIGHT=<playwright/index.mjs> node listening_check.mjs <listening/index.html>');
  process.exit(2);
}
const { chromium } = await import(pathToFileURL(process.env.RESEARCH_PLAYWRIGHT).href);
const browser = await chromium.launch({ channel: 'chromium', headless: true, chromiumSandbox: true });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
const errors = []; page.on('pageerror', e => errors.push(String(e.message).slice(0, 100)));
await page.goto(pathToFileURL(process.argv[2]).href);
await page.waitForTimeout(1500);
const out = {};
out.audioCount = await page.locator('audio').count();
out.radioGroups = await page.evaluate(() => new Set([...document.querySelectorAll('input[type=radio]')].map(r => r.name)).size);
out.namesEngine = await page.evaluate(() => /parakeet|whisper|gguf|mlx|P-auto|W-gguf/i.test(document.body.innerText));
// play the first clip for 2 seconds
out.play = await page.evaluate(async () => { const a = document.querySelector('audio'); try { await a.play(); } catch (e) { return 'play failed: ' + e.message; } await new Promise(r => setTimeout(r, 2000)); return { t: Math.round(a.currentTime * 10) / 10, dur: Math.round(a.duration), err: a.error ? a.error.code : 0 }; });
// answer the first three clips with the first, second and third choice
const names = await page.evaluate(() => [...new Set([...document.querySelectorAll('input[type=radio]')].map(r => r.name))]);
for (let i = 0; i < 3; i++) await page.locator(`input[type=radio][name="${names[i]}"]`).nth(i).check();
await page.waitForTimeout(300);
out.answerLine = await page.evaluate(() => { const el = document.querySelector('textarea, input[type=text], #answers, .answers, output, code'); return el ? (el.value || el.textContent || '').trim().slice(0, 80) : 'no answer box found'; });
out.jsError = errors[0] || '';
console.log(JSON.stringify(out));
await browser.close();
