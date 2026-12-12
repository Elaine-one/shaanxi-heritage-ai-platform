import { ref } from 'vue'
import { assertPageResult } from '../utils/admin-response.js'

// One request owns the displayed rows; stale responses must not replace newer filters.
export function useAdminList(fetchRows, initialFilters = {}) {
  const filters = ref({ ...initialFilters })
  const pagination = ref({ page: 1, pageSize: 10, total: 0 })
  const tableData = ref([])
  const loading = ref(false)
  const loadError = ref(false)
  let requestId = 0

  async function loadData() {
    const current = ++requestId
    loading.value = true
    loadError.value = false
    const params = Object.fromEntries(Object.entries(filters.value).filter(([, v]) => v !== '' && v != null))
    try {
      const data = await fetchRows({ ...params, page: pagination.value.page, page_size: pagination.value.pageSize })
      if (current !== requestId) return
      assertPageResult(data)
      tableData.value = data.results || []
      pagination.value.total = data.count || 0
      // A deletion or concurrent update can remove the last page.
      const lastPage = Math.max(1, Math.ceil(pagination.value.total / pagination.value.pageSize))
      if (pagination.value.page > lastPage) {
        pagination.value.page = lastPage
        return loadData()
      }
    } catch {
      if (current === requestId) {
        tableData.value = []
        pagination.value.total = 0
        loadError.value = true
      }
    } finally {
      if (current === requestId) loading.value = false
    }
  }
  function search() { pagination.value.page = 1; return loadData() }
  function resetFilters() { filters.value = { ...initialFilters }; return search() }
  return { filters, pagination, tableData, loading, loadError, loadData, search, resetFilters }
}
