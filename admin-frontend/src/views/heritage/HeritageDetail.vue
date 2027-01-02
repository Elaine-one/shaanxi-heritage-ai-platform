<template>
  <div class="management-page heritage-editor">
    <header class="management-heading editor-heading">
      <div>
        <el-button link class="back-link" @click="backToList">
          <el-icon><ArrowLeft /></el-icon>返回项目列表
        </el-button>
        <h1>{{ isEdit ? '编辑非遗项目' : '新增非遗项目' }}</h1>
        <p v-if="isEdit">{{ form.name }} · {{ form.is_active ? '已发布' : '草稿' }}</p>
        <p v-else>填写名称、类别和简介即可保存草稿，之后可继续补充资料和上传图片。</p>
      </div>
      <div class="editor-actions">
        <el-button :disabled="submitting" @click="backToList">取消</el-button>
        <el-button type="primary" :loading="submitting" :disabled="loading || loadError" @click="handleSubmit()">
          {{ isEdit ? '保存修改' : '保存草稿' }}
        </el-button>
      </div>
    </header>
    <ManagementEmpty v-if="loadError" error @retry="loadDetail" />
    <el-form v-else ref="formRef" :model="form" :rules="rules" label-position="top"
             v-loading="loading" :disabled="submitting" class="heritage-form" @submit.prevent>
      <section class="management-panel">
        <div class="section-heading">
          <h2>基本信息</h2>
          <el-switch v-if="isEdit" v-model="form.is_active" active-text="已发布" inactive-text="未发布" aria-label="项目发布状态" />
        </div>
        <div class="section-body">
          <div class="basics-grid">
            <el-form-item label="展示名称" prop="name"><el-input v-model="form.name" maxlength="200" /></el-form-item>
            <el-form-item label="项目原名"><el-input v-model="form.canonical_name" maxlength="200" /></el-form-item>
            <el-form-item label="平台类别" prop="category">
              <el-select v-model="form.category" filterable>
                <el-option v-for="name in categories" :key="name" :value="name" :label="name" />
              </el-select>
            </el-form-item>
          </div>
          <el-form-item label="别名">
            <el-input-tag v-model="form.aliases" placeholder="输入别名后按回车" />
          </el-form-item>
          <el-form-item label="项目简介" prop="description">
            <AutoSizeTextarea v-model="form.description" :min-rows="4" />
          </el-form-item>
          <el-form-item label="简介来源">
            <SourcePicker v-model="form.introduction_sources" :options="sources" />
          </el-form-item>
          <el-form-item :label="fixedAreas.size ? '补充流布地区' : '流布地区'">
            <p v-if="fixedAreas.size" class="hint">已有流布地区 · {{ fixedAreaNames }}</p>
            <el-select v-model="form.distribution_ids" multiple filterable placeholder="按市、区县或乡镇名称搜索，可选多地">
              <el-option v-for="area in choices.regions" :key="area.id" :value="area.id"
                         :disabled="fixedAreas.has(area.id)" :label="[area.parent_name, area.name].filter(Boolean).join(' · ')" />
            </el-select>
          </el-form-item>
          <div class="summary" v-if="isEdit">
            <span>最高国内级别　{{ form.level || '暂无' }}</span>
            <span>主要地区　{{ form.region || '暂无' }}</span>
          </div>
        </div>
      </section>

      <section class="management-panel">
        <div class="section-heading">
          <h2>项目正文 · {{ form.sections.length }} 节</h2>
          <el-button link type="primary" @click="form.sections.push({ title: '', text: '', sources: [] })">
            <el-icon><Plus /></el-icon>添加章节
          </el-button>
        </div>
        <div class="section-body">
          <p v-if="!form.sections.length" class="hint">按主题分节介绍项目，例如历史渊源、表演形式或工艺流程。</p>
          <div v-for="(section, index) in form.sections" :key="index" class="entry">
            <div class="section-tools">
              <el-input v-model="section.title" :aria-label="'章节标题 ' + (index + 1)" placeholder="章节标题" />
              <el-button-group>
                <el-button v-if="form.sections.length > 1" :disabled="!index" @click="move(form.sections, index, -1)">上移</el-button>
                <el-button v-if="form.sections.length > 1" :disabled="index === form.sections.length - 1" @click="move(form.sections, index, 1)">下移</el-button>
                <el-popconfirm title="确认移除此章节？保存后生效。" @confirm="form.sections.splice(index, 1)">
                  <template #reference><el-button type="danger" plain>移除</el-button></template>
                </el-popconfirm>
              </el-button-group>
            </div>
            <AutoSizeTextarea v-model="section.text" :min-rows="3" placeholder="填写本节内容" :aria-label="'章节正文 ' + (index + 1)" />
            <el-form-item label="章节来源">
              <SourcePicker v-model="section.sources" :options="sources" />
            </el-form-item>
          </div>
        </div>
      </section>

      <section class="management-panel">
        <div class="section-heading">
          <h2>名录认定 · {{ listings.length }} 条</h2>
          <el-button link type="primary" @click="addListing"><el-icon><Plus /></el-icon>添加认定</el-button>
        </div>
        <div class="section-body">
          <p v-if="!listings.length" class="hint">按每次公布的名录分别填写。最高国内级别由认定记录自动确定。</p>
          <div v-for="(record, index) in listings" :key="record.id || index" class="entry">
            <div class="section-tools">
              <h3>{{ record.level || '新增认定' }} · {{ record.name || '待填写公布名称' }}</h3>
              <el-button v-if="!record.id" link type="danger" @click="form.additions.recognitions.splice(index - form.recognitions.length, 1)">移除</el-button>
            </div>
            <div class="basics-grid">
              <el-form-item label="认定级别">
                <el-select v-model="record.level">
                  <el-option v-for="level in levels" :key="level" :value="level" :label="level" />
                </el-select>
              </el-form-item>
              <el-form-item label="公布名称"><el-input v-model="record.name" /></el-form-item>
              <el-form-item label="原分类"><el-input v-model="record.category" /></el-form-item>
              <el-form-item label="项目编号"><el-input v-model="record.number" /></el-form-item>
              <el-form-item label="年份">
                <el-input-number v-model="record.year" :min="1" :max="9999" :precision="0" :controls="false" />
              </el-form-item>
              <el-form-item label="批次">
                <el-input-number v-model="record.batch" :min="1" :max="9999" :precision="0" :controls="false" />
              </el-form-item>
              <el-form-item label="认定类型"><el-input v-model="record.entry_type" /></el-form-item>
            </div>
            <el-form-item label="申报地区或单位"><el-input-tag v-model="record.applicants" :disabled="!!Object.keys(record.protection_pairs || {}).length" /></el-form-item>
            <el-form-item label="资料所列保护单位"><el-input-tag v-model="record.protection_units_at_source" :disabled="!!Object.keys(record.protection_pairs || {}).length" /></el-form-item>
            <el-form-item v-if="!record.id" label="认定依据">
              <SourcePicker v-model="record.sources" :options="sources" />
            </el-form-item>
            <div v-for="(unit, area) in record.protection_pairs" :key="area" class="summary">
              <span>{{ area }} · {{ unit }}</span>
            </div>
          </div>
        </div>
      </section>

      <section class="management-panel">
        <div class="section-heading">
          <h2>关联人物与机构</h2>
          <div class="section-tools">
            <el-button v-for="group in groups" :key="group.key" link type="primary"
                       @click="form.additions[group.key].push({ id: '', role: '', sources: [] })">
              <el-icon><Plus /></el-icon>关联{{ group.name }}
            </el-button>
          </div>
        </div>
        <div class="section-body">
          <p class="hint" v-if="!form.people.length && !form.organizations.length && !form.additions.people.length && !form.additions.organizations.length">
            从已有档案选择人物、机构，填写其在本项目中的角色或职责。
          </p>
          <template v-for="group in groups" :key="group.key">
            <div v-for="(link, index) in form.additions[group.key]" :key="index" class="entry">
              <div class="section-tools">
                <h3>新增{{ group.name }}关联</h3>
                <el-button link type="danger" @click="form.additions[group.key].splice(index, 1)">移除</el-button>
              </div>
              <div class="basics-grid">
                <el-form-item :label="group.name">
                  <el-select v-model="link.id" filterable :placeholder="'搜索' + group.name + '名称'">
                    <el-option v-for="item in choices[group.key]" :key="item.id" :label="item.name" :value="item.id">
                      <span :title="item.description || item.kind">{{ item.name }}　{{ item.description || item.kind }}</span>
                    </el-option>
                  </el-select>
                </el-form-item>
                <el-form-item :label="group.label"><el-input v-model="link.role" /></el-form-item>
              </div>
              <el-form-item label="关联依据"><SourcePicker v-model="link.sources" :options="sources" /></el-form-item>
            </div>
          </template>
          <div v-for="person in form.people" :key="person.relation_id" class="entry">
            <h3>{{ person.name }}</h3>
            <p v-if="person.description">{{ person.description }}</p>
            <el-form-item label="与项目的关系"><el-input v-model="person.relation_type" /></el-form-item>
            <div v-for="(award, index) in person.designations" :key="index" class="summary">
              <span>个人认定　{{ award.level }}</span>
              <span v-if="award.batch">第 {{ award.batch }} 批</span>
              <span v-if="award.number">{{ award.number }}</span>
            </div>
          </div>
          <div v-for="unit in form.organizations" :key="unit.relation_id" class="entry">
            <h3>{{ unit.name }}</h3>
            <el-form-item label="项目职责"><el-input v-model="unit.role" /></el-form-item>
            <el-form-item label="说明"><AutoSizeTextarea v-model="unit.description" :min-rows="2" /></el-form-item>
          </div>
        </div>
      </section>

      <section v-if="form.regions.length || form.places.length" class="management-panel">
        <div class="section-heading"><h2>地域与场所</h2><span>文化分布参考点仅用于地图展示</span></div>
        <div class="section-body">
          <div class="summary">
            <el-tag v-for="(area, i) in form.regions" :key="i">
              {{ area.name }} · {{ area.role }}
              {{ groupName(area.group_id) }}
            </el-tag>
          </div>
          <div v-for="place in form.places" :key="place.id" class="entry">
            <h3>{{ place.name }}</h3>
            <div class="basics-grid">
              <el-form-item label="场所类型"><el-input v-model="place.kind" /></el-form-item>
              <el-form-item label="地址"><el-input v-model="place.address" /></el-form-item>
              <el-form-item label="参观说明"><el-input v-model="place.visit_status" /></el-form-item>
            </div>
          </div>
        </div>
      </section>

      <section class="management-panel">
        <div class="section-heading">
          <h2>图片资源</h2>
          <span v-if="form.main_image_url">封面 1 张 · 附图 {{ form.gallery_image_urls.length }} 张</span>
        </div>
        <div v-if="!form.id" class="section-body pending-media">
          <span>封面和图集将在保存草稿后开放上传。</span>
          <el-button plain type="primary" :loading="submitting" @click="handleSubmit(true)">保存草稿并添加图片</el-button>
        </div>
        <div v-else class="section-body">
          <CatalogUpload ref="upload" resource="items" :item="form" :dirty="dirty" :disabled="submitting"
                         @uploaded="setDetail" @save="handleSubmit(true)">
            <template #default="{ open }">
              <el-button v-if="!form.main_image_url" type="primary" @click="open('上传封面', { role: 'cover' })">上传封面</el-button>
              <el-button v-else plain type="primary" @click="open('上传附图', { role: 'gallery' })">上传附图</el-button>
            </template>
          </CatalogUpload>
          <div v-for="(row, index) in mediaRows" :key="row.url || index" class="entry image-row">
            <el-image v-if="safeMediaUrl(row.url)" :src="safeMediaUrl(row.url)"
                      :preview-src-list="previewUrls" :initial-index="previewUrls.indexOf(row.url)"
                      fit="contain" preview-teleported>
              <template #error>无法预览</template>
            </el-image>
            <div v-else class="empty-photo">无法预览</div>
            <div class="image-body">
              <div class="image-actions">
                <h3>{{ index === 0 ? '封面' : '附图 ' + index }}</h3>
                <el-button v-if="row.image" link type="primary" :disabled="dirty"
                           @click="openImage(row, index)">
                  {{ index ? '替换附图' : '替换封面' }}
                </el-button>
                <el-button v-if="!index && row.url" link type="danger" @click="removeImage(form, 0)">移除封面</el-button>
                <template v-if="index">
                  <el-button link type="primary" @click="selectCover(form, index - 1)">设为封面</el-button>
                  <el-button link :disabled="index === 1" @click="move(form.gallery_image_urls, index - 1, -1)">上移</el-button>
                  <el-button link :disabled="index === form.gallery_image_urls.length" @click="move(form.gallery_image_urls, index - 1, 1)">下移</el-button>
                  <el-button link type="danger" @click="removeImage(form, index)">移除</el-button>
                </template>
              </div>
              <template v-if="row.image">
                <el-input v-model="row.image.title" :aria-label="'图片标题 ' + index" placeholder="图片标题" />
                <AutoSizeTextarea v-model="row.image.description" :min-rows="2" :aria-label="'图片说明 ' + index" placeholder="图片说明" />
                <div class="summary">
                  <span v-if="row.image.credit_line || row.image.creator">{{ row.image.credit_line || row.image.creator }}</span>
                  <el-link v-if="safeMediaUrl(row.image.source_url)" :href="safeMediaUrl(row.image.source_url)"
                           target="_blank" rel="noopener noreferrer">图片来源</el-link>
                  <el-link v-if="row.image.license && safeMediaUrl(row.image.license_url)" :href="safeMediaUrl(row.image.license_url)"
                           target="_blank" rel="noopener noreferrer">{{ row.image.license }}</el-link>
                  <span v-else-if="row.image.license">{{ row.image.license }}</span>
                  <span v-if="row.image.modification">{{ row.image.modification }}</span>
                </div>
              </template>
            </div>
          </div>
          <p v-if="form.gallery_image_urls.length">图片说明随原图保留。移除封面后，首张附图将成为封面。移除和排序在保存后生效。</p>
        </div>
      </section>
      <section v-if="form.sources?.length" class="management-panel">
        <div class="section-heading"><h2>项目资料来源</h2></div>
        <div class="section-body">
          <div class="entry" v-for="source in form.sources" :key="source.id">
            <el-link v-if="safeMediaUrl(source.url)" :href="safeMediaUrl(source.url)" target="_blank" rel="noopener noreferrer">
              {{ source.title }}
            </el-link>
            <span v-else>{{ source.title }}</span>
            <small v-if="source.publisher">{{ source.publisher }}</small>
          </div>
        </div>
      </section>
    </el-form>
  </div>
