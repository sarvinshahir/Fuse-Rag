"""Request bodies accepted by the API."""
from typing import List, Optional

from pydantic import BaseModel


class Message(BaseModel):
    role: str
    content: str


class QueryRequest(BaseModel):
    question: str
    folder_path: Optional[str] = None
    selected_file: Optional[str] = None
    history: Optional[List[Message]] = []


class FeedbackRequest(BaseModel):
    conversation_id: int
    feedback: Optional[str] = None   # "up" or "down"
    comment: Optional[str] = None


class EvaluationRequest(BaseModel):
    conversation_id: int
    expected_answer: Optional[str] = None
    evaluation_status: Optional[str] = None
