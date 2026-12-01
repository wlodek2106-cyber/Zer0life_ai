'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../dashboard.html'), 'utf8');

test('the app no longer contains farming navigation, plans or deposit controls', () => {
    assert.doesNotMatch(html, /id="(?:nav-farming|farming-modal|farming-amount-input|plan-card-\d+)"/);
    assert.doesNotMatch(html, /Deposit &amp; Start Farming|Deposit & Start Farming|Claim Yield|300% APY SUPER YIELD/);
    assert.doesNotMatch(html, /\/wallet\/farms\/(?:open|claim)/);
    assert.match(html, /id="farming-retirement-status"/);
    assert.match(html, /wallet\.js\?v=farming-retired-1/);
});

test('obsolete callers cannot start farming, mint rewards or change local archives', async () => {
    const start = html.indexOf('// Compatibility entry points for old callers');
    const end = html.indexOf('const wheelSectors', start);
    assert(start > 0 && end > start);
    const alerts = [];
    const context = { window: {}, tg: { showAlert: text => alerts.push(text) } };
    vm.createContext(context);
    vm.runInContext(html.slice(start, end), context);
    context.window.openFarmingModal();
    await context.window.confirmFarmingDeposit();
    await context.window.claimOrWithdrawFarm('any');
    vm.runInContext('legacyConfirmFarmingDeposit(); legacyClaimOrWithdrawFarm("any");', context);
    assert.equal(alerts.length, 5);
    assert(alerts.every(text => /discontinued/.test(text) && text.length <= 256));
});

test('all inline app scripts still compile after removing farming', () => {
    for (const match of html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)) {
        if (match[1].trim()) new vm.Script(match[1]);
    }
});
