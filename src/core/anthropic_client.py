"""Raw pass-through to upstreams that speak the Anthropic Messages API.

Requests and responses are relayed as bytes, not parsed into models: Claude
Code relies on headers, body fields and stream events that a translating proxy
would have to know about one by one.

Two kinds of credential handling, chosen per upstream:

- "client": the caller's own Authorization header is forwarded and the body is
  sent byte for byte. Config only allows this for https://api.anthropic.com.
- "key": everything identifying the caller's Anthropic account is removed and
  the upstream's configured key is used instead.

Never log headers or bodies in this module.
"""

import asyncio
import json
from typing import Any, AsyncIterator, Dict, Iterable, List, Mapping, Optional, Tuple

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from src.core.logging import logger
from src.core.upstreams import AUTH_CLIENT, AUTH_KEY

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# Recomputed for the upstream connection.
_REQUEST_ONLY = frozenset({"host", "content-length"})
# x-api-key is dropped on every route: a key exported in the caller's shell
# must not end up billed or leaked just because the client sent it along.
_ALWAYS_DROPPED = frozenset({"x-api-key", "cookie"})


def _error(status: int, error_type: str, message: str) -> JSONResponse:
    """An error in the shape Anthropic clients parse."""
    return JSONResponse(
        {"type": "error", "error": {"type": error_type, "message": message}}, status_code=status
    )


def _without_hop_by_hop(items: Iterable[Tuple[str, str]]) -> List[Tuple[str, str]]:
    items = [(k.lower(), v) for k, v in items]
    named = {token.strip().lower() for k, v in items if k == "connection" for token in v.split(",")}
    return [(k, v) for k, v in items if k not in _HOP_BY_HOP and k not in named]


class AnthropicClient:
    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str = "not-needed",
        auth: str = AUTH_KEY,
        list_timeout: float = 10,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.name = name
        self.auth = auth
        self._api_key = api_key
        self._list_timeout = list_timeout
        # Accept the base URL with or without /v1, as clients write it both ways.
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        # No read timeout: a local model may process a long prompt for minutes
        # before its first byte. A client that gives up is noticed separately.
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=10),
            limits=httpx.Limits(max_connections=None),
            follow_redirects=False,
            transport=transport,
        )

    @property
    def lists_models(self) -> bool:
        """Without a caller there is no credential to list a "client" upstream."""
        return self.auth != AUTH_CLIENT

    async def list_models(self) -> List[Dict[str, Any]]:
        response = await self._http.get(
            f"{self.base_url}/v1/models",
            params={"limit": 1000},
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "anthropic-version": "2023-06-01",
            },
            timeout=self._list_timeout,
        )
        response.raise_for_status()
        body = response.json()
        models = body.get("data") if isinstance(body, dict) else None
        if not isinstance(models, list):
            raise ValueError("unexpected model list format")
        return models

    def _headers(self, incoming: Mapping[str, str]) -> Dict[str, str]:
        dropped = _REQUEST_ONLY | _ALWAYS_DROPPED
        headers = {k: v for k, v in _without_hop_by_hop(incoming.items()) if k not in dropped}
        # httpx would otherwise advertise encodings the caller did not ask for,
        # and the response is relayed without decoding.
        headers.setdefault("accept-encoding", "identity")
        if self.auth == AUTH_CLIENT:
            return headers

        headers["authorization"] = f"Bearer {self._api_key}"
        betas = [b.strip() for b in headers.pop("anthropic-beta", "").split(",")]
        betas = [b for b in betas if b and not b.startswith("oauth-")]
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        return headers

    def _body(self, raw: bytes, parsed: Dict[str, Any], model: str) -> bytes:
        if self.auth == AUTH_CLIENT and parsed["model"] == model:
            return raw
        body = {**parsed, "model": model}
        if self.auth != AUTH_CLIENT and isinstance(body.get("metadata"), dict):
            # user_id carries the caller's Anthropic account and device ids.
            metadata = {k: v for k, v in body["metadata"].items() if k != "user_id"}
            if metadata:
                body["metadata"] = metadata
            else:
                del body["metadata"]
        return json.dumps(body, ensure_ascii=False).encode()

    async def forward(
        self, request: Request, path: str, raw: bytes, parsed: Dict[str, Any], model: str
    ) -> Response:
        """Relay one request to `path` and stream the response back unchanged."""
        if self.auth == AUTH_CLIENT and not request.headers.get("authorization"):
            return _error(
                401,
                "authentication_error",
                f"Upstream '{self.name}' needs your own login. Sign in with /login and make sure "
                "ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN are not set.",
            )

        url = httpx.URL(f"{self.base_url}{path}", query=request.url.query.encode())
        outgoing = self._http.build_request(
            "POST",
            url,
            content=self._body(raw, parsed, model),
            headers=self._headers(request.headers),
        )

        # The body has been read, so the only message left is the disconnect.
        # Watching for it stops a local model from working on an abandoned
        # prompt, including before the first response byte.
        gone = asyncio.ensure_future(_wait_for_disconnect(request))
        sending = asyncio.ensure_future(self._http.send(outgoing, stream=True))
        try:
            await asyncio.wait({sending, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not sending.done():
                await _cancel(sending)
                return Response(status_code=499)
            upstream = sending.result()
        except httpx.HTTPError as e:
            await _cancel(gone)
            logger.error("Upstream %s failed: %s", self.name, type(e).__name__)
            return _error(502, "api_error", f"Upstream '{self.name}' is not reachable.")
        except BaseException:
            await _cancel(sending)
            await _cancel(gone)
            raise

        logger.debug("Upstream %s answered %d", self.name, upstream.status_code)
        return _RelayResponse(upstream, gone)


class _RelayResponse(Response):
    """Streams raw upstream bytes until the stream ends or the client leaves.

    Not a StreamingResponse: that cancels its body iterator from an anyio
    cancel scope, over and over, which interrupts closing the upstream
    connection and leaves a local model generating for nobody.
    """

    def __init__(self, upstream: httpx.Response, gone: "asyncio.Task"):
        self.status_code = upstream.status_code
        self.background = None
        self.body = b""
        self.raw_headers = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in _without_hop_by_hop(upstream.headers.multi_items())
        ]
        self._upstream = upstream
        self._gone = gone

    async def __call__(self, scope, receive, send) -> None:
        chunks = self._upstream.aiter_raw()
        pending: Optional["asyncio.Task"] = None
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            while True:
                pending = asyncio.ensure_future(_next_chunk(chunks))
                await asyncio.wait({pending, self._gone}, return_when=asyncio.FIRST_COMPLETED)
                if self._gone.done():
                    return
                chunk = pending.result()
                if chunk is None:
                    break
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            await _cancel(self._gone)
            if pending is not None:
                await _cancel(pending)
            await self._upstream.aclose()


async def _next_chunk(chunks: AsyncIterator[bytes]) -> Optional[bytes]:
    async for chunk in chunks:
        return chunk
    return None


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _cancel(task: "asyncio.Task") -> None:
    """Cancel a task once and let it finish its own cleanup.

    asyncio.wait, unlike gather or a plain await, does not pass a cancellation
    of the caller on to the task, which would interrupt that cleanup.
    """
    if not task.done():
        task.cancel()
        await asyncio.wait({task})
    if not task.cancelled():
        task.exception()  # mark as retrieved
