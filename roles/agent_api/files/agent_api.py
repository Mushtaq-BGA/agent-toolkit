# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Agent services API: per-user sandboxes, memory and an MCP endpoint behind one credential.

The caller's credential follows the platform auth type: a Keycloak JWT (jwt) or a
LiteLLM virtual key (litellm_vkey). Identity comes only from a verified credential.
Standard library only, so the service runs on a stock python image.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import queue
import re
import secrets
import select
import shlex
import socket
import ssl
import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

LOG = logging.getLogger("agent-api")

USER_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
SANDBOX_ID_RE = re.compile(r"^u-[0-9a-f]{10}-[a-z0-9]{8}$")
KV_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
COLLECTION_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
DOC_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
ROUTER_TIERS = ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")

OWNER_LABEL = "agent-api.intel.com/owner"
PURPOSE_LABEL = "agent-api.intel.com/purpose"
USER_ANNOTATION = "agent-api.intel.com/user"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"


class ApiError(Exception):
    """An error with an HTTP status that is safe to show to the caller."""

    def __init__(self, status: int, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    auth_mode: str
    litellm_url: str
    key_metadata_flag: str
    jwt_issuer: str
    jwt_audience: str
    userinfo_url: str
    required_group: str
    sandbox_namespace: str
    warmpool: str
    router_url: str
    redis_host: str
    redis_port: int
    redis_password: str
    max_sandboxes: int
    default_ttl: int
    max_ttl: int
    max_exec_timeout: int
    max_body: int
    max_output: int
    max_kv_keys: int
    max_value: int
    max_collections: int
    max_docs: int
    max_dim: int
    auth_cache_ttl: int
    ready_timeout: int
    broker_url: str = ""
    broker_token: str = ""
    max_inflight: int = 64
    queue_wait: float = 10
    max_connections: int = 512
    idle_timeout: int = 120
    allow_delete: bool = True  # false: sandboxes only expire (no pod churn mid-session)

    @classmethod
    def from_env(cls) -> "Settings":
        mode = os.environ.get("AUTH_MODE", "")
        if mode not in ("jwt", "litellm_vkey"):
            raise SystemExit(f"AUTH_MODE must be jwt or litellm_vkey, got {mode!r}")
        return cls(
            auth_mode=mode,
            litellm_url=os.environ.get("LITELLM_URL", "").rstrip("/"),
            key_metadata_flag=os.environ.get("KEY_METADATA_FLAG", "agent_api"),
            jwt_issuer=os.environ.get("JWT_ISSUER", ""),
            jwt_audience=os.environ.get("JWT_AUDIENCE", ""),
            userinfo_url=os.environ.get("USERINFO_URL", ""),
            required_group=os.environ.get("REQUIRED_GROUP", ""),
            sandbox_namespace=os.environ.get("SANDBOX_NAMESPACE", "agent-sandbox-system"),
            warmpool=os.environ.get("SANDBOX_WARMPOOL", "python-pool"),
            router_url=os.environ.get("ROUTER_URL", "").rstrip("/"),
            redis_host=os.environ.get("REDIS_HOST", ""),
            redis_port=_env_int("REDIS_PORT", 6379),
            redis_password=os.environ.get("REDIS_PASSWORD", ""),
            max_sandboxes=_env_int("MAX_SANDBOXES_PER_USER", 3),
            default_ttl=_env_int("SANDBOX_DEFAULT_TTL", 3600),
            max_ttl=_env_int("SANDBOX_MAX_TTL", 14400),
            max_exec_timeout=_env_int("MAX_EXEC_TIMEOUT", 120),
            max_body=_env_int("MAX_BODY_BYTES", 1048576),
            max_output=_env_int("MAX_OUTPUT_BYTES", 1048576),
            max_kv_keys=_env_int("MAX_KV_KEYS_PER_USER", 1000),
            max_value=_env_int("MAX_VALUE_BYTES", 65536),
            max_collections=_env_int("MAX_COLLECTIONS_PER_USER", 10),
            max_docs=_env_int("MAX_DOCS_PER_COLLECTION", 10000),
            max_dim=_env_int("MAX_VECTOR_DIM", 4096),
            auth_cache_ttl=_env_int("AUTH_CACHE_TTL", 60),
            ready_timeout=_env_int("SANDBOX_READY_TIMEOUT", 60),
            allow_delete=os.environ.get("ALLOW_SANDBOX_DELETE", "true").lower() not in ("0", "false", "no"),
            broker_url=os.environ.get("ROUTER_BROKER_URL", "").rstrip("/"),
            broker_token=os.environ.get("ROUTER_BROKER_TOKEN", ""),
            max_inflight=_env_int("MAX_INFLIGHT", 64),
            queue_wait=float(os.environ.get("QUEUE_WAIT_SECONDS", "10")),
            max_connections=_env_int("MAX_CONNECTIONS", 512),
            idle_timeout=_env_int("IDLE_TIMEOUT", 120),
        )


# ── HTTP helper ────────────────────────────────────────────────────────────────


class ResponseTooLarge(Exception):
    """A backend answered with more bytes than the caller accepts."""


class HttpPool:
    """Keep-alive connections per backend, so a burst skips TCP and TLS setup. Ignores proxy env."""

    def __init__(self, size: int = 32, max_idle: float = 4.0):
        # max_idle stays under uvicorn's 5 s keep-alive, so pooled sockets are rarely stale.
        self._size, self._max_idle = size, max_idle
        self._idle: dict[tuple[Any, ...], list[tuple[http.client.HTTPConnection, float]]] = {}
        self._lock = threading.Lock()
        self._default_ctx: ssl.SSLContext | None = None

    @staticmethod
    def _dropped(conn: http.client.HTTPConnection) -> bool:
        # Readable while idle means the peer closed it (or sent junk): never reuse.
        if conn.sock is None:
            return True
        try:
            return bool(select.select([conn.sock], [], [], 0)[0])
        except (OSError, ValueError):
            return True

    def _take(self, key: tuple[Any, ...]) -> http.client.HTTPConnection | None:
        now = time.monotonic()
        with self._lock:
            conns = self._idle.get(key, [])
            while conns:
                conn, at = conns.pop()
                if now - at <= self._max_idle and not self._dropped(conn):
                    return conn
                conn.close()
        return None

    def _give(self, key: tuple[Any, ...], conn: http.client.HTTPConnection) -> None:
        with self._lock:
            conns = self._idle.setdefault(key, [])
            if len(conns) < self._size:
                conns.append((conn, time.monotonic()))
                return
        conn.close()

    def _new(self, scheme: str, host: str, port: int | None, timeout: float,
             context: ssl.SSLContext | None) -> http.client.HTTPConnection:
        if scheme == "http":
            return http.client.HTTPConnection(host, port, timeout=timeout)
        if context is None:
            self._default_ctx = self._default_ctx or ssl.create_default_context()
            context = self._default_ctx
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)

    def close(self) -> None:
        with self._lock:
            conns, self._idle = [c for cs in self._idle.values() for c, _ in cs], {}
        for conn in conns:
            conn.close()

    def request(self, method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float,
                context: ssl.SSLContext | None, max_bytes: int) -> tuple[int, bytes]:
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("unsupported URL")
        key = (u.scheme, u.netloc, id(context))
        target = (u.path or "/") + (f"?{u.query}" if u.query else "")
        for attempt in range(2):
            conn = self._take(key) if attempt == 0 else None
            reused = conn is not None
            conn = conn or self._new(u.scheme, u.hostname, u.port, timeout, context)
            try:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                conn.request(method, target, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read(max_bytes + 1)
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                conn.close()
                # A reused socket the server just closed; POST is never sent twice.
                if reused and method != "POST":
                    continue
                raise
            except http.client.HTTPException as err:
                conn.close()
                raise OSError(f"bad HTTP response: {type(err).__name__}") from None
            except BaseException:
                conn.close()
                raise
            if len(raw) > max_bytes:
                conn.close()
                raise ResponseTooLarge(f"response over {max_bytes} bytes")
            if resp.will_close or not resp.isclosed():
                conn.close()
            else:
                self._give(key, conn)
            return resp.status, raw
        raise OSError("unreachable")


POOL = HttpPool()


def http_json(method: str, url: str, headers: dict[str, str] | None = None, body: Any = None,
              timeout: float = 30, context: ssl.SSLContext | None = None,
              max_bytes: int = 8 << 20) -> tuple[int, Any]:
    """Send a JSON request; return (status, parsed body or None). Never raises on HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    status, raw = POOL.request(method, url, hdrs, data, timeout, context, max_bytes)
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


# ── Authentication ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Identity:
    user: str

    @property
    def owner(self) -> str:
        """Label-safe, stable tenant id."""
        return hashlib.sha256(self.user.encode()).hexdigest()[:20]


def _b64url_json(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    value = json.loads(base64.urlsafe_b64decode(padded))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


class Authenticator:
    """Verifies bearer credentials; caches successes briefly so revocation lands fast."""

    def __init__(self, settings: Settings, fetch=http_json, clock=time.time):
        self.s = settings
        self._fetch = fetch
        self._clock = clock
        self._cache: dict[str, tuple[Identity, float]] = {}
        self._lock = threading.Lock()

    def authenticate(self, header: str | None) -> Identity:
        if not header or not header.startswith("Bearer "):
            raise ApiError(401, "missing bearer credential")
        token = header[len("Bearer "):].strip()
        if not token or len(token) > 8192:
            raise ApiError(401, "invalid credential")
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = self._clock()
        with self._lock:
            hit = self._cache.get(digest)
            if hit and hit[1] > now:
                return hit[0]
        if self.s.auth_mode == "litellm_vkey":
            ident, until = self._verify_vkey(token, now)
        else:
            ident, until = self._verify_jwt(token, now)
        with self._lock:
            if len(self._cache) > 10000:
                self._cache.clear()
            self._cache[digest] = (ident, min(until, now + self.s.auth_cache_ttl))
        return ident

    def _verify_vkey(self, token: str, now: float) -> tuple[Identity, float]:
        if not token.startswith("sk-"):
            raise ApiError(401, "invalid credential")
        status, body = self._fetch("GET", f"{self.s.litellm_url}/key/info",
                                   {"Authorization": f"Bearer {token}"}, timeout=10)
        if status != 200 or not isinstance(body, dict):
            raise ApiError(401, "invalid credential")
        info = body.get("info") if isinstance(body.get("info"), dict) else body
        if info.get("blocked"):
            raise ApiError(401, "invalid credential")
        meta = info.get("metadata") or {}
        if self.s.key_metadata_flag and meta.get(self.s.key_metadata_flag) is not True:
            raise ApiError(403, "this key is not enabled for agent services")
        until = now + self.s.auth_cache_ttl
        expires = info.get("expires")
        if expires:
            exp = datetime.fromisoformat(str(expires).replace("Z", "+00:00")).timestamp()
            if exp <= now:
                raise ApiError(401, "invalid credential")
            until = min(until, exp)
        user = info.get("user_id") or ""
        if not USER_RE.match(user):
            raise ApiError(403, "key has no valid user_id")
        return Identity(user), until

    def _verify_jwt(self, token: str, now: float) -> tuple[Identity, float]:
        parts = token.split(".")
        if len(parts) != 3:
            raise ApiError(401, "invalid credential")
        try:
            claims = _b64url_json(parts[1])
        except (ValueError, UnicodeDecodeError):
            raise ApiError(401, "invalid credential") from None
        # Cheap claim checks first; Keycloak then proves signature and session.
        if claims.get("iss") != self.s.jwt_issuer:
            raise ApiError(401, "invalid credential")
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if self.s.jwt_audience not in auds and claims.get("azp") != self.s.jwt_audience:
            raise ApiError(401, "invalid credential")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or exp <= now:
            raise ApiError(401, "invalid credential")
        status, info = self._fetch("GET", self.s.userinfo_url,
                                   {"Authorization": f"Bearer {token}"}, timeout=10)
        if status != 200 or not isinstance(info, dict) or info.get("sub") != claims.get("sub"):
            raise ApiError(401, "invalid credential")
        if self.s.required_group:
            groups = info.get("groups", claims.get("groups")) or []
            if self.s.required_group not in [g.lstrip("/") for g in groups]:
                raise ApiError(403, "not a member of the required group")
        user = info.get("preferred_username") or ""
        if not USER_RE.match(user):
            raise ApiError(403, "token has no valid username")
        return Identity(user), float(exp)


# ── Kubernetes ─────────────────────────────────────────────────────────────────


_TOKEN: list[Any] = ["", 0.0]


class Kube:
    """Minimal in-cluster client for SandboxClaims."""

    GROUP = "extensions.agents.x-k8s.io/v1beta1"

    def __init__(self, namespace: str, host: str | None = None):
        self.ns = namespace
        self.base = host or "https://kubernetes.default.svc"
        cafile = os.path.join(SA_DIR, "ca.crt")
        self.ctx = ssl.create_default_context(cafile=cafile) if os.path.exists(cafile) else None

    @staticmethod
    def token() -> str:
        # Projected tokens rotate (kubelet renews well before expiry); re-read every 30 s.
        now = time.monotonic()
        if not _TOKEN[0] or now - _TOKEN[1] > 30:
            with open(os.path.join(SA_DIR, "token"), encoding="utf-8") as fh:
                _TOKEN[:] = [fh.read().strip(), now]
        return _TOKEN[0]

    def _req(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.token()}"}
        return http_json(method, self.base + path, headers, body, timeout=20, context=self.ctx)

    def _claims(self) -> str:
        return f"/apis/{self.GROUP}/namespaces/{self.ns}/sandboxclaims"

    def list_claims(self, owner: str, purpose: str | None = None) -> list[dict[str, Any]]:
        selector = f"{OWNER_LABEL}={owner}" + (f",{PURPOSE_LABEL}={purpose}" if purpose else "")
        status, body = self._req("GET", f"{self._claims()}?labelSelector={quote(selector)}")
        if status != 200:
            raise RuntimeError(f"list claims: HTTP {status}")
        # Claims being deleted no longer count against the user's limit.
        return [c for c in body.get("items", []) if not c.get("metadata", {}).get("deletionTimestamp")]

    def get_claim(self, name: str) -> dict[str, Any] | None:
        status, body = self._req("GET", f"{self._claims()}/{name}")
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"get claim: HTTP {status}")
        return body

    def create_claim(self, body: dict[str, Any]) -> dict[str, Any]:
        status, resp = self._req("POST", self._claims(), body)
        if status not in (200, 201):
            raise RuntimeError(f"create claim: HTTP {status}")
        return resp

    def _watch(self, name: str, rv: str | None, timeout: float) -> bool:
        """Block until the claim changes (one watch event) or timeout; False if watching failed."""
        query = {"watch": "1", "fieldSelector": f"metadata.name={name}",
                 "timeoutSeconds": str(max(1, int(timeout)))}
        if rv:
            query["resourceVersion"] = rv
        u = urlsplit(self.base)
        conn = (http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout + 5, context=self.ctx)
                if u.scheme == "https" else http.client.HTTPConnection(u.hostname, u.port, timeout=timeout + 5))
        try:
            conn.request("GET", f"{self._claims()}?{urlencode(query)}",
                         headers={"Authorization": f"Bearer {self.token()}", "Accept": "application/json"})
            resp = conn.getresponse()
            return resp.status == 200 and bool(resp.readline(1 << 20))
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def wait_ready(self, name: str, timeout: float) -> dict[str, Any] | None:
        """The claim once Ready, or its last state at timeout (None if gone). Watches, never busy-polls."""
        deadline = time.monotonic() + timeout
        while True:
            claim = self.get_claim(name)
            left = deadline - time.monotonic()
            if claim is None or claim_sandbox(claim)[1] or left <= 0:
                return claim
            if not self._watch(name, claim.get("metadata", {}).get("resourceVersion"), min(left, 60)):
                time.sleep(min(1.0, max(left, 0)))  # no watch (RBAC, API hiccup): slow poll

    def delete_claim(self, name: str) -> None:
        status, _ = self._req("DELETE", f"{self._claims()}/{name}",
                              {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground"})
        if status not in (200, 202, 404):
            raise RuntimeError(f"delete claim: HTTP {status}")


def claim_sandbox(claim: dict[str, Any]) -> tuple[str | None, bool]:
    """Return (bound sandbox name, ready) from a claim's status."""
    status = claim.get("status") or {}
    name = (status.get("sandbox") or {}).get("name")
    ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                for c in status.get("conditions") or [])
    return name, ready


