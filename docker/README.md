# Docker 开发与部署

Compose 将数据库、数据卷和健康检查放在公共配置中。启动时将 `compose.yaml` 与 `compose.dev.yaml` 或 `compose.deploy.yaml` 组合使用。以下命令均在仓库根目录执行，`--project-directory .` 使相对路径和根目录 `.env` 按项目根目录解析。

| | 本地开发 | 服务器部署 |
| --- | --- | --- |
| 配置后缀 | `dev` | `deploy` |
| 应用代码 | 挂载宿主机源码 | 使用预构建镜像 |
| 管理后台 | 挂载本机构建结果 | 随 Nginx 镜像交付 |
| 端口 | 网关和本机调试端口 | 只发布网关端口 |

## 文件布局

```text
docker/
├── compose.yaml                # 公共服务
├── compose.dev.yaml            # 开发挂载
├── compose.deploy.yaml         # 部署配置
├── agent/Dockerfile            # Agent镜像
├── backend/Dockerfile          # 后端镜像
├── nginx/                      # 网站入口
│   ├── Dockerfile              # 静态站点
│   ├── Dockerfile.dockerignore # 构建范围
│   ├── default.conf            # 主配置
│   ├── locations.conf          # 路由规则
│   └── html/                   # 错误页面
├── mysql/init/                 # 建库脚本
└── init-permissions.sh         # 目录权限
```

开发配置为数据库、对象存储和静态资源使用独立命名卷。已有环境变更卷名时，请先核对实际挂载并备份，新的空卷不会自动继承原有数据。开发与部署均由 Django 管理媒体，Agent 使用独立的运行目录。不要让不同环境共用同一组宿主机运行目录。启用检索前请按[知识检索与发布](../Agent/docs/features/knowledge.md)准备模型和可用的语料版本。

## 开发环境

首次运行按[快速开始](../README.md#快速开始)准备配置、管理后台、证书和镜像。之后可直接启动并检查状态。

```bash
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.dev.yaml \
  up -d
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.dev.yaml \
  ps
```

### 修改后如何生效

- **访客网站**　Nginx 直接提供静态文件，刷新浏览器即可。
- **管理后台**　在 `admin-frontend/` 重新执行 `npm run build`，或使用 Vite 热更新。
- **Python 服务**　Django 开发服务器自动重载。Agent 源码变更后重启对应服务。新增顶层目录时，检查开发配置中是否已有对应挂载。
- **依赖**　容器内的虚拟环境与宿主机分离。修改依赖或锁文件后，只需重新构建受影响的服务，再执行 `up -d`。

开发环境的宿主机端口为 Django `8001`、Agent `8011`、MySQL `3307`、Redis `6379`、Neo4j `7474/7687` 和 MinIO `9000/9001`。容器之间仍按服务名和容器端口通信。

## 部署环境

### 1. 准备镜像

在构建机执行。示例采用 Compose 默认镜像名。需要固定版本时，同时修改构建标签和根目录 `.env` 中的 `AGENT_IMAGE`、`BACKEND_IMAGE`、`NGINX_IMAGE`。管理后台必须在构建 Nginx 镜像前生成。

```bash
docker build -f docker/agent/Dockerfile \
  -t shaanxi-heritage-agent:latest .
docker build -f docker/backend/Dockerfile \
  -t shaanxi-heritage-backend:latest .
(cd admin-frontend && npm ci &&
  npm run build)
docker build -f docker/nginx/Dockerfile \
  -t shaanxi-heritage-nginx:latest .
```

单独执行 `docker build` 时，Agent 默认包含检索依赖。无需本地检索可以添加 `--build-arg INSTALL_KNOWLEDGE=0`。当前 CI 检查打包输入，不发布业务镜像。

### 2. 配置部署主机

准备与目标域名匹配的证书，放入 `docker/nginx/certs/`。核对三个环境文件、持久化目录和镜像版本。启动时 Django 会执行数据库迁移和静态资源收集，已有环境应提前备份。

默认仅监听 `127.0.0.1:80/443`，HTTP 请求重定向到 HTTPS。使用域名时在根目录 `.env` 设置 `HERITAGE_ALLOWED_HOSTS` 和 `HERITAGE_CSRF_TRUSTED_ORIGINS`，有跨域需求时配置 `HERITAGE_CORS_ALLOWED_ORIGINS`。调整 `HERITAGE_BIND_ADDRESS` 前核对管理入口的网络访问范围。

### 3. 检查并启动

确认部署主机已有目标镜像或可从指定仓库获取。部署配置始终开启登录限流。

```bash
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.deploy.yaml \
  config --quiet
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.deploy.yaml \
  up -d
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.deploy.yaml \
  ps
```

检查 `/health` 与 `/api/v1/health/ready`，再分别访问网站和管理后台。升级时配套备份 MySQL 和 MinIO，以便同时恢复攻略版本与正文。其他数据见[部署拓扑与数据归属](../docs/architecture.md)。
