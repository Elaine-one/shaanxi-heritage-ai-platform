import request from './request'

export default {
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
  delete(id) {
    return request.delete(`/admin/items/${id}/`)
  },
  getCategories() {
    return request.get('/items/categories/')
  },
  getLevels() {
    return request.get('/items/levels/')
  },
  getRegions() {
    return request.get('/items/regions/')
  }
}
