"""The shared OpenAI and Qdrant clients.

Each is created once, the first time it is asked for, and reused by every
module. Nothing else in the project constructs a client.
"""
import threading

from openai import OpenAI
from qdrant_client import QdrantClient

import settings

_lock = threading.Lock()
_openai = None
_qdrant = None


def get_openai():
    global _openai
    if _openai is None:
        with _lock:
            if _openai is None:
                _openai = OpenAI(api_key=settings.OPENAI_API_KEY)
    return _openai


def get_qdrant():
    global _qdrant
    if _qdrant is None:
        with _lock:
            if _qdrant is None:
                _qdrant = QdrantClient(url=settings.QDRANT_URL, api_key=settings.QDRANT_API_KEY)
    return _qdrant


def init_clients():
    """Create both clients now, so a missing key fails at startup, not mid-request."""
    get_openai()
    get_qdrant()


def override(openai_client=None, qdrant_client=None):
    """For tests: swap in stand-ins."""
    global _openai, _qdrant
    if openai_client is not None:
        _openai = openai_client
    if qdrant_client is not None:
        _qdrant = qdrant_client
