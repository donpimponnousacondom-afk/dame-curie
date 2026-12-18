"""Hybrid knowledge graph: site routes + 1-hop facts next to vector RAG."""

from pathlib import Path

from knowledge_graph import (
    extract_python_routes,
)
from rag_memory import RAGMemoryManager


FLASK_APP = """
from flask import Flask
app = Flask(__name__)

@app.route("/api/health")
def health():
    return "ok"

@app.route("/api/items/<id>", methods=["GET", "POST"])
def items(id):
    return id

@app.post("/api/submit")
def submit():
    return "ok"
"""

FASTAPI_APP = """
from fastapi import FastAPI
app = FastAPI()

@app.get("/api/score")
def score():
    return {}

@app.websocket("/ws")
def ws():
    pass
"""

PAGE = """
<!doctype html>
<script>
fetch('/api/score')
axios.get('/api/items')
const other = '/bot/demo/api/telemetry'
</script>
"""


def test_extracts_flask_and_fastapi_routes():
    flask = extract_python_routes(FLASK_APP)
    assert ("GET", "/api/health") in flask
    assert ("GET", "/api/items/<id>") in flask
    assert ("POST", "/api/items/<id>") in flask
    assert ("POST", "/api/submit") in flask
    fastapi = extract_python_routes(FASTAPI_APP)
    assert ("GET", "/api/score") in fastapi
    assert ("WS", "/ws") in fastapi


def test_broken_python_is_empty_not_an_exception():
    assert extract_python_routes("def oops(") == []


def test_site_index_is_queryable_without_embeddings(tmp_path):
    mgr = RAGMemoryManager(str(tmp_path))
    site_dir = tmp_path / "public" / "bot" / "demo"
    code_dir = tmp_path / "site_servers" / "demo"
    site_dir.mkdir(parents=True)
    code_dir.mkdir(parents=True)
    (site_dir / "index.html").write_text(PAGE, encoding="utf-8")
    (code_dir / "app.py").write_text(FASTAPI_APP, encoding="utf-8")
    note = mgr.graph.index_site(
        slug="demo",
        title="Demo",
        owner_id="111",
        owner_name="Z3ki",
        url="https://example/bot/demo/",
        site_dir=site_dir,
        code_dir=code_dir,
    )
    assert "GET /api/score" in note
    assert "frontend calls" in note
    block = mgr.graph.prompt_block(query="fix demo telemetry", user_id="111")
    assert "Z3ki" in block
    assert "OWNS" in block
    assert "EXPOSES" in block or "CALLS" in block
    assert "[site index]" in block and "[site or chat]" in block
    assert "verified links" not in block
    mgr.graph.drop_site("demo")
    assert mgr.graph.summarize_site("demo") == ""


def test_chat_triples_link_a_person_to_a_project(tmp_path):
    mgr = RAGMemoryManager(str(tmp_path))
    n = mgr.graph.ingest_triples(
        [
            {"s": "Z3ki", "rel": "OWNS", "o": "LeakBot"},
            {"s": "LeakBot", "rel": "USES", "o": "hybra.onyx"},
            {"s": "nope", "rel": "EATS", "o": "pizza"},
        ],
        speaker_id="111",
        speaker_name="Z3ki",
    )
    assert n == 2
    block = mgr.graph.prompt_block(query="LeakBot config", user_id="111")
    assert "OWNS" in block
    assert "USES" in block
    assert "EATS" not in block
    assert "[chat extraction]" in block and "verified links" not in block
    assert "Prefer later corrections" in block


def test_prompt_block_respects_budget(tmp_path):
    mgr = RAGMemoryManager(str(tmp_path))
    mgr.graph.ingest_triples(
        [{"s": "Z3ki", "rel": "OWNS", "o": "Thing"}],
        speaker_id="1",
        speaker_name="Z3ki",
    )
    assert mgr.graph.prompt_block(query="Thing", user_id="1", budget=20) == ""
    assert "OWNS" in mgr.graph.prompt_block(query="Thing", user_id="1", budget=400)


def test_refresh_site_noops_without_memory():
    from types import SimpleNamespace

    from knowledge_graph import refresh_site

    bot = SimpleNamespace(_sites={}, config=SimpleNamespace())
    assert refresh_site(bot, "demo") == ""


def test_exact_name_anchor_does_not_scan_each_node_for_every_word(tmp_path: Path) -> None:
    """Check indexed name lookups and preserve insertion order when two labels match."""
    manager = RAGMemoryManager(str(tmp_path))
    db = manager._db
    with db:
        db.execute("BEGIN")
        db.executemany(
            "INSERT INTO graph_nodes(id,kind,name,updated_at) VALUES (?, 'thing',?,1)",
            ((f"thing:{i}", f"Unused name {i}") for i in range(3000)),
        )
    manager.graph.upsert_node("thing:first", "thing", "Marigold")
    manager.graph.upsert_node("site:marigold", "site", "Other title")
    steps = []
    db.set_progress_handler(lambda: steps.append(1), 1000)
    try:
        words = " ".join(f"unlisted{i}" for i in range(75))
        hits = manager.graph.find_anchors(words + " MARIGOLD", "42")
    finally:
        db.set_progress_handler(None, 0)
        db.close()
    assert hits == ["user:42", "thing:first"]
    # Eight substring scans remain. The exact lookups must not scan once per token.
    assert len(steps) < 200
