# 管理后台

[平台总览](../README.md) · [平台架构](../docs/architecture.md) · [功能与界面导览](../docs/features.md#管理后台) · [业务服务](../backend/README.md) · [访客网站](../frontend/README.md)

管理后台使用 Vue 3、Vite、Pinia 和 Element Plus，面向平台管理人员。入口为 `/vue-admin/`，与 Django 自带的 `/admin/` 分开；两者使用同一套 Django 会话与权限。

![管理后台非遗项目管理区域，展示筛选条件与项目档案列表](../docs/assets/screenshots/admin-heritage.jpg)

## 运行方式

| 场景 | 访问入口 | 后端连接 |
| --- | --- | --- |
| 整站运行 | [https://localhost/vue-admin/](https://localhost/vue-admin/) | Nginx 分发静态资源并转发 API |
| 前端开发 | [http://localhost:3000/vue-admin/](http://localhost:3000/vue-admin/) | Vite 将 `/api`、`/media`、`/static` 代理到 `http://localhost:8000` |

本地开发需要 Node.js 22、npm 和可用的 [Django 服务](../backend/README.md#本地开发)。从仓库根目录进入本模块。

```bash
cd admin-frontend
npm ci
npm run dev
```

[Vite 配置](vite.config.js)默认连接独立运行的 Django。Compose 将 Django 映射到宿主机的 `8001` 端口。使用 Compose 时优先从整站入口访问；若要同时使用热更新，需将三个代理目标指向实际的后端地址。

## 功能与目录

| 功能 | 代码入口 |
| --- | --- |
| 工作台和统计概览 | [Dashboard](src/views/dashboard/DashboardView.vue) |
| 非遗项目、资讯与政策维护 | [名录](src/views/heritage/)、[新闻](src/views/news/)、[政策](src/views/policy/) |
| 作品审核与社区治理 | [用户创作](src/views/creation/)、[论坛、举报与公告](src/views/forum/) |
| 用户与账号 | [用户管理](src/views/user/)、[登录状态](src/stores/auth.js) |

## 会话与权限

[路由守卫](src/router/index.js)在进入受保护页面前恢复登录信息并检查管理身份。[请求客户端](src/api/request.js)携带会话和 CSRF 信息，后端独立检查权限。若登录后被重定向，检查账号的管理权限、请求命中的后端及浏览器是否发送会话 Cookie。

## 测试与构建

在 `admin-frontend/` 下执行：

```bash
npm test
npm run build
```

[测试](tests/)覆盖接口响应、表单、富文本与工作台等行为。构建会清空并重新生成 `backend/admin_static/`，请勿在该目录存放手工维护的文件。整站入口显示旧页面时，检查构建时间和 Nginx 挂载目录。
