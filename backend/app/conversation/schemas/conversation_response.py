from pydantic import BaseModel


class ConversationResponse(BaseModel):
    title: str
