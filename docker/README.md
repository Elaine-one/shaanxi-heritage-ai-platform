# Docker 与运行环境

[平台总览](../README.md) · [平台架构与部署](../docs/architecture.md) · [工程指南](../docs/engineering.md)

本目录把**开发环境**和**部署环境**分开，避免把源码挂载带进部署，也避免为了改一行代码重建 Agent 镜像。容器拓扑、Nginx 路由表与管理面访问限制见[平台架构与部署](../docs/architecture.md#部署拓扑)。

## 文件布局

```text
docker/compose.yaml          共享基础：服务、依赖、健康检查、数据卷；只引用镜像，不挂源码、不开调试端口
docker/compose.dev.yaml      开发叠加：复用运行时镜像、源码 bind mount、调试端口、宿主前端挂载
docker/compose.deploy.yaml   部署叠加：镜像运行、restart: always、仅暴露 nginx 80/443
docker/
  agent/Dockerfile           Agent 运行时镜像（依赖层可按锁文件缓存）
  backend/Dockerfile         Django 运行时镜像
  nginx/
    Dockerfile               生产 nginx 镜像：烘入配置、访客前端、错误页、管理端构建产物
    Dockerfile.dockerignore  nginx 构建上下文白名单
    default.conf             nginx 主配置
    locations.conf           路由规则
    html/50x.html            Nginx 错误页（对外 /50x.html）
    certs/                   本地自签证书（运行时只读挂载）
  mysql/init/                首次建库脚本
  init-permissions.sh        启动前准备可写目录属主
```

说明：MinIO 使用官方镜像与命名卷 `shaanxi-heritage_minio-data`，没有自定义配置文件；
`heritage-reports` bucket 由 Agent 首次使用时创建，报告对象保存在该卷中，不在仓库目录内。

## 开发环境

以下 Compose 命令均从仓库根目录执行；`--project-directory .` 将配置文件中的相对路径和根目录 `.env` 保持为项目根目录。

开发态是混合模式：所有服务复用本机构建的运行时镜像，Agent / Backend 源码通过 bind mount 挂入容器，nginx 挂载宿主前端与配置。源码改动复用运行时镜像。

```bash
(cd admin-frontend && npm ci && npm run build)
bash scripts/generate-local-cert.sh
# 首次准备或依赖变更时构建，复用本机缓存；日常启动跳过此步
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml build agent backend
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml up
```

- Agent 源码按子目录挂载到 `/app/Agent/...`，保留镜像内 `/app/Agent/.venv`，源码改动不需要重建镜像。
- Backend 源码按 `manage.py` / `heritage_project` / `heritage_api` 挂载，保留镜像内 `/app/backend/.venv`。
- nginx 使用官方 `nginx:1.27-alpine`，宿主 `frontend/`、nginx 配置、错误页、管理端构建产物以只读方式挂载，改前端刷新即可见。
- 仅开发叠加暴露 MySQL `3307`、Redis `6379`、Neo4j `7474/7687`、MinIO `9000/9001`、Agent `8011`、Backend `8001`。
- 修改 Python 依赖（`pyproject.toml` / `uv.lock`）后需要重建对应运行时镜像；仅改源码不需要重建镜像（Agent 需重启容器，Backend 由 runserver 自动重载）。新增 Agent 顶层模块目录时需同步 `compose.dev.yaml` 挂载列表。

## 部署环境

部署态只使用不可变镜像，不挂载任何源码，也不暴露数据库/Agent/Backend 调试端口。

```bash
# 先在 CI 或构建机构建并推送带版本 tag 的镜像
docker build -f docker/agent/Dockerfile -t shaanxi-heritage-agent:latest .
docker build -f docker/backend/Dockerfile -t shaanxi-heritage-backend:latest .
(cd admin-frontend && npm ci && npm run build)
docker build -f docker/nginx/Dockerfile -t shaanxi-heritage-nginx:latest .

# 服务器上只拉镜像并启动
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.deploy.yaml up -d
```

- 镜像可通过 `AGENT_IMAGE`、`BACKEND_IMAGE`、`NGINX_IMAGE` 固定到具体版本 tag，避免服务器上漂移。
- 对外使用域名时，在根 `.env` 中设置 `HERITAGE_ALLOWED_HOSTS` 和 `HERITAGE_CSRF_TRUSTED_ORIGINS`；有跨站调用时再设置 `HERITAGE_CORS_ALLOWED_ORIGINS`。部署叠加始终开启登录限流。
- `docker/nginx/Dockerfile` 需要 `backend/admin_static/` 已由管理端构建生成；仓库不提交该构建产物。
- 运行时仅挂载证书、数据目录、日志和 `backend-staticfiles` 卷；nginx 配置、访客前端、错误页、管理端静态资源都在镜像内。
- 部署默认只绑定 `127.0.0.1:80/443`；如需对外监听，设置 `HERITAGE_BIND_ADDRESS=0.0.0.0`，并自行配置防火墙/反向代理。

## 构建与传输

日常开发使用本地镜像和源码挂载。只有首次准备、依赖变更或制作发布版本时才构建，
默认复用已有基础镜像与构建缓存。CI 运行测试和打包输入检查，不发布完整业务镜像。
部署使用带版本标识的镜像，更新时只传输变化层。

新报告正文写入私有 MinIO，数据库记录对象位置、摘要、版本和可编辑章节。
上传或校验失败时不发布新版本，上一版仍可读取。
部署升级时须同时更新报告读写服务，并备份 MySQL 与 MinIO。
