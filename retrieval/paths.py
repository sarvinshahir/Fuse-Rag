"""Finding folders and files by NAME.

Search finds text inside documents. A question like "where is the BC Hydro RFP
folder" is about names, so for those the folder and file names are matched too.
"""
import re

from retrieval.file_index import get_file_index
from retrieval.scoping import in_folder

PATH_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "what", "which", "where", "show", "give",
    "find", "path", "folder", "folders", "file", "files", "document", "documents", "located",
    "location", "relevant", "related", "project", "projects", "please", "can", "you", "tell",
    "are", "our", "about", "have", "has", "saved", "stored", "directory", "all", "any", "into",
}


def find_matching_paths(question, folder_path=None, max_folders=6, max_files=12, min_hits=2):
    words = {w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) >= 3 and w not in PATH_STOPWORDS}
    if not words:
        return ""
    try:
        files = get_file_index()
    except Exception as e:
        print(f"Path lookup skipped: {e}")
        return ""

    folders, matches = {}, []
    for f in files:
        if folder_path and not in_folder(f["folder_path"], folder_path):
            continue
        folder_lower, name_lower = f["folder_path"].lower(), f["filename"].lower()
        folder_hits = sum(w in folder_lower for w in words)
        name_hits = sum(w in name_lower for w in words)
        total = sum(w in folder_lower or w in name_lower for w in words)
        # A folder inherits its parents' words, so walk up and credit the
        # shallowest folder that already has all the matching words.
        if folder_hits >= min(min_hits, len(words)):
            parts = f["folder_path"].split("/")
            for depth in range(1, len(parts) + 1):
                candidate = "/".join(parts[:depth])
                if sum(w in candidate.lower() for w in words) == folder_hits:
                    folders[candidate] = folder_hits
                    break
        if total >= min(min_hits, len(words)) and name_hits >= 1:
            matches.append((total, name_hits, f))

    if not folders and not matches:
        return ""
    lines = ["", "Folders and files whose names match the question:"]
    top_folders = sorted(folders.items(), key=lambda kv: (-kv[1], kv[0].count("/"), kv[0].lower()))[:max_folders]
    if top_folders:
        lines.append("Folders:")
        lines += [f"- {path}" for path, _ in top_folders]
    matches.sort(key=lambda m: (-m[0], -m[1], len(m[2]["filename"])))
    if matches:
        lines.append("Files:")
        lines += [f"- {m[2]['folder_path']}/{m[2]['filename']}" for m in matches[:max_files]]
    return "\n".join(lines) + "\n"


def known_folders():
    folders = set()
    for f in get_file_index():
        parts = f["folder_path"].split("/")
        for depth in range(1, len(parts) + 1):
            folders.add("/".join(parts[:depth]))
    return folders


def resolve_folder(name):
    """Turn whatever the model typed into a real folder path, or None."""
    wanted = (name or "").strip().strip("/").lower()
    if not wanted:
        return None
    folders = known_folders()
    exact = [f for f in folders if f.lower() == wanted]
    if exact:
        return exact[0]
    ending = sorted((f for f in folders if f.lower().endswith("/" + wanted)), key=len)
    if ending:
        return ending[0]
    containing = sorted((f for f in folders if wanted in f.lower()), key=len)
    return containing[0] if containing else None


def resolve_file(name):
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    names = {f["filename"] for f in get_file_index()}
    exact = [n for n in names if n.lower() == wanted]
    if exact:
        return exact[0]
    partial = sorted((n for n in names if wanted in n.lower()), key=len)
    return partial[0] if partial else None
