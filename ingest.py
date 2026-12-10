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
from urllib.parse import unquote

from config import (
    ONEDRIVE_USER, ONEDRIVE_FOLDER, ONEDRIVE_PARENT,
    CHUNK_SIZE, CHUNK_OVERLAP, BATCH_SIZE, UPSERT_BATCH,
    MAX_FILE_SIZE, MAX_CHUNK_CHARS, COLLECTION_NAME,
    PROGRESS_FILE, SUPPORTED_EXTENSIONS, SCOPES, TOKEN_REFRESH_INTERVAL
)

load_dotenv()

openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
qdrant = QdrantClient(
    url=os.getenv("QDRANT_URL"),
    api_key=os.getenv("QDRANT_API_KEY")
)

DELTA_TOKEN_FILE = "delta_token.txt"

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

def get_access_token(msal_app):
    accounts = msal_app.get_accounts()
    if accounts:
        result = msal_app.acquire_token_silent(SCOPES, account=accounts[0])
        if result and "access_token" in result:
            print("Token refreshed silently.")
            return result["access_token"]
    result = msal_app.acquire_token_interactive(scopes=SCOPES)
    return result["access_token"]

def maybe_refresh_token(msal_app, token, token_time):
    if time.time() - token_time > TOKEN_REFRESH_INTERVAL:
        print("\nRefreshing token...")
        new_token = get_access_token(msal_app)
        return new_token, time.time()
    return token, token_time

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
                ext = item["name"].split(".")[-1].lower()
                size = item.get("size", 0)
                if ext in SUPPORTED_EXTENSIONS and size <= MAX_FILE_SIZE:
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
                ext = item["name"].split(".")[-1].lower()
                size = item.get("size", 0)
                if ext in SUPPORTED_EXTENSIONS:
                    if size > MAX_FILE_SIZE:
                        skipped.append({"name": item["name"], "path": item_path, "size_mb": round(size/1_000_000, 1)})
                    else:
                        files.append({"id": item["id"], "name": item["name"], "folder_path": current_path, "full_path": item_path})
        url = response.get("@odata.nextLink")

    return files, skipped

# ── Text extraction ───────────────────────────────────────
def extract_text(token, user_id, file_info):
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{file_info['id']}/content"

    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, timeout=120)
            break
        except Exception as e:
            if attempt < 2:
                print(f"  Connection error, retrying ({attempt+1}/3)...")
                time.sleep(3)
            else:
                print(f"  Skipping after 3 failed attempts: {file_info['name']}")
                return ""

    ext = file_info["name"].split(".")[-1].lower()
    try:
        if ext == "pdf":
            doc = fitz.open(stream=response.content, filetype="pdf")
            return "\n".join(page.get_text() for page in doc)
        elif ext == "docx":
            doc = docx.Document(io.BytesIO(response.content))
            return "\n".join(p.text for p in doc.paragraphs if p.text.strip())
        elif ext in ["xlsx", "xls"]:
            wb = openpyxl.load_workbook(io.BytesIO(response.content), data_only=True)
            text = ""
            for sheet in wb.worksheets:
                text += f"\nSheet: {sheet.title}\n"
                for row in sheet.iter_rows(values_only=True):
                    row_text = " | ".join(str(cell) for cell in row if cell is not None)
                    if row_text.strip():
                        text += row_text + "\n"
            return text
    except Exception as e:
        print(f"  Error extracting {file_info['name']}: {e}")
        return ""
    return ""

# ── Chunking ──────────────────────────────────────────────
def chunk_text(text):
    words = text.split()
    chunks = []
    start = 0
    while start < len(words):
        end = start + CHUNK_SIZE
        chunk = " ".join(words[start:end])
        chunks.append(chunk[:MAX_CHUNK_CHARS])
        start += CHUNK_SIZE - CHUNK_OVERLAP
    return chunks