</template>
<script setup>
import { ref, computed, onMounted, nextTick } from 'vue'
import SourcePicker from './SourcePicker.vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import heritageApi from '@/api/heritage'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import AutoSizeTextarea from '@/components/AutoSizeTextarea.vue'
import { safeMediaUrl } from '@/utils/management'
import CatalogUpload from '@/components/CatalogUpload.vue'
import { heritagePayload, selectCover, removeImage } from '@/utils/heritage-form'

const route = useRoute()
const router = useRouter()
const formRef = ref(null)
const loadError = ref(false)
const loading = ref(false)
const submitting = ref(false)
const upload = ref(null)
const categories = ref([])
const levels = ref([])
const groups = [
  { key: 'people', name: '人物', label: '与项目的关系' },
  { key: 'organizations', name: '机构', label: '项目职责' },
]
const choices = ref({ regions: [], people: [], organizations: [], sources: [] })
const sources = computed(() => choices.value.sources.map(row => ({
  value: row.id, label: [row.title, row.publisher].filter(Boolean).join(' · '), url: row.url,
})))
const emptyLinks = () => ({ recognitions: [], people: [], organizations: [] })
const isEdit = computed(() => !!route.params.id)
const form = ref({
  name: '', canonical_name: '', aliases: [], category: '', description: '',
  additions: emptyLinks(), distribution_ids: [], introduction_sources: [],
  sections: [], recognitions: [], people: [], organizations: [], regions: [],
  places: [], images: [], main_image_url: '', gallery_image_urls: [], is_active: false,
})
const listings = computed(() => [...form.value.recognitions, ...form.value.additions.recognitions])
const fixedAreaNames = computed(() => [...new Set(form.value.regions.filter(
  area => fixedAreas.value.has(area.id),
).map(area => area.name))].join('、'))
const fixedAreas = computed(() => new Set(form.value.regions.filter(
  area => area.is_distribution && !original?.distribution_ids.includes(area.id),
).map(area => area.id)))
let original = null
function addListing() {
  form.value.additions.recognitions.push({
    name: form.value.canonical_name || form.value.name, level: '', applicants: [],
    protection_units_at_source: [], sources: [],
  })
}
const dirty = computed(() => form.value.revision != null && Object.keys(heritagePayload(form.value, original)).length > 1)
const mediaRows = computed(() => {
  const { images, main_image_url, gallery_image_urls } = form.value
  if (!main_image_url) return []
  return [main_image_url, ...gallery_image_urls].map(url => ({
    url, image: images.find(item => item.url === url),
  }))
})
const previewUrls = computed(() => mediaRows.value.map(row => safeMediaUrl(row.url)).filter(Boolean))
const rules = Object.fromEntries([
  ['name', '请输入项目名称'],
  ['category', '请选择类别'],
  ['description', '请填写简介'],
].map(([key, message]) => [key, [{ required: true, whitespace: true, message, trigger: 'blur' }]]))

