<template>
  <div class="policy-detail">
    <el-card>
      <template #header>
        <div class="card-header">
          <span>{{ isEdit ? '编辑政策' : '新增政策' }}</span>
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
            <el-form-item label="政策编号" prop="policy_number">
              <el-input v-model="form.policy_number" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="发布机构" prop="issuing_authority">
              <el-input v-model="form.issuing_authority" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="政策类型" prop="policy_type">
              <el-select v-model="form.policy_type" style="width: 100%">
                <el-option v-for="(label, key) in policyTypes" :key="key" :label="label" :value="key" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="原文种类">
          <el-input v-model="form.kind_raw" maxlength="255" />
        </el-form-item>
        <el-row :gutter="20">
          <el-col :span="8" v-for="(label, field) in { adopted_on: '通过日期', approved_on: '批准日期', signed_on: '签署日期' }" :key="field">
            <el-form-item :label="label">
              <el-date-picker v-model="form[field]" type="date" placeholder="未载明" style="width: 100%" value-format="YYYY-MM-DD" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item v-if="form.approved_by" label="批准机关">{{ form.approved_by }}</el-form-item>
        <el-form-item v-if="form.legal_status_evidence?.status" label="效力依据">
          {{ form.legal_status_evidence.status }}
          <span v-if="form.legal_status_evidence.as_of">　截至 {{ form.legal_status_evidence.as_of }}</span>
        </el-form-item>
        <h3 class="detail-section-title">正文内容</h3>
        <el-form-item v-if="form.promulgation_text" label="公布说明">
          <p class="notice-text">{{ form.promulgation_text }}</p>
        </el-form-item>
        <el-form-item label="摘要" prop="summary">
          <el-input v-model="form.summary" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="内容" prop="content">
          <el-input v-model="form.content" type="textarea" :rows="18" />
        </el-form-item>
        <el-row :gutter="20">
          <el-col :span="8">
            <el-form-item label="发布日期" prop="publish_date">
              <el-date-picker v-model="form.publish_date" type="date" placeholder="选择日期" style="width: 100%" value-format="YYYY-MM-DD" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="生效日期" prop="effective_date">
              <el-date-picker v-model="form.effective_date" type="date" placeholder="选择日期" style="width: 100%" value-format="YYYY-MM-DD" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item v-if="isEdit" label="发布" prop="is_active">
              <el-switch v-model="form.is_active" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="来源链接" prop="source_url">
          <el-input v-model="form.source_url" />
        </el-form-item>
        <el-form-item label="政策附件">
          <div class="attachments">
            <div v-for="file in form.attachments" :key="file.id" class="file-row">
              <el-link v-if="safeMediaUrl(file.url)" :href="safeMediaUrl(file.url)" type="primary" download>{{ file.title }}</el-link>
              <span v-else>{{ file.title }}</span>
              <el-button link :disabled="dirty || !file.id" @click="upload.open('替换附件', { replace_id: file.id, title: file.title })">替换附件</el-button>
              <el-button v-if="form.remove_attachment_ids.includes(file.id)" link
                         @click="form.remove_attachment_ids.splice(form.remove_attachment_ids.indexOf(file.id), 1)">撤销移除</el-button>
              <el-button v-else link type="danger" :disabled="!file.id" @click="form.remove_attachment_ids.push(file.id)">移除附件</el-button>
            </div>
            <span v-if="form.remove_attachment_ids.length">保存后将移除 {{ form.remove_attachment_ids.length }} 个附件。</span>
            <CatalogUpload ref="upload" resource="policies" :item="form" :dirty="dirty" :disabled="submitting"
                           @uploaded="setDetail" @save="handleSubmit(true)">
              <template #default="{ open }">
                <el-button plain type="primary" @click="open('上传附件')">上传附件</el-button>
              </template>
            </CatalogUpload>
          </div>
        </el-form-item>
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
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import policyApi from '@/api/policy'
import { safeMediaUrl } from '@/utils/management'
import { ElMessage } from 'element-plus'
import CatalogUpload from '@/components/CatalogUpload.vue'
import { contentPayload } from '@/utils/heritage-form'

const route = useRoute()
const router = useRouter()
const upload = ref(null)
const formRef = ref(null)
const loadError = ref(false)
const loading = ref(false)
const submitting = ref(false)
const isEdit = computed(() => !!route.params.id)

const policyTypes = {
  law: '法律法规', regulation: '部门规章', notice: '通知公告',
  standard: '标准规范', guidance: '指导意见', plan: '规划计划', other: '其他'
}

const form = ref({
  title: '', summary: '', content: '', policy_number: '', issuing_authority: '',
  policy_type: 'other', publish_date: '', effective_date: null, source_url: '',
  kind_raw: '', signed_on: null, adopted_on: null, approved_on: null,
  tags: '', is_active: false, remove_attachment_ids: []
})

const editable = Object.keys(form.value).filter(key => isEdit.value || key !== 'remove_attachment_ids')
let original = null
const dirty = computed(() => form.value.revision != null && Object.keys(contentPayload(form.value, original, editable)).length > 1)

function setDetail(data) {
  if (!Number.isInteger(data.revision)) throw new Error('缺少资料版本')
  form.value = { ...data, remove_attachment_ids: [] }
  original = JSON.parse(JSON.stringify(form.value))
}

const rules = {
  title: [{ required: true, message: '请输入标题', trigger: 'blur' }],
  content: [{ required: true, message: '请输入内容', trigger: 'blur' }],
  issuing_authority: [{ required: true, message: '请输入发布机构', trigger: 'blur' }],
  publish_date: [{ required: true, message: '请选择发布日期', trigger: 'change' }]
}

async function loadDetail() {
  if (!isEdit.value) return
  loadError.value = false
  loading.value = true
  try {
    setDetail(await policyApi.getDetail(route.params.id))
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
    const payload = contentPayload(form.value, original, editable)
    if (isEdit.value) {
      if (Object.keys(payload).length === 1) return ElMessage.info('内容未变化')
      const data = await policyApi.partialUpdate(route.params.id, payload)
      ElMessage.success('保存成功')
      if (stay) setDetail(data)
      else router.push('/policy')
    } else {
      const data = await policyApi.create(payload)
      ElMessage.success('草稿已保存')
      await router.replace('/policy/' + data.id)
    }
  } catch (error) {
    if (!error.response && error.message) ElMessage.error(error.message)
  } finally {
    submitting.value = false
  }
}

onMounted(() => { loadDetail() })
</script>

<style scoped>
.attachments { display: grid; gap: 10px; }
.file-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.notice-text { white-space: pre-wrap; }
.card-header { display: flex; justify-content: space-between; align-items: center; }
</style>
