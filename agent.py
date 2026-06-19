"""
Trip-bundling agent core (framework-agnostic).

Pipeline (mirrors the architecture diagram):
  1. derive trip context   -> nights, party size, dates, city code
  2. infer intent          -> LLM classify + CONFIDENCE BRANCH               [AI]
       - high confidence  -> proceed
       - low confidence   -> still produce bundles on best guess, but flag
                             needs_intent_confirmation so the UI can show ONE
                             optional "what's this trip for?" chip
       - user override    -> if the UI sends intent_override, trust it (no LLM)
  3. fetch inventory        -> inventory.fetch_inventory (MakCorps | mock)    [DATA]
  4. coarse score & rank    -> tag-overlap vs intent profile (cheap)          [DATA]
  5. LLM rerank top N       -> reorder the shortlist on fit/vibe (capped)     [AI]
  6. assemble bundles       -> 1-3 coherent bundles
  7. write rationale        -> LLM, grounded in the chosen items              [AI]
  + decision logging        -> append every shown/chosen set to a JSONL log,
                               the seed training set for a future ranking model

Truth vs reasoning: every factual value (hotel identity, price, availability)
comes from the inventory layer. The LLM only classifies, reorders given IDs,
and writes copy — it never invents hotels or prices.

generate_bundles(booking) -> dict. Runs with no keys via deterministic
fallbacks, so the POC works out of the box.
"""

from __future__ import annotations
import os
import json
import datetime as dt
from typing import Any

import inventory

# ---- config -----------------------------------------------------------------

LLM_MODEL = os.environ.get("BUNDLING_MODEL", "claude-sonnet-4-6")
_INTENT_TYPES = ["business", "family", "romantic", "adventure", "leisure"]

# Below this confidence, ask the user instead of silently guessing.
_INTENT_CONFIDENCE_THRESHOLD = float(os.environ.get("INTENT_CONFIDENCE_THRESHOLD", "0.65"))

# How many coarse-ranked hotels to hand the LLM reranker. Keep small: long
# lists degrade quality and cost more. This is the hallucination guardrail too.
_RERANK_TOP_N = int(os.environ.get("RERANK_TOP_N", "8"))

# Where to append ranking decisions (the future ranking model's training data).
_DECISION_LOG = os.environ.get("DECISION_LOG", "/tmp/bundling_decisions.jsonl")

_INTENT_PROFILE: dict[str, dict[str, Any]] = {
    "business":  {"weights": {"central": 3, "business": 3, "transit": 2, "wifi": 2, "luxury": 1}, "want_car": False, "max_activities": 1},
    "family":    {"weights": {"family": 3, "spacious": 2, "pool": 2, "near-attractions": 2}, "want_car": True, "max_activities": 2},
    "romantic":  {"weights": {"romantic": 3, "scenic": 2, "spa": 2, "dining": 2, "beachfront": 2}, "want_car": False, "max_activities": 2},
    "adventure": {"weights": {"adventure": 3, "nature": 3, "scenic": 2, "parking": 1}, "want_car": True, "max_activities": 2},
    "leisure":   {"weights": {"central": 2, "walkable": 2, "scenic": 1, "dining": 1}, "want_car": False, "max_activities": 2},
}

# The optional question the UI shows only when confidence is low.
_INTENT_QUESTION = {
    "question": "What's this trip mainly for?",
    "options": [
        {"value": "family", "label": "Family time"},
        {"value": "adventure", "label": "Exploring / outdoors"},
        {"value": "romantic", "label": "A getaway for two"},
        {"value": "business", "label": "Work"},
    ],
}

_COMMISSION = {"hotel": 0.04, "car": 0.05, "activity": 0.07}


def _llm_client():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        return anthropic.Anthropic()
    except Exception:
        return None


def _parse_json(text: str):
    """Tolerant JSON extraction from a model reply."""
    return json.loads(text.strip().strip("`").lstrip("json").strip())


# ---- 1. trip context --------------------------------------------------------

