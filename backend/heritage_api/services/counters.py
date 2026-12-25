# -*- coding: utf-8 -*-
"""论坛域计数与统计的原子写入。

论坛帖子/评论/标签/用户关注与用户统计及浏览计数的所有反规范化字段
更新集中在本模块：``transaction.atomic`` + ``F()`` 表达式 + 必要的
``select_for_update`` 行锁，避免 check-then-act 竞态、负数下溢以及
计数与关系表（点赞/收藏/关注行）漂移。

职责边界：对象行本身（帖子/评论/举报等）仍由序列化器/视图创建与校验；
本模块只承担计数副作用，供序列化器 ``create``/``update`` 与互动视图调用。
调用方若需“对象创建与计数同事务”，应在外层再包 ``transaction.atomic``。
"""
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from ..models.forum import (
    ForumComment, ForumCommentLike, ForumPost, ForumPostFavorite,
    ForumPostLike, ForumTag, ForumUserFollow, ForumUserStats,
)

# 与既有业务保持一致的经验值奖励（发帖 5、评论 2）。
POST_EXPERIENCE = 5
COMMENT_EXPERIENCE = 2


def _locked_user_stats(user):
    """获取并锁定用户统计行；不存在时先创建（首次互动）。"""
    stats, _created = ForumUserStats.objects.get_or_create(user=user)
    return ForumUserStats.objects.select_for_update().get(pk=stats.pk)


def _decrement_stats(user, field):
    """仅当统计行存在且计数值大于 0 时原子扣减，防止下溢。

    不存在的统计行不会被凭空创建。
    """
    return ForumUserStats.objects.filter(user=user, **{f'{field}__gt': 0}).update(
        **{field: F(field) - 1})


def _locked_stats_pks(users):
    """按统计行主键排序加锁（并发互相关注时保持一致锁序，避免死锁）。"""
    pks = list(
        ForumUserStats.objects.filter(user__in=list(users))
        .order_by('pk').values_list('pk', flat=True)
    )
    for pk in ForumUserStats.objects.select_for_update().filter(pk__in=pks).order_by('pk'):
        pass
    return pks


# ---------------------------------------------------------------------------
# 浏览计数（帖子详情 GET 与 POST /view/ 的唯一实现）
# ---------------------------------------------------------------------------

def increment_post_view(post):
    """帖子浏览量原子递增；返回最新浏览量。"""
    ForumPost.objects.filter(pk=post.pk).update(view_count=F('view_count') + 1)
    post.refresh_from_db(fields=['view_count'])
    return post.view_count


# ---------------------------------------------------------------------------
# 帖子创建/删除/标签替换（供序列化器在事务内调用）
# ---------------------------------------------------------------------------

def on_forum_post_created(post, tag_names, author):
    """帖子创建后的计数副作用：标签帖子数递增并重设关系、作者统计与经验值。"""
    with transaction.atomic():
        tags = []
        for tag_name in tag_names:
            tag_name = tag_name.strip()
            if not tag_name:
                continue
            tag, _created = ForumTag.objects.get_or_create(name=tag_name)
            ForumTag.objects.filter(pk=tag.pk).update(post_count=F('post_count') + 1)
            tags.append(tag)
        post.tags.set(tags)
        author_stats = _locked_user_stats(author)
        ForumUserStats.objects.filter(pk=author_stats.pk).update(
            post_count=F('post_count') + 1)
        author_stats.add_experience(POST_EXPERIENCE)
    return post


def on_forum_post_tags_replaced(post, tag_names):
    """帖子标签整体替换：旧标签帖子数扣减、新标签帖子数递增并重设关系。"""
    with transaction.atomic():
        for tag in post.tags.all():
            ForumTag.objects.filter(pk=tag.pk, post_count__gt=0).update(
                post_count=F('post_count') - 1)
        tags = []
        for tag_name in tag_names:
            tag_name = tag_name.strip()
            if not tag_name:
                continue
            tag, _created = ForumTag.objects.get_or_create(name=tag_name)
            ForumTag.objects.filter(pk=tag.pk).update(post_count=F('post_count') + 1)
            tags.append(tag)
        post.tags.set(tags)
    return post


