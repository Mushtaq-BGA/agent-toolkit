# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Router broker: creates per-user complexity routers in LiteLLM for agent-api.

Runs beside LiteLLM so the master key stays in its namespace; agent-api is its only
caller (mesh policy, NetworkPolicy and a shared token) and names the owner per request.
`router_broker.py cleanup` deletes every router this broker created (teardown Job).
Standard library only, so the service runs on a stock python image.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import quote, unquote, urlsplit

LOG = logging.getLogger("router-broker")

OWNER_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
MANAGED_BY = "router_broker"
ROUTER_MODEL = "auto_router/complexity_router"
OWNER_HEADER = "X-Router-Owner"
# Only chat-style models may be targets; embedding, rerank, audio and image modes are refused.
TARGET_MODES = (None, "", "chat", "completion", "responses")


class ApiError(Exception):
    """An error with an HTTP status that is safe to show to the caller."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Settings:
    litellm_url: str
    master_key: str
    broker_token: str
    excluded_models: frozenset[str]
    max_body: int = 4096
    timeout: float = 15
    settle_timeout: float = 20
    settle_reads: int = 6

    @classmethod
    def from_env(cls) -> "Settings":
        key = os.environ.get("LITELLM_MASTER_KEY", "")
        if not key:
            raise SystemExit("LITELLM_MASTER_KEY is not set")
        excluded = {m.strip() for m in os.environ.get("EXCLUDED_MODELS", "").split(",") if m.strip()}
        return cls(litellm_url=os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/"),
                   master_key=key, broker_token=os.environ.get("BROKER_TOKEN", ""),
                   excluded_models=frozenset(excluded),
                   max_body=int(os.environ.get("MAX_BODY_BYTES", 4096)),
                   timeout=float(os.environ.get("LITELLM_TIMEOUT", 15)))


def http_json(method: str, url: str, headers: dict[str, str] | None = None, body: Any = None,
              timeout: float = 15) -> tuple[int, Any]:
    """Send a JSON request; return (status, parsed body or None). Never raises on HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    # Cluster-internal only; the proxy env must never see the master key.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:  # nosec B310
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as err:
        raw, status = err.read(), err.code
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def router_name(owner: str) -> str:
    """router-<owner> reduced to [a-z0-9-], at most 40 characters after the prefix."""
    slug = re.sub(r"[^a-z0-9-]+", "-", owner.lower()).strip("-")[:40].strip("-")
    if not slug:
        raise ApiError(400, "owner has no usable characters")
    return f"router-{slug}"


def parse_config(body: Any) -> tuple[dict[str, str], str]:
    """Validate {tiers: {SIMPLE, MEDIUM, COMPLEX, REASONING}, default?}; default falls back to MEDIUM."""
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    extra = set(body) - {"tiers", "default"}
    if extra:
        raise ApiError(400, f"unknown field(s): {', '.join(sorted(map(str, extra)))}")
    tiers = body.get("tiers")
    if not isinstance(tiers, dict) or set(tiers) != set(TIERS):
        raise ApiError(400, f"tiers must have exactly {', '.join(TIERS)}")
    default = body.get("default", tiers.get("MEDIUM"))
    for value in [*tiers.values(), default]:
        if not isinstance(value, str) or not MODEL_RE.match(value):
            raise ApiError(400, "each tier and the default must be a model name")
    return {t: tiers[t] for t in TIERS}, default


