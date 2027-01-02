<template>
  <div ref="container" class="auto-size-textarea">
    <el-input
      ref="input"
      v-model="model"
      v-bind="$attrs"
      type="textarea"
      :autosize="{ minRows }"
      resize="none"
    />
  </div>
</template>
<script setup>
import { ref, nextTick, onMounted, onBeforeUnmount } from 'vue'
defineOptions({ inheritAttrs: false })
defineProps({ minRows: { type: Number, default: 6 } })
const model = defineModel({ type: String, default: '' })
const container = ref(null),
  input = ref(null)
let observer,
  previousWidth = -1
onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    const width = Math.round(entry.contentRect.width)
    if (width <= 0 || width === previousWidth) return
    previousWidth = width
    nextTick(() => input.value?.resizeTextarea())
  })
  observer.observe(container.value)
})
onBeforeUnmount(() => observer?.disconnect())
</script>
<style scoped>
.auto-size-textarea {
  width: 100%;
  min-width: 0;
}
</style>
