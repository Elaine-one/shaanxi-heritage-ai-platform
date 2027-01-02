<template>
  <div class="management-page report-detail-page" v-loading="loading">
    <header class="management-heading">
      <div>
        <el-button class="back-link" link @click="backToList"
          ><el-icon><ArrowLeft /></el-icon>返回举报列表</el-button
        >
        <h1>
          举报 #{{ $route.params.id
          }}<el-tag v-if="detail" :type="reportStatuses[detail.status]?.type">{{
            reportStatuses[detail.status]?.label || detail.status
          }}</el-tag>
        </h1>
        <p v-if="detail">
          {{ detail.comment_id ? '评论举报' : '帖子举报' }} ·
          {{
            detail.reason_display ||
            reportReasons[detail.reason] ||
            detail.reason
          }}
          · {{ formatDate(detail.created_at) }}
        </p>
      </div>
    </header>
    <ManagementEmpty v-if="loadError" error @retry="loadDetail" />
    <div v-else-if="detail" class="report-detail-grid">
      <div class="evidence-column">
        <section class="management-panel evidence-panel">
          <div class="management-toolbar">
            <h2>内容核查</h2>
            <span v-if="detail.target_deleted" class="text-muted"
              >内容已删除</span
            >
          </div>
          <div
            v-if="detail.comment_id && detail.post_id"
            class="evidence-tabs"
            role="tablist"
            aria-label="内容核查视图"
          >
            <button
              id="reported-tab"
              role="tab"
              :aria-selected="activeTab === 'reported'"
              aria-controls="reported-content"
              :class="{ active: activeTab === 'reported' }"
              @click="activeTab = 'reported'"
            >
              被举报评论</button
            ><button
              id="context-tab"
              role="tab"
              :aria-selected="activeTab === 'post'"
              aria-controls="post-context"
              :class="{ active: activeTab === 'post' }"
              @click="showPost"
            >
              所属帖子
            </button>
          </div>
          <div
            v-if="activeTab === 'reported'"
            id="reported-content"
            class="evidence-body"
            role="tabpanel"
            aria-labelledby="reported-tab"
          >
            <div class="evidence-meta">
              <strong>{{
                detail.target_author || '作者信息不可用'
              }}</strong><span>{{
                detail.comment_id
                  ? '评论 #' + detail.comment_id
                  : '帖子 #' + detail.post_id
              }}</span>
            </div>
            <AdminRichContent
              class="evidence-text"
              :content="detail.target_content"
              empty-text="关联内容不可用"
            />
            <div
              v-if="detail.comment_id && detail.post_title"
              class="context-reference"
            >
              <span>所属帖子</span
              ><button class="record-link" @click="showPost">
                {{ detail.post_title }}
              </button>
            </div>
          </div>
          <div
            v-else
            id="post-context"
            class="evidence-body"
            role="tabpanel"
            aria-labelledby="context-tab"
            v-loading="postLoading"
          >
            <ManagementEmpty
              v-if="postError"
              error
              @retry="showPost"
            /><template v-else-if="post"
              ><h3 class="context-title">{{ post.title }}</h3>
              <div class="evidence-meta">
                <strong>{{ post.author }}</strong><span>{{
                  formatDate(post.created_at)
                }}</span>
              </div>
              <AdminRichContent class="evidence-text" :content="post.content" />
              <RouterLink
                class="context-management-link record-link"
                :to="{ path: '/forum/posts', query: { search: post.title } }"
                >进入帖子管理 <el-icon><TopRight /></el-icon></RouterLink
            ></template>
          </div>
        </section>
        <section class="management-panel report-facts">
          <div class="management-toolbar"><h2>举报信息</h2></div>
          <dl class="fact-list">
            <div>
              <dt>举报人</dt>
              <dd>{{ detail.reporter_name || '—' }}</dd>
            </div>
            <div>
              <dt>举报原因</dt>
              <dd>
                {{
                  detail.reason_display ||
                  reportReasons[detail.reason] ||
                  detail.reason
                }}
              </dd>
            </div>
            <div>
              <dt>举报时间</dt>
              <dd>{{ formatDate(detail.created_at) }}</dd>
            </div>
            <div class="fact-wide">
              <dt>补充描述</dt>
              <dd class="multiline">
                {{ detail.description || '举报人未填写补充描述' }}
              </dd>
            </div>
          </dl>
        </section>
      </div>
      <aside
        class="management-panel review-panel"
        aria-labelledby="review-title"
      >
        <div class="management-toolbar">
          <h2 id="review-title">{{ actionable ? '处理举报' : '处理记录' }}</h2>
        </div>
        <template v-if="actionable"
          ><div class="review-body">
            <p class="review-intro">核对原文与举报依据后，选择处理结果。</p>
            <el-form
              ref="reviewRef"
              :model="noteForm"
              label-position="top"
              @submit.prevent="submitHandle"
              ><el-form-item
                label="处理结果"
                prop="status"
                :rules="[
                  {
                    required: true,
                    message: '请选择处理结果',
                    trigger: 'change',
                  },
                ]"
              >
                <el-radio-group v-model="noteForm.status" class="review-options"
                  ><el-radio value="resolved"
                    ><span
                      ><strong>举报属实</strong
                      ><small>确认存在举报所述问题</small></span
                    ></el-radio
                  ><el-radio value="rejected"
                    ><span
                      ><strong>驳回举报</strong
                      ><small>未发现违规或举报依据不足</small></span
                    ></el-radio
                  ><el-radio value="processing"
                    ><span
                      ><strong>处理中</strong
                      ><small>需要进一步核实或跟进</small></span
                    ></el-radio
                  ></el-radio-group
                > </el-form-item
              ><el-form-item label="处理备注"
                ><el-input
                  v-model="noteForm.handler_note"
                  type="textarea"
                  :rows="5"
                  maxlength="2000"
                  show-word-limit
                  placeholder="填写核查依据和采取的措施，便于后续追溯" /></el-form-item
            ></el-form>
            <div class="review-scope">
              <el-icon><InfoFilled /></el-icon
              ><span
                >保存举报处理结果不会自动隐藏或删除原内容；内容处置需进入帖子管理执行。</span
              >
            </div>
          </div>
          <div class="review-footer">
            <el-button
              type="primary"
              :loading="submitting"
              @click="submitHandle"
              >保存处理结果</el-button
            ><el-button :disabled="submitting" @click="backToList"
              >返回列表</el-button
            >
          </div></template
        >
        <template v-else
          ><dl class="review-record">
            <div>
              <dt>处理结果</dt>
              <dd>
                {{ reportStatuses[detail.status]?.label || detail.status }}
              </dd>
            </div>
            <div>
              <dt>处理人</dt>
              <dd>{{ detail.handler_name || '—' }}</dd>
            </div>
            <div>
              <dt>处理时间</dt>
              <dd>{{ formatDate(detail.handled_at) }}</dd>
            </div>
            <div>
              <dt>处理备注</dt>
              <dd class="multiline">{{ detail.handler_note || '未填写' }}</dd>
            </div>
          </dl>
          <div class="review-footer">
            <el-button @click="backToList">返回列表</el-button>
          </div></template
        >
      </aside>
    </div>
  </div>