def _trip_context(booking: dict[str, Any]) -> dict[str, Any]:
    pax = booking.get("passengers", {}) or {}
    adults = int(pax.get("adults", 1))
    children = int(pax.get("children", 0))

    nights = None
    d_in, d_out = booking.get("depart_date"), booking.get("return_date")
    if d_in and d_out:
        try:
            nights = (dt.date.fromisoformat(d_out) - dt.date.fromisoformat(d_in)).days
        except ValueError:
            nights = None

    return {
        "destination": booking.get("destination", "your destination"),
        "destination_code": booking.get("destination_code"),  # IATA city code (unused by MakCorps, kept for compat)
        "depart_date": d_in,
        "return_date": d_out,
        "nights": nights,
        "adults": adults,
        "children": children,
        "party_size": adults + children,
        "cabin_class": booking.get("cabin_class", "economy"),
    }


# ---- 2. intent inference + confidence branch (AI) --------------------------

def _infer_intent(ctx: dict[str, Any], booking: dict[str, Any], client) -> dict[str, Any]:
    # User answered the optional question -> trust it, skip inference entirely.
    override = booking.get("intent_override")
    if override in _INTENT_TYPES:
        return {"type": override, "confidence": 1.0,
                "reasoning": "Selected by the traveler.", "source": "user"}

    if client is not None:
        try:
            prompt = (
                "Classify this trip into exactly one of "
                f"{_INTENT_TYPES}. Use the destination, season/dates, party "
                "composition and cabin to reason like a travel agent. Reply with "
                'ONLY JSON: {"type": <one>, "confidence": <0-1 float>, '
                '"reasoning": <one short sentence>}. No markdown.\n\n'
                f"Trip: {json.dumps({k: ctx[k] for k in ('destination','nights','adults','children','party_size','cabin_class','depart_date')})}"
            )
            msg = client.messages.create(
                model=LLM_MODEL, max_tokens=200,
                messages=[{"role": "user", "content": prompt}],
            )
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            data = _parse_json(text)
            if data.get("type") in _INTENT_TYPES:
                data["source"] = "llm"
                data.setdefault("confidence", 0.6)
                return data
        except Exception:
            pass

    return _heuristic_intent(ctx)


def _heuristic_intent(ctx: dict[str, Any]) -> dict[str, Any]:
    children, party, nights, cabin = (
        ctx["children"], ctx["party_size"], ctx["nights"], ctx["cabin_class"],
    )
    if children > 0:
        # A short family trip is clearly "family"; a longer one could just as
        # easily be a family adventure (ski week, road trip). Express that
        # uncertainty so the confidence branch asks instead of guessing.
        if nights is not None and nights >= 7:
            t, c, why = "family", 0.55, "Family party, but a longer stay could be a family adventure."
        else:
            t, c, why = "family", 0.72, "Children in the party signal a family trip."
    elif party == 1 and (nights is not None and nights <= 4) and cabin in ("business", "first"):
        t, c, why = "business", 0.78, "Solo, short, premium-cabin trip looks like business travel."
    elif party == 2 and (nights is not None and 2 <= nights <= 7):
        t, c, why = "romantic", 0.55, "Two travelers on a short-to-medium getaway suggest a couples trip."
    elif nights is not None and nights >= 8:
        t, c, why = "adventure", 0.45, "A longer stay leaves room for exploring."
    else:
        t, c, why = "leisure", 0.5, "No strong signal, so defaulting to a general leisure trip."
    return {"type": t, "confidence": c, "reasoning": why, "source": "heuristic"}


# ---- 4. coarse scoring ------------------------------------------------------

def _score(tags: list[str], weights: dict[str, int]) -> int:
    return sum(weights.get(tag, 0) for tag in tags)


def _rank(items: list[dict], weights: dict[str, int]) -> list[dict]:
    scored = [(it, _score(it.get("tags", []), weights)) for it in items]
    scored.sort(key=lambda x: (x[1], x[0].get("rating") or 0), reverse=True)
    return [it for it, _ in scored]


# ---- 5. LLM rerank of the shortlist (AI) -----------------------------------

