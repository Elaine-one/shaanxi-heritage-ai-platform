<template>
  <div class="admin-login-page">
    <main class="login-main">
      <div class="login-workspace">
        <section class="platform-panel" aria-labelledby="platform-title">
          <div class="platform-intro">
            <span class="platform-label">陕西非物质文化遗产展示平台</span>
            <h1 id="platform-title">陕西非遗<br /><span>管理后台</span></h1>
            <p>档案维护 · 内容发布 · 社区治理</p>
          </div>
          <div class="platform-functions">
            <div>
              <el-icon><Collection /></el-icon><span>非遗档案</span
              ><small>维护项目资料与文化资源</small>
            </div>
            <div>
              <el-icon><Document /></el-icon><span>平台内容</span
              ><small>管理资讯、政策与用户创作</small>
            </div>
            <div>
              <el-icon><ChatDotRound /></el-icon><span>社区秩序</span
              ><small>核查举报与管理账号权限</small>
            </div>
          </div>
          <img
            class="cultural-detail"
            :src="paperCutImage"
            alt=""
            aria-hidden="true"
          />
        </section>
        <section class="login-panel" aria-labelledby="login-title">
          <div class="login-form-content">
            <div class="form-heading">
              <span class="login-kicker">管理员入口</span>
              <h2 id="login-title">登录管理后台</h2>
              <p>使用已授权的管理账号登录</p>
            </div>
            <el-form
              ref="formRef"
              :model="form"
              :rules="rules"
              label-position="top"
              @submit.prevent="handleLogin"
            >
              <el-form-item label="用户名" prop="username" for="admin-username"
                ><el-input
                  id="admin-username"
                  v-model="form.username"
                  name="username"
                  autocomplete="username"
                  placeholder="请输入管理员用户名"
                  size="large"
                  ><template #prefix
                    ><el-icon><User /></el-icon></template></el-input
              ></el-form-item>
              <el-form-item label="密码" prop="password" for="admin-password"
                ><el-input
                  id="admin-password"
                  v-model="form.password"
                  name="password"
                  type="password"
                  autocomplete="current-password"
                  placeholder="请输入密码"
                  size="large"
                  show-password
                  ><template #prefix
                    ><el-icon><Lock /></el-icon></template></el-input
              ></el-form-item>
              <div class="login-options">
                <el-checkbox v-model="form.remember_me"
                  >记住登录状态</el-checkbox
                >
              </div>
              <el-button
                class="login-submit"
                type="primary"
                native-type="submit"
                :loading="loading"
                >登录</el-button
              >
            </el-form>
            <div class="login-assistance">
              <p>仅限授权管理员访问，账号由平台管理员统一分配。</p>
              <a class="site-link" href="/"
                >返回展示平台 <el-icon><TopRight /></el-icon
              ></a>
            </div>
          </div>
        </section>
      </div>
    </main>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { ensureCsrfToken } from '@/utils/csrf'
import { ElMessage } from 'element-plus'

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()
// 复用站内“陕西剪纸”项目图片，本地打包，登录页不依赖媒体接口。
const paperCutImage = `${import.meta.env.BASE_URL}login/shaanxi-paper-cut.jpg`

const formRef = ref(null)
const loading = ref(false)

const form = ref({
  username: '',
  password: '',
  remember_me: false,
})

const rules = {
  username: [{ required: true, message: '请输入用户名', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }],
}

