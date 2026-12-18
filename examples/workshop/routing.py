# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Send agent-style prompts to a model or router, track notional cost, and animate where each one lands."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

from IPython.display import display
from toolkit import strip_think, table

PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]
INK, INK_2, GRID = "#1d1d1f", "#6e6e73", "#e8e8ed"
NO_CACHE = {"cache": {"no-cache": True}}  # cache hits cost 0 and would skew the comparison

# Typical steps inside an agent run, from trivial to hard.
AGENT_STEPS = [
    ("greeting", "Hi there!"),
    ("intent", "Classify the intent of this message as one of billing, shipping, technical, other: "
               "'My parcel still has not arrived.' Answer with one word."),
    ("extract", "Extract the name, date and amount as JSON from: 'Invoice for Ana Lopez, 3 March 2026, total 412.50 EUR.'"),
    ("yes/no", "Is 17 a prime number? Answer yes or no."),
    ("format", "Turn this into a bullet list: apples, pears, plums, cherries."),
    ("translate", "Translate to French: 'The meeting is moved to Friday.'"),
    ("summary", "Summarise in two sentences: Intel Xeon 6 processors add more cores, faster memory and AMX "
                "matrix engines, so AI inference can run on the same servers as the rest of the application."),
    ("SQL", "Write a SQL query that returns the top 5 customers by total order value in 2025, "
            "joining the orders and customers tables, and explain each clause."),
    ("plan", "Plan the steps an agent should take to book a 3-day team offsite for 12 people within a budget, "
             "including which tools it needs and how it should handle a hotel that is fully booked."),
    ("code", "Write a Python function that merges overlapping time intervals, reason about edge cases, "
             "and state its time and space complexity."),
    ("reasoning", "A bat and a ball cost $1.10 in total. The bat costs $1.00 more than the ball. "
                  "Work out the price of the ball step by step and explain why the intuitive answer is wrong."),
    ("debug", "This Python code raises 'RuntimeError: dictionary changed size during iteration': "
              "for k in d: if d[k] is None: del d[k]. Explain why and give two correct fixes."),
]


def short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


MAX_PROMPTS = 20  # keeps the animation readable and the run under a minute


def steps_from(prompts: list) -> list[tuple[str, str]]:
    """Plain strings or (label, prompt) pairs -> unique (label, prompt) steps; a string is labelled by its start."""
    steps, seen = [], set()
    for p in prompts[:MAX_PROMPTS]:
        label, text = p if isinstance(p, (tuple, list)) else (short(str(p), 18), p)
        label, text = str(label).strip() or "prompt", str(text).strip()
        if not text:
            continue
        base, n = label, 2
        while label in seen:  # labels key the comparison in section 7
            label, n = f"{base} {n}", n + 1
        seen.add(label)
        steps.append((label, text))
    if len(prompts) > MAX_PROMPTS:
        print(f"using the first {MAX_PROMPTS} of {len(prompts)} prompts")
    return steps


@dataclass
class Result:
    label: str
    served: str
    seconds: float
    tokens_in: int
    tokens_out: int
    cost: float
    answer: str
    tier: str | None = None
    score: float | None = None
    cause: str | None = None


def served_model(headers: Any) -> str:
    """x-litellm-model-name carries a provider prefix (openai/qwen3-4b)."""
    return (headers.get("x-litellm-model-name") or "?").split("/", 1)[-1]


def price(prices: dict[str, dict[str, Any]], model: str, tokens_in: int, tokens_out: int) -> float:
    info = prices.get(model) or {}
    return tokens_in * (info.get("input") or 0) + tokens_out * (info.get("output") or 0)


def cost_tag(prices: dict[str, dict[str, Any]], model: str) -> str:
    """Demo framing: an unpriced model is self-hosted and free, a priced one stands in for a paid API."""
    info = prices.get(model) or {}
    return "paid API" if (info.get("input") or info.get("output")) else "self-hosted, free"


