"""retrieval/: scoping, searches, the file index, name lookup, classic RAG."""
import settings
from retrieval import classic, file_index, intent, paths, search
from retrieval.scoping import in_folder, scope_filter
from schemas import Message
from tests.fakes import FPM, describe_filter, point, reply


# ── Scoping ───────────────────────────────────────────────
def test_in_folder_matches_the_folder_and_its_children_only():
    assert in_folder(f"{FPM}/Finance", f"{FPM}/Finance")
    assert in_folder(f"{FPM}/Finance/2026", f"{FPM}/Finance/")
    assert not in_folder(f"{FPM}/Finance Archive", f"{FPM}/Finance")
    assert not in_folder(None, f"{FPM}/Finance")


def test_scope_filter():
    assert scope_filter() is None
    assert describe_filter(scope_filter("A/B", "f.pdf")) == [
        ("filename", "MatchValue", "f.pdf"), ("folder_path", "MatchText", "A/B")]


# ── Searches ──────────────────────────────────────────────
def test_search_embeds_with_the_configured_model_and_caps_at_top_k(fake):
    openai_client, qdrant = fake(points=[point(f"ottawa {i}", f"f{i}.pdf", FPM, i) for i in range(40)])
    results = search.search("ottawa")
    assert openai_client.embedded == [{"input": "ottawa", "model": "text-embedding-3-small"}]
    assert qdrant.calls[0]["collection"] == "fuse-knowledge" and qdrant.calls[0]["limit"] == settings.TOP_K
    assert len(results) == settings.TOP_K


def test_search_in_a_folder_overfetches_and_drops_lookalike_folders(fake):
    _, qdrant = fake()
    results = search.search("ottawa travel budget", folder_path=f"{FPM}/Finance")
    assert qdrant.calls[0]["limit"] == settings.TOP_K * 4
    # "Finance Archive" contains the same words, so Qdrant returns it; it must be removed here.
    assert {r.payload["filename"] for r in results} == {"Budget.xlsx"}


def test_search_limited_to_one_file(fake):
    _, qdrant = fake()
    results = search.search("partners", selected_file="Pitch.pptx")
    assert ("filename", "MatchValue", "Pitch.pptx") in qdrant.calls[0]["filter"]
    assert {r.payload["filename"] for r in results} == {"Pitch.pptx"}


def test_diverse_search_caps_each_file_and_counts_copies_once(fake):
    _, qdrant = fake()
    results = search.diverse_search("Tesla count Ottawa")
    names = [r.payload["filename"] for r in results]
    assert qdrant.calls[0]["limit"] == settings.AGENT_CANDIDATES
    assert names.count("EV_Population.xlsx") == settings.AGENT_MAX_PER_FILE
    assert len(results) <= settings.AGENT_TOP_K
    assert len({(r.payload["filename"], r.payload["text"]) for r in results}) == len(results)


def test_diverse_search_kind(fake):
    fake()
    assert all(r.payload["filename"].endswith((".docx", ".pptx", ".pdf"))
               for r in search.diverse_search("Ottawa", kind="documents"))
    assert all(r.payload["filename"].endswith((".xlsx", ".xls", ".csv"))
               for r in search.diverse_search("Ottawa", kind="spreadsheets"))


def test_diverse_search_in_one_file_has_no_per_file_cap(fake):
    fake()
    results = search.diverse_search("Tesla count", filename="EV_Population.xlsx")
    assert len(results) == settings.AGENT_TOP_K


def test_diverse_search_stays_inside_the_folder(fake):
    fake()
    results = search.diverse_search("ottawa travel budget", folder_path=f"{FPM}/Finance")
    assert [r.payload["filename"] for r in results] == ["Budget.xlsx"]


def test_fetch_all_file_chunks_returns_document_order(fake):
    fake(points=[point("third", "a.pdf", FPM, 2), point("first", "a.pdf", FPM, 0),
                 point("second", "a.pdf", FPM, 1), point("other", "b.pdf", FPM, 0)])
    assert [r.payload["text"] for r in search.fetch_all_file_chunks("a.pdf")] == ["first", "second", "third"]


# ── File index ────────────────────────────────────────────
def test_file_index_lists_each_file_once_sorted_ignoring_case(fake):
    _, qdrant = fake(points=[point("x", "beta.pdf", "A"), point("y", "beta.pdf", "A", 1),
                             point("z", "Alpha.pdf", "B"), point("w", "alpha.pdf", "A")])
    files = file_index.get_file_index()
    assert [(f["filename"], f["folder_path"]) for f in files] == [
        ("alpha.pdf", "A"), ("Alpha.pdf", "B"), ("beta.pdf", "A")]
    assert qdrant.calls[0]["with_payload"] == ["folder_path", "filename"]


def test_file_index_reads_every_page_and_is_cached(fake, monkeypatch):
    _, qdrant = fake(points=[point("x", f"f{i:04}.pdf", "A") for i in range(2500)])
    assert len(file_index.get_file_index()) == 2500
    assert [c["offset"] for c in qdrant.calls] == [None, 1000, 2000]
    file_index.get_file_index()
    assert len(qdrant.calls) == 3                                    # served from the cache
    file_index.get_file_index(refresh=True)
    assert len(qdrant.calls) == 6
    monkeypatch.setattr(settings, "INDEX_TTL_SECONDS", -1)           # everything is stale
    file_index.get_file_index()
    assert len(qdrant.calls) == 9


