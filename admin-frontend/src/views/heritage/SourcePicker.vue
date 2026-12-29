<template>
  <el-select-v2 v-model="selected" :options="options" multiple filterable clearable
                placeholder="按资料标题或发布单位搜索，可多选" no-match-text="未找到匹配的资料">
    <template #default="{ item }">
      <span class="source-label" :title="item.label">{{ item.label }}</span>
    </template>
  </el-select-v2>
</template>

<script setup>
defineProps({ options: { type: Array, required: true } })
const selected = defineModel({ type: Array, default: () => [] })
</script>

<style scoped>
.source-label { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