function groupName(id) {
  if (!id) return ''
  const name = form.value.organizations.find(item => item.id === id)?.name
  return name ? ' · ' + name : ''
}
function backToList() {
  router.push({ path: '/heritage', query: { ...route.query } })
}
function openImage(row, index) {
  const role = index ? 'gallery' : 'cover'
  const heading = index ? '替换附图 ' + index : '替换封面'
  // 替换图片时重新确认署名和出处，避免沿用另一张图片的来源。
  upload.value.open(heading, { role, replace_id: row.image?.id, title: row.image?.title || '' })
}
function move(items, index, direction) {
  const target = index + direction
  if (target < 0 || target >= items.length) return
  items.splice(target, 0, items.splice(index, 1)[0])
}
function setDetail(data) {
  if (!Number.isInteger(data.revision) || !Array.isArray(data.gallery_image_urls))
    throw new Error('项目资料不完整')
  form.value = {
    ...data, additions: emptyLinks(),
    images: [data.cover, ...(data.gallery || [])].filter(image => image?.id),
  }
  original = JSON.parse(JSON.stringify(form.value))
}
const uploadAfterCreate = !!history.state?.uploadCover
if (uploadAfterCreate) history.replaceState({ ...history.state, uploadCover: false }, '')
async function loadDetail() {
  loadError.value = false
  loading.value = true
  try {
    const [options, validLevels, data, directory] = await Promise.all([
      heritageApi.getCategories(), heritageApi.getLevels(),
      isEdit.value ? heritageApi.getDetail(route.params.id) : null,
      heritageApi.getEditorChoices(route.params.id),
    ])
    choices.value = directory
    levels.value = validLevels
    categories.value = options.map(row => typeof row === 'string' ? row : row.name)
    if (data) setDetail(data)
    await nextTick()
    const scroller = formRef.value?.$el.closest('.el-scrollbar__wrap')
    if (scroller) scroller.scrollTop = 0
  } catch {
    loadError.value = true
  } finally {
    loading.value = false
    if (uploadAfterCreate && !loadError.value) {
      await nextTick()
      upload.value?.open('上传封面', { role: 'cover' })
    }
  }
}
async function handleSubmit(stay = false) {
  if (submitting.value || loading.value || loadError.value) return
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid || submitting.value) {
    formRef.value?.$el.querySelector('.is-error')?.scrollIntoView({ block: 'center' })
    return
  }
  if (listings.value.some(item => !item.level || !item.name.trim()))
    return ElMessage.warning('请填写认定级别和公布名称')
  if (groups.some(group => form.value.additions[group.key].some(link => !link.id || !link.role.trim())))
    return ElMessage.warning('请选择人物或机构，并补充角色或职责')
  if (form.value.sections.some(item => !item.title.trim() || !item.text.trim()))
    return ElMessage.warning('请填写完整的章节标题和正文')
  submitting.value = true
  try {
    const payload = heritagePayload(form.value, original)
    if (isEdit.value) {
      if (Object.keys(payload).length === 1) return ElMessage.info('内容未变化')
      const data = await heritageApi.partialUpdate(route.params.id, payload)
      ElMessage.success('修改已保存')
      if (stay) setDetail(data)
      else backToList()
    } else {
      const data = await heritageApi.create(payload)
      ElMessage.success('草稿已保存')
      await router.replace({ path: '/heritage/' + data.id, query: route.query, state: { uploadCover: stay } })
    }
  } catch (error) {
    if (!error.response && error.message) ElMessage.error(error.message)
  } finally {
    submitting.value = false
  }
}
onMounted(loadDetail)
</script>

