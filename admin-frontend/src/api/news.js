import request from './request'

export default {
  getList(params) {
    return request.get('/admin/news/', { params })
  },
  getDetail(id) {
    return request.get(`/admin/news/${id}/`)
  },
  create(data) {
    return request.post('/admin/news/', data)
  },
  update(id, data) {
    return request.put(`/admin/news/${id}/`, data)
  },
  partialUpdate(id, data) {
    return request.patch(`/admin/news/${id}/`, data)
  },
  withdraw(id, revision) {
    return request.delete(`/admin/news/${id}/`, { data: { revision } })
  }
}
