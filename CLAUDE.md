# CLAUDE.md — Trip Bundling Agent

## Project overview
A FastAPI backend that infers trip intent, fetches live hotel inventory from MakCorps, reranks with an LLM, assembles bundles, and returns JSON for a frontend to render.

## Architecture
```
POST /api/bundles → agent.generate_bundles()
  1. _trip_context()      — parse booking into nights, party size, dates
  2. _infer_intent()      — LLM classify (or heuristic fallback)
  3. inventory.fetch_inventory() — MakCorps API (or mock fallback)
  4. _rank()              — coarse tag-overlap scoring
  5. _rerank_hotels()     — LLM rerank top N
  6. _build_one()         — assemble 1-3 bundles
  7. _add_rationales()    — LLM write rationale per bundle
```

## Key files
- `app.py` — FastAPI endpoint + CORS
- `agent.py` — Intent, scoring, reranking, bundle assembly, rationale, decision logging
- `inventory.py` — MakCorps API integration (mapping + city search) with mock fallback
- `requirements.txt` — Python dependencies
- `vercel.json` — Vercel serverless deployment config
- `env.example` — Environment variable reference

## Environment variables
- `ANTHROPIC_API_KEY` — enables LLM intent/rerank/rationale (optional)
- `MAKCORPS_API_KEY` — enables live hotel inventory from MakCorps (optional)
- `BUNDLING_MODEL` — Claude model ID (default: claude-sonnet-4-6)
- `INTENT_CONFIDENCE_THRESHOLD` — below this, ask the user (default: 0.65)
- `RERANK_TOP_N` — how many hotels the LLM reranker sees (default: 8)

## Run locally
```bash
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

## Conventions
- No API keys required to run — mock data fills in automatically
- LLM never invents hotels or prices; it only classifies, reorders, and writes copy
- All factual data (hotel identity, price) comes from inventory layer
- Cars and activities are mock for this POC
- Decision log at `DECISION_LOG` path seeds a future learning-to-rank model
