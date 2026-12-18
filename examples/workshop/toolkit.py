# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Workshop client for the Agent Toolkit: one URL, one key, models + sandboxes + memory + MCP."""
from __future__ import annotations

import getpass
import json
import os
import pathlib
import re
import socket
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

import certifi
import httpx

_HERE = pathlib.Path(__file__).resolve().parent
_THINK = re.compile(r"<think>.*?</think>\s*", re.S)
# Sized for 50 users on one CPU platform: slow answers are normal, a dead connection is not.
TIMEOUT = httpx.Timeout(180, connect=15)
# TCP keepalive turns a silently dropped connection into an error (then a retry) in ~20 s instead of the 180 s timeout.
_KEEPALIVE = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)] + [
    (socket.IPPROTO_TCP, getattr(socket, name), val)
    for name, val in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)) if hasattr(socket, name)]
# Notebooks hand LangChain our keepalive clients; this stops its spurious proxy-shadowing warning.
os.environ.setdefault("LANGCHAIN_OPENAI_TCP_KEEPALIVE", "0")
GUARD = {"guardrails": ["content_safety"]}  # opt in to the platform's content-safety check per request
BUSY_HINT = ("The platform is busy or a model is slow right now (everyone shares it). "
             "Wait a few seconds and run the cell again; if it keeps failing, tell the instructor.")
# Runs inside a sandbox: sysfs shows the host's sockets and NUMA nodes (runc, not a VM).
_TOPOLOGY_PROBE = r'''
import glob, json, os, re
def cpus(s):
    out = []
    for p in filter(None, s.strip().split(",")):
        lo, _, hi = p.partition("-"); out += range(int(lo), int(hi or lo) + 1)
    return out
rd = lambda p: open(p).read().strip()
info = rd("/proc/cpuinfo")
flags = set(re.search(r"^flags\s*:(.*)$", info, re.M).group(1).split())
numa, pkgs = {}, set()
for path in sorted(glob.glob("/sys/devices/system/node/node[0-9]*"), key=lambda p: int(p.rsplit("node", 1)[1])):
    cores, sibs = [], []
    for c in cpus(rd(path + "/cpulist")):
        t = f"/sys/devices/system/cpu/cpu{c}/topology/"
        pkgs.add(int(rd(t + "physical_package_id")))
        (cores if c == cpus(rd(t + "thread_siblings_list"))[0] else sibs).append(c)
    numa[path.rsplit("node", 1)[1]] = {"cores": cores, "siblings": sibs}
print(json.dumps({"model": re.search(r"^model name\s*:\s*(.*)$", info, re.M).group(1),
                  "sockets": len(pkgs), "numa": numa, "sandbox_cpus": sorted(os.sched_getaffinity(0)),
                  "amx": sorted(f for f in flags if f.startswith("amx")),
                  "flags": sorted(flags & {"hypervisor"})}))
'''


