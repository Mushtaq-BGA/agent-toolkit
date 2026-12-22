# Intel® Agent Toolkit — Modular Workshop Notebooks

> **Prerequisite:** These notebooks require the **Intel® Agent Toolkit** stack to be installed on either a **local Intel® Xeon®** or a **remote Intel® Xeon®** server (see the [Agentic Stack Quick Start](https://github.com/intel/agent-toolkit/blob/main/docs/getting-started/quickstart.md)).

## Setup (once)

Create a Python virtual environment inside this folder, select it as your Jupyter kernel, and install `requirements.txt`:

**Option A — Fast setup with [`uv`](https://docs.astral.sh/uv/) (recommended, auto-fetches Python 3.12):**
```bash
# Linux / macOS
uv venv .venv --python 3.12 --seed
uv pip install --python .venv/bin/python -r requirements.txt ipykernel
```
```powershell
# Windows (PowerShell)
uv venv .venv --python 3.12 --seed
uv pip install --python .venv\Scripts\python.exe -r requirements.txt ipykernel
```

**Option B — Standard `python` + `pip`:**
```bash
python3 -m venv .venv              # Windows: python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt ipykernel
```

Then copy your assigned credentials file into this folder (automatically detected by all notebooks — no edits needed):
```bash
cp /path/to/your/userXX.env .
# Or if stored elsewhere: export WORKSHOP_ENV_FILE=/path/to/your/userXX.env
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
