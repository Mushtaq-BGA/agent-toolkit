"""Shared helpers for the Intel Agent Toolkit workshop modules."""

import os
import ssl
import httpx
import redis
from dotenv import load_dotenv


def show_panel(title: str, content: str | list[str], accent: str = "#38bdf8", max_height: int = 340) -> None:
    """Render a clean, highlighted, scrollable output window in Jupyter (falls back to print)."""
    import html

    body = "\n".join(content) if isinstance(content, list) else str(content)
    try:
        from IPython import get_ipython
        from IPython.display import HTML, display

        if get_ipython() is None:
            raise RuntimeError("Not in IPython")
        card = (
            f'<div style="font-family:var(--vscode-font-family, system-ui,-apple-system,sans-serif);'
            f'background:var(--vscode-editorWidget-background, var(--jp-layout-color1, rgba(127,127,127,0.06)));'
            f'color:var(--vscode-editor-foreground, var(--jp-ui-font-color1, inherit));'
            f'border:1px solid var(--vscode-panel-border, var(--jp-border-color2, rgba(127,127,127,0.25)));'
            f'border-left:4px solid {accent};border-radius:6px;margin:6px 0;overflow:hidden;">'
            f'<div style="background:var(--vscode-editorGroupHeader-tabsBackground, var(--jp-layout-color2, rgba(127,127,127,0.1)));'
            f'padding:7px 12px;font-size:12px;font-weight:600;color:{accent};'
            f'border-bottom:1px solid var(--vscode-panel-border, var(--jp-border-color2, rgba(127,127,127,0.2)));">'
            f'{html.escape(title)}</div>'
            f'<pre style="margin:0;padding:10px 12px;font-family:var(--vscode-editor-font-family, ui-monospace,SFMono-Regular,Menlo,monospace);'
            f'font-size:12.5px;line-height:1.5;white-space:pre-wrap;word-break:break-word;'
            f'max-height:{max_height}px;overflow-y:auto;background:transparent;color:inherit;">{html.escape(body)}</pre>'
            f'</div>'
        )
        display(HTML(card))
    except Exception:
        print(f"=== {title} ===\n{body}")


def load_workshop_env(env_file: str | None = None) -> str:
    """Load participant credentials from WORKSHOP_ENV_FILE, a local *.env file, or ../workshop-users."""
    import glob

    nb_dir = os.path.dirname(os.path.abspath(__file__))
    target = env_file or os.environ.get("WORKSHOP_ENV_FILE")
    candidates: list[str] = []
    if target:
        candidates.extend([target, os.path.join(nb_dir, target), os.path.join(nb_dir, "..", "workshop-users", os.path.basename(target))])
    else:
        candidates.extend(sorted(glob.glob("user*.env")) or sorted(glob.glob("*.env")))
        candidates.extend(sorted(glob.glob(os.path.join(nb_dir, "user*.env"))) or sorted(glob.glob(os.path.join(nb_dir, "*.env"))))
        candidates.append(os.path.join(nb_dir, "..", "workshop-users", "user01.env"))
    resolved = next((p for p in candidates if os.path.isfile(p)), None)
    if resolved is None:
        raise FileNotFoundError(
            "No credentials .env file found. Place your assigned userXX.env in this folder (or set WORKSHOP_ENV_FILE)."
        )
    load_dotenv(resolved, override=True)
    os.environ["WORKSHOP_ENV_FILE"] = os.path.basename(resolved)
    return os.environ["WORKSHOP_ENV_FILE"]


def _resolve_tls_verify(verify_tls: bool | str | None) -> bool | str:
    if verify_tls is not None:
        return verify_tls
    ca_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gateway-ca.crt")
    if os.path.exists(ca_path):
        return ca_path
    return os.environ.get("SSL_CERT_FILE") or False


