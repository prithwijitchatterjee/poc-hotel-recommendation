# Trip Bundling Agent — Hybrid (MakCorps + LLM)

A backend agent your website UI calls with one request. It infers trip intent,
pulls real hotel inventory + prices from MakCorps, reranks with an LLM, assembles
bundles, and writes a rationale — returning JSON your frontend renders.

```
flight booked → context → infer intent (AI, confidence-gated)
→ MakCorps mapping → MakCorps city search (prices)
→ coarse score → LLM rerank top N (AI) → bundles → rationale (AI) → JSON
```

Runs **out of the box with no keys** (mock inventory + deterministic intent/
rationale). Add keys to switch on the real thing — nothing else changes.

## Run

```bash
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Docs: http://localhost:8000/docs · Health: http://localhost:8000/health

## Endpoint

`POST /api/bundles`

```json
{
  "destination": "Cancún",
  "destination_code": "CUN",
  "depart_date": "2026-07-10",
  "return_date": "2026-07-17",
  "passengers": { "adults": 2, "children": 2 },
  "cabin_class": "economy",
  "intent_override": null
}
```

`destination` is used to look up hotels via MakCorps (city name mapped to city ID
automatically). `destination_code` is retained for compatibility but not used by
MakCorps. `intent_override` is normally null; see the confidence flow below.

Response adds these fields to each bundle set:

```json
{
  "intent": { "type": "family", "confidence": 0.55, "source": "heuristic" },
  "needs_intent_confirmation": true,
  "intent_question": { "question": "What's this trip mainly for?", "options": [ ... ] },
  "rank_method": "coarse",
  "data_source": "mock",
  "bundles": [ { "id", "label", "total_price", "estimated_commission", "rationale", "items": { "hotel", "car", "activities" } } ]
}
```

## The confidence flow (family vs. adventure)

Booking signals say *who and where*, not *what they want to do*, so some trips
are genuinely ambiguous. The agent acts on its own uncertainty:

- **Confident** (≥ threshold) → `needs_intent_confirmation: false`, just show bundles.
- **Unsure** (< threshold) → bundles still come back on the best guess, plus
  `needs_intent_confirmation: true` and one optional `intent_question`.
- If the user taps an option, call the endpoint again with `intent_override`
  set to that value. The agent trusts it (`source: "user"`), skips inference,
  and returns no question.

Threshold is `INTENT_CONFIDENCE_THRESHOLD` (default 0.65).

## Where the LLM is used (and isn't)

| Step | LLM? | Fallback without a key |
|------|------|------------------------|
| Intent inference | yes | heuristic rules |
| Rerank top N hotels | yes | coarse tag score order |
| Bundle rationale | yes | template sentence |
| Prices / IDs / availability | **never** | — (always MakCorps or mock) |

The reranker is constrained to return a permutation of the IDs it was given and
is capped at `RERANK_TOP_N` (default 8); anything it omits or invents is
ignored, so it can reorder but never corrupt inventory.

## Turn on the real thing

**MakCorps (get an API key at makcorps.com):**

```bash
export MAKCORPS_API_KEY=...
```

With a key, `fetch_inventory()` resolves the destination city name via the
`/mapping` endpoint, then fetches live hotel prices via `/city`. The
`data_source` returns `"makcorps"`. Cars and activities stay mock for now (swap
later via the same file).

**LLM:** `export ANTHROPIC_API_KEY=...` (optional `BUNDLING_MODEL`). Intent,
rerank, and rationale switch from fallbacks to Claude; `ai_enabled` becomes true.

## Decision logging → future ranking model

Every request appends a row to `DECISION_LOG` (default
`/tmp/bundling_decisions.jsonl`): intent, rank method, and the ordered hotel IDs
shown. Join these with your click/booking events to build the labeled dataset a
learning-to-rank model needs. Until you have that data, the LLM reranker is the
right tool (it works zero-shot); the log is what lets you graduate later.

## Before production

- Set `ALLOWED_ORIGINS` to your real domain(s), not `*`.
- Cache MakCorps mapping results (city IDs change slowly); only hotel prices need to be live.
- `estimated_commission` is an estimate; reconcile against real payouts.
- Move the decision log from a local file to your event pipeline / warehouse.

## Files

| File | Role |
|------|------|
| `app.py` | FastAPI endpoint + CORS |
| `agent.py` | Intent + confidence branch, coarse score, LLM rerank, bundles, rationale, logging |
| `inventory.py` | MakCorps (mapping → city search) with automatic mock fallback |
| `requirements.txt` | Dependencies |

## Deploy to Vercel (phone-friendly, from the browser)

This repo is deploy-ready. `vercel.json` makes `app.py` a single serverless
function; FastAPI's `app` instance is the entrypoint.

1. Upload these files to a GitHub repo (GitHub web: **Add file → Upload files**).
2. On vercel.com, **New Project → Import** that repo. Vercel detects Python.
3. In **Settings → Environment Variables**, add the keys from `.env.example`
   (at least `ANTHROPIC_API_KEY` and `MAKCORPS_API_KEY` for the live path;
   omit them to run on mock). Set `ALLOWED_ORIGINS` to your site.
4. **Deploy.** You get a live `https://<project>.vercel.app/api/bundles` URL.
   Every push to main redeploys automatically.

Serverless note: `/tmp` is ephemeral, so set `DECISION_LOG=` (empty) on Vercel
to disable the local log cleanly — API responses are unaffected. Point it at a
database/external store when you want to keep the ranking-decision history.

Cold starts can add a second or two on the first hit after idle; if you need
consistently low latency for a pure backend, Render or Railway are alternatives
(same files, add the start command `uvicorn app:app --host 0.0.0.0 --port $PORT`).
