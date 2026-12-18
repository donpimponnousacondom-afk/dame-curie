from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def deployment():
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


def test_bot_uses_whole_private_state():
    services = deployment()["services"]
    for name in ("bot",):
        service = services[name]
        mounts = {item["target"]: item for item in service["volumes"]}
        assert mounts["/state/data"]["source"] == "${INSTANCE_DIR}/data"
        assert mounts["/config"]["read_only"] is True
        assert "read_only" not in mounts["/config/prompts"]
        assert mounts["/smoke"]["source"] == "${INSTANCE_DIR}/smoke"
        assert mounts["/smoke"]["read_only"] is True
        assert mounts["/smoke-status"]["source"] == "${INSTANCE_DIR}/smoke-status"
        assert "read_only" not in mounts["/smoke-status"]
        # The publisher writes it on the host. The bot can only read it.
        assert mounts["/publisher-status"]["source"] == "${INSTANCE_DIR}/publisher-status"
        assert mounts["/publisher-status"]["read_only"] is True
        assert service["environment"]["DAME_CURIE_PUBLISHER_STATUS"] == "/publisher-status/status.json"
        assert all(not item["bind"]["create_host_path"] for item in mounts.values())
        assert service["environment"]["DAME_CURIE_ENV_FILE"] == "/config/bot.env"
        assert service["environment"]["DAME_CURIE_SMOKE_CONFIG"] == "/smoke/config.json"
        assert "env_file" not in service
        assert "ports" not in service
        assert "container_name" not in service
        assert "replicas" not in service.get("deploy", {})


def test_core_services_use_the_host_timezone_file_without_a_fixed_offset():
    services = deployment()["services"]
    assert set(services) == {"bot"}
    for service in services.values():
        mounts = {item["target"]: item for item in service["volumes"]}
        assert mounts["/etc/dame-curie-localtime"] == {
            "type": "bind", "source": "/etc/localtime",
            "target": "/etc/dame-curie-localtime", "read_only": True,
            "bind": {"create_host_path": False},
        }
        assert service["environment"]["TZ"] == ":/etc/dame-curie-localtime"
        assert "/etc/localtime" not in mounts
        assert all(not path.startswith("/usr/share/zoneinfo/") for path in mounts)


def test_outer_container_privilege_boundary():
    for name, service in deployment()["services"].items():
        assert service["read_only"] is (name != "bot")
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert not service.get("privileged")
        assert service.get("network_mode") != "host"
        for mount in service.get("volumes", []):
            assert mount["source"] != "/"
            assert mount["source"] != "/var/run/docker.sock"


def test_image_uses_allowlisted_source_and_locked_dependencies():
    dockerfile = (ROOT / "docker/app.Dockerfile").read_text()
    assert "python:3.14.10-slim-trixie" in dockerfile
    # The build installs Debian security fixes newer than the base image.
    assert "apt-get upgrade -y --no-install-recommends" in dockerfile
    assert "COPY . " not in dockerfile
    assert "COPY *.py" not in dockerfile
    assert "--no-deps -r /opt/dame-curie/requirements.lock" in dockerfile
    lines = (ROOT / "docker/app.Dockerfile.dockerignore").read_text().splitlines()
    assert lines[0] == "**"
    allowed = [line[1:] for line in lines if line.startswith("!")]
    assert not any("*" in path for path in allowed)
    assert not any(
        path.startswith(("data/", ".venv/", "shelldocker/")) for path in allowed
    )
    assert not any(path.endswith((".env", ".db", ".key", ".pem")) for path in allowed)
    dependencies = (ROOT / "docker/requirements.lock").read_text().splitlines()
    discord_source = (
        "discord.py-self @ https://github.com/dolfies/discord.py-self/archive/"
        "f3301d9a0a8561885c926a98524db37734b4cf67.tar.gz"
    )
    assert all(
        ("==" in line and ">" not in line) or line == discord_source
        for line in dependencies
    )
    assert discord_source in dependencies
    assert "curl_cffi==0.17.1" in dependencies
    assert not any(line.startswith("discord.py==") for line in dependencies)
    assert {
        "tokenizers==1.0.0",
        "numpy==2.5.4",
        "setuptools==84.2.1",
        "pillow==13.0.0",
        "aiohttp==3.14.5",
        "certifi==2026.10.23",
    } <= set(dependencies)
    assert "docker/shell-requirements.lock" in allowed
    assert "COPY docker/shell-requirements.lock /opt/dame-curie/shell-requirements.lock" in dockerfile
    assert (ROOT / "docker/shell-requirements.lock").read_text().splitlines() == [
        "CairoSVG==2.9.1",
        "cairocffi==1.7.1",
        "cffi==2.1.1",
        "cssselect2==0.10.1",
        "defusedxml==0.7.1",
        "dukpy==0.6.0",
        "esprima==4.0.1",
        "lupa==2.8",
        "numpy==2.5.4",
        "phply==1.2.6",
        "pillow==13.0.0",
        "ply==3.11",
        "py-mini-racer==0.6.0",
        "pycparser==3.12",
        "pypdf==6.21.4",
        "qrcode==8.2",
        "setuptools==84.2.1",
        "tinycss2==1.5.1",
        "webencodings==0.6.1",
    ]
    assert "error_reporting.py" in dockerfile.split()
    assert "error_reporting.py" in allowed
    assert "operator_commands.py" in dockerfile.split()
    assert "operator_commands.py" in allowed
    assert "context_tokens.py" in dockerfile.split()
    assert "context_tokens.py" in allowed
    assert "provider_telemetry.py" in dockerfile.split()
    assert "provider_telemetry.py" in allowed
    assert "response_observability.py" in dockerfile.split()
    assert "response_observability.py" in allowed
    assert "rag_maintenance.py" in dockerfile.split()
    assert "rag_maintenance.py" in allowed
    assert "COPY assets/tokenizers/ ./assets/tokenizers/" in dockerfile
    assert {
        "assets/tokenizers/cl100k_base.tiktoken",
        "assets/tokenizers/LICENSE",
        "assets/tokenizers/deepseek-v4.1-1214.json.gz",
        "assets/tokenizers/LICENSE.deepseek",
        "assets/tokenizers/README.md",
    } <= set(allowed)


