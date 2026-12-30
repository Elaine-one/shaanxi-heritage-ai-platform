# 业务目录与数据关系

Django 在 MySQL 中维护非遗项目、名录认定、人物、机构、地区、场所、政策和资讯。网站和管理后台通过业务 API 读写这些记录。问答与规划使用已发布的知识版本。

## 项目与认定

项目是详情页、收藏和浏览历史的关联对象。同名项目通过各自的数字主键 `id` 区分，导入时还会核对主键和稳定标识 `public_id` 的对应关系。改名、重新分类或调整展示顺序不改变这两个标识。

同一项目可在不同地区或不同级别入选名录。`Recognition` 分别记录认定名称、编号、公布批次和申报信息。组合筛选要求级别、批次等条件命中同一条认定。首页按项目在国内名录中的最高级别分组，各级名录按入选该级别的项目去重，跨级计数可能重叠。

| 关系 | 读取规则 |
| --- | --- |
| 人物与项目 | `ProjectPerson` 记录参与身份，`Designation` 区分代表性传承人的个人认定与项目认定。 |
| 机构与项目 | `ProjectOrganization` 描述承担的职责。某次认定的保护单位以相应认定记录为准。 |
| 地区与项目 | `ProjectRegion` 保留流布、申报等不同关系。地区筛选按标识去重，同一地区可承担多个角色。 |
| 地点与地图 | `Place` 记录位置性质与精度。地图按项目统计，允许一个项目关联多处位置。区域参考点只用于文化分布展示，路线规划另行确认目的地。 |

首页推荐按位置关联已发布且有封面的项目。未指定的位置自动补齐，优先选择不同类别。撤回项目或移除最后一张图片时释放对应位置，推荐顺序不影响名录排序或知识内容。

## 媒体与知识服务

Django 将项目图片、资讯配图和政策附件存入 `backend/media/`，通过 `Asset` 记录文件摘要、相对路径和大小。项目图片由 `ProjectImage` 关联来源、署名和位置，首图作为封面。游客只能读取已发布内容仍在使用的目录媒体，已登录且有效的管理员可预览草稿资源。Nginx 每次提供文件前都会请求 Django 校验权限。

后台修改、撤回或上传资源时校验内容的 `revision`，调整首页推荐时核对上次读取的位置列表 `previous`。若返回 HTTP 409，先刷新并比对他人的修改。仅编辑草稿或调整推荐位会记录后台修订，公开知识快照仍然有效。

发布、修改或撤回公开内容时，网站按最新状态展示，Django 会移除已配置的旧快照。维护人员需重新导出公开内容，让 Chroma 索引和 Neo4j 图谱从同一份快照分别构建。详见[知识检索与发布](../Agent/docs/features/knowledge.md#语料维护与发布)。

## 目录导入与恢复

| 已有资料 | 使用方式 |
| --- | --- |
| 仅有源码 | [迁移建表](../backend/README.md#本地开发)后可用[管理账号](../backend/README.md#管理账号)维护内容。计划批量导入时，请先导入再编辑 |
| 授权业务包 | `import_catalog` 核对结构化资料、来源和媒体，建立或更新目录基线 |
| 目录备份 ZIP | `catalog_backup restore` 在独立空目录库恢复内容、后台修订和关联媒体 |
| 公开知识快照 | `export_catalog` 导出的已发布内容仅供知识构建，不能还原草稿和媒体文件 |
| 原站数据库与文件 | 按[整站备份与恢复](../docker/README.md#整站备份与恢复)处理账号、社区、用户媒体和规划数据 |

以下 Bash 示例从仓库根目录执行。独立运行时先按[后端说明](../backend/README.md#本地开发)安装依赖、设置连接并完成迁移。已有容器环境可直接使用[一次性后端容器](#在-compose-中执行)。确认数据库、`backend/media/` 和 `AGENT_CATALOG_SNAPSHOT` 都属于同一环境。启用知识服务时，快照路径必须是 Django 和 Agent 共同可见的绝对路径。

### 导入授权业务包

将 `DATASET` 设为资料目录的绝对路径。该目录包含 `categories.json`、`regions.json`、`people.json`、`person-relations.json`、`recognitions.json`、`sources.json`、`media.json`、`news.json`，以及分别存放项目和政策 JSON 文件的 `projects/`、`policies/`。图片和附件位于与资料目录平级的 `media/` 和 `attachments/` 中。导入源的父目录不能包含后端媒体目录。

先执行预检。如需核准概览点、认定或来源范围，在预检和写入时都追加同一份 `--decisions FILE`。字段要求见[导入校验](../backend/heritage_api/management/commands/import_catalog.py)。

```bash
uv run --project backend --no-sync python backend/manage.py import_catalog "${DATASET:?}"
```

预检核对标识、归属、引用和文件摘要。核对各类记录数后，将输出末尾的摘要赋给 `PACKAGE_SHA256`。下面的命令会写入媒体和数据库。

```bash
uv run --project backend --no-sync python backend/manage.py import_catalog \
  "${DATASET:?}" --apply "${PACKAGE_SHA256:?}"
```

写入时还会锁定目录基线并检查目标库。重复导入同一包会保留后台修订。更换业务包时，已有项目、资讯和政策不得被移除或改绑。若后台已修订，先备份并人工合并差异，命令会拒绝直接覆盖。

### 备份和恢复目录

有目录基线后，将 `ARCHIVE` 设为非公开目录下尚不存在的 `.zip` 文件路径。父目录须已创建、可写且位于媒体目录之外。

```bash
uv run --project backend --no-sync python backend/manage.py catalog_backup dump "${ARCHIVE:?}"
```

备份保留草稿、已撤回记录、首页推荐位及仍有关联的目录媒体，排除已替换的旧文件和浏览计数。将原始 ZIP 和输出的摘要分开保管。恢复前切换到独立目标环境，指定已有的 `ARCHIVE` 并预检。

```bash
uv run --project backend --no-sync python backend/manage.py catalog_backup restore "${ARCHIVE:?}"
```

预检验证包内关系、媒体归属和摘要。与备份时的摘要比对一致后，将 ZIP 摘要赋给 `ARCHIVE_SHA256`。写入时要求所有目录相关表为空，且目标媒体根目录中的 `heritage_images/`、`news_images/`、`policy_attachments/` 不存在或为空。

```bash
uv run --project backend --no-sync python backend/manage.py catalog_backup restore \
  "${ARCHIVE:?}" --apply "${ARCHIVE_SHA256:?}"
```

导入或恢复后，核对项目与认定、推荐顺序、图片和附件访问权限，再按[发布流程](../Agent/docs/features/knowledge.md#语料维护与发布)重新生成已启用的知识资产。

### 在 Compose 中执行

常驻服务只共享快照目录，不挂载业务包或备份。已有开发环境可用一次性后端容器执行上述命令。以下示例使用 Linux 宿主机，要求数据库已运行、迁移已完成，且 UID 10001 能读取源文件。`PACKAGE_DIR` 指向只包含本次导入资料和媒体的父目录，示例中资料子目录名为 `dataset`。

```bash
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml \
  run --rm --no-deps -v "${PACKAGE_DIR:?}:/input:ro" backend \
  python manage.py import_catalog /input/dataset
```

备份时将挂载改为专用可写目录 `-v "${BACKUP_DIR:?}:/backup"`，命令改为 `python manage.py catalog_backup dump /backup/catalog.zip`。恢复时将备份目录只读挂载到隔离环境，按上面的预检和摘要确认步骤操作。