def on_forum_post_deleted(author):
    """帖子（软）删除后扣减作者发帖数；统计行不存在时不创建。"""
    _decrement_stats(author, 'post_count')


def on_forum_post_status_changed(post, old_status, new_status):
    """管理端状态变更同步作者发帖数：仅 deleted 与未删除之间迁移调整。"""
    if old_status == new_status:
        return
    if new_status == 'deleted':
        _decrement_stats(post.author, 'post_count')
    elif old_status == 'deleted':
        stats, _ = ForumUserStats.objects.get_or_create(user=post.author)
        ForumUserStats.objects.filter(pk=stats.pk).update(
            post_count=F('post_count') + 1)


def adjust_post_count(author, delta):
    """按符号增减作者发帖数；供 Django admin 新增/删除/改作者等无事件
    语义的路径使用（API 路径仍走 created/deleted/status_changed）。

    正数时统计行不存在则创建；负数仅在当前计数足够时扣减（防下溢）。
    """
    if delta > 0:
        stats, _ = ForumUserStats.objects.get_or_create(user=author)
        ForumUserStats.objects.filter(pk=stats.pk).update(
            post_count=F('post_count') + delta)
    elif delta < 0:
        ForumUserStats.objects.filter(
            user=author, post_count__gte=-delta).update(
            post_count=F('post_count') + delta)


# ---------------------------------------------------------------------------
# 评论创建/删除（供序列化器与删除视图在事务内调用）
# ---------------------------------------------------------------------------

def on_forum_comment_created(comment):
    """评论创建后：锁帖子行并重算未删除评论数、刷新最后回复时间、作者统计+经验值。"""
    with transaction.atomic():
        ForumPost.objects.select_for_update().get(pk=comment.post_id)
        comment_count = ForumComment.objects.filter(
            post_id=comment.post_id, is_deleted=False).count()
        ForumPost.objects.filter(pk=comment.post_id).update(
            comment_count=comment_count, last_reply_at=timezone.now())
        author_stats = _locked_user_stats(comment.author)
        ForumUserStats.objects.filter(pk=author_stats.pk).update(
            comment_count=F('comment_count') + 1)
        author_stats.add_experience(COMMENT_EXPERIENCE)
    return comment


def on_forum_comment_deleted(comment):
    """评论删除后：扣减帖子评论数（防下溢）与作者评论数。"""
    with transaction.atomic():
        ForumPost.objects.select_for_update().get(pk=comment.post_id)
        ForumPost.objects.filter(pk=comment.post_id, comment_count__gt=0).update(
            comment_count=F('comment_count') - 1)
        _decrement_stats(comment.author, 'comment_count')
    return comment


# ---------------------------------------------------------------------------
# 互动切换（点赞/收藏/关注）：先锁目标行串行化并发切换，再同步关系与计数
# ---------------------------------------------------------------------------

def toggle_post_like(user, post):
    """切换帖子点赞；返回 (is_liked, like_count)。"""
    with transaction.atomic():
        locked_post = ForumPost.objects.select_for_update().get(pk=post.pk)
        like, created = ForumPostLike.objects.get_or_create(user=user, post=locked_post)
        if created:
            ForumPost.objects.filter(pk=locked_post.pk).update(
                like_count=F('like_count') + 1)
            is_liked = True
            author_stats = _locked_user_stats(locked_post.author)
            ForumUserStats.objects.filter(pk=author_stats.pk).update(
                like_received=F('like_received') + 1)
        else:
            like.delete()
            ForumPost.objects.filter(pk=locked_post.pk, like_count__gt=0).update(
                like_count=F('like_count') - 1)
            is_liked = False
            _decrement_stats(locked_post.author, 'like_received')
        locked_post.refresh_from_db(fields=['like_count'])
    return is_liked, locked_post.like_count


