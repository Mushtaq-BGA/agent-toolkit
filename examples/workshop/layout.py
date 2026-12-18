# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Draw where models run on the host, core by core, for any CPU topology."""
from __future__ import annotations

import json
import pathlib
from itertools import groupby
from typing import Any

import matplotlib.pyplot as plt
from matplotlib.patches import Patch

_HERE = pathlib.Path(__file__).resolve().parent
# Reference categorical slots in fixed order (validated); colour follows the model, not the replica.
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
SHARED, FREE = "#6b6b6b", "#e6e6e6"  # white text on SHARED clears 4.5:1
TEXT, TEXT_2 = "#191919", "#666666"


def load_layout(path: str | None = None) -> dict[str, Any]:
    """layout.json comes from admin/snapshot_layout.py (participants have no cluster access)."""
    file = pathlib.Path(path) if path else _HERE / "layout.json"
    if not file.is_file():
        raise FileNotFoundError(f"{file} not found: ask the admin to run admin/snapshot_layout.py")
    return json.loads(file.read_text())


def platform_layout(tk: Any, path: str | None = None) -> dict[str, Any]:
    """Live host topology; model placement added only when the admin snapshot matches this host."""
    topo = tk.host_topology()
    layout = {"source": "live topology", "topology": topo, "nodes": {"host": {"numa": topo["numa"]}},
              "replicas": []}
    if "hypervisor" in topo.get("flags", []):
        layout["source"] += " (sandbox runs in a VM: this is the VM's view, not the host's)"
    try:
        snap = load_layout(path)
        snap["replicas"], snap["nodes"]  # a snapshot without these is unusable
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return layout
    live = {n: v["cores"] for n, v in topo["numa"].items()}
    for name, node in snap.get("nodes", {}).items():
        if {n: v["cores"] for n, v in node["numa"].items()} == live:
            layout.update(source=f"live topology + model placement from {snap.get('captured_at', 'snapshot')}",
                          nodes={name: {"numa": topo["numa"]}},
                          replicas=[r for r in snap["replicas"] if r["node"] == name])
            break
    return layout


def _runs(cpus: list[int]) -> list[tuple[int, int]]:
    """Contiguous (start, length) runs of a sorted integer list."""
    out = []
    for _, grp in groupby(enumerate(cpus), key=lambda p: p[1] - p[0]):
        block = [c for _, c in grp]
        out.append((block[0], len(block)))
    return out


def _span(cpus: list[int]) -> str:
    return ",".join(f"{s}-{s + n - 1}" if n > 1 else str(s) for s, n in _runs(sorted(cpus)))


def colours(layout: dict[str, Any]) -> dict[str, str]:
    models = sorted({r["model"] for r in layout["replicas"]})
    return {m: SERIES[i % len(SERIES)] for i, m in enumerate(models)}


def _threads(r: dict[str, Any]) -> str:
    """Engine OpenMP threads vs the replica's cores (older snapshots lack the fields)."""
    if "threads_ok" not in r:
        return "-"
    if r["threads_ok"]:
        return f"{r['omp_threads']} threads on own cores"
    bound = r["bound_cpus"]
    where = f"CPUs {bound[0]}-{bound[-1]}" if bound else "no binding"
    return f"MIS-BOUND: {r['omp_threads']} threads on {where}"


