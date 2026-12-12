<template>
  <div ref="pageRoot" class="management-page user-management">
    <header class="management-heading">
      <div>
        <h1>用户管理</h1>
        <p>查阅平台账号，管理登录状态与后台访问权限</p>
      </div>
    </header>
    <form
      class="management-query"
      aria-label="用户查询"
      @submit.prevent="submit"
    >
      <div class="query-field query-keyword">
        <label for="user-keyword">账号关键词</label
        ><el-input
          id="user-keyword"
          v-model="draft.q"
          placeholder="输入用户名或邮箱"
          clearable
          ><template #prefix
            ><el-icon><Search /></el-icon></template
        ></el-input>
      </div>
      <div class="query-field">
        <label for="user-status">账号状态</label
        ><el-select
          id="user-status"
          v-model="draft.status"
          placeholder="全部状态"
          clearable
          ><el-option label="正常" value="active" /><el-option
            label="已禁用"
            value="disabled"
        /></el-select>
      </div>
      <div class="query-field">
        <label for="user-role">账号角色</label
        ><el-select
          id="user-role"
          v-model="draft.role"
          placeholder="全部角色"
          clearable
          ><el-option label="管理员（含超管）" value="staff" /><el-option
            label="普通用户"
            value="member"
        /></el-select>
      </div>
      <div class="query-actions">
        <el-button type="primary" native-type="submit" :loading="loading"
          >查询</el-button
        ><el-button @click="reset">重置</el-button>
      </div>
    </form>
    <section class="management-panel" aria-labelledby="users-table-title">
      <div class="management-toolbar">
        <div class="toolbar-title">
          <h2 id="users-table-title">用户列表</h2>
          <span class="result-count">{{
            loading
              ? '正在加载…'
              : error
                ? '暂不可用'
                : pagination.total + ' 个账号'
          }}</span>
        </div>
        <div class="toolbar-actions">
          <el-button type="primary" @click="openCreate"
            ><el-icon><Plus /></el-icon>新增用户</el-button
          ><el-tooltip content="刷新当前查询结果"
            ><el-button
              class="icon-button"
              aria-label="刷新用户列表"
              :loading="loading"
              @click="refresh"
              ><el-icon><Refresh /></el-icon></el-button
          ></el-tooltip>
        </div>
      </div>
      <el-table
        :data="rows"
        v-loading="loading"
        row-key="id"
        class="management-table"
      >
        <el-table-column label="账号" min-width="240" show-overflow-tooltip
          ><template #default="{ row }"
            ><div class="account-cell">
              <RouterLink class="record-link" :to="detailLink(row)">{{
                row.username
              }}</RouterLink
              ><span class="secondary-line"
                >ID {{ row.id
                }}<span
                  v-if="row.id === authStore.user?.id"
                  class="current-account"
                  >当前账号</span
                ></span
              >
            </div></template
          ></el-table-column
        >
        <el-table-column label="邮箱" min-width="240" show-overflow-tooltip
          ><template #default="{ row }"
            ><span :class="{ 'text-muted': !row.email }">{{
              row.email || '未设置邮箱'
            }}</span></template
          ></el-table-column
        >
        <el-table-column label="账号角色" width="120"
          ><template #default="{ row }"
            ><span v-if="row.is_superuser" class="role-label">超级管理员</span
            ><span v-else>{{
              row.is_staff ? '管理员' : '普通用户'
            }}</span></template
          ></el-table-column
        >
        <el-table-column label="状态" width="100"
          ><template #default="{ row }"
            ><span class="status-text"
              ><i
                :class="[
                  'status-dot',
                  row.is_active ? 'is-success' : 'is-danger',
                ]"
              ></i
              >{{ row.is_active ? '正常' : '已禁用' }}</span
            ></template
          ></el-table-column
        >
        <el-table-column label="登录 / 注册时间" width="210"
          ><template #default="{ row }"
            ><div class="time-cell">
              <span><small>登录</small>{{ formatDate(row.last_login) }}</span
              ><span class="secondary-line"
                ><small>注册</small>{{ formatDate(row.date_joined) }}</span
              >
            </div></template
          ></el-table-column
        >
        <el-table-column label="操作" width="150" fixed="right"
          ><template #default="{ row }"
            ><div class="row-actions">
              <RouterLink class="record-link" :to="detailLink(row)"
                >详情</RouterLink
              ><el-tooltip
                v-if="
                  row.id === authStore.user?.id ||
                  (row.is_staff && !authStore.user?.is_superuser)
                "
                :content="
                  row.id === authStore.user?.id
                    ? '不能禁用当前登录账号'
                    : '需要超级管理员权限'
                "
                ><span class="disabled-action">{{
                  row.is_active ? '禁用' : '启用'
                }}</span></el-tooltip
              ><el-button
                v-else
                link
                :type="row.is_active ? 'danger' : 'success'"
                :loading="busyId === row.id"
                @click="toggleActive(row)"
                >{{ row.is_active ? '禁用' : '启用' }}</el-button
              >
            </div></template
          ></el-table-column
        >
        <template #empty
          ><ManagementEmpty
            :error="error"
            :filtered="filtered"
            @retry="refresh"
            @reset="reset"
        /></template>
      </el-table>
      <div v-if="!error && pagination.total" class="management-pagination">
        <span>第 {{ pagination.page }} 页</span
        ><el-pagination
          :current-page="pagination.page"
          :page-size="pagination.pageSize"
          :total="pagination.total"
          :page-sizes="[10, 20, 50]"
          layout="sizes, prev, pager, next, jumper"
          @current-change="changePage"
          @size-change="changeSize"
        />
      </div>
    </section>
    <el-dialog
      v-model="showCreateDialog"
      title="新增用户"
      width="560px"
      :close-on-click-modal="false"
      :before-close="closeCreate"
      @closed="resetCreateForm"
    >
      <p class="dialog-intro">创建可登录平台的账号，并配置后台访问权限。</p>
      <el-form
        ref="createRef"
        :model="createForm"
        :rules="createRules"
        label-position="top"
        @submit.prevent="handleCreate"
      >
        <el-form-item label="用户名" prop="username"
          ><el-input
            v-model="createForm.username"
            maxlength="150"
            autocomplete="off"
            placeholder="输入用户名"
        /></el-form-item>
        <el-form-item label="初始密码" prop="password"
          ><el-input
            v-model="createForm.password"
            type="password"
            show-password
            autocomplete="new-password"
            placeholder="至少 6 位"
        /></el-form-item>
        <el-form-item label="邮箱" prop="email"
          ><el-input
            v-model="createForm.email"
            placeholder="选填，用于账号联系"
        /></el-form-item>
        <el-form-item v-if="authStore.user?.is_superuser" label="后台访问权限"
          ><div class="permission-option">
            <el-switch v-model="createForm.is_staff" />
            <div>
              <strong>{{
                createForm.is_staff ? '允许进入管理后台' : '普通用户'
              }}</strong>
              <p>管理员可维护平台内容和社区信息。</p>
            </div>
          </div></el-form-item
        >
      </el-form>
      <template #footer
        ><el-button :disabled="createLoading" @click="showCreateDialog = false"
          >取消</el-button
        ><el-button
          type="primary"
          :loading="createLoading"
          @click="handleCreate"
          >创建账号</el-button
        ></template
      >
    </el-dialog>
  </div>
