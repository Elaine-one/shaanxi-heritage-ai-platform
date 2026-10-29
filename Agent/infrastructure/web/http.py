"""Keyless Bing Lite search and safe webpage text extraction tools.

External pages are untrusted evidence. This module intentionally offers no
arbitrary HTTP method, request headers, or model-controlled search endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from Agent.core.contracts import ErrorCode, HarnessError, HarnessRuntimeError, utc_now

_BING_SEARCH_URL = "https://cn.bing.com/search"
_MAX_RESPONSE_BYTES = 2_000_000
_MAX_PAGE_TEXT = 8_000
_MAX_REDIRECTS = 3
_TIMEOUT = httpx.Timeout(12.0, connect=5.0)
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home")


class WebResearchError(HarnessRuntimeError):
    """Safe provider category; no URL, remote response or credential."""
    def __init__(self, message, *, reason="unavailable"):
        if reason not in {"unavailable", "rate_limited", "invalid_response", "oversize", "no_text"}:
            raise ValueError("unknown web failure kind")
        super().__init__(HarnessError(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE, message=message,
            retryable=reason in {"unavailable", "rate_limited"}, details={"failure_kind": reason}))


class _TextExtractor(HTMLParser):
    # 联系方式常被放在 footer/address；跳过 footer 会把可核实信息一并丢掉，
    # 故只跳过纯装饰/脚本，正文容器按块分隔。
    _SKIP = {"script", "style", "noscript", "svg", "nav", "header", "aside", "iframe"}
    _BLOCK = {"article", "main", "p", "li", "h1", "h2", "h3", "h4", "br", "tr",
              "section", "address", "dl", "dt", "dd", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.parts: list[str] = []
        self.title = ""
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag in self._SKIP:
            self.skip_depth += 1
        if not self.skip_depth and tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in self._SKIP and self.skip_depth:
            self.skip_depth -= 1
        if not self.skip_depth and tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if not self.skip_depth and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        # 行内节点之间不加分隔会把英文粘成一个词（"Shanxi"+"Opera"）；
        # 仅当两侧都是 ASCII 字母数字时补一个空格，中文仍按原样相连。
        merged = []
        for part in self.parts:
            if merged and part and part[0].isascii() and part[0].isalnum():
                previous = merged[-1]
                if previous and previous[-1].isascii() and previous[-1].isalnum():
                    merged.append(" ")
            merged.append(part)
        raw = "".join(merged)
        return "\n".join(line.strip() for line in raw.splitlines() if line.strip())


def _charset_from_header(content_type: str) -> str | None:
    match = re.search(r"charset\s*=\s*\"?([\w\-]+)", content_type or "", re.IGNORECASE)
    return match.group(1) if match else None


def _charset_from_meta(body: bytes) -> str | None:
    head = body[:4096].decode("latin-1", "ignore")
    match = re.search(r"<meta[^>]+charset\s*=\s*[\"']?\s*([\w\-]+)", head, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(
        r"<meta[^>]+content\s*=\s*[\"'][^\"']*charset\s*=\s*([\w\-]+)",
        head, re.IGNORECASE)
    return match.group(1) if match else None


def _normalized_charset(name: str) -> str:
    value = (name or "").strip().lower()
    if value in {"gb2312", "gbk", "x-gbk", "gb_2312-80", "cp936"}:
        return "gb18030"  # 超集；避免 gb2312 对生僻字报错
    return value


def decode_html(body: bytes, content_type: str = "") -> tuple[str, str]:
    """按声明的 charset 解码，兼容「声明 GBK、实际 UTF-8」的常见页面。

    顺序：BOM/显式 UTF-8 → UTF-8 严格 → 声明编码严格 → GB18030 → 替换解码。
    先试 UTF-8 是有意的：GBK 字节流几乎不可能通过 UTF-8 严格解码，而
    「声明 GBK、实际 UTF-8」的页面用 GBK 解码会**成功但乱码**（不报错）。
    """
    if body.startswith(b"\xef\xbb\xbf"):
        return body[3:].decode("utf-8", "replace"), "utf-8"
    declared = _normalized_charset(
        _charset_from_header(content_type) or _charset_from_meta(body) or "")
    candidates = ["utf-8"]
    if declared and declared not in candidates:
        candidates.append(declared)
    if "gb18030" not in candidates:
        candidates.append("gb18030")
    for encoding in candidates:
        try:
            return body.decode(encoding), encoding
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace"), "utf-8-replaced"


def page_metadata(body: bytes, *, content_type: str = "") -> dict:
    """正文之外的核实用元数据（有界、稳定、无凭据）。"""
    return {"content_type": (content_type or "").split(";")[0].strip()[:120],
            "content_sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body)}


class _BingResults(HTMLParser):
    """Extract ordinary Bing result cards without depending on brittle selectors."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_result = False
        self.result_depth = 0
        self.in_heading = 0
        self.in_link = 0
        self.in_snippet = 0
        self.current: dict[str, str] | None = None
        self.items: list[dict[str, str]] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "li" and "b_algo" in classes:
            self.in_result = True
            self.result_depth = 1
            self.current = {"title": "", "url": "", "snippet": ""}
        elif self.in_result:
            if tag == "li":
                self.result_depth += 1
            if tag == "h2":
                self.in_heading += 1
            if tag == "a" and self.in_heading and self.current is not None:
                self.in_link += 1
                self.current["url"] = attrs.get("href", "")
            if tag in {"p", "div"} and (tag == "p" or "b_caption" in classes or "b_snippet" in classes):
                self.in_snippet += 1

    def handle_endtag(self, tag):
        if not self.in_result:
            return
        if tag == "a" and self.in_link:
            self.in_link -= 1
        if tag == "h2" and self.in_heading:
            self.in_heading -= 1
        if tag in {"p", "div"} and self.in_snippet:
            self.in_snippet -= 1
        if tag == "li":
            self.result_depth -= 1
            if self.result_depth <= 0:
                if self.current and self.current["title"] and self.current["url"]:
                    self.items.append(self.current)
                self.current = None
                self.in_result = False

    def handle_data(self, data):
        if not self.in_result or self.current is None:
            return
        text = " ".join(data.split())
        if not text:
            return
        if self.in_heading:
            self.current["title"] += text
        elif self.in_snippet:
            self.current["snippet"] += (" " if self.current["snippet"] else "") + text


