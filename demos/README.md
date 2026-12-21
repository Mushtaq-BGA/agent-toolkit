# Intel® Agent Toolkit — Modular Workshop Notebooks

> **Prerequisite:** These notebooks require the **Intel® Agent Toolkit** stack to be installed on either a **local Intel® Xeon®** or a **remote Intel® Xeon®** server (see the [Agentic Stack Quick Start](https://github.com/intel/agent-toolkit/blob/main/docs/getting-started/quickstart.md)).
> - **Remote Xeon (Workshop Mode):** Enable `workshop_enabled: true` and `pgvector_tls_enabled: true` so participants can connect from their laptops using `userXX.env`.
> - **Local Xeon:** Run directly on the Xeon host (or with `workshop_enabled: true` / `kubectl port-forward`).

## Setup (once)

```bash
pip install -r requirements.txt
cp /path/to/your/userXX.env ./user01.env   # or update ENV_FILE in each notebook
```

## Modules

| Module | Notebook | What You'll Build & Test |
|---|---|---|
| **1** | `01_stack_overview_and_architecture.ipynb` | Stack architecture (7 provider blocks), modularity, workshop journey, & live endpoint check |
| **2** | `02_xeon_llm_slm_deployment.ipynb` | Deploying & optimizing LLMs/SLMs on Xeon (AMX, NUMA/NRI, `-specdec`, MoE) + live TTFT & tok/s benchmark |
| **3** | `03_gateway_guardrails_routing.ipynb` | LiteLLM Gateway, `Qwen3Guard`, Semantic vs. Hybrid Router, cost reduction, & live routing animation |
| **4** | `04_memory_and_rag.ipynb` | Per-user Redis Stack (`rediss://` ACLs) session state & `pgvector` (`sslmode=require`) + `bge-base-en` RAG |
| **5** | `05_tools_and_sandboxes.ipynb` | Parallel tool calling on Xeon + `Agent Sandbox` via Keycloak JWT + network isolation checks |
| **6** | `06_end_to_end_agents.ipynb` | Full LangGraph & 2-agent CrewAI wired to all layers + `/key/info` & read-only Langfuse traces |

Each module is **self-contained** via `workshop_utils.py`, so you can run them in order or jump directly to any topic.
