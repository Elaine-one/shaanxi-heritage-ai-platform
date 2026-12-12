export const heritageEditableFields = [
  'name',
  'pinyin_name',
  'category',
  'level',
  'region',
  'batch',
  'description',
  'history',
  'features',
  'value',
  'status',
  'protection_measures',
  'inheritors',
  'related_works',
  'latitude',
  'longitude',
  'main_image_url',
  'gallery_image_urls',
]
export function isHeritageImageUrl(value) {
  if (
    typeof value !== 'string' ||
    !value.trim() ||
    value.length > 500 ||
    /[\s\\]/.test(value)
  )
    return false
  if (value.startsWith('/') && !value.startsWith('//')) return true
  try {
    return ['http:', 'https:'].includes(new URL(value).protocol)
  } catch {
    return false
  }
}
export function heritagePayload(form) {
  return Object.fromEntries(
    heritageEditableFields.map((key) => [
      key,
      key === 'gallery_image_urls' ? [...form[key]] : form[key],
    ]),
  )
}
