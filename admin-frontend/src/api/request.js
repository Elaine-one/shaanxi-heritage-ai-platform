import axios from 'axios'
import { getCsrfToken, ensureCsrfToken } from '@/utils/csrf'
import { useAuthStore } from '@/stores/auth'
import router from '@/router'
import { ElMessage } from 'element-plus'
import { assertAdminJson } from '@/utils/admin-response'
import { extractErrorMessage } from '@/utils/error-message'

const request = axios.create({
  baseURL: '/api',
  timeout: 15000,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json'
  }
})

request.interceptors.request.use(async (config) => {
  // Earlier SPA fallbacks may have cached HTML under a newly added API URL.
  if (config.method === 'get' && config.url?.startsWith('/admin/')) {
    config.headers['Cache-Control'] = 'no-cache'
    config.headers.Pragma = 'no-cache'
  }
  if (['post', 'put', 'patch', 'delete'].includes(config.method)) {
    await ensureCsrfToken()
    const csrfToken = getCsrfToken()
    if (csrfToken) {
      config.headers['X-CSRFToken'] = csrfToken
    }
  }
  return config
})

request.interceptors.response.use(
  (response) => {
    if (response.config.url?.startsWith('/admin/')) {
      try { assertAdminJson(response) }
      catch (error) { ElMessage.error(error.message); return Promise.reject(error) }
    }
    return response.data
  },
  (error) => {
    const status = error.response?.status
    const message = extractErrorMessage(error.response?.data) || '请求失败'

    if (status === 401) {
      const authStore = useAuthStore()
      authStore.clearUser()
      router.push('/login')
    } else if (status === 403) {
      ElMessage.error('没有权限执行此操作')
    } else if (status === 404) {
      ElMessage.error('请求的资源不存在')
    } else if (status !== 401) {
      ElMessage.error(message)
    }

    return Promise.reject(error)
  }
)

export default request
