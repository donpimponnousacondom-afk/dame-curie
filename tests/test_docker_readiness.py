import json
from pathlib import Path
import runpy
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from unittest.mock import Mock

import pytest
import subprocess
import yaml
import sys
import os


ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "docker/check_embeddings.py"
EMBEDDING_SETTINGS = (
    "ENABLE_RAG",
    "DAME_CURIE_EMBED_MODE",
    "DAME_CURIE_EMBED_BASE_URL",
    "EMBED_BASE_URL",
    "DAME_CURIE_EMBED_MODEL",
    "EMBED_MODEL",
    "DAME_CURIE_EMBED_DIM",
    "DAME_CURIE_EMBED_REQUEST_DIMENSIONS",
    "DAME_CURIE_EMBED_API_KEY",
    "EMBED_API_KEY",
)


@pytest.fixture
def embeddings_server():
    state = {
        "vectors": [[0.25] * 1024],
        "status": 200,
        "requests": [],
        "headers": [],
        "shape": "ollama",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["requests"].append(
                (
                    self.path,
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            state["headers"].append(dict(self.headers))
            self.send_response(state["status"])
            if 300 <= state["status"] < 400:
                self.send_header("Location", "/unconfigured-target")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = (
                {
                    "data": [
                        {"embedding": vector, "index": index}
                        for index, vector in enumerate(state["vectors"])
                    ]
                }
                if state["shape"] == "openai"
                else {"embeddings": state["vectors"]}
            )
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", state
        finally:
            server.shutdown()
            thread.join()


def isolate_readiness(monkeypatch, tmp_path, settings):
    """Point the gate at a synthetic dotenv file with no ambient embedding settings."""
    for name in EMBEDDING_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EMBED_MODEL", "qwen3-embedding:0.6b")
    env_file = tmp_path / "bot.env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
    monkeypatch.setenv("DAME_CURIE_ENV_FILE", str(env_file))


def run_readiness():
    """Execute the gate the way the Compose entrypoint does."""
    runpy.run_path(str(CHECKER), run_name="__main__")


def test_readiness_omits_ollama_fields_on_a_v1_endpoint(embeddings_server):
    url, state = embeddings_server
    state["shape"] = "openai"
    runpy.run_path(str(CHECKER))["check_embeddings"](
        f"{url}/v1", "shared-model", 1024
    )
    assert state["requests"] == [
        ("/v1/embeddings", {"model": "shared-model", "input": "readiness"})
    ]


def test_readiness_requires_the_configured_dimension(embeddings_server):
    url, state = embeddings_server
    state["vectors"] = [[0.5] * 768]
    check_embeddings = runpy.run_path(str(CHECKER))["check_embeddings"]
    check_embeddings(url, "shared-model", 768)
    with pytest.raises(ValueError, match="1024-dimensional"):
        check_embeddings(url, "shared-model", 1024)


@pytest.mark.parametrize(
    "vectors",
    [
        [],
        [[1] * 768],
        [[1] * 1024] * 2,
        [[float("nan")] * 1024],
        [[0] * 1024],
        [[True] * 1024],
        [[0.25] * 1023 + [True]],
        [["0.25"] * 1024],
    ],
)
def test_readiness_rejects_unusable_embeddings(embeddings_server, vectors):
    url, state = embeddings_server
    state["vectors"] = vectors
    with pytest.raises(ValueError, match="1024-dimensional"):
        runpy.run_path(str(CHECKER))["check_embeddings"](
            url, "qwen3-embedding:0.6b", 1024
        )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 500])
def test_readiness_fails_closed_on_endpoint_error(embeddings_server, status):
    url, state = embeddings_server
    state["status"] = status
    with pytest.raises(HTTPError) as error:
        runpy.run_path(str(CHECKER))["check_embeddings"](
            url, "qwen3-embedding:0.6b", 1024
        )
    assert error.value.code == status
    assert state["requests"] == [
        ("/api/embed", {"model": "qwen3-embedding:0.6b", "input": "readiness"}),
    ]


@pytest.mark.parametrize("setting", ["false", "0", "no", "OFF", '"false" # disabled'])
def test_readiness_main_skips_http_for_explicit_disabled_rag(
    tmp_path, monkeypatch, setting
):
    isolate_readiness(monkeypatch, tmp_path, {"ENABLE_RAG": setting})
    monkeypatch.setenv("ENABLE_RAG", "true")
    transport = Mock(side_effect=AssertionError("disabled readiness attempted HTTP"))
    monkeypatch.setattr("urllib.request.OpenerDirector.open", transport)
    run_readiness()
    transport.assert_not_called()


@pytest.mark.parametrize("mode", ["local", "external"])
@pytest.mark.parametrize("setting", ["DAME_CURIE_EMBED_BASE_URL", "DAME_CURIE_EMBED_MODEL"])
@pytest.mark.parametrize("value", [None, ""])
def test_readiness_main_requires_an_explicit_external_endpoint(
    tmp_path, monkeypatch, capsys, mode, setting, value
):
    settings = {"ENABLE_RAG": "true", "DAME_CURIE_EMBED_BASE_URL": "http://configured.invalid", "DAME_CURIE_EMBED_MODEL": "configured-model"}
    if value is None:
        del settings[setting]
    else:
        settings[setting] = value
    isolate_readiness(monkeypatch, tmp_path, settings)
    monkeypatch.setenv("DAME_CURIE_EMBED_MODE", mode)
    monkeypatch.delenv("EMBED_MODEL", raising=False)
    if value == "":
        monkeypatch.setenv(setting.removeprefix("DAME_CURIE_"), "configured-alias")
    transport = Mock(side_effect=AssertionError("readiness used an inferred endpoint"))
    monkeypatch.setattr("urllib.request.OpenerDirector.open", transport)
    with pytest.raises(SystemExit) as exit_info:
        run_readiness()
    assert exit_info.value.code == 1
    transport.assert_not_called()
    assert capsys.readouterr().err.strip() == (
        "embedding readiness failed: an explicit non-blank endpoint and model are required"
    )


def test_readiness_cli_never_echoes_a_rejected_credential(
    tmp_path, monkeypatch, capsys
):
    """A header value urllib rejects still carries the credential in its own message."""
    isolate_readiness(monkeypatch, tmp_path, {"ENABLE_RAG": "true"})
    monkeypatch.setenv("DAME_CURIE_EMBED_MODE", "local")
    monkeypatch.setenv("DAME_CURIE_EMBED_BASE_URL", "http://127.0.0.1:1/embed")
    monkeypatch.setenv("DAME_CURIE_EMBED_API_KEY", "synthetic-secret\nX-Forged: 1")
    with pytest.raises(SystemExit) as exit_info:
        run_readiness()
    assert exit_info.value.code == 1
    stderr = capsys.readouterr().err
    assert stderr.startswith("embedding readiness failed: ")
    assert len(stderr.strip().splitlines()) == 1
    assert "synthetic-secret" not in stderr and "X-Forged" not in stderr


def test_readiness_cli_keeps_unexpected_errors_visible(tmp_path, monkeypatch):
    isolate_readiness(monkeypatch, tmp_path, {"ENABLE_RAG": "true"})
    monkeypatch.setenv("DAME_CURIE_EMBED_MODE", "local")
    monkeypatch.setenv("DAME_CURIE_EMBED_BASE_URL", "http://127.0.0.1:1/embed")
    monkeypatch.setattr(
        "urllib.request.OpenerDirector.open", Mock(side_effect=RuntimeError("unexpected"))
    )
    with pytest.raises(RuntimeError, match="unexpected"):
        run_readiness()


def test_readiness_main_sends_the_configured_dimensions_field(
    embeddings_server, tmp_path, monkeypatch
):
    url, state = embeddings_server
    state["shape"] = "openai"
    state["vectors"] = [[0.25] * 1536]
    isolate_readiness(
        monkeypatch,
        tmp_path,
        {
            "ENABLE_RAG": "true",
            "DAME_CURIE_EMBED_BASE_URL": f"{url}/v1",
            "DAME_CURIE_EMBED_MODEL": "text-embedding-3-large",
            "DAME_CURIE_EMBED_DIM": "1536",
            "DAME_CURIE_EMBED_REQUEST_DIMENSIONS": "1536",
            "DAME_CURIE_EMBED_API_KEY": "test-key",
        },
    )
    run_readiness()
    assert state["requests"] == [
        (
            "/v1/embeddings",
            {"model": "text-embedding-3-large", "input": "readiness", "dimensions": 1536},
        )
    ]


def test_readiness_cli_names_a_dimensions_field_that_differs_from_embed_dim(
    embeddings_server, tmp_path, monkeypatch, capsys
):
    url, state = embeddings_server
    isolate_readiness(
        monkeypatch,
        tmp_path,
        {
            "ENABLE_RAG": "true",
            "DAME_CURIE_EMBED_BASE_URL": url,
            "DAME_CURIE_EMBED_DIM": "1024",
            "DAME_CURIE_EMBED_REQUEST_DIMENSIONS": "1536",
        },
    )
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(CHECKER))["cli"]()
    assert stop.value.code == 1
    assert capsys.readouterr().err == (
        "embedding readiness failed: DAME_CURIE_EMBED_REQUEST_DIMENSIONS='1536' must be "
        "blank or the same whole number as DAME_CURIE_EMBED_DIM (1024)\n"
    )
    assert state["requests"] == []


