"""Part A - deterministic extraction: raw ticket document -> structured record.

Everything that can be extracted without a model is extracted here, so a ticket is
queryable even when the AI step is unavailable.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

REQUIRED = ("ticket_id", "customer_id", "subject", "body")
ORDER_RE = re.compile(r"\b(ORD-\d{5,})\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


class InvalidDocument(ValueError):
    pass


def parse(raw: bytes, blob_name: str) -> dict:
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidDocument(f"{blob_name}: not valid JSON ({exc})") from exc
    missing = [f for f in REQUIRED if not str(doc.get(f, "")).strip()]
    if missing:
        raise InvalidDocument(f"{blob_name}: missing {', '.join(missing)}")

    created = doc.get("created_at") or datetime.now(timezone.utc).isoformat()
    try:
        created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidDocument(f"{blob_name}: bad created_at {created!r}") from exc
    text = f"{doc['subject']}\n{doc['body']}"
    return {
        "id": str(doc["ticket_id"]),
        "customerId": str(doc["customer_id"]),          # the partition key
        "subject": doc["subject"].strip(),
        "body": doc["body"].strip(),
        "product": doc.get("product", "unknown"),
        "channel": doc.get("channel", "unknown"),
        "createdAt": created_dt.astimezone(timezone.utc).isoformat(),
        "day": created_dt.astimezone(timezone.utc).date().isoformat(),
        "orderIds": sorted(set(ORDER_RE.findall(text))),
        # PII is not copied into the database: keep only whether an email was present.
        "mentionsEmail": bool(EMAIL_RE.search(text)),
        "words": len(doc["body"].split()),
        "source": blob_name,
        "contentHash": hashlib.sha256(text.encode()).hexdigest()[:16],
    }
