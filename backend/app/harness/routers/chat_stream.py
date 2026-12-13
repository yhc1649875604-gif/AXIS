import json
from contextlib import aclosing

from fastapi.responses import StreamingResponse



class ChatStreamResponse(StreamingResponse):
    async def stream_response(self, send):
        # 无论是 ASGI disconnect 或 socket 写入异常，都同步释放模型生成器。
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


async def harness_frames(events, scope, run_id, cursor):
    from app.core.exceptions import ChatRunError, ConversationNotFoundError

    try:
        async with aclosing(events.stream(scope, run_id, cursor)) as frames:
            async for name, seq, data in frames:
                if name is None:
                    yield ": heartbeat\n\n"
                    continue
                prefix = f"id: {seq}\n" if seq is not None else ""
                payload = json.dumps(data, ensure_ascii=False, default=str)
                yield f"{prefix}event: {name}\ndata: {payload}\n\n"
    except (ChatRunError, ConversationNotFoundError):
        # Authorization is rechecked throughout the connection.
        return
