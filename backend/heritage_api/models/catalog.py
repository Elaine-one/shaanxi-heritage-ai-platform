"""可检索的目录事实。仅在父记录内阅读的小型有序明细随父记录保存。"""
from uuid import uuid4

from django.db import models


def new_key():
    return uuid4().hex


class Content(models.Model):
    public_id = models.CharField(max_length=96, unique=True, default=new_key, editable=False)
    revision = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        abstract = True


class Named(models.Model):
    id = models.CharField(max_length=96, primary_key=True)
    name = models.CharField(max_length=255, db_index=True)
    sources = models.JSONField(default=list)

    class Meta:
        abstract = True


class Category(Named):
    pass


class Region(Named):
    parent_name = models.CharField(max_length=255, blank=True)
    reference_point = models.JSONField(null=True)


class Person(Named):
    description = models.TextField(blank=True)
    biography = models.JSONField(default=dict)


class Organization(Named):
    kind = models.CharField(max_length=100)


class Source(models.Model):
    id = models.CharField(max_length=96, primary_key=True)
    title = models.TextField()
    url = models.TextField()
    publisher = models.TextField(blank=True)
    details = models.JSONField(default=dict)


class Recognition(Named):
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='recognitions')
    level = models.CharField(max_length=32, db_index=True)
    year = models.PositiveSmallIntegerField(null=True)
    batch = models.PositiveSmallIntegerField(null=True)
    number = models.CharField(max_length=120, null=True, db_index=True)
    category = models.CharField(max_length=255, null=True)
    entry_type = models.CharField(max_length=120, blank=True)
    applicants = models.JSONField(default=list)
    protection_units_at_source = models.JSONField(default=list)
    particulars = models.JSONField(default=dict)


class ProjectPerson(models.Model):
    id = models.CharField(max_length=96, primary_key=True)
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='participants')
    person = models.ForeignKey(Person, models.PROTECT)
    relation_type = models.TextField()
    sources = models.JSONField(default=list)


class Designation(models.Model):
    participant = models.ForeignKey(ProjectPerson, models.CASCADE, related_name='designations')
    recognition = models.ForeignKey(Recognition, models.PROTECT, null=True)
    level = models.CharField(max_length=32)
    batch = models.PositiveSmallIntegerField(null=True)
    number = models.CharField(max_length=120, null=True)
    sources = models.JSONField(default=list)


class ProjectOrganization(models.Model):
    context = models.JSONField(default=dict, blank=True)
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='organizations')
    organization = models.ForeignKey(Organization, models.PROTECT)
    role = models.TextField()
    description = models.TextField(blank=True)
    sources = models.JSONField(default=list)


class ProjectRegion(models.Model):
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='areas')
    region = models.ForeignKey(Region, models.PROTECT)
    role = models.TextField()
    group = models.ForeignKey(Organization, models.PROTECT, null=True)
    details = models.JSONField(default=dict)
    sources = models.JSONField(default=list)
    map_visible = models.BooleanField(default=True)


class Place(Named):
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='places')
    organization = models.ForeignKey(Organization, models.PROTECT, null=True)
    region = models.ForeignKey(Region, models.PROTECT, null=True)
    kind = models.CharField(max_length=120)
    visit_status = models.CharField(max_length=120)
    address = models.TextField(blank=True)
    reference_point = models.JSONField(null=True)
    details = models.JSONField(default=dict)


class Asset(models.Model):
    sha256 = models.CharField(max_length=64, primary_key=True)
    path = models.CharField(max_length=200, unique=True)

    @property
    def url(self):
        from django.core.files.storage import default_storage
        return default_storage.url(self.path)

    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)


class ProjectImage(models.Model):
    position = models.PositiveIntegerField()
    id = models.CharField(max_length=96, primary_key=True)
    project = models.ForeignKey('Heritage', models.CASCADE, related_name='images')
    asset = models.ForeignKey(Asset, models.PROTECT)
    source = models.ForeignKey(Source, models.PROTECT)
    title = models.TextField()
    description = models.TextField()
    credits = models.JSONField(default=dict)

    class Meta:
        ordering = ('position',)
        unique_together = (('project', 'asset'), ('project', 'position'))


class PolicyAttachment(models.Model):
    policy = models.ForeignKey('Policy', models.CASCADE, related_name='attachments')
    asset = models.ForeignKey(Asset, models.PROTECT)
    title = models.TextField()
    original_url = models.TextField()


class HomepageFeature(models.Model):
    """首页手选位置。未指定的位置由公开目录自动补足。"""
    position = models.PositiveSmallIntegerField(primary_key=True)
    project = models.OneToOneField('Heritage', models.CASCADE, related_name='homepage_feature')


class CatalogRelease(models.Model):
    """单行发布锁。后台修改后拒绝导入不同版本，避免覆盖已有编辑。"""
    digest = models.CharField(max_length=64, blank=True)
    edited = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
