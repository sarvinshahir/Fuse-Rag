"""Shared test setup. Nothing here touches the real OpenAI, Qdrant or database."""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Must be set before settings.py is imported.
_tmp = tempfile.mkdtemp()
os.environ.update(
    OPENAI_API_KEY="test", QDRANT_URL="http://localhost:6333", QDRANT_API_KEY="test",
    UI_PASSWORD="shared", ADMIN_PASSWORD="adm", PASSWORD_ROB="robpw",
    DB_PATH=os.path.join(_tmp, "conversations.db"),
)
os.environ.pop("ANSWER_MODEL", None)

import pytest  # noqa: E402

import clients  # noqa: E402
from retrieval import file_index  # noqa: E402
from tests.fakes import make_clients  # noqa: E402


@pytest.fixture
def fake():
    """Call fake(script) to install stand-in clients; returns (openai, qdrant)."""
    def install(script=None, points=None):
        openai_client, qdrant_client = make_clients(script, points)
        clients.override(openai_client, qdrant_client)
        file_index._index_cache.update(files=[], built_at=0.0)
        return openai_client, qdrant_client
    yield install
    clients._openai = clients._qdrant = None
    file_index._index_cache.update(files=[], built_at=0.0)
