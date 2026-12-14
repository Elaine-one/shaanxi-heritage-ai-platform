#!/bin/sh
# First-boot schema and application account for the compose MySQL instance.
# Table structures are created by each service's own migrator.
set -eu

APP_PASSWORD="${MYSQL_APP_PASSWORD:-heritage-dev-password}"

mysql -uroot -p"${MYSQL_ROOT_PASSWORD}" <<SQL
CREATE DATABASE IF NOT EXISTS heritage_db
    CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE DATABASE IF NOT EXISTS heritage_agent_v1
    CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER IF NOT EXISTS 'heritage'@'%' IDENTIFIED BY '${APP_PASSWORD}';
GRANT ALL PRIVILEGES ON heritage_db.* TO 'heritage'@'%';
GRANT ALL PRIVILEGES ON heritage_agent_v1.* TO 'heritage'@'%';
FLUSH PRIVILEGES;
SQL
