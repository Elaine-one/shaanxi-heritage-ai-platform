import test from 'node:test'
import assert from 'node:assert/strict'
import { checkFile, uploadPayload } from '../src/utils/catalog-upload.js'
import { contentPayload } from '../src/utils/heritage-form.js'

const image = new File(['image'], '照片.JPEG', { type: 'image/jpeg' })
const pdf = new File(['pdf'], '文件.pdf', { type: 'application/pdf' })

test('上传区分类型、大小与空文件，拒绝双重后缀及缺少修订号', () => {
  for (const name of ['a.pdf', 'a.DOCX', 'a.xlsx']) checkFile('policies', { name, size: 8 * 1024 * 1024 })
  for (const name of ['a.gif', 'a.jpg.exe', 'a.svg', 'png', 'a.pdf']) {
    assert.throws(() => checkFile('items', { name, size: 1 }), /文件类型/)
  }
  assert.throws(() => checkFile('news', { name: 'a.png', size: 8 * 1024 * 1024 + 1 }), /8 MiB/)
  assert.throws(() => checkFile('policies', image), /文件类型/)
  assert.throws(() => checkFile('news', new File([], 'a.jpg')), /非空/)
  assert.throws(() => uploadPayload('news', null, image), /版本/)
})

test('封面和附图随文件上传用途及独立署名，拒绝无效替换目标和字段', () => {
  const fields = { role: 'cover', title: ' 照片 ', description: '演出', creator: '摄影者',
    source_url: 'https://example.org/work', replace_id: 'photo-1', url: '/other.jpg' }
  const data = uploadPayload('items', 3, image, fields)
  assert.deepEqual(Object.fromEntries(data), {
    file: image, revision: '3', title: '照片', description: '演出', role: 'cover',
    creator: '摄影者', source_url: fields.source_url, replace_id: 'photo-1',
  })
  const gallery = uploadPayload('items', 4, image, { role: 'gallery', title: '附图' })
  assert.deepEqual([...gallery.keys()], ['revision', 'file', 'title', 'role'])
  for (const bad of [{ role: 'other' }, { replace_id: 8 }, { title: ' ' }, { source_url: 'javascript:alert(1)' }])
    assert.throws(() => uploadPayload('items', 3, image, { ...fields, ...bad }))
})

test('政策替换附件使用数字标识，资讯封面保留独立的作者、来源及修订号', () => {
  const fields = { title: '政策原文', description: '附图', role: 'cover', replace_id: 19 }
  assert.deepEqual(Object.fromEntries(uploadPayload('policies', 4, pdf, fields)), {
    file: pdf, revision: '4', title: '政策原文', replace_id: '19',
  })
  assert.throws(() => uploadPayload('policies', 4, pdf, { ...fields, replace_id: '19' }))
  const credit = { creator: '甲', source_url: 'https://example.org/news' }
  assert.deepEqual(Object.fromEntries(uploadPayload('news', 5, image, { ...fields, ...credit })),
    { file: image, revision: '5', ...credit })
})

test('移除附件、封面只提交移除指令，撤销后无需保存', () => {
  for (const [key, before, after] of [['remove_attachment_ids', [], [12, 13]], ['clear_cover', false, true]]) {
    const snapshot = { revision: 6, [key]: before, image_url: '/media/x' }
    assert.deepEqual(contentPayload({ ...snapshot, [key]: after }, snapshot, [key]), { revision: 6, [key]: after })
    assert.deepEqual(contentPayload(snapshot, snapshot, [key]), { revision: 6 })
  }
})