# ── Sandboxes ──────────────────────────────────────────────────────────────────


class Sandboxes:
    def __init__(self, settings: Settings, kube: Kube, fetch=http_json, sleep=time.sleep):
        self.s = settings
        self.kube = kube
        self._fetch = fetch
        self._sleep = sleep

    @staticmethod
    def _view(claim: dict[str, Any]) -> dict[str, Any]:
        meta = claim.get("metadata", {})
        _, ready = claim_sandbox(claim)
        return {"id": meta.get("name"),
                "purpose": meta.get("labels", {}).get(PURPOSE_LABEL, "api"),
                "expires_at": (claim.get("spec", {}).get("lifecycle") or {}).get("shutdownTime"),
                "ready": ready}

    def list(self, ident: Identity) -> list[dict[str, Any]]:
        return [self._view(c) for c in self.kube.list_claims(ident.owner)]

    def create(self, ident: Identity, ttl: int | None = None, purpose: str = "api") -> dict[str, Any]:
        ttl = self.s.default_ttl if ttl is None else ttl
        if not isinstance(ttl, int) or not 60 <= ttl <= self.s.max_ttl:
            raise ApiError(400, f"ttl_seconds must be an integer between 60 and {self.s.max_ttl}")
        if len(self.kube.list_claims(ident.owner)) >= self.s.max_sandboxes:
            raise ApiError(429, f"sandbox limit reached ({self.s.max_sandboxes}); delete one first")
        name = f"u-{ident.owner[:10]}-{secrets.token_hex(4)}"
        # The TTL counts from readiness, so a cold start under load cannot eat it.
        shutdown = (datetime.now(timezone.utc) + timedelta(seconds=ttl + self.s.ready_timeout)).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {
            "apiVersion": Kube.GROUP, "kind": "SandboxClaim",
            "metadata": {"name": name, "namespace": self.s.sandbox_namespace,
                         "labels": {OWNER_LABEL: ident.owner, PURPOSE_LABEL: purpose,
                                    "app.kubernetes.io/managed-by": "agent-api"},
                         "annotations": {USER_ANNOTATION: ident.user}},
            "spec": {"warmPoolRef": {"name": self.s.warmpool},
                     "lifecycle": {"shutdownTime": shutdown, "shutdownPolicy": "Delete"}},
        }
        claim = self.kube.create_claim(body)
        if not claim_sandbox(claim)[1]:
            claim = self.kube.wait_ready(name, self.s.ready_timeout) or claim
        # Not ready in time: the claim stays (it counts and expires); exec waits for it.
        return self._view(claim)

    @staticmethod
    def _check_owner(ident: Identity, claim: dict[str, Any] | None) -> dict[str, Any]:
        owner = (claim or {}).get("metadata", {}).get("labels", {}).get(OWNER_LABEL, "")
        # Same answer for "absent" and "not yours", so ids cannot be probed.
        if not claim or not hmac.compare_digest(owner, ident.owner):
            raise ApiError(404, "sandbox not found")
        return claim

    def _owned(self, ident: Identity, sid: str) -> dict[str, Any]:
        if not SANDBOX_ID_RE.match(sid):
            raise ApiError(404, "sandbox not found")
        return self._check_owner(ident, self.kube.get_claim(sid))

    def delete(self, ident: Identity, sid: str) -> None:
        self._owned(ident, sid)
        if not self.s.allow_delete:
            raise ApiError(403, "deleting sandboxes is disabled on this platform; it expires on its own")
        self.kube.delete_claim(sid)

    def execute(self, ident: Identity, sid: str, command: str, timeout: int | None) -> dict[str, Any]:
        claim = self._owned(ident, sid)
        if not claim_sandbox(claim)[1]:
            waited = self.kube.wait_ready(sid, self.s.ready_timeout)
            if waited is None:
                raise ApiError(410, "sandbox expired or was deleted before it was ready; create a new one")
            claim = self._check_owner(ident, waited)
        sandbox, ready = claim_sandbox(claim)
        if not sandbox or not ready:
            raise ApiError(409, "sandbox is still starting; retry shortly", retry_after=5)
        timeout = min(int(timeout or 60), self.s.max_exec_timeout)
        headers = {"Authorization": f"Bearer {Kube.token()}", "X-Sandbox-ID": sandbox,
                   "X-Sandbox-Namespace": self.s.sandbox_namespace, "X-Sandbox-Port": "8888"}
        body = {"command": command, "timeout_seconds": timeout}
        status, resp = 0, None
        cap = self.s.max_output
        # A freshly started (cold) sandbox can refuse the first connection.
        for attempt in range(5):
            try:
                # Bound what is read: stdout + stderr at the cap, plus JSON escaping.
                status, resp = self._fetch("POST", f"{self.s.router_url}/execute", headers, body,
                                           timeout=timeout + 15, max_bytes=3 * cap + 65536)
            except ResponseTooLarge:
                raise ApiError(502, f"sandbox output is over {cap} bytes; write large results to a file") from None
            except OSError:
                status = 503
            if status not in (502, 503, 504):
                break
            self._sleep(0.5 * (attempt + 1))
        if status != 200 or not isinstance(resp, dict):
            raise ApiError(502, f"sandbox did not answer (HTTP {status})")
        return {"stdout": str(resp.get("stdout", ""))[:cap], "stderr": str(resp.get("stderr", ""))[:cap],
                "exit_code": resp.get("exit_code")}

    def session(self, ident: Identity) -> str:
        """Sandbox for MCP run_code: the user's MCP or ready API sandbox, else a new one."""
        claims = self.kube.list_claims(ident.owner)
        ready = [c for c in claims if claim_sandbox(c)[1]]
        mcp = [c for c in claims if c["metadata"]["labels"].get(PURPOSE_LABEL) == "mcp"]
        # One sandbox per user keeps the warm pool large enough for everyone; a starting
        # MCP sandbox is reused too (exec waits for it) rather than claiming another.
        for pick in ([c for c in ready if c in mcp], ready, mcp):
            if pick:
                return pick[0]["metadata"]["name"]
        return self.create(ident, purpose="mcp")["id"]


