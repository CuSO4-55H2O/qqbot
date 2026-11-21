"""轻量联网工具：DDGS 搜索 + HTTP 下载 HTML、提取正文，无浏览器进程。"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import httpx

SEARCH_ENGINES = ("duckduckgo", "brave", "google")
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_PAGE_CHARS = 6000
_TIMEOUT = 15.0
_web_lock = asyncio.Lock()
# 同步搜索即使被整轮超时取消等待，也只占一个工作线程。
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="web-search")
_client: httpx.AsyncClient | None = None


def _search(query: str, count: int, engine: str) -> list[dict]:
    from ddgs import DDGS

    DDGS.threads = 1
    return DDGS(timeout=10).text(query, max_results=count, backend=engine, region="cn-zh")


async def search_web(query: str, count: int = 4, engine: str = "duckduckgo") -> str:
    query = (query or "").strip()
    if not query:
        return "（未提供搜索词）"
    if engine not in SEARCH_ENGINES:
        return "（不支持的搜索引擎，可选：duckduckgo、brave、google）"
    count = max(1, min(int(count), 8))
    try:
        async with _web_lock:
            pages = await asyncio.get_running_loop().run_in_executor(
                _worker, _search, query, count, engine)
    except Exception as exc:
        if str(exc) == "No results found.":
            # DDGS 在验证码/限流时也可能报这个错误，不能断言没有匹配网页。
            return f"（{engine} 未返回可用结果，可能没有匹配或触发访问限制；可换词或引擎。）"
        return f"（搜索引擎 {engine} 请求失败：{type(exc).__name__}。可换引擎或关键词。）"
    if not pages:
        return f"（{engine} 未找到相关结果，可换关键词或引擎。）"
    return "\n\n".join(
        f"[{index}] {page.get('title', '')}\n{page.get('body', '')[:400]}\n"
        f"来源: {page.get('href', '')}"
        for index, page in enumerate(pages[:count], 1))


async def _check_public_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        raise ValueError("仅支持公开 HTTP/HTTPS 网页")
    # 地址来自模型和群消息，避免读取本机、容器内服务或云主机元数据。
    addresses = await asyncio.get_running_loop().getaddrinfo(
        parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
        type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global
                            for item in addresses):
        raise ValueError("不能读取内网或本机地址")


def _extract_text(html: bytes) -> str:
    from trafilatura import extract

    return (extract(html, include_comments=False, include_tables=False,
                    fast=True) or "")[:MAX_PAGE_CHARS]


async def read_webpage(url: str) -> str:
    global _client
    try:
        async with _web_lock, asyncio.timeout(_TIMEOUT):
            if _client is None:
                _client = httpx.AsyncClient(
                    timeout=_TIMEOUT,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; QQBotWebReader/1.0)"},
                    limits=httpx.Limits(max_connections=1, max_keepalive_connections=1))
            for _ in range(6):
                await _check_public_url(url)
                async with _client.stream("GET", url) as response:
                    if response.is_redirect:
                        url = str(response.url.join(response.headers["location"]))
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").split(";")[0].lower()
                    if content_type not in ("text/html", "application/xhtml+xml", "text/plain"):
                        return f"（网页格式不支持：{content_type or '未知'}，请选择 HTML 或纯文本页面）"
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and int(length) > MAX_PAGE_BYTES:
                        return "（网页超过 2MB，请选择其他来源）"
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(body) + len(chunk) > MAX_PAGE_BYTES:
                            return "（网页超过 2MB，请选择其他来源）"
                        body.extend(chunk)
                    if content_type == "text/plain":
                        text = body.decode(response.encoding or "utf-8", errors="replace")[:MAX_PAGE_CHARS]
                    else:
                        text = await asyncio.get_running_loop().run_in_executor(
                            _worker, _extract_text, bytes(body))
                    if not text.strip():
                        return f"（网页没有可提取的正文，可能需要 JavaScript、登录或验证：{url}）"
                    return f"来源: {url}\n正文（最多 {MAX_PAGE_CHARS} 字符）:\n{text}"
            return "（网页重定向过多，请选择其他来源）"
    except (ValueError, httpx.HTTPError, OSError, TimeoutError) as exc:
        return f"（网页读取失败：{exc}）"
