# -*- coding: utf-8 -*-
"""行程领域（契约值对象、生成引擎、质量门与局部规则）。

- ``travel_planning``：契约层——值对象、provider 协议与候选 payload 序列化；
- ``travel_planner_engine``：排程引擎（可注入模型分日回调；未注入时使用
  确定性回退）；
- ``itinerary_quality`` / ``travel_load`` / ``day_allocation`` / ``model_day_plan``：
  路线事实一致性、每日交通负荷、分日策略与模型分日输出的结构守卫；
- ``return_planning`` / ``route_focus`` / ``location_disambiguation``：
  返程、主线选择与地点消歧。
"""
