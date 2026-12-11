"""Fail-closed readiness gate for the configured embedding backend.

Compose runs this before the bot is exec'd so an unusable embedding backend is
not mistaken for working RAG. It resolves the same effective configuration as
config.py -- the selected dotenv file loaded over the process environment --
without importing the application, and it never prints credentials, the
resolved endpoint or response contents.

The effective endpoint, model, dimension and auth resolve the way config.py
resolves them for the bot -- dotenv file over process environment. Endpoint and
model require explicit configuration. Local and external deployments resolve
identically and send no unconfigured optional inference fields.

The endpoint-form and response-shape rules deliberately mirror
rag_memory._embed_endpoint and its Ollama/OpenAI response parsing. They are
duplicated because this gate must stay importable with the stdlib plus dotenv,
and it must not import the application's dependencies.
"""

import json
import math
import os
import sys
from http.client import HTTPException
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dotenv import dotenv_values

DEFAULT_DIMENSION = 1024
MIN_DIMENSION = 8
MAX_DIMENSION = 16384
DISABLED = {"0", "false", "no", "off"}
BASE_URL_KEYS = ("DAME_CURIE_EMBED_BASE_URL", "EMBED_BASE_URL")
MODEL_KEYS = ("DAME_CURIE_EMBED_MODEL", "EMBED_MODEL")
API_KEY_KEYS = ("DAME_CURIE_EMBED_API_KEY", "EMBED_API_KEY")
REQUEST_DIMENSIONS_KEY = "DAME_CURIE_EMBED_REQUEST_DIMENSIONS"


class ConfigurationError(ValueError):
    """A bot.env value is wrong. The message names it and holds no credential."""


class ResponseError(ValueError):
    """The endpoint answered with an unusable vector. The message holds no credential or content."""


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: object, code: int, msg: str, headers: object, newurl: str,
    ) -> None:
        """Keep a readiness response from selecting another endpoint or method."""
        return


def effective_environment(path: str) -> dict[str, str]:
    """Merge the deployment's dotenv file over the process environment.

    config.py loads that file with override=True, so a key declared in the file
    wins even when the container environment defines the same key. Mirroring
    python-dotenv there: a bare ``KEY`` line carries no value and leaves the
    inherited value alone, while an explicitly blank ``KEY=`` wins as a blank.
    A missing file contributes nothing.
    """
    merged = dict(os.environ)
    for name, value in dotenv_values(path).items():
        if value is not None:
            merged[name] = value
    return merged


def first_setting(
    environment: dict[str, str], names: tuple[str, ...], default: str = ""
) -> str:
    """Preserve explicit blanks while resolving embedding aliases in order."""
    for name in names:
        if name in environment:
            return environment[name]
    return default


def rag_enabled(environment: dict[str, str]) -> bool:
    """Resolve ENABLE_RAG the way config._feature_env does.

    Only an explicit false-ish value disables RAG; unset, blank and unrecognized
    values keep the feature enabled, matching its default-on tri-state.
    """
    return environment.get("ENABLE_RAG", "").strip().lower() not in DISABLED


def embedding_dimension(environment: dict[str, str]) -> int:
    """Resolve EMBED_DIM the way config._int_env does: fall back, then clamp."""
    try:
        value = int(environment.get("DAME_CURIE_EMBED_DIM", str(DEFAULT_DIMENSION)))
    except (TypeError, ValueError):
        value = DEFAULT_DIMENSION
    return max(MIN_DIMENSION, min(MAX_DIMENSION, value))


