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
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator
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

    def __init__(self, status: int, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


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
    cache_age: float = 1.0      # plain reads may reuse a model list this old
    read_gap: float = 0.25      # at most one /model/info read per gap, however many callers
    lock_wait: float = 20       # wait + LiteLLM call + settle stay under agent-api's 60 s timeout
    max_inflight: int = 64
    queue_wait: float = 10
    max_connections: int = 256

    @classmethod
    def from_env(cls) -> "Settings":
        key = os.environ.get("LITELLM_MASTER_KEY", "")
        if not key:
            raise SystemExit("LITELLM_MASTER_KEY is not set")
        excluded = {m.strip() for m in os.environ.get("EXCLUDED_MODELS", "").split(",") if m.strip()}
        return cls(litellm_url=os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/"),
                   master_key=key, broker_token=os.environ.get("BROKER_TOKEN", ""),
                   excluded_models=frozenset(excluded),
                   max_body=int(os.environ.get("MAX_BODY_BYTES", "4096")),
                   timeout=float(os.environ.get("LITELLM_TIMEOUT", "15")),
                   max_inflight=int(os.environ.get("MAX_INFLIGHT", "64")),
                   max_connections=int(os.environ.get("MAX_CONNECTIONS", "256")))


# Cluster-internal only; the proxy env must never see the master key.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(method: str, url: str, headers: dict[str, str] | None = None, body: Any = None,
              timeout: float = 15) -> tuple[int, Any]:
    """Send a JSON request; return (status, parsed body or None). Never raises on HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # nosec B310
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


def slim(m: dict[str, Any]) -> dict[str, Any]:
    """Keep only the fields the broker reads; LiteLLM's full entries are many times larger."""
    params, info = m.get("litellm_params") or {}, m.get("model_info") or {}
    keep_p = ("model", "complexity_router_config", "complexity_router_default_model", "hybrid_router_config")
    return {"model_name": m.get("model_name"),
            "litellm_params": {k: params[k] for k in keep_p if k in params},
            "model_info": {k: info[k] for k in ("id", "owner", "managed_by", "mode") if k in info}}


class ModelCache:
    """Single-flight /model/info: concurrent callers share one read instead of each holding a copy."""

    def __init__(self, read: Callable[[], list[dict[str, Any]]], clock: Callable[[], float],
                 sleep: Callable[[float], None], gap: float):
        self._read, self._clock, self._sleep, self._gap = read, clock, sleep, gap
        self._cond = threading.Condition()
        self._snap: tuple[int, float, list[dict[str, Any]]] | None = None  # (read number, start, models)
        self._busy = False
        self.started = 0  # number of the newest read begun

    def get(self, after: int | None = None, max_age: float = 0.0) -> tuple[list[dict[str, Any]], int]:
        """Models from a read begun after read number `after`, else from one at most max_age old."""
        while True:
            with self._cond:
                snap = self._snap
                if snap and (snap[0] > after if after is not None else self._clock() - snap[1] <= max_age):
                    return snap[2], snap[0]
                if self._busy:
                    self._cond.wait(1.0)
                    continue
                wait = min(self._gap, snap[1] + self._gap - self._clock()) if snap else 0
                if wait <= 0:
                    self._busy = True
                    self.started += 1
                    num, start = self.started, self._clock()
                    break
            self._sleep(wait)
        try:
            models = self._read()
        except BaseException:
            with self._cond:
                self._busy = False
                self._cond.notify_all()
            raise
        with self._cond:
            self._snap, self._busy = (num, start, models), False
            self._cond.notify_all()
        return models, num


