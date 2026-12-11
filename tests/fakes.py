"""Stand-ins for OpenAI and Qdrant, so tests never touch the real services.

FakeQdrant holds a small set of points and applies folder/file filters the way
the real word index does (a folder filter matches any folder containing the
same words). FakeOpenAI plays back a script of chat replies and records every
call it receives.
"""
import json
import re
from types import SimpleNamespace as NS

FPM = "Fuse Power Management"


def point(text, filename, folder, chunk_index=0, page=None, file_id=None):
    payload = {"text": text, "filename": filename, "folder_path": folder,
               "chunk_index": chunk_index, "file_id": file_id or f"{folder}/{filename}"}
    if page:
        payload["page_start"] = page
    return NS(payload=payload, score=None)


def corpus():
    """A small index shaped like the real one: one huge table saved in two
    folders, a few documents, and two folders with overlapping names."""
    table = [
        point(f"File: EV_Population.xlsx | Sheet: Pop\nFSA: V5K; Make: Tesla; Ottawa row; Count: {i}",
              "EV_Population.xlsx", f"{FPM}/RFP 24110/{copy}", i)
        for i in range(12) for copy in ("GravOS", "Full Package")
    ]
    docs = [
        point("File: Ottawa follow-up.docx | Section: Trip\nRob met Finance Canada in Ottawa on December 3, 2026.",
              "Ottawa follow-up.docx", f"{FPM}/Ottawa Meetings", 0),
        point("File: Ottawa follow-up.docx | Section: Next steps\nSagar will send the Ottawa brief to Finance Canada.",
              "Ottawa follow-up.docx", f"{FPM}/Ottawa Meetings", 1),
        point("File: Meetings.xlsx | Sheet: Oct\nDate: 2026-10-05; Meeting: NRCan; City: Ottawa",
              "Meetings in Ottawa (Oct 2026).xlsx", FPM, 0),
        point("File: Pitch.pptx | Slide 1\nFuse Power Management pitch deck title slide",
              "Pitch.pptx", f"{FPM}/Pitchdecks", 0, page=1),
        point("File: Pitch.pptx | Slide 4\nFuse partners: GravOS and ChargeScape",
              "Pitch.pptx", f"{FPM}/Pitchdecks", 3, page=4),
        point("File: Budget.xlsx | Sheet: 2026\nItem: Ottawa travel budget; Amount: 4000",
              "Budget.xlsx", f"{FPM}/Finance", 0),
        point("File: Old budget.xlsx | Sheet: 2024\nItem: Ottawa travel budget; Amount: 2500",
              "Old budget.xlsx", f"{FPM}/Finance Archive", 0),
    ]
    return table + docs


def _words(text):
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _matches(p, flt):
    if flt is None:
        return True
    for cond in flt.must or []:
        value = p.payload.get(cond.key, "")
        text = getattr(cond.match, "text", None)
        if text is not None:
            if not _words(text) <= _words(value):       # word match, like the real TEXT index
                return False
        elif value != cond.match.value:
            return False
    return True


def describe_filter(flt):
    """A filter as plain, order-independent data, for comparing calls."""
    if flt is None:
        return None
    return sorted((c.key, type(c.match).__name__, getattr(c.match, "text", None) or getattr(c.match, "value", None))
                  for c in flt.must or [])


class FakeQdrant:
    def __init__(self, points=None, embeddings=None):
        self.points = corpus() if points is None else points
        self.embeddings = embeddings if embeddings is not None else {}   # vector id -> query text
        self.calls = []

    def query_points(self, collection_name, query, limit, query_filter=None, with_payload=True):
        text = self.embeddings.get(query[0], "")
        self.calls.append({"op": "query_points", "collection": collection_name, "query": text,
                           "limit": limit, "filter": describe_filter(query_filter)})
        wanted = _words(text)
        scored = []
        for position, p in enumerate(self.points):
            if _matches(p, query_filter):
                overlap = len(wanted & _words(p.payload["text"] + " " + p.payload["filename"]))
                scored.append((-overlap, position, NS(payload=p.payload, score=round(overlap / (len(wanted) or 1), 3))))
        scored.sort(key=lambda s: s[:2])
        return NS(points=[s[2] for s in scored[:limit]])

    def scroll(self, collection_name, limit, scroll_filter=None, offset=None, with_payload=True, with_vectors=False):
        self.calls.append({"op": "scroll", "collection": collection_name, "limit": limit, "offset": offset,
                           "filter": describe_filter(scroll_filter), "with_payload": with_payload})
        matching = [p for p in self.points if _matches(p, scroll_filter)]
        start = offset or 0
        page = matching[start:start + limit]
        next_offset = start + limit if start + limit < len(matching) else None
        return [NS(payload=p.payload) for p in page], next_offset


def tool_call(name, call_id="call_1", **args):
    return NS(id=call_id, function=NS(name=name, arguments=json.dumps(args)))


def raw_tool_call(name, arguments, call_id="call_1"):
    return NS(id=call_id, function=NS(name=name, arguments=arguments))


def reply(content=None, calls=None):
    return NS(choices=[NS(message=NS(content=content, tool_calls=calls))])


class FakeOpenAI:
    """script: a list of replies, or functions that take the call's keyword
    arguments and return a reply (or raise)."""

    def __init__(self, script=None, embeddings=None):
        self.script = list(script or [])
        self.chat_calls = []
        self.embedded = []
        self.embedding_texts = embeddings if embeddings is not None else {}
        self.chat = NS(completions=NS(create=self._chat))
        self.embeddings = NS(create=self._embed)

    def _chat(self, **kwargs):
        # Snapshot: the caller keeps appending to the same messages list.
        kwargs = dict(kwargs, messages=json.loads(json.dumps(kwargs["messages"])))
        self.chat_calls.append(kwargs)
        if not self.script:
            raise AssertionError("The model was called more times than the script allows")
        step = self.script.pop(0)
        return step(kwargs) if callable(step) else step

    def _embed(self, input, model):
        self.embedded.append({"input": input, "model": model})
        vector_id = float(len(self.embedding_texts))
        self.embedding_texts[vector_id] = input
        return NS(data=[NS(embedding=[vector_id])])


def make_clients(script=None, points=None):
    """A FakeOpenAI and FakeQdrant wired together."""
    shared = {}
    return FakeOpenAI(script, shared), FakeQdrant(points, shared)
