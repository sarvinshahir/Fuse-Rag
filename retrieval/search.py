"""Every query against the Qdrant collection's text."""
import clients
import settings
from retrieval.embeddings import embed_query
from retrieval.scoping import in_folder, scope_filter


def search(query_text, folder_path=None, selected_file=None):
    """Classic search: the TOP_K closest chunks inside the chosen scope."""
    query_vector = embed_query(query_text)

    # The folder_path index is a word index, so the Qdrant filter matches any
    # folder containing the same words. Fetch extra candidates, then keep only
    # chunks that are really inside the selected folder.
    results = clients.get_qdrant().query_points(
        collection_name=settings.COLLECTION_NAME,
        query=query_vector,
        limit=settings.TOP_K * 4 if folder_path else settings.TOP_K,
        query_filter=scope_filter(folder_path, selected_file),
        with_payload=True
    ).points
    if folder_path:
        results = [r for r in results if in_folder(r.payload.get("folder_path"), folder_path)]
    return results[:settings.TOP_K]


def diverse_search(query, folder_path=None, filename=None, kind="any"):
    """Search used by the agent: fewer chunks, at most a few per file, identical
    copies counted once, optionally documents only or spreadsheets only."""
    candidates = clients.get_qdrant().query_points(
        collection_name=settings.COLLECTION_NAME,
        query=embed_query(query),
        limit=settings.AGENT_CANDIDATES,
        query_filter=scope_filter(folder_path, filename),
        with_payload=True
    ).points

    results, seen, per_file = [], set(), {}
    for r in candidates:
        name = r.payload.get("filename", "")
        if folder_path and not in_folder(r.payload.get("folder_path"), folder_path):
            continue
        extension = name.rsplit(".", 1)[-1].lower()
        if kind == "documents" and extension not in settings.DOC_EXTENSIONS:
            continue
        if kind == "spreadsheets" and extension not in settings.SHEET_EXTENSIONS:
            continue
        key = (name, r.payload.get("text", ""))
        if key in seen:                                   # same file saved in several folders
            continue
        seen.add(key)
        if not filename and per_file.get(name, 0) >= settings.AGENT_MAX_PER_FILE:
            continue
        per_file[name] = per_file.get(name, 0) + 1
        results.append(r)
        if len(results) >= settings.AGENT_TOP_K:
            break
    return results


def fetch_all_file_chunks(filename, folder_path=None):
    """A file's chunks from the beginning, in document order (first 200)."""
    results, _ = clients.get_qdrant().scroll(
        collection_name=settings.COLLECTION_NAME,
        scroll_filter=scope_filter(folder_path, filename),
        limit=200,
        with_payload=True
    )
    if folder_path:
        results = [r for r in results if in_folder(r.payload.get("folder_path"), folder_path)]
    # Put the chunks back in document order.
    results.sort(key=lambda r: r.payload.get("chunk_index") or 0)
    return results