# ── Finding by name ───────────────────────────────────────
def test_find_matching_paths_lists_folders_and_files(fake):
    fake()
    found = paths.find_matching_paths("where is the ottawa meetings folder")
    assert f"- {FPM}/Ottawa Meetings" in found
    assert f"- {FPM}/Meetings in Ottawa (Oct 2026).xlsx" in found
    assert "Budget.xlsx" not in found                                 # needs two matching words by default
    assert paths.find_matching_paths("where is the file") == ""       # only stop-words
    assert paths.find_matching_paths("zebra unicorn") == ""


def test_find_matching_paths_respects_the_folder_scope(fake):
    fake()
    found = paths.find_matching_paths("budget", f"{FPM}/Finance", min_hits=1)
    assert "Budget.xlsx" in found and "Old budget.xlsx" not in found


def test_resolve_folder_and_file(fake):
    fake()
    assert paths.resolve_folder("finance") == f"{FPM}/Finance"
    assert paths.resolve_folder(f"/{FPM}/Pitchdecks/") == f"{FPM}/Pitchdecks"
    assert paths.resolve_folder("rfp") == f"{FPM}/RFP 24110"
    assert paths.resolve_folder("nowhere") is None and paths.resolve_folder("") is None
    assert paths.resolve_file("pitch.pptx") == "Pitch.pptx"
    assert paths.resolve_file("budget") == "Budget.xlsx"             # shortest match
    assert paths.resolve_file("nope") is None


# ── Intent ────────────────────────────────────────────────
def test_intent_rules():
    for message in ("hi", "Thanks!", "good morning", "ok."):
        assert intent.is_small_talk(message) and not intent.is_search_query(message)
    for message in ("when was the last time Rob go to ottawa", "he had meetings there", "thanks, and the budget?"):
        assert intent.is_search_query(message)
    assert intent.is_overview_question("What's in this file?") and not intent.is_overview_question("who is Rob")
    assert intent.is_location_question("which folder is it in") and not intent.is_location_question("who is Rob")


# ── Classic RAG ───────────────────────────────────────────
def test_classic_answer_searches_once_and_numbers_its_sources(fake):
    openai_client, qdrant = fake([reply("Rob was there on December 3 [1].")])
    out = classic.classic_answer("Rob Ottawa Finance Canada December")
    assert out["model"] == "gpt-4o-mini" and out["rewritten_query"] == "Rob Ottawa Finance Canada December"
    assert out["sources"][0] == {"index": 1, "filename": "Ottawa follow-up.docx", "folder_path": f"{FPM}/Ottawa Meetings"}
    assert [c["rank"] for c in out["retrieved_chunks"]] == list(range(1, len(out["retrieved_chunks"]) + 1))
    prompt = openai_client.chat_calls[0]["messages"][-1]["content"]
    assert f"[1] Location: {FPM}/Ottawa Meetings/Ottawa follow-up.docx" in prompt and "Today's date is" in prompt
    assert len(qdrant.calls) == 1 and "tools" not in openai_client.chat_calls[0]


def test_classic_answer_rewrites_follow_ups_and_drops_the_repeated_question(fake):
    openai_client, qdrant = fake([reply(" Rob meetings in Ottawa "), reply("NRCan [1].")])
    history = [Message(role="user", content="when was Rob in Ottawa"), Message(role="assistant", content="Dec 3."),
               Message(role="user", content="he had meetings there")]
    out = classic.classic_answer("he had meetings there", history=history)
    assert out["rewritten_query"] == "Rob meetings in Ottawa" and qdrant.calls[0]["query"] == "Rob meetings in Ottawa"
    rewrite_prompt = openai_client.chat_calls[0]["messages"][0]["content"]
    assert rewrite_prompt.count("he had meetings there") == 1
    assert [m["role"] for m in openai_client.chat_calls[1]["messages"]] == ["user", "assistant", "user"]


def test_classic_answer_when_nothing_is_found(fake):
    openai_client, _ = fake([])
    out = classic.classic_answer("ottawa", selected_file="Nope.pdf")
    assert out["answer"].startswith("I couldn't find information") and out["sources"] == []
    assert openai_client.chat_calls == []


def test_classic_overview_reads_the_whole_file_without_searching(fake):
    openai_client, qdrant = fake([reply("A pitch deck.")])
    out = classic.classic_answer("summarize this file", f"{FPM}/Pitchdecks", "Pitch.pptx")
    assert [c["op"] for c in qdrant.calls] == ["scroll"] and openai_client.embedded == []
    assert [c["chunk_index"] for c in out["retrieved_chunks"]] == [0, 3]
    assert 'has selected the file "Pitch.pptx"' in openai_client.chat_calls[0]["messages"][-1]["content"]


def test_classic_location_question_adds_matching_names(fake):
    openai_client, _ = fake([reply("In Finance [1].")])
    classic.classic_answer("where is the ottawa meetings folder")
    assert "Folders and files whose names match the question:" in openai_client.chat_calls[0]["messages"][-1]["content"]


def test_classic_small_talk_does_not_search(fake):
    openai_client, qdrant = fake([reply("Hello!")])
    out = classic.classic_answer("hello")
    assert out["answer"] == "Hello!" and qdrant.calls == [] and openai_client.chat_calls[0]["temperature"] == 0.7


# ── Settings that shape retrieval ─────────────────────────
def test_retrieval_settings_are_unchanged():
    assert (settings.COLLECTION_NAME, settings.EMBEDDING_MODEL, settings.ANSWER_MODEL) == (
        "fuse-knowledge", "text-embedding-3-small", "gpt-4o-mini")
    assert (settings.TOP_K, settings.AGENT_TOP_K, settings.AGENT_MAX_PER_FILE, settings.AGENT_CANDIDATES) == (15, 8, 3, 60)
    assert (settings.AGENT_MAX_ROUNDS, settings.AGENT_READ_FILE_PARTS, settings.INDEX_TTL_SECONDS) == (4, 30, 12 * 3600)
