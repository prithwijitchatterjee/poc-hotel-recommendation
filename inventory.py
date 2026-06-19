"""
Inventory provider for the trip-bundling agent.

HYBRID SOURCING
  - MakCorps Hotel API is the "truth" layer: which hotels exist, their
    metadata (name, rating, geo), and their live prices from multiple vendors.
  - When no MakCorps API key is present, we fall back to mock data so the
    POC still runs end-to-end with zero setup.

MakCorps flow:
  Strategy A (paid plans): /mapping (city name -> cityId) then /city (bulk hotel prices)
  Strategy B (free plan fallback): /mapping (city name -> hotel IDs) then /hotel per hotel

Auth is via query parameter: api_key=YOUR_KEY

Set MAKCORPS_API_KEY to go live.

The return shape is identical in both modes, so nothing downstream changes:
  {"hotels": [ {id,name,tier,nightly,rating,tags,...}, ... ],
   "cars": [...], "activities": [...]}
"""

from __future__ import annotations
import os
import random
import datetime as dt
from typing import Any

import requests

MAKCORPS_BASE_URL = "https://api.makcorps.com"


# --------------------------------------------------------------------------
# MakCorps client
# --------------------------------------------------------------------------

def _makcorps_key() -> str | None:
    return os.environ.get("MAKCORPS_API_KEY") or None


def _makcorps_mapping(api_key: str, city_name: str) -> dict:
    """Call the mapping endpoint. Returns {"city_id": str|None, "hotel_ids": [(id, name), ...]}."""
    result: dict = {"city_id": None, "hotel_ids": []}
    try:
        r = requests.get(
            f"{MAKCORPS_BASE_URL}/mapping",
            params={"api_key": api_key, "name": city_name},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, list):
            return result
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "GEO" and result["city_id"] is None:
                result["city_id"] = str(item.get("document_id"))
            elif item.get("type") == "HOTEL":
                result["hotel_ids"].append(
                    (str(item.get("document_id")), item.get("name", "Hotel"))
                )
    except Exception:
        pass
    return result


def _tier_from(rating: float | None, price: float | None) -> str:
    if rating and rating >= 4.5:
        return "premium"
    if price is not None:
        if price >= 250:
            return "premium"
        if price <= 110:
            return "budget"
    if rating and rating <= 2.5:
        return "budget"
    return "mid"


def _clean_price(raw) -> float | None:
    """Parse a price string like '$439' or '1,200' into a float."""
    if not raw or str(raw).strip() in ("", "N/A"):
        return None
    try:
        cleaned = str(raw).replace(",", "").replace("$", "").replace("€", "").replace("£", "").strip()
        val = float(cleaned)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _extract_nightly_city(hotel_data: dict, nights: int) -> float | None:
    """Extract lowest nightly price from /city endpoint vendor fields (price1..priceN)."""
    prices = []
    for i in range(1, 20):
        p = _clean_price(hotel_data.get(f"price{i}"))
        if p:
            prices.append(p)
    if not prices:
        return None
    # /city returns total price for the stay
    return round(min(prices) / max(nights, 1))


def _extract_nightly_hotel(comparison: list, nights: int) -> float | None:
    """Extract lowest nightly price from /hotel endpoint comparison array.

    Structure: comparison is [[{vendor1,price1,...}, {vendor2,price2,...}, ...]]
    Each vendor dict has keys like priceN where N matches the vendor number.
    The priceN value is the nightly rate (e.g. "$439").
    """
    prices = []
    for group in comparison:
        if isinstance(group, list):
            for vendor in group:
                if not isinstance(vendor, dict):
                    continue
                for key, val in vendor.items():
                    if key.lower().startswith("price"):
                        p = _clean_price(val)
                        if p:
                            prices.append(p)
        elif isinstance(group, dict):
            for key, val in group.items():
                if key.lower().startswith("price"):
                    p = _clean_price(val)
                    if p:
                        prices.append(p)
    if not prices:
        return None
    # /hotel endpoint returns nightly prices directly
    return round(min(prices))


def _parse_rating(hotel_data: dict) -> float | None:
    """Extract numeric rating from MakCorps response."""
    raw = hotel_data.get("reviews") or hotel_data.get("rating")
    if raw is None:
        return None
    try:
        val = float(str(raw).split("/")[0].strip())
        return val
    except (ValueError, TypeError):
        return None


