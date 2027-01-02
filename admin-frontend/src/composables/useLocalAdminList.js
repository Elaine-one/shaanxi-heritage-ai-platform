import { computed, ref } from 'vue'

// These three configuration endpoints return full arrays; filter and page locally.
export function useLocalAdminList(fetchRows, fields) {
  const rows = ref([]), searchText = ref(''), activeFilter = ref('')
  const loading = ref(false), loadError = ref(false), page = ref(1), pageSize = ref(10)
  let version = 0
  const filtered = computed(() => rows.value.filter(row =>
    (activeFilter.value === '' || row.is_active === activeFilter.value) &&
    fields.map(key => row[key] || '').join(' ').toLowerCase().includes(searchText.value.trim().toLowerCase())
  ))
  const tableData = computed(() => filtered.value.slice((page.value - 1) * pageSize.value, page.value * pageSize.value))
  async function loadData() {
    const current = ++version
    loading.value = true; loadError.value = false
    try {
      const data = await fetchRows()
      if (version === current) {
        rows.value = Array.isArray(data) ? data : data.results || []
        page.value = Math.min(page.value, Math.max(1, Math.ceil(filtered.value.length / pageSize.value)))
      }
    } catch { if (version === current) { rows.value = []; loadError.value = true } }
    finally { if (version === current) loading.value = false }
  }
  function resetFilters() { searchText.value = ''; activeFilter.value = ''; page.value = 1 }
  return { tableData, filtered, searchText, activeFilter, loading, loadError, page, pageSize, loadData, resetFilters }
}
