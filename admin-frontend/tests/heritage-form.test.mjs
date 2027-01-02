import test from 'node:test'
import assert from 'node:assert/strict'
import {
  contentPayload,
  heritagePayload,
  selectCover,
  removeImage,
} from '../src/utils/heritage-form.js'

test('新建草稿不能带入图片链接，忽略旧的地理及历史摘要字段', () => {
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
  assert.equal('gallery_image_urls' in payload, false)
  assert.equal('main_image_url' in payload, false)
  assert.equal(payload.description, '修订正文')
  assert.equal('related_works' in payload, false)
  assert.equal('latitude' in payload, false)
  assert.equal('id' in payload, false)
  assert.equal('lat' in payload, false)
})

test('草稿写入新增关联，重新打开不会重复提交', () => {
  const draft = {
    name: '项目', distribution_ids: ['a'], introduction_sources: ['s'],
    additions: { recognitions: [{ name: '公布名称', level: '省级' }], people: [], organizations: [] },
  }
  const payload = heritagePayload(draft)
  assert.deepEqual(payload.additions, { recognitions: draft.additions.recognitions })
  assert.deepEqual(payload.distribution_ids, ['a'])
  const saved = { ...draft, revision: 2, additions: { recognitions: [], people: [], organizations: [] } }
  assert.deepEqual(heritagePayload(saved, structuredClone(saved)), { revision: 2 })
  assert.deepEqual(heritagePayload({ ...saved, distribution_ids: [] }, saved), { revision: 2, distribution_ids: [] })
})

test('移除封面时首张附图补位，忽略已移除的图注变更', () => {
  const original = {
    revision: 7, main_image_url: '/a', gallery_image_urls: ['/b', '/c'],
    images: [{ id: 'photo', url: '/a', title: '标题' }],
  }
  const form = structuredClone(original)
  form.images[0].title = '修改后移除'
  form.gallery_image_urls.reverse()
  removeImage(form, 0)
  const payload = heritagePayload(form, original)
  assert.deepEqual(payload, { revision: 7, main_image_url: '/c', gallery_image_urls: ['/b'] })
  removeImage(form, 1)
  removeImage(form, 0)
  assert.deepEqual(heritagePayload(form, original), { revision: 7, main_image_url: '', gallery_image_urls: [] })
  assert.deepEqual(payload.gallery_image_urls, ['/b'])
})

test('编辑只提交变化与加载时的版本，不覆盖关联项目或元数据', () => {
  const original = {
    revision: 12, content: '原文', project_ids: [1, 3, 7], attachments: [{ title: '名单' }],
  }
  const fields = ['content', 'project_ids']
  assert.deepEqual(contentPayload({ ...original, revision: 13, content: '修订' }, original, fields),
    { revision: 12, content: '修订' })
  assert.deepEqual(contentPayload({ ...original, project_ids: [] }, original, fields),
    { revision: 12, project_ids: [] })
  assert.throws(() => contentPayload(original, {}, fields), /缺少资料版本/)
})

test('层级、地域、来源、人物及机构本体不会随角色编辑回写', () => {
  const original = {
    revision: 2, name: '项目', category: '传统美术', region: '陕西', level: '国家级',
    sections: [{ title: '历程', text: '原文', sources: ['s1'] }],
    recognitions: [{ id: 'r1', name: '项目', year: 2009, sources: ['s2'] }],
    people: [{ id: 'p1', name: '艺人', relation_type: '参与者', designations: [] }],
    organizations: [{ id: 'o1', name: '乐社', role: '社团' }],
    places: [{ id: 'l1', name: '场馆', address: '', navigation: false }],
  }
  const form = structuredClone(original)
  assert.deepEqual(heritagePayload(form, original), { revision: 2 })
  form.sections[0].text = '修订'
  form.level = '市级'
  form.region = '其他'
  Object.assign(form.people[0], { name: '改名', relation_type: '传播者' })
  form.recognitions[0].year = null
  form.organizations[0].role = '传习机构'
  Object.assign(form.places[0], { address: '新址', navigation: true })
  assert.deepEqual(heritagePayload(form, original), {
    revision: 2, sections: [{ title: '历程', text: '修订', sources: ['s1'] }],
    people: [{ id: 'p1', relation_type: '传播者' }],
    recognitions: [{ id: 'r1', year: null }],
    organizations: [{ id: 'o1', role: '传习机构' }],
    places: [{ id: 'l1', address: '新址' }],
  })
  form.places.push({ id: 'other' })
  assert.throws(() => heritagePayload(form, original), /关联记录已变更/)
})

test('同一人物或机构有多条关系时，按关系定位改动并核对主体', () => {
  const original = {
    revision: 8,
    people: [
      { id: 'p', relation_id: 'one', relation_type: '演员' },
      { id: 'p', relation_id: 'two', relation_type: '编剧' },
    ],
    organizations: [
      { id: 'org', relation_id: 20, role: '传习' },
      { id: 'org', relation_id: 30, role: '展演' },
    ],
  }
  const form = structuredClone(original)
  form.people.reverse()
  assert.deepEqual(heritagePayload(form, original), { revision: 8 })
  form.people[1].relation_type = '主演'
  form.organizations[1].role = '承办'
  assert.deepEqual(heritagePayload(form, original), {
    revision: 8,
    people: [{ id: 'p', relation_id: 'one', relation_type: '主演' }],
    organizations: [{ id: 'org', relation_id: 30, role: '承办' }],
  })
  form.people[1].id = 'other'
  assert.throws(() => heritagePayload(form, original), /关联记录已变更/)
})

test('更换封面只交换图片用途，图注按图片标识更新', () => {
  const original = {
    revision: 3, main_image_url: '/a.jpg', gallery_image_urls: ['/b.jpg', '/c.jpg'],
    images: [{ id: 'a', url: '/a.jpg', description: '原图' }, { id: 'c', url: '/c.jpg' }],
  }
  const form = structuredClone(original)
  selectCover(form, 1)
  form.images[1].description = '活动现场'
  assert.deepEqual(heritagePayload(form, original), {
    revision: 3, main_image_url: '/c.jpg', gallery_image_urls: ['/b.jpg', '/a.jpg'],
    images: [{ id: 'c', description: '活动现场' }],
  })
})
