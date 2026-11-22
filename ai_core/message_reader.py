"""按需读取本群记录引用的媒体。读取结果只在本轮问答内有效。"""

from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import closing
from datetime import datetime
import json
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError

import chat_rag
import helper_fun
from ai_core.llm import describe_chat_image


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PATH = 9
PAGE_CHARS = 1200
FORWARD_PAGE_LIMIT = 10
FORWARD_PAGE_CHARS = 3600
FORWARD_PREVIEW_CHARS = 320
_IMAGE_SLOT = asyncio.Lock()
_QQ_IMAGE_DOMAINS = ("qq.com", "qq.com.cn", "qpic.cn")


class ResourceUnavailable(ValueError):
    """附件不可用时，工具返回可供模型继续检索的线索。"""


def _failure_reason(exc: Exception) -> str:
    """保留诊断所需的阶段和错误码，不回显带鉴权信息的请求。"""
    if isinstance(exc, (ResourceUnavailable, helper_fun.NapCatMessageError)):
        return str(exc)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, APITimeoutError)):
        return "超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"返回 HTTP {exc.response.status_code}"
    if isinstance(exc, APIStatusError):
        return f"返回 HTTP {exc.status_code}"
    if isinstance(exc, (httpx.RequestError, APIConnectionError)):
        return "连接失败"
    return f"异常（{type(exc).__name__}）"


def _card_ref(value: str) -> str | None:
    try:
        card = json.loads(value)
        if isinstance(card, dict) and card.get("app") == "com.tencent.multimsg":
            data = card.get("meta", {}).get("detail", {})
            return data.get("resid") or data.get("res_id")
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def _attachments(content: str | list) -> list[tuple[str, dict]]:
    if isinstance(content, str):
        segments = [(match[1], chat_rag.cq_params(match[2] or ""))
                    for match in chat_rag._CQ.finditer(content)]
    else:
        segments = [(seg.get("type"), seg["data"]) for seg in content
                    if isinstance(seg, dict) and isinstance(seg.get("data"), dict)]
    result = []
    for kind, data in segments:
        if kind in ("image", "forward"):
            result.append((kind, data))
        elif kind == "json" and (ref := _card_ref(data.get("data") or "")):
            result.append(("forward", {"id": ref}))
    return result


def attachment_refs(content: str | list, prefix: tuple = ()) -> str:
    refs = []
    for i, (kind, _) in enumerate(_attachments(content), 1):
        path = list((*prefix, i))
        if kind == "image":
            refs.append(f"图片 path={path}")
        else:
            refs.append(f"合并转发 path={path}（当前只看到卡片预览或占位，内部还未展开）")
    return "、".join(refs)


def _node_parts(node: dict) -> str | list:
    data = node["data"] if node.get("type") == "node" else node
    for field in ("message", "content", "raw_message"):
        value = data.get(field)
        if isinstance(value, (str, list)) and value:
            return value
    return ""


def _node_text(node: dict) -> str:
    parts = _node_parts(node)
    if isinstance(parts, str):
        return chat_rag._clean_content(parts)
    return "".join(
        str(segment.get("text") or "") if kind == "text"
        else f"@{segment.get('name') or segment.get('qq') or '未知'}" if kind == "at"
        else f"[{chat_rag._CQ_LABELS.get(kind, kind)}]"
        for part in parts if isinstance(part, dict)
        for kind, segment in ((part.get("type"), part.get("data")),)
        if kind and isinstance(segment, dict)
    )


def _node_author(node: dict) -> str:
    data = node["data"] if node.get("type") == "node" else node
    sender = data.get("sender") or data
    name = sender.get("nickname") or sender.get("name") or "未知发言者"
    try:
        stamp = datetime.fromtimestamp(float(data.get("time") or 0)).strftime("%m-%d %H:%M") \
            if data.get("time") else "时间未知"
    except (ValueError, TypeError, OSError, OverflowError):
        stamp = "时间未知"
    return f"{stamp} {name}"


