# 旅行助手技能

技能描述完成一类任务时需要考虑的条件和操作顺序。例如调整第二天的活动后，助手可以先检查行程衔接，再根据用户要求更新攻略。

```text
Agent/skills/
├── heritage-knowledge/ # 核实项目资料
│   └── SKILL.md        # 检索与引用
├── travel-planning/    # 安排行程
│   └── SKILL.md        # 规划与核实
├── plan-revision/      # 修改行程
│   └── SKILL.md        # 版本检查
└── export-preview/     # 生成攻略
    ├── SKILL.md        # 编写与保存
    └── references/     # 版式参考
```

## 加载方式

模型先看到名称和简介，选定技能后用 `load_skill` 读取 `SKILL.md`。篇幅较长的规则和范例独立放在 `references/`，需要时再读取。运行时只允许访问登记过的资源。

## 编写与验证

- `name` 与目录名一致，使用小写字母和连字符。`description` 在 256 个字符内说明何时使用这项技能。
- 正文说明判断依据和操作边界。涉及修改时，明确哪些内容需要用户授权，哪些内容应沿用原版本。
- `allowed-tools` 声明相关工具。实际能否调用，由执行器根据当前任务权限决定。
- 可用 `initial-tools` 指定随正文首先披露的子集。模型可在 `load_skill` 中用 `include_tools` 加选，或按返回的 `discoverable` 名称用 `search_tools` 继续发现。未声明子集或委托没有搜索能力时，随正文披露全部获准工具。不会撤回先前已披露的定义。

从仓库根目录使用 Agent 的 Python 环境验证技能名称、加载行为和工具引用。

```bash
python -m pytest Agent/tests/contract/runtime/test_skills_wiring.py -q
```
