'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const context = vm.createContext({window: {}});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../../js/components/report-download.js'), 'utf8'), context);
const filename = context.window.HeritageReportDownload.filenameFromDisposition;

test('download uses the canonical UTF-8 attachment filename instead of viewer title', () => {
  const expected = '2026-12-05_12-23-14_宝鸡凤翔非遗五日游.html';
  assert.equal(filename(`attachment; filename="travel-report.html"; filename*=UTF-8''${encodeURIComponent(expected)}`), expected);
});

test('download retains a safe fallback for legacy or malformed headers', () => {
  assert.equal(filename('attachment; filename="legacy.html"'), 'legacy.html');
  assert.equal(filename("attachment; filename*=UTF-8''%ZZ"), '非遗旅行攻略.html');
  assert.equal(filename(null), '非遗旅行攻略.html');
});
