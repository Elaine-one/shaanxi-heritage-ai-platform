# Agent 技能（skills）

本目录按生态通行规范维护技能：**每个技能一个目录，内含 `SKILL.md`**（YAML
frontmatter + markdown 正文），可选 `references/`（按需加载的文档）、`assets/`
（模板等产出物）、`scripts/`（可执行脚本，只把输出交给模型，内容不进上下文）。
参照 Claude Code（`.claude/skills/<name>/SKILL.md`）与 DeerFlow
（`skills/public|custom/<name>/SKILL.md`，由 `parser.py`/`loader.py` 扫描）。

## 三级渐进加载

| 级 | 内容 | 何时进入模型上下文 |
|---|---|---|
| 1 | frontmatter 的 `name` + `description` | **始终**（供路由：模型据此决定用哪套技能） |
| 2 | `SKILL.md` 正文 | 模型选定该技能后（`load_skill`） |
| 3 | `references/` `assets/` 里的文件 | 真需要时按需读取；`scripts/` 只输出结果 |

## frontmatter 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `name` | 是 | kebab-case，须与目录名一致 |
| `description` | 是 | **做什么 + 何时用**。只写"做什么"会让技能永远选不中。**上限 256 字符**（见下方守卫）；细节留在正文 |
| `allowed-tools` | 否 | 该技能会调用哪些工具（组合使用，**不是**权限闸门；留空=不限） |
| `metadata.version` | 否 | 该技能的版本 |

## 撰写约定

- 技能是**指令文本**：讲清流程、顺序、判断依据与边界，**调用**既有小工具完成，
  不在技能里造工具、也不用代码固定流程。
- 工具保持单一职责、小而明确；不要写"包办整段流程"的超级工具。
- **复合工具护栏**（deepseek-harness 先例）：若某工具确需多种操作（如
  `edit_working_draft` 的 7 种 operation），必须满足：① 使用条件写进技能
  （"仅当用户明确要求"）；② 模型只供数据不供控制流（操作类型由用户意图决定，
  不是模型自由发挥）；③ 同一响应内的多次修改必须合并为一次原子写入
  （`add_many`），避免 CAS 冲突。不满足这三条的工具应拆分。
- 正文点名**真实工具名**——写了不存在的工具，模型会去调一个不存在的名字。
  `Agent/tests/contract/test_skills_wiring.py` 会逐名校验。
- 正文用祈使句，讲清"为什么"而不只是"做什么"，让模型能在边界情形下自己判断。
- 产出物模板放 `assets/`，长文档放 `references/`，且**只引用一层深**。

## 四技能组合

技能可按任务组合，不是四个互斥运行模式。生成攻略可以同时需要规划/修订与资料核实；只加载当前工作需要的技能，避免把全部流程常驻。

| 技能 | 何时用 | 何时**不**用 |
|---|---|---|
| `travel-planning/` | 需求落稿、直接提出统一活动；可配合攻略生成 | 没有出行意愿的独立咨询 |
| `plan-revision/` | 局部调整活动；需更新报告时再配合 export-preview | 没有修改意图的查看 |
| `heritage-knowledge/` | 非遗知识问答；规划中需要项目事实时也可加载 | 只有查看或下载报告的操作 |
| `export-preview/` | 生成/更新并自动保存攻略，包含报告撰写规格 | 查看已有报告、独立咨询 |

## 目录

| 技能 | 用途 |
|---|---|
| `travel-planning/` | 规划行程：需求落稿 → 事实复用 → 统一活动 |
| `plan-revision/` | 基于实际版本局部修改活动 |
| `heritage-knowledge/` | 非遗知识问答（检索 + 来源） |
| `export-preview/` | 制作/更新攻略并自动保存（含报告撰写规格） |
