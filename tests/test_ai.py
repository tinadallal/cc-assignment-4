"""The AI step's failure handling, tested without calling Azure: a fake `post` plays the
service, a fake `sleep` records the back-off instead of waiting."""
import json

import pytest

from pipeline import ai

CFG = ai.AIConfig(endpoint="https://example.invalid", deployment="d", max_attempts=4)
GOOD = {"category": "billing", "sentiment": "negative", "priority": "high",
        "summary": "Customer was charged twice for order ORD-12345.", "language": "en"}


def ok(fields=GOOD, tokens=120):
    return 200, {}, {"choices": [{"message": {"content": json.dumps(fields)}}],
                     "usage": {"total_tokens": tokens}}


class Service:
    """Returns the scripted responses in order and records every call."""
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def __call__(self, url, body, headers, timeout):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def run(service, sleeps):
    return ai.classify("Charged twice", "...", CFG, token=lambda: "t", post=service,
                       sleep=sleeps.append)


def test_success_first_try():
    sleeps = []
    r = run(Service(ok()), sleeps)
    assert r.fields["category"] == "billing" and r.attempts == 1 and r.tokens == 120
    assert sleeps == []


def test_429_honours_retry_after_then_succeeds():
    sleeps = []
    svc = Service((429, {"Retry-After": "7"}, {}), (429, {"retry-after-ms": "1500"}, {}), ok())
    r = run(svc, sleeps)
    assert r.attempts == 3 and sleeps == [7.0, 1.5]


def test_retry_after_is_capped():
    sleeps = []
    run(Service((429, {"Retry-After": "600"}, {}), ok()), sleeps)
    assert sleeps == [CFG.max_delay_s]


def test_timeouts_back_off_exponentially_then_give_up():
    sleeps = []
    svc = Service(*[TimeoutError("read timed out")] * 4)
    with pytest.raises(ai.AIUnavailable, match="4 attempts"):
        run(svc, sleeps)
    assert svc.calls == 4 and len(sleeps) == 3
    assert sleeps[0] < sleeps[1] < sleeps[2]                 # 1 s, 2 s, 4 s (+-20% jitter)


def test_5xx_is_retried():
    sleeps = []
    assert run(Service((503, {}, {}), ok()), sleeps).attempts == 2


def test_content_filter_400_is_not_retried():
    svc = Service((400, {}, {"error": {"code": "content_filter"}}))
    with pytest.raises(ai.AIRejected):
        run(svc, [])
    assert svc.calls == 1


def test_bad_model_output_is_retried_and_validated():
    sleeps = []
    bad = (200, {}, {"choices": [{"message": {"content": "not json"}}]})
    r = run(Service(bad, ok({**GOOD, "category": "weird"})), sleeps)
    assert r.attempts == 2 and r.fields["category"] == "other"


def test_schema_violation_raises():
    with pytest.raises(ValueError):
        ai.validate({"category": "billing", "sentiment": "angry", "priority": "high",
                     "summary": "x"})
