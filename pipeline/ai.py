"""Part B - the AI step: classify a support ticket with Azure OpenAI (Azure AI Foundry).

Called over plain HTTPS with an Entra ID token from the app's managed identity (role:
Cognitive Services OpenAI User) - no API key exists anywhere in the app.

What makes this different from calling the database, and how each case is handled:

* Rate limits - 429 responses carry `Retry-After`/`retry-after-ms`. We honour them, with
  capped exponential backoff plus jitter, for at most AI_MAX_ATTEMPTS tries.
* Latency    - seconds, not milliseconds. Each call has a hard timeout (AI_TIMEOUT_S) and
  the HTTP query endpoint never calls the model, so readers never wait on it.
* Failure    - 5xx, timeouts, malformed model output. Transient ones are retried; if the
  budget runs out we raise AIUnavailable and the caller stores the ticket anyway, marked
  ai_status="pending", for the timer function to retry later. Non-transient (4xx other
  than 429) raise AIRejected and are not retried.
"""
from __future__ import annotations

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

CATEGORIES = ["billing", "technical", "shipping", "account", "feedback", "other"]
SENTIMENTS = ["positive", "neutral", "negative"]
PRIORITIES = ["low", "medium", "high"]

SYSTEM_PROMPT = (
    "You triage customer-support tickets. Reply with a JSON object only, with keys: "
    f"category (one of {CATEGORIES}), sentiment (one of {SENTIMENTS}), "
    f"priority (one of {PRIORITIES}; high = customer blocked, money lost or safety), "
    "summary (at most 25 words, English), and language (ISO 639-1 code of the ticket)."
)

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class AIUnavailable(Exception):
    """Transient failure that outlived the retry budget - try again later."""


class AIRejected(Exception):
    """The service refused the request (400 content filter, 401/403, 404) - do not retry."""


@dataclass
class AIConfig:
    endpoint: str
    deployment: str
    api_version: str = "2024-10-21"
    timeout_s: float = 20.0
    max_attempts: int = 4
    base_delay_s: float = 1.0
    max_delay_s: float = 30.0

    @classmethod
    def from_env(cls) -> "AIConfig":
        return cls(
            endpoint=os.environ["AI_ENDPOINT"].rstrip("/"),
            deployment=os.environ["AI_DEPLOYMENT"],
            api_version=os.environ.get("AI_API_VERSION", "2024-10-21"),
            timeout_s=float(os.environ.get("AI_TIMEOUT_S", "20")),
            max_attempts=int(os.environ.get("AI_MAX_ATTEMPTS", "4")),
        )


@dataclass
class AIResult:
    fields: dict
    attempts: int
    latency_ms: float
    tokens: int


def default_token_provider() -> Callable[[], str]:
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    cache: dict = {}

    def token() -> str:
        tok = cache.get("t")
        if tok is None or tok.expires_on - time.time() < 300:
            tok = cache["t"] = credential.get_token("https://cognitiveservices.azure.com/.default")
        return tok.token

    return token


def http_post(url: str, body: dict, headers: dict, timeout: float) -> tuple[int, dict, dict]:
    """POST JSON; returns (status, headers, json). Network errors raise TimeoutError/OSError."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), json.load(r)
    except urllib.error.HTTPError as e:
        try:
            payload = json.load(e)
        except Exception:
            payload = {}
        return e.code, dict(e.headers or {}), payload


def retry_delay(attempt: int, headers: dict, cfg: AIConfig) -> float:
    """Server hint first (retry-after-ms, then Retry-After), else exponential + jitter."""
    lower = {k.lower(): v for k, v in headers.items()}
    if "retry-after-ms" in lower:
        try:
            return min(float(lower["retry-after-ms"]) / 1000, cfg.max_delay_s)
        except ValueError:
            pass
    if "retry-after" in lower:
        try:
            return min(float(lower["retry-after"]), cfg.max_delay_s)
        except ValueError:
            pass
    backoff = cfg.base_delay_s * (2 ** (attempt - 1))
    return min(backoff, cfg.max_delay_s) * random.uniform(0.8, 1.2)


def validate(raw: dict) -> dict:
    """Never trust model output: coerce to the schema, or fail."""
    out = {
        "category": str(raw.get("category", "")).lower(),
        "sentiment": str(raw.get("sentiment", "")).lower(),
        "priority": str(raw.get("priority", "")).lower(),
        "summary": " ".join(str(raw.get("summary", "")).split()[:25]),
        "language": str(raw.get("language", ""))[:5].lower(),
    }
    if out["category"] not in CATEGORIES:
        out["category"] = "other"
    if out["sentiment"] not in SENTIMENTS or out["priority"] not in PRIORITIES or not out["summary"]:
        raise ValueError(f"model output does not match the schema: {raw}")
    return out


def classify(subject: str, body: str, cfg: AIConfig,
             token: Callable[[], str] | None = None,
             post: Callable = http_post,
             sleep: Callable[[float], None] = time.sleep) -> AIResult:
    token = token or default_token_provider()
    url = (f"{cfg.endpoint}/openai/deployments/{cfg.deployment}/chat/completions"
           f"?api-version={cfg.api_version}")
    request = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Subject: {subject}\n\n{body[:4000]}"},
        ],
        "temperature": 0,
        "max_tokens": 150,
        "response_format": {"type": "json_object"},
    }
    started = time.perf_counter()
    last_error = "no attempt made"
    for attempt in range(1, cfg.max_attempts + 1):
        try:
            status, headers, payload = post(url, request,
                                            {"Authorization": f"Bearer {token()}"},
                                            cfg.timeout_s)
        except (TimeoutError, OSError) as exc:          # timeout, DNS, reset
            status, headers, payload = None, {}, {}
            last_error = f"network: {exc}"
        if status == 200:
            try:
                fields = validate(json.loads(payload["choices"][0]["message"]["content"]))
                return AIResult(fields, attempt, round((time.perf_counter() - started) * 1000),
                                payload.get("usage", {}).get("total_tokens", 0))
            except (KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
                last_error = f"bad model output: {exc}"   # retry: the next sample may parse
        elif status is not None and status not in RETRYABLE_STATUS:
            raise AIRejected(f"HTTP {status}: {payload.get('error', payload)}")
        elif status is not None:
            last_error = f"HTTP {status}"
        if attempt < cfg.max_attempts:
            delay = retry_delay(attempt, headers, cfg)
            logging.warning("AI attempt %d/%d failed (%s); retrying in %.1f s",
                            attempt, cfg.max_attempts, last_error, delay)
            sleep(delay)
    raise AIUnavailable(f"gave up after {cfg.max_attempts} attempts: {last_error}")
