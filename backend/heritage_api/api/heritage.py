"""非遗主域视图：项目/资讯/政策公开查询与用户收藏管理。"""
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from django.db.models import Q, Count
import logging

from ..utils import (
    QueryParamError, handle_view_count_increase, parse_id_list, parse_query_bool,
)

from ..models import Heritage, UserFavorite, News, Policy
from ..serializers.heritage import (
    HeritageSerializer, UserFavoriteSerializer,
    NewsSerializer, PolicySerializer
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from ..permissions import IsPublicReadOnly
from ..services.search import SearchService
from ..utils import parse_positive_int_id

logger = logging.getLogger(__name__)


class CustomPagination(PageNumberPagination):
    """非遗列表分页配置"""
    page_size = 12  # 默认每页12条（非遗图片较多，保证加载速度）
    page_size_query_param = 'page_size'
    max_page_size = 100  # 最大单页100条（防止一次请求过多数据）

class HeritageViewSet(viewsets.ModelViewSet):
    """
    非遗项目视图集
    
    提供非遗项目的增删改查功能，包括：
    - 列表查询（支持分页、筛选、搜索）
    - 详情查看
    - 类别、级别、地区筛选
    - ID列表筛选
    
    筛选参数：
    - category: 按类别筛选
    - level: 按级别筛选
    - region: 按地区筛选
    - search/keyword: 按名称搜索
    - ids: 按ID列表筛选（格式：1,2,3）
    """
    queryset = Heritage.objects.all().order_by('id')
    serializer_class = HeritageSerializer
    permission_classes = [IsPublicReadOnly]
    
    def get_queryset(self):
        queryset = Heritage.objects.all()
        
        # 筛选条件
        category = self.request.query_params.get('category')
        level = self.request.query_params.get('level')
        region = self.request.query_params.get('region')
        
        # 支持两种搜索参数名称：keyword（旧）和search（新）
        keyword = self.request.query_params.get('keyword')
        search = self.request.query_params.get('search')
        
        # 优先使用search参数，如果没有则使用keyword参数
        search_term = search if search else keyword
        
        if category:
            queryset = queryset.filter(category=category)
        if level:
            queryset = queryset.filter(level=level)
        if region:
            queryset = queryset.filter(region=region)
        if search_term:
            # 只匹配名字，不匹配描述、历史和地区
            queryset = queryset.filter(Q(name__icontains=search_term))
            
        # 支持通过ID列表过滤 (格式: ?ids=1,2,3)；任何非法项 400，不静默全量
        ids = self.request.query_params.get('ids')
        if ids is not None:
            try:
                id_list = parse_id_list(ids)
            except QueryParamError as exc:
                raise DRFValidationError(str(exc)) from None
            queryset = queryset.filter(id__in=id_list)
            
        return queryset
    
    @action(detail=False, methods=['get'])
    def categories(self, request):
        """获取所有类别"""
        all_categories_qs = Heritage.objects.values_list('category', flat=True)
        
        seen_categories = set()
        formatted_categories = []
        for cat_name_raw in all_categories_qs:
            if cat_name_raw is not None:
                cat_name_stripped = str(cat_name_raw).strip()
                if cat_name_stripped and cat_name_stripped not in seen_categories:
                    formatted_categories.append({'id': cat_name_stripped, 'name': cat_name_stripped})
                    seen_categories.add(cat_name_stripped)
        
        formatted_categories.sort(key=lambda x: x['name'])
        return Response(formatted_categories)
    
    @action(detail=False, methods=['get'])
    def levels(self, request):
        """获取所有级别"""
        levels_qs = Heritage.objects.values_list('level', flat=True).distinct()
        valid_levels = set()
        for lvl in levels_qs:
            if lvl is not None:
                s_lvl = str(lvl).strip()
                if s_lvl:
                    valid_levels.add(s_lvl)
        return Response(sorted(list(valid_levels)))
    
    @action(detail=False, methods=['get'])
    def regions(self, request):
        """获取所有地区"""
        regions_qs = Heritage.objects.values_list('region', flat=True).distinct()

        seen_regions = set()
        formatted_regions = []
        for region_name in regions_qs:
            if region_name and region_name.strip():
                stripped_name = region_name.strip()
                if stripped_name not in seen_regions:
                    formatted_regions.append({'id': stripped_name, 'name': stripped_name})
                    seen_regions.add(stripped_name)
        return Response(formatted_regions)

    @action(detail=False, methods=['get'])
    def stats(self, request):
        """名录统计：收录总数与按级别分布（首页统计横幅动态数据源）。

        数字取自真实名录（与列表页同一查询范围），首页不再使用与平台
        收录无关的固定宣传数字；level 为自由文本，按出现值聚合。
        """
        by_level = list(
            Heritage.objects.exclude(level__isnull=True)
            .exclude(level__exact='')
            .values('level').annotate(count=Count('id')).order_by('-count')
        )
        return Response({
            'total': sum(item['count'] for item in by_level),
            'by_level': by_level,
        })



class UserFavoriteViewSet(viewsets.ModelViewSet):
    """
    用户收藏视图集
    
    管理用户的非遗项目收藏，包括：
    - 查看收藏列表
    - 添加收藏
    - 取消收藏
    - 检查收藏状态
    
    需要用户登录才能操作。
    
    排序参数：
    - sort: 排序方式（date-desc/默认, date-asc, name-asc, name-desc）
    """
    queryset = UserFavorite.objects.all()
    serializer_class = UserFavoriteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 只返回当前登录用户的收藏
        queryset = UserFavorite.objects.filter(user=self.request.user)
        
        # 处理排序参数
        sort = self.request.query_params.get('sort', 'date-desc')
        
        # 根据排序参数排序
        if sort == 'date-asc':
            queryset = queryset.order_by('created_at')
        elif sort == 'name-asc':
            queryset = queryset.order_by('heritage__name')
        elif sort == 'name-desc':
            queryset = queryset.order_by('-heritage__name')
        else: # 默认按创建时间降序
            queryset = queryset.order_by('-created_at')
        
        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'], url_path='add')
    def add_favorite(self, request):
        user = request.user
        raw_heritage_id = request.data.get('heritage_id')
        if raw_heritage_id is None or raw_heritage_id == '':
            return Response({'error': '缺少heritage_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        heritage_id = parse_positive_int_id(raw_heritage_id)
        if heritage_id is None:
            return Response({'error': 'heritage_id 参数无效'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            heritage = Heritage.objects.get(id=heritage_id)
        except Heritage.DoesNotExist:
            return Response({'error': '非遗项目不存在'}, status=status.HTTP_404_NOT_FOUND)

        favorite, created = UserFavorite.objects.get_or_create(user=user, heritage=heritage)
        if created:
            serializer = self.get_serializer(favorite)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        else:
            return Response({'message': '已收藏'}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='remove')
    def remove_favorite(self, request):
        user = request.user
        raw_heritage_id = request.data.get('heritage_id')
        if raw_heritage_id is None or raw_heritage_id == '':
            return Response({'error': '缺少heritage_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        heritage_id = parse_positive_int_id(raw_heritage_id)
        if heritage_id is None:
            return Response({'error': 'heritage_id 参数无效'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            favorite = UserFavorite.objects.get(user=user, heritage_id=heritage_id)
            favorite.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except UserFavorite.DoesNotExist:
            return Response({'error': '收藏不存在'}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=False, methods=['get'], url_path='check')
    def check_favorite(self, request):
        user = request.user
        raw_heritage_id = request.query_params.get('heritage_id')
        if raw_heritage_id is None or raw_heritage_id == '':
            return Response({'error': '缺少heritage_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        heritage_id = parse_positive_int_id(raw_heritage_id)
        if heritage_id is None:
            return Response({'error': 'heritage_id 参数无效'}, status=status.HTTP_400_BAD_REQUEST)

        is_favorited = UserFavorite.objects.filter(user=user, heritage_id=heritage_id).exists()
        return Response({'is_favorited': is_favorited}, status=status.HTTP_200_OK)


class NewsViewSet(viewsets.ModelViewSet):
    """
    非遗资讯视图集
    
    提供非遗相关新闻资讯的管理，包括：
    - 资讯列表查询（支持分页、搜索）
    - 资讯详情查看（自动增加浏览量）
    - 按标签筛选
    - 搜索建议
    
    筛选参数：
    - search: 搜索关键词（标题、摘要、内容、标签）
    - tag: 按标签筛选
    """
    queryset = News.objects.filter(is_active=True).order_by('-publish_date')
    serializer_class = NewsSerializer
    permission_classes = [IsPublicReadOnly]
    pagination_class = CustomPagination
    
    def get_queryset(self):
        queryset = News.objects.filter(is_active=True)
        
        # 精选筛选（严格布尔：false/0 真正过滤非精选，非法值 400）
        try:
            is_featured = parse_query_bool(
                self.request.query_params.get('is_featured'), param='is_featured')
        except QueryParamError as exc:
            raise DRFValidationError(str(exc)) from None
        if is_featured is not None:
            queryset = queryset.filter(is_featured=is_featured)
        
        # 搜索功能
        search = self.request.query_params.get('search')
        if search:
            try:
                search_service = SearchService()
                queryset = search_service.search_news(
                    query=search,
                    queryset=queryset
                )
            except Exception as e:
                logger.error(f"新闻搜索失败: {e}")
                # 降级到原始搜索方式
                queryset = queryset.filter(
                    Q(title__icontains=search) | 
                    Q(summary__icontains=search) |
                    Q(content__icontains=search) |
                    Q(tags__icontains=search)
                )
        
        # 标签筛选
        tag = self.request.query_params.get('tag')
        if tag:
            queryset = queryset.filter(tags__icontains=tag)

        ordering = self.request.query_params.get('ordering', '-publish_date')
        allowed = {'publish_date', 'id', 'view_count'}
        if ordering.lstrip('-') not in allowed:
            ordering = '-publish_date'
        return queryset.order_by(ordering, '-id')
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def retrieve(self, request, *args, **kwargs):
        """资讯详情（纯读：浏览计数改由 POST view/ 显式记录）。"""
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data, headers={'Cache-Control': 'no-store'})

    def get_permissions(self):
        # 浏览计数是匿名可用的写动作，需对公共只读权限开例外。
        if self.action == 'view':
            return [AllowAny()]
        return super().get_permissions()

    @action(detail=True, methods=['post'])
    def view(self, request, pk=None):
        """记录一次资讯浏览，返回最新浏览量。"""
        instance = self.get_object()
        count = handle_view_count_increase(instance, 'news')
        return Response({'view_count': count})
    
    @action(detail=False, methods=['get'])
    def sources(self, request):
        """获取所有来源"""
        sources = News.objects.filter(is_active=True, source__isnull=False).exclude(source='').values_list('source', flat=True).distinct()
        return Response(sorted(list(sources)))
    
    @action(detail=False, methods=['get'])
    def search_suggestions(self, request):
        """获取搜索建议"""
        query = request.query_params.get('q', '').strip()
        if not query or len(query) < 2:
            return Response([])
        
        try:
            search_service = SearchService()
            suggestions = search_service.get_search_suggestions(query, 'news')
            return Response(suggestions)
        except Exception as e:
            logger.error(f"获取新闻搜索建议失败: {e}")
            return Response([])
    
    @action(detail=False, methods=['get'])
    def tags(self, request):
        """获取所有标签"""
        all_tags = set()
        news_with_tags = News.objects.filter(is_active=True, tags__isnull=False).exclude(tags='')
        
        for news in news_with_tags:
            if news.tags:
                tags = [tag.strip() for tag in news.tags.split(',') if tag.strip()]
                all_tags.update(tags)
        
        return Response(sorted(list(all_tags)))


# 政策法规视图
class PolicyViewSet(viewsets.ModelViewSet):
    """
    政策法规视图集

    提供非遗相关政策法规的管理，包括：
    - 政策列表查询（支持分页、搜索）
    - 政策详情查看（自动增加浏览量）
    - 按政策类型、发布机构筛选
    - 按标签筛选

    筛选参数：
    - search: 搜索关键词（标题、摘要、内容、政策编号、发布机构、标签）
    - policy_type: 按政策类型筛选
    - authority: 按发布机构筛选
    - tag: 按标签筛选
    """
    queryset = Policy.objects.filter(is_active=True).order_by('-publish_date')
    serializer_class = PolicySerializer
    permission_classes = [IsPublicReadOnly]
    pagination_class = CustomPagination
    
    def get_queryset(self):
        queryset = Policy.objects.filter(is_active=True)
        
        # 搜索功能 - 使用新的搜索服务
        search = self.request.query_params.get('search')
        if search:
            try:
                search_service = SearchService()
                queryset = search_service.search_policies(
                    query=search,
                    queryset=queryset
                )
            except Exception as e:
                logger.error(f"政策搜索失败: {e}")
                # 降级到原始搜索方式
                queryset = queryset.filter(
                    Q(title__icontains=search) | 
                    Q(summary__icontains=search) |
                    Q(content__icontains=search) |
                    Q(policy_number__icontains=search) |
                    Q(issuing_authority__icontains=search) |
                    Q(tags__icontains=search)
                )
        
        # 政策类型筛选
        policy_type = self.request.query_params.get('policy_type')
        if policy_type:
            queryset = queryset.filter(policy_type=policy_type)
        
        # 发布机构筛选
        authority = self.request.query_params.get('authority')
        if authority:
            queryset = queryset.filter(issuing_authority__icontains=authority)
        
        # 标签筛选
        tag = self.request.query_params.get('tag')
        if tag:
            queryset = queryset.filter(tags__icontains=tag)
            
        ordering = self.request.query_params.get('ordering', '-publish_date')
        allowed = {'publish_date', 'effective_date', 'id', 'view_count'}
        if ordering.lstrip('-') not in allowed:
            ordering = '-publish_date'
        return queryset.order_by(ordering, '-id')
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def retrieve(self, request, *args, **kwargs):
        """政策详情（纯读：浏览计数改由 POST view/ 显式记录）。"""
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data, headers={'Cache-Control': 'no-store'})

    def get_permissions(self):
        if self.action == 'view':
            return [AllowAny()]
        return super().get_permissions()

    @action(detail=True, methods=['post'])
    def view(self, request, pk=None):
        """记录一次政策浏览，返回最新浏览量。"""
        instance = self.get_object()
        count = handle_view_count_increase(instance, 'policy')
        return Response({'view_count': count})
    
    @action(detail=False, methods=['get'])
    def policy_types(self, request):
        """获取所有政策类型"""
        policy_types = Policy.objects.filter(is_active=True).values_list('policy_type', flat=True).distinct()
        type_choices = dict(Policy._meta.get_field('policy_type').choices)
        
        result = []
        for policy_type in policy_types:
            if policy_type in type_choices:
                result.append({
                    'value': policy_type,
                    'label': type_choices[policy_type]
                })
        
        return Response(result)
    
    @action(detail=False, methods=['get'])
    def issuing_authorities(self, request):
        """获取所有发布机构"""
        authorities = Policy.objects.filter(is_active=True).values_list('issuing_authority', flat=True).distinct()
        return Response(sorted(list(set(authorities))))
    
    @action(detail=False, methods=['get'])
    def tags(self, request):
        """获取所有标签"""
        all_tags = set()
        policies_with_tags = Policy.objects.filter(is_active=True, tags__isnull=False).exclude(tags='')
        
        for policy in policies_with_tags:
            if policy.tags:
                tags = [tag.strip() for tag in policy.tags.split(',') if tag.strip()]
                all_tags.update(tags)
        
        return Response(sorted(list(all_tags)))

    @action(detail=False, methods=['get'])
    def search_suggestions(self, request):
        """获取政策搜索建议（与 NewsViewSet 对称）"""
        query = request.query_params.get('q', '').strip()
        if not query or len(query) < 2:
            return Response([])
        try:
            suggestions = SearchService().get_search_suggestions(query, 'policy')
            return Response(suggestions)
        except Exception as e:
            logger.error(f"获取政策搜索建议失败: {e}")
            return Response([])

