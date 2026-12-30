# 访客网站测试

页面测试使用 Node.js 22 内置运行器，通过模拟请求和静态检查验证交互逻辑。无需启动 Django 或构建网站。

## 运行测试

在仓库根目录使用 Bash 执行。第一条命令检查全部单元测试，第二条只检查浏览计数。

```bash
node --test frontend/tests/unit/*.test.cjs
node --test frontend/tests/unit/view-counts.test.cjs
```

## 目录示例

```text
frontend/tests/
└── unit/  # 页面交互与静态资源测试
    ├── view-counts.test.cjs
    ├── planning-draft-sync.test.cjs
    └── report-blocker-copy.test.cjs
```

## 浏览器验证

| 改动范围 | 在浏览器中检查 |
| --- | --- |
| 名录与地图 | 组合筛选、核对匹配数、切换多地分布、检查底图不可用时的列表和详情入口 |
| 非遗小助手 | 在桌面和触屏上检查贴边、隐藏与唤醒，区分关闭和新建对话，核对引用与项目卡片 |
| 登录与社区 | 跨页登录状态、内容可见性、评论或作品提交 |
| 旅行规划 | 断线重连、刷新后消息是否重复、工作稿与时间线是否一致 |
| 攻略 | 切换版本、打开下载文件、检查窄屏显示和打印分页 |

管理后台的组件和表单使用[独立测试环境](../../admin-frontend/README.md#测试与构建)。
