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
| **1** | `01_xeon_llm_slm_deployment.ipynb` | Deploying & optimizing LLMs/SLMs on Xeon (`model-manager`, AMX, NUMA/NRI, `-specdec`, MoE) + live TTFT & tok/s benchmark |
| **2** | `02_gateway_guardrails_routing.ipynb` | LiteLLM Gateway (virtual keys/budgets), `content_safety` (`Qwen3Guard`), & `hybrid-router` complexity routing |
| **3** | `03_memory_and_rag.ipynb` | Per-user Redis Stack (`rediss://` ACLs) session state & pgvector (`sslmode=require`) + `bge-base-en` RAG |
| **4** | `04_tools_and_sandboxes.ipynb` | Structured tool calling on Xeon + `Agent Sandbox` via Keycloak JWT + network isolation checks |
| **5** | `05_end_to_end_agents.ipynb` | Full LangGraph & CrewAI multi-step agents wired to all layers + Langfuse traces |

Each module is **self-contained** via `workshop_utils.py`, so you can run them in order or jump directly to any topic.
