# -*- coding: utf-8 -*-
"""全仓默认分页器：支持客户端 ``page_size`` 并设置上限。

此前全局默认 ``PageNumberPagination`` 不开放 ``page_size`` 查询参数——
前端（如创作列表 ``?page_size=10``）传了也被静默忽略，按固定 12 条分页，
造成翻页起始错位丢数据。此处分页器显式开放该参数并封顶，未传时行为
与旧口径一致（12 条/页）。
"""
from rest_framework.pagination import PageNumberPagination


class BoundedPageNumberPagination(PageNumberPagination):
    page_size = 12
    page_size_query_param = 'page_size'
    max_page_size = 50
