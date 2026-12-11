"""main.py, auth.py, database.py and the project's structure."""
import ast
import base64
import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

import clients
import database
import settings
from tests.conftest import ROOT
from tests.fakes import FPM, make_clients, reply, tool_call


def basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


SAGAR, ROB, ADMIN = basic("sagar", "shared"), basic("rob", "robpw"), basic("sarvin", "adm")


@pytest.fixture
def api(fake, tmp_path, monkeypatch):
    """A running app with stand-in clients and its own empty database."""
    clients.override(*make_clients())          # in place before main.py asks for the clients
    import main
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "conversations.db"))

    def start(script=None):
        installed = fake(script)
        start.client = TestClient(main.app)
        start.client.__enter__()
        return start.client, installed[0], installed[1]
    yield start
    start.client.__exit__(None, None, None)


# ── Auth ──────────────────────────────────────────────────
def test_logins(api):
    c, _, _ = api()
    assert c.get("/").json() == {"status": "Fuse AI Knowledge Assistant is running"}
    assert c.get("/me").status_code == 401
    assert c.get("/me", headers=SAGAR).json() == {"username": "sagar", "is_admin": False}
    assert c.get("/me", headers=basic("SAGAR", "shared")).json()["username"] == "sagar"
    assert c.get("/me", headers=ROB).status_code == 200
    assert c.get("/me", headers=basic("rob", "shared")).status_code == 401       # personal password replaces the shared one
    assert c.get("/me", headers=basic("mallory", "shared")).status_code == 401
    assert c.get("/me", headers=ADMIN).json() == {"username": "sarvin", "is_admin": True}
    assert c.get("/me", headers=basic("sarvin", "shared")).status_code == 401
    logout = c.get("/logout")
    assert logout.status_code == 401 and logout.headers["www-authenticate"] == "Basic"


def test_admin_routes_are_admin_only(api):
    c, _, _ = api()
    for path in ("/admin", "/logs", "/logs/export", "/debug/db"):
        assert c.get(path, headers=SAGAR).status_code == 403, path
        assert c.get(path).status_code == 401, path
        assert c.get(path, headers=ADMIN).status_code == 200, path
    assert c.post("/evaluate", json={"conversation_id": 1, "expected_answer": "x"}, headers=SAGAR).status_code == 403


def test_admin_stays_locked_until_admin_password_is_set(api, monkeypatch):
    c, _, _ = api()
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", None)
    shared = basic("sarvin", "shared")
    assert c.get("/me", headers=shared).json() == {"username": "sarvin", "is_admin": False}
    locked = c.get("/logs", headers=shared)
    assert locked.status_code == 403 and "ADMIN_PASSWORD" in locked.json()["detail"]


# ── Pages, folders, files ─────────────────────────────────
def test_pages_are_served(api):
    c, _, _ = api()
    assert "<html" in c.get("/ui", headers=SAGAR).text.lower()
    assert "<html" in c.get("/admin", headers=ADMIN).text.lower()
    assert c.get("/ui").status_code == 401


def test_folders_and_files(api):
    c, _, qdrant = api()
    folders = c.get("/folders", headers=SAGAR).json()["folders"]
    assert folders == sorted(folders, key=str.lower) and f"{FPM}/Finance" in folders
    assert c.get("/folders").status_code == 401 and c.get("/files").status_code == 401
    files = c.get("/files", headers=SAGAR).json()["files"]
    assert {"filename": "Pitch.pptx", "folder_path": f"{FPM}/Pitchdecks"} in files
    scoped = c.get("/files", params={"folder_path": f"{FPM}/Finance"}, headers=SAGAR).json()["files"]
    assert scoped == [{"filename": "Budget.xlsx", "folder_path": f"{FPM}/Finance"}]
    scans = len(qdrant.calls)
    c.get("/folders", headers=SAGAR)
    assert len(qdrant.calls) == scans                       # cached
    c.get("/folders", params={"refresh": "true"}, headers=SAGAR)
    assert len(qdrant.calls) > scans


