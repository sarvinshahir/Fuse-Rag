import os
import fitz
import docx
import msal
import requests
import time
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct, PayloadSchemaType
from openai import OpenAI
from dotenv import load_dotenv
import uuid
import openpyxl
import io
import csv
import datetime
import sys
from collections import Counter
from urllib.parse import unquote

from config import (
    ONEDRIVE_USER, ONEDRIVE_FOLDER, ONEDRIVE_PARENT,
    CHUNK_SIZE, CHUNK_OVERLAP, BATCH_SIZE, UPSERT_BATCH,
    MAX_CHUNK_CHARS, LARGE_TABLE_ROWS, HUGE_TABLE_ROWS, LARGE_TABLE_MODE, VECTORS_ON_DISK,
    max_size_for, is_excluded, COLLECTION_NAME,
    PROGRESS_FILE, SUPPORTED_EXTENSIONS, SCOPES, TOKEN_REFRESH_INTERVAL
)

load_dotenv()

openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
qdrant = QdrantClient(
    url=os.getenv("QDRANT_URL"),
    api_key=os.getenv("QDRANT_API_KEY")
)

DELTA_TOKEN_FILE = "delta_token.txt"
REINGEST_PROGRESS_FILE = "reingest_progress.txt"

# ── Progress tracking ─────────────────────────────────────
def load_ingested():
    if not os.path.exists(PROGRESS_FILE):
        return set()
    with open(PROGRESS_FILE, "r") as f:
        return set(line.strip() for line in f if line.strip())

def mark_ingested(file_id):
    with open(PROGRESS_FILE, "a") as f:
        f.write(file_id + "\n")

# ── Delta token ───────────────────────────────────────────
def load_delta_token():
    if os.path.exists(DELTA_TOKEN_FILE):
        with open(DELTA_TOKEN_FILE, "r") as f:
            return f.read().strip()
    return None

def save_delta_token(token):
    with open(DELTA_TOKEN_FILE, "w") as f:
        f.write(token)

# ── Authentication ────────────────────────────────────────
def create_msal_app():
    return msal.PublicClientApplication(
        client_id=os.getenv("AZURE_CLIENT_ID"),
        authority=f"https://login.microsoftonline.com/{os.getenv('AZURE_TENANT_ID')}"
    )

AUTH = {"app": None, "token": None}   # lets a download ask for a new token mid-run

def get_access_token(msal_app, force=False):
    """force=True asks Microsoft for a brand-new token. Without it, MSAL hands
    back the token it already has, even when that one is about to expire."""
    accounts = msal_app.get_accounts()
    if accounts:
        result = msal_app.acquire_token_silent(SCOPES, account=accounts[0], force_refresh=force)
        if result and "access_token" in result:
            print("Token refreshed silently.")
            return result["access_token"]
    result = msal_app.acquire_token_interactive(scopes=SCOPES)
    return result["access_token"]

def maybe_refresh_token(msal_app, token, token_time):
    if AUTH["token"] and AUTH["token"] != token:          # a download already renewed it
        token, token_time = AUTH["token"], time.time()
    if time.time() - token_time > TOKEN_REFRESH_INTERVAL:
        print("\nRefreshing token...")
        token, token_time = get_access_token(msal_app, force=True), time.time()
        AUTH["token"] = token
    return token, token_time

def renew_token_now():
    """Called when OneDrive rejects the token. Returns a new one, or None."""
    if AUTH["app"] is None:
        return None
    try:
        AUTH["token"] = get_access_token(AUTH["app"], force=True)
        return AUTH["token"]
    except Exception as e:
        print(f"  Could not renew the sign-in: {e}")
        return None

# ── Delta sync ────────────────────────────────────────────
def normalize_drive_path(raw_path):
    """Turn a Graph path such as
        /drive/root:/Documents/Fuse%20Power%20Management/Projects
    into the format the full scan stores:
        Fuse Power Management/Projects
    Returns None when the item is outside ONEDRIVE_FOLDER."""
    if not raw_path or "root:" not in raw_path:
        return None
    path = unquote(raw_path.split("root:", 1)[-1]).strip("/")
    if ONEDRIVE_PARENT:
        prefix = ONEDRIVE_PARENT.strip("/") + "/"
        if not path.lower().startswith(prefix.lower()):
            return None
        path = path[len(prefix):]
    folder = ONEDRIVE_FOLDER.strip("/")
    if path.lower() == folder.lower() or path.lower().startswith(folder.lower() + "/"):
        return folder + path[len(folder):]
    return None