def table(layout: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per replica: where it runs and what it reserved."""
    rows, count = [], {}
    for r in layout["replicas"]:
        # A replica normally sits in one NUMA node; "1+4" means the policy split it across nodes.
        numa = "+".join(n for n, s in sorted(layout["nodes"][r["node"]]["numa"].items(), key=lambda kv: int(kv[0]))
                        if set(r["cpus"]) & set(s["cores"])) or "?"
        count[r["model"]] = count.get(r["model"], 0) + 1
        rows.append({"model": r["model"], "replica": count[r["model"]], "node": r["node"], "numa": numa,
                     "cores": len(r["cpus"]), "cpus": _span(r["cpus"]),
                     "memory": r["memory_request"], "balloon": r["balloon"],
                     "threads": _threads(r)})
    return rows


def draw_layout(layout: dict[str, Any], node: str | None = None):
    """Two rows per NUMA node: thread 0 of each core (model balloons) and its sibling (shared pool)."""
    node = node or next(iter(layout["nodes"]))
    numa = layout["nodes"][node]["numa"]
    palette = colours(layout)
    rows = table(layout) if layout["replicas"] else []
    fig, axes = plt.subplots(len(numa), 1, figsize=(13, 1.9 * len(numa) + 0.6), squeeze=False)
    for ax, (nid, sets) in zip(axes[:, 0], sorted(numa.items(), key=lambda kv: int(kv[0]))):
        cores = sets["cores"]
        pos = {c: i for i, c in enumerate(cores)}  # draw by position: CPU ids need not be contiguous
        width = len(cores)
        ax.barh(1, width, left=0, height=0.7, color=FREE, edgecolor="white", linewidth=2)
        for r, row in zip(layout["replicas"], rows):
            if r["node"] != node:
                continue
            for x, n in _runs(sorted(pos[c] for c in r["cpus"] if c in pos)):  # only this NUMA's piece
                bad = r.get("threads_ok") is False
                ax.barh(1, n, left=x, height=0.7, color=palette[r["model"]], edgecolor="white", linewidth=2,
                        hatch="////" if bad else None)
                split = "+" in row["numa"]
                label = (f"{r['model']} #{row['replica']} · {n}" + (f" of {row['cores']} cores (split)" if split else " cores")
                         + ("  ⚠ threads mis-bound" if bad else ""))
                if n >= 0.3 * width:
                    ax.text(x + n / 2, 1, label, ha="center", va="center", fontsize=8.5, color=TEXT,
                            bbox={"facecolor": "white", "edgecolor": "none", "pad": 1.5} if bad else None)
                else:  # narrow block: label above it so text never overflows the mark
                    ax.annotate(label, (x + n / 2, 1.35), (x + n / 2, 1.7), ha="center", va="bottom",
                                fontsize=8.5, color=TEXT, arrowprops={"arrowstyle": "-", "color": TEXT_2, "lw": 0.8})
        if sets["siblings"]:
            ax.barh(0, width, left=0, height=0.7, color=SHARED, edgecolor="white", linewidth=2)
            ax.text(width / 2, 0, f"2nd hyperthread of every core ({len(sets['siblings'])} CPUs): "
                    "platform services and sandboxes", ha="center", va="center", fontsize=8.5, color="white")
        ax.set_yticks([1, 0] if sets["siblings"] else [1],
                      ["thread 0\n(models)", "thread 1\n(shared)"][: 2 if sets["siblings"] else 1],
                      fontsize=8.5, color=TEXT_2)
        ax.set_xlim(0, width)
        ax.set_ylim(-0.45, 2.25)
        step = max(8, round(width / 8 / 8) * 8)
        ticks = list(range(0, width, step))
        ax.set_xticks(ticks, [str(cores[t]) for t in ticks], fontsize=8, color=TEXT_2)
        ax.set_title(f"NUMA node {nid} · {width} physical cores (CPUs {_span(cores)})", loc="left",
                     fontsize=10, color=TEXT)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(FREE)
        ax.tick_params(length=0)
    handles = [Patch(color=c, label=m) for m, c in palette.items()] + [Patch(color=FREE, label="unassigned")]
    if any(s["siblings"] for s in numa.values()):
        handles.append(Patch(color=SHARED, label="shared pool"))
    fig.legend(handles=handles, loc="lower center", ncol=min(len(handles), 6), frameon=False, fontsize=9,
               bbox_to_anchor=(0.5, 0))
    topo = layout.get("topology")
    where = (f"{topo['model']} · {topo['sockets']} sockets · {len(numa)} NUMA nodes · "
             f"{sum(len(s['cores']) for s in numa.values())} cores") if topo else node
    fig.suptitle(f"Where each model runs: {where}", x=0.01, ha="left", fontsize=12, color=TEXT)
    legend_rows = -(-len(handles) // 6)
    fig.tight_layout(rect=(0, 0.035 * legend_rows + 0.02, 1, 0.97))
    return fig
