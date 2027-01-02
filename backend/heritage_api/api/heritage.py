"""非遗主域视图：项目/资讯/政策公开查询与用户收藏管理。"""
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from django.db.models import Count, F, Prefetch, Q
import logging

from ..utils import (
    QueryParamError, handle_view_count_increase, parse_id_list, parse_query_bool,
)

from ..services import catalog
from ..models import Region, Category, Recognition, Heritage, UserFavorite, News, Policy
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
    
    仅查询公开目录。管理端另有修订与撤回入口。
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
        qs = catalog.projects(self.action == 'retrieve').filter(is_active=True)
        params = self.request.query_params
        if 'ids' in params:
            try:
                qs = qs.filter(pk__in=parse_id_list(params['ids']))
            except QueryParamError as exc:
                raise DRFValidationError(str(exc)) from None
        return catalog.select_projects(qs, params)

    @action(detail=False, methods=['get'])
    def homepage(self, request):
        return Response(self.get_serializer(catalog.homepage_projects(), many=True).data)

    @action(detail=False, methods=['get'])
    def categories(self, request):
        if request.user.is_staff and request.query_params.get('include_empty') == '1':
            return Response(list(Category.objects.order_by('name').values('id', 'name')))
        names = Heritage.objects.filter(is_active=True).order_by().values_list('category', flat=True).distinct()
        keys = dict(Category.objects.values_list('name', 'id'))
        return Response([{'id': keys.get(x, x), 'name': x} for x in sorted(set(names)) if x])

    @action(detail=False, methods=['get'])
    def levels(self, request):
        if request.user.is_staff and request.query_params.get('include_empty') == '1':
            return Response([*catalog.LEVELS, '联合国教科文组织'])
        levels = set(Recognition.objects.filter(project__is_active=True).values_list('level', flat=True))
        levels.update(Heritage.objects.filter(is_active=True).values_list('level', flat=True))
        return Response([x for x in catalog.LEVELS if x in levels] + sorted(x for x in levels if x and x not in catalog.LEVELS))

    @action(detail=False, methods=['get'])
    def regions(self, request):
        return Response(list(Region.objects.filter(parent_name='陕西省').order_by('name').values('id', 'name')))

    @action(detail=False, methods=['get'])
    def stats(self, request):
        qs = Heritage.objects.filter(is_active=True)
        counts = dict(qs.values('level').annotate(n=Count('id')).values_list('level', 'n'))
        listed = Recognition.objects.filter(project__is_active=True).values('level').annotate(
            count=Count('project_id', distinct=True)).order_by('level')
        return Response({'total': qs.count(), 'by_level': [
            {'level': level, 'count': counts.get(level, 0)} for level in catalog.LEVELS
        ], 'unranked': counts.get(None, 0) + counts.get('', 0), 'listed': list(listed)})

    @action(detail=False, methods=['get'], url_path='map')
    def cultural_map(self, request):
        items = list(self.get_queryset().prefetch_related('places__region'))
        refs = catalog.directory()
        points = [pt for project in items for pt in catalog.map_points(project, refs['cities'])]
        return Response(dict(projects=[catalog.card(x, refs) for x in items], points=points,
                             project_count=len(items), unique_points=len({(p['lng'], p['lat']) for p in points})))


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
    http_method_names = ['get', 'post', 'delete', 'head', 'options']
    queryset = UserFavorite.objects.all()
    serializer_class = UserFavoriteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 只返回当前登录用户的收藏
        queryset = UserFavorite.objects.filter(user=self.request.user).select_related('heritage').prefetch_related(
            'heritage__recognitions', 'heritage__areas__region', 'heritage__images__asset')
        
        # 同名项目或相同收藏时间可能跨页，必须有稳定的次排序键。
        orders = {
            'date-asc': ('created_at', 'pk'),
            'name-asc': ('heritage__name', 'pk'),
            'name-desc': ('-heritage__name', '-pk'),
        }
        ordering = orders.get(self.request.query_params.get('sort'), ('-created_at', '-pk'))
        return queryset.order_by(*ordering)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'], url_path='add')
    def add_favorite(self, request):
        user = request.user
        raw_heritage_id = request.data.get('heritage_id') if isinstance(request.data, dict) else None
        if raw_heritage_id is None or raw_heritage_id == '':
            return Response({'error': '缺少heritage_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        heritage_id = parse_positive_int_id(raw_heritage_id)
        if heritage_id is None:
            return Response({'error': 'heritage_id 参数无效'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            heritage = Heritage.objects.get(id=heritage_id, is_active=True)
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
        raw_heritage_id = request.data.get('heritage_id') if isinstance(request.data, dict) else None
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
    queryset = News.objects.select_related("cover_asset").filter(is_active=True).order_by('-publish_date')
    serializer_class = NewsSerializer
    permission_classes = [IsPublicReadOnly]
    pagination_class = CustomPagination
    
    def get_queryset(self):
        queryset = News.objects.select_related("cover_asset").filter(is_active=True)
        if self.action == 'list':
            # 项目图片只作列表配图，不能替代文章原图或后台封面。
            illustrated = Heritage.objects.filter(is_active=True, images__position=0).only(
                'id', 'name'
            ).annotate(cover_path=F('images__asset__path'))
            queryset = queryset.prefetch_related(
                Prefetch('projects', queryset=illustrated, to_attr='illustrated_projects')
            )
        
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
        if ordering.removeprefix('-') not in allowed:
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
        sources = News.objects.filter(is_active=True, source__isnull=False).exclude(source='')
        return Response(sorted(sources.order_by().values_list('source', flat=True).distinct()))
    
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
    queryset = Policy.objects.prefetch_related("attachments__asset").filter(is_active=True).order_by('-publish_date')
    serializer_class = PolicySerializer
    permission_classes = [IsPublicReadOnly]
    pagination_class = CustomPagination
    
    def get_queryset(self):
        queryset = Policy.objects.prefetch_related("attachments__asset").filter(is_active=True)
        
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
        if ordering.removeprefix('-') not in allowed:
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
        # 清掉模型默认日期排序，避免 DISTINCT 将发布日期不同的同类记录视为多项。
        types = Policy.objects.filter(is_active=True).order_by().values_list('policy_type', flat=True).distinct()
        present = set(types)
        return Response([{'value': code, 'label': label}
                         for code, label in Policy.POLICY_TYPE_CHOICES if code in present])

    @action(detail=False, methods=['get'])
    def issuing_authorities(self, request):
        """获取所有发布机构"""
        authorities = Policy.objects.filter(is_active=True).exclude(issuing_authority='')
        return Response(sorted(authorities.order_by().values_list('issuing_authority', flat=True).distinct()))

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

