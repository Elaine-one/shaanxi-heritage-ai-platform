# 部署镜像内置配置、前台、错误页和管理台，构建前先生成管理台静态资源。
FROM nginx:1.27-alpine

COPY docker/nginx/default.conf /etc/nginx/nginx.conf
COPY docker/nginx/locations.conf /etc/nginx/locations.conf
COPY frontend /srv/frontend
COPY docker/nginx/html /srv/errors
COPY backend/admin_static /srv/admin-static