</template>
<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import adminApi from '@/api/admin'
import ManagementEmpty from '@/components/ManagementEmpty.vue'
import AdminRichContent from '@/components/AdminRichContent.vue'
import { reportReasons, reportStatuses, formatDate } from '@/utils/management'
const route = useRoute(),
  router = useRouter()
const loading = ref(false),
  loadError = ref(false),
  detail = ref(null),
  activeTab = ref('reported')
const post = ref(null),
  postLoading = ref(false),
  postError = ref(false),
  submitting = ref(false),
  reviewRef = ref(null)
const noteForm = ref({ status: '', handler_note: '' })
const actionable = computed(
  () => detail.value && ['pending', 'processing'].includes(detail.value.status),
)
function backToList() {
  router.push({ path: '/forum/reports', query: { ...route.query } })
}
async function loadDetail() {
  loading.value = true
  loadError.value = false
  try {
    detail.value = await adminApi.getReportDetail(route.params.id)
    noteForm.value = {
      status: '',
      handler_note: detail.value.handler_note || '',
    }
  } catch {
    detail.value = null
    loadError.value = true
  } finally {
    loading.value = false
  }
}
async function showPost() {
  activeTab.value = 'post'
  if (post.value || postLoading.value) return
  postLoading.value = true
  postError.value = false
  try {
    post.value = await adminApi.getPostDetail(detail.value.post_id)
  } catch {
    postError.value = true
  } finally {
    postLoading.value = false
  }
}
async function submitHandle() {
  if (
    submitting.value ||
    !(await reviewRef.value.validate().catch(() => false))
  )
    return
  if (submitting.value) return
  submitting.value = true
  try {
    await adminApi.handleReport(detail.value.id, { ...noteForm.value })
    ElMessage.success('处理结果已保存')
    await loadDetail()
  } catch {
    /* retain edits on failure; request interceptor shows the error */
  } finally {
    submitting.value = false
  }
}
onMounted(loadDetail)
</script>
