# 功能与界面导览

[平台总览](../README.md) · [平台架构与部署](architecture.md) · [工程指南](engineering.md) · [访客网站](../frontend/README.md) · [管理后台](../admin-frontend/README.md)

本文按访客与管理员的使用路径介绍平台页面和智能助手。截图来自本地运行环境，使用本地开发数据。

![系统功能模块图](assets/diagrams/architecture/features.svg)

## 平台首页

![平台首页，展示非遗项目卡片与顶部导航](assets/screenshots/home.jpg)

首页展示特色非遗项目与平台导航，可进入相关政策、资讯、名录、论坛、地图、用户创作与智能助手。入口文件为 [index.html](../frontend/index.html)。

## 非遗名录与项目详情

![非遗名录页面，包含级别、类别、地区筛选与项目卡片](assets/screenshots/heritage-list.jpg)

名录支持按级别、类别与地区筛选，展示项目数量、类别与地区统计，并提供关键词搜索。

![安塞腰鼓项目详情页](assets/screenshots/heritage-detail.jpg)

项目详情页展示项目图片、级别、类别、地区，以及历史渊源、技艺特色、文化价值与保护传承资料；登录后可收藏项目。页面入口为 [non-heritage-list.html](../frontend/pages/non-heritage-list.html) 与 [heritage-detail.html](../frontend/pages/heritage-detail.html)。

## 非遗地图

![非遗地图页面，左侧为项目列表与筛选，右侧为分布地图](assets/screenshots/heritage-map.jpg)

地图页面按陕西省行政区展示项目分布，支持级别与类别筛选、地图缩放与列表联动；地图服务需要配置有效的地图密钥。入口文件为 [heritage-map.html](../frontend/pages/heritage-map.html)。

## 资讯与政策

资讯与政策页面分别展示非遗动态、保护政策与法规文件，支持分类筛选与关键词搜索。入口文件为 [news.html](../frontend/pages/news.html) 与 [policy.html](../frontend/pages/policy.html)。

## 社区与创作

社区与创作页面位于 [forum.html](../frontend/pages/forum.html)、[forum-post.html](../frontend/pages/forum-post.html)、[user-creation.html](../frontend/pages/user-creation.html) 与 [creation-center.html](../frontend/pages/creation-center.html)，提供帖子发布与评论、点赞收藏、关注用户、举报，以及作品发布、作品评论与个人创作管理。相关页面依赖社区与作品数据，因此未纳入页面预览截图。

## 个人中心

[profile.html](../frontend/pages/profile.html) 汇总个人资料、收藏与浏览记录，并提供简版智能规划对话入口；保存的旅行计划与攻略列表在[完整工作台](../frontend/pages/agent-workbench.html)查看。登录后可使用。

## 智能问答

![悬浮非遗问答面板局部，展示对安塞腰鼓表演形式的回答、引用标记与出处入口](assets/screenshots/knowledge-assistant.jpg)

悬浮助手出现在首页、名录、项目详情、地图、资讯、政策、论坛、创作中心与个人中心等页面的右下角。访客无需登录即可提问，结果分为三种：

- 有公开语料依据时作答，正文附来源编号，并可展开查看出处；
- 资料不足时明确说明无法从已发布语料确认，不编造来源；
- 一般对话不附非遗来源。

回答按 Markdown 展示段落、列表、小标题与重点，引用标记可点击定位到出处列表；简单问题保持简洁回答，不强制固定结构。

问答在一次请求内完成检索与作答，不创建规划会话，也不会保存为旅行计划；切换页面后只保留当前页面最近几轮对话。接口与检索说明见 [知识能力](../Agent/docs/features/knowledge.md)。

## 智能旅行规划

![智能旅行规划工作台局部，展示对话中的攻略卡片与右侧行程时间线](assets/screenshots/agent-workbench.jpg)

登录后可从个人中心的「智能规划」直接对话，或打开完整工作台（[agent-workbench.html](../frontend/pages/agent-workbench.html)）。规划过程包括：

1. 模型通过结构化提问收集出行日期、出发地、交通方式、预算与兴趣等条件，关键条件需用户明确给出；
2. 在工作稿中逐步安排活动、交通与住宿，并对地点、路线耗时与班次证据进行检查；
3. 条件满足后生成攻略并保存版本，可查看历史版本与下载 HTML。

工作台展示当前会话的规划时间线、攻略卡片与「我的规划」列表；流程与数据关系见 [智能规划与报告交付](../Agent/docs/features/planning.md)。

### 攻略报告

![攻略报告局部，展示行程概览、日期信息与每日路线](assets/screenshots/planning-report.jpg)

攻略以独立 HTML 页面呈现，包含行程概览、每日安排、住宿、预算、出发前清单与出发前确认。信息不足或未核实的项目会在报告中如实标注（如“部分安排待补齐”“信息待核实”），不把推测写成已确认安排。报告正文保存在对象存储中，数据库记录版本与内容哈希。

## 管理后台

![管理后台非遗项目管理区域，展示筛选条件与项目档案列表](assets/screenshots/admin-heritage.jpg)

管理后台入口为 `/vue-admin/`，使用 Vue 3 与 Element Plus，提供仪表盘、非遗项目、新闻资讯、政策法规、论坛管理（帖子、标签、公告、规则、举报）、创作管理与用户管理。登录需要具备管理权限的账号；界面路由守卫只负责页面跳转，实际权限由 Django 管理 API 校验。Django 内置的 `/admin/` 仍可用于超级管理员维护数据，两者使用同一套会话。

用户管理采用**禁用/启用**而非物理删号：禁用会撤销该用户既有会话并对外隐藏其资料、创作、帖子、评论与相关媒体，内部业务数据、媒体文件与 Agent 会话/规划/报告/长期记忆继续保留；恢复账号不会改变原有内容审核/发布状态，原本已下架或草稿内容不会因恢复而公开。用户名与邮箱在禁用期间继续保留占用。

## 预留栏目

顶部导航中的「传承人风采」是预留栏目入口，当前尚未建设对应页面与数据。它与已实现功能分开标注，不代表现有能力。

## 截图说明

- 截图均来自本地运行的站点，未修改页面内容或拼造界面。首页、名录、项目详情与地图使用 1440×900 完整视口展示整体布局；智能问答、工作台、攻略报告与管理后台截取具有代表性的局部区域，突出功能与结果。
- 截图使用本地开发数据；管理后台截图使用临时演示管理员账号，未包含真实用户姓名、邮箱、Token 或内部地址。
- 工作台与攻略报告截图来自本地开发环境中演示账号的规划数据，不包含真实用户姓名、邮箱或私人信息。
