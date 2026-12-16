"""Deployment without a local embedding service; synthetic source checks only."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / "docker/compose.embeddings-external.yaml"
COMPOSE_TAGS = ("!reset", "!override")

SPEC = importlib.util.spec_from_file_location(
    "instance_embed_mode", ROOT / "scripts" / "instance.py"
)
ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ops)


class Tagged:
    """A YAML value together with the Compose merge tag it was written with."""

    def __init__(self, tag: str, value):
        self.tag = tag
        self.value = value


def load_compose(path: Path) -> dict:
    """Parse a Compose file, keeping merge tags visible instead of rejecting them."""

    class Loader(yaml.SafeLoader):
        """SafeLoader that records Compose merge tags."""

    def tagged(loader, node):
        if isinstance(node, yaml.SequenceNode):
            return Tagged(node.tag, loader.construct_sequence(node, deep=True))
        if isinstance(node, yaml.MappingNode):
            return Tagged(node.tag, loader.construct_mapping(node, deep=True))
        return Tagged(node.tag, loader.construct_scalar(node))

    for tag in COMPOSE_TAGS:
        Loader.add_constructor(tag, tagged)
    return yaml.load(path.read_text(), Loader=Loader)


def deploy_text(*extra: str) -> str:
    """The required private deployment settings plus optional ones."""
    return "\n".join(
        (
            "INSTANCE_ID=dame-curie",
            "INSTANCE_DIR=/srv/dame-curie",
            "ENGINE_SOCKET=/run/user/1005/docker.sock",
            "APP_IMAGE=dame-curie-app:test",
            *extra,
        )
    )


def bot_container(*config_files: str) -> dict:
    """A bot container whose label names these Compose files of this checkout."""
    return {
        "Id": "bot",
        "Name": "/dame-curie-bot",
        "Config": {
            "Labels": {
                "com.docker.compose.project": "dame-curie",
                "com.docker.compose.service": "bot",
                "com.docker.compose.project.config_files": ",".join(
                    str(ROOT / path) for path in config_files
                ),
            }
        },
        "State": {"Running": False},
    }


def test_external_mode_starts_the_bot_with_the_base_file_only(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        ops.subprocess,
        "run",
        lambda command, **kwargs: recorded.append(command) or SimpleNamespace(returncode=0),
    )
    app = ops.Instance.__new__(ops.Instance)
    app.project = "dame-curie"
    app.env = {"DAME_CURIE_STAGING": "false", "DAME_CURIE_EMBED_MODE": "external"}
    app.compose("up", "-d", "bot")
    assert [value for value in recorded[0] if value.endswith(".yaml")] == [str(ROOT / "compose.yaml")]


def test_deploy_env_accepts_external_or_no_embed_mode():
    assert "DAME_CURIE_EMBED_MODE" not in ops.parse_settings(deploy_text())
    settings = ops.parse_settings(deploy_text("DAME_CURIE_EMBED_MODE=external"))
    assert settings["DAME_CURIE_EMBED_MODE"] == "external"


@pytest.mark.parametrize("mode", ["local", "shared"])
def test_deploy_env_refuses_another_embed_mode_with_the_cause(mode):
    with pytest.raises(ValueError, match="the local embedding service was removed"):
        ops.parse_settings(deploy_text(f"DAME_CURIE_EMBED_MODE={mode}"))


@pytest.mark.parametrize(
    "config_files",
    [
        ("compose.yaml",),
        ("compose.yaml", "docker/compose.staging.yaml"),
        # The label of a container that release 4434497 or an older one started.
        ("compose.yaml", "docker/compose.embeddings-external.yaml"),
        (
            "compose.yaml",
            "docker/compose.staging.yaml",
            "docker/compose.embeddings-external.yaml",
        ),
    ],
)
def test_ownership_accepts_the_current_and_the_previous_file_lists(config_files):
    item = bot_container(*config_files)
    assert ops.select_owned([item], "dame-curie", "dame-curie") == [item]


def test_ownership_refuses_the_overlay_without_the_base_file():
    with pytest.raises(ValueError, match="another checkout"):
        ops.select_owned(
            [bot_container("docker/compose.embeddings-external.yaml")], "dame-curie", "dame-curie"
        )


def test_the_previous_release_keeps_its_overlay_for_a_rollback():
    """rollback.sh restores the old compose.yaml and instance.py, but not this file."""
    services = load_compose(OVERLAY)["services"]
    assert services["bot"]["depends_on"].tag == "!reset"
    assert services["bot"]["environment"]["DAME_CURIE_EMBED_MODE"] == "external"
    assert services["bot"]["environment"]["DAME_CURIE_EMBED_BASE_URL"].tag == "!reset"
    for name in ("ollama", "ollama-pull"):
        assert services[name]["profiles"].tag == "!override"
        assert services[name]["profiles"].value == ["local-embeddings"]
