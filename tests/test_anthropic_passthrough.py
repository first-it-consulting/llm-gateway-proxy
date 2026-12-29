"""Pass-through to Anthropic-format upstreams, and what happens to credentials.

No external network: a recording transport stands in for the upstreams, except
in the disconnect tests, which use real sockets on loopback.
"""

import asyncio
import json
import os
import socket

# src.core.config reads the environment at import time.
os.environ.setdefault("OPENAI_API_KEY", "test-default-key")
os.environ.setdefault("OPENAI_BASE_URL", "https://corp-gateway.invalid/v1")
os.environ.setdefault("UPSTREAM_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
os.environ.pop("PROXY_API_KEY", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api import endpoints  # noqa: E402
from src.core.anthropic_client import AnthropicClient  # noqa: E402
from src.core.config import Config  # noqa: E402
from src.core.upstreams import Route, UpstreamRouter, parse_extra_upstreams  # noqa: E402

LOGIN = "Bearer personal-login-token"
SSE = b'event: ping\ndata: {"type": "ping"}\n\nevent: message_stop\ndata: {"type": "message_stop"}\n\n'

# Odd spacing, key order, non-ASCII and unknown fields: all must survive.
RAW = (
    '{"model":"claude-opus-5-6",  "max_tokens":5,"metadata":{"user_id":"account-1"},'
    '"messages":[{"role":"assistant","content":[{"type":"thinking","thinking":"","signature":"s"}]},'
    '{"role":"user","content":"gr\u00fc\u00dfe"}],"future_field":{"b":1,"a":2}}'
).encode()


class Upstream:
    def __init__(self):
        self.requests = []
        self.respond = lambda request: httpx.Response(
            200,
            content=SSE,
            headers={"content-type": "text/event-stream", "anthropic-ratelimit-unified-status": "ok"},
        )

    def transport(self):
        def handler(request):
            self.requests.append(request)
            ready = self.respond(request)
            # Preloaded content cannot be read raw; stream it like a server.
            return httpx.Response(
                ready.status_code, headers=ready.headers, stream=httpx.ByteStream(ready.content)
            )

        return httpx.MockTransport(handler)


@pytest.fixture
def ups(monkeypatch):
    anthropic, local = Upstream(), Upstream()
    monkeypatch.setattr(
        endpoints,
        "router_upstreams",
        UpstreamRouter(
            None,
            [
                Route(
                    "anthropic",
                    "claude-",
                    AnthropicClient(
                        "anthropic",
                        "https://api.anthropic.com",
                        auth="client",
                        transport=anthropic.transport(),
                    ),
                    "anthropic",
                    False,
                ),
                Route(
                    "mlxs",
                    "mlxs/",
                    AnthropicClient(
                        "mlxs", "http://127.0.0.1:1/v1/", "local-key", transport=local.transport()
                    ),
                    "anthropic",
                ),
            ],
        ),
    )
    return {"anthropic": anthropic, "mlxs": local}


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(endpoints.router)
    return TestClient(app)


def _post(client, raw, path="/v1/messages?beta=true", **headers):
    base = {
        "content-type": "application/json",
        "authorization": LOGIN,
        "x-api-key": "stray-shell-key",
        "cookie": "session=1",
        "anthropic-beta": "oauth-2025-04-20,context-management-2025-06-27",
        "anthropic-version": "2023-06-01",
        "x-future-header": "kept",
    }
    merged = {k: v for k, v in {**base, **headers}.items() if v is not None}
    return client.post(path, content=raw, headers=merged)


# ---------------------------------------------------------------------------
# claude-* with the caller's own login
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_login_route_is_relayed_unchanged(client, ups, path):
    resp = _post(client, RAW, f"{path}?beta=true")
    assert resp.status_code == 200
    assert resp.content == SSE
    assert resp.headers["anthropic-ratelimit-unified-status"] == "ok"

    (sent,) = ups["anthropic"].requests
    assert sent.content == RAW
    assert str(sent.url) == f"https://api.anthropic.com{path}?beta=true"
    assert sent.headers["host"] == "api.anthropic.com"
    assert sent.headers["authorization"] == LOGIN
    assert sent.headers["anthropic-beta"] == "oauth-2025-04-20,context-management-2025-06-27"
    assert sent.headers["x-future-header"] == "kept"
    assert "x-api-key" not in sent.headers and "cookie" not in sent.headers
    assert ups["mlxs"].requests == []


def test_login_route_without_login_is_401_and_sends_nothing(client, ups):
    resp = _post(client, RAW, authorization=None)
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"
    assert ups["anthropic"].requests == []


def test_upstream_errors_are_relayed_unchanged(client, ups):
    body = b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'
    ups["anthropic"].respond = lambda r: httpx.Response(
        429, content=body, headers={"retry-after": "7", "x-should-retry": "true"}
    )
    resp = _post(client, RAW)
    assert (resp.status_code, resp.content) == (429, body)
    assert (resp.headers["retry-after"], resp.headers["x-should-retry"]) == ("7", "true")


def test_redirects_are_not_followed_with_the_login(client, ups):
    ups["anthropic"].respond = lambda r: httpx.Response(
        307, headers={"location": "https://elsewhere.invalid/"}
    )
    resp = client.post(
        "/v1/messages",
        content=RAW,
        headers={"content-type": "application/json", "authorization": LOGIN},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert len(ups["anthropic"].requests) == 1


# ---------------------------------------------------------------------------
# Upstreams with their own key
# ---------------------------------------------------------------------------


def test_key_route_never_sees_the_login_or_account(client, ups):
    raw = RAW.replace(b"claude-opus-5-6", b"mlxs/org/model")
    assert _post(client, raw).status_code == 200

    (sent,) = ups["mlxs"].requests
    assert str(sent.url) == "http://127.0.0.1:1/v1/messages?beta=true"
    assert sent.headers["authorization"] == "Bearer local-key"
    assert sent.headers["anthropic-beta"] == "context-management-2025-06-27"
    everything = repr(sent.headers.raw).encode() + sent.content
    for secret in (b"personal-login-token", b"stray-shell-key", b"session=1", b"account-1", b"oauth-"):
        assert secret not in everything

    expected = {**json.loads(raw), "model": "org/model"}
    del expected["metadata"]
    assert json.loads(sent.content) == expected
    assert ups["anthropic"].requests == []


def test_key_route_keeps_other_metadata(client, ups):
    raw = b'{"model":"mlxs/m","metadata":{"user_id":"u","team":"t"},"messages":[]}'
    _post(client, raw)
    assert json.loads(ups["mlxs"].requests[0].content)["metadata"] == {"team": "t"}


def test_unreachable_upstream_is_a_502(client, ups):
    def refuse(request):
        raise httpx.ConnectError("secret detail")

    ups["mlxs"].respond = refuse
    resp = _post(client, b'{"model":"mlxs/m","messages":[]}')
    assert resp.status_code == 502
    assert "mlxs" in resp.json()["error"]["message"] and "secret" not in resp.text
    assert _post(client, RAW).status_code == 200  # the other upstream still works


def test_nothing_sensitive_is_logged(client, ups, caplog):
    caplog.set_level("DEBUG")
    _post(client, RAW)
    _post(client, RAW.replace(b"claude-opus-5-6", b"mlxs/m"))
    for secret in ("personal-login-token", "stray-shell-key", "local-key", "account-1"):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# Routing without a default, and the operational endpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["gpt-4o", "mlxs/", "Claude-opus"])
def test_unmatched_model_is_400_and_goes_nowhere(client, ups, model):
    raw = json.dumps({"model": model, "messages": []}).encode()
    assert _post(client, raw).status_code == 400
    assert ups["anthropic"].requests == [] and ups["mlxs"].requests == []


@pytest.mark.parametrize(
    "raw,content_type", [(b"{nope", "application/json"), (RAW, "text/plain"), (b"[]", "application/json")]
)
def test_unusable_bodies_are_422(client, ups, raw, content_type):
    assert _post(client, raw, **{"content-type": content_type}).status_code == 422
    assert ups["anthropic"].requests == []


def test_proxy_api_key_also_guards_passthrough(client, ups, monkeypatch):
    monkeypatch.setattr(endpoints.config, "proxy_api_key", "shared")
    raw = b'{"model":"mlxs/m","messages":[]}'
    assert _post(client, raw).status_code == 401
    assert ups["mlxs"].requests == []
    assert _post(client, raw, **{"x-api-key": "shared"}).status_code == 200


def test_api_docs_still_describe_the_messages_request(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/messages", "/v1/messages", "/v1/messages/count_tokens"):
        assert "requestBody" in paths[path]["post"]


def test_chat_completions_rejects_anthropic_upstreams(client, ups):
    resp = client.post("/v1/chat/completions", json={"model": "mlxs/m", "messages": []})
    assert resp.status_code == 400
    assert ups["mlxs"].requests == []


def test_models_lists_only_key_upstreams(client, ups):
    ups["mlxs"].respond = lambda r: httpx.Response(
        200, json={"data": [{"id": "org/m", "capabilities": ["chat"], "context_length": 9}]}
    )
    resp = client.get("/v1/models")
    assert resp.json()["data"] == [
        {"id": "mlxs/org/m", "capabilities": ["chat"], "context_length": 9}
    ]
    assert ups["mlxs"].requests[0].headers["authorization"] == "Bearer local-key"
    assert ups["anthropic"].requests == []

    status = client.get("/test-connection").json()
    assert status["model_count"] == 1
    assert status["upstreams"]["anthropic"]["status"] == "skipped"


# ---------------------------------------------------------------------------
# Client disconnects
# ---------------------------------------------------------------------------



@pytest.mark.parametrize("upstream_behaviour", ["silent", "one_chunk_then_silent", "streaming"])
def test_client_disconnect_closes_the_upstream_connection(upstream_behaviour):
    """Real server and sockets on loopback: cancellation differs with fakes.

    An upstream connection left open keeps a local model generating.
    """
    asyncio.run(asyncio.wait_for(_disconnect_scenario(upstream_behaviour), 15))


async def _disconnect_scenario(behaviour):
    request_seen, upstream_closed = asyncio.Event(), asyncio.Event()

    async def upstream(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":")[1])
            for line in head.lower().split(b"\r\n")
            if line.startswith(b"content-length:")
        )
        await reader.readexactly(length)
        request_seen.set()
        try:
            if behaviour != "silent":
                writer.write(b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n5\r\nfirst\r\n")
                await writer.drain()
            while behaviour == "streaming" and not reader.at_eof():
                writer.write(b"4\r\nmore\r\n")
                await writer.drain()
                await asyncio.sleep(0.01)
            await reader.read()  # returns once the proxy hangs up
        except ConnectionError:
            pass
        upstream_closed.set()
        writer.close()

    fake = await asyncio.start_server(upstream, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{fake.sockets[0].getsockname()[1]}"
    anthropic = AnthropicClient("mlxs", url)

    app = FastAPI()

    @app.post("/v1/messages")
    async def messages(request: Request):
        raw = await request.body()
        return await anthropic.forward(request, "/v1/messages", raw, json.loads(raw), "m")

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()  # before connecting: the server task has not run yet
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        reader, writer = await asyncio.open_connection(*listener.getsockname())
        body = b'{"model": "m"}'
        writer.write(
            b"POST /v1/messages HTTP/1.1\r\nhost: x\r\ncontent-length: %d\r\n\r\n%s"
            % (len(body), body)
        )
        await asyncio.wait_for(request_seen.wait(), 5)
        if behaviour != "silent":
            await reader.readuntil(b"first")
        assert not upstream_closed.is_set()
        writer.close()
        await asyncio.wait_for(upstream_closed.wait(), 3)
    finally:
        server.should_exit = True
        await serving
        fake.close()


# ---------------------------------------------------------------------------
# Startup rules
# ---------------------------------------------------------------------------

LOGIN_ENV = {
    "HOST": "127.0.0.1",
    "DEFAULT_UPSTREAM": "none",
    "UPSTREAM_ANTHROPIC_BASE_URL": "https://api.anthropic.com",
    "UPSTREAM_ANTHROPIC_TYPE": "anthropic",
    "UPSTREAM_ANTHROPIC_AUTH": "client",
    "UPSTREAM_ANTHROPIC_PREFIX": "claude-",
    "UPSTREAM_ANTHROPIC_STRIP_PREFIX": "false",
}


@pytest.fixture
def config_with(monkeypatch):
    def build(env):
        for key in list(os.environ):
            if key.startswith(("UPSTREAM_", "OPENAI_")) or key in ("HOST", "BIND_ADDRESS", "PROXY_API_KEY"):
                monkeypatch.delenv(key)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return Config()

    return build


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_login_config_starts_without_openai_key(config_with, host):
    config = config_with({**LOGIN_ENV, "HOST": host})
    assert not config.has_default_upstream
    (spec,) = config.extra_upstreams
    assert (spec.type, spec.auth, spec.strip_prefix) == ("anthropic", "client", False)


@pytest.mark.parametrize(
    "change",
    [
        {"HOST": "0.0.0.0"},
        {"HOST": "192.168.1.5"},
        {"PROXY_API_KEY": "shared"},
        {"UPSTREAM_ANTHROPIC_TYPE": "openai"},
        {"UPSTREAM_ANTHROPIC_AUTH": "typo"},
        {"UPSTREAM_ANTHROPIC_STRIP_PREFIX": "maybe"},
        {"UPSTREAM_ANTHROPIC_API_KEY": "unused"},
        {"DEFAULT_UPSTREAM": "anthropic"},
        {"UPSTREAM_ANTHROPIC_BASE_URL": "http://api.anthropic.com"},
        {"UPSTREAM_ANTHROPIC_BASE_URL": "https://api.anthropic.com.evil.example"},
        {"UPSTREAM_ANTHROPIC_BASE_URL": "https://api.anthropic.com@evil.example"},
        {"UPSTREAM_ANTHROPIC_BASE_URL": "https://api.anthropic.com:8443"},
        {"UPSTREAM_ANTHROPIC_BASE_URL": "https://litellm.example"},
    ],
    ids=lambda c: "-".join(f"{k}={v}" for k, v in c.items()),
)
def test_unsafe_login_config_is_refused(config_with, change):
    with pytest.raises(ValueError):
        config_with({**LOGIN_ENV, **change})


@pytest.mark.parametrize(
    "in_container,bind_address,allowed",
    [
        (True, "127.0.0.1", True),
        (True, "0.0.0.0", False),
        (True, "192.168.1.5", False),
        (True, None, False),
        (False, "127.0.0.1", False),  # nothing enforces it outside a container
    ],
)
def test_login_config_in_a_container(config_with, monkeypatch, in_container, bind_address, allowed):
    monkeypatch.setattr("src.core.config._in_container", lambda: in_container)
    env = {**LOGIN_ENV, "HOST": "0.0.0.0"}
    if bind_address:
        env["BIND_ADDRESS"] = bind_address
    if allowed:
        config_with(env)
    else:
        with pytest.raises(ValueError):
            config_with(env)


def test_login_config_requires_host_to_be_set(config_with):
    env = {k: v for k, v in LOGIN_ENV.items() if k != "HOST"}
    with pytest.raises(ValueError):  # the default is 0.0.0.0
        config_with(env)


def test_no_default_needs_an_upstream(config_with):
    with pytest.raises(ValueError):
        config_with({"DEFAULT_UPSTREAM": "none"})


def test_existing_upstreams_keep_their_behaviour():
    (spec,) = parse_extra_upstreams({"UPSTREAM_OLLAMA_BASE_URL": "http://a"})
    assert (spec.type, spec.auth, spec.strip_prefix) == ("openai", "key", True)


def test_missing_referenced_key_names_the_setting():
    # docker compose turns an unset ${NAME} in .env into an empty value.
    with pytest.raises(ValueError, match=r"UPSTREAM_MLXS_API_KEY.*\$\{NAME\}"):
        parse_extra_upstreams(
            {"UPSTREAM_MLXS_BASE_URL": "http://a", "UPSTREAM_MLXS_API_KEY": ""}
        )
