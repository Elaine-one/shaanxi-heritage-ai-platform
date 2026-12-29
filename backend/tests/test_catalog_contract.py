"""公开目录与管理端的联合契约。"""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIClient

from heritage_api import models as m
from heritage_api.services.catalog import public_asset, validate_listing_year


class CatalogContractTests(TestCase):
    def setUp(self):
        self.project = m.Heritage.objects.create(public_id='item_1', name='项目甲', category='音乐',
                                                 level='国家级', description='简介')
        self.url = f'/api/admin/items/{self.project.pk}/'
        m.CatalogRelease.objects.create(pk=1, digest='a' * 64)
        for i, (level, batch) in enumerate([('国家级', 3), ('省级', 1), ('省级', 2)]):
            m.Recognition.objects.create(pk=f'rec_{i}', project=self.project, level=level, batch=batch, name='认定')
        m.Heritage.objects.create(name='未公开', is_active=False)
        self.api = APIClient()

    def test_favorite_pages_break_ties_consistently(self):
        user = get_user_model().objects.create(username='reader')
        self.api.force_authenticate(user)
        other = m.Heritage.objects.create(name=self.project.name)
        first = m.UserFavorite.objects.create(user=user, heritage=self.project)
        second = m.UserFavorite.objects.create(user=user, heritage=other)
        m.UserFavorite.objects.filter(pk=second.pk).update(created_at=first.created_at)
        for sort in ('name-asc', 'name-desc', 'date-asc', 'date-desc'):
            with self.subTest(sort=sort):
                rows = [self.api.get('/api/favorites/', {'sort': sort, 'page_size': 1, 'page': i})
                        .json()['results'][0]['id'] for i in (1, 2)]
                expected = [first.pk, second.pk]
                self.assertEqual(rows, expected if sort.endswith('asc') else expected[::-1])

    def test_news_artwork_is_only_a_list_fallback_for_one_public_project(self):
        news = m.News.objects.create(title='资讯', publish_date='2025-03-01')
        hidden = m.Heritage.objects.get(is_active=False)
        news.projects.add(self.project, hidden)
        source = m.Source.objects.create(pk='src', title='来源', url='https://example.org/')
        for project in (self.project, hidden):
            asset = m.Asset.objects.create(pk=str(project.pk), path=f'heritage_images/{project.pk}.jpg', size=100)
            m.ProjectImage.objects.create(pk=str(project.pk), position=0, asset=asset, project=project, source=source)

        def listed():
            return self.api.get('/api/news/').json()['results'][0]

        row = listed()
        self.assertFalse(row['image_url'])
        self.assertEqual(row['illustration'], {'project': self.project.name, 'url': self.project.main_image_url})
        self.assertNotIn('illustration', self.api.get(f'/api/news/{news.pk}/').json())
        hidden.is_active = True
        hidden.save()
        self.assertNotIn('illustration', listed())
        news.projects.remove(hidden)
        news.cover_asset = m.Asset.objects.create(pk='cover', path='news_images/cover.jpg', size=100)
        news.save()
        self.assertEqual(listed()['image_url'], news.cover_asset.url)
        self.assertNotIn('illustration', listed())

    def test_counts_and_filters_match_the_same_recognition(self):
        stats = self.api.get('/api/items/stats/').json()
        self.assertEqual(stats['total'], 1)
        self.assertIn({'level': '省级', 'count': 1}, stats['listed'])
        self.assertIn({'level': '省级', 'count': 0}, stats['by_level'])
        for batch, count in [(1, 1), (3, 0), ('x', 0)]:
            response = self.api.get('/api/items/', {'level': '省级', 'batch': batch})
            self.assertEqual(response.json()['count'], count)

    def test_publication_batch_is_independent_of_extension_title(self):
        self.assertTrue(validate_listing_year('国家级', 2008, 2))
        self.assertTrue(validate_listing_year('省级', 2008, 1))
        for invalid in (1, 0, True, '2'):
            self.assertFalse(validate_listing_year('国家级', 2008, invalid))

    def test_area_roles_do_not_duplicate_ids_or_infer_distribution_from_notes(self):
        m.Region.objects.create(pk='city', name='甲市', parent_name='陕西省')
        area = m.Region.objects.create(pk='county', name='乙县', parent_name='陕西省甲市')
        for role, distribution in [('非流布地认定依据', False), ('主要传承地', True)]:
            m.ProjectRegion.objects.create(project=self.project, region=area, role=role,
                                           details={'is_distribution': distribution})
        row = self.api.get(f'/api/items/{self.project.pk}/').json()
        self.assertEqual(row['region_ids'], ['county', 'city'])
        self.assertEqual([r['is_distribution'] for r in row['regions']], [False, True])
        self.assertEqual(self.api.get('/api/items/', {'region': 'city'}).json()['count'], 1)

    def test_map_groups_locations_without_turning_them_into_destinations(self):
        point = dict(longitude=109, latitude=34, coordinate_system='WGS84',
                     precision='市', source='s', reference_object='参考位置')
        city = m.Region.objects.create(pk='city', name='甲市', parent_name='陕西省', reference_point=point)
        for index in range(2):
            county = m.Region.objects.create(pk=f'area{index}', name=f'县{index}', parent_name=city.name,
                                             reference_point=point)
            m.ProjectRegion.objects.create(region=county, project=self.project, role='流布')
        data = self.api.get('/api/items/map/', {'region': 'city'}).json()
        self.assertEqual(data['project_count'], 1)
        self.assertEqual(len(data['points']), 1)
        self.assertTrue(data['points'][0]['overview'])
        self.assertFalse(data['points'][0]['navigation'])
        self.assertCountEqual(data['points'][0]['region_ids'], ['area0', 'area1', 'city'])

        other = m.Region.objects.create(pk='other', name='丙市', parent_name='陕西省')
        self.project.areas.create(region=other, role='传承地')
        self.project.places.create(id='hall', name='展馆', region=other,
                                   reference_point={**point, 'longitude': 110})
        points = self.api.get('/api/items/map/').json()['points']
        self.assertEqual(len(points), 2)
        self.assertEqual(next(x for x in points if x['lng'] == 110)['region_ids'], ['other'])

    def test_filter_options_ignore_publish_date_and_unpublished_entries(self):
        for i, active in enumerate((True, True, False), 1):
            fields = dict(title=f'标题{i}', content='正文', publish_date=f'2026-01-0{i}', is_active=active)
            m.Policy.objects.create(**fields, policy_type='notice' if active else 'law', issuing_authority='发布单位')
            m.News.objects.create(**fields, source='来源' if active else '未公开')
        self.assertEqual([x['value'] for x in self.api.get('/api/policies/policy_types/').json()], ['notice'])
        self.assertEqual(self.api.get('/api/policies/issuing_authorities/').json(), ['发布单位'])
        self.assertEqual(self.api.get('/api/news/sources/').json(), ['来源'])

    def test_map_config_only_enables_configured_browser_key(self):
        for value in ('', '  ', 'local-offline', 'ci-test-baidu-ak', '在本地填写', None):
            with self.subTest(value=value), self.settings(BAIDU_MAP_AK=value):
                response = self.api.get('/api/map/config/')
                self.assertFalse(response.json()['enabled'])
                self.assertEqual(response.json()['bmap_ak'], '')
                self.assertIn('no-store', response['Cache-Control'])
        with self.settings(BAIDU_MAP_AK='  browser-key  '):
            data = self.api.get('/api/map/config/').json()
            self.assertTrue(data['enabled'])
            self.assertEqual(data['bmap_ak'], 'browser-key')

    def test_unregistered_media_folders_are_not_public(self):
        for path in ('old/file.jpg', 'catalog/preview.jpg', 'heritage_images/missing.jpg'):
            resp = self.api.get('/api/media/auth/', HTTP_X_ORIGINAL_URI='/media/' + path)
            self.assertEqual(resp.status_code, 403)

    def test_upload_revision_replacement_and_withdrawal(self):
        self.api.force_authenticate(get_user_model().objects.create(username='editor', is_staff=True))

        def upload(color, revision, **extra):
            image = BytesIO()
            Image.new('RGB', (40, 30), color).save(image, 'PNG')
            return self.api.post(self.url + 'upload/', dict(
                revision=revision, role='cover', title='封面',
                file=SimpleUploadedFile('临时名称.jpg', image.getvalue(), content_type='image/jpeg'),
                **extra), format='multipart')

        with TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root), patch.dict(
                'os.environ', AGENT_CATALOG_SNAPSHOT=str(Path(root) / 'snapshot.json')):
            snapshot = Path(root) / 'snapshot.json'
            snapshot.write_text('{}')
            self.assertEqual(upload('red', 1).status_code, 200)
            self.assertFalse(snapshot.exists())
            first = m.ProjectImage.objects.get()
            path = first.asset.path
            self.assertEqual(path, f'heritage_images/item_1/{first.asset_id}.png')
            self.assertTrue((Path(root) / path).is_file())
            self.assertTrue(public_asset(path))
            self.assertEqual(upload('green', 1).status_code, 409)
            self.assertEqual(m.Asset.objects.count(), 1)
            self.assertEqual(upload('blue', 2, replace_id=first.id).status_code, 200)
            self.assertFalse(public_asset(path))
            replacement = m.ProjectImage.objects.get().asset.path
            self.assertTrue(public_asset(replacement))
            result = self.api.patch(self.url, {'revision': 3, 'is_active': False}, format='json')
            self.assertEqual(result.status_code, 200)
            self.assertFalse(public_asset(replacement))
            self.assertEqual(self.api.get('/api/items/stats/').json()['total'], 0)
