// Run with an installed Playwright module; see README for setup.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const fs = require('node:fs/promises');

(async () => {
    const live = process.argv.includes('--live');
    const errors = [];
    const fixture = live ? null : spawn('python', ['-B', 'tests/browser_server.py'], { stdio: ['pipe', 'pipe', 'pipe'] });
    if (fixture) fixture.stderr.on('data', () => {});
    let browser;
    try {
        const base = live ? 'https://queue-number-fast.onrender.com' : String((await once(fixture.stdout, 'data'))[0]).trim();
        browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || 'chrome', headless: true });
        await fs.mkdir('artifacts/browser', { recursive: true });
        async function customer(options = {}) {
            const context = await browser.newContext({ viewport: { width: 390, height: 844 }, timezoneId: 'Pacific/Honolulu', ...options });
            const page = await context.newPage();
            page.on('pageerror', error => errors.push(error.message));
            page.on('dialog', dialog => dialog.dismiss());
            await page.goto(base, { waitUntil: 'networkidle', timeout: 60000 });
            return { context, page };
        }
        const first = await customer();
        console.log('Opened:', await first.page.title(), first.page.url());
        await first.page.screenshot({ path: `artifacts/browser/${live ? 'live' : 'local'}-initial.png`, fullPage: true });
        await first.page.locator('#totalWaitingCount').waitFor({ timeout: 60000 });
        assert.equal(await first.page.title(), 'Nhận STT NụPTB');
        for (const width of [320, 390, 1440]) {
            await first.page.setViewportSize({ width, height: 900 });
            assert(await first.page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `horizontal overflow at ${width}`);
            await first.page.screenshot({ path: `artifacts/browser/${live ? 'live' : 'local'}-${width}.png`, fullPage: true });
        }
        if (live) {
            assert.equal((await first.context.request.get(base + '/api/queue/status')).status(), 200);
            console.log(JSON.stringify({ mode: 'live-read-only', errors, checked: ['homepage', 'status GET', '320/390/1440px'], screenshots: 'artifacts/browser' }));
            assert.deepEqual(errors, []);
            return;
        }
        await first.page.locator('#btnIssueTicket').click();
        await first.page.waitForFunction(() => document.getElementById('ticketNumberDisplay').textContent === '#001');
        await first.page.reload({ waitUntil: 'networkidle' });
        assert.equal(await first.page.locator('#ticketNumberDisplay').textContent(), '#001');
        const second = await customer();
        await second.page.locator('#btnIssueTicket').click();
        await second.page.waitForFunction(() => document.getElementById('waitingAheadText').textContent.includes('1 số'));
        assert(await second.page.locator('#btnCompleteTicket').isDisabled());

        const admin = await customer();
        await admin.page.locator('#btnOpenAdminLogin').click();
        await admin.page.waitForFunction(() => document.activeElement.id === 'adminUsernameInput');
        assert.equal(await admin.page.evaluate(() => document.activeElement.id), 'adminUsernameInput');
        await admin.page.keyboard.press('Shift+Tab');
        assert.equal(await admin.page.evaluate(() => document.activeElement.id), 'btnSubmitAdminLogin');
        await admin.page.keyboard.press('Tab');
        assert.equal(await admin.page.evaluate(() => document.activeElement.id), 'adminUsernameInput');
        await admin.page.keyboard.press('Escape');
        assert.equal(await admin.page.evaluate(() => document.activeElement.id), 'btnOpenAdminLogin');
        await admin.page.locator('#btnOpenAdminLogin').click();
        await admin.page.locator('#adminUsernameInput').fill('browser-admin');
        await admin.page.locator('#adminPasswordInput').fill('browser-test-password');
        await admin.page.locator('#btnSubmitAdminLogin').click();
        await admin.page.waitForFunction(() => document.getElementById('adminStatTotal').textContent === '2');
        await admin.page.locator('#adminTicketList button').first().click();
        await first.page.waitForFunction(() => document.getElementById('statusBadge').textContent.includes('ĐÃ HOÀN TẤT'));
        await second.page.waitForFunction(() => !document.getElementById('btnCompleteTicket').disabled);
        await second.page.locator('#btnCompleteTicket').click();
        await second.page.locator('#btnConfirmModal').click();
        await second.page.waitForFunction(() => document.getElementById('statusBadge').textContent.includes('ĐÃ HOÀN TẤT'));

        const retry = await customer();
        await retry.page.route('**/api/queue/issue', async route => {
            await route.fetch(); // Server commits, but the client loses the response.
            await route.abort();
        }, { times: 1 });
        await retry.page.locator('#btnIssueTicket').click();
        await retry.page.waitForFunction(() => !document.getElementById('btnIssueTicket').disabled);
        await retry.page.reload({ waitUntil: 'networkidle' });
        await retry.page.locator('#btnIssueTicket').click();
        await retry.page.waitForFunction(() => document.getElementById('ticketNumberDisplay').textContent === '#003');
        assert.equal((await (await retry.context.request.get(base + '/api/queue/status')).json()).latest_issued_number, 3);

        const blockedContext = await browser.newContext();
        await blockedContext.addInitScript(() => Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } }));
        const blocked = await blockedContext.newPage();
        blocked.on('pageerror', error => errors.push(error.message));
        await blocked.goto(base);
        await blocked.locator('#btnIssueTicket').click();
        await blocked.waitForFunction(() => document.getElementById('ticketNumberDisplay').textContent === '#004');
        assert((await blocked.locator('#connectionNotice').textContent()).includes('giữ tab'));

        const login = await admin.context.request.post(base + '/api/admin/login', { data: { username: 'browser-admin', password: 'browser-test-password' } });
        const { token } = await login.json();
        await admin.context.request.post(base + '/api/admin/reset', { data: {}, headers: { Authorization: `Bearer ${token}` } });
        await first.page.waitForFunction(() => !document.getElementById('noTicketView').classList.contains('hidden'));
        await retry.page.waitForFunction(() => !document.getElementById('noTicketView').classList.contains('hidden'));
        await first.page.screenshot({ path: 'artifacts/browser/local-after-reset.png', fullPage: true });

        const motion = await customer({ reducedMotion: 'reduce' });
        await motion.page.locator('#btnIssueTicket').click();
        await motion.page.waitForFunction(() => document.getElementById('ticketNumberDisplay').textContent === '#001');
        assert.equal(await motion.page.evaluate(() => canvasAnimId), null, 'reduced motion stops canvas loop');
        let requests = 0, concurrent = 0, maxConcurrent = 0;
        await motion.page.route('**/api/queue/status?**', async route => {
            requests++; concurrent++; maxConcurrent = Math.max(maxConcurrent, concurrent);
            await new Promise(resolve => setTimeout(resolve, 300));
            await route.continue(); concurrent--;
        });
        await motion.page.waitForFunction(() => !statusInFlight);
        await motion.page.evaluate(() => { for (let i = 0; i < 10; i++) fetchQueueStatus(); });
        await motion.page.waitForTimeout(500);
        assert.equal(maxConcurrent, 1, 'status requests must not overlap');
        await motion.page.evaluate(() => {
            Object.defineProperty(document, 'hidden', { configurable: true, value: true });
            document.dispatchEvent(new Event('visibilitychange'));
        });
        const beforeHidden = requests;
        await motion.page.waitForTimeout(2500);
        assert.equal(requests, beforeHidden, 'hidden tab stops polling');
        await motion.page.evaluate(() => {
            Object.defineProperty(document, 'hidden', { configurable: true, value: false });
            document.dispatchEvent(new Event('visibilitychange'));
        });
        await motion.page.waitForTimeout(500);
        assert(requests > beforeHidden, 'visible tab resumes polling');
        assert.deepEqual(errors, []);
        console.log('PASS: issue, reload across timezones, FIFO, customer confirmation/completion, admin login/completion, lost-response retry after reload, blocked storage, reset sync, keyboard modal focus, reduced motion, no overlapping polling, hidden-tab pause/resume; no page errors.');
    } finally {
        if (browser) await browser.close();
        if (fixture) {
            fixture.stdin.end('\n');
            await once(fixture, 'exit');
        }
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
