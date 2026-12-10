"""Audit: compare what is in OneDrive with what is in Qdrant.

Read-only. It changes nothing in OneDrive or Qdrant.

Run:   python audit.py
Makes: audit_report.csv  (one row per file in the Fuse folder)
       and prints a summary in the terminal.
"""
import csv
import time
from collections import Counter, defaultdict  # noqa

import requests

from config import (
    ONEDRIVE_USER, ONEDRIVE_FOLDER, ONEDRIVE_PARENT,
    max_size_for, is_excluded, SUPPORTED_EXTENSIONS,
)
from ingest import create_msal_app, get_access_token, get_folder_id, chunks_per_file

REPORT_FILE = "audit_report.csv"


def graph_get(url, token):
    """GET with a few retries, so one slow response does not end the audit."""
    for attempt in range(4):
        try:
            data = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=60).json()
            if "error" not in data:
                return data
            print(f"  Graph error: {data['error'].get('code')}, retrying...")
        except Exception as e:
            print(f"  Connection problem ({e}), retrying...")
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"Graph request kept failing: {url}")


def list_everything(token, user_id, folder_id, current_path):
    """Every file under the folder, of ANY type, plus every folder path."""
    files, folders = [], [current_path]
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/drive/items/{folder_id}/children"
    while url:
        data = graph_get(url, token)
        for item in data.get("value", []):
            item_path = f"{current_path}/{item['name']}"
            if "folder" in item:
                sub_files, sub_folders = list_everything(token, user_id, item["id"], item_path)
                files += sub_files
                folders += sub_folders
            elif "file" in item:
                name = item["name"]
                files.append({
                    "id": item["id"],
                    "name": name,
                    "folder_path": current_path,
                    "ext": name.rsplit(".", 1)[-1].lower() if "." in name else "(none)",
                    "size": item.get("size", 0),
                })
        url = data.get("@odata.nextLink")
    return files, folders


def classify(f, chunk_count):
    if is_excluded(f["name"]):
        return "excluded on purpose" if chunk_count == 0 else "SHOULD BE EXCLUDED but is indexed"
    if chunk_count > 0:
        return "indexed"
    if f["ext"] not in SUPPORTED_EXTENSIONS:
        return "unsupported file type"
    if f["size"] > max_size_for(f["ext"]):
        return "too large for its type"
    if f["ext"] == "xls":
        return "old Excel format (.xls)"
    if f["ext"] == "pdf":
        return "no text found (likely scanned PDF)"
    return "no text found"


def top_folder(path):
    parts = path.split("/")
    return parts[1] if len(parts) > 1 else "(top level)"


def main():
    token = get_access_token(create_msal_app())
    parent_id = get_folder_id(token, ONEDRIVE_PARENT, ONEDRIVE_USER) if ONEDRIVE_PARENT else "root"
    folder_id = get_folder_id(token, ONEDRIVE_FOLDER, ONEDRIVE_USER, parent_id=parent_id or "root")
    if not folder_id:
        print(f"ERROR: Could not find '{ONEDRIVE_FOLDER}' folder")
        return

    print(f"Listing every file in {ONEDRIVE_FOLDER} (a few minutes)...")
    files, folders = list_everything(token, ONEDRIVE_USER, folder_id, ONEDRIVE_FOLDER)
    print("Counting chunks in Qdrant...")
    counts = chunks_per_file()

    rows = []
    for f in files:
        n = counts.get(f["id"], 0)
        rows.append({
            "status": classify(f, n),
            "top_folder": top_folder(f["folder_path"]),
            "folder_path": f["folder_path"],
            "filename": f["name"],
            "type": f["ext"],
            "size_mb": round(f["size"] / 1_000_000, 2),
            "chunks": n,
        })
    rows.sort(key=lambda r: (r["status"] == "indexed", r["status"], r["folder_path"], r["filename"]))

    with open(REPORT_FILE, "w", newline="", encoding="utf-8-sig") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    total = len(rows)
    by_status = Counter(r["status"] for r in rows)
    print(f"\n{'=' * 60}\nFiles in OneDrive: {total}    Chunks in Qdrant: {sum(counts.values())}\n")
    for status, n in by_status.most_common():
        print(f"  {n:>5}  ({n / total:5.1%})  {status}")

    print("\nMissing files by type:")
    missing_types = Counter(r["type"] for r in rows if r["status"] != "indexed")
    for ext, n in missing_types.most_common(12):
        print(f"  {n:>5}  .{ext}")

    per_folder = defaultdict(lambda: [0, 0])          # top folder -> [indexed, total]
    for r in rows:
        per_folder[r["top_folder"]][1] += 1
        if r["status"] == "indexed":
            per_folder[r["top_folder"]][0] += 1
    for path in folders:                              # folders with no files at all
        per_folder.setdefault(top_folder(path), [0, 0])
    if per_folder.get("(top level)") == [0, 0]:
        per_folder.pop("(top level)")

    invisible = sorted(name for name, (ok, _) in per_folder.items() if ok == 0)
    print(f"\nTop-level folders with nothing indexed (not shown in the assistant): {len(invisible)}")
    for name in invisible:
        print(f"  - {name}  ({per_folder[name][1]} files)")

    print("\nTop-level folders with the most missing files:")
    worst = sorted(per_folder.items(), key=lambda kv: kv[1][1] - kv[1][0], reverse=True)[:15]
    for name, (ok, n) in worst:
        if n - ok:
            print(f"  {n - ok:>5} of {n:<5} missing   {name}")

    print(f"\nFull list saved to {REPORT_FILE} (opens in Excel).")


if __name__ == "__main__":
    main()