def test_readiness_cli_names_a_vector_of_the_wrong_length(embeddings_server, tmp_path, monkeypatch, capsys):
    url, state = embeddings_server
    state["vectors"] = [[0.25] * 768]
    isolate_readiness(
        monkeypatch,
        tmp_path,
        {
            "ENABLE_RAG": "true",
            "DAME_CURIE_EMBED_BASE_URL": url,
            "DAME_CURIE_EMBED_MODEL": "synthetic-model",
            "DAME_CURIE_EMBED_DIM": "1536",
        },
    )
    with pytest.raises(SystemExit):
        runpy.run_path(str(CHECKER))["cli"]()
    assert capsys.readouterr().err == (
        "embedding readiness failed: readiness requires one finite nonzero 1536-dimensional vector\n"
    )


@pytest.mark.parametrize("ready", [False, True])
def test_compose_entrypoint_gates_application_exec(embeddings_server, tmp_path, ready):
    url, state = embeddings_server
    state["vectors"] = [[0.25] * (1024 if ready else 768)]
    checker = tmp_path / "check_embeddings.py"
    checker.write_text(CHECKER.read_text())
    env_file = tmp_path / "bot.env"
    env_file.write_text(f"ENABLE_RAG=true\nDAME_CURIE_EMBED_BASE_URL={url}\nDAME_CURIE_EMBED_MODEL=qwen3-embedding:0.6b\n")
    entrypoint = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["bot"][
        "entrypoint"
    ]
    entrypoint = [
        value.replace("$$", "$").replace(
            "/opt/dame-curie/check_embeddings.py", str(checker)
        )
        for value in entrypoint
    ]
    marker = tmp_path / "started"
    result = subprocess.run(
        [
            *entrypoint,
            sys.executable,
            "-c",
            "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()",
            str(marker),
        ],
        env={
            **os.environ,
            "DAME_CURIE_ENV_FILE": str(env_file),
            "ENABLE_RAG": "false",
            "DAME_CURIE_EMBED_MODE": "local",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is ready
    assert marker.exists() is ready
