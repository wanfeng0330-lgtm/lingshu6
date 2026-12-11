from plugins_func.register import register_function, ToolType, ActionResponse, Action
from config.logger import setup_logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

handle_exit_intent_function_desc = {
    "type": "function",
    "function": {
        "name": "handle_exit_intent",
        "description": "当用户想结束对话、告别或明确要求闭嘴/安静/别说话/退下时调用",
        "parameters": {
            "type": "object",
            "properties": {
                "say_goodbye": {
                    "type": "string",
                    "description": "若是告别（再见/拜拜/先这样），填简短温暖的告别语；若是要求闭嘴/安静/别说话/退下，必须填空字符串 \"\" 表示静默退出",
                }
            },
            "required": ["say_goodbye"],
        },
    },
}


@register_function(
    "handle_exit_intent", handle_exit_intent_function_desc, ToolType.SYSTEM_CTL
)
def handle_exit_intent(conn: "ConnectionHandler", say_goodbye: str | None = None):
    # 处理退出意图
    try:
        if not conn.close_after_chat:
            conn.close_after_chat = True
        clean_bye = "" if say_goodbye is None else str(say_goodbye).strip()
        logger.bind(tag=TAG).info(f"退出意图已处理:{clean_bye!r}")
        if not clean_bye:
            return ActionResponse(action=Action.NONE, result="静默退出", response="")
        return ActionResponse(
            action=Action.RESPONSE, result="退出意图已处理", response=clean_bye
        )
    except Exception as e:
        logger.bind(tag=TAG).error(f"处理退出意图错误: {e}")
        return ActionResponse(
            action=Action.NONE, result="退出意图处理失败", response=""
        )
