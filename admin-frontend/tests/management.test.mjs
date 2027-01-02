import test from 'node:test'
import assert from 'node:assert/strict'
import { useAdminList } from '../src/composables/useAdminList.js'
import { reportTarget, safeMediaUrl } from '../src/utils/management.js'
import { useLocalAdminList } from '../src/composables/useLocalAdminList.js'

test('新查询重置页码，布尔 false 条件保留，重置恢复初始筛选', async () => {
  const calls = []
  const list = useAdminList(async params => { calls.push(params); return { results: [], count: 0 } }, { search: '', is_active: undefined })
  list.pagination.value.page = 4
  list.filters.value.is_active = false
  await list.search()
  assert.equal(calls[0].page, 1)
  assert.equal(calls[0].is_active, false)
  await list.resetFilters()
  assert.equal('is_active' in calls.at(-1), false)
})

test('慢的旧请求不能覆盖新筛选结果或结束新请求的加载状态', async () => {
  const pending = []
  const list = useAdminList(() => new Promise(resolve => pending.push(resolve)))
  const first = list.loadData(), second = list.search()
  pending[0]({ results: [{ id: 'old' }], count: 1 })
  await first
  assert.equal(list.loading.value, true)
  pending[1]({ results: [{ id: 'new' }], count: 1 })
  await second
  assert.equal(list.tableData.value[0].id, 'new')
})

test('失败有明确错误状态，重试恢复；删除末页后自动回到有效页', async () => {
  let fail = true
  const calls = []
  const list = useAdminList(async params => { calls.push(params.page); if (fail) throw Error('offline'); return { results: [{ id: 1 }], count: 1 } })
  await list.loadData()
  assert.equal(list.loadError.value, true)
  fail = false; list.pagination.value.page = 2
  await list.loadData()
  assert.equal(list.loadError.value, false)
  assert.equal(list.pagination.value.page, 1)
  assert.deepEqual(calls, [1, 2, 1])
})

test('评论举报优先展示评论而非所属帖子；媒体拒绝脚本地址', () => {
  assert.match(reportTarget({ comment_id: 7, post_id: 2, post_title: '帖子', comment_preview: '评论原文' }), /^评论 #7/)
  assert.equal(safeMediaUrl('javascript:alert(1)'), '')
  assert.equal(safeMediaUrl('//untrusted.example/path'), '')
  assert.equal(safeMediaUrl('/media/example.mp4'), '/media/example.mp4')
})

test('公告与版规的禁用筛选、全文搜索和分页使用完整列表', async () => {
  const rows = Array.from({ length: 24 }, (_, id) => ({ id, title: `公告${id}`, content: id === 23 ? '需要查阅的原文' : '正文', is_active: id < 12 }))
  const list = useLocalAdminList(async () => rows, ['title', 'content'])
  await list.loadData()
  list.activeFilter.value = false
  assert.equal(list.filtered.value.length, 12)
  list.page.value = 2
  assert.equal(list.tableData.value.length, 2)
  list.searchText.value = '原文'; list.page.value = 1
  assert.equal(list.tableData.value[0].id, 23)
  list.resetFilters()
  assert.equal(list.filtered.value.length, 24)
  assert.equal(list.page.value, 1)
})