def resolve_folder_path(token, user_id, item):
    """Folder path of a delta item, or None if it is outside ONEDRIVE_FOLDER.
    Delta responses do not always include the parent path, so look the item
    up directly when it is missing."""
    raw_path = item.get("parentReference", {}).get("path")
    if not raw_path:
        headers = {"Authorization": f"Bearer {token}"}
        url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{item['id']}?$select=id,parentReference"
        try:
            looked_up = requests.get(url, headers=headers, timeout=30).json()
            raw_path = looked_up.get("parentReference", {}).get("path")
        except Exception as e:
            print(f"  Could not look up path for {item.get('name')}: {e}")
            return None
    return normalize_drive_path(raw_path)

def get_delta_changes(token, user_id, delta_token, resolve=True):
    """Returns (changed files, deleted file ids, new delta token).
    With resolve=True, only files inside ONEDRIVE_FOLDER are returned as changed,
    and a previously ingested file that has moved out of it is returned as deleted.
    Use resolve=False when only the new delta token is needed."""
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/root/delta?token={delta_token}"

    changed = {}      # file id -> file info (an item can appear more than once; last one wins)
    deleted = set()
    new_delta_token = None
    ingested = load_ingested() if resolve else set()

    print("Fetching changes since last sync...")
    while url:
        response = requests.get(url, headers=headers, timeout=30).json()
        if "error" in response:
            raise RuntimeError(f"Graph delta request failed: {response['error']}")

        for item in response.get("value", []):
            # Graph can send the deleted marker as an empty object, so test for
            # the key rather than its value.
            if "deleted" in item:
                deleted.add(item["id"])
                changed.pop(item["id"], None)
            elif "file" in item and resolve:
                if is_excluded(item["name"]):
                    changed.pop(item["id"], None)
                    if item["id"] in ingested:
                        deleted.add(item["id"])
                    continue
                ext = item["name"].split(".")[-1].lower()
                size = item.get("size", 0)
                if ext in SUPPORTED_EXTENSIONS and size <= max_size_for(ext):
                    folder_path = resolve_folder_path(token, user_id, item)
                    if folder_path is None:
                        # Outside the Fuse folder. If it used to be inside, remove it.
                        changed.pop(item["id"], None)
                        if item["id"] in ingested:
                            deleted.add(item["id"])
                        continue
                    deleted.discard(item["id"])
                    changed[item["id"]] = {
                        "id": item["id"],
                        "name": item["name"],
                        "folder_path": folder_path,
                        "full_path": folder_path + "/" + item["name"]
                    }

        url = response.get("@odata.nextLink")
        if not url:
            delta_link = response.get("@odata.deltaLink", "")
            if "token=" in delta_link:
                new_delta_token = delta_link.split("token=")[-1]

    return list(changed.values()), list(deleted), new_delta_token

# ── OneDrive navigation ───────────────────────────────────
EXCLUDED_FILES = []   # files skipped because of EXCLUDE_NAME_KEYWORDS

def get_folder_id(token, folder_name, user_id, parent_id="root"):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{parent_id}/children"
    response = requests.get(url, headers=headers, timeout=30).json()
    for item in response.get("value", []):
        if item["name"].lower() == folder_name.lower() and "folder" in item:
            return item["id"]
    return None

def list_files_recursive(token, user_id, folder_id, current_path=""):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{folder_id}/children"
    files = []
    skipped = []

    while url:
        response = requests.get(url, headers=headers, timeout=30).json()
        for item in response.get("value", []):
            item_path = f"{current_path}/{item['name']}"
            if "folder" in item:
                sub_files, sub_skipped = list_files_recursive(token, user_id, item["id"], item_path)
                files += sub_files
                skipped += sub_skipped
            elif "file" in item:
                if is_excluded(item["name"]):
                    EXCLUDED_FILES.append({"id": item["id"], "path": item_path})
                    continue
                ext = item["name"].split(".")[-1].lower()
                size = item.get("size", 0)
                if ext in SUPPORTED_EXTENSIONS:
                    if size > max_size_for(ext):
                        skipped.append({"name": item["name"], "path": item_path, "size_mb": round(size/1_000_000, 1)})
                    else:
                        files.append({"id": item["id"], "name": item["name"], "folder_path": current_path, "full_path": item_path})
        url = response.get("@odata.nextLink")

    return files, skipped

# ── Text extraction ───────────────────────────────────────
LAST_DOWNLOAD_PROBLEM = {"reason": "unknown"}