def _image_mime(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ResourceUnavailable("图片格式无法识别")


async def _fetch_image(attrs: dict) -> bytes:
    value = attrs.get("file") or ""
    if isinstance(value, str) and value.startswith("base64://"):
        encoded = value.removeprefix("base64://")
        if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise ResourceUnavailable("图片超过本轮读取大小")
        try:
            image = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise ResourceUnavailable("QQ 提供的图片数据无法解码") from exc
        if len(image) > MAX_IMAGE_BYTES:
            raise ResourceUnavailable("图片超过本轮读取大小")
        return image

    url = attrs.get("url") or ""
    if not url:
        raise ResourceUnavailable("消息没有提供图片地址")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        allowed = (parsed.scheme in ("http", "https") and not parsed.username and not parsed.password
                   and parsed.port in (None, 80, 443)
                   and any(host == suffix or host.endswith("." + suffix)
                           for suffix in _QQ_IMAGE_DOMAINS))
    except (ValueError, TypeError) as exc:
        raise ResourceUnavailable("图片地址格式无效") from exc
    if not allowed:
        raise ResourceUnavailable("图片地址不是支持的 QQ 图片链接")
    data = bytearray()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                        raise ResourceUnavailable("QQ 图片超过本轮读取大小")
                    data.extend(chunk)
    except httpx.HTTPError as exc:
        raise ResourceUnavailable(f"QQ 图片下载{_failure_reason(exc)}") from exc
    if not data:
        raise ResourceUnavailable("QQ 图片下载返回空文件")
    return bytes(data)


class MessageReader:
    def __init__(self, group_id: int, question: str, usage: dict):
        self.group_id = group_id
        self.question = question
        self.usage = usage
        self._forwards: dict[str, list | None] = {}
        self._images: dict[tuple, str] = {}

    def _get_record(self, record_id: int):
        with closing(chat_rag._connect()) as conn:
            return conn.execute("SELECT * FROM chat_history WHERE group_id=? AND id=?",
                                (self.group_id, record_id)).fetchone()

    async def _live_parts(self, row, *, strict=False) -> str | list:
        if not row["message_id"]:
            if strict:
                raise ResourceUnavailable("本地记录没有 QQ 消息 ID")
            return ""
        live = await helper_fun.get_message(row["message_id"], timeout=8, strict=strict)
        if (not isinstance(live, dict) or str(live.get("group_id")) != str(self.group_id)
                or str(live.get("message_id")) != str(row["message_id"])):
            if strict:
                raise ResourceUnavailable("未返回匹配的本群原消息")
            return ""
        parts = _node_parts(live)
        if strict and not parts:
            raise ResourceUnavailable("原消息中没有可读取的内容")
        return parts

    async def _nodes(self, attrs: dict) -> list:
        if isinstance(attrs.get("content"), list) and attrs["content"]:
            return attrs["content"]
        ref = attrs.get("id") or attrs.get("res_id") or attrs.get("forward_id")
        if not ref:
            raise ResourceUnavailable("没有可用的转发标识")
        ref = str(ref)
        if ref not in self._forwards:
            self._forwards[ref] = None
            self._forwards[ref] = await helper_fun.get_forward_messages(ref)
        if not self._forwards[ref]:
            raise ResourceUnavailable("NapCat 未返回转发正文")
        return self._forwards[ref]

    async def _resolve(self, content: str | list, path: tuple[int, ...]) -> tuple[str, dict]:
        for offset in range(0, len(path), 2):
            attachments = _attachments(content)
            if path[offset] > len(attachments):
                raise ResourceUnavailable("附件编号不存在")
            kind, attrs = attachments[path[offset] - 1]
            if offset == len(path) - 1:
                return kind, attrs
            if kind != "forward":
                raise ResourceUnavailable("附件路径没有指向转发节点")
            nodes = await self._nodes(attrs)
            node_index = path[offset + 1]
            if node_index > len(nodes) or not isinstance(nodes[node_index - 1], dict):
                raise ResourceUnavailable("转发节点不存在")
            content = _node_parts(nodes[node_index - 1])
        raise ResourceUnavailable("缺少附件路径")

    @staticmethod
    def _path(path: list[int]) -> tuple[int, ...]:
        if (not path or len(path) > MAX_PATH or len(path) % 2 != 1
                or any(type(i) is not int or i < 1 for i in path)):
            raise ResourceUnavailable("附件路径格式无效")
        return tuple(path)

    async def _use_attachment(self, row, path: tuple[int, ...], kind: str, read):
        archived = row["raw_content"] or ""
        try:
            found, attrs = await self._resolve(archived, path)
            if kind != found:
                raise ResourceUnavailable("附件类型不匹配")
            return await read(attrs)
        except (ResourceUnavailable, httpx.HTTPError, ValueError, KeyError):
            live = await self._live_parts(row)
            if not live or live == archived:
                raise
            found, attrs = await self._resolve(live, path)
            if kind != found:
                raise ResourceUnavailable("附件类型不匹配")
            return await read(attrs)

    async def _image_bytes(self, row, path: tuple[int, ...]) -> bytes:
        async def image_attrs(content):
            kind, attrs = await self._resolve(content, path)
            if kind != "image":
                raise ResourceUnavailable("附件路径没有指向图片")
            return attrs

        saved = None
        try:
            saved = await image_attrs(row["raw_content"] or "")
            return await _fetch_image(saved)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            first = _failure_reason(exc)

        try:
            live = await image_attrs(await self._live_parts(row, strict=True))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ResourceUnavailable(f"{first}；NapCat 回读原消息：{_failure_reason(exc)}") from exc

        if saved is not None and all(live.get(key) == saved.get(key) for key in ("url", "file")):
            raise ResourceUnavailable(f"{first}；NapCat 回读后没有返回新的图片地址")
        try:
            return await _fetch_image(live)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise ResourceUnavailable(f"{first}；NapCat 回读后：{_failure_reason(exc)}") from exc

    @staticmethod
    def _unavailable(record_id: int, resource: str, reason: str = "") -> str:
        detail = f"失败原因：{reason}。" if reason else ""
        return (f"状态：unavailable。记录 #{record_id} 的{resource}当前无法读取。{detail}"
                "请查该记录的前后文、回复对象或群友回应，不要猜测资源内容。")

    async def read_forward(self, group_id: int, record_id: int, path: list[int], *,
                           offset: int = 0, limit: int = FORWARD_PAGE_LIMIT, node: int | None = None,
                           char_offset: int = 0, now=None) -> str:
        try:
            path = self._path(path)
            row = await asyncio.to_thread(self._get_record, record_id)
            if row is None:
                return self._unavailable(record_id, "合并转发")
            nodes = await self._use_attachment(row, path, "forward", self._nodes)
        except (ResourceUnavailable, httpx.HTTPError, ValueError, KeyError):
            return self._unavailable(record_id, "合并转发")

        author = row["name"] + ("（机器人）" if row["is_bot"] else "")
        heading = f"外层转发者：{author}，记录 #{record_id}，内部节点共 {len(nodes)} 条"
        if node is not None:
            if not 1 <= node <= len(nodes):
                return f"{heading}，节点编号超出范围"
            start, end = node - 1, node
        else:
            start = max(0, offset)
            if start >= len(nodes):
                return f"{heading}，offset={start} 超出范围"
            end = min(len(nodes), start + max(1, min(limit, FORWARD_PAGE_LIMIT)))
        chars = PAGE_CHARS if node is not None else FORWARD_PREVIEW_CHARS
        cursor = max(0, char_offset) if node is not None else 0
        lines = []
        remaining = FORWARD_PAGE_CHARS
        for i in range(start, end):
            item = nodes[i]
            if not isinstance(item, dict):
                line = f"节点 {i + 1}：无法读取"
            else:
                content = _node_text(item)
                refs = attachment_refs(_node_parts(item), (*path, i + 1))
                line = f"节点 {i + 1} {_node_author(item)}：{content[cursor:cursor + chars]}"
                if len(content) > cursor + chars:
                    line += (f"（char_offset={cursor + chars} 可继续读取）" if node is not None
                             else "（正文已截取，可指定 node 读全文）")
                if refs:
                    line += f"｜{refs}"
            if node is None and lines and len(line) > remaining:
                break
            lines.append(line)
            remaining -= len(line) + 1
        end = start + len(lines)
        coverage = f"已展开第 {start + 1}–{end} 条，共 {len(nodes)} 条"
        if start == 0 and end == len(nodes):
            coverage += "（本页包含全部节点）"
        elif node is None and end < len(nodes):
            lines.append(f"下一页 offset={end}")
        return "\n".join([heading, coverage, *lines])

    async def inspect_image(self, group_id: int, record_id: int, path: list[int], now=None) -> str:
        try:
            path = self._path(path)
        except ResourceUnavailable as exc:
            return self._unavailable(record_id, "图片", str(exc))
        key = (record_id, path)
        if key in self._images:
            return self._images[key]
        stage = "查找图片记录"
        try:
            row = await asyncio.to_thread(self._get_record, record_id)
            if row is None:
                raise ResourceUnavailable("本群没有这条记录")
            stage = "取图"
            async with _IMAGE_SLOT:
                image = await self._image_bytes(row, path)
                stage = "检查图片格式"
                mime = _image_mime(image)
                stage = "DeepSeek 识图请求"
                result, usage = await describe_chat_image(image, mime, self.question)
            self.usage["in"] += usage["in"]
            self.usage["out"] += usage["out"]
            if not result:
                raise ResourceUnavailable("未返回识图结果")
            text = f"记录 #{record_id} 的图片观察：{result}"
        except Exception as exc:
            text = self._unavailable(record_id, "图片", f"{stage}：{_failure_reason(exc)}")
        self._images[key] = text
        return text
