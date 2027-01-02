<template>
  <div class="list-status" :class="{ 'is-error': error }" :role="error ? 'alert' : 'status'">
    <span v-if="error">数据加载失败，请重新加载。</span>
    <span v-else-if="loading">正在加载记录…</span>
    <span v-else>共 <strong>{{ total }}</strong> 条记录<span v-if="note" class="status-note">{{ note }}</span></span>
    <el-button link :loading="loading" @click="$emit('reload')"><el-icon><Refresh /></el-icon>{{ error ? '重新加载' : '刷新' }}</el-button>
  </div>
</template>
<script setup>
defineProps({ total: { type: Number, default: 0 }, loading: Boolean, error: Boolean, note: String })
defineEmits(['reload'])
</script>