def download_file(token, user_id, file_info):
    """Returns the file's bytes, or None if the download failed."""
    headers = {"Authorization": f"Bearer {AUTH['token'] or token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{file_info['id']}/content"
    renewed = False

    for attempt in range(5):
        try:
            response = requests.get(url, headers=headers, timeout=900)
        except Exception:
            print(f"  Connection error, retrying ({attempt+1}/5)...")
            time.sleep(3 * (attempt + 1))
            continue
        if response.status_code == 200:
            return response.content
        if response.status_code == 401 and not renewed:
            # The sign-in token expired. Get a new one and try this file again.
            print("  Sign-in expired, renewing...")
            renewed = True
            new_token = renew_token_now()
            if new_token:
                headers = {"Authorization": f"Bearer {new_token}"}
                continue
        if response.status_code in (429, 500, 502, 503, 504):
            # Microsoft is busy or throttling us. Wait as long as it asks, then retry.
            wait = int(response.headers.get("Retry-After", 5 * (attempt + 1)))
            print(f"  OneDrive busy (HTTP {response.status_code}), waiting {wait}s...")
            time.sleep(min(wait, 120))
            continue
        print(f"  Download refused (HTTP {response.status_code})")
        LAST_DOWNLOAD_PROBLEM["reason"] = f"HTTP {response.status_code}"
        return None
    LAST_DOWNLOAD_PROBLEM["reason"] = "no response after 5 attempts"
    return None

# ── Chunk building (shared by every format) ───────────────
# Rule: nothing is ever dropped because it is big. Text that is too long for
# one chunk becomes more chunks.
def split_text(text, limit):
    """Pieces of at most `limit` characters, cut at a natural boundary where
    possible. Every character ends up in one of the pieces."""
    pieces = []
    text = text.strip()
    while len(text) > limit:
        cut = limit
        # Prefer a line break, then the end of a "Column: value;" pair, then a space.
        for separator in ("\n", "; ", " "):
            position = text.rfind(separator, 0, limit)
            if position >= limit // 2:
                cut = position + len(separator)
                break
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return [p for p in pieces if p]

def split_words(text, size):
    words = text.split()
    if len(words) <= size:
        return [text]
    return [" ".join(words[i:i + size]) for i in range(0, len(words), size)]

def location_label(kind, first, last):
    if kind is None or first is None:
        return ""
    if kind == "Section":
        return f" | Section: {first}"
    if first == last:
        return f" | {kind} {first}"
    return f" | {kind}s {first}-{last}"

def build_chunks(units, filename):
    """units: list of (kind, value, text), e.g. ("Page", 3, "one paragraph").
    Paragraphs are packed into chunks of about CHUNK_SIZE words, cut between
    paragraphs, never inside one unless a single paragraph is longer than a
    chunk. Every chunk starts with the file name and its page, slide or section."""
    chunks = []
    current, words, fresh = [], 0, 0      # fresh = units added since the last flush

    def flush():
        nonlocal current, words, fresh
        if not fresh:
            return
        kind, first, last = current[0][0], current[0][1], current[-1][1]
        if current[0][0] != current[-1][0]:
            kind, first = current[-1][0], current[-1][1]
        prefix = f"File: {filename}" + location_label(kind, first, last)
        body = "\n".join(u[2] for u in current)
        for piece in split_text(body, MAX_CHUNK_CHARS - len(prefix) - 1):
            chunk = {"text": prefix + "\n" + piece}
            if kind in ("Page", "Slide"):
                chunk["page_start"], chunk["page_end"] = first, last
            chunks.append(chunk)
        # Start the next chunk with the last few words of this one.
        body_words = body.split()
        if len(body_words) > CHUNK_OVERLAP:
            tail = " ".join(body_words[-CHUNK_OVERLAP:])
            current, words = [(current[-1][0], current[-1][1], tail)], CHUNK_OVERLAP
        else:
            current, words = [], 0
        fresh = 0

    for kind, value, text in units:
        text = (text or "").strip()
        if not text:
            continue
        for piece in split_words(text, CHUNK_SIZE):
            count = len(piece.split())
            if fresh and words + count > CHUNK_SIZE:
                flush()
            current.append((kind, value, piece))
            words += count
            fresh += 1
    flush()
    return chunks

def chunk_text(text, filename="document"):
    """Plain text with no page structure."""
    return build_chunks([(None, None, line) for line in text.split("\n")], filename)

# ── Tables (shared) ───────────────────────────────────────
def is_empty(value):
    return value is None or str(value).strip() == ""

def format_cell(value):
    if is_empty(value):
        return ""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(round(value, 4))
    if isinstance(value, datetime.datetime):
        if value.time() == datetime.time(0):
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="minutes")
    return str(value).strip()

def cell_kind(value):
    """'num', 'date' or 'text'. CSV cells arrive as text, so numbers and dates
    written as text are recognised too."""
    if isinstance(value, bool):
        return "text"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return "date"
    text = str(value).strip()
    try:
        float(text.replace(",", ""))
        return "num"
    except ValueError:
        pass
    try:
        datetime.datetime.fromisoformat(text)
        return "date"
    except ValueError:
        return "text"

def to_number(value):
    return float(value) if isinstance(value, (int, float)) else float(str(value).strip().replace(",", ""))

def looks_like_header(row):
    cells = [c for c in row if not is_empty(c)]
    return len(cells) >= 2 and all(isinstance(c, str) for c in cells)

def column_name(header, i):
    return header[i] if header and i < len(header) and header[i] else f"Column {i + 1}"

