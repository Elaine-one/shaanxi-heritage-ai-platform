import test from 'node:test'
import assert from 'node:assert/strict'
import { assertAdminJson } from '../src/utils/admin-response.js'
import { useAdminList } from '../src/composables/useAdminList.js'

test('旧 SPA 页面即使返回 200，也不能作为有效管理 API 响应', () => {
  assert.throws(
    () =>
      assertAdminJson({
        status: 200,
        headers: { 'content-type': 'text/html' },
        data: '<!DOCTYPE html><html></html>',
      }),
    /非 JSON/,
  )
  assert.doesNotThrow(() =>
    assertAdminJson({
      status: 200,
      headers: { 'content-type': 'application/json; charset=utf-8' },
      data: { results: [], count: 0 },
    }),
  )
  assert.doesNotThrow(() =>
    assertAdminJson({ status: 204, headers: {}, data: '' }),
  )
})

test('非列表响应显示加载失败，而有效空列表仍然显示为空', async () => {
  let response = '<html>页面回退</html>'
  const list = useAdminList(async () => response)
  await list.loadData()
  assert.equal(list.loadError.value, true)
  response = { detail: '错误响应' }
  await list.loadData()
  assert.equal(list.loadError.value, true)
  response = { results: [], count: 0 }
  await list.loadData()
  assert.equal(list.loadError.value, false)
  assert.equal(list.pagination.value.total, 0)
})
