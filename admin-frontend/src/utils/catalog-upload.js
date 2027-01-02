const formats = {
  items: ['jpg', 'jpeg', 'png'],
  news: ['jpg', 'jpeg', 'png'],
  policies: ['pdf', 'docx', 'xlsx'],
}

export function fileTypes(resource) {
  return formats[resource].map(ext => '.' + ext).join(',')
}

export function checkFile(resource, file) {
  if (!file?.size) throw new Error('请选择非空文件')
  if (file.size > 8 * 1024 * 1024) throw new Error('文件不能超过 8 MiB')
  const suffix = /\.([^.]+)$/.exec(file.name)?.[1].toLowerCase()
  if (!formats[resource]?.includes(suffix)) throw new Error('请选择支持的文件类型')
}

export function uploadPayload(resource, revision, file, fields) {
  if (!Number.isInteger(revision)) throw new Error('缺少资料版本，请重新加载')
  checkFile(resource, file)
  const data = new FormData()
  data.append('revision', revision)
  data.append('file', file)
  if (fields.source_url?.trim() && !/^https?:\/\/\S+$/.test(fields.source_url.trim()))
    throw new Error('请填写完整的 HTTP 或 HTTPS 来源链接')
  if (fields.source_url?.trim()) data.append('source_url', fields.source_url.trim())
  if (resource !== 'policies' && fields.creator?.trim()) data.append('creator', fields.creator.trim())
  if (resource === 'news') return data

  const title = fields.title.trim()
  if (!title) throw new Error('请填写标题')
  data.append('title', title)
  if (fields.replace_id != null) {
    const valid = resource === 'policies'
      ? Number.isInteger(fields.replace_id) && fields.replace_id > 0
      : typeof fields.replace_id === 'string' && fields.replace_id.trim()
    if (!valid) throw new Error('替换目标无效，请重新加载')
    data.append('replace_id', fields.replace_id)
  }
  if (resource === 'items') {
    if (!['cover', 'gallery'].includes(fields.role)) throw new Error('请选择图片用途')
    data.append('role', fields.role)
    if (fields.description?.trim()) data.append('description', fields.description.trim())
  }
  return data
}