def get_http_client(verify_tls: bool | str | None = None, timeout: float = 120.0) -> httpx.Client:
    verify = _resolve_tls_verify(verify_tls)
    transport = httpx.HTTPTransport(verify=verify, retries=2)
    return httpx.Client(
        verify=verify,
        timeout=timeout,
        trust_env=False,
        transport=transport,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


def get_redis_client(verify_tls: bool | str | None = None) -> redis.Redis:
    verify = _resolve_tls_verify(verify_tls)
    ca_certs = verify if isinstance(verify, str) else None
    return redis.from_url(
        os.environ["REDIS_URL"],
        ssl_cert_reqs=ssl.CERT_REQUIRED if verify else ssl.CERT_NONE,
        ssl_ca_certs=ca_certs,
        decode_responses=True,
        socket_connect_timeout=30,
        socket_timeout=30,
        retry_on_timeout=True,
    )


_JWT_CACHE: dict[str, tuple[str, float]] = {}


def get_keycloak_jwt(verify_tls: bool | str | None = None) -> str:
    """Exchange workshop username/password for a short-lived Keycloak JWT (cached per user)."""
    import time

    user = os.environ["KEYCLOAK_USERNAME"]
    cached = _JWT_CACHE.get(user)
    if cached and time.time() < cached[1]:
        return cached[0]
    with httpx.Client(verify=_resolve_tls_verify(verify_tls), timeout=30.0, trust_env=False) as hc:
        resp = hc.post(
            os.environ["KEYCLOAK_TOKEN_URL"],
            data={
                "client_id": os.environ["KEYCLOAK_CLIENT_ID"],
                "grant_type": "password",
                "username": user,
                "password": os.environ["KEYCLOAK_PASSWORD"],
            },
        )
    resp.raise_for_status()
    data = resp.json()
    token = data["access_token"]
    ttl = max(int(data.get("expires_in", 60)) - 15, 10)
    _JWT_CACHE[user] = (token, time.time() + ttl)
    return token


class _RemoteCommandResult:
    def __init__(self, data: dict):
        self.stdout = data.get("stdout", "")
        self.stderr = data.get("stderr", "")
        self.exit_code = data.get("exit_code", 0)


class _RemoteCommands:
    def __init__(self, sandbox: "_RemoteSandbox"):
        self._sb = sandbox

    def run(self, command: str) -> _RemoteCommandResult:
        import time

        for attempt in range(4):
            r = self._sb._hc.post(
                f"{self._sb._url}/execute",
                json={"command": command},
                headers={
                    "Authorization": f"Bearer {self._sb._jwt}",
                    "X-Sandbox-ID": self._sb.sandbox_id,
                    "X-Sandbox-Namespace": self._sb.namespace,
                    "X-Sandbox-Port": "8888",
                },
            )
            if r.status_code == 502 and attempt < 3:
                time.sleep(1.0)
                continue
            r.raise_for_status()
            return _RemoteCommandResult(r.json())


class _RemoteSandbox:
    """Zero-kubeconfig Agent Sandbox handle using a pre-claimed sandbox or workshop-claim-proxy."""
    def __init__(self, base_url: str, jwt_token: str, claim_name: str, sandbox_id: str, namespace: str, verify_tls: bool, persistent: bool = False):
        self._url = base_url.rstrip("/")
        self._jwt = jwt_token
        self._claim_name = claim_name
        self._persistent = persistent
        self.sandbox_id = sandbox_id
        self.namespace = namespace
        self._hc = get_http_client(verify_tls=verify_tls, timeout=180.0)
        self.commands = _RemoteCommands(self)

    def terminate(self) -> None:
        try:
            if not self._persistent and self._claim_name:
                self._hc.delete(
                    f"{self._url}/workshop/sandboxes/{self._claim_name}",
                    headers={"Authorization": f"Bearer {self._jwt}"},
                )
        finally:
            self._hc.close()


def create_user_sandbox(
    warmpool: str = "python-pool",
    namespace: str = "agent-sandbox-system",
    verify_tls: bool | str | None = None,
):
    """Connect to the user's pre-claimed Agent Sandbox (from SANDBOX_ID) with zero kubeconfig."""
    jwt_token = get_keycloak_jwt(verify_tls=verify_tls)
    base_url = os.environ["SANDBOX_URL"].rstrip("/")
    preclaimed_id = os.environ.get("SANDBOX_ID", "").strip()
    if preclaimed_id:
        return _RemoteSandbox(
            base_url=base_url,
            jwt_token=jwt_token,
            claim_name="",
            sandbox_id=preclaimed_id,
            namespace=os.environ.get("SANDBOX_NAMESPACE", namespace),
            verify_tls=verify_tls,
            persistent=True,
        )
    with get_http_client(verify_tls=verify_tls, timeout=150.0) as hc:
        r = hc.post(
            f"{base_url}/workshop/sandboxes",
            json={"warmpool": warmpool, "namespace": namespace},
            headers={"Authorization": f"Bearer {jwt_token}"},
        )
        r.raise_for_status()
        info = r.json()
    return _RemoteSandbox(
        base_url=base_url,
        jwt_token=jwt_token,
        claim_name=info["claim_name"],
        sandbox_id=info["sandbox_id"],
        namespace=info["namespace"],
        verify_tls=verify_tls,
    )


def animate_hybrid_router_distribution(client, prompts, model: str = "hybrid-router", max_tokens: int = 96) -> None:
    """Stream prompts through hybrid-router and render a 3-stage animated request-flow dashboard."""
    import html
    import time
    from collections import Counter
    from IPython.display import HTML, display

    tier_meta = {
        "SIMPLE":    {"label": "Tier-1 · SIMPLE",    "color": "#22c55e", "target": "xeon_slm",   "model": "Xeon SLM (qwen3-4b)",      "host": "INTEL® XEON® CPU"},
        "MEDIUM":    {"label": "Tier-2 · MEDIUM",    "color": "#38bdf8", "target": "xeon_slm",   "model": "Xeon SLM (qwen3-4b)",      "host": "INTEL® XEON® CPU"},
        "COMPLEX":   {"label": "Tier-3 · COMPLEX",   "color": "#f59e0b", "target": "xeon_moe",   "model": "Xeon MoE (qwen3-30b-a3b)", "host": "INTEL® XEON® CPU"},
        "REASONING": {"label": "Tier-4 · REASONING", "color": "#a855f7", "target": "frontier",   "model": "Large / XPU / Cloud",      "host": "XPU / CLOUD"},
    }
    target_cards = [
        ("xeon_slm", "Tier 1–2 · Xeon SLM",  "qwen3-4b",      "INTEL® XEON® CPU", "#22c55e"),
        ("xeon_moe", "Tier 3 · Xeon MoE",    "qwen3-30b-a3b", "INTEL® XEON® CPU", "#f59e0b"),
        ("frontier", "Tier 4 · Escalation",  "XPU / Cloud",   "GPU / FRONTIER",   "#a855f7"),
    ]

    tier_counts = Counter()
    target_counts = Counter()
    recent_log = []
    total_tokens = 0
    total_latency = 0.0
    routed_cost = 0.0
    baseline_cost = 0.0
    handle = display(HTML("<i>Initializing Hybrid Router request flow...</i>"), display_id=True)

    def _render(active_tier: str, active_prompt: str, done: int, total: int, status_text: str) -> HTML:
        meta = tier_meta[active_tier]
        active_col = meta["color"]
        active_target = meta["target"]

        incoming_html = "".join(
            f'<div style="font-size:11px;padding:5px 8px;margin:4px 0;border-radius:6px;background:#1e293b;'
            f'border-left:3px solid {tier_meta[t]["color"]};opacity:{0.95 if i == len(recent_log)-1 else 0.65};">'
            f'<span style="color:{tier_meta[t]["color"]};font-weight:700;">{t}</span> · {html.escape(p[:38])}…</div>'
            for i, (t, p, _, _) in enumerate(recent_log[-4:])
        ) or '<div style="font-size:11px;color:#64748b;">Waiting for queries...</div>'

        cards_html = ""
        for tid, title, mname, host, col in target_cards:
            cnt = target_counts[tid]
            is_active = (tid == active_target and done > 0)
            border = f"2px solid {col}" if is_active else "1px solid #334155"
            shadow = f"box-shadow:0 0 14px {col}44;" if is_active else ""
            pct = int((cnt / max(done, 1)) * 100)
            cards_html += (
                f'<div style="background:#1e293b;border:{border};{shadow}border-radius:8px;padding:8px 10px;margin-bottom:8px;transition:all 0.3s ease;">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                f'<span style="font-size:10px;font-weight:700;color:{col};letter-spacing:0.5px;">{host}</span>'
                f'<span style="font-size:11px;font-weight:700;color:#f8fafc;">{cnt} reqs ({pct}%)</span></div>'
                f'<div style="font-size:12px;font-weight:600;margin:2px 0;">{title} <code style="color:#94a3b8;font-size:11px;">{mname}</code></div>'
                f'<div style="background:#0f172a;border-radius:4px;height:6px;overflow:hidden;margin-top:4px;">'
                f'<div style="width:{int((cnt / max(total, 1)) * 100)}%;background:{col};height:100%;transition:width 0.35s ease;"></div>'
                f'</div></div>'
            )

        xeon_reqs = target_counts["xeon_slm"] + target_counts["xeon_moe"]
        cloud_reqs = target_counts["frontier"]
        xeon_pct = int((xeon_reqs / max(done, 1)) * 100)
        saved_pct = (1 - routed_cost / max(baseline_cost, 1e-9)) * 100 if baseline_cost else 0.0
        avg_lat = total_latency / max(done, 1)

        return HTML(
            f'<div style="font-family:system-ui,-apple-system,sans-serif;background:#0b1120;color:#e2e8f0;padding:16px;border-radius:12px;border:1px solid #334155;">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">'
            f'<div style="font-size:15px;font-weight:700;">⚡ Hybrid Router — Live Request Flow ({done}/{total})</div>'
            f'<div style="font-size:11px;padding:3px 10px;border-radius:999px;background:#1e293b;color:{active_col};border:1px solid {active_col}55;">{status_text}</div>'
            f'</div>'
            f'<div style="display:grid;grid-template-columns:1.1fr 0.85fr 1.25fr;gap:12px;align-items:center;">'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:10px;min-height:190px;">'
            f'<div style="font-size:10px;font-weight:700;color:#94a3b8;letter-spacing:0.6px;margin-bottom:6px;">1. INCOMING QUERIES</div>'
            f'<div style="font-size:11px;padding:6px 8px;border-radius:6px;background:#1e293b;border:1px solid {active_col};margin-bottom:8px;">'
            f'<div style="color:{active_col};font-weight:700;font-size:10px;">CURRENT PROMPT</div>{html.escape(active_prompt[:55])}</div>'
            f'{incoming_html}</div>'
            f'<div style="text-align:center;background:#0f172a;border:1px solid {active_col}88;border-radius:10px;padding:12px;">'
            f'<div style="font-size:10px;font-weight:700;color:#94a3b8;letter-spacing:0.6px;">2. HYBRID ROUTER</div>'
            f'<div style="font-size:22px;margin:6px 0;">🔀</div>'
            f'<div style="font-size:12px;font-weight:700;color:{active_col};">{meta["label"]}</div>'
            f'<div style="font-size:10px;color:#94a3b8;margin-top:4px;">Rules Classifier + MAB</div>'
            f'<div style="margin-top:8px;font-size:14px;color:{active_col};font-weight:700;">━━▶</div></div>'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:10px;">'
            f'<div style="font-size:10px;font-weight:700;color:#94a3b8;letter-spacing:0.6px;margin-bottom:6px;">3. TARGET MODELS</div>'
            f'{cards_html}</div></div>'
            f'<div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px;">'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px 10px;">'
            f'<div style="font-size:10px;color:#94a3b8;">ROUTED TO XEON (CPU)</div>'
            f'<div style="font-size:16px;font-weight:700;color:#22c55e;">{xeon_reqs}/{done} ({xeon_pct}%)</div></div>'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px 10px;">'
            f'<div style="font-size:10px;color:#94a3b8;">TIER-4 ESCALATION</div>'
            f'<div style="font-size:16px;font-weight:700;color:#a855f7;">{cloud_reqs}/{done}</div></div>'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px 10px;">'
            f'<div style="font-size:10px;color:#94a3b8;">AVG LATENCY · TOKENS</div>'
            f'<div style="font-size:16px;font-weight:700;color:#38bdf8;">{avg_lat:.2f}s · {total_tokens}</div></div>'
            f'<div style="background:#0f172a;border:1px solid #1e293b;border-radius:8px;padding:8px 10px;">'
            f'<div style="font-size:10px;color:#94a3b8;">EST. COST SAVED</div>'
            f'<div style="font-size:16px;font-weight:700;color:#f59e0b;">{saved_pct:.1f}%</div></div>'
            f'</div></div>'
        )

    for idx, (tier, prompt) in enumerate(prompts, 1):
        if handle is not None:
            handle.update(_render(tier, prompt, idx - 1, len(prompts), f"Routing {tier}…"))
        t0 = time.perf_counter()
        raw = client.chat.completions.with_raw_response.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
        )
        dt = time.perf_counter() - t0
        r = raw.parse()
        toks = (r.usage.total_tokens if r.usage else 60)
        total_tokens += toks
        total_latency += dt
        target_id = tier_meta[tier]["target"]
        unit_cost = 3.00 if target_id == "frontier" else 0.05
        routed_cost += (toks / 1_000_000) * unit_cost
        baseline_cost += (toks / 1_000_000) * 3.00

        tier_counts[tier] += 1
        target_counts[target_id] += 1
        recent_log.append((tier, prompt, dt, toks))
        status_msg = f"Completed {idx}/{len(prompts)}" if idx == len(prompts) else f"Dispatched → {tier_meta[tier]['model']}"
        if handle is not None:
            handle.update(_render(tier, prompt, idx, len(prompts), status_msg))
    if handle is None:
        print(f"Hybrid Router Flow: {len(prompts)}/{len(prompts)} completed.")