<style scoped>
.heritage-editor { max-width: 1380px; margin: 0 auto; }
.editor-heading {
  position: sticky;
  top: 0;
  z-index: 6;
  padding: 14px 0;
  margin-top: -14px;
  background: var(--admin-canvas);
}
.hint { margin: 0; }
.pending-media { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; color: #65758c; font-size: 14px; }
.heritage-form { display: flex; flex-direction: column; gap: 20px; }
.section-heading, .editor-actions, .section-tools, .image-actions, .summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.editor-actions { flex-shrink: 0; }
.editor-actions .el-button + .el-button, .image-actions .el-button + .el-button { margin-left: 0; }
.section-heading { justify-content: space-between; padding: 18px 24px; border-bottom: 1px solid #e4e8ee; }
h2, h3 { margin: 0; font-size: 16px; font-weight: 600; color: #29374b; }
h3 { font-size: 14px; }
.summary, p, .section-heading > span { color: #65758c; font-size: 13px; line-height: 1.75; }
.summary :deep(.el-tag) { max-width: 100%; height: auto; padding-block: 4px; white-space: normal; line-height: 1.6; }
.summary :deep(.el-tag__content) { min-width: 0; overflow-wrap: anywhere; }
.section-body { padding: 22px 24px; }
.basics-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr)); gap: 0 20px; }
.entry { grid-template-columns: minmax(0, 1fr); display: grid; gap: 12px; min-width: 0; }
.entry + .entry, .summary + .entry { margin-top: 18px; padding-top: 18px; border-top: 1px solid #e4e8ee; }
.entry p { margin: 0; white-space: pre-wrap; }
.section-body :deep(.upload-bar) { margin-bottom: 18px; }
.section-tools > .el-input { flex: 1; min-width: 160px; }
.heritage-form :deep(.el-form-item) { min-width: 0; margin-bottom: 16px; }
.entry :deep(.el-form-item) { margin-bottom: 0; }
.entry .basics-grid { row-gap: 14px; }
.heritage-form :deep(.el-form-item__label) { height: auto; padding: 0; font-size: 13px; line-height: 20px; }
.heritage-form :deep(textarea) { padding: 10px 14px; line-height: 1.8; }
.heritage-form :deep(.el-input-number) { width: 100%; }
.image-row { grid-template-columns: minmax(110px, 19%) minmax(0, 1fr); margin-bottom: 18px; }
.image-row :deep(.el-image), .empty-photo { display: grid; place-items: center; aspect-ratio: 4/3; width: 100%; background: #f5f7fa; color: #66758b; }
.image-body { display: grid; gap: 10px; min-width: 0; }
.image-actions h3 { margin-right: auto; }
@media (max-width: 760px) {
  .editor-heading { position: static; align-items: flex-start; flex-wrap: wrap; }
  .section-body, .section-heading { padding: 14px; }
  .image-row { grid-template-columns: 1fr; }
  .editor-heading { gap: 10px; }
  .editor-actions { width: 100%; justify-content: flex-end; }
  .section-tools { gap: 8px; }
}
</style>