def build_command(body: dict[str, Any]) -> str:
    """Turn an exec request into the runtime's command string (no shell unless asked)."""
    if isinstance(body.get("code"), str):
        lang = body.get("language", "python")
        if lang == "python":
            return shlex.join(["python3", "-c", body["code"]])
        if lang == "shell":
            return shlex.join(["sh", "-c", body["code"]])
        raise ApiError(400, "language must be python or shell")
    if isinstance(body.get("command"), str) and body["command"].strip():
        return body["command"]
    raise ApiError(400, "send code (with language) or command")


# ── Redis (RESP2, binary safe) ─────────────────────────────────────────────────


class RedisError(Exception):
    pass


def resp_encode(*args: bytes | str | int | float) -> bytes:
    out = [b"*%d\r\n" % len(args)]
    for arg in args:
        data = arg if isinstance(arg, bytes) else str(arg).encode()
        out.append(b"$%d\r\n%s\r\n" % (len(data), data))
    return b"".join(out)


class _Reader:
    def __init__(self, sock: socket.socket):
        self.f = sock.makefile("rb")

    def read(self) -> Any:
        line = self.f.readline()
        if not line:
            raise ConnectionError("redis closed the connection")
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RedisError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            size = int(rest)
            if size < 0:
                return None
            data = self.f.read(size + 2)
            return data[:-2]
        if kind == b"*":
            size = int(rest)
            return None if size < 0 else [self.read() for _ in range(size)]
        raise RedisError(f"unexpected reply {kind!r}")


