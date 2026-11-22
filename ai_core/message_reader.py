"""按需读取本群记录引用的媒体。读取结果只在本轮问答内有效。"""

from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from datetime import datetime
import json
from urllib.parse import urlsplit

import httpx

import chat_rag
import helper_fun
from ai_core.llm import describe_chat_image


MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PATH = 9
PAGE_CHARS = 1200
_IMAGE_SLOT = asyncio.Lock()
_QQ_IMAGE_DOMAINS = ("qq.com", "qq.com.cn", "qpic.cn")


class ResourceUnavailable(ValueError):
    """附件不可用时，工具返回可供模型继续检索的线索。"""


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
    return "、".join(f"{'图片' if kind == 'image' else '合并转发'} path={list((*prefix, i))}"
                    for i, (kind, _) in enumerate(_attachments(content), 1))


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
        image = base64.b64decode(encoded, validate=True)
        if len(image) > MAX_IMAGE_BYTES:
            raise ResourceUnavailable("图片超过本轮读取大小")
        return image

    url = attrs.get("url") or ""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password
            or parsed.port not in (None, 80, 443)
            or not any(host == suffix or host.endswith("." + suffix)
                       for suffix in _QQ_IMAGE_DOMAINS)):
        raise ResourceUnavailable("缺少可读取的 QQ 图片地址")
    data = bytearray()
    async with httpx.AsyncClient(timeout=8) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(64 * 1024):
                if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                    raise ResourceUnavailable("图片超过本轮读取大小")
                data.extend(chunk)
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

    async def _live_parts(self, row) -> str | list:
        if not row["message_id"]:
            return ""
        live = await helper_fun.get_message(row["message_id"], timeout=8)
        if (not isinstance(live, dict) or str(live.get("group_id")) != str(self.group_id)
                or str(live.get("message_id")) != str(row["message_id"])):
            return ""
        return _node_parts(live)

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

    @staticmethod
    def _unavailable(record_id: int, resource: str) -> str:
        return (f"状态：unavailable。记录 #{record_id} 的{resource}当前无法读取。"
                "请查该记录的前后文、回复对象或群友回应，不要猜测资源内容。")

    async def read_forward(self, group_id: int, record_id: int, path: list[int], *,
                           offset: int = 0, limit: int = 5, node: int | None = None,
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
        lines = [f"外层转发者：{author}，记录 #{record_id}，内部节点共 {len(nodes)} 条"]
        if node is not None:
            if not 1 <= node <= len(nodes):
                return f"{lines[0]}，节点编号超出范围"
            start, end = node - 1, node
        else:
            start = max(0, offset)
            end = min(len(nodes), start + max(1, min(limit, 10)))
        chars = PAGE_CHARS if node is not None else 320
        cursor = max(0, char_offset) if node is not None else 0
        for i in range(start, end):
            item = nodes[i]
            if not isinstance(item, dict):
                lines.append(f"节点 {i + 1}：无法读取")
                continue
            content = _node_text(item)
            refs = attachment_refs(_node_parts(item), (*path, i + 1))
            suffix = f"；char_offset={cursor + chars} 可继续读取" if (
                node is not None and len(content) > cursor + chars) else ""
            lines.append(f"节点 {i + 1} {_node_author(item)}：{content[cursor:cursor + chars]}"
                         + (f"｜{refs}" if refs else "") + suffix)
        if node is None and end < len(nodes):
            lines.append(f"下一页 offset={end}；读取某条节点的全文可指定 node。")
        return "\n".join(lines)

    async def inspect_image(self, group_id: int, record_id: int, path: list[int], now=None) -> str:
        try:
            path = self._path(path)
        except ResourceUnavailable:
            return self._unavailable(record_id, "图片")
        key = (record_id, path)
        if key in self._images:
            return self._images[key]
        text = self._unavailable(record_id, "图片")
        try:
            row = await asyncio.to_thread(self._get_record, record_id)
            if row is not None:
                async with _IMAGE_SLOT:
                    image = await self._use_attachment(row, path, "image", _fetch_image)
                    result, usage = await describe_chat_image(image, _image_mime(image), self.question)
                self.usage["in"] += usage["in"]
                self.usage["out"] += usage["out"]
                if result:
                    text = f"记录 #{record_id} 的图片观察：{result}"
        except Exception:
            # 下载失败和识图接口失败都留下可继续检索的线索。
            pass
        self._images[key] = text
        return text
