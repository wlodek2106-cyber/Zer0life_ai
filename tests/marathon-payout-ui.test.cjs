'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
const adminStart = html.indexOf("if (String(telegramId) === '428821665')");
const adminEnd = html.indexOf('const STORAGE_PREFIX', adminStart);
const adminScript = html.slice(adminStart, adminEnd);

test('marathon payout review is present only for the authenticated admin UI', () => {
    assert.match(html, /id="marathon-admin-panel" hidden/);
    assert.match(adminScript, /String\(telegramId\) === '428821665'/);
    assert.match(adminScript, /marathon-payout-preview/);
    assert.match(adminScript, /marathon-payout/);
    assert.match(adminScript, /confirmInput\.value\.trim\(\) !== 'PAY'/);
    assert.match(html, /Type PAY to confirm the displayed credits/);
});

test('payout UI submits no client-calculated ranks and displays server amounts', () => {
    assert.match(adminScript, /\/wallet\/admin\/marathon-payout-preview/);
    assert.match(adminScript, /fixedPrizeZrl/);
    assert.match(adminScript, /reallocatedFixedPrizeZrl/);
    assert.match(adminScript, /sharedPrizeZrl/);
    assert.match(adminScript, /previewId/);
    assert.doesNotMatch(adminScript, /lifetimeDistanceKm|sidneyBonus|rank:\s*index/);
    assert.doesNotMatch(adminScript, /payouts,\s*dryRun/);
});

test('the disabled PAY field explains when there are no eligible runners', () => {
    assert.match(html, /id="marathon-admin-gate" hidden/);
    assert.match(adminScript, /No positive-distance runners can receive the remaining fixed prizes/);
    assert.match(adminScript, /No eligible runners/);
});

test('all inline app scripts compile', () => {
    for (const match of html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)) {
        if (match[1].trim()) new vm.Script(match[1]);
    }
});
