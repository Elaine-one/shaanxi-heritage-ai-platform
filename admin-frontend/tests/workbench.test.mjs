import test from 'node:test'
import assert from 'node:assert/strict'
import { menuGroups, adminLocation } from '../src/utils/navigation.js'
import { dashboardMetrics, dashboardShortcuts, displayCount, operationTarget, operationResource, operationAction, operationTime } from '../src/utils/dashboard.js'

test('详情与新增页保留所属菜单和完整返回路径', () => {
  const detail = adminLocation('/heritage/22', '非遗项目详情')
  assert.equal(detail.activeMenu, '/heritage')
  assert.deepEqual(detail.breadcrumbs, [
    { title: '仪表盘', path: '/' }, { title: '非遗项目', path: '/heritage' },
    { title: '非遗项目详情', path: null }
  ])
  assert.equal(adminLocation('/news/create', '新增资讯').activeMenu, '/news')
})

test('论坛保留分组层级；首页不重复；未知路径不误选相近菜单', () => {
  const forum = adminLocation('/forum/reports', '举报管理')
  assert.equal(forum.activeMenu, '/forum/reports')
  assert.deepEqual(forum.breadcrumbs.map(item => item.title), ['仪表盘', '论坛管理', '举报管理'])
  assert.equal(adminLocation('/').breadcrumbs.length, 1)
  assert.equal(adminLocation('/newsroom').activeMenu, '')
  assert.equal(adminLocation('/creations').activeMenu, '')
  const paths = menuGroups.flatMap(group => group.items.flatMap(item => item.children || [item])).map(item => item.path)
  assert.equal(new Set(paths).size, paths.length)
  assert.ok(paths.includes('/creation'))
})

test('未加载或无效数据不显示成真实的零', () => {
  for (const value of [null, undefined, NaN, Infinity, -1, '']) assert.equal(displayCount(value), '—')
  assert.equal(displayCount(0), '0')
  assert.equal(displayCount(1200), '1,200')
})

test('操作记录保留操作对象、资源类型与动作', () => {
  assert.equal(operationTarget({ resource_type: 'auth', resource_name: 'operator' }), 'operator')
  assert.equal(operationResource({ resource_type: 'auth' }), '身份认证')
  assert.equal(operationTarget({ resource_type: 'creation' }), '用户创作')
  assert.equal(operationTarget({ resource_type: 'heritage', resource_name: '测试项目' }), '测试项目')
  assert.equal(operationAction({ action: 'login' }), '登录')
  assert.equal(operationAction({ action: 'update', action_display: '编辑' }), '编辑')
})

test('审计时间使用北京时间，空值及无效时间有明确占位', () => {
  assert.equal(operationTime(null), '—')
  assert.equal(operationTime('invalid'), '—')
  assert.equal(operationTime('2026-12-12T02:30:00Z'), '12-12 10:30')
  assert.equal(operationTime('2026-12-12T02:30:00Z', true), '2026-12-12 10:30')
})


test('保留原管理仪表盘的八项指标与五个快捷操作', () => {
  assert.deepEqual(dashboardMetrics.map(item => item.key), [
    'heritage_count', 'news_count', 'user_count', 'post_count',
    'creation_count', 'pending_report_count', 'today_user_count', 'week_post_count'
  ])
  assert.equal(new Set(dashboardMetrics.map(item => item.key)).size, 8)
  assert.deepEqual(dashboardShortcuts.map(item => item.label), ['非遗管理', '资讯管理', '处理举报', '用户管理', '创作管理'])
  for (const entry of dashboardShortcuts) assert.equal(adminLocation(entry.path).activeMenu, entry.path)
})
