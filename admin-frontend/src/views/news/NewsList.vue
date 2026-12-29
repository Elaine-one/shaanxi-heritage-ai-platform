<template>
  <div class="news-list">
    <el-card>
      <template #header>
        <div class="card-header">
          <span>新闻资讯管理</span>
          <el-button type="primary" @click="$router.push('/news/create')">
            <el-icon><Plus /></el-icon>新增资讯
          </el-button>
        </div>
      </template>

      <div class="filter-bar">
        <el-input v-model="filters.search" placeholder="搜索标题" clearable style="width: 200px" @clear="search" @keyup.enter="search" />
        <el-select v-model="filters.is_active" placeholder="状态" clearable style="width: 120px" @change="search">
          <el-option label="已发布" :value="true" />
          <el-option label="未发布" :value="false" />
        </el-select>
        <el-select v-model="filters.is_featured" placeholder="精选" clearable style="width: 120px" @change="search">
          <el-option label="精选" :value="true" />
          <el-option label="普通" :value="false" />
        </el-select>
        <el-button type="primary" @click="search">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>

      <AdminListStatus :total="pagination.total" :loading="loading" :error="loadError" @reload="loadData" />
      <el-table :data="tableData" v-loading="loading" stripe border row-key="id" :empty-text="loadError ? '数据加载失败' : '暂无符合条件的记录'">
        <el-table-column prop="title" label="标题" min-width="222">
          <template #default="{ row }">
            <div class="catalog-record">
              <RouterLink class="record-link" :to="`/news/${row.id}`" :title="row.title">{{ row.title }}</RouterLink>
              <span>ID {{ row.id }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="author" label="作者" width="96" show-overflow-tooltip />
        <el-table-column prop="source" label="来源" width="120" show-overflow-tooltip />
        <el-table-column prop="publish_date" label="发布日期" width="122" />
        <el-table-column label="状态" width="80">
          <template #default="{ row }">
            <el-tag :type="row.is_active ? 'success' : 'info'" size="small">
              {{ row.is_active ? '已发布' : '未发布' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="精选" width="80">
          <template #default="{ row }">
            <el-tag :type="row.is_featured ? 'warning' : 'info'" size="small">
              {{ row.is_featured ? '精选' : '普通' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="view_count" label="浏览量" width="80" />
        <el-table-column label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" link size="small" @click="$router.push(`/news/${row.id}`)">编辑</el-button>
            <el-button type="danger" link size="small" :disabled="!row.is_active" @click="handleWithdraw(row)">撤回</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination-wrap">
        <el-pagination
          v-model:current-page="pagination.page"
          v-model:page-size="pagination.pageSize"
          :total="pagination.total"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next, jumper"
          @size-change="search"
          @current-change="loadData"
        />
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useAdminList } from '@/composables/useAdminList'
import AdminListStatus from '@/components/AdminListStatus.vue'
import newsApi from '@/api/news'
import { ElMessage, ElMessageBox } from 'element-plus'

const { filters, pagination, tableData, loading, loadError, loadData, search, resetFilters } = useAdminList(newsApi.getList, { search: '', is_active: undefined, is_featured: undefined })


async function handleWithdraw(row) {
  const confirmed = await ElMessageBox.confirm(`撤回「${row.title}」后不再展示，可通过编辑重新发布。`, '确认撤回', { type: 'warning' }).catch(() => false)
  if (!confirmed) return
  await newsApi.withdraw(row.id, row.revision)
  ElMessage.success('撤回成功')
  loadData()
}

onMounted(() => { loadData() })
</script>

<style scoped>
.card-header { display: flex; justify-content: space-between; align-items: center; }
.filter-bar { display: flex; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
.pagination-wrap { display: flex; justify-content: flex-end; margin-top: 16px; }
</style>
