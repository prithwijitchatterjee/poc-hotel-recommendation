"""
HTTP layer for the trip-bundling agent.

Run:
    pip install -r requirements.txt
    uvicorn app:app --reload --port 8000

UI:   http://localhost:8000/?destination=Cancun&depart_date=2026-07-10&return_date=2026-07-17&adults=2&children=2
API:  POST http://localhost:8000/api/bundles
"""

from __future__ import annotations
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

import agent

_INDEX_HTML = (Path(__file__).resolve().parent / "static" / "index.html").read_text(encoding="utf-8")

app = FastAPI(title="Trip Bundling Agent", version="1.0.0")

# Let the browser-based UI call this directly. Lock ALLOWED_ORIGINS down to
# your real domain(s) before production; "*" is fine for local POC work.
_origins = os.environ.get("ALLOWED_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _origins],
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["*"],
)


class Passengers(BaseModel):
    adults: int = 1
    children: int = 0


class BundleRequest(BaseModel):
    destination: str = Field(..., examples=["Cancún"])
    destination_code: Optional[str] = Field(None, examples=["CUN"])
    origin_code: Optional[str] = Field(None, examples=["JFK"])
    depart_date: Optional[str] = Field(None, examples=["2026-07-10"])
    return_date: Optional[str] = Field(None, examples=["2026-07-17"])
    passengers: Passengers = Passengers()
    cabin_class: str = "economy"
    # Sent back only when the UI showed the optional intent chip and the
    # traveler tapped one. When present, the agent trusts it and skips inference.
    intent_override: Optional[str] = Field(None, examples=["family"])


@app.get("/")
def ui():
    """Serve the bundle UI. Pass trip params as query string."""
    return HTMLResponse(_INDEX_HTML)


@app.get("/health")
def health():
    return {"status": "ok", "ai_enabled": bool(os.environ.get("ANTHROPIC_API_KEY"))}


@app.post("/api/bundles")
def bundles(req: BundleRequest):
    """Run the agent for one booking and return bundles for the UI to render."""
    return agent.generate_bundles(req.model_dump())
