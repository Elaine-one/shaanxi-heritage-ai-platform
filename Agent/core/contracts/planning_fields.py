"""规划工具回执与用户展示共用的字段名称。字段校验和业务规则由规划领域维护。"""
from collections.abc import Mapping
from types import MappingProxyType

FIELD_LABELS: Mapping[str, str] = MappingProxyType({
    "time_windows": "每日限定时段",
    "self_arranged": "自行解决事项",
    "experience_request": "具体体验意向",
    "departure_location": "出发地",
    "destination": "目的地",
    "travel_days": "行程天数",
    "travel_mode": "出行方式",
    "budget_range": "全程总预算范围",
    "companion_group": "同行人群",
    "budget_tier": "预算档位",
    "companion_count": "同行人数",
    "pace": "节奏偏好",
    "interests": "主题偏好",
    "heritage_interests": "具体非遗项目兴趣",
    "special_requests": "特殊限制",
    "plan_date": "出发日期",
})
