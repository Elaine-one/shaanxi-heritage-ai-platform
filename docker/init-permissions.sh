#!/bin/sh
# 一次性准备非 root 应用容器（uid/gid 10001）可写的宿主目录与命名卷。
# Docker 自动创建的挂载目录和已有数据卷可能归 root 所有。
# 只处理应用需要写入的目录，不触碰 Agent/data 下的模型/语料等只读资产。
set -eu

APP_UID=10001
APP_GID=10001

mkdir -p \
    /writable/agent-data/runtime \
    /writable/agent-logs \
    /writable/backend-media \
    /writable/backend-logs \
    /writable/catalog \
    /writable/backups \
    /writable/agent-data/knowledge \
    /writable/staticfiles

# 只授权目录本身，不递归更改已有备份、索引与模型。
chown "$APP_UID:$APP_GID" /writable/backups /writable/agent-data/knowledge

chown -R "${APP_UID}:${APP_GID}" \
    /writable/agent-data/runtime \
    /writable/agent-logs \
    /writable/backend-media \
    /writable/backend-logs \
    /writable/catalog \
    /writable/staticfiles

# Agent/data 顶层需可创建 runtime/ 子目录（无 runtime 时上面的 mkdir 已创建并属主化）
chown "${APP_UID}:${APP_GID}" /writable/agent-data
