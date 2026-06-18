"""
Inventory provider for the trip-bundling agent.

HYBRID SOURCING
  - Amadeus Self-Service is the "truth" layer: which hotels exist, their
    metadata (amenities, rating, geo), and their live prices.
  - When no Amadeus credentials are present, we fall back to mock data so the
    POC still runs end-to-end with zero setup.

Amadeus flow (two calls, as the docs require):
  1. Hotel List   GET /v1/reference-data/locations/hotels/by-city   -> hotelIds + metadata
  2. Hotel Search GET /v3/shopping/hotel-offers                     -> live prices for those ids
Auth is OAuth2 client-credentials against /v1/security/oauth2/token.

Set these to go live (test env is free, self-serve):
  AMADEUS_CLIENT_ID, AMADEUS_CLIENT_SECRET
  AMADEUS_BASE_URL   (optional; defaults to the test host)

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

AMADEUS_BASE_URL = os.environ.get("AMADEUS_BASE_URL", "https://test.api.amadeus.com")

# Amadeus amenity enum (subset) -> the tag vocabulary the scorer speaks.
_AMENITY_TAG = {
    "SWIMMING_POOL": "pool", "POOL": "pool",
    "SPA": "spa",
    "RESTAURANT": "dining",
    "BUSINESS_CENTER": "business", "MEETING_ROOMS": "business",
    "PARKING": "parking",
    "BEACH": "beachfront",
    "KIDS_WELCOME": "family", "BABY-SITTING": "family", "KIDS_CLUB": "family",
    "WIFI": "wifi", "WI-FI_IN_ROOM": "wifi",
    "FITNESS_CENTER": "fitness",
}


# --------------------------------------------------------------------------
# Amadeus client
# --------------------------------------------------------------------------

def _amadeus_creds() -> tuple[str, str] | None:
    cid = os.environ.get("AMADEUS_CLIENT_ID")
    secret = os.environ.get("AMADEUS_CLIENT_SECRET")
    return (cid, secret) if cid and secret else None


def _amadeus_token(cid: str, secret: str) -> str | None:
    try:
        r = requests.post(
            f"{AMADEUS_BASE_URL}/v1/security/oauth2/token",
            data={"grant_type": "client_credentials",
                  "client_id": cid, "client_secret": secret},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        r.raise_for_status()
        return r.json().get("access_token")
    except Exception:
        return None


def _tier_from(rating: int | None, price: float | None) -> str:
    if rating and rating >= 5:
        return "premium"
    if price is not None:
        if price >= 250:
            return "premium"
        if price <= 110:
            return "budget"
    if rating and rating <= 2:
        return "budget"
    return "mid"


def _amadeus_inventory(token: str, city_code: str, ctx: dict[str, Any]) -> dict[str, list[dict]] | None:
    """by-city (metadata) -> hotel-offers (prices), joined into our shape."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        # 1) Hotel List by city -> hotelIds + metadata
        lst = requests.get(
            f"{AMADEUS_BASE_URL}/v1/reference-data/locations/hotels/by-city",
            params={"cityCode": city_code, "radius": 20, "radiusUnit": "KM",
                    "hotelSource": "ALL"},
            headers=headers, timeout=15,
        )
        lst.raise_for_status()
        listed = lst.json().get("data", [])
        if not listed:
            return None

        meta: dict[str, dict] = {}
        for h in listed[:40]:  # cap: keeps the offers call sane for a POC
            hid = h.get("hotelId")
            if not hid:
                continue
            amen = h.get("amenities", []) or []
            tags = sorted({_AMENITY_TAG[a] for a in amen if a in _AMENITY_TAG})
            meta[hid] = {
                "id": hid,
                "name": (h.get("name") or "Hotel").title(),
                "rating": int(h["rating"]) if str(h.get("rating", "")).isdigit() else None,
                "tags": tags,
                "geoCode": h.get("geoCode"),
            }

        # 2) Hotel Search v3 -> live prices for those ids
        check_in = ctx.get("depart_date") or (dt.date.today() + dt.timedelta(days=30)).isoformat()
        check_out = ctx.get("return_date") or (dt.date.today() + dt.timedelta(days=33)).isoformat()
        adults = max(1, int(ctx.get("adults", 1)))

        ids = list(meta.keys())
        hotels: list[dict] = []
        # Amadeus accepts a batch of hotelIds; chunk to stay within URL limits.
        for i in range(0, len(ids), 20):
            chunk = ids[i:i + 20]
            off = requests.get(
                f"{AMADEUS_BASE_URL}/v3/shopping/hotel-offers",
                params={"hotelIds": ",".join(chunk), "adults": adults,
                        "checkInDate": check_in, "checkOutDate": check_out,
                        "roomQuantity": 1, "bestRateOnly": "true"},
                headers=headers, timeout=20,
            )
            if off.status_code != 200:
                continue
            for entry in off.json().get("data", []):
                hid = entry.get("hotel", {}).get("hotelId")
                offers = entry.get("offers", [])
                if not hid or hid not in meta or not offers:
                    continue
                price = offers[0].get("price", {})
                total = float(price.get("total", 0) or 0)
                nights = ctx.get("nights") or 3
                nightly = round(total / nights) if nights else round(total)
                m = meta[hid]
                hotels.append({
                    **m,
                    "nightly": nightly,
                    "tier": _tier_from(m.get("rating"), nightly),
                    "offer_id": offers[0].get("id"),  # needed to book later
                    "currency": price.get("currency", "USD"),
                })

        return {"hotels": hotels, "cars": _mock_cars(city_code),
                "activities": _mock_activities(city_code)} if hotels else None
    except Exception:
        return None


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
    Return candidate inventory. Uses Amadeus when credentials + a city code are
    available; otherwise returns mock data. The agent calls only this.
    """
    creds = _amadeus_creds()
    city_code = (context or {}).get("destination_code")
    if creds and city_code:
        token = _amadeus_token(*creds)
        if token:
            live = _amadeus_inventory(token, city_code.upper(), context)
            if live:
                live["_source"] = "amadeus"
                return live
    mock = _mock_inventory(destination)
    mock["_source"] = "mock"
    return mock
