<template>
  <div class="dashboard">
    <header class="dashboard-heading">
      <div><h1>仪表盘</h1><p>平台内容、用户与社区运营数据</p></div>
      <div class="dashboard-tools"><span>{{ today }}</span><el-button :loading="statsLoading || logsLoading" @click="refresh"><el-icon><Refresh /></el-icon>刷新数据</el-button></div>
    </header>

    <div v-if="statsError" class="load-error" role="alert">统计数据加载失败，当前数量暂不可用。<button @click="loadStats">重新加载</button></div>
    <section class="metrics-grid" aria-label="平台管理统计" :aria-busy="statsLoading">
      <article v-for="item in dashboardMetrics" :key="item.key" class="stat-card" :class="{ 'has-pending': item.attention && stats?.[item.key] > 0 }" :data-metric="item.key">
        <span class="stat-icon"><el-icon><component :is="item.icon" /></el-icon></span>
        <div class="stat-info"><strong>{{ count(item.key) }}</strong><span>{{ item.label }}</span></div>
      </article>
    </section>

    <div class="dashboard-columns">
      <section class="quick-panel" aria-labelledby="quick-title">
        <div class="section-heading"><h2 id="quick-title">快捷操作</h2></div>
        <nav class="quick-actions" aria-label="管理快捷操作">
          <RouterLink v-for="entry in dashboardShortcuts" :key="entry.path" :to="entry.pending ? { path: entry.path, query: { status: 'pending' } } : entry.path" class="quick-action" :class="{ 'needs-attention': entry.pending && stats?.pending_report_count > 0 }">
            <el-icon><component :is="entry.icon" /></el-icon><span>{{ entry.label }}</span>
            <span v-if="entry.pending && stats?.pending_report_count > 0" class="pending-badge">{{ count('pending_report_count') }}</span>
          </RouterLink>
        </nav>
      </section>
      <section class="activity-panel" aria-labelledby="activity-title" :aria-busy="logsLoading">
        <div class="section-heading"><h2 id="activity-title">最近操作</h2><span class="section-note">最近 {{ operationLogs.length }} 条</span></div>
        <div v-if="logsLoading" class="panel-state">正在读取操作记录…</div>
        <div v-else-if="logsError" class="panel-state" role="alert">操作记录加载失败<button @click="loadLogs">重新加载</button></div>
        <div v-else-if="!operationLogs.length" class="panel-state">暂无操作记录</div>
        <div v-else class="activity-table-wrap" tabindex="0" aria-label="最近操作记录，可滚动查看">
          <table class="activity-table">
            <thead><tr><th>操作</th><th>资源类型</th><th>对象</th><th>操作人</th><th>时间</th></tr></thead>
            <tbody><tr v-for="log in operationLogs" :key="log.id">
              <td><span class="operation-label" :class="{ 'is-danger': log.action === 'delete' }">{{ operationAction(log) }}</span></td>
              <td>{{ operationResource(log) }}</td>
              <td class="log-target" :title="operationTarget(log)">{{ operationTarget(log) }}</td>
              <td class="log-actor" :title="log.user || '—'">{{ log.user || '—' }}</td>
              <td class="log-time" :title="operationTime(log.created_at, true)">{{ operationTime(log.created_at) }}</td>
            </tr></tbody>
          </table>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import adminApi from '@/api/admin'
import { dashboardMetrics, dashboardShortcuts, displayCount, operationTarget, operationResource, operationAction, operationTime } from '@/utils/dashboard'

const today = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: 'long', day: 'numeric', weekday: 'long' }).format(new Date())
const stats = ref(null)
const statsLoading = ref(false)
const statsError = ref(false)
const operationLogs = ref([])
const logsLoading = ref(false)
const logsError = ref(false)
const count = key => displayCount(stats.value?.[key])
async function loadStats() {
  if (statsLoading.value) return
  statsLoading.value = true
  statsError.value = false
  try { stats.value = await adminApi.getStats() }
  catch { stats.value = null; statsError.value = true }
  finally { statsLoading.value = false }
}
async function loadLogs() {
  if (logsLoading.value) return
  logsLoading.value = true
  logsError.value = false
  try {
    const data = await adminApi.getOperationLogs({ page: 1, page_size: 10 })
    operationLogs.value = data.results || []
  } catch { operationLogs.value = []; logsError.value = true }
  finally { logsLoading.value = false }
}
function refresh() { return Promise.all([loadStats(), loadLogs()]) }
onMounted(refresh)
</script>