def launch_agent_chat(langgraph_app=None, crew_llm=None) -> None:
    """Display an interactive notebook chat widget for LangGraph (Code + Sandbox) and CrewAI."""
    import ipywidgets as widgets
    from IPython.display import display

    options = []
    if langgraph_app is not None:
        options.append("LangGraph (Code + Agent Sandbox)")
    if crew_llm is not None:
        options.append("CrewAI (Researcher -> Architect)")
    if not options:
        raise ValueError("Provide at least one of langgraph_app or crew_llm.")

    mode = widgets.Dropdown(options=options, description="Agent:")
    prompt_box = widgets.Text(
        placeholder="Ask LangGraph to write & run Python, or ask CrewAI a question...",
        layout=widgets.Layout(width="75%"),
    )
    send_btn = widgets.Button(description="Send", button_style="primary")
    out = widgets.Output(layout=widgets.Layout(border="1px solid #334155", padding="8px", max_height="380px", overflow_y="auto"))

    def _run_turn(_=None):
        q = prompt_box.value.strip()
        if not q:
            return
        prompt_box.value = ""
        with out:
            print(f"\nYou [{mode.value}]: {q}")
            if mode.value.startswith("LangGraph"):
                res = langgraph_app.invoke({"task": q, "code": "", "output": ""})
                print(f"Generated code:\n{res['code']}\n")
                print(f"Sandbox output:\n{res['output'].strip()}")
            else:
                from crewai import Agent, Task, Crew
                researcher = Agent(role="Xeon AI Researcher", goal="Answer accurately and concisely", backstory="Expert in Xeon AI, Kubernetes, and agentic systems.", llm=crew_llm)
                architect = Agent(role="AI Platform Architect", goal="Turn findings into a clear, actionable answer", backstory="Expert in LiteLLM, Redis, pgvector, and Agent Sandbox.", llm=crew_llm)
                t1 = Task(description=q, expected_output="Concise technical findings.", agent=researcher)
                t2 = Task(description="Synthesize a clear final response for the user.", expected_output="Clear final response.", agent=architect, context=[t1])
                print(Crew(agents=[researcher, architect], tasks=[t1, t2], verbose=False).kickoff())

    send_btn.on_click(_run_turn)
    prompt_box.on_submit(_run_turn)
    display(widgets.VBox([mode, widgets.HBox([prompt_box, send_btn]), out]))
