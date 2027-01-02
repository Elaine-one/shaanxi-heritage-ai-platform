import { ref, watch, getCurrentScope, onScopeDispose } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { assertPageResult } from '../utils/admin-response.js'
import {
  readManagementQuery,
  writeManagementQuery,
} from '../utils/management-query.js'

// The URL owns applied conditions. Draft controls never alter pagination or refresh requests.
export function useManagementList(fetchRows, spec, dependencies) {
  const route = dependencies?.route || useRoute()
  const router = dependencies?.router || useRouter()
  const draft = ref({}),
    applied = ref({})
  const pagination = ref({ page: 1, pageSize: 10, total: 0 })
  const rows = ref([]),
    loading = ref(false),
    error = ref(false)
  const metadata = ref({})
  let requestId = 0

  function snapshot() {
    return readManagementQuery(route.query, spec.fields)
  }
  async function refresh() {
    const current = ++requestId
    const state = snapshot()
    loading.value = true
    error.value = false
    try {
      const data = await fetchRows(state)
      if (current !== requestId) return
      assertPageResult(data)
      rows.value = data.results || []
      metadata.value = data.meta || {}
      pagination.value.total = data.count || 0
      const lastPage = Math.max(
        1,
        Math.ceil(pagination.value.total / state.size),
      )
      if (state.page > lastPage) await commit({ ...state, page: lastPage })
    } catch {
      if (current === requestId) {
        rows.value = []
        pagination.value.total = 0
        error.value = true
      }
    } finally {
      if (current === requestId) loading.value = false
    }
  }
  async function commit(state) {
    const query = writeManagementQuery(state)
    if (
      JSON.stringify(query) === JSON.stringify(writeManagementQuery(snapshot()))
    ) {
      draft.value = { ...state.filters }
      applied.value = { ...state.filters }
      return refresh()
    }
    return router.replace({ path: spec.path, query })
  }
  function submit() {
    return commit(
      readManagementQuery(
        { ...draft.value, size: pagination.value.pageSize },
        spec.fields,
      ),
    )
  }
  function reset() {
    return commit(
      readManagementQuery({ size: pagination.value.pageSize }, spec.fields),
    )
  }
  function changePage(page) {
    return commit({ ...snapshot(), page })
  }
  function changeSize(size) {
    return commit({ ...snapshot(), size, page: 1 })
  }
  watch(
    () => route.fullPath,
    () => {
      if (route.path !== spec.path) {
        ++requestId
        return
      }
      const state = snapshot()
      draft.value = { ...state.filters }
      applied.value = { ...state.filters }
      pagination.value.page = state.page
      pagination.value.pageSize = state.size
      refresh()
    },
    { immediate: true },
  )
  if (getCurrentScope())
    onScopeDispose(() => {
      ++requestId
    })
  return {
    draft,
    applied,
    pagination,
    rows,
    metadata,
    loading,
    error,
    refresh,
    submit,
    reset,
    changePage,
    changeSize,
  }
}