def test_bot_template_keeps_operational_paths_consistent():
    settings = dict(
        line.split("=", 1)
        for line in (ROOT / "docker/bot.env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )
    assert settings["DATA_DIR"] == "/state/data"
    assert settings["DAME_CURIE_SITE_DIR"] == "/state/sites"
    assert settings["DAME_CURIE_PROMPTS_DIR"] == "/config/prompts"
    assert settings["DISCORD_TOKEN"] == ""
    assert settings["OPENAI_API_KEY"] == ""
    assert settings["ENABLE_RAG"] == "false"
    assert settings["DAME_CURIE_EMBED_BASE_URL"] == "https://api.openai.com/v1"
    assert settings["DAME_CURIE_EMBED_MODEL"] == "text-embedding-3-large"
    assert settings["DAME_CURIE_EMBED_DIM"] == "1536"
    assert settings["DAME_CURIE_EMBED_REQUEST_DIMENSIONS"] == "1536"
    assert settings["DAME_CURIE_EMBED_API_KEY"] == ""


def test_compose_has_no_local_embedding_service():
    config = deployment()
    bot = config["services"]["bot"]
    assert set(config["services"]) == {"bot"}
    assert config["networks"] == {"outbound": None}
    assert "volumes" not in config
    assert bot["networks"] == ["outbound"]
    assert "depends_on" not in bot
    # bot.env is the only source of the embedding endpoint.
    assert not [name for name in bot["environment"] if "EMBED" in name]
    assert bot["entrypoint"] == [
        "/bin/sh",
        "-ec",
        'python /opt/dame-curie/check_embeddings.py && exec "$$@"',
        "--",
    ]


def test_image_contains_readiness_gate_and_explicit_build_provenance():
    dockerfile = (ROOT / "docker/app.Dockerfile").read_text()
    assert (
        "COPY docker/check_embeddings.py /opt/dame-curie/check_embeddings.py" in dockerfile
    )
    assert (
        "!docker/check_embeddings.py"
        in (ROOT / "docker/app.Dockerfile.dockerignore").read_text().splitlines()
    )
    for field in ("COMMIT", "BRANCH", "DATE", "SUBJECT", "DIRTY"):
        assert f"ARG DAME_CURIE_BUILD_{field}=unknown" in dockerfile
    assert 'Path("/app/build_provenance.json").write_text(json.dumps(manifest)' in dockerfile
    assert "Full build commit required" in dockerfile
    assert "ENV DAME_CURIE_BUILD_" not in dockerfile
    assert "org.opencontainers.image.revision=${DAME_CURIE_BUILD_COMMIT}" in dockerfile
    assert ".git" not in (ROOT / "docker/app.Dockerfile.dockerignore").read_text()


def test_builder_pins_archive_and_manifest_to_same_commit():
    script = (ROOT / "scripts/build_for_human.sh").read_text()
    assert 'git archive "$rev"' in script
    assert '--build-arg DAME_CURIE_BUILD_COMMIT="$rev"' in script
    assert 'git show -s --format=%s "$rev"' in script
    assert '--build-arg DAME_CURIE_BUILD_DIRTY=false' in script