<style scoped>
.dashboard-heading { display: flex; align-items: center; justify-content: space-between; gap: 20px; margin-bottom: 22px; }
.dashboard-heading h1 { margin: 0; font-size: 22px; line-height: 1.4; font-weight: 600; color: #1d2939; }
.dashboard-heading p { margin: 7px 0 0; color: #667085; font-size: 13px; }
.dashboard-tools { display: flex; align-items: center; gap: 18px; }
.dashboard-tools > span { color: #7b8797; font-size: 12px; }
.dashboard-tools .el-icon { margin-right: 6px; }
.metrics-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; margin-bottom: 22px; }
.stat-card { display: flex; align-items: center; gap: 18px; min-width: 0; min-height: 110px; padding: 20px 22px; border: 1px solid var(--admin-line); border-radius: 5px; background: #fff; }
.stat-icon { display: grid; place-items: center; width: 46px; height: 46px; flex-shrink: 0; color: #5f7087; background: #edf1f6; border-radius: 5px; font-size: 24px; }
.stat-info { display: flex; min-width: 0; flex-direction: column; gap: 7px; }
.stat-info strong { color: #263445; font-size: 30px; font-weight: 600; line-height: 1.1; font-variant-numeric: tabular-nums; }
.stat-info > span { color: #667085; font-size: 13px; line-height: 1.5; }
.has-pending .stat-icon { color: #b8751b; background: #fff4e3; }
.has-pending .stat-info strong { color: #a76c19; }
.dashboard-columns { display: grid; grid-template-columns: minmax(280px, 0.85fr) minmax(0, 1.3fr); gap: 22px; align-items: start; }
.quick-panel, .activity-panel { min-width: 0; background: #fff; border: 1px solid var(--admin-line); border-radius: 5px; }
.section-heading { display: flex; align-items: center; justify-content: space-between; gap: 16px; min-height: 56px; padding: 17px 20px; border-bottom: 1px solid var(--admin-line); }
.section-heading h2 { margin: 0; color: #344054; font-size: 15px; line-height: 1.4; font-weight: 600; }
.section-note { font-size: 12px; color: #7c8796; }
.quick-actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; padding: 20px; }
.quick-action { display: flex; align-items: center; gap: 10px; min-height: 44px; padding: 10px 13px; border: 1px solid #dce2ea; border-radius: 4px; color: #475467; background: #fff; text-decoration: none; font-size: 13px; }
.quick-action .el-icon { color: #738196; font-size: 17px; flex-shrink: 0; }
.quick-action:hover { background: #f5f7fa; border-color: #aeb9c9; color: #263445; }
.quick-action.needs-attention { border-color: #e7cc9d; }
.quick-action.needs-attention .el-icon { color: #b17d2d; }
.pending-badge { display: grid; place-items: center; min-width: 19px; height: 19px; padding: 0 5px; margin-left: auto; border-radius: 3px; background: #fff0d7; color: #9b681d; font-size: 11px; font-variant-numeric: tabular-nums; }
.activity-table-wrap { max-height: 365px; overflow: auto; padding: 0 16px 6px; }
.activity-table { width: 100%; min-width: 540px; table-layout: fixed; border-collapse: collapse; text-align: left; font-size: 13px; }
.activity-table th { position: sticky; top: 0; z-index: 1; padding: 12px 10px; border-bottom: 1px solid #e8edf3; background: #fff; color: #667085; font-size: 12px; font-weight: 500; }
.activity-table td { padding: 13px 10px; border-bottom: 1px solid #edf0f4; color: #475467; line-height: 20px; }
.activity-table tbody tr:last-child td { border-bottom: 0; }
.activity-table tbody tr:hover { background: #f8fafc; }
.activity-table th:first-child { width: 60px; }
.activity-table th:nth-child(2) { width: 92px; }
.activity-table th:nth-child(4) { width: 100px; }
.activity-table th:last-child { width: 122px; }
.log-target, .log-actor { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.log-time { color: #7b8797 !important; font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.operation-label { color: #526477; font-size: 12px; }
.operation-label.is-danger { color: var(--el-color-danger); }
.panel-state { display: flex; align-items: center; justify-content: center; gap: 12px; min-height: 200px; color: #667085; font-size: 13px; }
.panel-state button, .load-error button { padding: 0; border: 0; background: transparent; color: var(--el-color-primary); font: inherit; cursor: pointer; text-decoration: underline; text-underline-offset: 3px; }
.load-error { display: flex; gap: 12px; margin-bottom: 16px; padding: 12px 16px; border: 1px solid #eacac6; border-radius: 4px; background: #fff6f5; color: #a6483d; font-size: 13px; }
@media (max-width: 1200px) {
  .stat-card { gap: 13px; padding-inline: 17px; }
  .stat-icon { width: 40px; height: 40px; font-size: 22px; }
  .dashboard-columns { grid-template-columns: minmax(260px, 0.9fr) minmax(0, 1.2fr); gap: 18px; }
  .quick-actions { padding: 16px; gap: 10px; }
}
@media (max-width: 1000px) {
  .dashboard-columns { grid-template-columns: 1fr; }
  .dashboard-tools > span { display: none; }
  .quick-actions { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
}
@media (max-width: 500px) {
  .dashboard-heading { gap: 14px; }
  .dashboard-heading h1 { font-size: 20px; }
  .dashboard-heading p { font-size: 12px; }
  .dashboard-tools .el-button { padding-inline: 10px; font-size: 12px; }
  .dashboard-tools .el-icon { display: none; }
  .stat-card { gap: 12px; min-height: 102px; padding: 16px 13px; }
  .stat-icon { width: 34px; height: 34px; font-size: 19px; }
  .stat-info strong { font-size: 26px; }
  .stat-info > span { font-size: 12px; }
  .quick-actions { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .section-heading { padding-inline: 16px; }
}
</style>