def _rerank_hotels(hotels: list[dict], intent: dict, ctx: dict, client) -> tuple[list[dict], str]:
    """
    Reorder the top-N coarse candidates by fit/vibe. Returns (ordered, method).
    The model is constrained to return a permutation of the IDs we sent — it
    cannot add, drop, rename, or reprice anything. On any failure we keep the
    coarse order, so this can only help, never corrupt the data.
    """
    shortlist = hotels[:_RERANK_TOP_N]
    rest = hotels[_RERANK_TOP_N:]
    if client is None or len(shortlist) < 2:
        return hotels, "coarse"

    try:
        compact = [{"id": h["id"], "name": h["name"], "tier": h.get("tier"),
                    "rating": h.get("rating"), "nightly": h.get("nightly"),
                    "tags": h.get("tags", [])} for h in shortlist]
        prompt = (
            f"A traveler is on a {intent['type']} trip to {ctx['destination']} "
            f"({ctx['party_size']} traveler(s), {ctx['nights']} nights). "
            "Reorder these hotels best-fit first for that traveler. Consider fit "
            "and vibe, not price alone. Reply with ONLY a JSON array of the hotel "
            "ids in your preferred order. Use exactly the ids given — do not add, "
            f"remove, or invent any.\nHotels: {json.dumps(compact)}"
        )
        msg = client.messages.create(
            model=LLM_MODEL, max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        order = _parse_json(text)
        by_id = {h["id"]: h for h in shortlist}
        # Keep only valid, known ids; append any the model omitted (guardrail).
        seen, reordered = set(), []
        for hid in order:
            if hid in by_id and hid not in seen:
                reordered.append(by_id[hid])
                seen.add(hid)
        for h in shortlist:
            if h["id"] not in seen:
                reordered.append(h)
        if reordered:
            return reordered + rest, "llm"
    except Exception:
        pass
    return hotels, "coarse"


# ---- 6 + 7. assemble bundles and write rationale ---------------------------

def _commission(amount: float, kind: str) -> float:
    return round(amount * _COMMISSION[kind], 2)


def _build_one(label: str, hotel: dict, profile: dict, ctx: dict,
               cars: list[dict], activities: list[dict]) -> dict:
    nights = ctx["nights"] or 3
    items: dict[str, Any] = {}
    total = 0.0
    commission = 0.0

    hotel_cost = hotel["nightly"] * nights
    items["hotel"] = {"id": hotel["id"], "name": hotel["name"], "tier": hotel.get("tier"),
                      "nightly": hotel["nightly"], "nights": nights, "subtotal": hotel_cost,
                      "rating": hotel.get("rating"), "offer_id": hotel.get("offer_id")}
    total += hotel_cost
    commission += _commission(hotel_cost, "hotel")

    if profile["want_car"] and cars:
        car = cars[0]
        car_cost = car["daily"] * nights
        items["car"] = {"id": car["id"], "name": car["name"], "daily": car["daily"],
                        "days": nights, "subtotal": car_cost}
        total += car_cost
        commission += _commission(car_cost, "car")

    picked = []
    for act in activities[: profile["max_activities"]]:
        picked.append({"id": act["id"], "name": act["name"], "price": act["price"],
                       "duration_h": act["duration_h"]})
        total += act["price"]
        commission += _commission(act["price"], "activity")
    if picked:
        items["activities"] = picked

    return {
        "id": f"bundle_{label}",
        "label": label,
        "items": items,
        "total_price": round(total, 2),
        "estimated_commission": round(commission, 2),
        "rationale": "",
    }


def _add_rationales(bundles: list[dict], intent: dict, ctx: dict, client) -> None:
    if client is not None:
        try:
            summary = [
                {"id": b["id"], "label": b["label"],
                 "hotel": b["items"]["hotel"]["name"],
                 "has_car": "car" in b["items"],
                 "activities": [a["name"] for a in b["items"].get("activities", [])]}
                for b in bundles
            ]
            prompt = (
                f"A traveler booked a {intent['type']} trip to {ctx['destination']} "
                f"({ctx['party_size']} traveler(s), {ctx['nights']} nights). "
                "For each bundle, write ONE short, specific, honest sentence on why it "
                "fits — no hype, only facts implied by the items. Reply with ONLY a JSON "
                f"object mapping bundle id to the sentence. Bundles: {json.dumps(summary)}"
            )
            msg = client.messages.create(
                model=LLM_MODEL, max_tokens=400,
                messages=[{"role": "user", "content": prompt}],
            )
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            mapping = _parse_json(text)
            for b in bundles:
                if b["id"] in mapping:
                    b["rationale"] = mapping[b["id"]]
            if all(b["rationale"] for b in bundles):
                return
        except Exception:
            pass

    for b in bundles:  # template fallback
        hotel = b["items"]["hotel"]["name"]
        extras = []
        if "car" in b["items"]:
            extras.append("a rental car for getting around")
        acts = [a["name"].lower() for a in b["items"].get("activities", [])]
        if acts:
            extras.append("plus " + " and ".join(acts))
        tail = (", " + ", ".join(extras)) if extras else ""
        b["rationale"] = f"A {b['label']} pick for a {intent['type']} trip: stay at {hotel}{tail}."


# ---- decision logging (seed for a future ranking model) --------------------

def _log_decision(ctx: dict, intent: dict, ranked: list[dict], method: str) -> None:
    """
    Append what we showed and in what order. Later, join these rows with click/
    booking outcomes to get labeled training data for a learning-to-rank model.
    Best-effort: never let logging break a response. Set DECISION_LOG empty to
    disable (e.g. on serverless where /tmp is ephemeral).
    """
    if not _DECISION_LOG:
        return
    try:
        row = {
            "ts": dt.datetime.utcnow().isoformat() + "Z",
            "destination": ctx.get("destination"),
            "intent": intent.get("type"),
            "intent_source": intent.get("source"),
            "intent_confidence": intent.get("confidence"),
            "rank_method": method,
            "shown": [{"id": h["id"], "rank": i} for i, h in enumerate(ranked[:_RERANK_TOP_N])],
            # outcome fields (clicked/booked) get filled in by your event pipeline
        }
        with open(_DECISION_LOG, "a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


# ---- orchestration ----------------------------------------------------------

def generate_bundles(booking: dict[str, Any]) -> dict[str, Any]:
    """Run the full agent and return the payload the UI renders."""
    client = _llm_client()
    ctx = _trip_context(booking)
    intent = _infer_intent(ctx, booking, client)
    profile = _INTENT_PROFILE.get(intent["type"], _INTENT_PROFILE["leisure"])

    stock = inventory.fetch_inventory(ctx["destination"], ctx)
    cars = _rank(stock["cars"], profile["weights"])
    activities = _rank(stock["activities"], profile["weights"])

    # coarse rank (cheap) -> LLM rerank the shortlist (smart)
    hotels = _rank(stock["hotels"], profile["weights"])
    hotels, rank_method = _rerank_hotels(hotels, intent, ctx, client)

    bundles: list[dict] = []
    if hotels:
        bundles.append(_build_one("recommended", hotels[0], profile, ctx, cars, activities))
    cheapest = sorted(hotels, key=lambda h: h["nightly"])
    value_hotel = next((h for h in cheapest if h["id"] != hotels[0]["id"]), None)
    if value_hotel:
        bundles.append(_build_one("value", value_hotel, profile, ctx, cars, activities))
    premium_hotel = next((h for h in hotels if h.get("tier") == "premium"), None)
    if premium_hotel and all(premium_hotel["id"] != b["items"]["hotel"]["id"] for b in bundles):
        bundles.append(_build_one("premium", premium_hotel, profile, ctx, cars, activities))

    _add_rationales(bundles, intent, ctx, client)
    _log_decision(ctx, intent, hotels, rank_method)

    # confidence branch: only ask when the model itself is unsure
    needs_confirmation = (
        intent["source"] != "user"
        and float(intent.get("confidence", 0)) < _INTENT_CONFIDENCE_THRESHOLD
    )

    return {
        "trip": ctx,
        "intent": intent,
        "bundles": bundles,
        "needs_intent_confirmation": needs_confirmation,
        "intent_question": _INTENT_QUESTION if needs_confirmation else None,
        "rank_method": rank_method,
        "data_source": stock.get("_source", "mock"),
        "ai_enabled": client is not None,
    }
