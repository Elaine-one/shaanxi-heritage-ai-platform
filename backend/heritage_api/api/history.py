from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from ..models import Heritage, UserHistory
from ..serializers.heritage import HeritageSerializer, UserHistorySerializer
from ..utils import parse_positive_int_id
from django.utils import timezone

class UserHistoryViewSet(viewsets.ModelViewSet):
    """
    用户浏览历史视图集

    管理用户的非遗项目浏览历史，包括：
    - 查看浏览历史列表
    - 添加浏览记录
    - 清除所有浏览历史
    - 删除特定浏览记录

    需要用户登录才能操作。
    """
    http_method_names = ['get', 'post', 'delete', 'head', 'options']
    permission_classes = [IsAuthenticated]
    serializer_class = UserHistorySerializer
    
    def get_queryset(self):
        # 用户只能访问自己的浏览历史
        return (UserHistory.objects.filter(user=self.request.user).order_by('-visit_time', '-pk')
                .select_related('heritage').prefetch_related(
                    'heritage__recognitions', 'heritage__areas__region', 'heritage__images__asset'))
    
    @action(detail=False, methods=['post'])
    def add(self, request):
        """添加浏览历史记录"""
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
        
        # 获取或创建历史记录，如果已存在则更新访问时间
        history_record, created = UserHistory.objects.get_or_create(
            user=request.user,
            heritage=heritage,
        )
        if not created:
            UserHistory.objects.filter(pk=history_record.pk).update(visit_time=timezone.now())
        
        return Response({
            'message': '浏览历史已添加',
            'heritage_id': heritage_id,
            'created': created
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
    
    @action(detail=False, methods=['get'])
    def list_history(self, request):
        """获取用户浏览历史列表"""
        history_records = self.get_queryset().select_related('heritage')
        
        from ..services.catalog import directory
        context = {'compact': True, 'directory': directory()}
        history_data = []
        for record in history_records:
            heritage_data = HeritageSerializer(record.heritage, context=context).data
            heritage_data['visit_time'] = record.visit_time
            history_data.append(heritage_data)
        
        return Response(history_data)
    
    @action(detail=False, methods=['delete'])
    def clear(self, request):
        """清除用户所有浏览历史"""
        deleted_count = self.get_queryset().delete()[0]
        return Response({
            'message': f'已清除 {deleted_count} 条浏览历史记录'
        })
    
    @action(detail=False, methods=['delete'])
    def remove(self, request):
        """删除特定的浏览历史记录"""
        raw_heritage_id = request.data.get('heritage_id') if isinstance(request.data, dict) else None
        if raw_heritage_id is None or raw_heritage_id == '':
            return Response({'error': '缺少heritage_id参数'}, status=status.HTTP_400_BAD_REQUEST)

        heritage_id = parse_positive_int_id(raw_heritage_id)
        if heritage_id is None:
            return Response({'error': 'heritage_id 参数无效'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            history_record = self.get_queryset().get(heritage_id=heritage_id)
            history_record.delete()
            return Response({'message': '浏览历史记录已删除'})
        except UserHistory.DoesNotExist:
            return Response({'error': '浏览历史记录不存在'}, status=status.HTTP_404_NOT_FOUND)