def _validate_public_https_url(url: str) -> tuple[str, str]:
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("网页地址无效")
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise ValueError("网页地址无效") from None
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme.lower() != "https" or not host or parts.username or parts.password:
        raise ValueError("仅支持公开 HTTPS 网页地址")
    if port not in (None, 443) or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError("网页地址不允许访问")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("网页地址不允许访问")
    return host, url.strip()


async def _assert_public_resolution(host: str) -> tuple[str, ...]:
    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo, host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
        )
    except OSError:
        records = ()
    addresses = {record[4][0] for record in records}
    # Some local network stacks synthesize 198.18/15 for every external name.
    # Never allow that range. Resolve the real public destination separately,
    # then pin the actual connection instead of resolving the name twice.
    if not addresses or all(ipaddress.ip_address(value) in ipaddress.ip_network("198.18.0.0/15")
                            for value in addresses):
        addresses = set(await _resolve_public_doh(host))
    if not addresses or any(ipaddress.ip_address(value).version != 4 or not ipaddress.ip_address(value).is_global for value in addresses):
        raise ValueError("网页地址不允许访问")
    return tuple(sorted(addresses))


async def _resolve_public_doh(host):
    # 主用 dns.google；网络波动时按序尝试备用 DoH 端点（cloudflare），
    # 全部失败才判解析不可用——单一上游故障不应放大成能力缺席。
    last_status_error = None
    for resolver_url in ("https://dns.google/resolve",
                         "https://cloudflare-dns.com/dns-query"):
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
                if "cloudflare" in resolver_url:
                    response = await _get_limited(client, resolver_url,
                                                  {"name": host, "type": "A"}, max_bytes=16384)
                else:
                    response = await _get_limited(client, resolver_url,
                                                  {"name": host, "type": "A"}, max_bytes=16384)
            if response.status_code != 200:
                last_status_error = f"resolver {resolver_url} status {response.status_code}"
                continue
            addresses = _parse_doh_response(response, host, resolver_url)
            return addresses
        except WebResearchError:
            raise
        except Exception as exc:  # noqa: BLE001 — 记录后尝试下一上游
            last_status_error = f"resolver {resolver_url} {type(exc).__name__}"
            continue
    raise WebResearchError("公网地址解析暂时不可用")
    try:
        data = response.json()
        questions = data["Question"]
        if data["Status"] != 0 or len(questions) != 1 or questions[0]["name"].rstrip(".").casefold() != host.casefold():
            raise ValueError()
        addresses = {row["data"] for row in data.get("Answer", []) if row.get("type") == 1}
        if not addresses or any(not ipaddress.IPv4Address(value).is_global for value in addresses):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise WebResearchError("公网地址解析没有有效结果", reason="invalid_response") from None
    return tuple(sorted(addresses))

