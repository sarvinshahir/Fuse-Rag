"""Folder scoping shared by every search."""
from qdrant_client.models import FieldCondition, Filter, MatchText, MatchValue


def in_folder(path, folder):
    """True if `path` is `folder` itself or sits anywhere underneath it."""
    path = (path or "").strip("/")
    folder = (folder or "").strip("/")
    return path == folder or path.startswith(folder + "/")


def scope_filter(folder_path=None, filename=None):
    """The Qdrant filter for a folder and/or file, or None for no limit.

    The folder_path index is a word index, so this matches any folder
    containing the same words. Callers must also check results with in_folder().
    """
    must = []
    if folder_path:
        must.append(FieldCondition(key="folder_path", match=MatchText(text=folder_path)))
    if filename:
        must.append(FieldCondition(key="filename", match=MatchValue(value=filename)))
    return Filter(must=must) if must else None
