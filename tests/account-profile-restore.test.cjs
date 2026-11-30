const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '../dashboard.html'), 'utf8');
const logic = html.slice(html.indexOf('let serverProfileChecked = false;'),
    html.indexOf('const incomingReferral ='));

function fixture() {
    const nodes = new Map();
    const stored = new Map();
    for (const id of ['account-restore-status', 'account-restore-retry',
        'register-modal', 'registration-fields']) {
        nodes.set(id, {style: {}, textContent: ''});
    }
    const context = vm.createContext({
        window: {}, username: '', telegramId: '200', STORAGE_PREFIX: 'user-200:',
        localStorage: {setItem: (key, value) => stored.set(key, value)},
        document: {getElementById: id => nodes.get(id)}, updateUI() {},
    });
    vm.runInContext(logic + '\ncheckRegistration();', context);
    return {nodes, stored, context, restore: context.window.restoreTelegramProfile};
}

test('fresh phone waits for server, then opens existing profile without registration', () => {
    const f = fixture();
    assert.equal(f.nodes.get('registration-fields').style.display, 'none');
    f.restore({telegramId: '200', playerProfile: {registered: true, displayName: 'OriginalRunner'}});
    assert.equal(f.nodes.get('register-modal').style.display, 'none');
    assert.equal(f.stored.get('user-200:username'), 'OriginalRunner');
    assert.equal(f.context.username, 'OriginalRunner');
});

test('only confirmed new accounts see the registration form', () => {
    const f = fixture();
    f.restore({telegramId: '200', playerProfile: {registered: false, displayName: ''}});
    assert.equal(f.nodes.get('registration-fields').style.display, 'block');
    assert.equal(f.nodes.get('register-modal').style.display, 'flex');
});

test('offline, outdated API and identity mismatch never suggest creating a new account', () => {
    for (const snapshot of [null, {telegramId: '200'}, {
        telegramId: '201', playerProfile: {registered: true, displayName: 'Other'},
    }]) {
        const f = fixture();
        f.restore(snapshot);
        assert.equal(f.nodes.get('registration-fields').style.display, 'none');
        assert.equal(f.nodes.get('account-restore-retry').style.display, 'block');
        assert.equal(f.stored.size, 0);
    }
});

test('retry recovers the profile after a failed state request', () => {
    const f = fixture();
    f.restore(null, true);
    f.restore({telegramId: '200', playerProfile: {registered: true, displayName: 'Recovered'}});
    assert.equal(f.nodes.get('register-modal').style.display, 'none');
    assert.equal(f.nodes.get('account-restore-retry').style.display, 'none');
});
