"""管理端查阅与处理契约，使用 test_settings 的内存 SQLite。"""
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from heritage_api.models.forum import ForumPost, ForumComment, ForumReport
from heritage_api.models.creation import UserCreation
from heritage_api.models import News, Policy, Heritage, AdminOperationLog
from django.utils import timezone


class AdminManagementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('operator', is_staff=True)
        self.author = User.objects.create_user('content-author')
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.post = ForumPost.objects.create(title='帖子原始标题', content='帖子原始正文', author=self.author)
        self.comment = ForumComment.objects.create(post=self.post, content='被举报评论的完整内容' * 30, author=self.author)
        self.report = ForumReport.objects.create(reporter=self.author, comment=self.comment, reason='spam', description='举报说明')

    def test_comment_report_list_has_target_and_chinese_reason(self):
        response = self.client.get('/api/admin/forum/reports/')
        self.assertEqual(response.status_code, 200)
        row = response.data[0]
        self.assertEqual(row['comment_id'], self.comment.pk)
        self.assertEqual(row['post_id'], self.post.pk)
        self.assertEqual(row['post_title'], self.post.title)
        self.assertEqual(row['reason_display'], '垃圾信息')
        self.assertEqual(row['target_type'], 'comment')
        self.assertNotIn('target_content', row)

    def test_report_detail_keeps_full_evidence_and_handler_record(self):
        endpoint = f'/api/admin/forum/reports/{self.report.pk}/'
        response = self.client.get(endpoint)
        self.assertEqual(response.data['target_content'], self.comment.content)
        self.assertEqual(response.data['target_author'], self.author.username)
        response = self.client.patch(endpoint, {'status': 'processing', 'handler_note': '核查中'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.report.refresh_from_db()
        self.assertIsNone(self.report.handled_at)
        response = self.client.patch(endpoint, {'status': 'resolved', 'handler_note': '已核查'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.report.refresh_from_db()
        self.assertEqual(self.report.handler, self.admin)
        self.assertIsNotNone(self.report.handled_at)
        self.assertFalse(ForumComment.objects.get(pk=self.comment.pk).is_deleted)

    def test_invalid_report_status_does_not_change_record(self):
        response = self.client.patch(f'/api/admin/forum/reports/{self.report.pk}/', {'status': 'nonsense'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, 'pending')

    def test_post_report_detail_and_nonstaff_access(self):
        report = ForumReport.objects.create(reporter=self.author, post=self.post, reason='other')
        endpoint = f'/api/admin/forum/reports/{report.pk}/'
        self.assertEqual(self.client.get(endpoint).data['target_content'], self.post.content)
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get(endpoint).status_code, 403)

    def test_admin_can_review_another_authors_private_draft_media(self):
        creation = UserCreation.objects.create(author=self.author, title='私密草稿', description='作品说明', type='video', status='draft', is_public=False, media_file='user_creations/example.mp4')
        response = self.client.get(f'/api/admin/creations/{creation.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['media_url'].endswith('/media/user_creations/example.mp4'))
        creation.refresh_from_db()
        self.assertEqual(creation.view_count, 0)
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get(f'/api/admin/creations/{creation.pk}/').status_code, 403)

    def test_staff_cannot_create_privileged_user_or_disable_self(self):
        response = self.client.post('/api/admin/users/create/', {'username': 'new-admin', 'password': 'test-only', 'is_staff': True}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username='new-admin').exists())
        response = self.client.patch(f'/api/admin/users/{self.admin.pk}/', {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_staff_cannot_reset_another_admin_password(self):
        other = User.objects.create_user('other-admin', is_staff=True, password='original')
        response = self.client.post(f'/api/admin/users/{other.pk}/reset-password/', {'new_password': 'changed'}, format='json')
        self.assertEqual(response.status_code, 403)
        other.refresh_from_db()
        self.assertTrue(other.check_password('original'))

    def test_inactive_content_is_manageable_and_negative_filters_work(self):
        inactive = News.objects.create(title='停用资讯', content='内容', publish_date=timezone.now(), is_active=False, is_featured=False)
        News.objects.create(title='精选资讯', content='内容', publish_date=timezone.now(), is_active=True, is_featured=True)
        response = self.client.get('/api/admin/news/', {'is_active': 'false', 'is_featured': 'false'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.data['results']], [inactive.pk])
        self.assertEqual(self.client.get(f'/api/admin/news/{inactive.pk}/').status_code, 200)
        inactive.refresh_from_db()
        self.assertEqual(inactive.view_count, 0)
        response = self.client.patch(f'/api/admin/news/{inactive.pk}/',
                                     {'is_active': True, 'revision': inactive.revision}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AdminOperationLog.objects.filter(resource_type='news', resource_id=str(inactive.pk), action='update').exists())

    def test_inactive_policy_can_be_read_without_changing_views(self):
        policy = Policy.objects.create(title='停用政策', content='内容', issuing_authority='发布机构', publish_date=timezone.now().date(), is_active=False)
        response = self.client.get('/api/admin/policies/', {'is_active': 'false'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(self.client.get(f'/api/admin/policies/{policy.pk}/').status_code, 200)
        policy.refresh_from_db()
        self.assertEqual(policy.view_count, 0)
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get('/api/admin/policies/').status_code, 403)
        self.assertEqual(self.client.get('/api/news/').data['count'], 0)

    def test_heritage_image_can_change_but_unqualified_coordinates_rejected(self):
        response = self.client.post('/api/admin/items/', {'name': '非遗档案', 'category': '传统美术', 'region': '西安市', 'level': '国家级', 'description': '档案说明', 'gallery_image_urls': []}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = Heritage.objects.get(pk=response.data['id'])
        self.assertFalse(item.main_image_url)
        invalid = self.client.patch(f'/api/admin/items/{item.pk}/',
                                    {'latitude': 34.2, 'longitude': 108.9, 'revision': item.revision}, format='json')
        self.assertEqual(invalid.status_code, 400)
        response = self.client.patch(f'/api/admin/items/{item.pk}/',
                                     {'main_image_url': 'https://example.invalid/new.jpg', 'revision': item.revision},
                                     format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(item.main_image_url)

    def test_heritage_list_has_all_records_and_honors_pagination_and_filters(self):
        Heritage.objects.bulk_create([
            Heritage(name=f'项目{i}', category='传统美术' if i < 12 else '传统戏剧', level='国家级', region='西安市')
            for i in range(32)
        ])
        endpoint = '/api/admin/items/'
        response = self.client.get(endpoint, {'page': 1, 'page_size': 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 32)
        self.assertEqual(len(response.data['results']), 10)
        first_ids = {row['id'] for row in response.data['results']}
        response = self.client.get(endpoint, {'page': 2, 'page_size': 10})
        self.assertTrue(first_ids.isdisjoint(row['id'] for row in response.data['results']))
        response = self.client.get(endpoint, {'category': '传统美术', 'search': '项目', 'level': '', 'region': ''})
        self.assertEqual(response.data['count'], 12)

    def test_unknown_api_does_not_return_cached_public_html(self):
        response = self.client.get('/api/admin/unknown-list-probe/')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['detail'], '请求的 API 不存在')

    def test_local_main_image_and_gallery_survive_text_edits_and_can_be_reordered(self):
        from heritage_api.models import ProjectImage, Source, Asset
        item = Heritage.objects.create(name='图片档案', category='传统美术', description='旧描述')
        source = Source.objects.create(id='src', title='来源', url='')
        for i in range(3):
            asset = Asset.objects.create(sha256=str(i)*64, path=f'heritage_images/test/{i}.jpg', size=10)
            ProjectImage.objects.create(id=str(i), project=item, asset=asset, source=source, position=i)
        endpoint = f'/api/admin/items/{item.pk}/'
        urls = item.gallery_image_urls
        response = self.client.patch(endpoint, {'description': '修订描述', 'revision': item.revision}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(item.main_image_url, '/media/heritage_images/test/0.jpg')
        self.assertEqual(item.gallery_image_urls, urls)
        response = self.client.patch(endpoint, {'gallery_image_urls': urls[::-1], 'revision': response.data['revision']},
                                     format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(item.gallery_image_urls, urls[::-1])

    def test_invalid_gallery_urls_do_not_overwrite_existing_resources(self):
        item = Heritage.objects.create(name='图片校验', category='传统美术', region='西安市', description='正文')
        endpoint = f'/api/admin/items/{item.pk}/'
        for value in [['javascript:alert(1)'], ['//example.invalid/image.jpg'], {'image': '/media/one.jpg'},
                      ['/media/user_avatars/other.jpg'], ['https://example.invalid/unverified.jpg']]:
            response = self.client.patch(endpoint, {'gallery_image_urls': value, 'revision': item.revision}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(item.gallery_image_urls, [])
