<template>
  <div class="sidebar-container">
    <RouterLink class="workspace-brand" to="/" aria-label="陕西非遗管理后台" @click="$emit('navigate')">
      <el-icon v-if="appStore.sidebarCollapsed" class="brand-compact" aria-hidden="true"><Collection /></el-icon>
      <span v-if="!appStore.sidebarCollapsed" class="brand-copy"><strong>陕西非遗</strong><small>管理控制台</small></span>
    </RouterLink>
    <el-scrollbar class="menu-scrollbar">
      <el-menu :default-active="location.activeMenu" :collapse="appStore.sidebarCollapsed" :collapse-transition="false" router @select="$emit('navigate')">
        <template v-for="group in menuGroups" :key="group.label">
          <li v-if="group.label && !appStore.sidebarCollapsed" class="navigation-label" role="presentation">{{ group.label }}</li>
          <template v-for="item in group.items" :key="item.path">
            <el-sub-menu v-if="item.children" :index="item.path">
              <template #title><el-icon><component :is="item.icon" /></el-icon><span>{{ item.title }}</span></template>
              <el-menu-item v-for="child in item.children" :key="child.path" :index="child.path">
                <span>{{ child.title }}</span>
              </el-menu-item>
            </el-sub-menu>
            <el-menu-item v-else :index="item.path">
              <el-icon><component :is="item.icon" /></el-icon><span>{{ item.title }}</span>
            </el-menu-item>
          </template>
        </template>
      </el-menu>
    </el-scrollbar>
    <div v-if="!appStore.sidebarCollapsed" class="sidebar-footer">陕西非物质文化遗产</div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useAppStore } from '@/stores/app'
import { menuGroups, adminLocation } from '@/utils/navigation'

defineEmits(['navigate'])
const route = useRoute()
const appStore = useAppStore()
const location = computed(() => adminLocation(route.path, route.meta?.title))
</script>

<style scoped>
.sidebar-container { height: 100%; display: flex; flex-direction: column; }
.workspace-brand { height:76px; flex-shrink:0; padding:0 26px; display:flex; align-items:center; text-decoration:none; color:#f8fafc; white-space:nowrap; border-bottom:1px solid #313b49; }
.brand-copy { display:flex; flex-direction:column; gap:7px; padding-left:12px; border-left:3px solid #b95a50; }
.brand-copy strong { font-size:18px; line-height:22px; letter-spacing:1px; font-weight:600; }
.brand-copy small { font-size:11px; line-height:15px; color:#9aa9bb; letter-spacing:1px; }
.brand-compact { font-size:24px; color:#cad4df; }
.workspace-brand:has(.brand-compact) { justify-content:center; padding:0; }
.menu-scrollbar { flex: 1; min-height: 0; }
.el-menu { --el-menu-bg-color: transparent; --el-menu-text-color: #b6c0ce; --el-menu-active-color: #fff; --el-menu-hover-bg-color: #2b3644; --el-menu-item-height: 46px; --el-menu-sub-item-height: 40px; border: 0; padding: 16px 10px; }
.navigation-label { padding: 18px 14px 9px; color: #8190a3; font-size: 11px; line-height: 16px; list-style: none; }
:deep(.el-menu-item), :deep(.el-sub-menu__title) { height: 46px; margin-bottom: 4px; padding-inline: 16px !important; border-radius: 4px; font-size: 14px; }
:deep(.el-menu-item .el-icon), :deep(.el-sub-menu__title .el-icon) { margin-right: 12px; font-size: 19px; color: #93a2b5; }
:deep(.el-menu-item.is-active) { background: #354356; color: #fff; font-weight: 500; box-shadow: inset 3px 0 #bb5c51; }
:deep(.el-menu-item.is-active .el-icon) { color: #e1a196; }
:deep(.el-sub-menu .el-menu-item) { min-width: 0; height: 40px; padding-left: 47px !important; font-size: 13px; }
:deep(.el-menu--collapse) { width: 72px; padding: 16px 10px; }
:deep(.el-menu--collapse .el-menu-item), :deep(.el-menu--collapse .el-sub-menu__title) { padding-inline:14px !important; }
:deep(.el-menu--collapse .el-icon) { margin-right:0; }
.sidebar-footer { margin: 0 24px; padding: 18px 0 20px; border-top: 1px solid #313b49; color: #8190a3; font-size: 11px; white-space: nowrap; }
</style>
