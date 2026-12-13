# -*- coding: utf-8 -*-
"""报告渲染基础设施。

生产 :class:`HtmlReportRenderer` 落位本子包（协议 owner 是
``Agent.domain.itinerary.travel_planning.ReportRenderer``）；渲染为纯函数零
IO，输入仅接受 COMMITTED 状态的 ``ItineraryRevision``（防御纵深门）。
"""
