# 开发、数据维护与验证

[平台总览](../README.md) · [平台架构与部署](architecture.md) · [功能与界面导览](features.md) · [访客网站](../frontend/README.md) · [管理后台](../admin-frontend/README.md) · [Django](../backend/README.md) · [Agent](../Agent/README.md)

这份指南说明跨模块变更从哪里开始、需要验证哪些边界。文中的人工检查适用于获得授权的开发环境。仓库当前的自动化范围以 [CI 工作流](../.github/workflows/ci.yml)为准。

## 运行环境

选择一种入口完成一次调试，避免把前端、登录会话与 API 分别连到不同的环境。

| 访问对象 | Compose | 独立开发 |
| --- | --- | --- |
| 访客网站 | `https://localhost/` | Django `http://127.0.0.1:8000/` |
| 管理后台 | `https://localhost/vue-admin/` | Vite `http://localhost:3000/vue-admin/` |
| Django | 网关 `/api/`，宿主机调试端口 8001 | `127.0.0.1:8000` |
| Agent | 网关 `/api/v1/`，宿主机调试端口 8011 | `127.0.0.1:8010` |
| MySQL | 容器网络 `mysql:3306`，宿主机 `127.0.0.1:3307` | 使用各服务实际配置的主机与端口 |

**整站部署**使用 [Compose 基础配置](../docker/compose.yaml)和 [Nginx 路由](../docker/nginx/locations.conf)。Nginx 直接提供网站静态文件、管理端构建产物和媒体。对话路由关闭代理缓冲，避免多条 SSE 消息积压后才显示。Compose 的端口绑定面向本机，管理入口还有网络和应用权限限制，不能直接视为公网部署配置。Compose 显式固定 `DJANGO_SETTINGS_MODULE=heritage_project.settings`；`settings_production.py` 不被自动加载，外部若显式使用需自行指定。

**独立开发**时，访客网站可由 Django 提供。此时 `/api/v1/` 经 [Django 同源代理](../backend/heritage_api/api/canonical_proxy.py)到 Agent。管理端 Vite 默认把业务请求转给 8000 端口。用宿主机上的前端连接容器时，应使用宿主机映射端口。

### 登录与权限

规划接口要求登录。登录态由 Django 会话 Cookie 承载，Agent 请求到达后调用 Django 的 `/api/agent-auth/verify/` 校验会话（非安全方法再校验 CSRF），再按用户校验 Thread、Run、计划与报告归属；管理后台的界面守卫不替代 Django 管理 API 的权限检查，Django 内置 `/admin/` 与 `/vue-admin/` 共用同一套账号与会话。站点悬浮问答使用独立的匿名接口路径，不经上述规划会话流程。

