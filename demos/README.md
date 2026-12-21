# Intel® Agent Toolkit — Modular Workshop Notebooks

Run these notebooks **on your laptop** using your assigned `userXX.env` file.

> **Admin vs. Participant:** The workshop admin has **already installed and tuned the stack** on the Xeon server using `./toolkit_manager.sh install agent-toolkit`. You will explore all capabilities **directly from your laptop** by connecting to the exposed endpoints with your `userXX.env` file.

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
