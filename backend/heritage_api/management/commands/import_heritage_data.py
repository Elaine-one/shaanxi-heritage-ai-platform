"""为仍在调用旧导入脚本的部署提供明确的退出原因。"""

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "旧版前端 JS 全量导入已停用。请通过管理后台维护非遗项目。"
    requires_system_checks = []

    def handle(self, *args, **options):
        # 迁移 0014 已移除独立图片表。旧脚本会清空项目并级联删除收藏和浏览记录。
        raise CommandError(self.help)