</template>
<script setup>
import { computed, ref, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import adminApi from '@/api/admin'
import { useAuthStore } from '@/stores/auth'
import { formatDate } from '@/utils/management'
import { useManagementList } from '@/composables/useManagementList'
import { useManagementScroll } from '@/composables/useManagementScroll'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
const route = useRoute(),
  authStore = useAuthStore(),
  pageRoot = ref(null)
const {
  draft,
  applied,
  pagination,
  rows,
  loading,
  error,
  refresh,
  submit,
  reset,
  changePage,
  changeSize,
} = useManagementList(
  (state) => {
    const params = {
      page: state.page,
      page_size: state.size,
      search: state.filters.q || undefined,
    }
    if (state.filters.status)
      params.is_active = state.filters.status === 'active'
    if (state.filters.role) params.is_staff = state.filters.role === 'staff'
    return adminApi.getUsers(params)
  },
  {
    path: '/users',
    fields: {
      q: null,
      status: ['active', 'disabled'],
      role: ['staff', 'member'],
    },
  },
)
useManagementScroll(pageRoot, loading)
const filtered = computed(() => Object.values(applied.value).some(Boolean))
const detailLink = (row) => ({
  path: `/users/${row.id}`,
  query: { ...route.query },
})
const busyId = ref(null),
  showCreateDialog = ref(false),
  createLoading = ref(false),
  createRef = ref(null)
const createForm = ref({
  username: '',
  password: '',
  email: '',
  is_staff: false,
})
const createRules = {
  username: [
    {
      required: true,
      whitespace: true,
      message: '请输入用户名',
      trigger: 'blur',
    },
  ],
  password: [
    { required: true, min: 6, message: '密码至少 6 位', trigger: 'blur' },
  ],
  email: [{ type: 'email', message: '请输入有效的邮箱地址', trigger: 'blur' }],
}
function resetCreateForm() {
  createForm.value = { username: '', password: '', email: '', is_staff: false }
  createRef.value?.clearValidate()
}
async function openCreate() {
  resetCreateForm()
  showCreateDialog.value = true
  await nextTick()
  createRef.value?.clearValidate()
}
function closeCreate(done) {
  if (!createLoading.value) done()
}
async function handleCreate() {
  if (
    createLoading.value ||
    !(await createRef.value.validate().catch(() => false))
  )
    return
  if (createLoading.value) return
  createLoading.value = true
  try {
    await adminApi.createUser({
      ...createForm.value,
      username: createForm.value.username.trim(),
    })
    ElMessage.success('账号已创建')
    showCreateDialog.value = false
    await refresh()
  } catch {
    /* request interceptor */
  } finally {
    createLoading.value = false
  }
}
async function toggleActive(row) {
  if (busyId.value) return
  try {
    await ElMessageBox.confirm(
      `确认${row.is_active ? '禁用' : '启用'}账号「${row.username}」？${row.is_active ? '禁用后将无法登录，历史内容保留。' : ''}`,
      '账号状态',
      {
        type: 'warning',
        confirmButtonText: '确认操作',
        cancelButtonText: '取消',
      },
    )
    busyId.value = row.id
    await adminApi.updateUser(row.id, { is_active: !row.is_active })
    ElMessage.success('账号状态已更新')
    await refresh()
  } catch {
    /* cancellation or request error */
  } finally {
    busyId.value = null
  }
}
</script>
