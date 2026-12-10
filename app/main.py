import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import compiler
from .engine import Session
from .keywords import MONEY_TYPES
from .validation import Invalid, validate_shape

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

app = FastAPI()
SESSIONS: dict[str, Session] = {}


@app.on_event("startup")
async def _startup():
    compiler.load_cache()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"status": "ok", "service": "night-watch"}


@app.get("/diag")
async def diag():
    """Connectivity check: which keys are set (booleans only) and whether Groq answers."""
    import os
    import time
    import httpx
    out = {"groq_key_set": bool(os.environ.get("GROQ_API_KEY") or os.environ.get("GROK_API_KEY")),
           "openrouter_key_set": bool(os.environ.get("OPENROUTER_API_KEY")),
           "cached_rules": len(compiler._cache), "spent_usd": round(compiler.SPENT["usd"], 4),
           "models": compiler.MODELS}
    key = os.environ.get("GROQ_API_KEY") or os.environ.get("GROK_API_KEY")
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {key}"})
        out["groq_status"] = r.status_code
    except Exception as ex:
        out["groq_error"] = type(ex).__name__ + ": " + str(ex)[:150]
    out["groq_ms"] = int((time.time() - t0) * 1000)
    return out


def err(status, code):
    return JSONResponse({"error": code}, status_code=status)


def payload_key(e):
    # Organizer clarification: a duplicate has the same payload except received_at may differ.
    return json.dumps({k: v for k, v in e.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        e = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(e, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate_shape(e)
    except Invalid as x:
        return err(400, x.code)

    sid, typ = e["session_id"], e["type"]
    sess = SESSIONS.get(sid)
    if sess is None:
        if typ != "SESSION_START":
            return err(400, "UNKNOWN_SESSION")
        sess = Session(e)
        SESSIONS[sid] = sess

    if typ in MONEY_TYPES and e["account_id"] not in sess.balances:
        return err(400, "UNKNOWN_ACCOUNT")
    if typ == "TRANSFER" and e.get("rail") == "INTERNAL" and e["counterparty"]["account_id"] not in sess.balances:
        return err(400, "UNKNOWN_ACCOUNT")

    status, body = await sess.submit(e, payload_key(e))
    return JSONResponse(body, status_code=status)
