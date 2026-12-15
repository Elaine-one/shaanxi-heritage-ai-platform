#!/usr/bin/env bash
# 生成仅本机使用的自签 TLS 证书（nginx 挂载 docker/nginx/certs/）。
# 幂等：已存在证书时不覆盖。默认生成覆盖 localhost / 127.0.0.1 的 10 年证书。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERT_DIR="${1:-$ROOT_DIR/docker/nginx/certs}"
CERT_FILE="$CERT_DIR/fullchain.pem"
KEY_FILE="$CERT_DIR/privkey.pem"

if [ -s "$CERT_FILE" ] && [ -s "$KEY_FILE" ]; then
    echo "TLS 证书已存在：$CERT_DIR（跳过生成）"
    exit 0
fi

if ! command -v openssl >/dev/null 2>&1; then
    echo "未找到 openssl，无法生成自签证书；请先安装 openssl（Git Bash / Linux / macOS 通常自带）。" >&2
    exit 1
fi

mkdir -p "$CERT_DIR"
openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
    -keyout "$KEY_FILE" -out "$CERT_FILE" \
    -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" >/dev/null 2>&1
chmod 600 "$KEY_FILE"
echo "已生成自签证书：$CERT_DIR"
