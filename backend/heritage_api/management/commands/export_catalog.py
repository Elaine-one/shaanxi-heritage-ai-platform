"""Export the public read model, with no private user or administrative fields."""
import json
import os
from hashlib import sha256
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from heritage_api import models as m
from heritage_api.services.catalog import detail, directory, projects


class Command(BaseCommand):
    help = '将当前已发布内容导出给本机知识构建器'

    @transaction.atomic
    def handle(self, *args, **options):
        dest = os.environ.get('AGENT_CATALOG_SNAPSHOT')
        if not dest or not Path(dest).is_absolute():
            raise CommandError('请指定绝对路径 AGENT_CATALOG_SNAPSHOT')
        path = Path(dest)
        m.CatalogRelease.objects.select_for_update().get(pk=1)
        refs = directory()
        payload = {'version': 1, 'projects': [detail(x, refs) for x in projects(True).filter(is_active=True)]}
        for model, key in [(m.News, 'news'), (m.Policy, 'policies')]:
            payload[key] = [
                dict(id=x.id, title=x.title, summary=x.summary or '', content=x.content,
                     publish_date=x.publish_date.isoformat(), source_url=x.source_url or '')
                for x in model.objects.filter(is_active=True).order_by('pk')]
        payload['digest'] = sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(path)
        self.stdout.write(payload['digest'])