async function handleLogin() {
  if (loading.value) return
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid || loading.value) return

  loading.value = true
  try {
    await ensureCsrfToken()
    await authStore.login(form.value)
    ElMessage.success('登录成功')
    const redirect = route.query.redirect || '/'
    router.push(redirect)
  } catch (error) {
    const message = error.response?.data?.message || '登录失败'
    ElMessage.error(message)
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.admin-login-page {
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  background: #edf0f4;
  color: #344054;
  font-family: var(--el-font-family);
}
.login-main {
  flex: 1;
  min-width: 0;
  display: grid;
  place-items: center;
  padding: clamp(24px, 4vw, 64px);
}
.login-workspace {
  display: grid;
  grid-template-columns: 1.04fr 1fr;
  width: 100%;
  max-width: 1440px;
  min-height: clamp(600px, 78dvh, 820px);
  overflow: hidden;
  border: 1px solid #dce2e9;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 16px 48px rgb(31 41 55 / 8%);
}
.platform-panel {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: center;
  overflow: hidden;
  padding: clamp(40px, 4.5vw, 76px);
  background: #25313e;
  color: #fff;
}
.platform-intro,
.platform-functions {
  position: relative;
  z-index: 1;
}
.platform-label {
  display: block;
  font-size: 14px;
  color: #b4c0ce;
  letter-spacing: 1px;
}
.platform-intro h1 {
  margin: 36px 0 22px;
  font-size: clamp(42px, 3.5vw, 60px);
  font-weight: 600;
  letter-spacing: 3px;
  line-height: 1.5;
}
.platform-intro h1::before {
  content: '';
  display: block;
  width: 46px;
  height: 4px;
  background: #b95a50;
  margin-bottom: 26px;
}
.platform-intro h1 span {
  color: #e6ebf1;
}
.platform-intro p {
  margin: 0;
  color: #99aabc;
  font-size: 15px;
  letter-spacing: 1px;
}
.platform-functions {
  display: flex;
  flex-direction: column;
  gap: 22px;
  margin-top: 52px;
}
.platform-functions > div {
  display: grid;
  grid-template-columns: 24px 88px 1fr;
  align-items: center;
  gap: 12px;
  font-size: 14px;
}
.platform-functions .el-icon {
  font-size: 20px;
  color: #c2a19a;
}
.platform-functions small {
  color: #9faebe;
  font-size: 13px;
}
.cultural-detail {
  position: absolute;
  width: 86%;
  right: -17%;
  bottom: -11%;
  opacity: 0.055;
  filter: grayscale(1) invert(1);
  mix-blend-mode: screen;
  pointer-events: none;
}
.login-panel {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 44px clamp(38px, 4.5vw, 76px);
}
.login-form-content {
  width: 100%;
  max-width: 440px;
}
.form-heading {
  margin-bottom: 38px;
}
.login-kicker {
  color: #a63e35;
  font-size: 14px;
}
.form-heading h2 {
  margin: 14px 0 12px;
  color: #233043;
  font-size: clamp(28px, 2.2vw, 36px);
  font-weight: 600;
  line-height: 1.5;
}
.form-heading p {
  margin: 0;
  color: #8490a1;
  font-size: 14px;
}
.login-panel :deep(.el-form-item) {
  margin-bottom: 26px;
}
.login-panel :deep(.el-form-item__label) {
  height: auto;
  padding: 0;
  margin-bottom: 10px;
  color: #59667a;
  font-size: 14px;
  line-height: 20px;
}
.login-panel :deep(.el-form-item__label::before) {
  display: none;
}
.login-panel :deep(.el-input__wrapper) {
  height: 50px;
  padding: 0 16px;
  border-radius: 4px;
  box-shadow: 0 0 0 1px #d0d7e1 inset;
  background: #fff;
}
.login-panel :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px #a63e35 inset;
}
.login-panel :deep(.el-input__prefix) {
  color: #98a4b4;
  margin-right: 7px;
  font-size: 17px;
}
.login-panel :deep(.el-input__inner) {
  color: #344054;
  font-size: 15px;
}
.login-panel :deep(.el-form-item.is-error .el-input__wrapper) {
  box-shadow: 0 0 0 1px var(--el-color-danger) inset;
}
.login-options {
  margin: 0 0 28px;
}
.login-options :deep(.el-checkbox) {
  height: 24px;
}
.login-options :deep(.el-checkbox__label) {
  color: #8490a1;
  font-size: 14px;
}
.login-submit {
  width: 100%;
  height: 50px;
  border-radius: 4px;
  font-size: 16px;
  font-weight: 500;
  letter-spacing: 2px;
}
.login-assistance {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 16px;
  margin-top: 30px;
  padding-top: 23px;
  border-top: 1px solid #e9edf2;
}
.login-assistance p {
  margin: 0;
  color: #98a1ae;
  font-size: 13px;
  line-height: 1.8;
}
.site-link {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  color: #738298;
  font-size: 14px;
  text-decoration: none;
}
.site-link:hover {
  color: #a63e35;
}
@media (min-width: 1800px) {
  .platform-intro h1 {
    font-size: 64px;
  }
  .login-workspace {
    max-width: 1560px;
  }
  .platform-label {
    font-size: 16px;
  }
}
@media (max-height: 780px) and (min-width: 761px) {
  .login-main {
    padding: 24px 40px;
  }
  .login-workspace {
    min-height: calc(100dvh - 48px);
  }
  .platform-panel {
    padding: 34px 44px;
  }
  .platform-intro h1 {
    margin: 22px 0 16px;
    font-size: 42px;
  }
  .platform-functions {
    margin-top: 32px;
    gap: 17px;
  }
  .login-panel {
    padding: 32px 44px;
  }
  .form-heading {
    margin-bottom: 26px;
  }
  .form-heading h2 {
    font-size: 28px;
  }
  .login-panel :deep(.el-form-item) {
    margin-bottom: 22px;
  }
  .login-assistance {
    margin-top: 22px;
    padding-top: 18px;
    gap: 10px;
  }
}
@media (max-width: 1100px) {
  .platform-functions > div {
    grid-template-columns: 22px 1fr;
  }
  .platform-functions small {
    display: none;
  }
  .platform-panel {
    padding: 36px;
  }
  .login-panel {
    padding: 36px;
  }
}
@media (max-width: 760px) {
  .login-main {
    padding: 20px;
  }
  .login-workspace {
    grid-template-columns: 1fr;
    max-width: 480px;
    min-height: 0;
  }
  .platform-panel {
    padding: 28px 30px;
  }
  .platform-label {
    font-size: 12px;
  }
  .platform-intro h1 {
    margin: 12px 0 8px;
    font-size: 29px;
    line-height: 1.5;
    letter-spacing: 1px;
  }
  .platform-intro h1 br,
  .platform-intro h1::before,
  .platform-functions {
    display: none;
  }
  .platform-intro h1 span {
    margin-left: 8px;
    font-size: 25px;
  }
  .platform-intro p {
    font-size: 12px;
    letter-spacing: 0;
  }
  .cultural-detail {
    width: 62%;
    bottom: -62%;
    right: -14%;
    opacity: 0.08;
  }
  .login-panel {
    padding: 32px 30px;
  }
  .form-heading {
    margin-bottom: 26px;
  }
  .form-heading h2 {
    font-size: 26px;
  }
  .form-heading p {
    font-size: 13px;
  }
  .login-kicker {
    font-size: 12px;
  }
  .login-panel :deep(.el-input__wrapper) {
    height: 46px;
  }
  .login-submit {
    height: 46px;
  }
  .login-assistance p {
    font-size: 12px;
  }
}
</style>
