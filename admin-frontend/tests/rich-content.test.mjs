import test from 'node:test'
import assert from 'node:assert/strict'
import { JSDOM } from 'jsdom'
import { createRichContentRenderer } from '../src/utils/rich-content.js'
const dom = new JSDOM('')
const content = createRichContentRenderer(dom.window)

test('举报富文本保留段落、强调和列表，预览只显示正文', () => {
  assert.equal(content.html('<p>123131</p>'), '<p>123131</p>')
  assert.equal(
    content.text(
      '<p>第一段</p><p><strong>第二段</strong></p><ul><li>列表</li></ul>',
    ),
    '第一段 第二段 列表',
  )
  const result = content.html(
    '<p><strong>核查依据</strong></p><ul><li>第一项</li></ul>',
  )
  assert.match(result, /<strong>核查依据<\/strong>/)
  assert.match(result, /<li>第一项<\/li>/)
})

test('正文中的数学符号、换行和编码文字不被误删或二次解析', () => {
  const result = content.html('预算 < 2000\n人数 > 3 & 普通文字')
  assert.equal(
    new JSDOM(result).window.document.body.textContent,
    '预算 < 2000\n人数 > 3 & 普通文字',
  )
  assert.equal(
    content.text('&lt;p&gt;这是用户输入的文字&lt;/p&gt;'),
    '<p>这是用户输入的文字</p>',
  )
})

test('恶意脚本、事件属性、嵌套 SVG、样式和危险链接不会进入管理页面', () => {
  const result = content.html(
    '<script>alert(1)</script><p onclick="alert(2)" style="position:fixed">保留正文</p><svg><a href="javascript:alert(3)">攻击</a></svg><iframe src="https://example.invalid"></iframe><a href="javascript:alert(4)">链接</a><img src="data:image/svg+xml,attack" onerror="alert(5)">',
  )
  assert.doesNotMatch(
    result,
    /script|onclick|onerror|style=|<svg|iframe|javascript:|data:image/,
  )
  assert.match(result, /保留正文/)
})

test('合法图片和外链可查阅，并隔离外链窗口', () => {
  const result = content.html(
    '<img src="/media/cover.jpg" alt="原文图片"><a href="https://example.invalid/page">来源</a>',
  )
  assert.match(result, /src="\/media\/cover.jpg"/)
  assert.match(result, /target="_blank"/)
  assert.match(result, /rel="noopener noreferrer nofollow"/)
})
