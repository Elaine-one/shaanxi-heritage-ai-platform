const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function page(file, additions = {}) {
    const context = {
        document: { addEventListener() {} },
        FormData, URLSearchParams,
        Sanitizer: require('./helpers/sanitizer-stub.cjs'),
        ...additions
    };
    context.window = context;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../js', file), 'utf8'), context);
    return context;
}

test('homepage distinguishes zero from an unavailable count and isolates statistics failures', async () => {
    const fields = {};
    const app = page('pages/index.js', {
        document: { addEventListener() {}, getElementById: id => fields[id] ||= {} },
        API: { heritage: { getStats: async () => ({
            total: 4, by_level: [{ level: '市级', count: 0 }], listed: [{ level: '市级', count: 3 }]
        }) } },
        fetch: async () => { throw new Error('offline'); }
    });
    await app.initStats();
    assert.equal(fields['stat-total'].textContent, 4);
    assert.equal(fields['stat-city'].textContent, 0);
    assert.equal(fields['stat-creations'].textContent, '--');
    app.API.heritage.getStats = async () => { throw new Error('offline'); };
    app.fetch = async () => ({ ok: true, json: async () => ({ total: 7 }) });
    await app.initStats();
    assert.equal(fields['stat-total'].textContent, '--');
    assert.equal(fields['stat-city'].textContent, '--');
    assert.equal(fields['stat-creations'].textContent, 7);
});
