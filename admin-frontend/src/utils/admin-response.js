export function assertAdminJson(response) {
  if (response.status === 204) return
  const type = response.headers?.['content-type'] || ''
  if (
    !/\bapplication\/(?:[\w.-]+\+)?json\b/i.test(type) ||
    typeof response.data !== 'object' ||
    response.data === null
  ) {
    throw new Error('管理接口返回了非 JSON 数据，请刷新后重试')
  }
}

export function assertPageResult(data) {
  if (
    !data ||
    !Array.isArray(data.results) ||
    !Number.isInteger(data.count) ||
    data.count < 0
  ) {
    throw new Error('列表接口返回格式不正确')
  }
  return data
}
