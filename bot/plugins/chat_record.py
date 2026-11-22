"""由聊天记录开关控制的群消息入库。"""

from __future__ import annotations

from bot.plugin import AfterHook, register
from bot.request import Outcome, Request
from constant import DELIMITER, FeatureName
import chat_rag


@register
class AfterHookChatRecord(AfterHook):
    name = FeatureName.CHAT_RECORD
    priority = 100
    abstract = False

    async def after(self, req: Request, outcome: Outcome) -> None:
        """记录收到的群消息，独立于功能是否接住这条消息。"""
        if not req.is_group or not req.msg.strip():
            return
        if (req.qq in req.blacklist or DELIMITER in req.msg
                or req.msg.strip() == chat_rag.CLEAR_CHAT_COMMAND):
            return
        try:
            await chat_rag.record_chat(
                req.group_id, req.qq, req.nickname,
                req.raw_msg if req.raw_msg is not None else req.msg,
                message_id=req.message_id, timestamp=req.timestamp,
                is_bot=req.qq == req.own_id,
            )
        except Exception as e:      # noqa: BLE001
            print(f"!!! 聊天记录写入失败 !!!\n{e}")