class Broker:
    """Router lifecycle in LiteLLM; owner checks happen here, never in LiteLLM."""

    def __init__(self, settings: Settings, fetch: Callable[..., tuple[int, Any]] = http_json,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.s = settings
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self.cache = ModelCache(self.models, clock, sleep, settings.read_gap)
        # One replica. Per-owner locks keep one router per owner; the names lock (short, no
        # LiteLLM writes under it) plus `_pending` keep router names unique across owners.
        self._owner_locks: dict[str, threading.Lock] = {}
        self._names = threading.Lock()
        self._pending: set[str] = set()
        # LiteLLM reloads its router per model write; concurrent writes leave models saved but not live.
        self._writes = threading.Lock()

    @contextmanager
    def _owner(self, owner: str) -> Iterator[None]:
        with self._names:
            lock = self._owner_locks.setdefault(owner, threading.Lock())
        if not lock.acquire(timeout=self.s.lock_wait):
            raise ApiError(503, "router service is busy; retry shortly", retry_after=5)
        try:
            yield
        finally:
            lock.release()

    def _write(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        with self._writes:
            return self._call(method, path, body)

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
        return [slim(m) for m in body["data"] if isinstance(m, dict)]

    def _recent(self) -> list[dict[str, Any]]:
        return self.cache.get(max_age=self.s.cache_age)[0]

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

    def _settle(self, done: Callable[[list[dict[str, Any]]], bool], after: int | None = None) -> bool:
        # Each LiteLLM worker syncs DB models on its own; several matching reads in a row
        # mean the workers agree, so the caller's next GET or chat sees this write.
        after = self.cache.started if after is None else after
        deadline, streak = self._clock() + self.s.settle_timeout, 0
        while self._clock() < deadline:
            models, after = self.cache.get(after=after)
            streak = streak + 1 if done(models) else 0
            if streak >= self.s.settle_reads:
                return True
            self._sleep(0.5)
        LOG.warning("model list did not settle in %ss", self.s.settle_timeout)
        return False

    def get(self, owner: str) -> dict[str, Any]:
        mine = self._owned(self._recent(), owner)
        if not mine:
            raise ApiError(404, "you have no router")
        return self.view(mine[0])

    def create(self, owner: str, body: Any) -> dict[str, Any]:
        tiers, default = parse_config(body)
        name = router_name(owner)
        with self._owner(owner):
            with self._names:
                models = self._recent()
                if self._owned(models, owner):
                    raise ApiError(409, "you already have a router; update or delete it")
                if name in self._pending or any(m.get("model_name") == name for m in models):
                    raise ApiError(409, f"model name {name} is taken")
                self.check_targets(models, {*tiers.values(), default})
                self._pending.add(name)
            try:
                status, resp = self._write("POST", "/model/new", {
                    "model_name": name, "litellm_params": self._params(tiers, default),
                    "model_info": {"owner": owner, "managed_by": MANAGED_BY}})
                ok = status == 200 and isinstance(resp, dict) and resp.get("model_id")
                # A failed reply can still mean the model was saved; trust the model list.
                if not self._settle(lambda ms: bool(self._owned(ms, owner))) and not ok:
                    raise ApiError(502, f"router create failed (HTTP {status})")
                if not ok:
                    LOG.warning("router create for %s answered HTTP %s but the router exists", owner, status)
            finally:
                with self._names:
                    self._pending.discard(name)
        LOG.info(json.dumps({"event": "create", "owner": owner, "router": name}))
        return {"name": name, "tiers": tiers, "default": default}

    def update(self, owner: str, body: Any) -> dict[str, Any]:
        tiers, default = parse_config(body)
        with self._owner(owner):
            models = self._recent()
            mine = self._owned(models, owner)
            if not mine:
                raise ApiError(404, "you have no router")
            self.check_targets(models, {*tiers.values(), default})
            mid = (mine[0].get("model_info") or {}).get("id")
            if not isinstance(mid, str) or not re.match(r"^[A-Za-z0-9-]{1,128}$", mid):
                raise ApiError(502, "router has no usable id")
            # PATCH keeps model_info (the owner) and the name; delete+create would not be atomic.
            status, _ = self._write("PATCH", f"/model/{quote(mid, safe='')}/update",
                                   {"litellm_params": self._params(tiers, default)})
            if status != 200:
                raise ApiError(502, f"router update failed (HTTP {status})")
            want = {"name": mine[0].get("model_name"), "tiers": tiers, "default": default}
            self._settle(lambda ms: any(self.view(m) == want for m in self._owned(ms, owner)))
        LOG.info(json.dumps({"event": "update", "owner": owner, "router": want["name"]}))
        return want

    def delete(self, owner: str) -> None:
        with self._owner(owner):
            mine = self._owned(self._recent(), owner)
            if not mine:
                raise ApiError(404, "you have no router")
            for m in mine:
                self._delete_model(m)
            self._settle(lambda ms: not self._owned(ms, owner))
        LOG.info(json.dumps({"event": "delete", "owner": owner}))

    def _delete_model(self, m: dict[str, Any]) -> None:
        mid = (m.get("model_info") or {}).get("id")
        status, _ = self._write("POST", "/model/delete", {"id": mid})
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


BUSY = json.dumps({"error": "server busy; retry shortly"}).encode()
BUSY_REPLY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nRetry-After: 2\r\n"
              b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(BUSY), BUSY))


class Server(ThreadingHTTPServer):
    """One thread per connection, capped: past the cap a connection gets an instant 503."""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, addr: tuple[str, int], handler: Any, max_connections: int):
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(addr, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(BUSY_REPLY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_handler(broker: Broker):
    class Handler(BaseHTTPRequestHandler):
        server_version = "router-broker"
        # Bounds concurrent work; /healthz never waits on it.
        gate = threading.BoundedSemaphore(broker.s.max_inflight)
        sys_version = ""
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True  # headers and body go in two writes; Nagle + delayed ACK added ~40 ms
        timeout = 30  # drop idle or slow clients

        def log_message(self, fmt: str, *args: Any) -> None:  # silence default access log
            return

        def _send(self, status: int, payload: Any, retry_after: int | None = None) -> None:
            data = b"" if payload is None else json.dumps(payload).encode()
            try:
                self.send_response(status)
                if payload is not None:
                    self.send_header("Content-Type", "application/json")
                if retry_after:
                    self.send_header("Retry-After", str(retry_after))
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if data:
                    self.wfile.write(data)
            except OSError:
                self.close_connection = True  # the caller went away

        def _body(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            if length < 0 or length > broker.s.max_body:
                self.close_connection = True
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
            if url.path == "/healthz" and method == "GET":
                self._send(200, {"status": "ok"})
                return
            if not self.gate.acquire(timeout=broker.s.queue_wait):
                self.close_connection = True
                self._send(503, {"error": "server busy; retry shortly"}, retry_after=2)
                LOG.warning(json.dumps({"method": method, "path": url.path, "status": 503, "busy": True}))
                return
            try:
                body = self._body() if method in ("POST", "PUT") else None
                status, payload = handle(broker, method, url.path, self.headers, body)
                self._send(status, payload)
            except ApiError as err:
                status = err.status
                self._send(status, {"error": err.message}, err.retry_after)
            except Exception:  # noqa: BLE001 - never leak internals (or the key) to the caller
                LOG.error("request failed: %s", sys.exc_info()[0].__name__)
                status = 500
                self._send(500, {"error": "internal error"})
            finally:
                self.gate.release()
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
    # One thread per connection: keep stacks small (the default reserves 8 MiB each).
    threading.stack_size(int(os.environ.get("THREAD_STACK_BYTES", str(1 << 20))))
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
    server = Server(("0.0.0.0", int(os.environ.get("PORT", "8080"))), make_handler(broker),  # nosec B104
                    settings.max_connections)
    LOG.info("router-broker listening")
    server.serve_forever()


if __name__ == "__main__":
    main()
