import test from 'node:test'
import assert from 'node:assert/strict'
import {
  heritagePayload,
  isHeritageImageUrl,
} from '../src/utils/heritage-form.js'

test('修改正文时保留主图、完整图库及顺序，不提交只读别名', () => {
  const form = {
    id: 1,
    name: '项目',
    description: '修订正文',
    main_image_url: '/media/main.jpg',
    gallery_image_urls: ['/media/second.jpg', '/media/first.jpg'],
    lat: 34,
    lng: 108,
    latitude: 34,
    longitude: 108,
    related_works: '作品',
  }
  const payload = heritagePayload(form)
  assert.deepEqual(payload.gallery_image_urls, [
    '/media/second.jpg',
    '/media/first.jpg',
  ])
  assert.equal(payload.main_image_url, '/media/main.jpg')
  assert.equal(payload.description, '修订正文')
  assert.equal(payload.related_works, '作品')
  assert.equal('id' in payload, false)
  assert.equal('lat' in payload, false)
  payload.gallery_image_urls.pop()
  assert.equal(form.gallery_image_urls.length, 2)
})

test('资源地址兼容原数据库的本地路径，拒绝脚本和不完整地址', () => {
  for (const value of [
    '/media/images/1.jpg',
    'https://example.invalid/2.jpg',
    'http://localhost:8000/media/1.jpg',
  ])
    assert.equal(isHeritageImageUrl(value), true)
  for (const value of [
    '',
    null,
    'javascript:alert(1)',
    '//example.invalid/1.jpg',
    'data:image/png;base64,abc',
    '/media/a\\b.jpg',
    ' /media/a.jpg',
  ])
    assert.equal(isHeritageImageUrl(value), false)
})
