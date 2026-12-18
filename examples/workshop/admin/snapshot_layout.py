#!/usr/bin/env python3
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Admin: snapshot where each model replica is pinned (node, NUMA, cores) into layout.json for module 08.

Usage: KUBECONFIG=... python3 admin/snapshot_layout.py [--namespace llm-inference] [--out layout.json]
Needs: pip install kubernetes; read access to nodes/pods and pods/exec in the model namespace.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
from datetime import datetime, timezone

from kubernetes import client, config
from kubernetes.stream import stream

NUMA_ANNOTATION = "nri.intel.com/numa-cpus"  # {"0": "0-95,192-287", ...}, set by the nri_cpu_balloons role
POLICY_ANNOTATION = "cpu-policy.model-manager.io/type"
BALLOON_ANNOTATION = "cpu-policy.model-manager.io/balloon"
POD_NAME = re.compile(r"^(?P<model>.+?)-kserve-[a-z0-9]+-[a-z0-9]+$")


def cpuset(spec: str) -> list[int]:
    cpus: set[int] = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        lo, _, hi = part.partition("-")
        cpus.update(range(int(lo), int(hi or lo) + 1))
    return sorted(cpus)


def numa_layout(node) -> dict[str, dict[str, list[int]]]:
    """Per NUMA node: physical cores (first thread of each core) and their hyperthread siblings."""
    raw = json.loads((node.metadata.annotations or {}).get(NUMA_ANNOTATION, "{}"))
    out = {}
    for numa, spec in raw.items():
        ranges = [cpuset(r) for r in spec.split(",") if r.strip()]
        out[numa] = {"cores": ranges[0], "siblings": sorted(c for r in ranges[1:] for c in r)}
    return out


def pod_cpus(api: client.CoreV1Api, pod) -> list[int]:
    container = pod.spec.containers[0].name
    status = stream(api.connect_get_namespaced_pod_exec, pod.metadata.name, pod.metadata.namespace,
                    container=container, command=["cat", "/proc/self/status"],
                    stderr=False, stdin=False, stdout=True, tty=False)
    line = next((ln for ln in status.splitlines() if ln.startswith("Cpus_allowed_list:")), "")
    return cpuset(line.split(":", 1)[1]) if line else []


def engine_threads(api: client.CoreV1Api, pod) -> dict[str, Any]:
    """OpenMP threads the engine bound at startup; they must sit inside the pod's own cores."""
    script = ('for p in /proc/[0-9]*; do grep -qa VLLM::Worker $p/cmdline 2>/dev/null && '
              'tr "\\0" "\\n" < $p/environ | grep -E "^(OMP_NUM_THREADS|KMP_AFFINITY)=" && break; done')
    out = stream(api.connect_get_namespaced_pod_exec, pod.metadata.name, pod.metadata.namespace,
                 container=pod.spec.containers[0].name, command=["sh", "-c", script],
                 stderr=False, stdin=False, stdout=True, tty=False)
    env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    proclist = re.search(r"proclist=\[([0-9,]+)\]", env.get("KMP_AFFINITY", ""))
    return {"omp_threads": int(env["OMP_NUM_THREADS"]) if env.get("OMP_NUM_THREADS", "").isdigit() else None,
            "bound_cpus": [int(c) for c in proclist[1].split(",")] if proclist else []}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--namespace", default="llm-inference")
    ap.add_argument("--out", default=str(pathlib.Path(__file__).resolve().parent.parent / "layout.json"))
    args = ap.parse_args()

    config.load_kube_config()
    api = client.CoreV1Api()
    nodes = {}
    for node in api.list_node().items:
        nodes[node.metadata.name] = {"numa": numa_layout(node)}

    replicas = []
    for pod in api.list_namespaced_pod(args.namespace).items:
        ann = pod.metadata.annotations or {}
        match = POD_NAME.match(pod.metadata.name)
        if not match or pod.status.phase != "Running" or POLICY_ANNOTATION not in ann:
            continue
        res = pod.spec.containers[0].resources
        replicas.append({
            "model": match["model"],
            "node": pod.spec.node_name,
            "balloon": ann.get(BALLOON_ANNOTATION, ""),
            "cpu_request": (res.requests or {}).get("cpu"),
            "memory_request": (res.requests or {}).get("memory"),
            "image": pod.spec.containers[0].image,
            "cpus": (cpus := pod_cpus(api, pod)),
            **(threads := engine_threads(api, pod)),
            # Threads bound outside the pod's cores oversubscribe it (seen: 2x slower replica).
            "threads_ok": bool(threads["bound_cpus"]) and set(threads["bound_cpus"]) <= set(cpus),
        })

    layout = {"captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "nodes": nodes, "replicas": sorted(replicas, key=lambda r: (r["node"], r["cpus"][:1]))}
    pathlib.Path(args.out).write_text(json.dumps(layout, indent=1))
    print(f"wrote {args.out}: {len(replicas)} replicas on {len(nodes)} node(s)")


if __name__ == "__main__":
    main()
