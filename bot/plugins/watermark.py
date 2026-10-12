"""回复单张图片并发送「豆包水印」，在本机合成后返回 PNG。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
import warnings
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from bot.plugin import Matcher, register
from bot.request import Reply, Request
from constant import FeatureName
from helper_fun import get_message


MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 16_000_000
DOWNLOAD_TIMEOUT = 15.0
WATERMARK_PATH = Path(__file__).resolve().parents[1] / "assets" / "watermark" / "doubao.png"

_REPLY = re.compile(r"\[CQ:reply,id=(-?\d+)(?:,[^\]]*)?\]")
_AT = re.compile(r"\[CQ:at,[^\]]*\]")
_IMAGE = re.compile(r"\[CQ:image,([^\]]*)\]")
_FORMATS = {"JPEG", "PNG", "WEBP"}


class WatermarkError(ValueError):
    """可以直接回给用户的取图或图像处理错误。"""


def _cq_unescape(value: str) -> str:
    # 先拆参数再还原逗号；&amp; 最后还原，避免重复解码文字里的实体。
    return (value.replace("&#91;", "[").replace("&#93;", "]")
            .replace("&#44;", ",").replace("&amp;", "&"))


def _extract_images(message: dict) -> list[dict[str, str]]:
    content = message.get("message")
    if isinstance(content, list):
        images = [dict(segment["data"]) for segment in content
                  if isinstance(segment, dict) and segment.get("type") == "image"
                  and isinstance(segment.get("data"), dict)]
        if images:
            return images

    text = content if isinstance(content, str) else message.get("raw_message", "")
    if not isinstance(text, str):
        return []
    return [dict((key, _cq_unescape(value))
                 for item in match.group(1).split(",") if "=" in item
                 for key, value in [item.split("=", 1)])
            for match in _IMAGE.finditer(text)]


def _check_size(data: bytes) -> bytes:
    if len(data) > MAX_INPUT_BYTES:
        raise WatermarkError("图片超过 10MB，请使用较小的图片")
    if not data:
        raise WatermarkError("图片内容为空，请重新发送图片后再试")
    return data


def _read_local_image(file_value: str) -> bytes | None:
    if file_value.startswith("file:"):
        uri = urlsplit(file_value)
        if uri.netloc not in ("", "localhost"):
            return None
        file_value = unquote(uri.path)
        if re.match(r"^/[A-Za-z]:/", file_value):
            file_value = file_value[1:]
    # 这里只读取本机文件；NapCat 容器自己的路径不可读时交给 URL 回退。
    if file_value.startswith(("\\\\", "//")):
        return None
    try:
        path = Path(file_value)
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_INPUT_BYTES:
            raise WatermarkError("图片超过 10MB，请使用较小的图片")
        with path.open("rb") as image_file:
            return _check_size(image_file.read(MAX_INPUT_BYTES + 1))
    except (OSError, ValueError) as exc:
        if isinstance(exc, WatermarkError):
            raise
        return None


async def _download_image(url: str) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WatermarkError("图片地址无法读取，请重新发送图片后再试")
    # 单独的客户端不携带连接 NapCat 时的 Bearer token。
    async with asyncio.timeout(DOWNLOAD_TIMEOUT):
        async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT,
                                     follow_redirects=True) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                size = response.headers.get("content-length", "")
                if size.isdigit() and int(size) > MAX_INPUT_BYTES:
                    raise WatermarkError("图片超过 10MB，请使用较小的图片")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > MAX_INPUT_BYTES:
                        raise WatermarkError("图片超过 10MB，请使用较小的图片")
                    data.extend(chunk)
                return _check_size(bytes(data))


async def _read_image(source: dict[str, str]) -> bytes:
    file_value = source.get("file") or ""
    url = source.get("url") or ""
    if not isinstance(file_value, str) or not isinstance(url, str):
        raise WatermarkError("图片信息不完整，请重新发送图片后再试")

    if file_value.startswith("base64://"):
        payload = file_value[len("base64://"):]
        if len(payload) > ((MAX_INPUT_BYTES + 2) // 3) * 4:
            raise WatermarkError("图片超过 10MB，请使用较小的图片")
        try:
            return _check_size(base64.b64decode(payload, validate=True))
        except binascii.Error as exc:
            raise WatermarkError("图片内容无效，请重新发送图片后再试") from exc

    if file_value and not file_value.startswith(("http://", "https://")):
        data = await asyncio.to_thread(_read_local_image, file_value)
        if data is not None:
            return data

    remote = url or (file_value if file_value.startswith(("http://", "https://")) else "")
    if remote:
        return await _download_image(remote)
    raise WatermarkError("无法读取这张图片，请重新发送图片后再试")


@lru_cache(maxsize=1)
def _load_watermark() -> Image.Image:
    try:
        with Image.open(WATERMARK_PATH) as image:
            return image.convert("RGBA")
    except OSError as exc:
        raise WatermarkError("水印素材暂时不可用，请联系管理员") from exc


def _apply_watermark(raw: bytes) -> bytes:
    _check_size(raw)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw)) as image:
                if getattr(image, "is_animated", False):
                    raise WatermarkError("暂不支持动图，请使用静态 JPEG、PNG 或 WebP 图片")
                if image.format not in _FORMATS:
                    raise WatermarkError("暂不支持这种图片格式，请使用静态 JPEG、PNG 或 WebP 图片")
                if image.width * image.height > MAX_PIXELS:
                    raise WatermarkError("图片像素过多，请使用不超过 1600 万像素的图片")
                image.load()
                oriented = ImageOps.exif_transpose(image)
                keep_alpha = oriented.mode in ("RGBA", "LA") or "transparency" in oriented.info
                result = oriented.convert("RGBA")

        watermark = _load_watermark()
        width, height = result.size
        short_side = min(width, height)
        margin = max(1, round(short_side * 0.02))
        available_width = max(1, width - 2 * margin)
        available_height = max(1, height - 2 * margin)
        scale = min(short_side * 0.16 / watermark.width,
                    available_width / watermark.width,
                    available_height / watermark.height)
        wm_width = max(1, round(watermark.width * scale))
        wm_height = max(1, round(watermark.height * scale))
        layer = watermark.resize((wm_width, wm_height), Image.Resampling.LANCZOS)
        position = (max(0, width - margin - wm_width), max(0, height - margin - wm_height))
        result.alpha_composite(layer, position)

        buffer = BytesIO()
        (result if keep_alpha else result.convert("RGB")).save(buffer, format="PNG")
        output = buffer.getvalue()
        if len(output) > MAX_OUTPUT_BYTES:
            raise WatermarkError("处理后的图片超过 10MB，请使用较小的图片")
        return output
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise WatermarkError("图片无法解析，请重新发送静态 JPEG、PNG 或 WebP 图片") from exc


@register
class FeatureDoubaoWatermark(Matcher):
    name = FeatureName.DOUBAO_WATERMARK
    # 当前普通功能为 0～15；98～100 是复读/定义/智能路由的兜底顺序。
    priority = 16
    abstract = False

    async def match(self, req: Request) -> Reply | None:
        command = _AT.sub("", _REPLY.sub("", req.msg)).strip()
        if command != "豆包水印":
            return None

        reply_ids = _REPLY.findall(req.msg)
        if len(reply_ids) != 1:
            return Reply.same_conversation(req, "请回复一张图片，并发送“豆包水印”")

        try:
            message = await asyncio.wait_for(get_message(int(reply_ids[0])), timeout=10.0)
            if not isinstance(message, dict):
                raise WatermarkError("回复的消息暂时无法读取，请重新发送图片后再试")
            if req.is_group and message.get("group_id") is not None \
                    and str(message["group_id"]) != str(req.group_id):
                raise WatermarkError("请回复当前群聊中的图片")
            images = _extract_images(message)
            if not images:
                raise WatermarkError("回复的消息里没有图片，请回复一张图片后再试")
            if len(images) != 1:
                raise WatermarkError("回复的消息里有多张图片，请回复只包含一张图片的消息")
            data = await _read_image(images[0])
            output = await asyncio.to_thread(_apply_watermark, data)
            payload = base64.b64encode(output).decode("ascii")
            return Reply.same_conversation(req, f"[CQ:image,file=base64://{payload}]")
        except WatermarkError as exc:
            return Reply.same_conversation(req, str(exc))
        except (httpx.HTTPError, TimeoutError):
            return Reply.same_conversation(req, "图片读取超时或链接已失效，请重新发送图片后再试")
        except Exception as exc:
            print(f"[豆包水印] 处理失败：{type(exc).__name__}")
            return Reply.same_conversation(req, "图片处理失败，请重新发送图片后再试")
