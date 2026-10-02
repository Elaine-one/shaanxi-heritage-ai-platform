---
name: plan-revision
description: 修改已经存在的行程安排并重新计算工作稿——换掉或增删某一天、某个项目，调整顺序、天数或同行条件。当用户说“换成”“改一下”“删掉第二天”“加上这个地方”“少一天”“重排一下”“不喜欢这个安排”时使用。不用于首次规划（用 travel-planning），不用于制作攻略（用 export-preview），也不用于纯知识问答（用 heritage-knowledge）。
allowed-tools:
  - update_draft
  - edit_working_draft
  - refresh_working_itinerary
  - read_working_draft
  - lookup_travel_location
  - ask_user
metadata:
  version: 2.0.0
---

# 行程修订

## 何时使用

已经存在行程工作稿或候选行程，用户要改动它。首次规划用 `travel-planning`。

## 流程

1. **看清当前版本**。用 `read_working_draft` 读当前工作稿，确认要改的是哪一天、
   哪些条目——不要凭记忆改。
2. **改动落草稿**。用 `update_draft` 记录变更（天数、出行方式、同行人数、预算等
   条件类改动）。用户表达含糊时先问清楚改哪一处、改成什么。
3. **重算**。用 `refresh_working_itinerary` 按新条件重算整条行程；**只动某个条目、
   不重算路线与时段**时用 `edit_working_draft`。
4. **只报变化**。说明改了哪几处、重算后有什么不同；不复述整份行程。

## 边界

- 修改会派生新的工作稿版本；**已接受或已保存的版本保持不变**，不要覆盖它们，
  也不要在没重算的情况下宣称行程已更新。
- 不要把"查询到的建议"说成"已经改过的日程"。
- 改动涉及换主线、跨城或改期时留给用户讨论后再重算。