# ── Query, feedback, evaluation, logs ─────────────────────
def test_query_answers_logs_and_returns_only_the_ui_fields(api):
    c, _, _ = api([reply(calls=[tool_call("search_documents", query="Fuse partners GravOS ChargeScape")]),
                   reply("GravOS and ChargeScape [1].")])
    body = {"question": "Who are our partners?", "history": [{"role": "user", "content": "Who are our partners?"}]}
    r = c.post("/query", json=body, headers=SAGAR)
    assert r.json() == {"id": 1, "answer": "GravOS and ChargeScape [1].",
                        "sources": [{"index": 1, "filename": "Pitch.pptx", "folder_path": f"{FPM}/Pitchdecks"}]}
    row = c.get("/logs", headers=ADMIN).json()["conversations"][0]
    assert row["username"] == "sagar" and row["question"] == "Who are our partners?"
    assert row["rewritten_query"] == "Fuse partners GravOS ChargeScape" and row["model"] == "gpt-4o-mini (agent)"
    assert row["evaluation_status"] == "unreviewed" and isinstance(row["latency_ms"], int)
    assert json.loads(row["retrieved_chunks"])[0]["cited"] is True
    assert json.loads(row["source_files"])[0] == "Pitch.pptx"
    assert c.post("/query", json=body).status_code == 401
    assert c.post("/query", json={"wrong": 1}, headers=SAGAR).status_code == 422


def test_query_passes_the_sidebar_scope_through(api):
    c, _, qdrant = api([reply(calls=[tool_call("search_documents", query="partners")]), reply("ok [1]")])
    c.post("/query", json={"question": "partners?", "folder_path": f"{FPM}/Pitchdecks", "selected_file": "Pitch.pptx"}, headers=ROB)
    searched = [call for call in qdrant.calls if call["op"] == "query_points"][0]
    assert searched["filter"] == [("filename", "MatchValue", "Pitch.pptx"), ("folder_path", "MatchText", f"{FPM}/Pitchdecks")]
    row = database.fetch_all_rows()[0]
    assert row["folder_path"] == f"{FPM}/Pitchdecks" and row["selected_file"] == "Pitch.pptx"


def test_feedback_and_evaluation(api):
    c, _, _ = api([reply("You're welcome!")])
    c.post("/query", json={"question": "thanks"}, headers=SAGAR)
    assert c.post("/feedback", json={"conversation_id": 1, "feedback": "down", "comment": "wrong"}, headers=SAGAR).json() == {"ok": True, "id": 1}
    assert c.post("/feedback", json={"conversation_id": 1, "feedback": "up"}, headers=ROB).status_code == 200
    assert c.post("/feedback", json={"conversation_id": 99, "feedback": "up"}, headers=SAGAR).status_code == 404
    assert c.post("/evaluate", json={"conversation_id": 1, "expected_answer": "Hi", "evaluation_status": "correct"}, headers=ADMIN).status_code == 200
    assert c.post("/evaluate", json={"conversation_id": 1}, headers=ADMIN).status_code == 400
    assert c.post("/evaluate", json={"conversation_id": 99, "evaluation_status": "x"}, headers=ADMIN).status_code == 404
    row = database.fetch_all_rows()[0]
    assert (row["user_feedback"], row["feedback_comment"]) == ("up", "wrong")          # a missing comment keeps the old one
    assert (row["expected_answer"], row["evaluation_status"]) == ("Hi", "correct")


def test_logs_limit_and_exports(api):
    c, _, _ = api([reply("Hello!"), reply("Bye!")])
    c.post("/query", json={"question": "hi"}, headers=SAGAR)
    c.post("/query", json={"question": "bye"}, headers=ROB)
    logs = c.get("/logs", headers=ADMIN).json()
    assert logs["count"] == 2 and [r["id"] for r in logs["conversations"]] == [2, 1]
    assert c.get("/logs", params={"limit": 1}, headers=ADMIN).json()["count"] == 1
    jsonl = c.get("/logs/export", headers=ADMIN)
    assert jsonl.headers["content-type"].startswith("application/x-ndjson")
    assert jsonl.headers["content-disposition"].startswith('attachment; filename="fuse_eval_dataset_')
    first = json.loads(jsonl.text.splitlines()[0])
    assert list(first) == database.EXPORT_FIELDS and first["retrieved_chunks"] == []
    csv_export = c.get("/logs/export", params={"format": "csv"}, headers=ADMIN)
    assert csv_export.headers["content-type"].startswith("text/csv")
    assert csv_export.text.splitlines()[0] == ",".join(database.EXPORT_FIELDS)


