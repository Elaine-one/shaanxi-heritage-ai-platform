const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadDateUtils() {
    const source = fs.readFileSync(
        path.join(__dirname, '../../js/utils/date-utils.js'), 'utf8');
    const context = {
        document: { addEventListener() {}, getElementById() { return null; } },
        window: {},
        console,
        setInterval,
        clearInterval,
        Date,
        Intl,
    };
    context.globalThis = context;
    vm.createContext(context);
    vm.runInContext(source, context, { filename: 'date-utils.js' });
    return context.window.dateUtils;
}

test('TIME_ONLY formats time only and never repeats the date', () => {
    const utils = loadDateUtils();
    const time = utils.getFormattedDateTime(utils.FORMAT.TIME_ONLY);
    assert.match(time, /^\d{2}:\d{2}$/);
    assert.doesNotMatch(time, /年|\//);
    const date = utils.getFormattedDateTime(utils.FORMAT.DATE_ONLY);
    assert.match(date, /年/);
    assert.doesNotMatch(date, /\d{2}:\d{2}/);
    const full = utils.getFullDateTimeInfo();
    assert.match(full.time, /^\d{2}:\d{2}$/);
    const rendered = `${full.formatted} ${full.time}`;
    assert.equal((rendered.match(/\d{4}年/g) || []).length, 1);
});