class Redis:
    def __init__(self, host: str, port: int, password: str, size: int = 32):
        self.host, self.port, self.password = host, port, password
        self.pool: queue.LifoQueue = queue.LifoQueue(maxsize=size)

    def _connect(self) -> tuple[socket.socket, _Reader]:
        sock = socket.create_connection((self.host, self.port), timeout=10)
        reader = _Reader(sock)
        if self.password:
            sock.sendall(resp_encode("AUTH", self.password))
            reader.read()
        return sock, reader

    def call(self, *args: Any) -> Any:
        return self.pipeline(args)[0]

    def pipeline(self, *cmds: tuple[Any, ...]) -> list[Any]:
        """Run commands in one round trip; a command error is raised after every reply is read."""
        if not cmds:
            return []
        try:
            conn = self.pool.get_nowait()
        except queue.Empty:
            conn = self._connect()
        replies: list[Any] = []
        error: RedisError | None = None
        try:
            conn[0].sendall(b"".join(resp_encode(*c) for c in cmds))
            for _ in cmds:
                try:
                    replies.append(conn[1].read())
                except RedisError as err:
                    replies.append(None)
                    error = error or err
        except (OSError, ConnectionError):
            conn[0].close()
            raise
        self._release(conn)
        if error:
            raise error
        return replies

    def _release(self, conn: tuple[socket.socket, _Reader]) -> None:
        try:
            self.pool.put_nowait(conn)
        except queue.Full:
            conn[0].close()


