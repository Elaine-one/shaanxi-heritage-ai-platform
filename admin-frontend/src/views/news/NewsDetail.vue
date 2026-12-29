<template>
  <div class="news-detail">
    <el-card>
      <template #header>
        <div class="card-header">
          <span>{{ isEdit ? '编辑资讯' : '新增资讯' }}</span>
          <el-button @click="$router.back()">返回</el-button>
        </div>
      </template>

      <el-alert v-if="loadError" title="内容加载失败，暂不能编辑" type="error" :closable="false"><el-button link @click="loadDetail">重新加载</el-button></el-alert>
      <el-form v-else ref="formRef" :model="form" :rules="rules" label-width="100px" v-loading="loading" :disabled="submitting" @submit.prevent>
        <h3 class="detail-section-title">基本信息</h3>
        <el-form-item label="标题" prop="title">
          <el-input v-model="form.title" />
        </el-form-item>
        <el-row :gutter="20">
          <el-col :span="8">
            <el-form-item label="作者" prop="author">
              <el-input v-model="form.author" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="来源" prop="source">
              <el-input v-model="form.source" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="来源链接" prop="source_url">
              <el-input v-model="form.source_url" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="原发布方">
          <el-input v-model="form.original_publisher" />
        </el-form-item>
        <el-form-item label="关联项目">
          <el-select v-model="form.project_ids" filterable multiple :loading="loadingProjects" :disabled="loadingProjects || projectsError" placeholder="选择已发布项目">
            <el-option v-for="item in projects" :key="item.id" :value="item.id"
                       :disabled="!item.is_active && !original?.project_ids.includes(item.id)"
                       :label="item.name + ' · ' + item.id + (item.is_active ? '' : '（未发布）')" />
          </el-select>
          <el-button link v-if="projectsError" @click="loadProjects">项目列表加载失败，重新加载</el-button>
          <p v-if="hasWithdrawnProject">未发布的项目不会公开展示。可保留或移除关联，移除并保存后须等项目发布才能重新关联。</p>
        </el-form-item>
        <h3 class="detail-section-title">正文内容</h3>
        <el-form-item label="摘要" prop="summary">
          <el-input v-model="form.summary" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="内容" prop="content">
          <el-input v-model="form.content" type="textarea" :rows="8" />
        </el-form-item>
        <el-form-item label="资讯封面">
          <div class="news-cover">
            <el-image v-if="safeMediaUrl(form.image_url) && !form.clear_cover" :src="safeMediaUrl(form.image_url)"
                      fit="contain" :preview-src-list="[safeMediaUrl(form.image_url)]" preview-teleported />
            <template v-if="form.image_url && !form.clear_cover">
              <span v-if="form.cover_credit?.creator">{{ form.cover_credit.creator }}</span>
              <el-link v-if="safeMediaUrl(form.cover_credit?.source_url)" :href="safeMediaUrl(form.cover_credit.source_url)"
                       target="_blank" rel="noopener noreferrer">图片来源</el-link>
            </template>
            <span v-if="form.clear_cover">保存后将移除封面。</span>
            <CatalogUpload resource="news" :item="form" :dirty="dirty" :disabled="submitting"
                           @uploaded="setDetail" @save="handleSubmit(true)">
              <template #default="{ open }">
                <el-button type="primary" plain @click="open(form.image_url ? '替换封面' : '上传封面')">
                  {{ form.image_url ? '替换封面' : '上传封面' }}
                </el-button>
              </template>
            </CatalogUpload>
            <el-button v-if="form.image_url" link :type="form.clear_cover ? 'primary' : 'danger'"
                       @click="form.clear_cover = !form.clear_cover">{{ form.clear_cover ? '撤销移除' : '移除封面' }}</el-button>
          </div>
        </el-form-item>
        <el-row :gutter="20">
          <el-col :span="8">
            <el-form-item label="发布日期" prop="publish_date">
              <el-date-picker v-model="form.publish_date" type="date" placeholder="选择日期" style="width: 100%" value-format="YYYY-MM-DD" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item v-if="isEdit" label="发布" prop="is_active">
              <el-switch v-model="form.is_active" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="精选" prop="is_featured">
              <el-switch v-model="form.is_featured" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="标签" prop="tags">
          <el-input v-model="form.tags" placeholder="多个标签用逗号分隔" />
        </el-form-item>

        <el-form-item>
          <el-button type="primary" @click="handleSubmit()" :loading="submitting">
            {{ isEdit ? '保存修改' : '保存草稿' }}
          </el-button>
          <el-button @click="$router.back()">取消</el-button>
        </el-form-item>
      </el-form>
    </el-card>
  </div>
