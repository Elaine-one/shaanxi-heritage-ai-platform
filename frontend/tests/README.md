# 访客网站测试

[访客网站](../README.md) · [持续集成](../../.github/workflows/ci.yml)

在仓库根目录使用 Node.js 22 和 Bash 执行。测试使用 Node 内置运行器，无需构建前端或启动 Django。

```bash
node --test frontend/tests/unit/*.test.cjs
```

## 按问题选择测试

| 需要验证的行为 | 测试入口 |
| --- | --- |
| 资讯和政策的重复点击、响应乱序、计数同步 | [浏览量](unit/view-counts.test.cjs) |
| 地图展示和筛选控件 | [地图](unit/heritage-map.test.cjs)、[下拉选项](unit/unified-select.test.cjs) |
| 论坛详情与作品管理 | [帖子详情](unit/forum-detail-surface.test.cjs)、[创作中心](unit/creation-center.test.cjs) |
| 流式消息、历史恢复和工作稿同步 | [事件流](unit/sse-stream.test.cjs)、[记录合并](unit/transcript-merge.test.cjs)、[工作稿](unit/planning-draft-sync.test.cjs) |
| 攻略交付 | [会话状态](unit/report-session.test.cjs)、[下载](unit/report-download.test.cjs) |

只运行一组测试时，将通配符换成文件路径，例如：

```bash
node --test frontend/tests/unit/view-counts.test.cjs
```

单元测试通过替身或静态检查验证页面逻辑。涉及真实 Cookie、地图 SDK、跨页跳转、移动端布局或文件下载的改动，需要在浏览器中再验证对应流程。管理后台使用[独立测试入口](../../admin-frontend/README.md#测试与构建)。
