import test from 'node:test'
import assert from 'node:assert/strict'
import { reactive, effectScope, nextTick } from 'vue'
import {
  readManagementQuery,
  writeManagementQuery,
  filterReports,
} from '../src/utils/management-query.js'
import { useManagementList } from '../src/composables/useManagementList.js'

const spec = {
  path: '/users',
  fields: {
    q: null,
    status: ['active', 'disabled'],
    role: ['staff', 'member'],
  },
}
async function settle() {
  await nextTick()
  await nextTick()
  await nextTick()
}
function fixture(fetchRows, query = {}) {
  const route = reactive({
    path: '/users',
    query,
    fullPath: '/users?' + new URLSearchParams(query),
  })
  const router = {
    async replace(target) {
      route.query = target.query
      route.path = target.path
      route.fullPath = target.path + '?' + new URLSearchParams(target.query)
    },
  }
  const scope = effectScope()
  const list = scope.run(() =>
    useManagementList(fetchRows, spec, { route, router }),
  )
  return { route, router, list, stop: () => scope.stop() }
}

test('URL 查询条件校验，并兼容重复参数、负页码和非法分页大小', () => {
  const parsed = readManagementQuery(
    {
      q: ['  皮影  ', 'unused'],
      status: 'invalid',
      page: '-1',
      size: '999',
      role: 'member',
    },
    spec.fields,
  )
  assert.deepEqual(parsed, {
    filters: { q: '皮影', status: '', role: 'member' },
    page: 1,
    size: 10,
  })
  assert.deepEqual(writeManagementQuery(parsed), { q: '皮影', role: 'member' })
})

test('未提交的查询不影响刷新与翻页，提交后写入 URL 并回到首页', async () => {
  const calls = []
  const f = fixture(
    async (state) => {
      calls.push(state)
      return { results: [], count: 50 }
    },
    { page: '2' },
  )
  await settle()
  f.list.draft.value.q = 'new-user'
  await f.list.refresh()
  assert.equal(calls.at(-1).filters.q, '')
  assert.equal(calls.at(-1).page, 2)
  await f.list.submit()
  await settle()
  assert.equal(f.route.query.q, 'new-user')
  assert.equal(f.list.pagination.value.page, 1)
  await f.list.changePage(3)
  await settle()
  assert.equal(calls.at(-1).filters.q, 'new-user')
  assert.equal(calls.at(-1).page, 3)
  await f.list.reset()
  await settle()
  assert.equal(f.route.query.q, undefined)
  assert.equal(f.list.draft.value.q, '')
  f.stop()
})

test('浏览器返回时从 URL 恢复查询与页码，旧响应不会覆盖当前结果', async () => {
  const pending = []
  const f = fixture(
    (state) => new Promise((resolve) => pending.push({ state, resolve })),
  )
  await settle()
  f.list.draft.value.status = 'disabled'
  await f.list.submit()
  await settle()
  pending[1].resolve({
    results: [{ id: 'new' }],
    count: 30,
    meta: { pendingCount: 2 },
  })
  await settle()
  pending[0].resolve({
    results: [{ id: 'old' }],
    count: 1,
    meta: { pendingCount: 10 },
  })
  await settle()
  assert.equal(f.list.rows.value[0].id, 'new')
  assert.equal(f.list.metadata.value.pendingCount, 2)
  await f.router.replace({
    path: '/users',
    query: { q: 'old-query', page: '2' },
  })
  await settle()
  pending[2].resolve({ results: [{ id: 'restored' }], count: 30 })
  await settle()
  assert.equal(f.list.draft.value.q, 'old-query')
  assert.equal(f.list.pagination.value.page, 2)
  assert.equal(f.list.rows.value[0].id, 'restored')
  f.stop()
})

test('举报查询保留评论原文搜索，多个条件需同时匹配', () => {
  const rows = [
    {
      id: 1,
      status: 'pending',
      reason: 'spam',
      comment_preview: '重复广告',
      reporter_name: '用户甲',
    },
    { id: 2, status: 'rejected', reason: 'spam', comment_preview: '重复广告' },
  ]
  assert.deepEqual(
    filterReports(rows, { q: '重复', status: 'pending', reason: 'spam' }).map(
      (r) => r.id,
    ),
    [1],
  )
  assert.equal(
    filterReports(rows, { q: '找不到', status: '', reason: '' }).length,
    0,
  )
})

test('请求失败可使用原查询重试，并恢复正常列表', async () => {
  let fail = true
  const calls = []
  const f = fixture(
    async (state) => {
      calls.push(state)
      if (fail) throw new Error('unavailable')
      return { results: [{ id: 1 }], count: 1 }
    },
    { q: 'account', role: 'member' },
  )
  await settle()
  assert.equal(f.list.error.value, true)
  assert.equal(f.list.loading.value, false)
  f.list.draft.value.q = 'unsaved'
  fail = false
  await f.list.refresh()
  assert.equal(calls.at(-1).filters.q, 'account')
  assert.equal(f.list.error.value, false)
  assert.equal(f.list.rows.value[0].id, 1)
  f.stop()
})

test('记录减少后自动回到有效末页，保留已应用查询', async () => {
  const calls = []
  const f = fixture(
    async (state) => {
      calls.push(state)
      return { results: state.page === 2 ? [{ id: 'last' }] : [], count: 11 }
    },
    { page: '4', status: 'disabled' },
  )
  await settle()
  assert.equal(f.route.query.page, '2')
  assert.equal(f.route.query.status, 'disabled')
  assert.equal(f.list.pagination.value.page, 2)
  assert.equal(calls.at(-1).page, 2)
  assert.equal(f.list.rows.value[0].id, 'last')
  f.stop()
})