def _guess_tags(name: str, rating: float | None, nightly: float | None) -> list[str]:
    """Infer tags from hotel name and attributes (MakCorps doesn't provide amenities)."""
    tags = []
    name_lower = (name or "").lower()
    if any(w in name_lower for w in ("resort", "beach", "bay", "ocean", "sea", "coast")):
        tags.append("beachfront")
    if any(w in name_lower for w in ("spa", "wellness")):
        tags.append("spa")
    if any(w in name_lower for w in ("family", "kid", "child")):
        tags.append("family")
    if any(w in name_lower for w in ("boutique", "old town", "downtown", "city", "central", "metro")):
        tags.append("central")
    if any(w in name_lower for w in ("business", "conference", "executive")):
        tags.append("business")
    if any(w in name_lower for w in ("suite", "luxury", "grand", "palace", "ritz", "premium")):
        tags.append("luxury")
    if any(w in name_lower for w in ("nature", "lodge", "mountain", "trail", "camp")):
        tags.append("nature")
    if any(w in name_lower for w in ("adventure", "explore")):
        tags.append("adventure")
    if any(w in name_lower for w in ("romantic", "couples")):
        tags.append("romantic")
    if any(w in name_lower for w in ("scenic", "view", "panoram")):
        tags.append("scenic")
    if any(w in name_lower for w in ("pool", "swim")):
        tags.append("pool")
    if any(w in name_lower for w in ("dining", "restaurant", "gastro", "culinary")):
        tags.append("dining")
    if any(w in name_lower for w in ("hostel", "backpack", "budget", "inn", "motel")):
        tags.append("budget")
    if rating and rating >= 4.0 and not tags:
        tags.append("central")
    if nightly and nightly <= 110:
        tags.append("budget")
    return sorted(set(tags))


def _makcorps_inventory(api_key: str, city_name: str, ctx: dict[str, Any]) -> dict[str, list[dict]] | None:
    """Fetch hotel inventory from MakCorps API.

    Strategy A: /mapping -> city_id -> /city (bulk, one credit, needs paid plan)
    Strategy B: /mapping -> hotel_ids -> /hotel per hotel (works on free plan,
                costs one credit per hotel, capped at _MAX_HOTEL_LOOKUPS)
    """
    mapping = _makcorps_mapping(api_key, city_name)
    if not mapping["city_id"] and not mapping["hotel_ids"]:
        return None

    check_in = ctx.get("depart_date") or (dt.date.today() + dt.timedelta(days=30)).isoformat()
    check_out = ctx.get("return_date") or (dt.date.today() + dt.timedelta(days=33)).isoformat()
    adults = max(1, int(ctx.get("adults", 1)))
    nights = ctx.get("nights") or 3

    hotels: list[dict] = []

    # --- Strategy A: /city endpoint (bulk) -----------------------------------
    if mapping["city_id"]:
        hotels = _try_city_endpoint(api_key, mapping["city_id"], check_in,
                                    check_out, adults, nights)

    # --- Strategy B: /hotel per hotel (fallback) -----------------------------
    if not hotels and mapping["hotel_ids"]:
        hotels = _try_hotel_endpoint(api_key, mapping["hotel_ids"], check_in,
                                     check_out, adults, nights)

    if not hotels:
        return None

    return {
        "hotels": hotels,
        "cars": _mock_cars(city_name),
        "activities": _mock_activities(city_name),
    }


# Cap individual /hotel lookups to conserve API credits on the free plan.
_MAX_HOTEL_LOOKUPS = int(os.environ.get("MAKCORPS_MAX_LOOKUPS", "8"))


def _try_city_endpoint(api_key: str, city_id: str, check_in: str,
                        check_out: str, adults: int, nights: int) -> list[dict]:
    """Strategy A: one /city call returns many hotels."""
    try:
        r = requests.get(
            f"{MAKCORPS_BASE_URL}/city",
            params={
                "api_key": api_key, "cityid": city_id, "pagination": "0",
                "cur": "USD", "rooms": "1", "adults": str(adults),
                "checkin": check_in, "checkout": check_out,
            },
            timeout=20,
        )
        if r.status_code != 200:
            return []
        data = r.json()
    except Exception:
        return []

    raw = data if isinstance(data, list) else data.get("data", data.get("hotels", []))
    if not isinstance(raw, list):
        return []

    hotels: list[dict] = []
    for i, h in enumerate(raw[:40]):
        if not isinstance(h, dict):
            continue
        name = (h.get("name") or "").strip()
        if not name:
            continue
        nightly = _extract_nightly_city(h, nights)
        if nightly is None:
            continue
        rating = _parse_rating(h)
        hotels.append({
            "id": f"mk_{i}", "name": name, "nightly": nightly,
            "rating": rating, "tier": _tier_from(rating, nightly),
            "tags": _guess_tags(name, rating, nightly), "currency": "USD",
        })
    return hotels


