<template>
  <div ref="pageRoot" class="management-page report-management">
    <header class="management-heading">
      <div>
        <h1>举报处理</h1>
        <p>核查被举报内容，记录处理依据与结果</p>
      </div>
      <div v-if="!error" class="heading-summary">
        <span class="status-dot is-warning"></span
        ><strong>{{ loading ? '—' : pendingCount }}</strong
        ><span>条待处理</span>
      </div>
    </header>
    <form
      class="management-query"
      aria-label="举报查询"
      @submit.prevent="submit"
    >
      <div class="query-field query-keyword">
        <label for="report-keyword">举报关键词</label
        ><el-input
          id="report-keyword"
          v-model="draft.q"
          placeholder="举报人、内容、描述或举报编号"
          clearable
          ><template #prefix
            ><el-icon><Search /></el-icon></template
        ></el-input>
      </div>
      <div class="query-field">
        <label for="report-status">处理状态</label
        ><el-select
          id="report-status"
          v-model="draft.status"
          placeholder="全部状态"
          clearable
          ><el-option
            v-for="(item, key) in reportStatuses"
            :key="key"
            :value="key"
            :label="item.label"
        /></el-select>
      </div>
      <div class="query-field">
        <label for="report-reason">举报原因</label
        ><el-select
          id="report-reason"
          v-model="draft.reason"
          placeholder="全部原因"
          clearable
          ><el-option
            v-for="(label, key) in reportReasons"
            :key="key"
            :value="key"
            :label="label"
        /></el-select>
      </div>
      <div class="query-actions">
        <el-button type="primary" native-type="submit" :loading="loading"
          >查询</el-button
        ><el-button @click="reset">重置</el-button>
      </div>
    </form>
    <section class="management-panel" aria-labelledby="report-table-title">
      <div class="management-toolbar">
        <div class="toolbar-title">
          <h2 id="report-table-title">举报列表</h2>
          <span class="result-count">{{
            loading
              ? '正在加载…'
              : error
                ? '暂不可用'
                : pagination.total + ' 条记录'
          }}</span>
        </div>
        <el-tooltip content="刷新当前查询结果"
          ><el-button
            class="icon-button"
            aria-label="刷新举报列表"
            :loading="loading"
            @click="refresh"
            ><el-icon><Refresh /></el-icon></el-button
        ></el-tooltip>
      </div>
      <el-table
        :data="rows"
        v-loading="loading"
        row-key="id"
        class="management-table"
      >
        <el-table-column label="举报内容" min-width="300" show-overflow-tooltip
          ><template #default="{ row }"
            ><div class="report-content-cell">
              <RouterLink class="record-link" :to="detailLink(row)">{{
                row.comment_id
                  ? richContentText(row.comment_preview) ||
                    '评论 #' + row.comment_id
                  : row.post_title || '关联内容不可用'
              }}</RouterLink><span class="secondary-line"
                ><span class="content-kind">{{
                  row.comment_id ? '评论' : '帖子'
                }}</span
                >举报 #{{ row.id
                }}<span v-if="row.post_title && row.comment_id">
                  · {{ row.post_title }}</span
                ></span
              >
            </div></template
          ></el-table-column
        >
        <el-table-column label="举报原因" width="120"
          ><template #default="{ row }">{{
            row.reason_display || reportReasons[row.reason] || row.reason
          }}</template></el-table-column
        >
        <el-table-column label="举报人" width="140" show-overflow-tooltip
          ><template #default="{ row }">{{
            row.reporter_name || '—'
          }}</template></el-table-column
        >
        <el-table-column label="补充描述" min-width="180" show-overflow-tooltip
          ><template #default="{ row }"
            ><span :class="{ 'text-muted': !row.description }">{{
              row.description || '未填写'
            }}</span></template
          ></el-table-column
        >
        <el-table-column label="举报时间" width="170"
          ><template #default="{ row }">{{
            formatDate(row.created_at)
          }}</template></el-table-column
        >
        <el-table-column label="处理状态" width="110"
          ><template #default="{ row }"
            ><span class="status-text"
              ><i :class="['status-dot', 'is-' + statusColor(row.status)]"></i
              >{{ reportStatuses[row.status]?.label || row.status }}</span
            ></template
          ></el-table-column
        >
        <el-table-column label="操作" width="130" fixed="right"
          ><template #default="{ row }"
            ><RouterLink class="record-link" :to="detailLink(row)">{{
              ['pending', 'processing'].includes(row.status)
                ? '核查处理'
                : '查看详情'
            }}</RouterLink></template
          ></el-table-column
        >
        <template #empty
          ><ManagementEmpty
            :error="error"
            :filtered="filtered"
            @retry="refresh"
            @reset="reset"
        /></template>
      </el-table>
      <div v-if="!error && pagination.total" class="management-pagination">
        <span>第 {{ pagination.page }} 页</span
        ><el-pagination
          :current-page="pagination.page"
          :page-size="pagination.pageSize"
          :total="pagination.total"
          :page-sizes="[10, 20, 50]"
          layout="sizes, prev, pager, next, jumper"
          @current-change="changePage"
          @size-change="changeSize"
        />
      </div>
    </section>
  </div>
</template>
<script setup>
import { ref, computed } from 'vue'
import { useRoute } from 'vue-router'
import adminApi from '@/api/admin'
import { reportReasons, reportStatuses, formatDate } from '@/utils/management'
import { filterReports } from '@/utils/management-query'
import { useManagementList } from '@/composables/useManagementList'
import { useManagementScroll } from '@/composables/useManagementScroll'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import { richContentText } from '@/utils/rich-content'
const route = useRoute(),
  pageRoot = ref(null)
const {
  draft,
  applied,
  pagination,
  rows,
  metadata,
  loading,
  error,
  refresh,
  submit,
  reset,
  changePage,
  changeSize,
} = useManagementList(
  async (state) => {
    const data = await adminApi.getReports()
    const all = Array.isArray(data) ? data : data.results || []
    const selected = filterReports(all, state.filters)
    return {
      results: selected.slice(
        (state.page - 1) * state.size,
        state.page * state.size,
      ),
      count: selected.length,
      meta: {
        pendingCount: all.filter((row) => row.status === 'pending').length,
      },
    }
  },
  {
    path: '/forum/reports',
    fields: {
      q: null,
      status: Object.keys(reportStatuses),
      reason: Object.keys(reportReasons),
    },
  },
)
useManagementScroll(pageRoot, loading)
const pendingCount = computed(() => metadata.value.pendingCount || 0)
const filtered = computed(() => Object.values(applied.value).some(Boolean))
const detailLink = (row) => ({
  path: `/forum/reports/${row.id}`,
  query: { ...route.query },
})
const statusColor = (status) =>
  ({
    pending: 'warning',
    processing: 'primary',
    resolved: 'success',
    rejected: 'muted',
  })[status] || 'muted'
</script>