def request_dimensions(environment: dict[str, str], dimension: int) -> int | None:
    """Resolve the optional "dimensions" request field the way config.py does.

    Blank or absent: the request has no such field. Any other value must be the
    same whole number as the configured dimension, or the gate stops.
    """
    raw = environment.get(REQUEST_DIMENSIONS_KEY, "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit()) or int(raw) != dimension:
        raise ConfigurationError(
            f"{REQUEST_DIMENSIONS_KEY}={raw!r} must be blank or the same whole number as "
            f"DAME_CURIE_EMBED_DIM ({dimension})"
        )
    return int(raw)


def embedding_endpoint(base_url: str) -> str:
    """Resolve a base URL to its request URL, as rag_memory._embed_endpoint does.

    A full endpoint is used as-is, an OpenAI-style ``/v1`` base becomes
    ``/v1/embeddings``, and anything else is treated as an Ollama host. No
    vendor or model is inferred from the URL.
    """
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/")
    if not base_url:
        return ""
    if not path.endswith(("/api/embed", "/embeddings")):
        path += "/embeddings" if path.endswith("/v1") or "/v1/" in path else "/api/embed"
    return urlunsplit(parts._replace(path=path))


def extract_vectors(payload: object) -> list:
    """Pull vectors out of an Ollama or OpenAI-compatible embeddings response.

    Ollama answers ``{"embeddings": [[...]]}`` (or ``{"embedding": [...]}``),
    OpenAI-compatible services answer ``{"data": [{"embedding": [...]}]}``.
    Batch index ordering is not checked because the probe sends one input.
    """
    if not isinstance(payload, dict):
        return []
    vectors = payload.get("embeddings")
    if isinstance(vectors, list) and vectors:
        return vectors
    single = payload.get("embedding")
    if isinstance(single, list) and single:
        return [single]
    items = payload.get("data")
    if (
        isinstance(items, list)
        and items
        and all(
            isinstance(item, dict) and isinstance(item.get("embedding"), list)
            for item in items
        )
    ):
        return [item["embedding"] for item in items]
    return []


def check_embeddings(
    base_url: str,
    model: str,
    dimension: int,
    api_key: str = "",
    dimensions_field: int | None = None,
) -> None:
    """Require one finite, nonzero numeric vector of exactly ``dimension`` length."""
    url = embedding_endpoint(base_url)
    payload: dict[str, object] = {"model": model, "input": "readiness"}
    if dimensions_field is not None:
        payload["dimensions"] = dimensions_field
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(url, data=json.dumps(payload).encode(), headers=headers)
    with build_opener(NoRedirectHandler()).open(request, timeout=180) as response:
        vectors = extract_vectors(json.load(response))
    if len(vectors) != 1:
        raise ResponseError(f"readiness requires exactly one {dimension}-dimensional vector")
    vector = vectors[0]
    if (
        not isinstance(vector, list)
        or len(vector) != dimension
        or not all(
            type(value) in (int, float) and math.isfinite(value) for value in vector
        )
        or not any(vector)
    ):
        raise ResponseError(
            f"readiness requires one finite nonzero {dimension}-dimensional vector"
        )


def main() -> None:
    """Probe the endpoint this deployment actually uses, or skip when RAG is off."""
    environment = effective_environment(
        os.getenv("DAME_CURIE_ENV_FILE", "/config/bot.env")
    )
    if not rag_enabled(environment):
        return
    model = first_setting(environment, MODEL_KEYS)
    dimension = embedding_dimension(environment)
    dimensions_field = request_dimensions(environment, dimension)
    api_key = first_setting(environment, API_KEY_KEYS)
    base_url = first_setting(environment, BASE_URL_KEYS)
    if not base_url or not model:
        raise ConfigurationError("an explicit non-blank endpoint and model are required")
    check_embeddings(base_url, model, dimension, api_key, dimensions_field)


def cli() -> None:
    """Run the gate for Compose and report expected failures without echoing them.

    This gate's own errors hold no credential, so their text reaches stderr.
    Other errors can carry the endpoint URL or a credential in their message,
    so only the exception type -- plus the HTTP status when the endpoint
    answered -- reaches stderr, and the original exception is
    detached so its message cannot surface as traceback context either.
    Unexpected exceptions keep their traceback, and nothing is swallowed: the
    non-zero exit is what stops the Compose entrypoint from exec'ing the bot.
    """
    try:
        main()
    except (ConfigurationError, ResponseError) as error:
        print(f"embedding readiness failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, HTTPException) as error:
        # HTTPError/URLError, HTTP protocol errors, timeouts and JSON decoding.
        status = getattr(error, "code", None)
        detail = f" (HTTP {status})" if isinstance(status, int) else ""
        reason = f"embedding readiness failed: {type(error).__name__}{detail}"
        print(reason, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    cli()
