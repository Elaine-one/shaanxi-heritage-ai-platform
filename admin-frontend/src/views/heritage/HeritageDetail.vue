<template>
  <div class="management-page heritage-editor">
    <header class="management-heading editor-heading">
      <div>
        <el-button link class="back-link" @click="backToList"
          ><el-icon><ArrowLeft /></el-icon>返回项目列表</el-button
        >
        <h1>{{ isEdit ? '编辑非遗项目' : '新增非遗项目' }}</h1>
        <p v-if="isEdit">{{ form.name }} · ID {{ route.params.id }}</p>
      </div>
      <div class="editor-actions">
        <el-button :disabled="submitting" @click="backToList">取消</el-button
        ><el-button
          type="primary"
          :loading="submitting"
          :disabled="loading || loadError"
          @click="handleSubmit"
          >{{ isEdit ? '保存修改' : '创建项目' }}</el-button
        >
      </div>
    </header>
    <ManagementEmpty v-if="loadError" error @retry="loadDetail" />
    <el-form
      v-else
      ref="formRef"
      :model="form"
      :rules="rules"
      label-position="top"
      v-loading="loading"
      class="heritage-form"
      @submit.prevent="handleSubmit"
    >
      <section class="management-panel">
        <div class="section-heading"><h2>基本信息</h2></div>
        <div class="section-body basics-grid">
          <el-form-item label="项目名称" prop="name"
            ><el-input v-model="form.name" maxlength="100"
          /></el-form-item>
          <el-form-item label="拼音名称" prop="pinyin_name"
            ><el-input v-model="form.pinyin_name" maxlength="200"
          /></el-form-item>
          <el-form-item label="类别" prop="category"
            ><el-input v-model="form.category" maxlength="50"
          /></el-form-item>
          <el-form-item label="级别" prop="level"
            ><el-input v-model="form.level" maxlength="50"
          /></el-form-item>
          <el-form-item label="地区" prop="region"
            ><el-input v-model="form.region" maxlength="50"
          /></el-form-item>
          <el-form-item label="批次" prop="batch"
            ><el-input v-model="form.batch" maxlength="50"
          /></el-form-item>
        </div>
      </section>
      <section
        v-for="section in textSections"
        :key="section.title"
        class="management-panel"
      >
        <div class="section-heading">
          <h2>{{ section.title }}</h2>
        </div>
        <div class="section-body text-grid">
          <el-form-item
            v-for="field in section.fields"
            :key="field.key"
            :label="field.label"
            :prop="field.key"
            ><AutoSizeTextarea v-model="form[field.key]" :min-rows="5"
          /></el-form-item>
        </div>
      </section>
      <section class="management-panel">
        <div class="section-heading"><h2>地理位置</h2></div>
        <div class="section-body coordinates-grid">
          <el-form-item label="纬度" prop="latitude"
            ><el-input-number
              v-model="form.latitude"
              :precision="6"
              :controls="false"
              :min="-90"
              :max="90" /></el-form-item
          ><el-form-item label="经度" prop="longitude"
            ><el-input-number
              v-model="form.longitude"
              :precision="6"
              :controls="false"
              :min="-180"
              :max="180"
          /></el-form-item>
        </div>
      </section>
      <section class="management-panel" aria-labelledby="images-title">
        <div class="section-heading">
          <h2 id="images-title">图片资源</h2>
          <span>主图和图库分别管理</span>
        </div>
        <div class="section-body image-fields">
          <el-form-item label="主图地址" prop="main_image_url"
            ><div class="main-image-row">
              <el-image
                v-if="safeMediaUrl(form.main_image_url)"
                :src="safeMediaUrl(form.main_image_url)"
                :preview-src-list="[safeMediaUrl(form.main_image_url)]"
                preview-teleported
                fit="contain"
                ><template #error
                  ><span class="image-unavailable">无法预览</span></template
                ></el-image
              ><el-input
                v-model="form.main_image_url"
                maxlength="500"
                placeholder="/media/… 或 https://…"
              /></div
          ></el-form-item>
          <el-form-item prop="gallery_image_urls" class="gallery-form-item"
            ><template #label
              ><span>图库图片</span
              ><span class="gallery-count"
                >{{ form.gallery_image_urls.length }} 张</span
              ></template
            >
            <el-table :data="galleryRows" class="gallery-table" border>
              <el-table-column label="顺序" width="68"
                ><template #default="{ $index }">{{
                  $index + 1
                }}</template></el-table-column
              >
              <el-table-column label="预览" width="86"
                ><template #default="{ row }"
                  ><el-image
                    v-if="safeMediaUrl(row.url)"
                    :src="safeMediaUrl(row.url)"
                    :preview-src-list="galleryPreviewUrls"
                    :initial-index="
                      galleryPreviewUrls.indexOf(safeMediaUrl(row.url))
                    "
                    preview-teleported
                    fit="contain"
                    lazy
                    ><template #error
                      ><span class="image-unavailable">无法预览</span></template
                    ></el-image
                  ><span v-else class="image-unavailable"
                    >未设置</span
                  ></template
                ></el-table-column
              >
              <el-table-column label="图片地址" min-width="300"
                ><template #default="{ $index }"
                  ><el-input
                    v-model="form.gallery_image_urls[$index]"
                    :aria-label="'图库图片 ' + ($index + 1) + ' 地址'"
                    maxlength="500" /></template
              ></el-table-column>
              <el-table-column label="操作" width="198"
                ><template #default="{ $index }"
                  ><div class="gallery-actions">
                    <el-button
                      link
                      :disabled="$index === 0"
                      :aria-label="'上移图片 ' + ($index + 1)"
                      @click="moveImage($index, -1)"
                      >上移</el-button
                    ><el-button
                      link
                      :disabled="$index === form.gallery_image_urls.length - 1"
                      :aria-label="'下移图片 ' + ($index + 1)"
                      @click="moveImage($index, 1)"
                      >下移</el-button
                    ><el-button
                      link
                      type="danger"
                      :aria-label="'移除图片 ' + ($index + 1)"
                      @click="form.gallery_image_urls.splice($index, 1)"
                      >移除</el-button
                    >
                  </div></template
                ></el-table-column
              >
              <template #empty>暂无图库图片</template>
            </el-table>
            <div class="gallery-add">
              <el-input
                v-model="newImage"
                aria-label="新增图库图片地址"
                placeholder="输入图片地址"
                @keydown.enter.prevent="addImage"
              /><el-button @click="addImage"
                ><el-icon><Plus /></el-icon>添加图片</el-button
              >
            </div>
            <p class="resource-note">
              修改图库顺序或移除图片后，点击“保存修改”生效；移除不会删除图片文件。
            </p>
          </el-form-item>
        </div>
      </section>
    </el-form>
  </div>
