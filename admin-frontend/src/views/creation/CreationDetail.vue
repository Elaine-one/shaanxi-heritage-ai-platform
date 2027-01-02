<template>
  <el-card v-loading="loading">
    <template #header><div class="card-header"><span>创作详情与审核</span><el-button @click="$router.push('/creation')">返回创作列表</el-button></div></template>
    <el-alert v-if="loadError" type="error" title="创作信息加载失败" :closable="false"><el-button link @click="loadDetail">重新加载</el-button></el-alert>
    <template v-if="creation">
      <div class="record-heading"><div><h2>{{ creation.title }}</h2><p>作品 ID：{{ creation.id }}</p></div><el-tag :type="statusTypes[creation.status]">{{ statuses[creation.status] || creation.status }}</el-tag></div>
      <el-descriptions :column="2" border>
        <el-descriptions-item label="作者"><RouterLink class="record-link" :to="`/users/${creation.author_id}`">{{ creation.author }}</RouterLink></el-descriptions-item><el-descriptions-item label="作品类型">{{ types[creation.type] || creation.type }}</el-descriptions-item>
        <el-descriptions-item label="关联非遗">{{ creation.heritage_name || '未关联' }}</el-descriptions-item><el-descriptions-item label="公开范围">{{ creation.is_public ? '公开' : '仅本人可见' }}</el-descriptions-item>
        <el-descriptions-item label="创建时间">{{ formatDate(creation.created_at) }}</el-descriptions-item><el-descriptions-item label="更新时间">{{ formatDate(creation.updated_at) }}</el-descriptions-item>
        <el-descriptions-item label="互动数据" :span="2">浏览 {{ creation.view_count }} · 点赞 {{ creation.like_count }} · 评论 {{ creation.comment_count }} · 分享 {{ creation.share_count }}</el-descriptions-item>
        <el-descriptions-item label="标签" :span="2">{{ creation.tags?.join('、') || '未设置' }}</el-descriptions-item>
      </el-descriptions>
      <h3 class="detail-section-title">{{ creation.type === 'article' ? '作品正文' : '作品说明' }}</h3><div class="content-reading">{{ creation.description || '未填写' }}</div>
      <template v-if="creation.type !== 'article'">
        <h3 class="detail-section-title">媒体预览</h3>
        <div v-if="mediaUrl" class="media-preview">
          <video v-if="creation.type === 'video'" :src="mediaUrl" controls preload="metadata" :poster="safeMediaUrl(creation.thumbnail_url)" />
          <audio v-else-if="creation.type === 'music'" :src="mediaUrl" controls preload="metadata" />
          <el-image v-else :src="mediaUrl" :preview-src-list="[mediaUrl]" fit="contain" preview-teleported><template #error>媒体无法加载</template></el-image>
          <a class="record-link" :href="mediaUrl" target="_blank" rel="noopener">在新窗口查看原文件 ↗</a>
        </div><p v-else class="form-hint">此作品未上传媒体文件。</p>
      </template>
      <h3 class="detail-section-title">管理操作</h3>
      <div class="review-toolbar"><el-select v-model="nextStatus" style="width:160px" aria-label="作品处理状态"><el-option v-for="(label,key) in statuses" :key="key" :label="label" :value="key" /></el-select><el-button type="primary" :disabled="nextStatus === creation.status || busy" @click="saveStatus">保存审核状态</el-button><el-button :disabled="busy" @click="toggleFeatured">{{ creation.is_featured ? '取消精选' : '设为精选' }}</el-button><el-button :disabled="busy" @click="togglePublic">{{ creation.is_public ? '改为私密' : '设为公开' }}</el-button><el-button type="danger" plain :disabled="busy" @click="handleDelete">删除创作</el-button></div>
    </template>
  </el-card>
</template>
<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import adminApi from '@/api/admin'
import { formatDate, safeMediaUrl } from '@/utils/management'
const route = useRoute(), router = useRouter()
const loading = ref(false), loadError = ref(false), creation = ref(null), nextStatus = ref(''), busy = ref(false)
const types = { video: '视频', photo: '图片', article: '文章', music: '音乐' }
const statuses = { draft: '草稿', published: '已发布', reviewing: '审核中', rejected: '已拒绝', archived: '已归档' }
const statusTypes = { draft: 'info', published: 'success', reviewing: 'warning', rejected: 'danger', archived: 'info' }
const mediaUrl = computed(() => safeMediaUrl(creation.value?.media_url))
async function loadDetail() {
  loading.value = true; loadError.value = false
  try { creation.value = await adminApi.getCreationDetail(route.params.id); nextStatus.value = creation.value.status }
  catch { creation.value = null; loadError.value = true }
  finally { loading.value = false }
}
async function update(data) {
  if (busy.value) return
  busy.value = true
  try { await adminApi.updateCreation(creation.value.id, data); ElMessage.success('作品信息已更新'); await loadDetail() }
  catch { /* request interceptor */ }
  finally { busy.value = false }
}
function toggleFeatured() { return update({ is_featured: !creation.value.is_featured }) }
function togglePublic() { return update({ is_public: !creation.value.is_public }) }
function saveStatus() { return update({ status: nextStatus.value }) }
async function handleDelete() {
  try { await ElMessageBox.confirm(`确定删除「${creation.value.title}」？`, '删除创作', { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' }); busy.value = true; await adminApi.deleteCreation(creation.value.id); ElMessage.success('已删除'); router.push('/creation') }
  catch { /* cancellation or request error */ }
  finally { busy.value = false }
}
onMounted(loadDetail)
</script>
