# Trip Bundling Agent — Hybrid (Amadeus + LLM)

A backend agent your website UI calls with one request. It infers trip intent,
pulls real hotel inventory + prices from Amadeus, reranks with an LLM, assembles
bundles, and writes a rationale — returning JSON your frontend renders.

```
flight booked → context → infer intent (AI, confidence-gated)
→ Amadeus by-city → Amadeus hotel-offers (prices)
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

`destination_code` is the IATA **city** code — required for the live Amadeus
path (mock ignores it). `intent_override` is normally null; see the confidence
flow below.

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
| Prices / IDs / availability | **never** | — (always Amadeus or mock) |

The reranker is constrained to return a permutation of the IDs it was given and
is capped at `RERANK_TOP_N` (default 8); anything it omits or invents is
ignored, so it can reorder but never corrupt inventory.

## Turn on the real thing

**Amadeus (self-serve test keys, free):** create an app in the Amadeus
Self-Service Workspace, then:

```bash
export AMADEUS_CLIENT_ID=...
export AMADEUS_CLIENT_SECRET=...
# defaults to the test host; set to production when ready:
# export AMADEUS_BASE_URL=https://api.amadeus.com
```

With keys + a `destination_code`, `fetch_inventory()` does OAuth2 →
`by-city` (metadata, amenities→tags) → `hotel-offers` (live prices), and
`data_source` returns `"amadeus"`. Cars and activities stay mock for now (swap
later via the same file).

**LLM:** `export ANTHROPIC_API_KEY=...` (optional `BUNDLING_MODEL`). Intent,
rerank, and rationale switch from fallbacks to Claude; `ai_enabled` becomes true.

**Swapping to United's EPS endpoint later:** replace the body of
`_amadeus_inventory()` (or add a sibling) in `inventory.py` and return the same
shape. The agent doesn't change.

## Decision logging → future ranking model

Every request appends a row to `DECISION_LOG` (default
`/tmp/bundling_decisions.jsonl`): intent, rank method, and the ordered hotel IDs
shown. Join these with your click/booking events to build the labeled dataset a
learning-to-rank model needs. Until you have that data, the LLM reranker is the
right tool (it works zero-shot); the log is what lets you graduate later.

## Before production

- Set `ALLOWED_ORIGINS` to your real domain(s), not `*`.
- Cache Amadeus `by-city` metadata (it changes slowly); only `hotel-offers` needs to be live.
- `estimated_commission` is an estimate; reconcile against real payouts.
- Move the decision log from a local file to your event pipeline / warehouse.

## Files

| File | Role |
|------|------|
| `app.py` | FastAPI endpoint + CORS |
| `agent.py` | Intent + confidence branch, coarse score, LLM rerank, bundles, rationale, logging |
| `inventory.py` | Amadeus (by-city → hotel-offers) with automatic mock fallback |
| `requirements.txt` | Dependencies |
