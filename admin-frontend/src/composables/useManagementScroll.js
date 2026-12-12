import { nextTick, watch } from 'vue'
import { useRoute, onBeforeRouteLeave } from 'vue-router'

const positions = new Map()
export function useManagementScroll(root, loading) {
  const route = useRoute()
  let restored = false
  const scroller = () => root.value?.closest('.el-scrollbar__wrap')
  watch(
    () => route.fullPath,
    () => {
      restored = false
    },
  )
  watch(loading, async (busy) => {
    if (busy || restored) return
    await nextTick()
    const target = scroller()
    if (target) {
      target.scrollTop = positions.get(route.fullPath) || 0
      restored = true
    }
  })
  onBeforeRouteLeave(() => {
    positions.set(route.fullPath, scroller()?.scrollTop || 0)
  })
}
