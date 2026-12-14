

## Charts

```
charts/
├── redis-stack/          ← Redis 8 with search + SVS-VAMANA (auth + ClusterIP + NetworkPolicy hardened)
├── pgvector/             ← PostgreSQL + pgvector
├── agent-sandbox/        ← Agent Sandbox (values.yaml + default-templates.yaml)
└── kuberay/              ← KubeRay RayCluster
```

## Adding a chart

1. Copy the chart directory here.
2. Run `helm dependency build charts/<name>/` only if it declares subchart dependencies
   in `Chart.yaml` (the charts here have no subchart dependencies, so this is usually not needed).
   Only add third-party chart code that has a license allowing Intel to use and redistribute it.
3. Commit the full chart including any `charts/` subdirectory.