def _load_env_file(path: pathlib.Path) -> None:
    """Read KEY=VALUE lines from toolkit.env; real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _trust_bundle(ca_path: str | None) -> str | None:
    """Public roots + the toolkit CA in one file, so every SDK (httpx, requests, aiohttp) trusts the gateway."""
    if not ca_path:
        return None
    ca = pathlib.Path(ca_path).expanduser()
    if not ca.is_file():
        raise FileNotFoundError(f"TOOLKIT_CA_BUNDLE not found: {ca}")
    # mkstemp: private, unpredictable name, so no other local user can swap the trust file.
    fd, out = tempfile.mkstemp(prefix="toolkit-trust-", suffix=".pem")
    with os.fdopen(fd, "w") as fh:
        fh.write(pathlib.Path(certifi.where()).read_text() + "\n" + ca.read_text())
    os.environ["SSL_CERT_FILE"] = out
    os.environ["REQUESTS_CA_BUNDLE"] = out
    return out


def strip_think(text: str | None) -> str:
    """Qwen3 models may wrap their reasoning in <think> tags; show only the answer."""
    return _THINK.sub("", text or "").strip()


def parse_json(text: str | None) -> Any:
    """JSON from a model reply, tolerating <think> tags, Markdown fences or text around it; None if absent."""
    text = strip_think(text)
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    for candidate in (text, fenced and fenced.group(1), text[text.find("{"):text.rfind("}") + 1]):
        try:
            if candidate:
                return json.loads(candidate)
        except ValueError:
            continue
    return None


async def run_agent(start, what: str = "agent run", attempts: int = 2):
    """Await start() (e.g. lambda: Runner.run(agent, prompt)); retry once on model or load errors, else None."""
    import openai
    from agents.exceptions import InputGuardrailTripwireTriggered, ModelBehaviorError, MaxTurnsExceeded

    for attempt in range(1, attempts + 1):
        try:
            return await start()
        except InputGuardrailTripwireTriggered:
            raise  # a guardrail decision, not a failure
        except (ModelBehaviorError, MaxTurnsExceeded, openai.APITimeoutError, openai.APIConnectionError,
                openai.RateLimitError, openai.InternalServerError, ValueError) as err:
            print(f"[{what}: attempt {attempt} failed: {type(err).__name__}: {str(err)[:200]}]")
    print(f"[{what} gave no result. {BUSY_HINT}]")
    return None


def _install_hint() -> None:
    """In Jupyter, add a plain-words hint under timeout and overload errors (the traceback still shows)."""
    try:
        import openai
        from IPython import get_ipython
    except ImportError:
        return
    ip = get_ipython()
    if ip is None:
        return
    kinds = (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError,
             httpx.TimeoutException, httpx.TransportError)

    def handler(shell, etype, value, tb, tb_offset=None):
        shell.showtraceback((etype, value, tb), tb_offset=tb_offset)
        print(f"\n{etype.__name__}: {BUSY_HINT}")

    ip.set_custom_exc(kinds, handler)


_NUMERIC = re.compile(r"^[-+]?[$]?[\d.,/]+(\s?(µ\$|s|%))?$|^-$")


def table(header: list[str], rows: list[list[Any]]) -> None:
    """Show rows as an HTML table; Markdown would read the "$" in prices as LaTeX math."""
    import html

    from IPython.display import HTML, display

    cells = [[html.escape(str(v)) for v in row] for row in rows]
    right = [bool(cells) and all(_NUMERIC.match(r[i]) for r in cells) for i in range(len(header))]
    style = lambda i: ' style="text-align:right"' if right[i] else ' style="text-align:left"'
    head = "".join(f"<th{style(i)}>{html.escape(h)}</th>" for i, h in enumerate(header))
    body = "".join("<tr>" + "".join(f"<td{style(i)}>{v}</td>" for i, v in enumerate(r)) + "</tr>" for r in cells)
    display(HTML(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"))


class ToolkitError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Toolkit:
    """Everything the workshop needs, configured from TOOLKIT_* variables or toolkit.env."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 ca_bundle: str | None = None, agent_api_url: str | None = None):
        _load_env_file(_HERE / "toolkit.env")
        self.base_url = (base_url or os.environ.get("TOOLKIT_BASE_URL", "")).rstrip("/")
        if not self.base_url:
            raise ToolkitError("Set TOOLKIT_BASE_URL (for example https://agents.<domain>) in toolkit.env")
        # The unified URL serves both; a split install can point the agent API elsewhere.
        self.agent_url = (agent_api_url or os.environ.get("TOOLKIT_AGENT_API_URL") or self.base_url).rstrip("/")
        self.api_key = api_key or os.environ.get("TOOLKIT_API_KEY") or getpass.getpass("Your API key: ")
        self.ca_file = _trust_bundle(ca_bundle or os.environ.get("TOOLKIT_CA_BUNDLE"))
        self.ssl = ssl.create_default_context(cafile=self.ca_file or certifi.where())
        self._headers = {"Authorization": f"Bearer {self.api_key}"}
        self.http = httpx.Client(base_url=self.agent_url, headers=self._headers, timeout=TIMEOUT, transport=self._transport(self.agent_url))
        self.llm = httpx.Client(base_url=self.base_url, headers=self._headers, timeout=TIMEOUT, transport=self._transport())
        self._models: list[str] | None = None
        _install_hint()

    def _transport(self, url: str = "", aio: bool = False, **kw: Any) -> httpx.BaseTransport | httpx.AsyncBaseTransport:
        # An explicit transport skips httpx's proxy env lookup, so apply HTTPS_PROXY/NO_PROXY here.
        host = urllib.parse.urlsplit(url or self.base_url).hostname or ""
        proxy = None if urllib.request.proxy_bypass(host) else urllib.request.getproxies().get("https")
        cls = httpx.AsyncHTTPTransport if aio else httpx.HTTPTransport
        return cls(verify=self.ssl, socket_options=_KEEPALIVE, proxy=proxy, **kw)

    def __repr__(self) -> str:
        return f"Toolkit(base_url={self.base_url!r}, agent_api_url={self.agent_url!r})"

    # ── Models (OpenAI-compatible, served by LiteLLM) ──────────────────────────

    @property
    def openai_base_url(self) -> str:
        return f"{self.base_url}/v1"

    def openai(self):
        from openai import OpenAI
        # max_retries: the SDK backs off and retries 429, 5xx and timeouts by itself.
        return OpenAI(base_url=self.openai_base_url, api_key=self.api_key, max_retries=2,
                      http_client=httpx.Client(timeout=TIMEOUT, transport=self._transport()))

    def http_client(self) -> httpx.Client:
        """An httpx client with the toolkit's timeouts and keepalive, for frameworks that take one (LangChain, CrewAI)."""
        return httpx.Client(timeout=TIMEOUT, transport=self._transport())

    def async_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=TIMEOUT, transport=self._transport(aio=True))

    def async_openai(self):
        from openai import AsyncOpenAI
        return AsyncOpenAI(base_url=self.openai_base_url, api_key=self.api_key, max_retries=2,
                           http_client=httpx.AsyncClient(timeout=TIMEOUT, transport=self._transport(
                               aio=True, limits=httpx.Limits(max_connections=20))))

    def _others_router(self, name: str) -> bool:
        """Personal routers (router-<user>) of other attendees: listed by LiteLLM, but not yours to use."""
        if not name.startswith("router-"):
            return False
        if not hasattr(self, "_my_router"):
            try:
                self._my_router = (self.router() or {}).get("name")
            except ToolkitError:
                self._my_router = None
        return name != self._my_router

    def models(self) -> list[str]:
        if self._models is None:
            names = [m.id for m in self.openai().models.list().data]
            self._models = sorted(n for n in names if not self._others_router(n))
        return self._models

    def model(self, kind: str = "chat") -> str:
        """Pick a model by role: chat (router), tools, small, embed or guard. TOOLKIT_MODEL_<KIND> overrides."""
        override = os.environ.get(f"TOOLKIT_MODEL_{kind.upper()}")
        if override:
            return override
        names = self.models()
        prefs = {
            "chat": ["hybrid-router", "semantic-router", "qwen3-30b", "qwen3-4b"],
            "tools": ["qwen3-30b", "qwen3-4b", "hybrid-router"],
            "small": ["qwen3-4b", "qwen3-0-6b", "qwen3-30b"],
            "embed": ["bge", "embed"],
            "guard": ["guard"],
        }[kind]
        for pref in prefs:
            for name in names:
                if pref in name and (kind == "guard" or "guard" not in name):
                    return name
        raise ToolkitError(f"no {kind} model deployed; available: {names}")

    def model_info(self) -> dict[str, dict[str, Any]]:
        """Per model: type (chat, router, embedding, guard) and notional $ per token (None when unpriced)."""
        out = {}
        for item in self._call("GET", "/v1/model/info", client=self.llm)["data"]:
            name, info = item["model_name"], item.get("model_info") or {}
            if self._others_router(name):
                continue
            params = item.get("litellm_params") or {}
            if info.get("mode") == "embedding":
                kind = "embedding"
            elif "guard" in name:
                kind = "guard"
            elif "router" in name or any("router" in k for k in params):
                kind = "router"
            else:
                kind = "chat"
            out[name] = {"type": kind, "input": info.get("input_cost_per_token"),
                         "output": info.get("output_cost_per_token")}
        return dict(sorted(out.items()))

    def chat_models(self) -> list[str]:
        """Plain chat models (router targets), cheapest first."""
        info = self.model_info()
        chat = [n for n, i in info.items() if i["type"] == "chat"]
        return sorted(chat, key=lambda n: (info[n]["output"] or 0, n))

    def key_info(self) -> dict[str, Any]:
        """Spend and budget of your key; spend lags real calls by up to a minute."""
        info = self._call("GET", "/key/info", client=self.llm)["info"]
        return {k: info.get(k) for k in ("key_alias", "spend", "max_budget", "budget_duration", "budget_reset_at", "model_spend")}

    # ── Your own router (Agent API; complexity tiers -> models) ────────────────

    @staticmethod
    def _router_body(tiers: dict[str, str], default: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"tiers": {k.upper(): v for k, v in tiers.items()}}
        if default:
            body["default"] = default
        return body

    def create_router(self, default: str | None = None, **tiers: str) -> dict[str, Any]:
        """create_router(SIMPLE=m, MEDIUM=m, COMPLEX=m, REASONING=m); call it with model=<returned name>."""
        mine = self._call("POST", "/v1/routers", json=self._router_body(tiers, default))
        self._my_router, self._models = mine.get("name"), None
        return mine

    def update_router(self, default: str | None = None, **tiers: str) -> dict[str, Any]:
        mine = self._call("PUT", "/v1/routers", json=self._router_body(tiers, default))
        self._my_router, self._models = mine.get("name"), None
        return mine

    def router(self) -> dict[str, Any] | None:
        """Your router, or None if you have none (or the platform has no router API)."""
        try:
            return self._call("GET", "/v1/routers")
        except ToolkitError as err:
            if err.status in (404, 405):
                return None
            raise

    def delete_router(self) -> None:
        try:
            self._call("DELETE", "/v1/routers")
        except ToolkitError as err:
            if err.status not in (404, 405):
                raise

    def embed(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        resp = self.openai().embeddings.create(model=model or self.model("embed"), input=texts)
        return [d.embedding for d in resp.data]

    # ── Agent API (sandboxes, memory, MCP) ─────────────────────────────────────

    def _call(self, method: str, path: str, client: httpx.Client | None = None, **kw: Any) -> Any:
        for wait in (1, 2, 4, 0):
            try:
                resp = (client or self.http).request(method, path, **kw)
            except httpx.TimeoutException as err:
                raise ToolkitError(f"{method} {path} timed out ({type(err).__name__}). {BUSY_HINT}") from err
            except httpx.TransportError as err:
                raise ToolkitError(f"{method} {path} could not connect ({err}). {BUSY_HINT}") from err
            # Busy, restarting or still starting: retry when safe (Retry-After means no work was done yet).
            hinted = "Retry-After" in resp.headers
            code = resp.status_code
            # A quota 429 (no Retry-After, "limit reached") will not clear by waiting.
            if wait and (code == 429 and (hinted or "limit reached" not in resp.text)
                         or code in (502, 503) and (method != "POST" or hinted) or code == 409 and hinted):
                time.sleep(float(resp.headers.get("Retry-After") or wait))
                continue
            break
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("error", resp.text)
            except ValueError:
                msg = resp.text
            raise ToolkitError(f"{method} {path} -> HTTP {resp.status_code}: {msg}", resp.status_code)
        return resp.json() if resp.content else None

    def whoami(self) -> dict[str, Any]:
        return self._call("GET", "/v1/whoami")

    def sandboxes(self) -> list[dict[str, Any]]:
        return self._call("GET", "/v1/sandboxes")["sandboxes"]

    def sandbox(self, ttl_seconds: int | None = None) -> "Sandbox":
        body = {} if ttl_seconds is None else {"ttl_seconds": ttl_seconds}
        return Sandbox(self, self._call("POST", "/v1/sandboxes", json=body))

    @staticmethod
    def _expires(item: dict[str, Any]) -> float:
        exp = item.get("expires_at") or ""
        # No expiry yet: the server starts the TTL once the sandbox is ready.
        return datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() if exp else float("inf")

    def workspace(self, ttl_seconds: int = 14400) -> "Sandbox":
        """Your one sandbox for the whole workshop: the existing one if you have it, else a new one."""
        for attempt in range(2):
            # Prefer a ready API sandbox that lives longest; never create a second (the limit is one per user).
            items = sorted(self.sandboxes(), key=lambda i: (i.get("purpose") == "api", bool(i.get("ready")),
                                                            self._expires(i)), reverse=True)
            if items:
                return Sandbox(self, items[0], workspace=True)
            try:
                return Sandbox(self, self._call("POST", "/v1/sandboxes", json={"ttl_seconds": ttl_seconds}),
                               workspace=True)
            except ToolkitError as err:
                if err.status != 429 or attempt:  # 429 here: another cell created it meanwhile, so list again
                    raise
        raise ToolkitError("no workspace sandbox available")

    def delete_sandboxes(self) -> int:
        """Remove all your sandboxes, where the platform allows it (this workshop does not: they expire on their own)."""
        items = self.sandboxes()
        for item in items:
            try:
                self._call("DELETE", f"/v1/sandboxes/{item['id']}")
            except ToolkitError as err:
                if err.status != 403:
                    raise
                print(f"not deleted: {err}")
                return 0
        return len(items)

    def host_topology(self) -> dict[str, Any]:
        """CPU model, AMX and NUMA layout of the host, read inside your workspace sandbox."""
        return json.loads(self.workspace().run(_TOPOLOGY_PROBE))  # reuse: a new pod per read is slow

    def kv_set(self, key: str, value: str, ttl_seconds: int | None = None) -> None:
        body: dict[str, Any] = {"value": value}
        if ttl_seconds:
            body["ttl_seconds"] = ttl_seconds
        self._call("PUT", f"/v1/memory/kv/{key}", json=body)

    def kv_get(self, key: str) -> str:
        return self._call("GET", f"/v1/memory/kv/{key}")["value"]

    def kv_list(self) -> list[str]:
        return self._call("GET", "/v1/memory/kv")["keys"]

    def kv_delete(self, key: str) -> None:
        self._call("DELETE", f"/v1/memory/kv/{key}")

    def collections(self) -> list[str]:
        return self._call("GET", "/v1/memory/collections")["collections"]

    def add_documents(self, collection: str, docs: list[dict[str, Any]]) -> int:
        """docs: [{id, text, metadata?}]; embeddings are computed here with the embedding model."""
        vectors = self.embed([d["text"] for d in docs])
        payload = [{**d, "embedding": v} for d, v in zip(docs, vectors)]
        total = 0
        for i in range(0, len(payload), 100):
            total += self._call("POST", f"/v1/memory/collections/{collection}/documents",
                                json={"documents": payload[i:i + 100]})["upserted"]
        return total

    def search(self, collection: str, query: str, k: int = 3) -> list[dict[str, Any]]:
        """Nearest documents; score is cosine distance, so lower means closer."""
        return self._call("POST", f"/v1/memory/collections/{collection}/search",
                          json={"embedding": self.embed([query])[0], "k": k})["results"]

    def drop_collection(self, collection: str) -> None:
        self._call("DELETE", f"/v1/memory/collections/{collection}")

    @property
    def mcp_url(self) -> str:
        return f"{self.agent_url}/mcp"

    @property
    def auth_headers(self) -> dict[str, str]:
        return dict(self._headers)

    def mcp(self, method: str, params: dict[str, Any] | None = None, rid: int = 1) -> Any:
        """One raw JSON-RPC call to the MCP endpoint."""
        reply = self._call("POST", "/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method,
                                                  "params": params or {}},
                           headers={"Accept": "application/json, text/event-stream"})
        if "error" in reply:
            raise ToolkitError(f"MCP {method}: {reply['error']}")
        return reply["result"]


