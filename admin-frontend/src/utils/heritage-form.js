// 根对象与关联记录都只提交白名单内发生变化的字段。保留缺省值和显式清空的区别。
export function changedFields(form, original, fields) {
  const result = {}
  for (const key of fields) {
    const value = form[key]
    if (value === undefined) continue
    if (!original || JSON.stringify(value) !== JSON.stringify(original[key])) {
      result[key] = Array.isArray(value) ? JSON.parse(JSON.stringify(value)) : value
    }
  }
  return result
}

export function contentPayload(form, original, fields) {
  const result = changedFields(form, original, fields)
  if (original) {
    if (!Number.isInteger(original.revision)) throw new Error('缺少资料版本，请重新加载')
    result.revision = original.revision
  }
  return result
}

const editable = [
  'name', 'canonical_name', 'aliases', 'category', 'description', 'sections',
  'is_active', 'distribution_ids', 'introduction_sources',
]
const related = {
  recognitions: [
    'name', 'level', 'year', 'batch', 'number', 'category', 'entry_type',
    'applicants', 'protection_units_at_source',
  ],
  people: ['relation_type'],
  organizations: ['role', 'description'],
  places: ['kind', 'address', 'visit_status'],
  images: ['title', 'description'],
}

export function heritagePayload(form, original) {
  const payload = contentPayload(form, original, editable)
  const additions = Object.entries(form.additions || {}).filter(([, rows]) => rows.length)
  if (additions.length) payload.additions = JSON.parse(JSON.stringify(Object.fromEntries(additions)))
  if (!original) return payload
  Object.assign(payload, changedFields(form, original, ['main_image_url', 'gallery_image_urls']))
  for (const [key, fields] of Object.entries(related)) {
    // 同一主体可在本项目承担多个角色。按关系定位，同时核对主体，避免错改另一条职责。
    const hasRelations = key === 'people' || key === 'organizations'
    const identity = row => hasRelations && row.relation_id != null ? row.relation_id : row.id
    const rows = original[key] || []
    const before = new Map(rows.map(row => [identity(row), row]))
    if (before.size !== rows.length) throw new Error('关联记录无法唯一确定，请重新加载')
    const updates = []
    for (const row of form[key] || []) {
      const previous = before.get(identity(row))
      if (!previous || previous.id !== row.id || (hasRelations && previous.relation_id !== row.relation_id))
        throw new Error('关联记录已变更，请重新加载')
      const changes = changedFields(row, previous, fields)
      if (!Object.keys(changes).length) continue
      if (hasRelations && previous.relation_id != null) changes.relation_id = previous.relation_id
      updates.push({ id: row.id, ...changes })
    }
    if (updates.length) payload[key] = updates
  }
  return payload
}

export function selectCover(form, index) {
  const gallery = form.gallery_image_urls
  if (index < 0 || index >= gallery.length) return
  const [url] = gallery.splice(index, 1)
  if (form.main_image_url) gallery.splice(index, 0, form.main_image_url)
  form.main_image_url = url
}

export function removeImage(form, index) {
  if (index < 0 || index > form.gallery_image_urls.length) return
  const removed = index ? form.gallery_image_urls.splice(index - 1, 1)[0] : form.main_image_url
  if (!index) form.main_image_url = form.gallery_image_urls.shift() || ''
  // 移除后端关联时不能再向同一条记录提交图注编辑。
  form.images = form.images.filter(image => image.url !== removed)
}