</template>

<script setup>
import { ref, shallowRef, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { safeMediaUrl } from '@/utils/management'
import newsApi from '@/api/news'
import heritageApi from '@/api/heritage'
import { ElMessage } from 'element-plus'
import CatalogUpload from '@/components/CatalogUpload.vue'
import { contentPayload } from '@/utils/heritage-form'

const route = useRoute()
const router = useRouter()
const formRef = ref(null)
const loadError = ref(false)
const loading = ref(false)
const submitting = ref(false)
const isEdit = computed(() => !!route.params.id)

const form = ref({
  title: '', summary: '', content: '', author: '', source: '', source_url: '',
  original_publisher: '', project_ids: [], publish_date: '', is_active: false, is_featured: false, tags: ''
})

const editable = [...Object.keys(form.value), 'clear_cover']
const original = shallowRef(null)
const dirty = computed(() => form.value.revision != null && Object.keys(contentPayload(form.value, original.value, editable)).length > 1)

function setDetail(data) {
  if (!Number.isInteger(data.revision) || !Array.isArray(data.project_ids)) throw new Error('资讯资料不完整')
  form.value = { ...data, clear_cover: false }
  original.value = JSON.parse(JSON.stringify(form.value))
}

const rules = {
  title: [{ required: true, message: '请输入标题', trigger: 'blur' }],
  content: [{ required: true, message: '请输入内容', trigger: 'blur' }],
  publish_date: [{ required: true, message: '请选择发布日期', trigger: 'change' }]
}

const projects = ref([])
const projectsError = ref(false)
const loadingProjects = ref(false)
const hasWithdrawnProject = computed(() =>
  projects.value.some(item => !item.is_active && form.value.project_ids.includes(item.id)),
)

async function loadProjects() {
  projectsError.value = false
  loadingProjects.value = true
  try {
    const items = []
    let page = 1
    while (true) {
      const data = await heritageApi.getList({ page: page++, page_size: 50 })
      items.push(...data.results)
      if (!data.results.length || items.length >= data.count) break
    }
    projects.value = items
  } catch {
    projectsError.value = true
  } finally {
    loadingProjects.value = false
  }
}

async function loadDetail() {
  if (!isEdit.value) return
  loadError.value = false
  loading.value = true
  try {
    setDetail(await newsApi.getDetail(route.params.id))
  } catch {
    loadError.value = true
  } finally {
    loading.value = false
  }
}

async function handleSubmit(stay = false) {
  if (submitting.value || loading.value || loadError.value) return
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid || submitting.value) return
  submitting.value = true
  try {
    const payload = contentPayload(form.value, original.value, editable)
    if (isEdit.value) {
      if (Object.keys(payload).length === 1) return ElMessage.info('内容未变化')
      const data = await newsApi.partialUpdate(route.params.id, payload)
      ElMessage.success('保存成功')
      if (stay) setDetail(data)
      else router.push('/news')
    } else {
      const data = await newsApi.create(payload)
      ElMessage.success('草稿已保存')
      await router.replace('/news/' + data.id)
    }
  } catch (error) {
    if (!error.response && error.message) ElMessage.error(error.message)
  } finally {
    submitting.value = false
  }
}

onMounted(() => { loadDetail(); loadProjects() })
</script>

<style scoped>
.news-cover { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.news-cover .el-image { width: 160px; height: 100px; background: #f5f7fa; }
.card-header { display: flex; justify-content: space-between; align-items: center; }
</style>
