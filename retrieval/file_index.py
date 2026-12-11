"""The list of every folder and file in the index.

One pass over the whole collection (only the two fields needed). With a large
index this takes around a minute, so it is built in the background when the
app starts and then kept for INDEX_TTL_SECONDS. Open /folders?refresh=true to
rebuild it right after an ingestion run.
"""
import threading
import time

import clients
import settings

_index_cache = {"built_at": 0.0, "files": []}
_index_lock = threading.Lock()


def build_file_index():
    seen = {}
    offset = None
    while True:
        points, offset = clients.get_qdrant().scroll(
            collection_name=settings.COLLECTION_NAME,
            limit=1000,
            offset=offset,
            with_payload=["folder_path", "filename"],
            with_vectors=False
        )
        for point in points:
            fp = point.payload.get("folder_path", "")
            fn = point.payload.get("filename", "")
            if fp and fn and (fp, fn) not in seen:
                seen[(fp, fn)] = {"filename": fn, "folder_path": fp}
        if offset is None:
            break
    return sorted(seen.values(), key=lambda x: (x["filename"].lower(), x["folder_path"].lower()))


def get_file_index(refresh=False):
    with _index_lock:
        stale = time.time() - _index_cache["built_at"] > settings.INDEX_TTL_SECONDS
        if refresh or stale or not _index_cache["files"]:
            _index_cache["files"] = build_file_index()
            _index_cache["built_at"] = time.time()
        return _index_cache["files"]


def set_file_index(files):
    """For tests: load a ready-made list instead of scanning Qdrant."""
    with _index_lock:
        _index_cache["files"] = files
        _index_cache["built_at"] = time.time()
