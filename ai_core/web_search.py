"""DeepSeek 服务端联网问答：搜索、读网页均由内置工具执行。"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urldefrag

import httpx

from ai_core.llm import get_client
from constant import DEEPSEEK_API_KEY


def _answer_with_sources(message: dict) -> str:
    text = (message.get("content") or "").strip()
    if not text:
        return "联网接口未返回有效回答，请稍后重试"

    # 联网回答仍可能带 Markdown；只去掉成对加粗和链接语法，保留文字及网址。
    text = re.sub(r"(?<![A-Za-z0-9_*])\*\*(?=\S)(.+?)(?<=\S)\*\*(?!\*)", r"\1", text)
    text = re.sub(r"\[([^\]\n]+)\]\((https?://(?:[^()\s]|\([^()\s]*\))+)\)",
                  r"\1：\2", text)

    # QQ 不会渲染接口的 annotations，补成可直接打开的来源链接。
    sources = []
    for annotation in message.get("annotations") or []:
        if annotation.get("type") != "url_citation":
            continue
        url = urldefrag((annotation.get("url_citation") or {}).get("url") or "")[0]
        if url.startswith(("https://", "http://")) and url not in sources:
            sources.append(url)
    missing = [url for url in sources[:3] if url not in text]
    if missing:
        text += "\n\n来源：\n" + "\n".join(missing)
    return text


async def search_answer(query: str, *, system: str, timeout: float) -> tuple[str, dict]:
    """单次请求完成服务端多步搜索；usage 是整轮用量，不在本地累计子步骤。"""
    usage = {"in": 0, "out": 0, "steps": 0, "calls": 0}
    try:
        client = await get_client()
        async with asyncio.timeout(timeout):
            response = await client.post(
                "https://api.deepseek.com/chat/completions",
                headers={"Authorization": "Bearer " + DEEPSEEK_API_KEY},
                json={
                    "model": "deepseek-flash",
                    "thinking": {"type": "enabled"},
                    "tools": [{"type": "deepseek_web_search"},
                              {"type": "deepseek_read_url"}],
                    "messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": query}],
                    "stream": False,
                    "max_tokens": 8192,
                },
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()

        tokens = data.get("usage") or {}
        usage["in"] = tokens.get("prompt_tokens") or 0
        usage["out"] = tokens.get("completion_tokens") or 0
        # 内置工具可能以 HTTP 200 返回生成错误，同时带有已消耗的用量。
        if error := data.get("error"):
            reason = error.get("message", str(error)) if isinstance(error, dict) else str(error)
            return f"联网搜索失败：{reason}", usage

        message = (data.get("choices") or [{}])[0].get("message") or {}
        steps = message.get("server_tool_calls") or []
        usage["steps"] = len(steps)
        usage["calls"] = sum(len(step.get("calls") or []) for step in steps)
        return _answer_with_sources(message), usage
    except (TimeoutError, httpx.TimeoutException):
        return f"联网搜索超过 {timeout:g} 秒，请缩小问题范围后再试", usage
    except httpx.HTTPStatusError as exc:
        return f"联网请求失败：HTTP {exc.response.status_code}", usage
    except httpx.HTTPError as exc:
        return f"联网请求失败：{type(exc).__name__}", usage
    except (ValueError, TypeError, AttributeError):
        return "联网接口返回格式异常，请稍后重试", usage
