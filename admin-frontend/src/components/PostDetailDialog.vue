<template>
  <el-dialog
    :model-value="modelValue"
    title="帖子详情"
    width="820px"
    destroy-on-close
    @update:model-value="$emit('update:modelValue', $event)"
  >
    <div v-loading="loading" class="detail-dialog-content">
      <el-alert v-if="error" title="帖子加载失败" type="error" :closable="false"
        ><el-button link @click="load">重新加载</el-button></el-alert
      >
      <template v-else-if="post">
        <div class="record-heading">
          <h2>{{ post.title }}</h2>
          <el-tag>{{ statusNames[post.status] || post.status }}</el-tag>
        </div>
        <el-descriptions :column="2" border>
          <el-descriptions-item label="帖子 ID">{{
            post.id
          }}</el-descriptions-item>
          <el-descriptions-item label="作者"
            ><RouterLink
              class="record-link"
              :to="`/users/${post.author_id}`"
              @click="$emit('update:modelValue', false)"
              >{{ post.author }}</RouterLink
            ></el-descriptions-item
          >
          <el-descriptions-item label="发布时间">{{
            formatDate(post.created_at)
          }}</el-descriptions-item>
          <el-descriptions-item label="更新时间">{{
            formatDate(post.updated_at)
          }}</el-descriptions-item>
          <el-descriptions-item label="互动数据" :span="2"
            >浏览 {{ post.view_count }} · 点赞 {{ post.like_count }} · 评论
            {{ post.comment_count }} · 收藏
            {{ post.favorite_count }}</el-descriptions-item
          >
          <el-descriptions-item label="管理标记" :span="2"
            >{{ post.is_pinned ? '置顶' : '未置顶' }} ·
            {{ post.is_featured ? '精华' : '非精华' }} ·
            {{ post.is_locked ? '已锁定' : '未锁定' }}</el-descriptions-item
          >
          <el-descriptions-item label="标签" :span="2">{{
            post.tags?.join('、') || '—'
          }}</el-descriptions-item>
        </el-descriptions>
        <h3 class="detail-section-title">正文</h3>
        <AdminRichContent class="content-reading" :content="post.content" />
      </template>
    </div>
    <template #footer
      ><el-button @click="$emit('update:modelValue', false)"
        >关闭</el-button
      ></template
    >
  </el-dialog>
</template>
<script setup>
import { ref, watch } from 'vue'
import adminApi from '@/api/admin'
import { formatDate } from '@/utils/management'
import AdminRichContent from '@/components/AdminRichContent.vue'
const props = defineProps({ modelValue: Boolean, postId: [Number, String] })
defineEmits(['update:modelValue'])
const post = ref(null),
  loading = ref(false),
  error = ref(false)
const statusNames = {
  published: '已发布',
  hidden: '已隐藏',
  draft: '草稿',
  deleted: '已删除',
}
let version = 0
async function load() {
  const current = ++version
  loading.value = true
  error.value = false
  post.value = null
  try {
    const data = await adminApi.getPostDetail(props.postId)
    if (current === version) post.value = data
  } catch {
    if (current === version) error.value = true
  } finally {
    if (current === version) loading.value = false
  }
}
watch(
  () => [props.modelValue, props.postId],
  ([open]) => {
    if (open && props.postId) load()
    else version++
  },
)
</script>