def send(client: Any, model: str, label: str, prompt: str, prices: dict, max_tokens: int = 64) -> Result:
    """One non-streaming, uncached call; cost from x-litellm-response-cost, else tokens x price.
    64 tokens is enough to compare costs: the router picks the model from the prompt, not the answer."""
    t0 = time.perf_counter()
    raw = client.chat.completions.with_raw_response.create(
        model=model, messages=[{"role": "user", "content": prompt}], max_tokens=max_tokens, extra_body=NO_CACHE)
    reply, h = raw.parse(), raw.headers
    served = served_model(h)
    usage = reply.usage
    cost = h.get("x-litellm-response-cost")
    score = h.get("x-litellm-complexity-router-score")
    return Result(label, served, time.perf_counter() - t0, usage.prompt_tokens, usage.completion_tokens,
                  float(cost) if cost else price(prices, served, usage.prompt_tokens, usage.completion_tokens),
                  strip_think(reply.choices[0].message.content),
                  h.get("x-litellm-complexity-router-tier"), float(score) if score else None,
                  h.get("x-litellm-complexity-router-cause"))


def wait_ready(client: Any, model: str, timeout: float = 90) -> float:
    """A new router reaches every LiteLLM replica within seconds; retry a 1-token call until it answers."""
    import openai
    t0 = time.perf_counter()
    while True:
        try:
            client.chat.completions.create(model=model, messages=[{"role": "user", "content": "ping"}],
                                           max_tokens=1, extra_body=NO_CACHE)
            return time.perf_counter() - t0
        except (openai.BadRequestError, openai.NotFoundError):
            if time.perf_counter() - t0 > timeout:
                raise
            time.sleep(3)


def micro(dollars: float) -> str:
    return f"{dollars * 1e6:,.1f} µ$"


