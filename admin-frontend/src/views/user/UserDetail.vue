<template>
  <div class="management-page user-detail-page" v-loading="loading">
    <header class="management-heading">
      <div>
        <el-button class="back-link" link @click="backToList"
          ><el-icon><ArrowLeft /></el-icon>返回用户列表</el-button
        >
        <h1>用户详情</h1>
        <p>查阅账号资料与访问权限，管理登录状态</p>
      </div>
    </header>
    <ManagementEmpty v-if="loadError" error @retry="loadDetail" />
    <div v-else-if="user" class="user-detail-grid">
      <section class="management-panel">
        <div class="identity-summary">
          <span class="identity-icon"
            ><el-icon><UserFilled /></el-icon
          ></span>
          <div>
            <h2>{{ user.username }}</h2>
            <p>
              ID {{ user.id
              }}<span v-if="isSelf" class="current-account">当前账号</span>
            </p>
          </div>
          <el-tag :type="user.is_active ? 'success' : 'danger'">{{
            user.is_active ? '正常' : '已禁用'
          }}</el-tag>
        </div>
        <div class="management-toolbar"><h2>账号资料</h2></div>
        <dl class="fact-list user-facts">
          <div>
            <dt>用户名</dt>
            <dd>{{ user.username }}</dd>
          </div>
          <div>
            <dt>邮箱</dt>
            <dd>{{ user.email || '未设置' }}</dd>
          </div>
          <div>
            <dt>姓名</dt>
            <dd>
              {{ (user.last_name || '') + (user.first_name || '') || '未填写' }}
            </dd>
          </div>
          <div>
            <dt>账号角色</dt>
            <dd>{{ roleLabel }}</dd>
          </div>
          <div>
            <dt>注册时间</dt>
            <dd>{{ formatDate(user.date_joined) }}</dd>
          </div>
          <div>
            <dt>最后登录</dt>
            <dd>{{ formatDate(user.last_login) }}</dd>
          </div>
        </dl>
      </section>
      <aside class="management-panel account-management">
        <div class="management-toolbar"><h2>账号管理</h2></div>
        <div class="account-action">
          <strong>登录状态</strong>
          <p>
            {{
              user.is_active
                ? '账号可以正常登录平台。'
                : '账号已禁用，历史内容保留。'
            }}
          </p>
          <el-button
            :disabled="isSelf || !canManage || busy"
            :type="user.is_active ? 'danger' : 'success'"
            plain
            @click="toggleActive"
            >{{ user.is_active ? '禁用账号' : '启用账号' }}</el-button
          ><small v-if="isSelf">当前登录账号不可禁用</small
          ><small v-else-if="!canManage">需要超级管理员权限</small>
        </div>
        <div class="account-action">
          <strong>后台访问权限</strong>
          <p>
            {{ roleLabel
            }}{{
              user.is_staff ? '可访问管理后台。' : '，仅可使用平台用户功能。'
            }}
          </p>
          <el-button
            v-if="authStore.user?.is_superuser && !user.is_superuser && !isSelf"
            :disabled="busy"
            @click="toggleStaff"
            >{{ user.is_staff ? '取消管理员' : '设为管理员' }}</el-button
          ><small v-else>{{
            isSelf ? '当前登录账号' : '角色变更由超级管理员执行'
          }}</small>
        </div>
        <div class="account-action">
          <strong>登录密码</strong>
          <p>重置后原密码失效，请向账号使用者确认。</p>
          <el-button
            :disabled="!canManage || busy"
            @click="showResetDialog = true"
            >重置密码</el-button
          >
        </div>
      </aside>
    </div>
    <el-dialog
      v-model="showResetDialog"
      title="重置账号密码"
      width="520px"
      :close-on-click-modal="false"
      @closed="resetFormData.new_password = ''"
      ><p class="dialog-intro">正在为「{{ user?.username }}」设置新密码。</p>
      <el-form :model="resetFormData" label-position="top"
        ><el-form-item label="新密码" required
          ><el-input
            v-model="resetFormData.new_password"
            type="password"
            show-password
            autocomplete="new-password"
            placeholder="至少 6 位" /></el-form-item></el-form
      ><template #footer
        ><el-button :disabled="resetLoading" @click="showResetDialog = false"
          >取消</el-button
        ><el-button
          type="primary"
          :loading="resetLoading"
          @click="handleResetPassword"
          >确认重置</el-button
        ></template
      ></el-dialog
    >
  </div>
</template>
<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import adminApi from '@/api/admin'
import { formatDate } from '@/utils/management'
import { useAuthStore } from '@/stores/auth'
const route = useRoute(),
  router = useRouter(),
  authStore = useAuthStore()
function backToList() {
  router.push({ path: '/users', query: { ...route.query } })
}
const loading = ref(false),
  loadError = ref(false),
  user = ref(null),
  busy = ref(false)
const showResetDialog = ref(false),
  resetLoading = ref(false),
  resetFormData = ref({ new_password: '' })
const roleLabel = computed(() =>
  user.value?.is_superuser
    ? '超级管理员'
    : user.value?.is_staff
      ? '管理员'
      : '普通用户',
)
const isSelf = computed(() => user.value?.id === authStore.user?.id)
const canManage = computed(
  () => authStore.user?.is_superuser || !user.value?.is_staff || isSelf.value,
)
async function loadDetail() {
  loading.value = true
  loadError.value = false
  try {
    user.value = await adminApi.getUserDetail(route.params.id)
  } catch {
    user.value = null
    loadError.value = true
  } finally {
    loading.value = false
  }
}
async function changeAccount(data, message) {
  if (busy.value) return
  try {
    await ElMessageBox.confirm(
      `${message}「${user.value.username}」？`,
      '账号管理',
      {
        type: 'warning',
        confirmButtonText: '确认操作',
        cancelButtonText: '取消',
      },
    )
    busy.value = true
    await adminApi.updateUser(user.value.id, data)
    ElMessage.success('账号信息已更新')
    await loadDetail()
  } catch {
    /* cancellation or request error */
  } finally {
    busy.value = false
  }
}
function toggleActive() {
  return changeAccount(
    { is_active: !user.value.is_active },
    user.value.is_active ? '确认禁用账号' : '确认启用账号',
  )
}
function toggleStaff() {
  return changeAccount(
    { is_staff: !user.value.is_staff },
    user.value.is_staff ? '确认取消管理员权限' : '确认授予管理员权限',
  )
}
async function handleResetPassword() {
  if (resetLoading.value) return
  if (resetFormData.value.new_password.length < 6) {
    ElMessage.warning('密码长度不能少于 6 位')
    return
  }
  resetLoading.value = true
  try {
    await adminApi.resetPassword(user.value.id, resetFormData.value)
    ElMessage.success('密码已重置')
    showResetDialog.value = false
  } catch {
    /* request interceptor */
  } finally {
    resetLoading.value = false
  }
}
onMounted(loadDetail)
</script>
