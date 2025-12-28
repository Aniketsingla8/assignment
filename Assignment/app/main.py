import hmac
import hashlib
import json
import sqlite3
import time
import uuid
from fastapi import FastAPI, Request, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from pydantic.types import StringConstraints
from typing_extensions import Annotated
from app.config import DATABASE_URL, WEBHOOK_SECRET
from app.models import init_db
from app.storage import insert_message
from app.metrics import http_requests, webhook_requests, latency
from app.logging_utils import log_request
from prometheus_client import generate_latest

app = FastAPI()

conn = sqlite3.connect(
    DATABASE_URL.replace("sqlite:///", ""),
    check_same_thread=False
)
init_db(conn)


class WebhookMessage(BaseModel):
    message_id: str

    from_msisdn: Annotated[
        str,
        StringConstraints(pattern=r"^\+\d+$")
    ] = Field(..., alias="from")

    to_msisdn: Annotated[
        str,
        StringConstraints(pattern=r"^\+\d+$")
    ] = Field(..., alias="to")

    ts: Annotated[
        str,
        StringConstraints(pattern=r".*Z$")
    ]

    text: Annotated[
        str | None,
        StringConstraints(max_length=4096)
    ] = None

    model_config = ConfigDict(populate_by_name=True)


@app.post("/webhook")
async def webhook(request: Request):
    start = time.time()
    body = await request.body()
    sig = request.headers.get("X-Signature")

    if not sig:
        webhook_requests.labels("invalid_signature").inc()
        raise HTTPException(status_code=401, detail="invalid signature")

    computed = hmac.new(
        WEBHOOK_SECRET.encode(),
        body,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(sig, computed):
        webhook_requests.labels("invalid_signature").inc()
        raise HTTPException(status_code=401, detail="invalid signature")

    try:
        payload = json.loads(body)
        msg = WebhookMessage(**payload)
    except Exception:
        webhook_requests.labels("validation_error").inc()
        raise HTTPException(status_code=422)

    result = insert_message(
        conn,
        {
            "message_id": msg.message_id,
            "from": msg.from_msisdn,
            "to": msg.to_msisdn,
            "ts": msg.ts,
            "text": msg.text,
        }
    )

    webhook_requests.labels(result).inc()
    http_requests.labels("/webhook", "200").inc()
    latency.observe((time.time() - start) * 1000)

    log_request(
        level="INFO",
        request_id=str(uuid.uuid4()),
        method="POST",
        path="/webhook",
        status=200,
        latency_ms=int((time.time() - start) * 1000),
        message_id=msg.message_id,
        dup=(result == "duplicate"),
        result=result,
    )

    return {"status": "ok"}


@app.get("/messages")
def list_messages(
    limit: int = 50,
    offset: int = 0,
    from_: str | None = None,
    since: str | None = None,
    q: str | None = None,
):
    query = "SELECT * FROM messages WHERE 1=1"
    params = []

    if from_:
        query += " AND from_msisdn=?"
        params.append(from_)
    if since:
        query += " AND ts>=?"
        params.append(since)
    if q:
        query += " AND lower(text) LIKE ?"
        params.append(f"%{q.lower()}%")

    total = conn.execute(
        query.replace("*", "COUNT(*)"),
        params
    ).fetchone()[0]

    query += " ORDER BY ts ASC, message_id ASC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    rows = conn.execute(query, params).fetchall()

    return {
        "data": [
            {
                "message_id": r[0],
                "from": r[1],
                "to": r[2],
                "ts": r[3],
                "text": r[4],
            }
            for r in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.get("/stats")
def stats():
    total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    senders = conn.execute(
        """
        SELECT from_msisdn, COUNT(*)
        FROM messages
        GROUP BY from_msisdn
        ORDER BY COUNT(*) DESC
        LIMIT 10
        """
    ).fetchall()

    first_ts, last_ts = conn.execute(
        "SELECT MIN(ts), MAX(ts) FROM messages"
    ).fetchone()

    return {
        "total_messages": total,
        "senders_count": len(senders),
        "messages_per_sender": [
            {"from": s[0], "count": s[1]} for s in senders
        ],
        "first_message_ts": first_ts,
        "last_message_ts": last_ts,
    }


@app.get("/health/live")
def live():
    return {"status": "ok"}


@app.get("/health/ready")
def ready():
    if not WEBHOOK_SECRET:
        raise HTTPException(status_code=503)
    conn.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/metrics")
def metrics():
    return generate_latest()
