# ── Ingestion target ──────────────────────────────────────
ONEDRIVE_USER = "rsafrata@fuse-power.com"
ONEDRIVE_FOLDER = "Fuse Power Management"
ONEDRIVE_PARENT = "Documents"  # parent folder containing ONEDRIVE_FOLDER

# ── Chunking ──────────────────────────────────────────────
CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
BATCH_SIZE = 50
UPSERT_BATCH = 100
# Nothing is skipped or cut for being big. This limit only stops a file so
# large that it would not fit in this computer's memory; anything over it is
# listed by name at the start of every run.
MAX_FILE_SIZE = 250_000_000  # 250MB
MAX_FILE_SIZE_BY_TYPE = {}   # optional per-type overrides, e.g. {"csv": 50_000_000}

def max_size_for(ext):
    return MAX_FILE_SIZE_BY_TYPE.get(ext, MAX_FILE_SIZE)

# Spreadsheets: what to do with very long tables (meter readings, logs).
#   "rows"          every row is indexed, however long the table is
#   "rows+summary"  every row, plus one extra chunk with each column's range,
#                   average and total, which helps "what was the peak" questions
#   "summary"       only that summary and a few sample rows
# The row thresholds below only matter for "summary" and "rows+summary".
LARGE_TABLE_MODE = "rows"
LARGE_TABLE_ROWS = 200     # mostly-numeric tables longer than this count as large
HUGE_TABLE_ROWS = 5000     # any table longer than this counts as large

# Keeps vectors on the cluster's disk instead of in its memory, so a very large
# index does not run the cluster out of RAM. Searches are slightly slower.
VECTORS_ON_DISK = True

# A single chunk is never cut: text longer than this becomes more chunks.
MAX_CHUNK_CHARS = 6000      # OpenAI token limit safety cap

# ── Qdrant ────────────────────────────────────────────────
COLLECTION_NAME = "fuse-knowledge"

# ── Progress tracking ─────────────────────────────────────
PROGRESS_FILE = "ingested_files.txt"

# ── Supported file types ──────────────────────────────────
SUPPORTED_EXTENSIONS = ["pdf", "docx", "pptx", "xlsx", "xls", "csv"]

# ── Auth ──────────────────────────────────────────────────
SCOPES = ["Files.Read.All"]
TOKEN_REFRESH_INTERVAL = 2700  # 45 minutes in seconds
# ── Files that must never be indexed ──────────────────────
# Any file whose name contains one of these words is skipped, and removed from
# the index if it is already there. Everyone who can log in to the assistant
# can search everything in the index, so keep secrets out of it.
EXCLUDE_NAME_KEYWORDS = ["credential", "password", "passwd"]

def is_excluded(filename):
    name = filename.lower()
    return any(word in name for word in EXCLUDE_NAME_KEYWORDS)