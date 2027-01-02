<template>
  <div class="tag-list">
    <el-card>
      <template #header>
        <div class="card-header">
          <span>标签管理</span>
          <el-button type="primary" @click="openDialog()">
            <el-icon><Plus /></el-icon>新增标签
          </el-button>
        </div>
      </template>
      <div class="filter-bar"><el-input v-model="searchText" placeholder="搜索名称或内容" clearable style="width:280px" @input="page = 1" /><el-button @click="resetFilters">重置</el-button></div>
      <AdminListStatus :total="filtered.length" :loading="loading" :error="loadError" @reload="loadData" />
      <el-table :data="tableData" v-loading="loading" stripe border row-key="id" :empty-text="loadError ? '数据加载失败' : '暂无符合条件的记录'">
        <el-table-column prop="id" label="ID" width="90" class-name="id-column" />
        <el-table-column prop="name" label="标签名称" min-width="150" />
        <el-table-column label="标签颜色" width="150">
          <template #default="{ row }">
            <span v-if="row.color" class="color-dot" :style="{ backgroundColor: row.color }"></span>
            {{ row.color || '-' }}
          </template>
        </el-table-column>
        <el-table-column prop="post_count" label="帖子数" width="100" />
        <el-table-column prop="description" label="描述" min-width="200" show-overflow-tooltip />
        <el-table-column label="操作" width="140" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" link size="small" @click="openDialog(row)">编辑</el-button>
            <el-button type="danger" link size="small" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="pagination-wrap"><el-pagination v-model:current-page="page" v-model:page-size="pageSize" :total="filtered.length" :page-sizes="[10,20,50]" layout="total, sizes, prev, pager, next" @size-change="page = 1" /></div>
    </el-card>

    <el-dialog v-model="dialogVisible" :title="editingTag ? '编辑标签' : '新增标签'" width="600px" :close-on-click-modal="false">
      <p class="dialog-intro">标签用于论坛内容分类，名称和颜色会在帖子中展示。</p><el-form :model="formData" label-width="90px">
        <el-form-item label="名称" required>
          <el-input v-model="formData.name" placeholder="例如：传统戏剧" maxlength="50" show-word-limit />
        </el-form-item>
        <el-form-item label="颜色">
          <div class="color-editor"><el-color-picker v-model="formData.color" :predefine="['#a63e35', '#376e59', '#3d638c', '#9a722d', '#75628f', '#667085']" /><el-input v-model="formData.color" maxlength="7" placeholder="#A63E35" aria-label="标签颜色十六进制值" /></div>
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="formData.description" type="textarea" :rows="3" placeholder="说明标签适用的内容，便于管理员统一分类" maxlength="500" show-word-limit />
        </el-form-item>
        <el-form-item label="显示预览"><span class="tag-preview" :style="{ color: validColor, borderColor: validColor }">{{ formData.name || '标签名称' }}</span><span class="form-hint">帖子中的标签样式</span></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleSubmit" :loading="submitting">{{ editingTag ? '保存修改' : '创建标签' }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useLocalAdminList } from '@/composables/useLocalAdminList'
import AdminListStatus from '@/components/AdminListStatus.vue'
import adminApi from '@/api/admin'
import { ElMessage, ElMessageBox } from 'element-plus'

const { tableData, filtered, searchText, activeFilter, loading, loadError, page, pageSize, loadData, resetFilters } = useLocalAdminList(adminApi.getTags, ['name','description'])
const submitting = ref(false)
const dialogVisible = ref(false)
const editingTag = ref(null)
const formData = ref({ name: '', color: '#8B2500', description: '' })


function openDialog(tag = null) {
  editingTag.value = tag
  formData.value = tag
    ? { name: tag.name, color: tag.color || '#8B2500', description: tag.description || '' }
    : { name: '', color: '#8B2500', description: '' }
  dialogVisible.value = true
}

const validColor = computed(() => /^#[0-9a-f]{6}$/i.test(formData.value.color) ? formData.value.color : '#a63e35')

async function handleSubmit() {
  if (!/^#[0-9a-f]{6}$/i.test(formData.value.color)) { ElMessage.warning('请输入有效的六位十六进制颜色，如 #A63E35'); return }
  if (!formData.value.name.trim()) {
    ElMessage.warning('请输入标签名称')
    return
  }
  if (submitting.value) return
  submitting.value = true
  try {
    if (editingTag.value) {
      await adminApi.updateTag(editingTag.value.id, formData.value)
      ElMessage.success('更新成功')
    } else {
      await adminApi.createTag(formData.value)
      ElMessage.success('创建成功')
    }
    dialogVisible.value = false
    loadData()
  } finally {
    submitting.value = false
  }
}

async function handleDelete(row) {
  await ElMessageBox.confirm(`确定要删除标签「${row.name}」吗？`, '确认删除', { type: 'warning' })
  await adminApi.deleteTag(row.id)
  ElMessage.success('删除成功')
  loadData()
}

onMounted(() => { loadData() })
</script>

<style scoped>
.card-header { display: flex; justify-content: space-between; align-items: center; }
.color-dot {
  display: inline-block;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  vertical-align: middle;
  margin-right: 6px;
}
</style>
