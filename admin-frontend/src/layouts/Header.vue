<template>
  <div class="header-container">
    <div class="header-left">
      <button class="collapse-btn" :aria-label="appStore.sidebarCollapsed ? '展开导航' : '收起导航'" :aria-expanded="!appStore.sidebarCollapsed" @click="appStore.toggleSidebar">
        <el-icon><Fold v-if="!appStore.sidebarCollapsed" /><Expand v-else /></el-icon>
      </button>
      <el-breadcrumb separator="/" aria-label="当前位置">
        <el-breadcrumb-item v-for="(item, index) in location.breadcrumbs" :key="index" :to="item.path && index < location.breadcrumbs.length - 1 ? breadcrumbTarget(item) : undefined">{{ item.title }}</el-breadcrumb-item>
      </el-breadcrumb>
    </div>
    <div class="header-right">
      <a class="platform-link" href="/" target="_blank" rel="noopener">展示平台<el-icon><TopRight /></el-icon></a>
      <span class="header-divider" aria-hidden="true"></span>
      <el-dropdown trigger="click" @command="handleCommand">
        <button class="user-info" aria-label="管理员账号菜单">
          <span class="user-avatar" aria-hidden="true">{{ (authStore.user?.username || '管').slice(0, 1).toUpperCase() }}</span>
          <span class="user-name">{{ authStore.user?.username || '管理员' }}</span>
          <el-icon class="user-chevron"><ArrowDown /></el-icon>
        </button>
        <template #dropdown><el-dropdown-menu class="account-dropdown">
          <el-dropdown-item disabled class="account-identity"><div><strong>{{ authStore.user?.username }}</strong><span>{{ accountRole }} · ID {{ authStore.user?.id }}</span><span>{{ authStore.user?.email || '未设置邮箱' }}</span></div></el-dropdown-item>
          <el-dropdown-item command="account" divided><el-icon><User /></el-icon>当前账号详情</el-dropdown-item>
          <el-dropdown-item command="logout"><el-icon><SwitchButton /></el-icon>退出登录</el-dropdown-item>
        </el-dropdown-menu></template>
      </el-dropdown>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { useAppStore } from '@/stores/app'
import { adminLocation } from '@/utils/navigation'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const appStore = useAppStore()
const location = computed(() => adminLocation(route.path, route.meta?.title))
function breadcrumbTarget(item) {
  const keepQuery = ['/users', '/forum/reports', '/heritage'].includes(item.path) && route.path.startsWith(`${item.path}/`)
  return { path: item.path, ...(keepQuery ? { query: { ...route.query } } : {}) }
}
const accountRole = computed(() => authStore.user?.is_superuser ? '超级管理员' : '管理员')
async function handleCommand(command) {
  if (command === 'account') router.push(`/users/${authStore.user.id}`)
  if (command === 'logout') {
    await authStore.logout()
    router.push('/login')
  }
}
</script>

<style scoped>
.header-container, .header-left, .header-right { display: flex; align-items: center; }
.header-container { width: 100%; justify-content: space-between; gap: 20px; }
.header-left { gap: 20px; min-width: 0; }
.collapse-btn { width: 30px; height: 32px; border: 0; background: transparent; color: #667085; display: grid; place-items: center; padding: 0; border-radius: 4px; cursor: pointer; font-size: 18px; flex-shrink: 0; }
.collapse-btn:hover { color: var(--el-color-primary); background: var(--admin-canvas); }
.header-left :deep(.el-breadcrumb) { font-size: 13px; line-height: 1.5; }
.header-left :deep(.el-breadcrumb__inner.is-link) { font-weight: 400; color: #697586; }
.header-left :deep(.el-breadcrumb__item:last-child .el-breadcrumb__inner) { color: #344054; font-weight: 500; }
.header-left :deep(.el-breadcrumb__separator) { color: #c2cad4; font-weight: 400; }
.header-right { gap: 20px; flex-shrink: 0; }
.platform-link { display: flex; align-items: center; gap: 5px; color: #697586; font-size: 12px; text-decoration: none; }
.platform-link:hover { color: var(--el-color-primary); }
.header-divider { width: 1px; height: 20px; background: var(--admin-line); }
.user-info { display: flex; align-items: center; gap: 9px; border: 0; padding: 0; background: transparent; color: #475467; cursor: pointer; font: inherit; font-size: 13px; }
.user-avatar { display: grid; place-items: center; width: 28px; height: 28px; border-radius: 50%; background: #e9eef4; color: #52647b; font-size: 12px; font-weight: 600; }
.user-name { max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.user-chevron { font-size: 10px; color: #98a2b3; }
@media (max-width: 760px) {
  .header-left { gap: 10px; }
  .platform-link, .header-divider, .user-name, .user-chevron { display: none; }
  .header-left :deep(.el-breadcrumb) { font-size: 11px; }
  .header-left :deep(.el-breadcrumb__separator) { margin-inline: 5px; }
}
</style>