</template>
<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import heritageApi from '@/api/heritage'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import AutoSizeTextarea from '@/components/AutoSizeTextarea.vue'
import { safeMediaUrl } from '@/utils/management'
import { isHeritageImageUrl, heritagePayload } from '@/utils/heritage-form'
const route = useRoute(),
  router = useRouter(),
  formRef = ref(null)
const loadError = ref(false),
  loading = ref(false),
  submitting = ref(false),
  newImage = ref('')
const isEdit = computed(() => !!route.params.id)
const form = ref({
  name: '',
  pinyin_name: '',
  category: '',
  level: '',
  region: '',
  batch: '',
  description: '',
  history: '',
  features: '',
  value: '',
  status: '',
  protection_measures: '',
  inheritors: '',
  related_works: '',
  main_image_url: '',
  gallery_image_urls: [],
  latitude: null,
  longitude: null,
})
const textSections = [
  {
    title: '详细描述',
    fields: [
      { key: 'description', label: '描述' },
      { key: 'history', label: '历史渊源' },
      { key: 'features', label: '基本内容/特征' },
      { key: 'value', label: '重要价值' },
      { key: 'status', label: '存续状况' },
      { key: 'protection_measures', label: '保护措施' },
    ],
  },
  {
    title: '相关信息',
    fields: [
      { key: 'inheritors', label: '传承人' },
      { key: 'related_works', label: '相关制品' },
    ],
  },
]
const galleryRows = computed(() =>
  form.value.gallery_image_urls.map((url) => ({ url })),
)
const galleryPreviewUrls = computed(() =>
  form.value.gallery_image_urls.map(safeMediaUrl).filter(Boolean),
)
const rules = Object.fromEntries(
  [
    ['name', '请输入项目名称'],
    ['category', '请输入类别'],
    ['region', '请输入地区'],
    ['description', '请填写描述'],
  ].map(([key, message]) => [
    key,
    [{ required: true, whitespace: true, message, trigger: 'blur' }],
  ]),
)
rules.main_image_url = [
  {
    validator: (_, value, done) =>
      done(
        !value || isHeritageImageUrl(value)
          ? undefined
          : new Error('请输入有效的图片地址'),
      ),
    trigger: 'blur',
  },
]
rules.gallery_image_urls = [
  {
    validator: (_, value, done) =>
      done(
        Array.isArray(value) && value.every(isHeritageImageUrl)
          ? undefined
          : new Error('图库中存在无效地址，请检查后保存'),
      ),
    trigger: 'change',
  },
]
function backToList() {
  router.push({ path: '/heritage', query: { ...route.query } })
}
function addImage() {
  const url = newImage.value.trim()
  if (!isHeritageImageUrl(url)) {
    ElMessage.warning('请输入有效的本地图片路径或 HTTP/HTTPS 地址')
    return
  }
  form.value.gallery_image_urls.push(url)
  newImage.value = ''
}
function moveImage(index, direction) {
  const target = index + direction,
    images = form.value.gallery_image_urls
  if (target < 0 || target >= images.length) return
  ;[images[index], images[target]] = [images[target], images[index]]
}
async function loadDetail() {
  if (!isEdit.value) return
  loadError.value = false
  loading.value = true
  try {
    const data = await heritageApi.getDetail(route.params.id)
    if (!Array.isArray(data.gallery_image_urls))
      throw new Error('Invalid gallery')
    form.value = { ...form.value, ...data }
  } catch {
    loadError.value = true
  } finally {
    loading.value = false
  }
}
async function handleSubmit() {
  if (submitting.value || loading.value || loadError.value) return
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid || submitting.value) return
  submitting.value = true
  try {
    const payload = heritagePayload(form.value)
    if (isEdit.value) await heritageApi.partialUpdate(route.params.id, payload)
    else await heritageApi.create(payload)
    ElMessage.success(isEdit.value ? '修改已保存' : '项目已创建')
    backToList()
  } catch {
    /* keep fields intact on failure */
  } finally {
    submitting.value = false
  }
}
onMounted(loadDetail)
</script>
<style scoped>
.heritage-editor {
  max-width: 1380px;
  margin: 0 auto;
}
.editor-heading {
  position: sticky;
  top: -24px;
  z-index: 6;
  padding: 14px 0;
  margin-top: -14px;
  background: var(--admin-canvas);
}
.editor-actions {
  display: flex;
  gap: 12px;
  flex-shrink: 0;
}
.editor-actions .el-button + .el-button {
  margin-left: 0;
}
.heritage-form {
  display: flex;
  flex-direction: column;
  gap: 20px;
}
.section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 18px 24px;
  border-bottom: 1px solid #e4e8ee;
}
.section-heading h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: #29374b;
}
.section-heading > span {
  color: #8b96a6;
  font-size: 12px;
}
.section-body {
  padding: 24px;
}
.basics-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0 24px;
}
.text-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 24px;
}
.heritage-form :deep(.el-form-item) {
  margin-bottom: 22px;
  min-width: 0;
}
.heritage-form :deep(.el-form-item__label) {
  height: auto;
  padding: 0;
  margin-bottom: 9px;
  font-size: 13px;
  line-height: 20px;
}
.text-grid :deep(textarea) {
  padding: 12px 14px;
  font-size: 14px;
  line-height: 1.85;
}
.coordinates-grid {
  display: grid;
  grid-template-columns: 220px 220px;
  gap: 24px;
}
.coordinates-grid :deep(.el-input-number) {
  width: 100%;
}
.main-image-row {
  display: flex;
  align-items: center;
  gap: 16px;
  width: 100%;
}
.main-image-row > .el-input {
  flex: 1;
}
.main-image-row :deep(.el-image) {
  width: 72px;
  height: 56px;
  flex-shrink: 0;
  background: #f5f7fa;
  border: 1px solid #e4e8ee;
}
.gallery-form-item :deep(.el-form-item__content) {
  display: block;
}
.gallery-count {
  color: #98a1ae;
  font-size: 12px;
  margin-left: 12px;
}
.gallery-table {
  width: 100%;
  margin-top: 4px;
}
.gallery-table :deep(.el-image) {
  display: block;
  width: 56px;
  height: 44px;
  background: #f5f7fa;
}
.gallery-table :deep(.cell) {
  padding: 0 12px;
  white-space: nowrap;
}
.gallery-actions {
  display: flex;
  gap: 14px;
}
.gallery-actions .el-button + .el-button {
  margin: 0;
}
.image-unavailable {
  font-size: 11px;
  color: #98a1ae;
  display: grid;
  place-items: center;
  height: 100%;
}
.gallery-add {
  display: flex;
  gap: 12px;
  max-width: 800px;
  margin-top: 16px;
}
.resource-note {
  margin: 12px 0 0;
  color: #8b96a6;
  font-size: 12px;
  line-height: 1.8;
}
@media (max-width: 1100px) {
  .basics-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 900px) {
  .text-grid {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 760px) {
  .editor-heading {
    top: -18px;
    align-items: flex-start;
    flex-wrap: wrap;
  }
  .section-body {
    padding: 18px;
  }
  .basics-grid {
    grid-template-columns: 1fr;
  }
  .coordinates-grid {
    grid-template-columns: 1fr 1fr;
    gap: 14px;
  }
  .section-heading {
    padding: 16px 18px;
  }
  .gallery-add {
    flex-wrap: wrap;
  }
}
</style>
