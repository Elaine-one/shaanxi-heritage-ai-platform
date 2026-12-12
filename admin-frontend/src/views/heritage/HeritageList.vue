<template>
  <div ref="pageRoot" class="management-page heritage-management">
    <header class="management-heading">
      <div>
        <h1>非遗项目管理</h1>
        <p>维护项目档案、保护信息与展示资源</p>
      </div>
    </header>
    <form
      class="management-query heritage-query"
      aria-label="项目查询"
      @submit.prevent="submit"
    >
      <div class="query-field query-keyword">
        <label for="heritage-keyword">项目关键词</label
        ><el-input
          id="heritage-keyword"
          v-model="draft.q"
          placeholder="项目名称或档案内容"
          clearable
          ><template #prefix
            ><el-icon><Search /></el-icon></template
        ></el-input>
      </div>
      <div v-for="field in filterFields" :key="field.key" class="query-field">
        <label :for="'heritage-' + field.key">{{ field.label }}</label
        ><el-select
          :id="'heritage-' + field.key"
          v-model="draft[field.key]"
          :placeholder="'全部' + field.label"
          clearable
          ><el-option
            v-for="value in options[field.key]"
            :key="value"
            :label="value"
            :value="value"
        /></el-select>
      </div>
      <div class="query-actions">
        <el-button native-type="submit" type="primary" :loading="loading"
          >查询</el-button
        ><el-button @click="reset">重置</el-button>
      </div>
      <div v-if="filterError" class="filter-load-error">
        筛选选项加载失败<el-button link @click="loadFilters"
          >重新加载</el-button
        >
      </div>
    </form>
    <section class="management-panel" aria-labelledby="heritage-table-title">
      <div class="management-toolbar">
        <div class="toolbar-title">
          <h2 id="heritage-table-title">项目档案</h2>
          <span class="result-count">{{
            loading
              ? '正在加载…'
              : error
                ? '暂不可用'
                : pagination.total + ' 个项目'
          }}</span>
        </div>
        <div class="toolbar-actions">
          <el-button type="primary" @click="router.push(editLink('create'))"
            ><el-icon><Plus /></el-icon>新增项目</el-button
          ><el-tooltip content="刷新当前查询结果"
            ><el-button
              class="icon-button"
              :loading="loading"
              aria-label="刷新项目列表"
              @click="refresh"
              ><el-icon><Refresh /></el-icon></el-button
          ></el-tooltip>
        </div>
      </div>
      <el-table
        :data="rows"
        v-loading="loading"
        row-key="id"
        class="management-table heritage-table"
      >
        <el-table-column
          prop="id"
          label="ID"
          width="76"
          class-name="id-column"
        />
        <el-table-column label="项目名称" min-width="260" show-overflow-tooltip
          ><template #default="{ row }"
            ><RouterLink class="record-link" :to="editLink(row.id)">{{
              row.name
            }}</RouterLink></template
          ></el-table-column
        >
        <el-table-column
          prop="category"
          label="类别"
          width="122"
          show-overflow-tooltip
        />
        <el-table-column prop="level" label="级别" width="104" />
        <el-table-column
          prop="region"
          label="地区"
          width="118"
          show-overflow-tooltip
        />
        <el-table-column
          prop="batch"
          label="入选批次"
          min-width="310"
          show-overflow-tooltip
          ><template #default="{ row }"
            ><span class="batch-value">{{
              row.batch || '未填写'
            }}</span></template
          ></el-table-column
        >
        <el-table-column label="操作" width="140" fixed="right"
          ><template #default="{ row }"
            ><div class="row-actions">
              <RouterLink class="record-link" :to="editLink(row.id)"
                >编辑</RouterLink
              ><el-button
                type="danger"
                link
                :loading="deletingId === row.id"
                @click="handleDelete(row)"
                >删除</el-button
              >
            </div></template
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
import { computed, ref, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import heritageApi from '@/api/heritage'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import { useManagementList } from '@/composables/useManagementList'
import { useManagementScroll } from '@/composables/useManagementScroll'
const route = useRoute(),
  router = useRouter(),
  pageRoot = ref(null)
const {
  draft,
  applied,
  pagination,
  rows,
  loading,
  error,
  refresh,
  submit,
  reset,
  changePage,
  changeSize,
} = useManagementList(
  (state) =>
    heritageApi.getList({
      page: state.page,
      page_size: state.size,
      search: state.filters.q,
      category: state.filters.category,
      level: state.filters.level,
      region: state.filters.region,
    }),
  {
    path: '/heritage',
    fields: { q: null, category: null, level: null, region: null },
  },
)
useManagementScroll(pageRoot, loading)
const filtered = computed(() => Object.values(applied.value).some(Boolean))
const editLink = (id) => ({
  path: '/heritage/' + id,
  query: { ...route.query },
})
const filterFields = [
  { key: 'category', label: '类别' },
  { key: 'level', label: '级别' },
  { key: 'region', label: '地区' },
]
const options = ref({ category: [], level: [], region: [] }),
  filterError = ref(false),
  deletingId = ref(null)
async function loadFilters() {
  filterError.value = false
  try {
    const values = await Promise.all([
      heritageApi.getCategories(),
      heritageApi.getLevels(),
      heritageApi.getRegions(),
    ])
    for (let i = 0; i < filterFields.length; i++) {
      const data = values[i],
        list = Array.isArray(data)
          ? data
          : Object.values(data).find(Array.isArray) || []
      options.value[filterFields[i].key] = list
        .map((item) => (typeof item === 'string' ? item : item.name))
        .filter(Boolean)
    }
  } catch {
    filterError.value = true
  }
}
async function handleDelete(row) {
  if (deletingId.value) return
  try {
    await ElMessageBox.confirm(
      '确定删除「' + row.name + '」？删除后不可恢复。',
      '删除项目档案',
      {
        type: 'warning',
        confirmButtonText: '确认删除',
        cancelButtonText: '取消',
      },
    )
    deletingId.value = row.id
    await heritageApi.delete(row.id)
    ElMessage.success('项目已删除')
    await refresh()
  } catch {
    /* cancellation or request interceptor */
  } finally {
    deletingId.value = null
  }
}
onMounted(loadFilters)
</script>
<style scoped>
.heritage-management {
  max-width: 1560px;
  margin: 0 auto;
}
.heritage-management .heritage-query {
  grid-template-columns: minmax(220px, 1.4fr) repeat(
      3,
      minmax(125px, 0.75fr)
    ) auto;
  gap: 20px;
}
.heritage-table :deep(td.el-table__cell) {
  padding-block: 13px;
}
.heritage-table :deep(.cell) {
  white-space: nowrap;
}
.batch-value {
  color: #667085;
}
.filter-load-error {
  grid-column: 1/-1;
  color: #a63e35;
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 12px;
}
@media (max-width: 1250px) {
  .heritage-management .heritage-query {
    grid-template-columns: 1.3fr 1fr 1fr;
  }
  .heritage-query .query-actions {
    grid-column: auto;
    align-items: end;
    justify-content: flex-end;
  }
}
@media (max-width: 760px) {
  .heritage-management .heritage-query {
    grid-template-columns: 1fr 1fr;
  }
  .heritage-query .query-actions {
    grid-column: 1/-1;
  }
}
</style>
