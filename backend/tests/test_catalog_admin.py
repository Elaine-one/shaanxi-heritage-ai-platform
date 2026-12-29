"""目录后台按关系修订、公开快照和媒体访问的联合契约。"""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIClient

from heritage_api import models as m


class CatalogAdminTests(TestCase):
    def setUp(self):
        self.api = APIClient()
        self.api.force_login(get_user_model().objects.create(username='editor', is_staff=True))
        self.project = m.Heritage.objects.create(name='测试项目', category='音乐', description='简介')
        self.url = f'/api/admin/items/{self.project.pk}/'
        root = Path(self.enterContext(TemporaryDirectory()))
        self.snapshot = root / 'published.json'
        self.snapshot.write_text('{}')
        self.enterContext(self.settings(MEDIA_ROOT=root / 'media'))
        self.enterContext(patch.dict('os.environ', AGENT_CATALOG_SNAPSHOT=str(self.snapshot)))

    def edit(self, revision=1, **changes):
        return self.api.patch(self.url, {'revision': revision, **changes}, format='json')

    def test_project_editor_creates_and_reopens_draft_with_scoped_links(self):
        m.Region.objects.create(id='area', name='甲市', parent_name='陕西省')
        m.Person.objects.create(id='artist', name='甲')
        m.Organization.objects.create(id='group', name='甲乐社', kind='乐社')
        m.Source.objects.create(id='open', title='名录')
        m.Source.objects.create(id='restricted', title='限定资料',
                                details={'source_projects': [self.project.public_id]})
        url = '/api/admin/items/'
        options = self.api.get(url + 'editor-choices/').json()
        self.assertEqual([x['id'] for x in options['sources']], ['open'])
        data = dict(name='新项目', category='音乐', description='简介', is_active=False,
                    distribution_ids=['area'], introduction_sources=['open'], additions={
                        'recognitions': [dict(name='项目', level='国家级', year=2008, batch=2, sources=['open'])],
                        'people': [dict(id='artist', role='传承人')],
                        'organizations': [dict(id='group', role='保护单位')],
                    })
        for changes in (dict(distribution_ids=['unknown']), dict(introduction_sources=['restricted']),
                        dict(additions={'people': [dict(id='unknown', role='传承人')]})):
            self.assertEqual(self.api.post(url, {**data, **changes}, format='json').status_code, 400)
        self.assertEqual(m.Heritage.objects.count(), 1)
        result = self.api.post(url, data, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        detail_url = url + str(result.data['id']) + '/'
        row = self.api.get(detail_url).json()
        self.assertEqual((row['level'], row['region'], row['distribution_ids']), ('国家级', '甲市', ['area']))
        self.assertEqual(row['people'][0]['name'], '甲')
        self.assertEqual(row['organizations'][0]['role'], '保护单位')
        self.assertEqual(row['sources'][0]['title'], '名录')
        self.assertTrue(self.snapshot.exists())
        self.assertEqual(self.api.patch(detail_url, dict(revision=1, additions=data['additions']),
                                        format='json').status_code, 400)
        updated = self.api.patch(detail_url, dict(revision=1, distribution_ids=[]), format='json')
        self.assertEqual(updated.data['regions'], [])
        self.assertEqual(updated.data['region'], '')

    def test_partial_update_never_creates_incomplete_relations(self):
        m.Person.objects.create(pk='p', name='甲')
        for additions in (
            {'recognitions': [{'name': '缺级别'}]},
            {'recognitions': [{'level': '国家级'}]},
            {'people': [{'id': 'p'}]},
            {'organizations': [{'role': '保护单位'}]},
            {'people': [{'id': 'p', 'role': '艺人', 'source': ['a']}]},
            {'person': []},
        ):
            with self.subTest(additions=additions):
                response = self.edit(additions=additions)
                self.assertEqual(response.status_code, 400, response.data)
        self.project.refresh_from_db()
        self.assertEqual(self.project.revision, 1)
        self.assertFalse(self.project.recognitions.exists())
        self.assertFalse(self.project.participants.exists())
        self.assertTrue(self.snapshot.exists())

    def test_linking_people_respects_their_source_scope(self):
        m.Source.objects.create(id='restricted', title='限定', details={'source_projects': ['other']})
        m.Person.objects.create(pk='p', name='甲', sources=['restricted'])
        choices = self.api.get('/api/admin/items/editor-choices/', {'project': self.project.pk})
        self.assertEqual(choices.data['people'], [])
        self.assertEqual(self.edit(additions={'people': [dict(id='p', role='艺人')]}).status_code, 400)
        self.assertFalse(self.project.participants.exists())
        self.assertTrue(self.snapshot.exists())

    def test_reading_homepage_and_empty_edits_do_not_modify_release(self):
        self.assertEqual(self.api.head('/api/admin/items/homepage/').status_code, 200)
        self.assertEqual(self.edit().status_code, 400)
        self.assertFalse(m.CatalogRelease.objects.exists())
        self.assertTrue(self.snapshot.exists())

    def test_cannot_overwrite_region_summary_without_recognitions(self):
        m.Region.objects.create(id='area', name='甲市', parent_name='陕西省')
        self.assertEqual(self.edit(distribution_ids=['area']).status_code, 200)
        self.assertEqual(self.edit(revision=2, region='乙市').status_code, 400)
        self.project.refresh_from_db()
        self.assertEqual(self.project.region, '甲市')

    def test_homepage_positions_are_ordered_protected_and_backed_up(self):
        from heritage_api.management.commands.catalog_backup import snapshot, validate_rows

        url = '/api/admin/items/homepage/'
        public = '/api/items/homepage/'
        source = m.Source.objects.create(pk='s', title='图')
        items = [m.Heritage.objects.create(name=str(i), category=str(i % 2), is_active=i != 4)
                 for i in range(5)]
        for i, project in enumerate(items):
            key = f'{i:064x}'
            asset = m.Asset.objects.create(pk=key, path=f'heritage_images/{project.public_id}/{key}.jpg', size=12)
            project.images.create(id=str(i), asset=asset, position=0, source=source)
        empty = [None] * 3
        ids = [x.pk for x in items]
        visitor = APIClient()
        self.assertEqual(visitor.get(url).status_code, 403)
        self.assertEqual(self.api.get(url).json()['current'], ids[:3])

        def save(slots, previous=empty):
            return self.api.put(url, dict(slots=slots, previous=previous), format='json')

        for invalid in ([ids[0], ids[0], None], [True, None, None], [ids[4], None, None],
                        [self.project.pk, None, None], [], '123'):
            self.assertEqual(save(invalid).status_code, 400)
        pins = [ids[3], None, ids[2]]
        self.assertEqual(save(pins).status_code, 200)
        self.assertEqual(save(empty).status_code, 409)
        self.assertEqual([x['id'] for x in visitor.get(public).json()], [ids[3], ids[0], ids[2]])
        self.assertTrue(self.snapshot.exists())
        rows = snapshot()
        validate_rows(rows)
        self.assertEqual(len([r for r in rows if r['model'] == m.HomepageFeature._meta.label_lower]), 2)
        self.assertEqual(self.api.delete(f'/api/admin/items/{ids[3]}/', {'revision': 1}, format='json').status_code, 204)
        self.assertEqual(self.api.get(url).json()['slots'], [None, None, ids[2]])
        self.assertNotIn(ids[3], [x['id'] for x in visitor.get(public).json()])
        self.assertEqual(save(empty, [None, None, ids[2]]).status_code, 200)
        self.assertEqual(m.HomepageFeature.objects.count(), 0)

    def test_revision_required_even_before_package_import(self):
        for method in (self.api.patch, self.api.delete):
            for data in ({}, {'revision': True}, {'revision': 2}):
                with self.subTest(data=data, method=method.__name__):
                    self.assertEqual(method(self.url, data, format='json').status_code, 409)
        self.assertTrue(self.snapshot.exists())
        self.assertFalse(m.AdminOperationLog.objects.exists())
        self.assertEqual(self.edit(name='新名称').status_code, 200)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(self.api.delete(self.url, {'revision': 1}, format='json').status_code, 409)
        self.project.refresh_from_db()
        self.assertTrue(self.project.is_active)
        self.assertEqual(self.project.revision, 2)

    def test_multiple_roles_require_matching_entity_and_relation_in_project(self):
        person = m.Person.objects.create(pk='p', name='甲')
        unit = m.Organization.objects.create(pk='o', name='团体')
        other = m.Heritage.objects.create(name='另一项目')
        for i, project in enumerate((self.project, self.project, other), 1):
            m.ProjectPerson.objects.create(pk=f'r{i}', project=project, person=person, relation_type='原角色')
            m.ProjectOrganization.objects.create(pk=i, project=project, organization=unit, role='原职责')
        details = self.api.get(self.url).json()
        self.assertCountEqual([x['relation_id'] for x in details['people']], ['r1', 'r2'])
        self.assertCountEqual([x['relation_id'] for x in details['organizations']], [1, 2])
        row = {'id': 'p', 'relation_id': 'r1', 'relation_type': '新角色'}
        for changes in (
            {'people': [{'id': 'p', 'relation_type': '无法定位'}]},
            {'people': [row, row]},
            {'people': [{**row, 'id': 'other'}]},
            {'people': [{**row, 'relation_id': 'r3'}]},
            {'people': [row], 'organizations': [{'id': 'o', 'relation_id': 3, 'role': '跨项目'}]},
            {'organizations': [{'id': 'o', 'relation_id': 1.0, 'role': '非整数'}]},
        ):
            response = self.edit(**changes)
            self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(self.snapshot.exists())
        self.assertEqual(m.ProjectPerson.objects.get(pk='r1').relation_type, '原角色')
        response = self.edit(people=[row, {**row, 'relation_id': 'r2', 'relation_type': '另一角色'}],
                             organizations=[{'id': 'o', 'relation_id': 2, 'role': '新职责'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([x['role'] for x in response.data['organizations']], ['原职责', '新职责'])
        self.assertEqual(list(m.ProjectPerson.objects.order_by('pk').values_list('relation_type', flat=True)),
                         ['新角色', '另一角色', '原角色'])

    def test_listing_year_and_protected_pairs_checked_after_partial_edits(self):
        m.Recognition.objects.create(pk='rec', project=self.project, level='国家级', year=2008, batch=2,
                                     name='认定', applicants=['甲'], protection_units_at_source=['乙'],
                                     particulars={'protection_pairs': {'甲': '乙'}})
        for changes in ({'batch': 1}, {'year': 2006}, {'applicants': ['丙']}, {'name': '  '}):
            response = self.edit(recognitions=[{'id': 'rec', **changes}])
            self.assertEqual(response.status_code, 400, response.data)
        response = self.edit(recognitions=[{'id': 'rec', 'name': '更正名称'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['recognitions'][0]['name'], '更正名称')
        self.assertEqual(response.data['level'], '国家级')

    def test_admin_can_choose_a_level_absent_from_the_public_catalog(self):
        path = '/api/items/levels/?include_empty=1'
        self.assertIn('县级', self.api.get(path).json())
        self.assertEqual(APIClient().get(path).json(), [])

    def test_section_sources_respect_approved_project_scope(self):
        for key, details in (
            ('open', {}),
            ('approved', {'source_projects': [self.project.public_id]}),
            ('other', {'source_projects': ['another-project']}),
            ('excluded', {'source_projects': []}),
        ):
            m.Source.objects.create(pk=key, title='公告', details=details)
        section = dict(title='标题', text='正文')
        for ids in (['other'], ['excluded'], ['missing'], ['open', 'open']):
            result = self.edit(sections=[dict(section, sources=ids)])
            self.assertEqual(result.status_code, 400, result.data)
        result = self.api.post('/api/admin/items/', dict(
            name='新项目', category='音乐', description='简介',
            sections=[dict(section, sources=['approved'])]), format='json')
        self.assertEqual(result.status_code, 400, result.data)
        self.assertTrue(self.snapshot.exists())
        result = self.edit(sections=[dict(section, sources=['open', 'approved']),
                                     dict(section, sources=['approved'])])
        self.assertEqual(result.status_code, 200, result.data)
        self.assertCountEqual([row['id'] for row in result.data['sources']], ['open', 'approved'])
        self.assertTrue(all('source_projects' not in row for row in result.data['sources']))

    def test_invalid_ordering_falls_back_to_publication_date(self):
        for resource in ('news', 'policies'):
            response = self.api.get(f'/api/{resource}/', {'ordering': '--publish_date'})
            self.assertEqual(response.status_code, 200, response.data)

    def test_only_staff_can_preview_linked_draft_media(self):
        self.project.is_active = False
        self.project.save()
        image = BytesIO()
        Image.new('RGB', (12, 16)).save(image, 'PNG')
        result = self.api.post(self.url + 'upload/', dict(
            revision=1, role='cover', title='封面', description='说明',
            file=SimpleUploadedFile('picture.png', image.getvalue())), format='multipart')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(self.snapshot.exists())
        self.assertTrue(m.CatalogRelease.objects.get().edited)
        path = result.data['main_image_url']

        def auth(client):
            return client.get('/api/media/auth/', HTTP_X_ORIGINAL_URI=path + '?preview=1').status_code

        public = APIClient()
        self.assertEqual(auth(public), 403)
        self.assertEqual(auth(self.api), 200)
        preview = APIClient()
        reader = get_user_model().objects.create(username='reader')
        preview.force_login(reader)
        self.assertEqual(auth(preview), 403)
        reader.is_staff = True
        reader.save()
        self.assertEqual(auth(preview), 200)
        reader.is_active = False
        reader.save()
        self.assertEqual(auth(preview), 403)
        result = self.edit(revision=2, is_active=True, images=[{'id': result.data['cover']['id'], 'description': ''}])
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['cover']['description'], '')
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(auth(public), 200)
        self.assertEqual(self.edit(revision=3, main_image_url='').status_code, 200)
        self.assertEqual(auth(public), 403)
        self.assertEqual(auth(self.api), 403)

    def test_attachment_type_and_removal_require_matching_manifest_and_id(self):
        policy = m.Policy.objects.create(title='文件', content='正文', issuing_authority='甲', publish_date='2026-01-01')
        url = f'/api/admin/policies/{policy.pk}/'

        def upload(content_type):
            data = BytesIO()
            with ZipFile(data, 'w') as bundle:
                bundle.writestr('word/document.xml', '<document/>')
                bundle.writestr('[Content_Types].xml',
                                f'<Types><Override PartName="/word/document.xml" ContentType="{content_type}"/></Types>')
            return self.api.post(url + 'upload/', {
                'revision': 1, 'title': '附件', 'file': SimpleUploadedFile('附件.docx', data.getvalue()),
            }, format='multipart')

        self.assertEqual(upload('application/vnd.ms-word.document.macroEnabled.main+xml').status_code, 400)
        self.assertFalse(m.Asset.objects.exists())
        self.assertTrue(self.snapshot.exists())
        response = upload('application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml')
        self.assertEqual(response.status_code, 200, response.data)
        attachment = response.data['attachments'][0]
        self.assertTrue(attachment['url'].endswith('.docx'))
        self.assertFalse(self.snapshot.exists())
        pk = attachment['id']
        for invalid in (float(pk), '0' + str(pk), pk + 10):
            result = self.api.patch(url, {'revision': 2, 'remove_attachment_ids': [invalid]}, format='json')
            self.assertEqual(result.status_code, 400, result.data)
        result = self.api.patch(url, {'revision': 2, 'remove_attachment_ids': [pk]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['attachments'], [])

    def test_news_preserves_old_links_but_cannot_add_withdrawn_projects(self):
        self.project.is_active = False
        self.project.save()
        news = m.News.objects.create(title='新资讯', content='正文', publish_date='2026-01-01')
        url = f'/api/admin/news/{news.pk}/'
        changes = {'revision': 1, 'project_ids': [self.project.pk]}
        self.assertEqual(self.api.patch(url, changes, format='json').status_code, 400)
        news.projects.add(self.project)
        result = self.api.patch(url, {**changes, 'title': '修订标题'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['project_ids'], [self.project.pk])
        public = self.api.get(f'/api/news/{news.pk}/').json()
        self.assertEqual(public['related_projects'], [])
        self.assertNotIn('project_ids', public)

    def test_news_project_ids_must_be_an_array_even_when_clearing_links(self):
        news = m.News.objects.create(title='资讯', content='正文', publish_date='2026-01-01')
        news.projects.add(self.project)
        url = f'/api/admin/news/{news.pk}/'
        for invalid in ({}, {str(self.project.pk): True}):
            response = self.api.patch(url, {'revision': 1, 'project_ids': invalid}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(self.snapshot.exists())
        self.assertTrue(news.projects.filter(pk=self.project.pk).exists())
        response = self.api.patch(url, {'revision': 1, 'project_ids': []}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['project_ids'], [])
        self.assertFalse(self.snapshot.exists())

    def test_draft_and_publication_transitions_across_all_content_types(self):
        article = dict(title='标题', content='正文', publish_date='2026-01-01')
        for resource, payload in (
            ('items', dict(name='项目', category='音乐', description='简介')),
            ('news', article),
            ('policies', dict(**article, issuing_authority='发布单位')),
        ):
            with self.subTest(resource=resource):
                self.snapshot.write_text('{}')
                url = f'/api/admin/{resource}/'
                result = self.api.post(url, {**payload, 'is_active': False}, format='json')
                self.assertEqual(result.status_code, 201, result.data)
                self.assertTrue(self.snapshot.exists())
                url += f"{result.data['id']}/"
                field = 'name' if resource == 'items' else 'title'
                result = self.api.patch(url, {'revision': 1, field: '草稿修订'}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.assertTrue(self.snapshot.exists())
                result = self.api.patch(url, {'revision': 2, 'is_active': True}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.assertFalse(self.snapshot.exists())
                self.snapshot.write_text('{}')
                self.assertEqual(self.api.delete(url, {'revision': 2}, format='json').status_code, 409)
                self.assertTrue(self.snapshot.exists())
                self.assertEqual(self.api.delete(url, {'revision': 3}, format='json').status_code, 204)
                self.assertFalse(self.snapshot.exists())