def test_debug_db(api):
    c, _, _ = api()
    info = c.get("/debug/db", headers=ADMIN).json()
    assert info["db_path"] == settings.DB_PATH and info["db_file_exists"] and info["row_count"] == 0
    assert {col["name"] for col in info["columns"]} >= {"sources", "retrieved_chunks", "evaluation_status"}


# ── Database ──────────────────────────────────────────────
def test_an_existing_database_keeps_its_rows_and_gains_the_new_columns(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, "
                 "question TEXT NOT NULL, answer TEXT NOT NULL, folder_path TEXT, sources TEXT, timestamp TEXT NOT NULL)")
    conn.execute("INSERT INTO conversations (username, question, answer, folder_path, sources, timestamp) "
                 "VALUES ('rob', 'old question', 'old answer', '', '[]', '2026-10-01T00:00:00')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(settings, "DB_PATH", path)
    database.init_db()
    database.init_db()                                     # running it again changes nothing
    rows = database.fetch_all_rows()
    assert len(rows) == 1 and rows[0]["question"] == "old question" and rows[0]["timestamp"] == "2026-10-01T00:00:00"
    assert set(database.NEW_COLUMNS) <= set(rows[0]) and rows[0]["evaluation_status"] == "unreviewed"
    assert database.log_conversation("sagar", "new", "answer", None, None, []) == 2


def test_a_logging_failure_is_recorded_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "missing" / "nope.db"))
    monkeypatch.setattr(database, "LAST_LOG_ERROR", None)
    assert database.log_conversation("sagar", "q", "a", None, None, []) is None
    assert "OperationalError" in database.debug_info()["last_log_error"]


# ── Structure ─────────────────────────────────────────────
def test_clients_are_created_once_and_shared(monkeypatch):
    monkeypatch.setattr(clients, "_openai", None)
    monkeypatch.setattr(clients, "_qdrant", None)
    assert clients.get_openai() is clients.get_openai()
    assert clients.get_qdrant() is clients.get_qdrant()


LAYERS = {  # a module may import only from modules with a lower number
    "config": 0, "settings": 1, "clients": 2, "schemas": 2, "auth": 2, "database": 2,
    "retrieval": 3, "agents": 4, "answering": 5, "main": 6,
}


# The API's own top-level modules. Other scripts in the project folder
# (ingestion, one-off tools) are not part of the API and are not checked.
APP_MODULES = ("main.py", "settings.py", "clients.py", "auth.py", "schemas.py", "database.py", "answering.py")


def app_files():
    for name in APP_MODULES:
        yield name
    for folder in ("retrieval", "agents"):
        for name in sorted(os.listdir(os.path.join(ROOT, folder))):
            if name.endswith(".py"):
                yield os.path.join(folder, name)


def test_imports_only_point_downwards_and_clients_are_built_in_one_place():
    checked = 0
    for relative in app_files():
        source = open(os.path.join(ROOT, relative)).read()
        tree = ast.parse(source, feature_version=(3, 9))            # Render runs Python 3.9
        owner = relative.replace("\\", "/").split("/")[0].replace(".py", "")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported = [(node.module or "").split(".")[0]]
            else:
                continue
            for name in imported:
                if name in LAYERS and name != owner:
                    assert LAYERS[name] < LAYERS[owner], f"{relative} imports {name}"
                    checked += 1
        if relative != "clients.py":
            assert "OpenAI(" not in source and "QdrantClient(" not in source, relative
        if relative != "settings.py" and owner != "auth":
            assert "os.getenv" not in source, f"{relative} reads the environment directly"
    assert checked > 20


def test_main_holds_only_the_app_and_its_routes():
    import main
    routes = {(m, r.path) for r in main.app.routes for m in getattr(r, "methods", []) if r.path not in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")}
    assert routes >= {("GET", "/"), ("GET", "/logout"), ("GET", "/me"), ("GET", "/ui"), ("GET", "/admin"), ("GET", "/debug/db"),
                      ("GET", "/folders"), ("GET", "/files"), ("POST", "/query"), ("POST", "/feedback"), ("POST", "/evaluate"),
                      ("GET", "/logs"), ("GET", "/logs/export")}
    assert len({r for r in routes if r[0] in ("GET", "POST")}) == 13
    assert len(open(os.path.join(ROOT, "main.py")).read().splitlines()) < 250