def _missing_index(err: RedisError) -> bool:
    # Wording differs across RediSearch / Redis 8 releases.
    msg = str(err).lower()
    return any(m in msg for m in ("unknown index", "no such index", "index not found"))


def _text(value: Any) -> Any:
    return value.decode() if isinstance(value, bytes) else value


class Memory:
    """Per-user key/value and vector memory; every key carries the caller's tenant prefix."""

    def __init__(self, settings: Settings, redis: Redis):
        self.s = settings
        self.r = redis

    @staticmethod
    def _base(ident: Identity) -> str:
        return f"u:{ident.owner}"

    def kv_put(self, ident: Identity, key: str, value: Any, ttl: Any) -> None:
        if not KV_KEY_RE.match(key):
            raise ApiError(400, "invalid key")
        if not isinstance(value, str) or len(value.encode()) > self.s.max_value:
            raise ApiError(400, f"value must be a string up to {self.s.max_value} bytes")
        if ttl is not None and (not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 1):
            raise ApiError(400, "ttl_seconds must be a positive integer")
        base = self._base(ident)
        index = f"{base}:kvidx"
        member, count = self.r.pipeline(("SISMEMBER", index, key), ("SCARD", index))
        if not member and count >= self.s.max_kv_keys:
            # Expired keys leave stale index entries; drop them before refusing.
            stale = self._missing(base, [_text(m) for m in self.r.call("SMEMBERS", index) or []])
            if stale:
                self.r.call("SREM", index, *stale)
            if self.r.call("SCARD", index) >= self.s.max_kv_keys:
                raise ApiError(429, f"key limit reached ({self.s.max_kv_keys})")
        args: list[Any] = ["SET", f"{base}:kv:{key}", value] + (["EX", ttl] if ttl is not None else [])
        self.r.pipeline(tuple(args), ("SADD", index, key))

    def _missing(self, base: str, keys: list[str]) -> list[str]:
        found = self.r.pipeline(*[("EXISTS", f"{base}:kv:{k}") for k in keys])
        return [k for k, hit in zip(keys, found, strict=True) if not hit]

    def kv_get(self, ident: Identity, key: str) -> str:
        if not KV_KEY_RE.match(key):
            raise ApiError(400, "invalid key")
        value = self.r.call("GET", f"{self._base(ident)}:kv:{key}")
        if value is None:
            raise ApiError(404, "key not found")
        return _text(value)

    def kv_delete(self, ident: Identity, key: str) -> None:
        if not KV_KEY_RE.match(key):
            raise ApiError(400, "invalid key")
        base = self._base(ident)
        self.r.pipeline(("DEL", f"{base}:kv:{key}"), ("SREM", f"{base}:kvidx", key))

    def kv_list(self, ident: Identity) -> list[str]:
        base = self._base(ident)
        keys = [_text(k) for k in self.r.call("SMEMBERS", f"{base}:kvidx") or []]
        missing = set(self._missing(base, keys))
        return sorted(k for k in keys if k not in missing)

    # Vector collections are RediSearch indexes scoped by the tenant prefix.
    def _index(self, ident: Identity, coll: str) -> tuple[str, str]:
        if not COLLECTION_RE.match(coll):
            raise ApiError(400, "invalid collection name")
        base = self._base(ident)
        return f"idx:{base}:{coll}", f"{base}:vec:{coll}:"

    def _vector(self, emb: Any) -> bytes:
        if (not isinstance(emb, list) or not 1 <= len(emb) <= self.s.max_dim
                or not all(isinstance(x, (int, float)) for x in emb)):
            raise ApiError(400, f"embedding must be a list of 1..{self.s.max_dim} numbers")
        return struct.pack(f"<{len(emb)}f", *emb)

    def _info(self, index: str) -> dict[str, Any] | None:
        try:
            raw = self.r.call("FT.INFO", index)
        except RedisError as err:
            if _missing_index(err):
                return None
            raise
        return {_text(raw[i]): raw[i + 1] for i in range(0, len(raw) - 1, 2)}

    def vec_upsert(self, ident: Identity, coll: str, doc: dict[str, Any]) -> None:
        self.vec_upsert_many(ident, coll, [doc])

    def vec_upsert_many(self, ident: Identity, coll: str, docs: list[dict[str, Any]]) -> None:
        """Validate every document first, then write them in one round trip."""
        index, prefix = self._index(ident, coll)
        rows = []
        for doc in docs:
            doc_id = doc.get("id")
            if not isinstance(doc_id, str) or not DOC_ID_RE.match(doc_id):
                raise ApiError(400, "id must be a short string")
            text = doc.get("text", "")
            meta = json.dumps(doc.get("metadata") or {})
            if not isinstance(text, str) or len(text.encode()) + len(meta) > self.s.max_value:
                raise ApiError(400, f"text plus metadata must be under {self.s.max_value} bytes")
            rows.append((f"{prefix}{doc_id}", text, meta, self._vector(doc.get("embedding"))))
        info = self._info(index)
        if info is None:
            existing = self.r.call("SCARD", f"{self._base(ident)}:collections")
            if existing >= self.s.max_collections:
                raise ApiError(429, f"collection limit reached ({self.s.max_collections})")
            self.r.call("FT.CREATE", index, "ON", "HASH", "PREFIX", "1", prefix, "SCHEMA",
                        "text", "TEXT", "embedding", "VECTOR", "HNSW", "6", "TYPE", "FLOAT32",
                        "DIM", len(rows[0][3]) // 4, "DISTANCE_METRIC", "COSINE")
            self.r.call("SADD", f"{self._base(ident)}:collections", coll)
            count = 0
        else:
            count = int(_text(info.get("num_docs", 0)) or 0)
        new = len({r[0] for r in rows}) if info is None else sum(
            1 for hit in self.r.pipeline(*[("EXISTS", k) for k in {r[0] for r in rows}]) if not hit)
        if new and count + new > self.s.max_docs:
            raise ApiError(429, f"document limit reached ({self.s.max_docs})")
        self.r.pipeline(*[("HSET", key, "text", text, "metadata", meta, "embedding", vec)
                          for key, text, meta, vec in rows])

    def vec_search(self, ident: Identity, coll: str, emb: Any, k: Any) -> list[dict[str, Any]]:
        index, prefix = self._index(ident, coll)
        if not isinstance(k, int) or not 1 <= k <= 50:
            raise ApiError(400, "k must be an integer between 1 and 50")
        vec = self._vector(emb)
        try:
            raw = self.r.call("FT.SEARCH", index, f"*=>[KNN {k} @embedding $vec AS score]",
                              "PARAMS", "2", "vec", vec, "SORTBY", "score",
                              "RETURN", "3", "text", "metadata", "score", "DIALECT", "2")
        except RedisError as err:
            if _missing_index(err):
                raise ApiError(404, "collection not found") from None
            raise ApiError(400, f"search failed: {err}") from None
        hits = []
        for i in range(1, len(raw) - 1, 2):
            fields = {_text(raw[i + 1][j]): _text(raw[i + 1][j + 1]) for j in range(0, len(raw[i + 1]) - 1, 2)}
            hits.append({"id": _text(raw[i])[len(prefix):], "text": fields.get("text", ""),
                         "metadata": json.loads(fields.get("metadata") or "{}"),
                         "score": float(fields.get("score", 0))})
        return hits

    def vec_drop(self, ident: Identity, coll: str) -> None:
        index, _ = self._index(ident, coll)
        if self._info(index) is not None:
            self.r.call("FT.DROPINDEX", index, "DD")
        self.r.call("SREM", f"{self._base(ident)}:collections", coll)

    def collections(self, ident: Identity) -> list[str]:
        return sorted(_text(c) for c in self.r.call("SMEMBERS", f"{self._base(ident)}:collections") or [])


# ── Complexity routers (via the router broker) ─────────────────────────────────


def router_body(body: Any) -> dict[str, Any]:
    """Shape check before the broker sees it: {tiers: {SIMPLE..REASONING}, default?}."""
    if not isinstance(body, dict) or set(body) - {"tiers", "default"}:
        raise ApiError(400, "send {tiers: {SIMPLE, MEDIUM, COMPLEX, REASONING}, default?} only")
    tiers = body.get("tiers")
    if not isinstance(tiers, dict) or set(tiers) != set(ROUTER_TIERS):
        raise ApiError(400, f"tiers must have exactly {', '.join(ROUTER_TIERS)}")
    names = list(tiers.values()) + ([body["default"]] if "default" in body else [])
    if not all(isinstance(n, str) and MODEL_RE.match(n) for n in names):
        raise ApiError(400, "each tier and the default must be a model name")
    return body


class Routers:
    """Forwards to the broker, which alone holds the LiteLLM admin key; the owner is the caller."""

    def __init__(self, settings: Settings, fetch=http_json):
        self.s = settings
        self._fetch = fetch

    def call(self, method: str, ident: Identity, body: Any = None) -> tuple[int, Any]:
        if not self.s.broker_url:
            raise ApiError(404, "routers are not enabled")
        if method in ("POST", "PUT"):
            body = router_body(body)
        headers = {"Authorization": f"Bearer {self.s.broker_token}", "X-Router-Owner": ident.user}
        try:
            status, resp = self._fetch(method, f"{self.s.broker_url}/routers/{quote(ident.user, safe='')}",
                                       headers, body if method in ("POST", "PUT") else None, timeout=60)
        except OSError:
            raise ApiError(502, "router service unreachable") from None
        if status in (200, 201) and isinstance(resp, dict):
            return status, {k: resp.get(k) for k in ("name", "tiers", "default")}
        if status == 204:
            return 204, None
        # Broker errors are written for users; anything else (auth, 5xx) stays generic.
        if status in (400, 404, 409) and isinstance(resp, dict) and isinstance(resp.get("error"), str):
            raise ApiError(status, resp["error"][:300])
        if status == 503:
            raise ApiError(503, "router service is busy; retry shortly", retry_after=5)
        LOG.warning("router broker answered HTTP %s", status)
        raise ApiError(502, "router service failed")


# ── MCP (streamable HTTP, JSON responses) ──────────────────────────────────────

MCP_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_TOOLS = [
    {"name": "run_code",
     "description": "Run code in your isolated sandbox (state such as files persists between calls).",
     "inputSchema": {"type": "object", "required": ["code"],
                     "properties": {"code": {"type": "string"},
                                    "language": {"type": "string", "enum": ["python", "shell"]},
                                    "timeout_seconds": {"type": "integer", "minimum": 1}}}},
    {"name": "reset_sandbox", "description": "Discard your sandbox and start a clean one on next run_code.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "memory_set", "description": "Store a text value under a key in your private memory.",
     "inputSchema": {"type": "object", "required": ["key", "value"],
                     "properties": {"key": {"type": "string"}, "value": {"type": "string"},
                                    "ttl_seconds": {"type": "integer", "minimum": 1}}}},
    {"name": "memory_get", "description": "Read a value from your private memory.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {"key": {"type": "string"}}}},
    {"name": "memory_list", "description": "List the keys in your private memory.",
     "inputSchema": {"type": "object", "properties": {}}},
]


class Mcp:
    def __init__(self, sandboxes: Sandboxes, memory: Memory):
        self.sbx = sandboxes
        self.mem = memory

    def handle(self, ident: Identity, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _rpc_error(None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if mid is None:
            return None  # notification
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _rpc_result(mid, {"protocolVersion": asked if asked in MCP_PROTOCOLS else MCP_PROTOCOLS[0],
                                     "capabilities": {"tools": {}},
                                     "serverInfo": {"name": "agent-api", "version": "0.1.0"}})
        if method == "ping":
            return _rpc_result(mid, {})
        if method == "tools/list":
            return _rpc_result(mid, {"tools": MCP_TOOLS})
        if method == "tools/call":
            return _rpc_result(mid, self._call(ident, params.get("name"), params.get("arguments") or {}))
        return _rpc_error(mid, -32601, "method not found")

    def _call(self, ident: Identity, name: Any, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "run_code":
                sid = self.sbx.session(ident)
                out = self.sbx.execute(ident, sid, build_command(args), args.get("timeout_seconds"))
                text = out["stdout"] + (("\n[stderr]\n" + out["stderr"]) if out["stderr"] else "")
                return _tool(text or f"(exit code {out['exit_code']})", out["exit_code"] != 0)
            if name == "reset_sandbox":
                if not self.sbx.s.allow_delete:
                    return _tool("reset is disabled on this platform; your sandbox stays until it expires", True)
                for claim in self.sbx.kube.list_claims(ident.owner, "mcp"):
                    self.sbx.kube.delete_claim(claim["metadata"]["name"])
                return _tool("sandbox reset")
            if name == "memory_set":
                self.mem.kv_put(ident, str(args.get("key", "")), args.get("value"), args.get("ttl_seconds"))
                return _tool("stored")
            if name == "memory_get":
                return _tool(self.mem.kv_get(ident, str(args.get("key", ""))))
            if name == "memory_list":
                return _tool(json.dumps(self.mem.kv_list(ident)))
            return _tool(f"unknown tool {name!r}", True)
        except ApiError as err:
            return _tool(err.message, True)


def _tool(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _rpc_result(mid: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


# ── HTTP server ────────────────────────────────────────────────────────────────


class App:
    def __init__(self, settings: Settings, auth: Authenticator, sandboxes: Sandboxes, memory: Memory,
                 routers: Routers | None = None):
        self.s = settings
        self.routers = routers or Routers(settings)
        self.auth = auth
        self.sbx = sandboxes
        self.mem = memory
        self.mcp = Mcp(sandboxes, memory)
        # Bounds concurrent work; /healthz never waits on it.
        self.gate = threading.BoundedSemaphore(settings.max_inflight)

    def route(self, method: str, path: str, query: dict[str, list[str]], ident: Identity,
              body: Any) -> tuple[int, Any]:
        parts = [p for p in path.split("/") if p]
        if parts == ["mcp"]:
            if method != "POST":
                raise ApiError(405, "use POST")
            if isinstance(body, list):
                replies = [r for r in (self.mcp.handle(ident, m) for m in body) if r is not None]
                return (200, replies) if replies else (202, None)
            reply = self.mcp.handle(ident, body)
            return (200, reply) if reply is not None else (202, None)
        if parts[:2] == ["v1", "whoami"] and method == "GET":
            return 200, {"user": ident.user, "auth_mode": self.s.auth_mode}
        if parts[:2] == ["v1", "sandboxes"]:
            return self._sandboxes(method, parts[2:], ident, body)
        if parts[:3] == ["v1", "memory", "kv"]:
            return self._kv(method, parts[3:], ident, body)
        if parts[:3] == ["v1", "memory", "collections"]:
            return self._vectors(method, parts[3:], ident, body)
        if parts[:2] == ["v1", "routers"]:
            return self._routers(method, parts[2:], ident, body)
        raise ApiError(404, "not found")

    def _routers(self, method: str, rest: list[str], ident: Identity, body: Any) -> tuple[int, Any]:
        # One router per user, so there is no id in the path: it is always the caller's own.
        if rest or method not in ("GET", "POST", "PUT", "DELETE"):
            raise ApiError(404, "not found")
        return self.routers.call(method, ident, body)

    def _sandboxes(self, method: str, rest: list[str], ident: Identity, body: Any) -> tuple[int, Any]:
        if not rest and method == "GET":
            return 200, {"sandboxes": self.sbx.list(ident)}
        if not rest and method == "POST":
            view = self.sbx.create(ident, (body or {}).get("ttl_seconds"))
            return (201 if view["ready"] else 202), view
        if len(rest) == 1 and method == "DELETE":
            self.sbx.delete(ident, rest[0])
            return 204, None
        if len(rest) == 2 and rest[1] == "exec" and method == "POST":
            body = body or {}
            return 200, self.sbx.execute(ident, rest[0], build_command(body), body.get("timeout_seconds"))
        raise ApiError(404, "not found")

    def _kv(self, method: str, rest: list[str], ident: Identity, body: Any) -> tuple[int, Any]:
        if not rest and method == "GET":
            return 200, {"keys": self.mem.kv_list(ident)}
        if len(rest) == 1:
            if method == "PUT":
                body = body or {}
                self.mem.kv_put(ident, rest[0], body.get("value"), body.get("ttl_seconds"))
                return 204, None
            if method == "GET":
                return 200, {"key": rest[0], "value": self.mem.kv_get(ident, rest[0])}
            if method == "DELETE":
                self.mem.kv_delete(ident, rest[0])
                return 204, None
        raise ApiError(404, "not found")

    def _vectors(self, method: str, rest: list[str], ident: Identity, body: Any) -> tuple[int, Any]:
        if not rest and method == "GET":
            return 200, {"collections": self.mem.collections(ident)}
        if len(rest) == 1 and method == "DELETE":
            self.mem.vec_drop(ident, rest[0])
            return 204, None
        if len(rest) == 2 and rest[1] == "documents" and method == "POST":
            docs = (body or {}).get("documents")
            if not isinstance(docs, list) or not 1 <= len(docs) <= 100:
                raise ApiError(400, "documents must be a list of 1..100 items")
            if not all(isinstance(doc, dict) for doc in docs):
                raise ApiError(400, "each document must be an object")
            self.mem.vec_upsert_many(ident, rest[0], docs)
            return 200, {"upserted": len(docs)}
        if len(rest) == 2 and rest[1] == "search" and method == "POST":
            body = body or {}
            return 200, {"results": self.mem.vec_search(ident, rest[0], body.get("embedding"), body.get("k", 5))}
        raise ApiError(404, "not found")


BUSY = json.dumps({"error": "server busy; retry shortly"}).encode()
BUSY_REPLY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nRetry-After: 2\r\n"
              b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(BUSY), BUSY))


class Server(ThreadingHTTPServer):
    """One thread per connection, capped: past the cap a connection gets an instant 503."""

    daemon_threads = True
    request_queue_size = 256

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


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "agent-api"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True  # headers and body go in two writes; Nagle + delayed ACK added ~40 ms
        timeout = app.s.idle_timeout  # idle keep-alive connections give their thread back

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

        def _handle(self, method: str) -> None:
            start = time.monotonic()
            url = urlsplit(self.path)
            user, status = "-", 500
            if url.path == "/healthz" and method == "GET":
                self._send(200, {"status": "ok"})
                return
            if not app.gate.acquire(timeout=app.s.queue_wait):
                self.close_connection = True
                self._send(503, {"error": "server busy; retry shortly"}, retry_after=2)
                LOG.warning(json.dumps({"method": method, "path": url.path, "status": 503, "busy": True}))
                return
            try:
                ident = app.auth.authenticate(self.headers.get("Authorization"))
                user = ident.user
                body = self._body()
                status, payload = app.route(method, url.path, parse_qs(url.query), ident, body)
                self._send(status, payload)
            except ApiError as err:
                status = err.status
                self._send(status, {"error": err.message}, err.retry_after)
            except Exception:  # noqa: BLE001 - never leak internals to the caller
                LOG.exception("request failed")
                status = 500
                self._send(500, {"error": "internal error"})
            finally:
                app.gate.release()
                LOG.info(json.dumps({"user": user, "method": method, "path": url.path, "status": status,
                                     "ms": round((time.monotonic() - start) * 1000)}))

        def _body(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ApiError(400, "bad Content-Length") from None
            # Negative would read to EOF, unbounded.
            if length < 0 or length > app.s.max_body:
                self.close_connection = True
                raise ApiError(413, "request body too large")
            if length == 0:
                return None
            raw = self.rfile.read(length)
            try:
                return json.loads(raw)
            except ValueError:
                raise ApiError(400, "body must be JSON") from None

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
    threading.stack_size(_env_int("THREAD_STACK_BYTES", 1 << 20))
    settings = Settings.from_env()
    kube = Kube(settings.sandbox_namespace)
    app = App(settings, Authenticator(settings), Sandboxes(settings, kube),
              Memory(settings, Redis(settings.redis_host, settings.redis_port, settings.redis_password)))
    server = Server(("0.0.0.0", _env_int("PORT", 8080)), make_handler(app), settings.max_connections)  # nosec B104
    LOG.info("agent-api listening (auth %s)", settings.auth_mode)
    server.serve_forever()


if __name__ == "__main__":
    main()