# ── Embedding ─────────────────────────────────────────────
def embed_batch(texts):
    texts = [t[:MAX_CHUNK_CHARS] for t in texts]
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

    try:
        qdrant.create_payload_index(
            collection_name=COLLECTION_NAME,
            field_name="folder_path",
            field_schema=PayloadSchemaType.TEXT
        )
    except Exception:
        pass

    try:
        qdrant.create_payload_index(
            collection_name=COLLECTION_NAME,
            field_name="filename",
            field_schema=PayloadSchemaType.KEYWORD
        )
    except Exception:
        pass

# ── Delete vectors for a file ─────────────────────────────
def delete_file_vectors(file_id):
    from qdrant_client.models import Filter, FieldCondition, MatchValue
    try:
        qdrant.delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[FieldCondition(key="file_id", match=MatchValue(value=file_id))]
            )
        )
        print(f"  Deleted vectors for file: {file_id}")
    except Exception as e:
        print(f"  Could not delete vectors: {e}")

# ── Process files ─────────────────────────────────────────
def process_files(files, token, user_id, msal_app, token_time, force=False):
    """force=True re-indexes files even if they were ingested before (used by
    delta sync, where every file in the list is new or has changed)."""
    ingested = load_ingested()
    to_process = files if force else [f for f in files if f["id"] not in ingested]
    print(f"To process: {len(to_process)} files")

    for idx, file_info in enumerate(to_process):
        token, token_time = maybe_refresh_token(msal_app, token, token_time)
        print(f"[{idx+1}/{len(to_process)}] {file_info['full_path']}")

        text = extract_text(token, user_id, file_info)
        if not text.strip():
            print(f"  Skipping (no text extracted)")
            if file_info["id"] not in ingested:
                mark_ingested(file_info["id"])
                ingested.add(file_info["id"])
            continue

        chunks = chunk_text(text)
        points = []

        for batch_start in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[batch_start:batch_start + BATCH_SIZE]
            vectors = embed_batch(batch)
            for j, (chunk, vector) in enumerate(zip(batch, vectors)):
                i = batch_start + j
                points.append(PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{file_info['id']}_{i}")),
                    vector=vector,
                    payload={
                        "text": chunk,
                        "filename": file_info["name"],
                        "folder_path": file_info["folder_path"],
                        "full_path": file_info["full_path"],
                        "chunk_index": i,
                        "file_id": file_info["id"]
                    }
                ))

        # Re-indexing an existing file: clear its old chunks first, so a file
        # that got shorter does not leave stale chunks behind.
        if file_info["id"] in ingested:
            delete_file_vectors(file_info["id"])

        for i in range(0, len(points), UPSERT_BATCH):
            qdrant.upsert(collection_name=COLLECTION_NAME, points=points[i:i+UPSERT_BATCH])

        if file_info["id"] not in ingested:
            mark_ingested(file_info["id"])
            ingested.add(file_info["id"])
        print(f"  Uploaded {len(points)} chunks")

    return token, token_time

# ── Main pipeline ─────────────────────────────────────────
def ingest():
    setup_collection()

    msal_app = create_msal_app()
    token = get_access_token(msal_app)
    token_time = time.time()
    user_id = ONEDRIVE_USER

    delta_token = load_delta_token()

    if delta_token:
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
        parent_id = "root"
        if ONEDRIVE_PARENT:
            parent_id = get_folder_id(token, ONEDRIVE_PARENT, user_id) or "root"

        folder_id = get_folder_id(token, ONEDRIVE_FOLDER, user_id, parent_id=parent_id)
        if not folder_id:
            print(f"ERROR: Could not find '{ONEDRIVE_FOLDER}' folder")
            return

        print(f"Scanning {ONEDRIVE_FOLDER}...")
        files, skipped = list_files_recursive(token, user_id, folder_id, current_path=ONEDRIVE_FOLDER)
        print(f"Found {len(files)} files total")

        if skipped:
            print(f"Skipped {len(skipped)} large files:")
            for s in skipped:
                print(f"  - {s['name']} ({s['size_mb']}MB)")

        token, token_time = process_files(files, token, user_id, msal_app, token_time)

        print("Saving delta token...")
        _, _, new_delta_token = get_delta_changes(token, user_id, "", resolve=False)
        if new_delta_token:
            save_delta_token(new_delta_token)

    print("\nIngestion complete.")

if __name__ == "__main__":
    ingest()