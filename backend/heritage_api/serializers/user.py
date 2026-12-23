from rest_framework import serializers
from django.contrib.auth.models import User
from ..user_models import UserProfile

class UserProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserProfile
        fields = ['avatar', 'bio', 'display_name']

class UserAccountSerializer(serializers.ModelSerializer):
    """当前账号序列化器（含邮箱等账号字段，仅本人资料接口使用）。"""
    profile = UserProfileSerializer(required=False)

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'profile']
        read_only_fields = ['id', 'username', 'email']

    def update(self, instance, validated_data):
        profile_data = validated_data.pop('profile', None)

        # 更新用户资料
        if profile_data:
            profile = instance.profile
            for attr, value in profile_data.items():
                setattr(profile, attr, value)
            profile.save()

        return instance


class PublicUserSerializer(serializers.ModelSerializer):
    """公开用户卡片序列化器（论坛/创作等对外展示场景）。"""
    avatar = serializers.SerializerMethodField()
    display_name = serializers.SerializerMethodField()
    is_followed = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'username', 'avatar', 'display_name', 'is_followed']

    def get_avatar(self, obj):
        """获取用户头像URL"""
        if hasattr(obj, 'profile') and obj.profile.avatar:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.profile.avatar.url)
            return obj.profile.avatar.url
        return None

    def get_display_name(self, obj):
        """获取用户显示名"""
        if hasattr(obj, 'profile') and obj.profile.display_name:
            return obj.profile.display_name
        return obj.username

    def get_is_followed(self, obj):
        """检查当前用户是否关注了该用户"""
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            # 使用ForumUserFollow模型检查关注状态
            from ..forum_models import ForumUserFollow
            return ForumUserFollow.objects.filter(
                follower=request.user,
                following=obj
            ).exists()
        return False