def _parse_doh_response(response, host, resolver_url):
    try:
        data = response.json()
        questions = data["Question"]
        if data["Status"] != 0 or len(questions) != 1 or questions[0]["name"].rstrip(".").casefold() != host.casefold():
            raise ValueError()
        addresses = {row["data"] for row in data.get("Answer", []) if row.get("type") == 1}
        if not addresses or any(not ipaddress.IPv4Address(value).is_global for value in addresses):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise WebResearchError("公网地址解析没有有效结果", reason="invalid_response") from None
    return tuple(sorted(addresses))


#: 出站请求头。``Accept-Encoding`` 是**显式且刻意**的：不申领 brotli。
#: 真机教训（2026-10-04）：不写该头时 httpx 会申领 ``br``，Bing 照办返回
#: brotli 内容，而本机 httpx 的 brotli 解码失败 → 整个 ``internet_search``
#: 抛 ``DecodingError``、被归一化为"联网搜索暂时不可用"——**工具从上线起
#: 在真机上一直不可用**，静态测试与替身 client 都测不到（它们不压缩）。
_REQUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "Mozilla/5.0 (compatible; HeritageResearch/1.0)",
}


async def _get_limited(client: httpx.AsyncClient, url: str, params=None, *, connect_ip=None,
                       max_bytes=_MAX_RESPONSE_BYTES) -> httpx.Response:
    headers = dict(_REQUEST_HEADERS)
    extensions = {}
    if connect_ip is not None:
        if ipaddress.ip_address(connect_ip).version != 4 or not ipaddress.ip_address(connect_ip).is_global:
            raise ValueError("网页连接目标不允许访问")
        original = httpx.URL(url)
        headers["Host"] = original.raw_host.decode("ascii")
        extensions["sni_hostname"] = headers["Host"]
        url = str(original.copy_with(host=connect_ip))
    async with client.stream("GET", url, params=params, follow_redirects=False,
                             headers=headers, extensions=extensions) as response:
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > max_bytes:
                raise WebResearchError("网页内容过大，已停止读取", reason="oversize")
        # ``aiter_bytes()`` 返回的**已是解压后**的字节；把原来的实体头照抄进
        # 新 Response 会让读取方**再解压一次**（真机表现为
        # ``DecodingError: Error -3 while decompressing data: incorrect header
        # check``，被归一化成"联网搜索暂时不可用"）。故剥掉已失效的
        # content-encoding / content-length。
        headers = {
            key: value for key, value in response.headers.items()
            if key.lower() not in ("content-encoding", "content-length")
        }
        return httpx.Response(
            status_code=response.status_code, headers=headers,
            content=bytes(body), request=response.request,
        )