class Sandbox:
    """A private, network-isolated Python/shell box; files and state persist until it expires."""

    def __init__(self, tk: Toolkit, info: dict[str, Any], workspace: bool = False):
        self.tk = tk
        self.id = info["id"]
        self.info = info
        self.workspace = workspace

    def __repr__(self) -> str:
        return f"Sandbox(id={self.id!r}, expires_at={self.info.get('expires_at')!r})"

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.delete()

    def exec(self, code: str, language: str = "python", timeout_seconds: int = 60) -> dict[str, Any]:
        body = {"code": code, "language": language, "timeout_seconds": timeout_seconds}
        wait = httpx.Timeout(timeout_seconds + 90, connect=15)  # run time plus queueing and sandbox start
        try:
            return self.tk._call("POST", f"/v1/sandboxes/{self.id}/exec", json=body, timeout=wait)
        except ToolkitError as err:
            # The workspace expired or vanished: heal once via workspace() (never for sandboxes you created).
            if not self.workspace or err.status not in (404, 410):
                raise
            old = self.id
            fresh = self.tk.workspace()
            self.id, self.info = fresh.id, fresh.info
            print(f"[workspace {old} is gone (HTTP {err.status}); continuing in {self.id}, files from before are not there]")
            return self.tk._call("POST", f"/v1/sandboxes/{self.id}/exec", json=body, timeout=wait)

    def run(self, code: str, language: str = "python", timeout_seconds: int = 60) -> str:
        """Run code and return stdout; raise with stderr when it fails."""
        out = self.exec(code, language, timeout_seconds)
        if out["exit_code"] != 0:
            raise ToolkitError(f"exit {out['exit_code']}: {out['stderr'] or out['stdout']}")
        return out["stdout"]

    def shell(self, command: str, timeout_seconds: int = 60) -> str:
        return self.run(command, "shell", timeout_seconds)

    def delete(self) -> None:
        try:
            self.tk._call("DELETE", f"/v1/sandboxes/{self.id}")
        except ToolkitError as err:
            if err.status == 403:  # this platform keeps sandboxes until their TTL ends
                print(f"not deleted: {err}")
            elif err.status != 404:
                raise
