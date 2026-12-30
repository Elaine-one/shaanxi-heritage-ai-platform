# 管理后台

管理人员可以查看平台统计，维护非遗项目、资讯与政策，审核作品、处理论坛举报，并管理用户账号。后台采用 Vue 3、Pinia 和 Element Plus，由 Vite 提供开发服务器和生产构建。

![后台按名称、分类、级别和地区筛选项目，列表提供首页推荐、编辑与撤回入口](../docs/assets/screenshots/admin-heritage.jpg)

## 访问与权限

整站入口为 [https://localhost/vue-admin/](https://localhost/vue-admin/)。Django 内置管理站点位于 `/admin/`。两者共用 Django 会话，登录账号需要相应的管理权限。

进入页面前，前端会恢复登录状态。提交操作时，请求携带会话和 CSRF 信息，由 Django 再检查权限。若登录后反复跳转，检查账号权限、浏览器 Cookie 和代理实际连接的服务。

## 项目档案与首页推荐

同名项目可通过公开标识和流布地区区分。编辑档案时可维护认定信息、补充流布地区，或调整发布状态。撤回后项目退出公开展示，保留档案供后续编辑和重新发布。「首页推荐」单独维护首页展示的项目。

后台保存会影响后续[整包导入](../docs/data-design.md#目录导入与恢复)。需要同步问答和图谱时，另行[导出快照并发布知识](../Agent/docs/features/knowledge.md#语料维护与发布)。

## 本地开发

准备 Node.js 22 和 npm，先在端口 `8000` 启动 [Django](../backend/README.md#本地开发)。从仓库根目录执行以下命令。

```bash
cd admin-frontend
npm ci
npm run dev
```

打开 [http://localhost:3000/vue-admin/](http://localhost:3000/vue-admin/)。Vite 默认将 `/api`、`/media` 和 `/static` 转发到 `http://localhost:8000`。

使用 Compose 开发环境时，Django 映射到宿主机端口 `8001`。需要热更新时，将上述三个代理目标一并指向该端口。查看已构建版本可直接使用整站入口。

## 目录结构

```text
admin-frontend/
├── src/              # Vue 应用
│   ├── router/       # 页面路由
│   ├── views/        # 各业务页面
│   ├── layouts/      # 侧栏、顶栏与页面框架
│   ├── components/   # 共用组件
│   ├── composables/  # 可复用的交互逻辑
│   ├── stores/       # 登录与界面状态
│   ├── api/          # 后端接口
│   └── styles/       # 共享样式
├── public/           # 构建时直接复制的资源
├── tests/            # 页面与接口行为测试
└── vite.config.js    # 开发代理与构建路径
```

## 测试与构建

在 `admin-frontend/` 目录执行以下命令。测试覆盖接口响应、表单、富文本和工作台交互。

```bash
npm test
npm run build
```

**构建会清空并重新生成 `backend/admin_static/`。** 请将自定义资源保留在源目录。开发环境的 Nginx 直接读取构建结果，部署时还需重新制作 Nginx 镜像。
