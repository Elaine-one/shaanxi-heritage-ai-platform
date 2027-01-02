<template>
  <div v-if="content" class="admin-rich-content" v-html="safeHtml"></div>
  <p v-else class="admin-rich-content is-empty">{{ emptyText }}</p>
</template>
<script setup>
import { computed } from 'vue'
import { renderRichContent } from '@/utils/rich-content'
const props = defineProps({
  content: String,
  emptyText: { type: String, default: '暂无正文' },
})
const safeHtml = computed(() => renderRichContent(props.content))
</script>
<style scoped>
.admin-rich-content {
  color: inherit;
  font-size: inherit;
  line-height: 1.9;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}
.admin-rich-content :deep(p) {
  margin: 0 0 0.85em;
}
.admin-rich-content :deep(:last-child) {
  margin-bottom: 0;
}
.admin-rich-content :deep(img) {
  max-width: 100%;
  height: auto;
  display: block;
  margin: 14px 0;
}
.admin-rich-content :deep(a) {
  color: #376693;
  text-decoration: underline;
  text-underline-offset: 3px;
}
.admin-rich-content :deep(blockquote) {
  margin: 16px 0;
  padding: 8px 16px;
  border-left: 3px solid #d6dee8;
  color: #667085;
  background: #f7f9fc;
}
.admin-rich-content :deep(pre) {
  padding: 14px;
  overflow-x: auto;
  background: #f4f6f9;
  border-radius: 4px;
}
.admin-rich-content :deep(table) {
  display: block;
  overflow-x: auto;
  max-width: 100%;
  border-collapse: collapse;
}
.admin-rich-content :deep(th),
.admin-rich-content :deep(td) {
  border: 1px solid #dce2e9;
  padding: 8px 12px;
}
.is-empty {
  color: #939cab;
}
</style>
