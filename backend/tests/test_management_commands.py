"""旧部署脚本应收到可读的错误，且不能触发数据库操作。"""

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase


class LegacyImportTests(SimpleTestCase):
    def test_retired_import_stops_without_database_access(self):
        with self.assertRaisesMessage(CommandError, "已停用"):
            call_command("import_heritage_data")
