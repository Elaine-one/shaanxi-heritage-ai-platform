<template>
  <el-button :loading="loading" @click="open">首页推荐</el-button>
  <el-dialog v-model="visible" title="首页推荐" width="min(640px, 94vw)" append-to-body
             :close-on-click-modal="false" :close-on-press-escape="!saving" :show-close="!saving">
    <p>从已发布且有封面的项目中选择。未指定的位置会自动补齐，优先展示不同类别。</p>
    <p v-if="current.length" class="current">当前首页　{{ current.join('、') }}</p>
    <div v-for="(id, index) in slots" :key="index" class="feature-row">
      <img v-if="byId.get(id)" :src="safeMediaUrl(byId.get(id).main_image_url)" :alt="byId.get(id).name" />
      <span v-else class="automatic">自动</span>
      <div class="selection">
        <strong>位置 {{ index + 1 }}</strong>
        <el-select v-model="slots[index]" filterable clearable placeholder="自动选择" :value-on-clear="null"
                   :aria-label="'位置 ' + (index + 1)" :disabled="saving">
          <el-option v-for="item in options" :key="item.id" :value="item.id"
                     :label="item.name" :disabled="slots.includes(item.id) && item.id !== id" />
        </el-select>
        <small v-if="byId.has(id)">{{ [byId.get(id).category, byId.get(id).region].filter(Boolean).join(' · ') }}</small>
      </div>
      <el-button-group>
        <el-button :disabled="saving || !index" @click="swap(index, -1)">上移</el-button>
        <el-button :disabled="saving || index === slots.length - 1" @click="swap(index, 1)">下移</el-button>
      </el-button-group>
    </div>
    <template #footer>
      <div class="actions">
        <el-button link type="primary" :disabled="saving" @click="slots.fill(null)">全部恢复自动</el-button>
        <el-button :disabled="saving" @click="visible = false">取消</el-button>
        <el-button type="primary" :loading="saving" :disabled="!changed" @click="save">保存推荐</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import heritageApi from '@/api/heritage'
import { safeMediaUrl } from '@/utils/management'

const visible = ref(false)
const loading = ref(false)
const saving = ref(false)
const options = ref([])
const current = ref([])
const slots = ref([])
const previous = ref([])
const byId = computed(() => new Map(options.value.map(item => [item.id, item])))
const changed = computed(() => slots.value.some((id, i) => id !== previous.value[i]))

async function open() {
  loading.value = true
  try {
    const data = await heritageApi.getHomepage()
    options.value = data.options
    current.value = data.current.map(id => byId.value.get(id)?.name).filter(Boolean)
    previous.value = data.slots
    slots.value = data.slots.map(id => byId.value.has(id) ? id : null)
    visible.value = true
  } catch {
    // 请求错误由统一拦截器展示。
  } finally {
    loading.value = false
  }
}
function swap(i, offset) {
  const j = i + offset
  const list = slots.value
  const moved = list[i]
  list[i] = list[j]
  list[j] = moved
}
async function save() {
  if (saving.value || !changed.value) return
  saving.value = true
  try {
    await heritageApi.saveHomepage(slots.value, previous.value)
    visible.value = false
    ElMessage.success('首页推荐已更新')
  } catch (error) {
    if (error.response?.status === 409) visible.value = false
  } finally {
    saving.value = false
  }
}
</script>

<style scoped>
p { margin: 0 0 12px; line-height: 1.6; }
.current { color: #64748b; font-size: 13px; }
.feature-row { display: flex; align-items: center; gap: 16px; padding: 16px 0; border-top: 1px solid #e4e8ee; }
.feature-row img, .automatic { width: 88px; height: 72px; border-radius: 6px; object-fit: cover; }
.automatic { display: grid; place-items: center; background: #f3f5f8; color: #58697c; }
.selection { flex: 1; min-width: 0; display: grid; gap: 6px; }
small { color: #64748b; }
.actions { display: flex; align-items: center; }
.actions > :first-child { margin-right: auto; }
@media (max-width: 560px) {
  .feature-row { flex-wrap: wrap; gap: 8px; }
  .feature-row :deep(.el-button-group) { width: 100%; text-align: right; }
}
</style>
