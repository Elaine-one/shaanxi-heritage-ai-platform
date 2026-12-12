<template>
  <div class="management-empty" :role="error ? 'alert' : 'status'">
    <el-icon
      ><Warning v-if="error" /><Search v-else-if="filtered" /><Document v-else
    /></el-icon>
    <strong>{{
      error ? '数据加载失败' : filtered ? '没有找到符合条件的记录' : '暂无记录'
    }}</strong>
    <p>
      {{
        error
          ? '暂时无法取得数据，请检查连接后重试。'
          : filtered
            ? '请调整查询条件，或重置后查看全部记录。'
            : '新增的数据将在这里显示。'
      }}
    </p>
    <el-button v-if="error" @click="$emit('retry')">重新加载</el-button>
    <el-button v-else-if="filtered" @click="$emit('reset')">重置查询</el-button>
  </div>
</template>
<script setup>
defineProps({ error: Boolean, filtered: Boolean })
defineEmits(['retry', 'reset'])
</script>
