#!/bin/sh
# First-boot schema and application account for the compose MySQL instance.
# Table structures are created by each service's own migrator.
set -eu

APP_USER="${MYSQL_APP_USER:-heritage}"
APP_PASSWORD="${MYSQL_APP_PASSWORD:?MYSQL_APP_PASSWORD is required}"

case "$APP_USER" in
    *[!A-Za-z0-9_]*)
        echo "MYSQL_APP_USER 仅允许字母/数字/下划线: $APP_USER" >&2
        exit 1
        ;;
esac
# SQL 字符串字面量转义：先转义反斜杠（MySQL 默认把 \\ 当转义符），再翻倍单引号；
# 拒绝换行（无法在单行 SQL 字面量中安全表达）。
case "$APP_PASSWORD" in
    *"
"*)
        echo "MYSQL_APP_PASSWORD 不能包含换行符" >&2
        exit 1
        ;;
esac
APP_PASSWORD_SQL=$(printf '%s' "$APP_PASSWORD" | sed -e 's/\\/\\\\/g' -e "s/'/''/g")
APP_USER_SQL=$(printf '%s' "$APP_USER" | sed "s/'/''/g")

MYSQL_PWD="${MYSQL_ROOT_PASSWORD}" mysql -uroot <<SQL
CREATE DATABASE IF NOT EXISTS heritage_db
    CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE DATABASE IF NOT EXISTS heritage_agent_v1
    CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER IF NOT EXISTS '${APP_USER_SQL}'@'%' IDENTIFIED BY '${APP_PASSWORD_SQL}';
GRANT ALL PRIVILEGES ON heritage_db.* TO '${APP_USER_SQL}'@'%';
GRANT ALL PRIVILEGES ON heritage_agent_v1.* TO '${APP_USER_SQL}'@'%';
FLUSH PRIVILEGES;
SQL