def labelled_row(header, row):
    return "; ".join(f"{column_name(header, i)}: {format_cell(v)}" for i, v in enumerate(row) if not is_empty(v))

def table_lines(rows):
    """A table inside a Word document or a slide, as text lines. With three or
    more columns and a header row, each row is written as "Column: value".
    Two-column tables are usually label/value pairs, so they stay "a | b"."""
    rows = [r for r in rows if any(not is_empty(c) for c in r)]
    width = max((len(r) for r in rows), default=0)
    if len(rows) > 1 and width >= 3 and looks_like_header(rows[0]):
        header = [format_cell(c) for c in rows[0]]
        return [line for line in (labelled_row(header, r) for r in rows[1:]) if line]
    return [" | ".join(format_cell(c) for c in r if not is_empty(c)) for r in rows]

# ── PDF, Word, PowerPoint ─────────────────────────────────
def pdf_units(data):
    doc = fitz.open(stream=data, filetype="pdf")
    units = []
    for number, page in enumerate(doc, start=1):
        for block in page.get_text("blocks"):
            if len(block) > 6 and block[6] != 0:          # image block
                continue
            text = " ".join(block[4].split())
            if text:
                units.append(("Page", number, text))
    return units

def docx_units(data):
    """Paragraphs and tables in document order, grouped under their heading."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    doc = docx.Document(io.BytesIO(data))
    units, section = [], None
    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            paragraph = Paragraph(child, doc)
            text = paragraph.text.strip()
            if not text:
                continue
            try:
                style = (paragraph.style.name or "").lower()
            except Exception:
                style = ""
            if style.startswith("heading") or style == "title":
                section = text[:120]
            units.append(("Section", section, text))
        elif child.tag.endswith("}tbl"):
            rows = []
            for row in Table(child, doc).rows:
                cells, previous = [], None
                for cell in row.cells:
                    text = cell.text.strip()
                    cells.append("" if text == previous else text)   # merged cells repeat
                    previous = text
                rows.append(cells)
            for line in table_lines(rows):
                units.append(("Section", section, line))
    return units

def pptx_units(data):
    """Slide text, tables and speaker notes."""
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))

    def shape_lines(shape):
        lines = []
        if hasattr(shape, "shapes"):                      # grouped shapes
            for inner in shape.shapes:
                lines += shape_lines(inner)
        if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            text = shape.text_frame.text.strip()
            if text:
                lines.append(text)
        if getattr(shape, "has_table", False) and shape.has_table:
            lines += table_lines([[c.text.strip() for c in row.cells] for row in shape.table.rows])
        return lines

    units = []
    for number, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            for line in shape_lines(shape):
                units.append(("Slide", number, line))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                units.append(("Slide", number, f"Notes: {notes}"))
    return units

# ── Spreadsheets ──────────────────────────────────────────
# Each sheet is split into its tables. The header row is detected and every row
# is written as "Column name: value". Every chunk starts with the file name,
# sheet name and column list, so it makes sense on its own.
#
# By default every row of every table is indexed. LARGE_TABLE_MODE in config.py
# can add or substitute a per-column summary for very long tables.
TABLE_CHUNK_WORDS = 300

def pack_lines(prefix, lines, word_budget=TABLE_CHUNK_WORDS):
    """Packs lines into chunks that each start with `prefix`. A line that is
    too long for one chunk is continued in the next."""
    room = max(MAX_CHUNK_CHARS - len(prefix) - 1, 1000)
    chunks, current, words, chars = [], [], 0, 0

    def flush():
        nonlocal current, words, chars
        if current:
            chunks.append(prefix + "\n" + "\n".join(current))
            current, words, chars = [], 0, 0

    for line in lines:
        for piece in split_text(line, room):
            count = len(piece.split())
            if current and (words + count > word_budget or chars + len(piece) + 1 > room):
                flush()
            current.append(piece)
            words += count
            chars += len(piece) + 1
    flush()
    return chunks

def split_blocks(rows):
    """A sheet often holds several tables separated by blank rows."""
    blocks, current = [], []
    for row in rows:
        if any(not is_empty(c) for c in row):
            current.append(list(row))
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks

def is_data_log(rows):
    """True for a long table that is mostly numbers and dates."""
    if len(rows) <= LARGE_TABLE_ROWS:
        return False
    kinds = [cell_kind(c) for row in rows[:300] for c in row if not is_empty(c)]
    return bool(kinds) and sum(k != "text" for k in kinds) / len(kinds) >= 0.6

def summarize_table(header, rows, prefix, rows_follow=False):
    """For very long tables: statistics for every column, computed over every
    row. With rows_follow=False, sample rows are added because the table's own
    rows are not indexed."""
    width = max(len(r) for r in rows)
    lines = []
    for i in range(width):
        name = column_name(header, i)
        values = [r[i] for r in rows if i < len(r) and not is_empty(r[i])]
        if not values:
            continue
        kinds = [cell_kind(v) for v in values]
        if kinds.count("num") / len(kinds) >= 0.8:
            numbers = [to_number(v) for v, k in zip(values, kinds) if k == "num"]
            lines.append(
                f"{name}: numbers; min {format_cell(float(min(numbers)))}, max {format_cell(float(max(numbers)))}, "
                f"average {format_cell(sum(numbers) / len(numbers))}, total {format_cell(float(sum(numbers)))}"
            )
        elif kinds.count("date") / len(kinds) >= 0.8:
            lines.append(f"{name}: dates/times; first row {format_cell(values[0])}, last row {format_cell(values[-1])}")
        else:
            counts = Counter(format_cell(v)[:60] for v in values)
            common = ", ".join(f"{v} ({n})" for v, n in counts.most_common(8))
            if len(counts) > 8:
                lines.append(f"{name}: text, {len(counts)} different values; most common: {common}")
            else:
                lines.append(f"{name}: text; values: {common}")

    if rows_follow:
        return pack_lines(f"{prefix}\nSummary of a table with {len(rows)} rows, computed over every row:", lines, word_budget=10**9)
    head = (
        f"{prefix}\nLarge table with {len(rows)} rows. Individual rows are not searchable; "
        f"this summary covers every row. Open the file for row-level detail.\nSummary of each column:"
    )
    sample = (
        ["First rows:"] + [labelled_row(header, r) for r in rows[:10]]
        + ["Last rows:"] + [labelled_row(header, r) for r in rows[-5:]]
    )
    return (
        pack_lines(head, lines, word_budget=10**9)
        + pack_lines(f"{prefix}\nSample rows from a table with {len(rows)} rows.", sample, word_budget=10**9)
    )

def sheet_chunks(rows, label):
    """Returns (chunks, number of data rows, column names) for one sheet."""
    chunks, columns, row_count = [], [], 0
    title = None

    for block in split_blocks(rows):
        # A lone cell above a table is a title for that table.
        while len(block) > 1 and sum(not is_empty(c) for c in block[0]) == 1:
            title = next(format_cell(c) for c in block[0] if not is_empty(c))
            block = block[1:]
        if len(block) == 1 and sum(not is_empty(c) for c in block[0]) == 1:
            title = next(format_cell(c) for c in block[0] if not is_empty(c))
            continue

        header = None
        if len(block) > 1 and looks_like_header(block[0]):
            header = [format_cell(c) for c in block[0]]
            block = block[1:]

        prefix = label
        if title:
            prefix += f"\nSection: {title[:200]}"
        if header:
            names = " | ".join(h for h in header if h)
            # Shortened here only: every row below carries its own column names.
            prefix += "\nColumns: " + (names if len(names) <= 1200 else names[:1200] + " ...")
            columns += [h for h in header if h]
        title = None

        large = is_data_log(block) or len(block) > HUGE_TABLE_ROWS
        if large and LARGE_TABLE_MODE in ("summary", "rows+summary"):
            chunks += summarize_table(header, block, prefix, rows_follow=LARGE_TABLE_MODE == "rows+summary")
            if LARGE_TABLE_MODE == "summary":
                row_count += len(block)
                continue

        lines = []
        for row in block:
            line = labelled_row(header, row) if header else " | ".join(format_cell(v) for v in row if not is_empty(v))
            if line:
                lines.append(line)
        row_count += len(lines)
        chunks += pack_lines(prefix, lines)

    if title:                                   # a title with nothing under it
        chunks.append(f"{label}\n{title}")
    return chunks, row_count, columns

def workbook_chunks(sheets, filename):
    """sheets: iterable of (sheet name or None, rows). Returns ready-made chunks."""
    chunks, overview = [], []
    for name, rows in sheets:
        label = f"File: {filename}" + (f" | Sheet: {name}" if name else "")
        sheet, row_count, columns = sheet_chunks(rows, label)
        chunks += sheet
        if row_count:
            line = f"- {name or 'data'}: {row_count} rows"
            if columns:
                line += "; columns: " + ", ".join(dict.fromkeys(columns))[:300]
            overview.append(line)
    if overview:
        # One summary chunk, so "what is in this file" questions have something to hit.
        chunks = pack_lines(f"File: {filename}\nSpreadsheet overview. Sheets:", overview, word_budget=10**9) + chunks
    return chunks

def load_workbook_safely(data, read_only=False):
    """Some workbooks (the Fuse financial models) have named ranges that
    openpyxl cannot parse. Named ranges are not needed to read cell values, so
    on that specific failure, load again with that step switched off."""
    try:
        return openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=read_only)
    except ValueError as e:
        if "assign names" not in str(e):
            raise
        from openpyxl.reader.workbook import WorkbookParser
        original = WorkbookParser.assign_names
        WorkbookParser.assign_names = lambda self: None
        try:
            return openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=read_only)
        finally:
            WorkbookParser.assign_names = original

def sheet_rows(ws):
    rows, empty_run = [], 0
    for row in ws.iter_rows(values_only=True):
        row = list(row)
        while row and is_empty(row[-1]):
            row.pop()
        if row:
            empty_run = 0
        else:
            empty_run += 1
            if empty_run > 5000:        # only blank, formatted rows are left
                break
        rows.append(row)
    return rows

def xlsx_chunks(data, filename):
    # Large workbooks are read in streaming mode so they fit in memory.
    wb = load_workbook_safely(data, read_only=len(data) > 5_000_000)
    try:
        return workbook_chunks(((ws.title, sheet_rows(ws)) for ws in wb.worksheets), filename)
    finally:
        wb.close()

def xls_chunks(data, filename):
    """Old Excel format, which openpyxl cannot read."""
    import xlrd
    wb = xlrd.open_workbook(file_contents=data)
    return workbook_chunks(((sh.name, [sh.row_values(r) for r in range(sh.nrows)]) for sh in wb.sheets()), filename)

def csv_chunks(data, filename):
    decoded = data.decode("utf-8-sig", errors="replace")
    rows = [row for row in csv.reader(io.StringIO(decoded))]
    return workbook_chunks([(None, rows)], filename)

def extract_text(token, user_id, file_info):
    """Returns the file's chunks. [] means the file has no readable text.
    None means the download failed, so the file should be retried later."""
    data = download_file(token, user_id, file_info)
    if data is None:
        return None

    name = file_info["name"]
    ext = name.split(".")[-1].lower()
    try:
        if ext == "pdf":
            return build_chunks(pdf_units(data), name)
        elif ext == "docx":
            return build_chunks(docx_units(data), name)
        elif ext == "pptx":
            return build_chunks(pptx_units(data), name)
        elif ext == "xlsx":
            return xlsx_chunks(data, name)
        elif ext == "xls":
            return xls_chunks(data, name)
        elif ext == "csv":
            return csv_chunks(data, name)
    except Exception as e:
        print(f"  Error extracting {name}: {e}")
        return []
    return []

# ── Embedding ─────────────────────────────────────────────
def embed_batch(texts):
    max_attempts = 6
    for attempt in range(max_attempts):
        try:
            response = openai_client.embeddings.create(
                input=texts,
                model="text-embedding-3-small"
            )
            return [r.embedding for r in response.data]
        except Exception as e:
            message = str(e)
            # Out of credits also arrives as a 429, but waiting will not fix it.
            if "insufficient_quota" in message or "credit_balance_exhausted" in message:
                raise RuntimeError(
                    "OpenAI account is out of credits. Add credits at "
                    "https://platform.openai.com/settings/organization/billing/ "
                    "and run again. The script continues where it stopped."
                ) from e
            is_rate_limit = "rate_limit" in message.lower() or "429" in message
            if is_rate_limit and attempt < max_attempts - 1:
                wait = min(2 ** (attempt + 1), 60)   # 2, 4, 8, 16, 32 seconds
                print(f"  Rate limit hit, waiting {wait}s... ({message[:120]})")
                time.sleep(wait)
            else:
                raise

# ── Qdrant setup ──────────────────────────────────────────
def setup_collection():
    existing = [c.name for c in qdrant.get_collections().collections]
    if COLLECTION_NAME not in existing:
        qdrant.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=1536, distance=Distance.COSINE)
        )
        print(f"Created collection: {COLLECTION_NAME}")
    else:
        print(f"Collection already exists: {COLLECTION_NAME}")

    if VECTORS_ON_DISK:
        try:
            from qdrant_client.models import VectorParamsDiff
            qdrant.update_collection(
                collection_name=COLLECTION_NAME,
                vectors_config={"": VectorParamsDiff(on_disk=True)}
            )
        except Exception as e:
            print(f"  Note: could not switch vectors to on-disk storage: {e}")

    # folder_path and filename are used by the app's filters. file_id is needed
    # to delete a file's chunks: this cluster refuses to filter on a field that
    # has no index.
    for field, schema in [
        ("folder_path", PayloadSchemaType.TEXT),
        ("filename", PayloadSchemaType.KEYWORD),
        ("file_id", PayloadSchemaType.KEYWORD),
    ]:
        try:
            qdrant.create_payload_index(
                collection_name=COLLECTION_NAME,
                field_name=field,
                field_schema=schema,
                wait=True
            )
        except Exception as e:
            print(f"  Note: could not create index on {field}: {e}")

# ── Delete vectors for a file ─────────────────────────────
def delete_file_vectors(file_id):
    """Removes every chunk of one file. Stops the run if it cannot, because
    carrying on would leave old and new chunks of the same file mixed together."""
    from qdrant_client.models import Filter, FieldCondition, MatchValue
    selector = Filter(must=[FieldCondition(key="file_id", match=MatchValue(value=file_id))])
    for attempt in range(2):
        try:
            qdrant.delete(collection_name=COLLECTION_NAME, points_selector=selector, wait=True)
            print(f"  Deleted old chunks for file: {file_id}")
            return
        except Exception as e:
            error = e
            time.sleep(2)
    raise RuntimeError(f"Could not delete old chunks for file {file_id}: {error}")

# ── Process files ─────────────────────────────────────────
FAILED_DOWNLOADS = []   # files whose download failed during this run

def chunks_per_file():
    """How many chunks Qdrant holds for each OneDrive file id."""
    counts = Counter()
    offset = None
    while True:
        points, offset = qdrant.scroll(
            collection_name=COLLECTION_NAME, limit=1000, offset=offset,
            with_payload=["file_id"], with_vectors=False
        )
        for p in points:
            counts[p.payload.get("file_id")] += 1
        if offset is None:
            break
    return counts

def process_files(files, token, user_id, msal_app, token_time, force=False, done_log=None):
    """force=True re-indexes files even if they were ingested before (used by
    delta sync, where every file in the list is new or has changed).
    done_log: optional file that gets one line per finished file, so an
    interrupted re-ingest can continue where it stopped."""
    ingested = load_ingested()
    to_process = files if force else [f for f in files if f["id"] not in ingested]
    print(f"To process: {len(to_process)} files")
    uploaded_total = 0
    failures_in_a_row = 0

    def finished(file_id):
        if file_id not in ingested:
            mark_ingested(file_id)
            ingested.add(file_id)
        if done_log:
            with open(done_log, "a") as f:
                f.write(file_id + "\n")

    for idx, file_info in enumerate(to_process):
        token, token_time = maybe_refresh_token(msal_app, token, token_time)
        print(f"[{idx+1}/{len(to_process)}] {file_info['full_path']}")

        chunks = extract_text(token, user_id, file_info)
        if chunks is None:
            print("  Download failed. Not marked as done, so a later run can retry it.")
            FAILED_DOWNLOADS.append(file_info["full_path"])
            failures_in_a_row += 1
            if failures_in_a_row >= 10:
                raise RuntimeError(
                    f"10 downloads in a row failed ({LAST_DOWNLOAD_PROBLEM['reason']}). Stopping, because "
                    f"something is wrong with the connection to OneDrive. Nothing is lost: run the same "
                    f"command again to continue."
                )
            continue
        failures_in_a_row = 0
        if isinstance(chunks, str):
            chunks = chunk_text(chunks, file_info["name"])
        chunks = [c if isinstance(c, dict) else {"text": c} for c in chunks]
        if not chunks:
            print(f"  Skipping (no text extracted)")
            finished(file_info["id"])
            continue

        # Re-indexing an existing file: clear its old chunks first, so a file
        # that got shorter does not leave stale chunks behind.
        if file_info["id"] in ingested:
            delete_file_vectors(file_info["id"])

        # Embed and upload one batch at a time, so even a file with thousands
        # of chunks never has to sit in memory all at once.
        for batch_start in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[batch_start:batch_start + BATCH_SIZE]
            vectors = embed_batch([c["text"] for c in batch])
            points = []
            for j, (chunk, vector) in enumerate(zip(batch, vectors)):
                i = batch_start + j
                payload = {
                    "text": chunk["text"],
                    "filename": file_info["name"],
                    "folder_path": file_info["folder_path"],
                    "full_path": file_info["full_path"],
                    "chunk_index": i,
                    "file_id": file_info["id"]
                }
                payload.update({k: v for k, v in chunk.items() if k != "text"})
                points.append(PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{file_info['id']}_{i}")),
                    vector=vector,
                    payload=payload
                ))
            for i in range(0, len(points), UPSERT_BATCH):
                qdrant.upsert(collection_name=COLLECTION_NAME, points=points[i:i+UPSERT_BATCH])
            done_chunks = batch_start + len(batch)
            if len(chunks) > 1000 and done_chunks % 1000 < BATCH_SIZE and done_chunks < len(chunks):
                print(f"    ... {done_chunks} of {len(chunks)} chunks")

        finished(file_info["id"])
        uploaded_total += len(chunks)
        print(f"  Uploaded {len(chunks)} chunks  (run total: {uploaded_total})")

    return token, token_time

# ── Main pipeline ─────────────────────────────────────────
def scan_folder(token, user_id):
    """Lists every supported file in ONEDRIVE_FOLDER. Returns None if not found."""
    parent_id = "root"
    if ONEDRIVE_PARENT:
        parent_id = get_folder_id(token, ONEDRIVE_PARENT, user_id) or "root"

    folder_id = get_folder_id(token, ONEDRIVE_FOLDER, user_id, parent_id=parent_id)
    if not folder_id:
        print(f"ERROR: Could not find '{ONEDRIVE_FOLDER}' folder")
        return None

    print(f"Scanning {ONEDRIVE_FOLDER}...")
    files, skipped = list_files_recursive(token, user_id, folder_id, current_path=ONEDRIVE_FOLDER)
    print(f"Found {len(files)} files total")

    if skipped:
        print(f"Skipped {len(skipped)} large files:")
        for s in skipped:
            print(f"  - {s['name']} ({s['size_mb']}MB)")

    if EXCLUDED_FILES:
        print(f"Excluded {len(EXCLUDED_FILES)} files by name (kept out of the index):")
        for f in EXCLUDED_FILES:
            print(f"  - {f['path']}")
            delete_file_vectors(f["id"])
    return files

def ingest(rescan=False, reingest_types=None):
    """python ingest.py                   normal run: only what changed since last time
    python ingest.py --rescan          go through the whole folder and pick up anything
                                       that is in OneDrive but has no chunks in the index
    python ingest.py --reingest all    rebuild the chunks of every file
    python ingest.py --reingest xlsx,xls,csv
                                       rebuild only files of those types
    An interrupted --reingest continues where it stopped when run again."""
    setup_collection()

    msal_app = create_msal_app()
    token = get_access_token(msal_app)
    token_time = time.time()
    AUTH["app"], AUTH["token"] = msal_app, token
    user_id = ONEDRIVE_USER

    delta_token = load_delta_token()

    if reingest_types:
        print(f"Re-ingesting every file of type: {', '.join(reingest_types)}")
        files = scan_folder(token, user_id)
        if files is None:
            return
        todo = [f for f in files if f["name"].split(".")[-1].lower() in reingest_types]
        already = set()
        if os.path.exists(REINGEST_PROGRESS_FILE):
            with open(REINGEST_PROGRESS_FILE) as f:
                already = set(line.strip() for line in f if line.strip())
            print(f"Continuing an interrupted re-ingest: {len(already & set(f['id'] for f in todo))} files already done.")
            print(f"(Delete {REINGEST_PROGRESS_FILE} to start again from the first file.)")
            todo = [f for f in todo if f["id"] not in already]
        token, token_time = process_files(todo, token, user_id, msal_app, token_time,
                                          force=True, done_log=REINGEST_PROGRESS_FILE)
        if not FAILED_DOWNLOADS and os.path.exists(REINGEST_PROGRESS_FILE):
            os.remove(REINGEST_PROGRESS_FILE)

    elif rescan:
        print("Rescan: looking for files that are in OneDrive but not in the index...")
        files = scan_folder(token, user_id)
        if files is None:
            return
        ingested = load_ingested()
        counts = chunks_per_file()
        todo = [f for f in files if f["id"] not in ingested or counts.get(f["id"], 0) == 0]
        print(f"Already indexed: {len(files) - len(todo)} files")
        token, token_time = process_files(todo, token, user_id, msal_app, token_time, force=True)

    elif delta_token:
        print("Delta token found — running incremental sync...")
        changed, deleted, new_delta_token = get_delta_changes(token, user_id, delta_token)

        print(f"Changed/new files: {len(changed)}")
        print(f"Deleted files: {len(deleted)}")

        for file_id in deleted:
            delete_file_vectors(file_id)

        if changed:
            token, token_time = process_files(changed, token, user_id, msal_app, token_time, force=True)

        if new_delta_token:
            save_delta_token(new_delta_token)
            print("Delta token updated.")

    else:
        print("No delta token — running full scan...")
        files = scan_folder(token, user_id)
        if files is None:
            return

        token, token_time = process_files(files, token, user_id, msal_app, token_time)

        print("Saving delta token...")
        _, _, new_delta_token = get_delta_changes(token, user_id, "", resolve=False)
        if new_delta_token:
            save_delta_token(new_delta_token)

    if FAILED_DOWNLOADS:
        print(f"\n{len(FAILED_DOWNLOADS)} files could not be downloaded:")
        for path in FAILED_DOWNLOADS:
            print(f"  - {path}")
        if reingest_types:
            print("Run the same --reingest command again to finish them. It skips the files already done.")
        else:
            print("Run  python ingest.py --rescan  to try them again.")
        print("\nIngestion finished, but NOT complete: see the list above.")
        return

    print("\nIngestion complete.")

if __name__ == "__main__":
    types = None
    if "--reingest" in sys.argv:
        position = sys.argv.index("--reingest")
        if position + 1 >= len(sys.argv):
            sys.exit("Say which types, for example:  python ingest.py --reingest xlsx,xls,csv")
        types = [t.strip().lower().lstrip(".") for t in sys.argv[position + 1].split(",") if t.strip()]
        if "all" in types:
            types = list(SUPPORTED_EXTENSIONS)
    ingest(rescan="--rescan" in sys.argv, reingest_types=types)