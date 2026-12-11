"""agents/tools.py and agents/executor.py: what is offered, and what a call does."""
import settings
from agents import tools
from agents.executor import ToolExecutor
from tests.fakes import FPM, point


def searches(qdrant):
    """The text searches, leaving out the scans that build the file index."""
    return [c for c in qdrant.calls if c["op"] == "query_points"]


def test_tool_definitions():
    names = [t["function"]["name"] for t in tools.AGENT_TOOLS]
    assert names == ["search_documents", "find_files", "read_file"]
    search = tools.AGENT_TOOLS[0]["function"]["parameters"]
    assert search["required"] == ["query"] and set(search["properties"]) == {"query", "folder", "file_name", "kind"}
    assert search["properties"]["kind"]["enum"] == ["any", "documents", "spreadsheets"]
    assert all(t["type"] == "function" for t in tools.AGENT_TOOLS)


def test_search_documents_returns_numbered_passages_with_locations(fake):
    fake()
    ex = ToolExecutor("question")
    text = ex.run("search_documents", {"query": "Fuse partners GravOS ChargeScape"})
    assert text.startswith(f"[1] Location: {FPM}/Pitchdecks/Pitch.pptx, page/slide 4\n")
    assert ex.queries == ["Fuse partners GravOS ChargeScape"]
    assert ex.sources[0] == {"index": 1, "filename": "Pitch.pptx", "folder_path": f"{FPM}/Pitchdecks"}
    first = ex.retrieved_chunks[0]
    assert first["rank"] == 1 and first["page"] == 4 and first["chunk_index"] == 3 and first["score"] is not None


def test_the_same_chunk_keeps_its_number_across_searches(fake):
    fake()
    ex = ToolExecutor("question")
    ex.run("search_documents", {"query": "Finance Canada December"})
    count = len(ex.sources)
    again = ex.run("search_documents", {"query": "Finance Canada December"})
    assert len(ex.sources) == count and again.startswith("[1] ")
    assert [s["index"] for s in ex.sources] == list(range(1, count + 1))


def test_an_empty_query_falls_back_to_the_users_question(fake):
    _, qdrant = fake()
    ex = ToolExecutor("Ottawa budget")
    ex.run("search_documents", {"query": "   "})
    assert qdrant.calls[0]["query"] == "Ottawa budget" and ex.queries == ["Ottawa budget"]


def test_one_big_table_cannot_fill_the_results(fake):
    fake()
    text = ToolExecutor("q").run("search_documents", {"query": "Tesla count Ottawa"})
    assert text.count("/EV_Population.xlsx\n") == settings.AGENT_MAX_PER_FILE


def test_sidebar_folder_always_applies_and_outside_folders_are_refused(fake):
    _, qdrant = fake()
    ex = ToolExecutor("q", folder_path=f"{FPM}/Pitchdecks")
    text = ex.run("search_documents", {"query": "Ottawa travel budget", "folder": "Finance"})
    assert text.startswith("Folder 'Finance' was not found, so the search was not narrowed to it.")
    assert "Budget.xlsx" not in text and "Pitch.pptx" in text
    assert ("folder_path", "MatchText", f"{FPM}/Pitchdecks") in searches(qdrant)[0]["filter"]


def test_model_can_narrow_to_a_subfolder_of_the_sidebar_folder(fake):
    _, qdrant = fake()
    ex = ToolExecutor("q", folder_path=f"{FPM}/RFP 24110")
    ex.run("search_documents", {"query": "Tesla", "folder": "GravOS"})
    assert ("folder_path", "MatchText", f"{FPM}/RFP 24110/GravOS") in searches(qdrant)[0]["filter"]
    assert {c["folder_path"] for c in ex.retrieved_chunks} == {f"{FPM}/RFP 24110/GravOS"}


def test_model_can_narrow_by_folder_and_file_name(fake):
    fake()
    ex = ToolExecutor("q")
    ex.run("search_documents", {"query": "budget", "folder": "finance archive"})
    assert [s["filename"] for s in ex.sources] == ["Old budget.xlsx"]
    ex = ToolExecutor("q")
    ex.run("search_documents", {"query": "anything", "file_name": "pitch.pptx"})
    assert {s["filename"] for s in ex.sources} == {"Pitch.pptx"}


def test_unknown_file_is_reported_and_the_search_still_runs(fake):
    fake()
    text = ToolExecutor("q").run("search_documents", {"query": "Ottawa", "file_name": "nope.pdf"})
    assert text.startswith("File 'nope.pdf' was not found, so the search was not narrowed to it.\n\n[1] ")


def test_sidebar_file_cannot_be_overridden(fake):
    fake()
    ex = ToolExecutor("q", selected_file="Pitch.pptx")
    ex.run("search_documents", {"query": "budget", "file_name": "Budget.xlsx"})
    assert {s["filename"] for s in ex.sources} == {"Pitch.pptx"}
    ex.run("read_file", {"file_name": "Budget.xlsx"})
    assert {s["filename"] for s in ex.sources} == {"Pitch.pptx"} and ex.queries[-1] == "[read] Pitch.pptx"


def test_kind_is_passed_through_and_no_results_message(fake):
    fake()
    ex = ToolExecutor("q")
    ex.run("search_documents", {"query": "Ottawa", "kind": "documents"})
    assert all(not s["filename"].endswith(".xlsx") for s in ex.sources)
    empty = ToolExecutor("q", selected_file="Pitch.pptx").run("search_documents", {"query": "x", "kind": "spreadsheets"})
    assert empty == "No matching passages. Try different wording, or remove the folder or file limit."


def test_find_files(fake):
    fake()
    ex = ToolExecutor("q")
    found = ex.run("find_files", {"words": "pitch deck"})
    assert f"- {FPM}/Pitchdecks" in found and f"- {FPM}/Pitchdecks/Pitch.pptx" in found
    assert ex.queries == ["[file names] pitch deck"] and ex.sources == []
    assert ex.run("find_files", {"words": "zebra"}) == "No folder or file name matches those words."
    scoped = ToolExecutor("q", folder_path=f"{FPM}/Finance").run("find_files", {"words": "budget"})
    assert "Old budget.xlsx" not in scoped


def test_read_file_in_document_order(fake):
    fake()
    ex = ToolExecutor("q")
    text = ex.run("read_file", {"file_name": "pitch.pptx"})
    assert text.index("title slide") < text.index("Fuse partners") and ex.queries == ["[read] Pitch.pptx"]
    assert ex.run("read_file", {"file_name": "missing.docx"}) == "No file named 'missing.docx' was found. Use find_files to check the name."


def test_read_file_shows_only_the_first_parts_of_a_long_file(fake):
    fake(points=[point(f"part {i}", "long.pdf", FPM, i) for i in range(45)])
    ex = ToolExecutor("q")
    text = ex.run("read_file", {"file_name": "long.pdf"})
    assert len(ex.sources) == settings.AGENT_READ_FILE_PARTS
    assert text.endswith("(Only the first 30 parts of this file are shown. Use search_documents with file_name to look for something specific in the rest.)")


def test_unknown_tool():
    assert ToolExecutor("q").run("delete_everything", {}) == "Unknown tool: delete_everything"
