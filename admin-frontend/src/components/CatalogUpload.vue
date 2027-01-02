<template>
  <div class="upload-bar">
    <span v-if="!item.id">先保存草稿，再上传{{ label }}。</span>
    <template v-else-if="dirty">
      <span>上传前请先保存当前修改。</span>
      <el-button link type="primary" :disabled="disabled" @click="emit('save')">保存并继续编辑</el-button>
    </template>
    <template v-else>
      <slot :open="open" />
      <span>{{ hint }}，单个文件不超过 8 MiB</span>
    </template>
  </div>
  <el-dialog v-model="visible" :title="heading" width="min(520px, 92vw)" append-to-body destroy-on-close
             :close-on-click-modal="false" :show-close="!uploading" :close-on-press-escape="!uploading"
             @closed="resetFile">
    <div class="upload-fields">
      <label>
        <span>{{ hint }} · 最大 8 MiB</span>
        <input type="file" :accept="fileTypes(resource)" :disabled="uploading" @change="chooseFile" />
      </label>
      <img v-if="preview" :src="preview" alt="待上传图片预览" />
      <label v-if="resource !== 'news'">
        <span>{{ label }}标题 *</span>
        <el-input v-model="fields.title" :disabled="uploading" :placeholder="label + '标题'" />
      </label>
      <label v-if="resource === 'items'">
        <span>图片说明</span><el-input v-model="fields.description" type="textarea" :rows="2" :disabled="uploading" />
      </label>
      <label v-if="resource !== 'policies'">
        <span>作者署名</span><el-input v-model="fields.creator" :disabled="uploading" />
      </label>
      <label><span>来源链接</span><el-input v-model="fields.source_url" placeholder="https://" maxlength="1000" :disabled="uploading" /></label>
      <span>{{ item.is_active ? '上传成功后，新文件将立即公开展示。' : '文件上传后会直接保存到当前草稿。' }}</span>
    </div>
    <template #footer>
      <el-button :disabled="uploading" @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="uploading" :disabled="!file" @click="submit">确认上传</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { ElMessage } from 'element-plus'
import request from '@/api/request'
import { checkFile, fileTypes, uploadPayload } from '@/utils/catalog-upload'

const props = defineProps({
  item: { type: Object, required: true },
  resource: { type: String, required: true, validator: value => ['items', 'policies', 'news'].includes(value) },
  dirty: Boolean,
  disabled: Boolean,
})
const emit = defineEmits(['uploaded', 'save'])
const visible = ref(false)
const uploading = ref(false)
const file = shallowRef(null)
const preview = ref('')
const fields = ref({})
const heading = ref('')
const label = computed(() => ({ items: '图片', policies: '附件', news: '封面' })[props.resource])
const hint = computed(() => props.resource === 'policies' ? 'PDF、DOCX、XLSX' : 'JPEG、PNG')

function open(title, options = {}) {
  if (!props.item.id || props.disabled || props.dirty || uploading.value) return
  heading.value = title
  fields.value = { title: '', ...options }
  visible.value = true
}
defineExpose({ open })

function resetFile() {
  if (preview.value) URL.revokeObjectURL(preview.value)
  preview.value = ''
  file.value = null
}
onBeforeUnmount(resetFile)

function chooseFile(event) {
  resetFile()
  const selected = event.target.files?.[0]
  if (!selected) return
  try {
    checkFile(props.resource, selected)
    file.value = selected
    if (props.resource !== 'policies') preview.value = URL.createObjectURL(selected)
  } catch (error) {
    event.target.value = ''
    ElMessage.warning(error.message)
  }
}

async function submit() {
  if (uploading.value || props.disabled || props.dirty) return
  uploading.value = true
  try {
    const { id, revision } = props.item
    const data = uploadPayload(props.resource, revision, file.value, fields.value)
    const result = await request.postForm('/admin/' + props.resource + '/' + id + '/upload/', data, { timeout: 120000 })
    if (result.id !== id || !Number.isInteger(result.revision) || result.revision <= revision)
      throw new Error('上传结果无法确认，请刷新核对后再操作')
    visible.value = false
    emit('uploaded', result)
    ElMessage.success('上传已保存')
  } catch (error) {
    if (!error.response) ElMessage.error(error.isAxiosError ? '上传中断，请刷新核对后再操作' : error.message)
  } finally {
    uploading.value = false
  }
}
</script>

<style scoped>
.upload-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; font-size: 13px; color: #65758c; }
.upload-fields, label { display: grid; gap: 12px; min-width: 0; }
label { gap: 6px; }
.upload-fields input { width: 100%; }
.upload-fields img { width: 100%; max-height: 180px; object-fit: contain; background: #f5f7fa; }
</style>
