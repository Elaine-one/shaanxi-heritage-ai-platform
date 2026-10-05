---
name: export-preview
description: 把当前行程制作成可预览攻略，并在用户确认后保存。报告正文的撰写规格见 references/report-writing-spec.md，需要时再读。
allowed-tools:
  - prepare_travel_report
  - read_working_draft
  - refresh_working_itinerary
metadata:
  version: 3.0.0
---

# 攻略制作与保存

## 何时使用

用户要一份能拿出门的攻略、行程单或报告。**制作攻略是报告动作，与保存分离**。

## 流程

1. **确认版本**。用 `read_working_draft` 确认当前工作稿；条件刚变过（用户改过天数、
   换过项目）时先调 `refresh_working_itinerary` 重算，避免把旧版本的行程写进报告。
2. **制作**。调用 `prepare_travel_report` 生成可预览的攻略。它会补查需要的事实并
   组织表达，但**不重新排程、不暗改已讨论的地点、日期与交通**。
3. **预览**。制作结果是**只读预览，仍处于未保存状态**；提示用户查看，不要在预览后
   宣称"已保存"。
4. **保存由用户发起**。最终保存是用户的显式动作，不要代替用户点击，也不要因为
   用户看过预览就说已经保存。

## 报告正文怎么写

报告正文由撰写模型产出，规格单独成文：**需要时读 `references/report-writing-spec.md`**
（事实与建议的边界、每日导读取舍、天气怎么用、不能编造什么）。对话里不需要复述
那份规格——照着执行即可。

## 边界

- 每次产出都明确标注"未保存 / 已保存"两种状态之一，并给出下一步可选动作。
- 不伪造保存结果；工具缺席时如实说明，不虚构调用。
