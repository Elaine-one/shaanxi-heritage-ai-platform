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
├── agent/Dockerfile            # Agent 镜像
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

## 数据目录与初始化

开发配置为 MySQL、Neo4j、MinIO 和静态资源使用独立命名卷。切换卷名不会迁入旧数据。开发和部署都从项目根目录挂载以下路径，在同一主机运行多套环境时，请分别准备项目目录、项目名和可用端口。

| 宿主机路径 | 容器内的用途 |
| --- | --- |
| `backend/media/` | Django 写入目录图片、政策附件和用户上传，Nginx 只读 |
| `data/snapshot/` | Django 向 `/catalog/published.json` 导出公开快照，Agent 只读 |
| `Agent/data/` | 模型、Chroma 索引、执行检查点和其他运行文件 |
| `data/backups/` | 初始化容器准备目录权限，常驻应用不挂载备份或原始业务包 |

首次启动前，确认挂载路径指向目标环境。一次性服务 `init-permissions` 为 UID 10001 准备写权限，会递归调整媒体、运行文件、快照和日志等目录的属主。已有模型和索引需另行核对读写权限。

1. **新环境**　空 MySQL 卷首次启动时运行[建库脚本](mysql/init/01-databases.sh)，创建业务库和 Agent 库。Django 启动时执行迁移和静态资源收集。更新根目录 `.env` 中的口令不会同步修改已有库中的账号。
2. **旧库升级**　升级前先[备份整站](#整站备份与恢复)。若旧库尚未应用 `0021_catalog` 且存在项目、资讯或政策，自动迁移会中止。请按[后端迁移说明](../backend/README.md#本地开发)准备独立新库。
3. **业务资料与知识检索**　新库可先保留 Agent 模板中三项语料配置的注释，完成[目录导入与恢复](../docs/data-design.md#目录导入与恢复)后再[发布知识](../Agent/docs/features/knowledge.md#语料维护与发布)。构建参数 `INSTALL_KNOWLEDGE` 只控制检索依赖的安装，模型和索引需单独准备。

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
- **环境变量**　修改环境文件后，按上面的 Compose 命令重新执行 `up -d`，使受影响的容器按新配置创建。仅重启原容器会沿用原有环境变量。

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

在 `docker/nginx/certs/` 放置与目标域名匹配的证书链 `fullchain.pem` 和私钥 `privkey.pem`。核对[三个环境文件](../README.md#快速开始)、持久化目录和镜像版本。Compose 明确注入的变量优先于应用目录内的环境文件。

默认仅监听 `127.0.0.1:80/443`，HTTP 请求重定向到 HTTPS。使用域名时，在[根目录配置](../.env.example)中设置以下变量。

- `HERITAGE_ALLOWED_HOSTS` 包含站点域名，并保留内部身份校验使用的 `backend` 和 Django 健康检查使用的 `127.0.0.1`。健康检查失败会阻止 Nginx 启动。
- `HERITAGE_FRONTEND_URL` 填写浏览器访问的站点地址，供密码重置链接等使用。`HERITAGE_CSRF_TRUSTED_ORIGINS` 填写可信来源，包含协议及非默认端口。需要跨域访问时另配 `HERITAGE_CORS_ALLOWED_ORIGINS`。
- 调整 `HERITAGE_BIND_ADDRESS` 前核对防火墙、上游代理和管理入口的访问范围。Docker 网关地址可能掩盖外部请求的真实来源。

默认初始化脚本给同一个 MySQL 应用账号授予两个库的权限，Compose 也将 Neo4j 初始化账号和 MinIO 根账号用于 Agent。对外部署前应核对实际授权范围，按需分离在线和维护凭据。仅修改 `Agent/.env` 无法覆盖 [Compose 注入的连接参数](compose.yaml)。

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

`config --quiet` 只检查配置解析。启动后检查 `/health` 与 `/api/v1/health/ready`，分别确认 Django 响应和 Agent 的 MySQL 依赖就绪。再访问网站和管理后台，按启用的能力检查登录、媒体、检索引用、图谱查询和攻略下载。

## 整站备份与恢复

升级或迁移主机前，先确认实际使用的卷和绑定目录，暂停写入并让进行中的任务结束。保留一致的恢复点，记录镜像版本和挂载关系，将配置、凭据和证书单独安全保存。

| 恢复范围 | 需配套保留的内容 |
| --- | --- |
| 账号、业务和社区 | `heritage_db` 与 `backend/media/`，包含用户上传和目录媒体 |
| 对话、行程与攻略 | `heritage_agent_v1`、`Agent/data/runtime/` 和 MinIO。报告版本、编辑内容与 HTML 正文分开保存 |
| 知识服务 | 公开快照、嵌入模型、Chroma 索引与 Neo4j 数据，核对其与语料发布记录的版本关系 |

先在隔离环境恢复并核对媒体访问、对话归属与新旧攻略下载。若业务目录或知识版本无法对应，重新导出已发布内容并按[知识维护说明](../Agent/docs/features/knowledge.md#语料维护与发布)更新启用的知识服务。仅需迁移目录内容时，可使用[目录备份](../docs/data-design.md#目录导入与恢复)，其范围不含账号、用户媒体和规划数据。
