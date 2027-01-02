const first = (value) => (Array.isArray(value) ? value[0] : value)

export function readManagementQuery(query, fields) {
  const filters = {}
  for (const [key, choices] of Object.entries(fields)) {
    const value = String(first(query[key]) ?? '').trim()
    filters[key] = choices
      ? choices.includes(value)
        ? value
        : ''
      : value.slice(0, 150)
  }
  const page = Number(first(query.page))
  const size = Number(first(query.size))
  return {
    filters,
    page: Number.isInteger(page) && page > 0 ? Math.min(page, 100000) : 1,
    size: [10, 20, 50].includes(size) ? size : 10,
  }
}

export function writeManagementQuery(state) {
  return {
    ...Object.fromEntries(
      Object.entries(state.filters)
        .filter(([, value]) => value !== '')
        .map(([key, value]) => [key, String(value).trim()]),
    ),
    ...(state.page > 1 ? { page: String(state.page) } : {}),
    ...(state.size !== 10 ? { size: String(state.size) } : {}),
  }
}

export function filterReports(rows, filters) {
  const query = filters.q.toLowerCase()
  return rows.filter(
    (row) =>
      (!filters.status || row.status === filters.status) &&
      (!filters.reason || row.reason === filters.reason) &&
      (!query ||
        [
          row.reporter_name,
          row.post_title,
          row.comment_preview,
          row.description,
          String(row.id),
        ]
          .join(' ')
          .toLowerCase()
          .includes(query)),
  )
}
