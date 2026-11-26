"""聚合检索的只读工具（agent 通路专用）。

设计要点：
- **只读**：只走 SELECT，不给裸 SQL；工具入参是关键词，不是查询语句。
- **以单条消息为匹配单位**（不像单点检索那样做话题簇扩散）——聚合要的是"谁的哪句话"。
- 命中条默认带 ±CONTEXT 条上下文（群聊短句 + 指代，孤立单条常读不懂），命中条用 ● 标出。
- 返回带 total/offset，模型据此判断该翻页还是换词，而不是以为"就这几条"。
- 关键词 OR 匹配；命中 0 也要如实返回 total=0，好让模型换个说法再试。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import inspect
import re
import time as _time

import chat_rag

from ai_core.config import CANDIDATE_HOURS
from ai_core.message_reader import PAGE_CHARS, attachment_refs

CONTEXT_LINES = 1        # 命中条上下各带几条
DEFAULT_LIMIT = 20
MAX_LIMIT = 20           # 聚合扫描靠"多轮换词"，不靠单次返回多；上限压小以控 token
COUNT_DEFAULT_LIMIT = 50
COUNT_MAX_LIMIT = 100
BEIJING_TIMEZONE = timezone(timedelta(hours=8))


def _split_terms(query: str) -> list[str]:
    """把工具入参拆成关键词（空格/逗号/顿号分隔），过滤空串。"""
    parts = re.split(r"[\s,，、]+", (query or "").strip())
    return [p for p in parts if p]


_PREVIEW_FIELDS = (
    "id, uin, name, time, is_bot, substr(content, 1, 120) AS preview, "
    "instr(raw_content, '[CQ:image') > 0 AS has_image, "
    "(instr(raw_content, '[CQ:forward') > 0 OR "
    "instr(raw_content, 'com.tencent.multimsg') > 0) AS has_forward"
)
_MEDIA_FILTERS = {
    "image": "instr(raw_content, '[CQ:image') > 0",
    "forward": "(instr(raw_content, '[CQ:forward') > 0 OR "
               "instr(raw_content, 'com.tencent.multimsg') > 0)",
    "face": "instr(raw_content, '[CQ:face') > 0",
}


def _connect():
    return closing(chat_rag._connect())


def _author(row, names: dict) -> str:
    name = names.get(row["uin"], row["name"])
    return f"{name}（机器人）" if row["is_bot"] else name


def _line(row, hit: bool, names: dict) -> str:
    mark = "●" if hit else " "
    stamp = _time.strftime("%m-%d %H:%M", _time.localtime(row["time"]))
    text = " ".join((row["preview"] or "").splitlines())
    kinds = [label for label, key in (("图片", "has_image"), ("合并转发", "has_forward"))
             if row[key]]
    suffix = f"（有{'、'.join(kinds)}，用 read_message 查附件入口）" if kinds else ""
    return f"{mark} #{row['id']} {stamp} {_author(row, names)}: {text}{suffix}"


def _nearby(conn, group_id: int, row, count: int) -> list:
    if not count:
        return [row]
    args = (group_id, row["time"], row["id"], count)
    before = conn.execute(
        f"SELECT {_PREVIEW_FIELDS} FROM chat_history WHERE group_id=? AND (time, id) < (?, ?) "
        "ORDER BY time DESC, id DESC LIMIT ?", args).fetchall()
    after = conn.execute(
        f"SELECT {_PREVIEW_FIELDS} FROM chat_history WHERE group_id=? AND (time, id) > (?, ?) "
        "ORDER BY time, id LIMIT ?", args).fetchall()
    return [*reversed(before), row, *after]


def _time_bound(date_text: str, default_timezone: timezone | None = None) -> float:
    parsed = datetime.fromisoformat(date_text)
    if parsed.tzinfo is None and default_timezone is not None:
        parsed = parsed.replace(tzinfo=default_timezone)
    return parsed.timestamp()


def search_messages(group_id: int, query: str = "", limit: int = DEFAULT_LIMIT,
                    offset: int = 0, context: int = CONTEXT_LINES,
                    now: float | None = None, *, sender: str | None = None,
                    start: str | None = None, end: str | None = None,
                    kind: str | None = None, from_bot: bool | None = None) -> str:
    """搜索完整正文，数据库只把本页的摘要和邻居交给模型。"""
    terms = _split_terms(query)
    if not (terms or sender or kind or start or end or from_bot is not None):
        return "（请提供关键词，或按发送者、时间、类型筛选）"
    ts = now if now is not None else _time.time()
    conditions = ["group_id=?", "time>=?"]
    try:
        args = [group_id, _time_bound(start) if start else ts - CANDIDATE_HOURS * 3600]
        if end:
            conditions.append("time<?")
            args.append(_time_bound(end))
    except ValueError:
        return "（时间格式用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS）"
    if terms:
        conditions.append("(" + " OR ".join("instr(content, ?) > 0" for _ in terms) + ")")
        args.extend(terms)
    if sender:
        conditions.append("(name=? OR uin IN "
                          "(SELECT uin FROM user_identity WHERE group_id=? AND alias=?))")
        args.extend((sender, group_id, sender))
    if kind:
        if kind not in _MEDIA_FILTERS:
            return "（类型可用 image、forward、face）"
        conditions.append(_MEDIA_FILTERS[kind])
    if from_bot is not None:
        conditions.append("is_bot=?")
        args.append(int(from_bot))
    where = " AND ".join(conditions)
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    ctx = max(0, min(int(context if context is not None else CONTEXT_LINES), 3))

    with _connect() as conn:
        stats = conn.execute(
            f"SELECT count(*) AS total, min(time) AS first, max(time) AS last "
            f"FROM chat_history WHERE {where}", args).fetchone()
        total = stats["total"]
        if not total:
            return "total=0（没有匹配记录，可换关键词或筛选条件）"
        page = conn.execute(
            f"SELECT {_PREVIEW_FIELDS} FROM chat_history WHERE {where} "
            "ORDER BY time DESC, id DESC LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
        if not page:
            return f"total={total}，但 offset={offset} 已超出范围。"
        rows = {item["id"]: item for row in page for item in _nearby(conn, group_id, row, ctx)}

    hits = {row["id"] for row in page}
    names = chat_rag._identity_sync(group_id)[0]
    lines = [_line(row, row["id"] in hits, names)
             for row in sorted(rows.values(), key=lambda row: (row["time"], row["id"]))]
    first, last = [_time.strftime("%m-%d", _time.localtime(stats[key])) for key in ("first", "last")]
    header = f"total={total} 本次显示={len(page)} offset={offset}（命中跨度 {first}~{last}，●为命中）"
    if total > len(page):
        header += "\n本页仅是部分命中。涉及全体或总量时，请使用统计工具或继续分页。"
    if offset + len(page) < total:
        lines.append(f"下一页 offset={offset + len(page)}")
    return header + "\n" + "\n".join(lines)


def read_message(group_id: int, record_id: int, offset: int = 0, now=None) -> str:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, name, uin, is_bot, content, raw_content, reply_message_id "
            "FROM chat_history WHERE group_id=? AND id=?", (group_id, record_id)).fetchone()
        if row is None:
            return f"本群未找到记录 #{record_id}"
        reply = None
        if row["reply_message_id"]:
            reply = conn.execute(
                "SELECT id FROM chat_history WHERE group_id=? AND message_id=?",
                (group_id, row["reply_message_id"])).fetchone()
    content = row["content"]
    offset = max(0, offset)
    end = offset + PAGE_CHARS
    names = chat_rag._identity_sync(group_id)[0]
    lines = [f"记录 #{record_id} {_author(row, names)}：{content[offset:end]}"]
    if row["reply_message_id"]:
        target = f"记录 #{reply['id']}" if reply else "本群库中没有该条原消息"
        lines.append(f"回复对象：{target}")
    if refs := attachment_refs(row["raw_content"] or ""):
        lines.append(f"附件：{refs}")
    if end < len(content):
        lines.append(f"下一段 offset={end}")
    if row["raw_content"] is None:
        lines.append("旧记录仅保留当时入库的正文。")
    return "\n".join(lines)


def read_context(group_id: int, record_id: int, count: int = 5, now=None) -> str:
    count = max(0, min(count, 10))
    with _connect() as conn:
        row = conn.execute(
            f"SELECT {_PREVIEW_FIELDS} FROM chat_history WHERE group_id=? AND id=?",
            (group_id, record_id)).fetchone()
        if row is None:
            return f"本群未找到记录 #{record_id}"
        rows = _nearby(conn, group_id, row, count)
    names = chat_rag._identity_sync(group_id)[0]
    return "\n".join(_line(item, item["id"] == record_id, names) for item in rows)


def count_by(group_id: int, keyword: str = "", now: float | None = None, *,
             include_bot: bool = False, start: str | None = None, end: str | None = None,
             senders: list[str] | None = None, limit: int = COUNT_DEFAULT_LIMIT,
             offset: int = 0) -> str:
    """按时间、人物和关键词筛选本群消息，再按 QQ 号汇总。"""
    terms = _split_terms(keyword)
    start, end = (start or "").strip(), (end or "").strip()
    try:
        since = _time_bound(start, BEIJING_TIMEZONE) if start else None
        until = _time_bound(end, BEIJING_TIMEZONE) if end else None
    except ValueError:
        return "（时间格式用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS）"
    if since is not None and until is not None and since >= until:
        return "（起始时间必须早于截止时间）"
    if since is None and until is None:
        ts = now if now is not None else _time.time()
        since = ts - CANDIDATE_HOURS * 3600

    conditions = ["group_id=?", "(? OR is_bot=0)"]
    args = [group_id, include_bot]
    if since is not None:
        conditions.append("time>=?")
        args.append(since)
    if until is not None:
        conditions.append("time<?")
        args.append(until)
    if terms:
        matches = " OR ".join("instr(content, ?) > 0" for _ in terms)
        conditions.append(f"({matches})")
        args.extend(terms)
    if isinstance(senders, str):
        senders = [senders]
    sender_names = list(dict.fromkeys(name for item in senders or [] if (name := item.strip())))
    if sender_names:
        placeholders = ", ".join("?" for _ in sender_names)
        conditions.append(
            f"(name IN ({placeholders}) OR uin IN "
            f"(SELECT uin FROM user_identity WHERE group_id=? AND alias IN ({placeholders})))")
        args.extend([*sender_names, group_id, *sender_names])

    where = " AND ".join(conditions)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT uin, max(name) AS name, max(is_bot) AS is_bot, count(*) AS n "
            f"FROM chat_history WHERE {where} GROUP BY uin ORDER BY n DESC, uin",
            args).fetchall()
    if not rows:
        return "total=0 人数=0（当前条件没有匹配消息）。"

    limit = max(1, min(int(limit or COUNT_DEFAULT_LIMIT), COUNT_MAX_LIMIT))
    offset = max(0, int(offset or 0))
    header = f"total={sum(row['n'] for row in rows)} 人数={len(rows)}"
    page = rows[offset:offset + limit]
    if not page:
        return f"{header}，offset={offset} 已超出范围。"

    names = chat_rag._identity_sync(group_id)[0]
    labels = Counter(_author(row, names) for row in rows)
    detail = []
    for row in page:
        label = _author(row, names)
        if labels[label] > 1:
            label += f"（QQ {row['uin']}）"
        detail.append(f"{label}×{row['n']}")
    displayed = offset + len(page)
    lines = [f"{header}，本次显示第 {offset + 1}–{displayed} 人", f"按说话人：{'、'.join(detail)}"]
    if displayed < len(rows):
        lines.append(f"还有 {len(rows) - displayed} 人，下一页 offset={displayed}。")
    return "\n".join(lines)


def _schema(name: str, description: str, properties: dict, *required: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(required)},
    }}


_RECORD_ID = {"type": "integer", "description": "搜索结果 # 后的本地记录编号"}
_PATH = {"type": "array", "items": {"type": "integer"},
         "description": "照抄工具给出的附件 path，例如 [1] 或 [1, 3, 2]"}
_OFFSET = {"type": "integer", "description": "偏移量，默认 0"}
_LIMIT = {"type": "integer", "description": "本页条数"}

TOOL_SCHEMAS = [
    _schema("search_messages", "只查本群。多个短关键词任选命中。可按附件类型、发送者、时间或机器人发言检索，"
            "有其他筛选时可省略关键词。查最近的机器人回答可用 from_bot=true。",
            {"query": {"type": "string"}, "limit": _LIMIT, "offset": _OFFSET,
             "context": {"type": "integer", "description": "每条命中前后带几条，默认 1，最大 3"},
             "sender": {"type": "string", "description": "发送者的完整昵称，可用曾用名"},
             "start": {"type": "string", "description": "起始时间，ISO 日期或时间"},
             "end": {"type": "string", "description": "截止时间，不含该时刻"},
             "kind": {"type": "string", "enum": ["image", "forward", "face"]},
             "from_bot": {"type": "boolean", "description": "true 只查机器人，false 只查群友"}}),
    _schema("count_by", "统计本群的发言人数、总消息数及每个人的消息条数，默认只统计群友。"
            "关键词可留空以统计所有消息。可同时限定时间和多人，人数较多时用 offset 翻页。",
            {"keyword": {"type": "string", "description": "多个短关键词任选命中，省略或为空时统计所有消息"},
             "include_bot": {"type": "boolean", "description": "是否统计机器人消息，默认 false"},
             "start": {"type": "string", "description": "北京时间起点（包含），ISO 日期或时间"},
             "end": {"type": "string", "description": "北京时间终点（不含），ISO 日期或时间"},
             "senders": {"type": "array", "items": {"type": "string"},
                         "description": "限定群友的完整昵称或曾用名，空数组表示不限"},
             "limit": {"type": "integer", "description": "本页人数，默认 50，最大 100"},
             "offset": _OFFSET}),
    _schema("read_message", "查看正文、回复对象和附件入口。长文按字符偏移继续。",
            {"record_id": _RECORD_ID, "offset": _OFFSET}, "record_id"),
    _schema("read_context", "查看指定记录的前后文。资源无法获取时用来找旁证。",
            {"record_id": _RECORD_ID, "count": {"type": "integer"}}, "record_id"),
    _schema("read_forward", "展开合并转发，分页查原发言者；需要某节点的完整正文用 node 和 char_offset。",
            {"record_id": _RECORD_ID, "path": _PATH, "offset": _OFFSET, "limit": _LIMIT,
             "node": {"type": "integer", "description": "单独读取的内部节点编号，从 1 开始"},
             "char_offset": _OFFSET}, "record_id", "path"),
    _schema("inspect_image", "读取指定图片并针对当前问题识图。只在有图片入口且问题需要时调用。",
            {"record_id": _RECORD_ID, "path": _PATH}, "record_id", "path"),
]

TOOL_FUNCS = {
    "search_messages": search_messages, "count_by": count_by,
    "read_message": read_message, "read_context": read_context,
}
_TOOL_ARGS = {spec["function"]["name"]: spec["function"]["parameters"]["properties"]
              for spec in TOOL_SCHEMAS}


def identity_tool(bot_nick: str | None, asker_nick: str | None) -> tuple[list[dict], dict]:
    """按请求生成「身份」工具，返回 (schema 列表, 实现映射)。

    身份随提问者变化，又不能在模块级存全局状态 —— bot 并发处理多个群的消息，
    全局变量会串号。所以按请求造一份，和 chat 的 bind_tools 一起用，不进 TOOL_SCHEMAS。
    """
    text = f"提问者：{asker_nick or '未知'}\n本机器人：{bot_nick or '未知'}"
    schema = [{"type": "function", "function": {
        "name": "whoami",
        "description": ("返回提问者是谁、以及你自己（本机器人）是谁。"
                        "被问到「你是谁」「我是谁」「我叫什么」这类身份问题时调用，不要凭常识猜。"),
        "parameters": {"type": "object", "properties": {}}}}]

    def whoami(group_id: int, **_ignored) -> str:
        return text

    return schema, {"whoami": whoami}


async def _run_tool(fn, group_id: int, args: dict, now):
    """调用工具函数，兼容同步与异步实现。"""
    if inspect.iscoroutinefunction(fn):
        return await fn(group_id, **(args or {}), now=now)
    return await asyncio.to_thread(fn, group_id, **(args or {}), now=now)


async def dispatch(group_id: int, name: str, args: dict, now: float | None = None,
                   extra: dict | None = None) -> str:
    """执行一次工具调用。未知工具/异常都返回可读文本，不抛给循环。

    extra 是按请求生成的工具（如身份类），优先于常驻工具表。
    """
    fn = (extra or {}).get(name) or TOOL_FUNCS.get(name)
    if fn is None:
        return f"（未知工具：{name}）"
    try:
        return await _run_tool(fn, group_id, args, now)
    except TypeError:
        # 模型给了多余/错误参数：剥掉再试一次
        sig = _TOOL_ARGS.get(name)
        if sig is None:
            return f"（工具执行失败：{name} 的参数不对）"
        try:
            clean = {k: v for k, v in (args or {}).items() if k in sig}
            return await _run_tool(fn, group_id, clean, now)
        except Exception as exc:      # noqa: BLE001
            return f"（工具执行失败：{exc}）"
    except Exception as exc:          # noqa: BLE001
        return f"（工具执行失败：{exc}）"
