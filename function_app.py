r"""Assignment 4 - support-ticket pipeline.

  incoming/<ticket>.json --BlobCreated/Event Grid--> ingest
        parse (deterministic)  ->  AI classify (Azure OpenAI, MI auth)  ->  Cosmos DB upsert
                                    \-- on failure: store with ai_status="pending"
  every 5 min                     -> retry_pending  (re-runs the AI step for pending tickets)
  GET /api/tickets?customer=...   -> query  (database only; never waits on the model)

All identities are the Function App's system-assigned managed identity. Settings:
DataStorage__blobServiceUri / __queueServiceUri, COSMOS_ENDPOINT, AI_ENDPOINT, AI_DEPLOYMENT.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone

import azure.functions as func

from pipeline import ai, extract, store

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

RETRY_BATCH = int(os.environ.get("AI_RETRY_BATCH", "20"))
RETRY_MAX_TRIES = int(os.environ.get("AI_RETRY_MAX_TRIES", "5"))


def enrich(record: dict, previous: dict | None = None) -> dict:
    """Run the AI step and fold the outcome into the record. Never raises for AI trouble."""
    tries = (previous or {}).get("aiTries", 0) + 1
    record["aiTries"] = tries
    try:
        result = ai.classify(record["subject"], record["body"], ai.AIConfig.from_env())
    except ai.AIRejected as exc:
        record.update(ai_status="rejected", ai=None, aiError=str(exc)[:300])
        logging.error("AI rejected %s: %s", record["id"], exc)
    except ai.AIUnavailable as exc:
        status = "pending" if tries < RETRY_MAX_TRIES else "failed"
        record.update(ai_status=status, ai=None, aiError=str(exc)[:300])
        logging.warning("AI unavailable for %s (try %d) -> %s: %s",
                        record["id"], tries, status, exc)
    else:
        record.update(ai_status="done", ai=result.fields, aiError=None,
                      aiAttempts=result.attempts, aiLatencyMs=result.latency_ms,
                      aiTokens=result.tokens)
        # Promote the fields that queries filter on to the top level.
        record.update(category=result.fields["category"],
                      sentiment=result.fields["sentiment"],
                      priority=result.fields["priority"])
        logging.info("AI classified %s as %s/%s in %d ms (%d attempt(s), %d tokens)",
                     record["id"], result.fields["category"], result.fields["sentiment"],
                     result.latency_ms, result.attempts, result.tokens)
    record["updatedAt"] = datetime.now(timezone.utc).isoformat()
    return record


# --------------------------------------------------------------------------- ingest

@app.blob_trigger(arg_name="blob", path="%INCOMING_CONTAINER%/{name}",
                  connection="DataStorage", source=func.BlobSource.EVENT_GRID)
def ingest(blob: func.InputStream) -> None:
    t0 = time.perf_counter()
    try:
        record = extract.parse(blob.read(), blob.name)
    except extract.InvalidDocument as exc:
        # A malformed document will never parse: log it and return, rather than letting
        # the runtime retry it five times into the poison queue.
        logging.error("rejected document: %s", exc)
        return
    existing, _ = store.get(record["customerId"], record["id"])
    if existing and existing.get("contentHash") == record["contentHash"] \
            and existing.get("ai_status") == "done":
        logging.info("%s already processed with identical content - skipping the AI call",
                     record["id"])                     # duplicate Event Grid delivery
        return
    record["ingestedAt"] = datetime.now(timezone.utc).isoformat()
    record = enrich(record, existing)
    ru = store.upsert(record)
    logging.info("ingested %s for %s: ai_status=%s, %.2f RU, %.0f ms end to end",
                 record["id"], record["customerId"], record["ai_status"], ru,
                 (time.perf_counter() - t0) * 1000)


@app.timer_trigger(arg_name="timer", schedule="%AI_RETRY_SCHEDULE%", run_on_startup=False)
def retry_pending(timer: func.TimerRequest) -> None:
    """Re-run the AI step for tickets stored while the model was unavailable.

    Bounded (AI_RETRY_BATCH per run) so a backlog cannot itself blow the TPM quota.
    This is a cross-partition query - acceptable because it is rare, small and filtered
    on an indexed field; it is not on any user's request path.
    """
    items, ru = store.query(
        "SELECT * FROM c WHERE c.ai_status = 'pending' ORDER BY c._ts", [], limit=RETRY_BATCH)
    logging.info("retry_pending: %d pending ticket(s) (query %.2f RU)", len(items), ru)
    for item in items:
        updated = enrich(dict(item), item)
        store.upsert(updated)


# --------------------------------------------------------------------------- query

def as_json(body, status=200, ru=None) -> func.HttpResponse:
    headers = {"x-request-charge": f"{ru:.2f}"} if ru is not None else {}
    return func.HttpResponse(json.dumps(body, indent=2, default=str), status_code=status,
                             mimetype="application/json", headers=headers)


PUBLIC_FIELDS = ("id", "customerId", "createdAt", "product", "channel", "subject",
                 "category", "sentiment", "priority", "ai", "ai_status", "orderIds")


@app.route(route="tickets/{customer}/{ticket_id}", methods=["GET"])
def get_ticket(req: func.HttpRequest) -> func.HttpResponse:
    """Point read - id + partition key - the cheapest operation Cosmos DB has."""
    item, ru = store.get(req.route_params["customer"], req.route_params["ticket_id"])
    if item is None:
        return as_json({"error": "not found"}, 404, ru)
    return as_json({k: item.get(k) for k in PUBLIC_FIELDS + ("body", "aiLatencyMs")}, ru=ru)


@app.route(route="tickets", methods=["GET"])
def list_tickets(req: func.HttpRequest) -> func.HttpResponse:
    """?customer=c-0042                    -> single-partition: that customer's history
       ?category=billing[&sentiment=negative][&since=2026-12-01]
                                           -> cross-partition: fans out to every partition
       Both filters can be combined; `customer` keeps it inside one partition."""
    p = req.params
    where, params = [], []
    for field, col in (("category", "category"), ("sentiment", "sentiment"),
                       ("priority", "priority"), ("status", "ai_status")):
        if p.get(field):
            where.append(f"c.{col} = @{field}")
            params.append({"name": f"@{field}", "value": p[field]})
    if p.get("since"):
        where.append("c.createdAt >= @since")
        params.append({"name": "@since", "value": p["since"]})
    customer = p.get("customer")
    if not customer and not where:
        return as_json({"error": "give customer=, or at least one of category, sentiment, "
                                 "priority, status, since"}, 400)
    select = ", ".join(f"c.{f}" for f in PUBLIC_FIELDS)
    sql = f"SELECT {select} FROM c" + (f" WHERE {' AND '.join(where)}" if where else "") \
        + " ORDER BY c.createdAt DESC"
    try:
        limit = min(int(p.get("limit", "50")), 200)
    except ValueError:
        return as_json({"error": "limit must be an integer"}, 400)
    items, ru = store.query(sql, params, partition=customer, limit=limit)
    return as_json({"count": len(items), "scope": "single-partition" if customer
                    else "cross-partition", "items": items}, ru=ru)


@app.route(route="ping", methods=["GET"])
def ping(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse("pong\n")