def _try_hotel_endpoint(api_key: str, hotel_ids: list[tuple[str, str]],
                         check_in: str, check_out: str, adults: int,
                         nights: int) -> list[dict]:
    """Strategy B: one /hotel call per hotel (free-plan compatible)."""
    hotels: list[dict] = []
    for idx, (hid, raw_name) in enumerate(hotel_ids[:_MAX_HOTEL_LOOKUPS]):
        try:
            r = requests.get(
                f"{MAKCORPS_BASE_URL}/hotel",
                params={
                    "api_key": api_key, "hotelid": hid, "rooms": "1",
                    "adults": str(adults), "cur": "USD",
                    "checkin": check_in, "checkout": check_out,
                },
                timeout=20,
            )
            if r.status_code != 200:
                continue
            data = r.json()
        except Exception:
            continue

        comparison = data.get("comparison", [])
        if not comparison:
            continue

        nightly = _extract_nightly_hotel(comparison, nights)
        if nightly is None:
            continue

        # Clean up the name (mapping gives "Hotel Name, City, State, Country")
        name = raw_name.split(",")[0].strip()
        rating = _parse_rating(data)
        hotels.append({
            "id": f"mk_{idx}", "name": name, "nightly": nightly,
            "rating": rating, "tier": _tier_from(rating, nightly),
            "tags": _guess_tags(name, rating, nightly), "currency": "USD",
        })
    return hotels


# --------------------------------------------------------------------------
# Mock fallback (cars/activities always mock for the POC; hotels mock if no key)
# --------------------------------------------------------------------------

_HOTELS = [
    {"name": "Marina Bay Suites",   "tier": "premium", "nightly": 320, "rating": 5, "tags": ["beachfront", "spa", "scenic", "dining"]},
    {"name": "Harbour Grand",       "tier": "premium", "nightly": 290, "rating": 5, "tags": ["central", "business", "luxury", "wifi"]},
    {"name": "Coral Family Resort", "tier": "mid",     "nightly": 210, "rating": 4, "tags": ["family", "pool", "spacious", "near-attractions"]},
    {"name": "Old Town Boutique",   "tier": "mid",     "nightly": 175, "rating": 4, "tags": ["central", "walkable", "dining"]},
    {"name": "Trailhead Lodge",     "tier": "mid",     "nightly": 160, "rating": 3, "tags": ["adventure", "nature", "scenic", "parking"]},
    {"name": "City Express Inn",    "tier": "budget",  "nightly": 95,  "rating": 3, "tags": ["central", "business", "wifi", "budget"]},
    {"name": "Sunset Backpackers",  "tier": "budget",  "nightly": 70,  "rating": 2, "tags": ["budget", "social", "walkable"]},
]

_CARS = [
    {"name": "Compact — Hyundai i20 or similar",      "daily": 38,  "tags": ["budget", "city"]},
    {"name": "SUV — Toyota RAV4 or similar",          "daily": 72,  "tags": ["family", "adventure", "nature", "spacious"]},
    {"name": "Premium — Mercedes C-Class or similar", "daily": 110, "tags": ["business", "luxury", "romantic"]},
]

_ACTIVITIES = [
    {"name": "Sunset catamaran cruise",         "price": 89,  "duration_h": 3, "tags": ["romantic", "scenic"]},
    {"name": "Guided old-town food walk",       "price": 65,  "duration_h": 3, "tags": ["dining", "walkable", "central"]},
    {"name": "Family snorkeling reef trip",     "price": 55,  "duration_h": 4, "tags": ["family", "scenic", "pool"]},
    {"name": "Full-day national park hike",     "price": 78,  "duration_h": 8, "tags": ["adventure", "nature"]},
    {"name": "Spa & thermal baths half-day",    "price": 120, "duration_h": 4, "tags": ["romantic", "spa", "luxury"]},
    {"name": "Airport-area co-working day pass", "price": 35, "duration_h": 8, "tags": ["business", "central"]},
]


def _rng(key: str) -> random.Random:
    return random.Random(abs(hash(key.lower())) % (10 ** 6))


def _stamp(items, prefix, key):
    rng = _rng(key)
    out = []
    for i, base in enumerate(items):
        item = dict(base)
        item["id"] = f"{prefix}_{i}"
        for money in ("nightly", "daily", "price"):
            if money in item:
                item[money] = round(item[money] * rng.uniform(0.9, 1.15))
        out.append(item)
    return out


def _mock_cars(key): return _stamp(_CARS, "car", key)
def _mock_activities(key): return _stamp(_ACTIVITIES, "act", key)


def _mock_inventory(destination: str) -> dict[str, list[dict]]:
    return {"hotels": _stamp(_HOTELS, "htl", destination),
            "cars": _mock_cars(destination),
            "activities": _mock_activities(destination)}


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

def fetch_inventory(destination: str, context: dict[str, Any]) -> dict[str, list[dict]]:
    """
    Return candidate inventory. Uses MakCorps when API key is available;
    otherwise returns mock data. The agent calls only this.
    """
    api_key = _makcorps_key()
    if api_key:
        live = _makcorps_inventory(api_key, destination, context)
        if live:
            live["_source"] = "makcorps"
            return live
    mock = _mock_inventory(destination)
    mock["_source"] = "mock"
    return mock
