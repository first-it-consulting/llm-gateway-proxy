"""Additional upstreams, selected per request by model-name prefix.

The upstream configured via OPENAI_BASE_URL / OPENAI_API_KEY (plus mTLS and
CUSTOM_HEADER_*) remains the *default* upstream. Extra upstreams are declared
with environment variables:

    UPSTREAM_<NAME>_BASE_URL   required -- declares the upstream
    UPSTREAM_<NAME>_PREFIX     model prefix routed here (default: "<name>/")
    UPSTREAM_<NAME>_API_KEY    Bearer token (default: "not-needed")
    UPSTREAM_<NAME>_TYPE       "openai" (default, /messages is translated) or
                               "anthropic" (/messages is passed through as-is)
    UPSTREAM_<NAME>_AUTH       "key" (default) or "client": forward the caller's
                               own Authorization header. Anthropic only.
    UPSTREAM_<NAME>_STRIP_PREFIX  "false" keeps the prefix in the model name sent
                               upstream (default: "true")

A request whose model starts with an upstream's prefix goes to that upstream,
with the prefix stripped (e.g. "ollama/qwen3:8b" -> "qwen3:8b"). Everything
else goes to the default upstream unchanged, or is rejected when there is none
(DEFAULT_UPSTREAM=none). Extra upstreams get neither the
default upstream's client certificate nor its CUSTOM_HEADER_* headers, so
corporate credentials never leak to them.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

_ENV_PREFIX = "UPSTREAM_"
_BASE_URL_SUFFIX = "_BASE_URL"
DEFAULT_UPSTREAM_NAME = "default"

TYPE_OPENAI = "openai"
TYPE_ANTHROPIC = "anthropic"
AUTH_KEY = "key"
AUTH_CLIENT = "client"

# The only host a caller's own login may ever be forwarded to.
_CLIENT_AUTH_HOST = "api.anthropic.com"


@dataclass(frozen=True)
class UpstreamSpec:
    name: str
    prefix: str
    base_url: str
    api_key: str
    type: str = TYPE_OPENAI
    auth: str = AUTH_KEY
    strip_prefix: bool = True


def _choice(environ: Mapping[str, str], var: str, default: str, allowed: Tuple[str, ...]) -> str:
    value = environ.get(var, default).strip().lower()
    if value not in allowed:
        raise ValueError(f"{var} must be one of: {', '.join(allowed)}")
    return value


def _is_anthropic_api(base_url: str) -> bool:
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        return False
    return (
        url.scheme == "https"
        and url.hostname == _CLIENT_AUTH_HOST
        and port in (None, 443)
        and url.username is None
        and url.password is None
        and url.path.rstrip("/") in ("", "/v1")
        and not url.query
        and not url.fragment
    )


def parse_extra_upstreams(environ: Mapping[str, str]) -> List[UpstreamSpec]:
    """Parse UPSTREAM_<NAME>_* variables into upstream specs (sorted by name)."""
    specs = []
    for key, base_url in environ.items():
        if not (key.startswith(_ENV_PREFIX) and key.endswith(_BASE_URL_SUFFIX)):
            continue
        raw_name = key[len(_ENV_PREFIX):-len(_BASE_URL_SUFFIX)]
        if not raw_name:
            continue
        base_url = base_url.strip()
        if not base_url:
            raise ValueError(f"{key} is set but empty")

        name = raw_name.lower()
        if name == DEFAULT_UPSTREAM_NAME:
            raise ValueError(
                f"{key}: the name '{DEFAULT_UPSTREAM_NAME}' is reserved for the "
                "OPENAI_BASE_URL upstream"
            )
        prefix = environ.get(f"{_ENV_PREFIX}{raw_name}_PREFIX", f"{name}/").strip()
        if not prefix:
            raise ValueError(
                f"{_ENV_PREFIX}{raw_name}_PREFIX must not be empty or blank -- "
                "unprefixed models always go to the default upstream"
            )
        # Prefixes are matched against client requests case-sensitively, so a
        # mixed-case prefix would silently route to the default upstream (which
        # carries the corporate credentials and mTLS cert) instead of here.
        # Reject it at startup rather than mis-route later.
        if prefix.lower() != prefix:
            raise ValueError(
                f"{_ENV_PREFIX}{raw_name}_PREFIX must be lowercase -- model prefixes "
                "are matched case-sensitively against client requests"
            )
        # Unset means the upstream needs no key (e.g. Ollama). Set-but-blank is
        # almost certainly a typo, so fail at startup instead of 401ing later.
        api_key_var = f"{_ENV_PREFIX}{raw_name}_API_KEY"
        api_key = environ.get(api_key_var)
        if api_key is None:
            api_key = "not-needed"
        else:
            api_key = api_key.strip()
            if not api_key:
                raise ValueError(
                    f"{api_key_var} is set but empty -- unset it if no key is needed. If it "
                    "refers to another variable (${NAME}), that one is not set for this process"
                )

        var = f"{_ENV_PREFIX}{raw_name}"
        upstream_type = _choice(environ, f"{var}_TYPE", TYPE_OPENAI, (TYPE_OPENAI, TYPE_ANTHROPIC))
        auth = _choice(environ, f"{var}_AUTH", AUTH_KEY, (AUTH_KEY, AUTH_CLIENT))
        strip = _choice(environ, f"{var}_STRIP_PREFIX", "true", ("true", "false")) == "true"
        if auth == AUTH_CLIENT:
            # A personal login must never reach any other host, so a typo here
            # has to stop the proxy rather than leak the credential.
            if upstream_type != TYPE_ANTHROPIC or not _is_anthropic_api(base_url):
                raise ValueError(
                    f"{var}_AUTH=client requires {var}_TYPE=anthropic and "
                    f"{key}=https://{_CLIENT_AUTH_HOST}"
                )
            if environ.get(api_key_var) is not None:
                raise ValueError(f"{api_key_var} has no effect with {var}_AUTH=client -- unset it")
        specs.append(
            UpstreamSpec(
                name=name,
                prefix=prefix,
                base_url=base_url,
                api_key=api_key,
                type=upstream_type,
                auth=auth,
                strip_prefix=strip,
            )
        )

    specs.sort(key=lambda s: s.name)
    seen: Dict[str, str] = {}
    for spec in specs:
        if spec.prefix in seen:
            raise ValueError(
                f"Upstreams '{seen[spec.prefix]}' and '{spec.name}' share the prefix '{spec.prefix}'"
            )
        seen[spec.prefix] = spec.name
    return specs


@dataclass(frozen=True)
class Route:
    name: str
    prefix: str  # "" for the default upstream
    client: Any  # OpenAIClient, or AnthropicClient when type is "anthropic"
    type: str = TYPE_OPENAI
    strip_prefix: bool = True


class UnroutableModelError(ValueError):
    """No upstream serves this model: a bare prefix, or no match and no default."""


class UpstreamRouter:
    """Pick an upstream client for a requested model (longest prefix wins)."""

    def __init__(self, default_client: Any, extra_routes: Optional[List[Route]] = None):
        """default_client may be None: unmatched models are then rejected."""
        self.default = (
            Route(DEFAULT_UPSTREAM_NAME, "", default_client) if default_client is not None else None
        )
        self.extra = sorted(extra_routes or [], key=lambda r: len(r.prefix), reverse=True)

    @property
    def routes(self) -> List[Route]:
        default = [self.default] if self.default else []
        return default + sorted(self.extra, key=lambda r: r.name)

    def resolve(self, model: str) -> Tuple[Route, str]:
        """Return (route, model name to send upstream)."""
        for route in self.extra:
            if model.startswith(route.prefix):
                upstream_model = model[len(route.prefix):]
                if not upstream_model:
                    raise UnroutableModelError(
                        f"Model '{model}' names only the '{route.name}' upstream prefix, no model"
                    )
                return route, upstream_model if route.strip_prefix else model
        if self.default is None:
            prefixes = ", ".join(r.prefix for r in self.routes)
            raise UnroutableModelError(
                f"No upstream for model '{model}'. Model names must start with one of: {prefixes}"
            )
        return self.default, model
