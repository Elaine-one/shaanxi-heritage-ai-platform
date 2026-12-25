# 访客网站

[平台总览](../README.md) · [平台架构](../docs/architecture.md) · [功能与界面导览](../docs/features.md) · [业务接口](../backend/README.md) · [智能助手](../Agent/README.md) · [前端测试](tests/README.md)

访客网站使用 HTML、CSS 和原生 JavaScript。每个页面都有独立入口，名录、地图、社区和个人中心共享登录状态、请求封装与交互组件。页面与截图说明见[功能与界面导览](../docs/features.md)。

![非遗地图页面，左侧项目列表与右侧分布地图](../docs/assets/screenshots/heritage-map.jpg)

## 本地预览

按照[整站启动步骤](../README.md#快速开始)启动服务后访问 [https://localhost/](https://localhost/)。访客网站由 Nginx 直接提供静态文件，无需 npm 构建。仅调试 Django 时，可通过 [http://127.0.0.1:8000/](http://127.0.0.1:8000/) 访问开发入口。

直接打开 HTML 文件无法获得同源 API、用户会话和媒体资源。若页面可以打开却没有项目，先检查名录接口是否返回数据，再检查图片请求。数据库迁移只创建表结构。

## 页面与代码

| 场景 | 页面入口 | 相关实现 |
| --- | --- | --- |
| 首页与名录 | [首页](index.html)、[非遗名录](pages/non-heritage-list.html) | [首页数据](js/pages/index.js)、[列表筛选](js/pages/non-heritage-list.js) |
| 地图与详情 | [非遗地图](pages/heritage-map.html)、[项目详情](pages/heritage-detail.html) | [地图、侧栏与详情](js/pages/heritage/) |
| 资讯与政策 | [资讯](pages/news.html)、[政策](pages/policy.html) | [资讯列表](js/pages/news.js)、[政策列表](js/pages/policy.js) |
| 社区与创作 | [论坛](pages/forum.html)、[创作中心](pages/creation-center.html) | [论坛交互](js/pages/forum/)、[作品管理](js/pages/user/creation-center.js) |
| 个人空间 | [个人中心](pages/profile.html) | [个人资料](js/pages/user/profile.js)、[简版规划对话](js/pages/user/compact-planning.js)（保存的计划与攻略在工作台查看） |
| 智能助手 | [对话工作台](pages/agent-workbench.html) | [悬浮问答](js/components/knowledge-assistant.js)、[工作台](js/pages/agent-workbench.js) |
| 登录与账号 | [登录](pages/login.html)、[注册](pages/register.html)、[找回密码](pages/forgot-password.html) | 登录弹窗与身份模块共用同一会话接口 |

悬浮问答由 [knowledge-assistant.js](js/components/knowledge-assistant.js) 在首页、名录、项目详情、地图、资讯、政策、论坛、创作中心、用户创作与个人中心等页面注入，匿名可用。

## 请求与界面状态

业务请求经同源 `/api/` 访问 Django。页面脚本负责组织交互，[请求工具](js/core/api.js)和[身份模块](js/core/auth.js)处理共用逻辑。展示用户发布的富文本时，复用[内容过滤工具](js/core/sanitizer.js)。

工作台通过 `/api/v1/` 访问 Agent。[事件流解析](js/shared/sse-stream.js)处理增量消息，[记录合并](js/shared/transcript-merge.js)协调实时输出与重新加载的会话记录。排查刷新后内容重复时，可先检查这两条路径是否使用了相同的消息标识。

## 验证

使用 Node.js 22，在仓库根目录运行以下命令。更多场景见[测试指南](tests/README.md)。

```bash
node --test frontend/tests/unit/*.test.cjs
```
