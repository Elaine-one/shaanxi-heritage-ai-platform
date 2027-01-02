import request from './request'

export default {
  getEditorChoices(project) {
    return request.get('/admin/items/editor-choices/', { params: { project } })
  },
  getHomepage() {
    return request.get('/admin/items/homepage/')
  },
  saveHomepage(slots, previous) {
    return request.put('/admin/items/homepage/', { slots, previous })
  },
  getList(params) {
    return request.get('/admin/items/', { params })
  },
  getDetail(id) {
    return request.get(`/admin/items/${id}/`)
  },
  create(data) {
    return request.post('/admin/items/', data)
  },
  update(id, data) {
    return request.put(`/admin/items/${id}/`, data)
  },
  partialUpdate(id, data) {
    return request.patch(`/admin/items/${id}/`, data)
  },
  withdraw(id, revision) {
    return request.delete(`/admin/items/${id}/`, { data: { revision } })
  },
  getCategories() {
    return request.get('/items/categories/', { params: { include_empty: 1 } })
  },
  getLevels() {
    return request.get('/items/levels/', { params: { include_empty: 1 } })
  },
  getRegions() {
    return request.get('/items/regions/')
  }
}
