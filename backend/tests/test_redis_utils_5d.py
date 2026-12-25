# -*- coding: utf-8 -*-
"""Redis 客户端故障预算回归：禁用 redis-py 默认 10 次重试。"""
from unittest import mock

from django.test import SimpleTestCase, override_settings

from heritage_api.redis_utils import RedisClient


class RedisClientBudgetTests(SimpleTestCase):
    @override_settings(REDIS_HOST='127.0.0.1', REDIS_PORT=6379, REDIS_PASSWORD='', REDIS_DB=0)
    def test_connect_uses_bounded_timeout_and_zero_retry(self):
        captured = {}

        class FakeRedis:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def ping(self):
                return True

        with mock.patch('heritage_api.redis_utils.redis.Redis', FakeRedis):
            client = RedisClient()
            client._connect()
        self.assertEqual(captured['retry']._retries, 0)
        self.assertLessEqual(captured['socket_connect_timeout'], 2)
        self.assertLessEqual(captured['socket_timeout'], 2)
        self.assertFalse(captured['retry_on_timeout'])

    def test_unavailable_client_fails_closed(self):
        client = RedisClient()
        fake = mock.Mock()
        fake.ping.side_effect = RuntimeError('down')
        client.redis_client = fake
        self.assertFalse(client.is_available())
        status = client.check_rate_limit('login', '127.0.0.1', 10, 60)
        self.assertFalse(status['allowed'])
        self.assertTrue(status.get('unavailable'))
