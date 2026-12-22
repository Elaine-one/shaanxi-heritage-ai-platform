# Production nginx image: configuration, visitor site and error pages are baked
# into the image so deployment needs no source bind mounts.
FROM nginx:1.27-alpine

COPY docker/nginx/default.conf /etc/nginx/nginx.conf
COPY docker/nginx/locations.conf /etc/nginx/locations.conf
COPY frontend /srv/frontend
COPY html /srv/errors
COPY backend/admin_static /srv/admin-static
