'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadSanitizer() {
    const file = path.join(__dirname, '../../js/core/sanitizer.js');
    const sandbox = { window: {} };
    vm.runInNewContext(fs.readFileSync(file, 'utf8'), sandbox);
    return sandbox.window.Sanitizer;
}

const Sanitizer = loadSanitizer();

test('catalog names, captions and media references also escape attribute quotes', () => {
    assert.equal(Sanitizer.escapeText('戏台 "甲" & \'乙\' <演出>'), '戏台 &quot;甲&quot; &amp; &#39;乙&#39; &lt;演出&gt;');
    assert.equal(Sanitizer.sanitizeMediaURL('/media/"甲".png'), '/media/&quot;甲&quot;.png');
});

test('sanitizeURL preserves URL casing and query values', () => {
    assert.equal(
        Sanitizer.sanitizeURL('/media/heritage_images/FuCha/Photo.JPG?Token=AbC'),
        '/media/heritage_images/FuCha/Photo.JPG?Token=AbC'
    );
    assert.equal(
        Sanitizer.sanitizeURL('  HTTPS://Example.com/Path?Q=AbC  '),
        'HTTPS://Example.com/Path?Q=AbC'
    );
});

test('sanitizeURL allows safe schemes and relative paths', () => {
    assert.equal(Sanitizer.sanitizeURL('/pages/forum-post.html?id=1'), '/pages/forum-post.html?id=1');
    assert.equal(Sanitizer.sanitizeURL('https://example.com/a'), 'https://example.com/a');
    assert.equal(Sanitizer.sanitizeURL('mailto:Test@Example.com'), 'mailto:Test@Example.com');
});

test('sanitizeURL rejects script-capable schemes regardless of case', () => {
    for (const value of [
        'javascript:alert(1)',
        'JaVaScRiPt:alert(1)',
        'data:text/html,<script>alert(1)</script>',
        'VBSCript:msgbox(1)',
        'file:///etc/passwd',
    ]) {
        assert.equal(Sanitizer.sanitizeURL(value), '', value);
    }
    assert.equal(Sanitizer.sanitizeURL(''), '');
});