class Broker:
    """Router lifecycle in LiteLLM; owner checks happen here, never in LiteLLM."""

    def __init__(self, settings: Settings, fetch: Callable[..., tuple[int, Any]] = http_json,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.s = settings
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        # One replica; the lock keeps "one router per owner" true under concurrent calls.
        self._lock = threading.Lock()

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        try:
            return self._fetch(method, self.s.litellm_url + path,
                               {"Authorization": f"Bearer {self.s.master_key}"}, body, timeout=self.s.timeout)
        except OSError:
            raise ApiError(502, "model service unreachable") from None

    def models(self) -> list[dict[str, Any]]:
        status, body = self._call("GET", "/model/info")
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise ApiError(502, f"model service answered HTTP {status}")
        return [m for m in body["data"] if isinstance(m, dict)]

    @staticmethod
    def _is_router(m: dict[str, Any]) -> bool:
        params = m.get("litellm_params") or {}
        return (str(params.get("model", "")).startswith("auto_router/")
                or any(k in params for k in ("complexity_router_config", "hybrid_router_config"))
                or (m.get("model_info") or {}).get("managed_by") == MANAGED_BY)

    def check_targets(self, models: list[dict[str, Any]], names: set[str]) -> None:
        for name in sorted(names):
            deployments = [m for m in models if m.get("model_name") == name]
            if not deployments:
                raise ApiError(400, f"model {name!r} does not exist")
            if name in self.s.excluded_models:
                raise ApiError(400, f"model {name!r} cannot be a router target")
            for m in deployments:
                if self._is_router(m):
                    raise ApiError(400, f"model {name!r} is a router; pick a plain model")
                if (m.get("model_info") or {}).get("mode") not in TARGET_MODES:
                    raise ApiError(400, f"model {name!r} is not a chat model")

    @staticmethod
    def _owned(models: list[dict[str, Any]], owner: str) -> list[dict[str, Any]]:
        return [m for m in models if (m.get("model_info") or {}).get("managed_by") == MANAGED_BY
                and hmac.compare_digest(str((m.get("model_info") or {}).get("owner", "")), owner)]

    @staticmethod
    def view(m: dict[str, Any]) -> dict[str, Any]:
        params = m.get("litellm_params") or {}
        tiers = (params.get("complexity_router_config") or {}).get("tiers") or {}
        return {"name": m.get("model_name"), "tiers": {t: tiers.get(t) for t in TIERS},
                "default": params.get("complexity_router_default_model")}

    @staticmethod
    def _params(tiers: dict[str, str], default: str) -> dict[str, Any]:
        # LiteLLM's default replaces the caller's max_tokens with the tier model's ceiling.
        return {"model": ROUTER_MODEL,
                "complexity_router_config": {"tiers": tiers, "max_tokens_from_tier_model": False},
                "complexity_router_default_model": default}

    def _settle(self, done: Callable[[list[dict[str, Any]]], bool]) -> None:
        # Each LiteLLM worker syncs DB models on its own; several matching reads in a row
        # mean the workers agree, so the caller's next GET or chat sees this write.
        deadline, streak = self._clock() + self.s.settle_timeout, 0
        while self._clock() < deadline:
            streak = streak + 1 if done(self.models()) else 0
            if streak >= self.s.settle_reads:
                return
            self._sleep(0.5)
        LOG.warning("model list did not settle in %ss", self.s.settle_timeout)

    def get(self, owner: str) -> dict[str, Any]:
        mine = self._owned(self.models(), owner)
        if not mine:
            raise ApiError(404, "you have no router")
        return self.view(mine[0])

    def create(self, owner: str, body: Any) -> dict[str, Any]:
        tiers, default = parse_config(body)
        name = router_name(owner)
        with self._lock:
            models = self.models()
            if self._owned(models, owner):
                raise ApiError(409, "you already have a router; update or delete it")
            if any(m.get("model_name") == name for m in models):
                raise ApiError(409, f"model name {name} is taken")
            self.check_targets(models, {*tiers.values(), default})
            status, resp = self._call("POST", "/model/new", {
                "model_name": name, "litellm_params": self._params(tiers, default),
                "model_info": {"owner": owner, "managed_by": MANAGED_BY}})
            if status != 200 or not isinstance(resp, dict) or not resp.get("model_id"):
                raise ApiError(502, f"router create failed (HTTP {status})")
            self._settle(lambda ms: bool(self._owned(ms, owner)))
        LOG.info(json.dumps({"event": "create", "owner": owner, "router": name}))
        return {"name": name, "tiers": tiers, "default": default}

    def update(self, owner: str, body: Any) -> dict[str, Any]:
        tiers, default = parse_config(body)
        with self._lock:
            models = self.models()
            mine = self._owned(models, owner)
            if not mine:
                raise ApiError(404, "you have no router")
            self.check_targets(models, {*tiers.values(), default})
            mid = (mine[0].get("model_info") or {}).get("id")
            if not isinstance(mid, str) or not re.match(r"^[A-Za-z0-9-]{1,128}$", mid):
                raise ApiError(502, "router has no usable id")
            # PATCH keeps model_info (the owner) and the name; delete+create would not be atomic.
            status, _ = self._call("PATCH", f"/model/{quote(mid, safe='')}/update",
                                   {"litellm_params": self._params(tiers, default)})
            if status != 200:
                raise ApiError(502, f"router update failed (HTTP {status})")
            want = {"name": mine[0].get("model_name"), "tiers": tiers, "default": default}
            self._settle(lambda ms: any(self.view(m) == want for m in self._owned(ms, owner)))
        LOG.info(json.dumps({"event": "update", "owner": owner, "router": want["name"]}))
        return want

    def delete(self, owner: str) -> None:
        with self._lock:
            mine = self._owned(self.models(), owner)
            if not mine:
                raise ApiError(404, "you have no router")
            for m in mine:
                self._delete_model(m)
            self._settle(lambda ms: not self._owned(ms, owner))
        LOG.info(json.dumps({"event": "delete", "owner": owner}))

    def _delete_model(self, m: dict[str, Any]) -> None:
        mid = (m.get("model_info") or {}).get("id")
        status, _ = self._call("POST", "/model/delete", {"id": mid})
        if status != 200:
            raise ApiError(502, f"router delete failed (HTTP {status})")

    def cleanup(self) -> int:
        """Delete every router this broker created; return how many."""
        mine = [m for m in self.models() if (m.get("model_info") or {}).get("managed_by") == MANAGED_BY]
        for m in mine:
            self._delete_model(m)
        return len(mine)


def handle(broker: Broker, method: str, path: str, headers: Any, body: Any) -> tuple[int, Any]:
    """Authorize the caller (token + owner header) and dispatch /routers/<owner>."""
    token = broker.s.broker_token
    given = headers.get("Authorization") or ""
    if not token or not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
        raise ApiError(401, "unauthorized")
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != "" or parts[1] != "routers":
        raise ApiError(404, "not found")
    owner = unquote(parts[2])
    if not OWNER_RE.match(owner) or not hmac.compare_digest(owner, headers.get(OWNER_HEADER) or ""):
        raise ApiError(403, "owner mismatch")
    if method == "GET":
        return 200, broker.get(owner)
    if method == "POST":
        return 201, broker.create(owner, body)
    if method == "PUT":
        return 200, broker.update(owner, body)
    if method == "DELETE":
        broker.delete(owner)
        return 204, None
    raise ApiError(405, "method not allowed")


def make_handler(broker: Broker):
    class Handler(BaseHTTPRequestHandler):
        server_version = "router-broker"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = 30  # drop idle or slow clients

        def log_message(self, fmt: str, *args: Any) -> None:  # silence default access log
            return

        def _send(self, status: int, payload: Any) -> None:
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _body(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            if length < 0 or length > broker.s.max_body:
                raise ApiError(413, "request body too large")
            if length == 0:
                return None
            try:
                return json.loads(self.rfile.read(length))
            except ValueError:
                raise ApiError(400, "body must be JSON") from None

        def _handle(self, method: str) -> None:
            url = urlsplit(self.path)
            status = 500
            try:
                if url.path == "/healthz" and method == "GET":
                    status = 200
                    self._send(200, {"status": "ok"})
                    return
                body = self._body() if method in ("POST", "PUT") else None
                status, payload = handle(broker, method, url.path, self.headers, body)
                self._send(status, payload)
            except ApiError as err:
                status = err.status
                self._send(status, {"error": err.message})
            except Exception:  # noqa: BLE001 - never leak internals (or the key) to the caller
                LOG.error("request failed: %s", sys.exc_info()[0].__name__)
                status = 500
                self._send(500, {"error": "internal error"})
            finally:
                if url.path != "/healthz":
                    LOG.info(json.dumps({"method": method, "path": url.path, "status": status}))

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    broker = Broker(settings)
    if sys.argv[1:] == ["cleanup"]:
        try:
            LOG.info("deleted %d router(s)", broker.cleanup())
        except ApiError as err:
            LOG.error("cleanup failed: %s", err.message)
            sys.exit(1)
        return
    if not settings.broker_token:
        raise SystemExit("BROKER_TOKEN is not set")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8080))), make_handler(broker))  # nosec B104
    server.daemon_threads = True
    LOG.info("router-broker listening")
    server.serve_forever()


if __name__ == "__main__":
    main()
