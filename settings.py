"""Settings for the API (main.py and everything it uses).

Read once, here, and imported everywhere else. Ingestion settings stay in
config.py; the collection name is shared from there so it is defined once.
"""
import os

from dotenv import load_dotenv

from config import COLLECTION_NAME  # noqa: F401  (re-exported)

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Services ──────────────────────────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

EMBEDDING_MODEL = "text-embedding-3-small"
# Set ANSWER_MODEL in Render to try a stronger model without changing code.
ANSWER_MODEL = os.getenv("ANSWER_MODEL", "gpt-4o-mini")

# ── Classic retrieval ─────────────────────────────────────
TOP_K = 15

# ── Agent ─────────────────────────────────────────────────
AGENT_MAX_ROUNDS = 4        # tool rounds before it must answer
AGENT_TOP_K = 8             # chunks returned per search
AGENT_MAX_PER_FILE = 3      # so one huge file cannot fill a whole result
AGENT_CANDIDATES = 60       # chunks fetched from Qdrant before filtering
AGENT_READ_FILE_PARTS = 30  # parts of a file shown by read_file
DOC_EXTENSIONS = {"pdf", "docx", "pptx"}
SHEET_EXTENSIONS = {"xlsx", "xls", "csv"}

# ── Folder / file index ───────────────────────────────────
INDEX_TTL_SECONDS = 12 * 3600

# ── Conversation log ──────────────────────────────────────
# Where the SQLite conversation log lives. Resolution order:
#   1. DB_PATH env var, if set (use this if your Render disk is mounted somewhere
#      other than /data, e.g. DB_PATH=/var/data/conversations.db).
#   2. /data/conversations.db — automatically used when a Render persistent disk
#      is mounted at /data, so the data survives every redeploy/restart.
#   3. ./conversations.db next to this file — local-dev fallback (no /data present).
if os.getenv("DB_PATH"):
    DB_PATH = os.getenv("DB_PATH")
elif os.path.isdir("/data"):
    DB_PATH = "/data/conversations.db"
else:
    DB_PATH = os.path.join(BASE_DIR, "conversations.db")

# ── Users ─────────────────────────────────────────────────
# Passwords come from environment variables (Render → Environment):
#   PASSWORD_<NAME>  optional personal password, e.g. PASSWORD_ROB
#   UI_PASSWORD      shared fallback for users without a personal password
#   ADMIN_PASSWORD   password for the admin user. Until it is set, the admin
#                    user can still chat with the shared password, but /admin,
#                    /logs, /evaluate and /debug/db stay locked.
USERNAMES = ["rob", "bryan", "shimei", "haowen", "sagar", "sarvin"]
ADMIN_USER = "sarvin"
SHARED_PASSWORD = os.getenv("UI_PASSWORD", "fuse2026")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
