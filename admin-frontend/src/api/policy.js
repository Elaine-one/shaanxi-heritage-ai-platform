import request from './request'

export default {
  getList(params) {
    return request.get('/admin/policies/', { params })
  },
  getDetail(id) {
    return request.get(`/admin/policies/${id}/`)
  },
  create(data) {
    return request.post('/admin/policies/', data)
  },
  update(id, data) {
    return request.put(`/admin/policies/${id}/`, data)
  },
  partialUpdate(id, data) {
    return request.patch(`/admin/policies/${id}/`, data)
  },
  withdraw(id, revision) {
    return request.delete(`/admin/policies/${id}/`, { data: { revision } })
  }
}