跨服务身份与访问校验的时序、转发头白名单与管理面访问限制见[平台架构与部署](architecture.md#跨服务身份与访问校验)。

## 数据更新

### 项目资料与知识资产

```mermaid
flowchart TB
    accTitle: 业务名录、公开语料与知识图谱的数据来源
    accDescr: 管理后台通过 Django 业务接口写入 MySQL 业务库，业务库同时支撑名录与详情展示。语料与图谱由独立维护命令从业务库同步到 Chroma 索引与 Neo4j；已发布语料供站点问答与智能规划引用，图谱与外部在线查询供智能规划使用。
    editor["管理后台"] --> django["Django 业务接口"]
    django --> db[("MySQL 业务库")]
    db --> site["名录与项目详情"]
    db --> corpus["人工同步语料<br/>选取字段 · 切块 · 建索引"]
    db --> graphsync["人工同步关系<br/>项目 · 地区 · 传承关系"]
    corpus --> idx[("Chroma 索引")]
    corpus --> rev[("语料版本与发布记录")]
    graphsync --> neo[("Neo4j 图谱")]
    idx --> read["已发布语料检索"]
    rev --> read
    read --> qa["站点问答"]
    read --> plan["智能规划"]
    neo --> plan
    online["在线查询<br/>时刻 · 交通 · 预约条件"] --> plan
```

更新名录时，通过后台表单修改业务字段，保存后页面按业务数据展示。语料和图谱由独立维护命令同步，网站保存操作不会触发整库重建。语料发布与下架在下一次 Agent 装配（重启）后生效；索引重建期间在线检索可能短暂不可用，维护前先看[知识能力说明](../Agent/docs/features/knowledge.md#语料维护与发布)。

| 问题 | 优先核对 | 不应据此推断 |
| --- | --- | --- |
| 详情页已更新，问答仍引用旧资料 | 业务来源、语料发布版本、索引集合、返回来源 | 重新启动服务就会重新导入数据 |
| 问答能找到项目，规划查不到关联 | 图谱同步记录、查询条件、项目标识 | 语料命中等同于存在图谱关系 |
| 项目附近有场馆 | 地点精度、活动日期、场次与预约信息 | 项目入选名录就代表当天可参与 |
| 工作稿已改，下载内容仍是旧版 | 工作修订号、对应报告和下载的成果标识 | 最近一次聊天等同于已发布报告 |

维护前检查授权范围、数据源和目标实例。先看[语料与图谱预览](../Agent/README.md#知识查询与人工维护)，再决定是否执行写入。恢复前先确认[资产与备份条件](../Agent/data/README.md)。避免在正在提供查询的目录上直接试验重建。

### 用户内容与管理

访客网站的[创作中心](../frontend/pages/creation-center.html)和[论坛](../frontend/pages/forum.html)分别使用[作品模型](../backend/heritage_api/models/creation.py)和[论坛模型](../backend/heritage_api/models/forum.py)。管理人员通过[作品审核](../admin-frontend/src/views/creation/)与[社区管理](../admin-frontend/src/views/forum/)处理内容。验证涉及可见性或权限的变更时，分别检查作者、其他用户、未登录访客与管理人员看到的结果，不能仅检查管理端按钮是否隐藏。

## 变更与验证

下面是建议的开发顺序。图中展示四个测试任务；当前 GitHub Actions 还会单独检查 Compose 配置和镜像输入。

```mermaid
flowchart TB
    accTitle: 从局部修改到集成验证
    accDescr: 开发从明确预期行为与失败场景开始，定位调用方、接口与数据所有者后更新实现、测试和文档并在本地复测；创建 PR 或推送到 main/develop 后由 GitHub Actions 并行运行 Agent、Django、访客网站与管理后台测试，再人工核对受影响的集成路径。
    scope["明确预期行为与失败场景"] --> contract["定位调用方、接口与数据所有者"]
    contract --> local["更新实现、测试和文档<br/>在本地复现并复测"]
    local --> trigger["创建 PR 或推送到 main / develop"]
    subgraph ci["GitHub Actions · 并行任务"]
        agent["Agent<br/>默认测试集"]
        django["Django 测试<br/>SQLite 内存库"]
        web["访客网站<br/>Node 单测"]
        admin["管理后台<br/>单测与构建"]
    end
    trigger --> agent & django & web & admin
    agent & django & web & admin --> review["人工核对受影响的集成路径"]
```

### 按修改范围选择检查

| 修改范围 | 先验证 | 还需要检查 |
| --- | --- | --- |
| 名录字段、查询或展示规则 | [字段展示测试](../backend/tests/test_heritage_serialization.py) | 名录与详情一致性、检索来源、管理端表单 |
| 登录与会话 | [身份验证](../backend/tests/test_agent_auth_verify.py) | [跨服务测试](../backend/README.md#跨服务测试)、不同用户之间的资源隔离 |
| 对话、工具或恢复 | [Agent 测试分层](../Agent/tests/README.md#测试分层) | 断开订阅后恢复、用户取消、重复提交及失败后的回执 |
| 访客页面或管理后台 | [访客单测](../frontend/tests/README.md)、[管理端测试与构建](../admin-frontend/README.md#测试与构建) | 浏览器中的路由、刷新、登录和窄屏展示 |
| 数据结构 | 审查迁移计划及受影响的读写路径 | 在隔离数据上验证升级与恢复，保留执行前备份 |
| 文档或配置 | 从各文档声明的目录核对命令、链接和示例 | 用空配置副本检查 Compose，确认没有写入私人路径或凭据 |

### 维护脚本

根 `scripts/` 是本地维护或诊断工具，不被服务运行链路加载，也不由默认 pytest 门禁收集：

| 脚本 | 用途 | 依赖/说明 |
| --- | --- | --- |
| `scripts/harness_test_mysql.py` | 创建/停止带身份 marker 的隔离 MySQL 测试实例 | 依赖 pymysql；数据目录保留备查 |
| `scripts/generate-local-cert.sh` | 生成本地 Nginx 自签证书 | 依赖 openssl；CI 校验生成行为 |
| `scripts/harness_search_diagnostic.py` | 诊断网页搜索请求/响应边界 | 依赖 httpx 与 Agent 环境 |
| `scripts/extract_and_import_inheritors.py` | 从本地数据包提取传承人并导入 Neo4j | 依赖本地 `data/` 与 Agent 环境 |
| `scripts/llm_verify_inheritors.py` | 用模型补全传承人提取，人工审核后导入 | 依赖 Agent 模型配置与本地数据 |
| `scripts/match_dynasties.py` | 朝代规则初筛与模型复核，写入 Neo4j | 依赖 Agent 环境与本地数据 |
| `scripts/test_inheritor_parser.py` | 人工验证传承人正则解析器 | 本地数据辅助，不属于 pytest 默认门 |

`Agent/scripts/` 是另一套显式维护命令（语料/图谱同步、审计等），运行留痕共用
`Agent/observability/ops_log.py`。两类脚本都会写入或检查本地数据资产，执行前先确认目标实例与授权范围。

### 自动检查之外

CI 使用 Python 3.11 和 Node.js 22。Agent 任务安装向量索引测试依赖，未配置本地模型的环境不能据此证明真实嵌入质量。Django 默认使用内存数据库，另有需要组合环境的跨服务测试。当前工作流未自动部署，也不验证生产数据、在线地图、真实模型效果或完整浏览器旅程。

在隔离环境验证整站时，依次确认网关和健康接口、匿名浏览、登录与用户隔离、内容审核、站点问答、规划暂停与继续、报告版本及下载。未配置知识资产时应检查明确的不可用提示。需要真实模型或第三方服务的步骤单独记录环境和费用，未执行的步骤保留为未验证。

## 故障定位

| 现象 | 检查顺序 |
| --- | --- |
| 管理页面空白或刷新后 404 | 核对 Vite 的 `base`、构建输出、挂载目录与 Nginx 回退路由 |
| 登录成功但规划拒绝请求 | 核对登录和请求的站点来源、会话 Cookie、CSRF 与 Django 身份地址，再检查会话归属 |
| 对话长时间没有增量输出 | 检查是否命中 `/api/v1/`、代理缓冲、事件订阅和当前执行状态 |
| 问答没有出处 | 区分普通对话、资料不足、检索服务故障，再检查发布版本和证据范围 |
| 业务网站正常，Agent 不可用 | 分别查看 `/health`、`/api/v1/health/live`、`/api/v1/health/ready`，再检查上游服务与模型配置 |

反馈问题时保留可复现的操作、预期与实际结果，以及脱敏后的错误类型。不要附带会话凭据、原始聊天记录、私人图片或数据库备份。