def toggle_comment_like(user, comment):
    """切换评论点赞；返回 (is_liked, like_count)。"""
    with transaction.atomic():
        locked_comment = ForumComment.objects.select_for_update().get(pk=comment.pk)
        like, created = ForumCommentLike.objects.get_or_create(user=user, comment=locked_comment)
        if created:
            ForumComment.objects.filter(pk=locked_comment.pk).update(
                like_count=F('like_count') + 1)
            is_liked = True
        else:
            like.delete()
            ForumComment.objects.filter(pk=locked_comment.pk, like_count__gt=0).update(
                like_count=F('like_count') - 1)
            is_liked = False
        locked_comment.refresh_from_db(fields=['like_count'])
    return is_liked, locked_comment.like_count


def toggle_post_favorite(user, post):
    """切换帖子收藏；返回 (is_favorited, favorite_count)。"""
    with transaction.atomic():
        locked_post = ForumPost.objects.select_for_update().get(pk=post.pk)
        favorite, created = ForumPostFavorite.objects.get_or_create(user=user, post=locked_post)
        if created:
            ForumPost.objects.filter(pk=locked_post.pk).update(
                favorite_count=F('favorite_count') + 1)
            is_favorited = True
        else:
            favorite.delete()
            ForumPost.objects.filter(pk=locked_post.pk, favorite_count__gt=0).update(
                favorite_count=F('favorite_count') - 1)
            is_favorited = False
        locked_post.refresh_from_db(fields=['favorite_count'])
    return is_favorited, locked_post.favorite_count


def follow_user(actor, target):
    """幂等建立关注（POST 语义）：已关注时保持原状，不切换。

    返回 (is_followed, follower_count)；统计同步与锁序同 toggle_user_follow
    （统计行按主键排序加锁，防互相关注并发死锁；计数带防重复）。
    """
    with transaction.atomic():
        try:
            follow, created = ForumUserFollow.objects.get_or_create(
                follower=actor, following=target)
        except IntegrityError:
            follow = ForumUserFollow.objects.get(follower=actor, following=target)
            created = False
        if created:
            follower_stats_pk = ForumUserStats.objects.get_or_create(user=actor)[0].pk
            following_stats_pk = ForumUserStats.objects.get_or_create(user=target)[0].pk
            for pk in sorted((follower_stats_pk, following_stats_pk)):
                ForumUserStats.objects.select_for_update().get(pk=pk)
            ForumUserStats.objects.filter(pk=follower_stats_pk).update(
                following_count=F('following_count') + 1)
            ForumUserStats.objects.filter(pk=following_stats_pk).update(
                follower_count=F('follower_count') + 1)
    return True, target.followers.count()


def toggle_user_follow(actor, target, *, unfollow_only=False):
    """切换/取消用户关注并同步双方统计；返回 (is_followed, follower_count)。

    ``unfollow_only=True`` 对应 DELETE 语义：只取消关注，不切换。
    统计行按主键排序加锁，避免互相关注并发时的锁序死锁；
    扣减仅在关系行确实被移除时执行，且带防下溢守卫。
    """
    with transaction.atomic():
        if unfollow_only:
            removed, _ = ForumUserFollow.objects.filter(
                follower=actor, following=target).delete()
            is_followed = False
        else:
            try:
                follow, created = ForumUserFollow.objects.get_or_create(
                    follower=actor, following=target)
            except IntegrityError:
                follow = ForumUserFollow.objects.get(follower=actor, following=target)
                created = False
            if created:
                is_followed = True
                removed = 0
            else:
                follow.delete()
                is_followed = False
                removed = 1
        if is_followed:
            follower_stats_pk = ForumUserStats.objects.get_or_create(user=actor)[0].pk
            following_stats_pk = ForumUserStats.objects.get_or_create(user=target)[0].pk
            for pk in sorted((follower_stats_pk, following_stats_pk)):
                ForumUserStats.objects.select_for_update().get(pk=pk)
            ForumUserStats.objects.filter(pk=follower_stats_pk).update(
                following_count=F('following_count') + 1)
            ForumUserStats.objects.filter(pk=following_stats_pk).update(
                follower_count=F('follower_count') + 1)
        elif removed:
            _locked_stats_pks((actor, target))
            _decrement_stats(actor, 'following_count')
            _decrement_stats(target, 'follower_count')
    return is_followed, target.followers.count()
