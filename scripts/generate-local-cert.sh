#!/usr/bin/env bash
# 生成仅本机使用的自签 TLS 证书（nginx 挂载 docker/nginx/certs/）。
# 幂等：已存在证书时不覆盖。默认生成覆盖 localhost / 127.0.0.1 的 10 年证书。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERT_DIR="${1:-$ROOT_DIR/docker/nginx/certs}"
CERT_FILE="$CERT_DIR/fullchain.pem"
KEY_FILE="$CERT_DIR/privkey.pem"

if [ -f "$CERT_FILE" ] && [ -s "$CERT_FILE" ] && [ -f "$KEY_FILE" ] && [ -s "$KEY_FILE" ]; then
    echo "TLS 证书已存在：$CERT_DIR（跳过生成）"
    exit 0
fi

# 不能替换仅存的一半，也不能跟随失效的符号链接写入其他目录。
for file in "$CERT_FILE" "$KEY_FILE"; do
    if [ -e "$file" ] || [ -L "$file" ]; then
        echo "证书或私钥不完整，已保留原文件。请检查 $CERT_DIR" >&2
        exit 1
    fi
done

if ! command -v openssl >/dev/null 2>&1; then
    echo "未找到 openssl，无法生成自签证书；请先安装 openssl（Git Bash / Linux / macOS 通常自带）。" >&2
    exit 1
fi

umask 077
mkdir -p "$CERT_DIR"
# 生成失败时只清理本次创建的临时文件。用硬链接发布，避免并发时覆盖已有文件。
stage="$(mktemp -d "$CERT_DIR/.tls.XXXXXXXX")"
trap 'rm -f "$stage/privkey.pem" "$stage/fullchain.pem"; rmdir "$stage"' EXIT
if ! (
    cd "$stage" || exit 1
    # Git Bash 会将 /CN=... 当作文件路径转换。
    MSYS2_ARG_CONV_EXCL='*' openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
        -keyout privkey.pem -out fullchain.pem -subj "/CN=localhost" \
        -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
) >/dev/null 2>&1; then
    echo "生成自签证书失败（openssl req 返回错误）" >&2
    exit 1
fi
chmod 600 "$stage/privkey.pem"
ln "$stage/privkey.pem" "$KEY_FILE"
ln "$stage/fullchain.pem" "$CERT_FILE"
echo "已生成自签证书：$CERT_DIR"