class RouteRace:
    """Flow view: queued prompts on the left, the router bar in the middle, model boxes on the right,
    each prompt travelling through the bar to the model that answered it; plus a running cost panel."""

    QX, BAR_X, BAR_W, BOX_X, BOX_W, MID = 2.3, 4.8, 0.45, 7.2, 2.7, 0.5

    def __init__(self, lanes: list[str], prices: dict, title: str, name: str = "routed", frames: int = 6,
                 steps=AGENT_STEPS):
        self.lanes, self.prices, self.title, self.frames = list(lanes), prices, title, frames
        self.name = name
        self.color = {m: PALETTE[i % len(PALETTE)] for i, m in enumerate(self.lanes)}
        self.small, self.large = lanes[0], lanes[-1]
        self.labels = [label for label, _ in steps]
        self.gone: set[str] = set()  # routed or failed, so no longer queued
        self.results: list[Result] = []
        self.last: Result | None = None
        self.fig, (self.ax, self.cx) = plt.subplots(
            1, 2, figsize=(13, 5), gridspec_kw={"width_ratios": [3, 1.25]}, dpi=90)
        self.fig.subplots_adjust(left=0.01, right=0.98, top=0.88, bottom=0.08, wspace=0.08)
        plt.close(self.fig)  # shown only through the display handle, not again at cell end
        self.handle = display(self.fig, display_id=True)

    def costs(self) -> dict[str, float]:
        rs = self.results
        return {"router": sum(r.cost for r in rs),
                "large": sum(price(self.prices, self.large, r.tokens_in, r.tokens_out) for r in rs),
                "small": sum(price(self.prices, self.small, r.tokens_in, r.tokens_out) for r in rs)}

    def _box_y(self, model: str) -> float:
        if model not in self.lanes:  # a fallback or unexpected model still gets its own box
            self.lanes.append(model)
            self.color[model] = PALETTE[(len(self.lanes) - 1) % len(PALETTE)]
        n, i = len(self.lanes), self.lanes.index(model)
        return self.MID if n == 1 else 0.8 - i * 0.6 / (n - 1)

    def _flow(self, moving: tuple[str, float, float] | None, active: str | None) -> None:
        ax, bar_l, bar_r = self.ax, self.BAR_X - self.BAR_W / 2, self.BAR_X + self.BAR_W / 2
        ax.clear()
        ax.set_xlim(0, 10); ax.set_ylim(0, 1); ax.axis("off")
        # Left: prompts still waiting, in send order.
        queued = [lb for lb in self.labels if lb not in self.gone and (not moving or lb != moving[0])]
        ax.text(1.2, 0.92, f"requests ({len(queued)} waiting)", ha="center", color=INK_2, fontsize=9)
        for k, lb in enumerate(queued[:11]):
            ax.text(1.2, 0.85 - k * 0.07, lb, ha="center", va="center", fontsize=8.5, color=INK,
                    bbox={"boxstyle": "round,pad=0.3", "fc": "white", "ec": GRID})
        if len(queued) > 11:
            ax.text(1.2, 0.85 - 11 * 0.07, f"+{len(queued) - 11} more", ha="center", va="center", fontsize=8, color=INK_2)
        ax.annotate("", (bar_l, self.MID), (self.QX, self.MID),
                    arrowprops={"arrowstyle": "-|>", "color": GRID, "lw": 1.5})
        # Middle: the router bar.
        ax.add_patch(FancyBboxPatch((bar_l, 0.12), self.BAR_W, 0.76, boxstyle="round,pad=0,rounding_size=0.12",
                                    fc=INK, ec="none", alpha=0.85))
        ax.text(self.BAR_X, 0.93, self.name, ha="center", color=INK, fontsize=10, weight="bold")
        ax.text(self.BAR_X, 0.05, "router: picks a model per prompt", ha="center", color=INK_2, fontsize=8)
        if self.last and self.last.tier:
            tag = self.last.tier + (f" {self.last.score:.2f}" if self.last.score is not None else "")
            ax.text(self.BAR_X, self.MID, tag, ha="center", va="center", rotation=90, color="white", fontsize=8.5)
        # Right: one box per model with its count and latest prompts.
        for m in list(self.lanes):
            y, col = self._box_y(m), self.color[m]
            hot = m == active
            ax.plot([bar_r, self.BOX_X], [self.MID, y], color=col if hot else GRID, lw=2.5 if hot else 1.5, zorder=0)
            ax.add_patch(FancyBboxPatch((self.BOX_X, y - 0.11), self.BOX_W, 0.22,
                                        boxstyle="round,pad=0,rounding_size=0.05", fc=col,
                                        alpha=0.22 if hot else 0.1, ec=col, lw=1.5))
            mine = [r.label for r in self.results if r.served == m]
            ax.text(self.BOX_X + 0.15, y + 0.06, m, va="center", color=INK, fontsize=10, weight="bold")
            ax.text(self.BOX_X + 0.15, y, f"{len(mine)} request{'' if len(mine) == 1 else 's'} · {cost_tag(self.prices, m)}",
                    va="center", color=INK_2, fontsize=8)
            ax.text(self.BOX_X + 0.15, y - 0.06, short(", ".join(mine[-3:]), 40), va="center", color=INK, fontsize=7.5)
        if moving:
            label, x, y = moving
            col = self.color.get(active, INK_2) if active else INK_2
            ax.plot(x, y, "o", ms=13, color=col, mec="white", mew=2, zorder=5)
            ax.text(x, y + 0.05, label, ha="center", va="bottom", fontsize=8.5, color=INK, zorder=5)

    def _draw(self, moving: tuple[str, float, float] | None = None, active: str | None = None,
              status: str = "") -> None:
        cx = self.cx
        self._flow(moving, active)
        self.ax.set_title(f"{self.title}   {status}", loc="left", color=INK, fontsize=11)
        cx.clear()
        c = self.costs()
        rows = [(self.name, c["router"], PALETTE[len(self.lanes) % len(PALETTE)]),
                (f"always {self.large} ({cost_tag(self.prices, self.large)})", c["large"], self.color[self.large]),
                (f"always {self.small} ({cost_tag(self.prices, self.small)})", c["small"], self.color[self.small])]
        top = max(v for _, v, _ in rows) or 1e-6  # scale of 1 µ$ before any cost arrives
        for i, (name, v, col) in enumerate(rows):
            cx.barh(i, v * 1e6, height=0.45, color=col)
            cx.text(0, i - 0.33, name, fontsize=8.5, color=INK, va="bottom")
            cx.text(v * 1e6 + top * 1e6 * 0.02, i, f"{v * 1e6:,.0f}", fontsize=9, color=INK, va="center")
        cx.set_xlim(0, top * 1e6 * 1.3)
        cx.set_ylim(2.6, -0.8)
        cx.set_yticks([])
        cx.grid(axis="x", color=GRID, lw=0.8)
        cx.set_axisbelow(True)
        cx.tick_params(colors=INK_2, labelsize=8, length=0)
        for side in cx.spines.values():
            side.set_visible(False)
        saved = 100 * (1 - c["router"] / c["large"]) if c["large"] else 0
        cx.set_title(f"notional cost, µ$   saved vs always {self.large}: {saved:.0f}%", loc="left", color=INK, fontsize=9.5)
        self.handle.update(self.fig)

    def waiting(self, label: str) -> None:
        self.last = None  # the bar shows a tier only once this prompt reaches it
        self._draw((label, self.QX, self.MID), status=f"sending: {label} ...")

    def skip(self, label: str) -> None:
        self.gone.add(label)
        self._draw(status=f"{label} failed")

    def add(self, r: Result) -> None:
        """Into the bar, then out along the chosen model's line."""
        y1 = self._box_y(r.served)
        bar_in, bar_out = self.BAR_X - self.BAR_W / 2, self.BAR_X + self.BAR_W / 2
        half = max(1, self.frames // 2)
        for f in range(1, half + 1):
            self._draw((r.label, self.QX + (bar_in - self.QX) * f / half, self.MID), status=f"routing {r.label} ...")
        self.last = r
        for f in range(1, self.frames - half + 1):
            t = f / (self.frames - half)
            self._draw((r.label, bar_out + (self.BOX_X - bar_out) * t, self.MID + (y1 - self.MID) * t),
                       active=r.served, status=f"{r.label} -> {r.served}")
        self.gone.add(r.label)
        self.results.append(r)
        self._draw(active=r.served, status=f"{len(self.results)} of {len(self.labels)} routed")


def run(client: Any, model: str, prices: dict, lanes: list[str], steps=AGENT_STEPS,
        title: str | None = None, animate: bool = True, max_tokens: int = 24, workers: int = 4) -> list[Result]:
    """Send every step to `model`; animate when asked, else print one line per step."""
    race = RouteRace(lanes, prices, title or f"model={model}", name=model, steps=steps) if animate else None
    results = []
    # A few in flight: later steps are answered while earlier ones are drawn.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(send, client, model, label, prompt, prices, max_tokens) for label, prompt in steps]
        for (label, _), fut in zip(steps, futures):
            if race:
                race.waiting(label)
            try:
                r = fut.result()
            except Exception as err:  # one failed step should not lose the whole race
                print(f"{label}: failed ({type(err).__name__}: {str(err)[:160]}); skipped")
                if race:
                    race.skip(label)
                continue
            results.append(r)
            if race:
                race.add(r)
            else:
                print(f"{label:10} -> {r.served:15} {r.seconds:5.1f}s")
    return results


def summary(results: list[Result], prices: dict, small: str, large: str) -> dict[str, float]:
    """Table per step, then totals; always-* columns reuse the same token counts."""
    rows = [[r.label, r.tier or "-", "-" if r.score is None else f"{r.score:.2f}", r.served,
             f"{r.tokens_in}/{r.tokens_out}", micro(r.cost)] for r in results]
    total = {"router": sum(r.cost for r in results),
             "large": sum(price(prices, large, r.tokens_in, r.tokens_out) for r in results),
             "small": sum(price(prices, small, r.tokens_in, r.tokens_out) for r in results)}
    table(["step", "tier", "score", "served by", "tokens in/out", "cost"], rows)
    n = len(results) or 1
    for key, name in [("router", "routed"), ("large", f"always {large} ({cost_tag(prices, large)})"),
                      ("small", f"always {small} ({cost_tag(prices, small)})")]:
        print(f"{name:44} {micro(total[key]):>12}   ${total[key] / n * 1000:.4f} per 1,000 calls (notional)")
    if total["large"]:
        print(f"saved vs always {large} ({cost_tag(prices, large)}): {100 * (1 - total['router'] / total['large']):.0f}%")
    return total
