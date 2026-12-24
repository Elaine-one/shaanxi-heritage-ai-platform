# -*- coding: utf-8 -*-
"""基础设施层。

生产持久化 backend 与组合根落点。依赖方向：
``infrastructure → core.contracts + threads + domain + runtime + knowledge``，
单向（runtime 例外边以架构守卫白名单精确锁定）；不使用 Django ORM。
"""
