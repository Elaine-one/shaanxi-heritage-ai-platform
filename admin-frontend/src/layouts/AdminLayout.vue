<template>
  <el-container class="admin-layout" :class="{ 'is-mobile': isMobile, 'sidebar-open': !appStore.sidebarCollapsed }" @keydown.esc="closeMobileNavigation">
    <button v-if="isMobile && !appStore.sidebarCollapsed" class="sidebar-backdrop" aria-label="关闭导航" @click="appStore.sidebarCollapsed = true"></button>
    <el-aside :width="appStore.sidebarCollapsed ? '72px' : '232px'" class="sidebar" aria-label="管理导航">
      <Sidebar @navigate="closeMobileNavigation" />
    </el-aside>
    <el-container class="workspace-shell">
      <el-header class="header"><Header /></el-header>
      <el-main class="main-content">
        <el-scrollbar>
          <div class="workspace-content"><router-view :key="$route.path" /></div>
        </el-scrollbar>
      </el-main>
    </el-container>
  </el-container>
</template>

<script setup>
import { ref, onMounted, onBeforeUnmount } from 'vue'
import Sidebar from './Sidebar.vue'
import Header from './Header.vue'
import { useAppStore } from '@/stores/app'

const appStore = useAppStore()
const mobileQuery = window.matchMedia('(max-width: 760px)')
const compactQuery = window.matchMedia('(max-width: 1100px)')
const isMobile = ref(mobileQuery.matches)
if (compactQuery.matches) appStore.sidebarCollapsed = true
function updateViewport() {
  isMobile.value = mobileQuery.matches
  if (compactQuery.matches) appStore.sidebarCollapsed = true
}
function closeMobileNavigation() {
  if (isMobile.value) appStore.sidebarCollapsed = true
}
onMounted(() => {
  mobileQuery.addEventListener('change', updateViewport)
  compactQuery.addEventListener('change', updateViewport)
})
onBeforeUnmount(() => {
  mobileQuery.removeEventListener('change', updateViewport)
  compactQuery.removeEventListener('change', updateViewport)
})
</script>

<style scoped>
.admin-layout { height: 100vh; height: 100dvh; overflow: hidden; }
.sidebar { flex-shrink: 0; overflow: hidden; background: var(--admin-sidebar); border-right: 1px solid var(--admin-line); transition: width 180ms ease; }
.workspace-shell { min-width: 0; min-height: 0; }
.header { display: flex; align-items: center; height: 56px; flex-shrink: 0; padding: 0 24px; background: var(--admin-surface); border-bottom: 1px solid var(--admin-line); }
.main-content { min-width: 0; padding: 0; overflow: hidden; background: var(--admin-canvas); }
.main-content > :deep(.el-scrollbar) { height: 100%; }
.workspace-content { width: 100%; margin: 0 auto; padding: 24px 24px 36px; }
.sidebar-backdrop { display: none; }
@media (max-width: 1100px) {
  .header { padding-inline: 22px; }
  .workspace-content { padding: 22px; }
}
@media (max-width: 760px) {
  .sidebar { position: fixed; inset: 0 auto 0 0; z-index: 2002; width: 232px !important; transform: translateX(-100%); visibility: hidden; transition: transform 180ms ease; }
  .sidebar-open .sidebar { transform: translateX(0); visibility: visible; }
  .sidebar-backdrop { display: block; position: fixed; inset: 0; z-index: 2001; border: 0; background: rgb(38 33 26 / 24%); }
  .header { height: 56px; padding-inline: 16px; }
  .workspace-content { padding: 18px 14px 28px; }
}
@media (prefers-reduced-motion: reduce) { .sidebar { transition: none; } }
</style>
