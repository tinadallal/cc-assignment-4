import json

import pytest

from pipeline import extract


def doc(**over):
    d = {"ticket_id": "T-1", "customer_id": "c-0001", "subject": "Refund",
         "body": "Order ORD-123456 arrived broken, email me at a@b.com",
         "created_at": "2026-12-01T10:00:00+01:00", "product": "Laptop", "channel": "email"}
    d.update(over)
    return json.dumps(d).encode()


def test_parse_extracts_fields():
    r = extract.parse(doc(), "incoming/t1.json")
    assert r["id"] == "T-1" and r["customerId"] == "c-0001"
    assert r["orderIds"] == ["ORD-123456"] and r["mentionsEmail"] is True
    assert r["createdAt"] == "2026-12-01T09:00:00+00:00" and r["day"] == "2026-12-01"
    assert "a@b.com" not in json.dumps({k: v for k, v in r.items() if k != "body"})


@pytest.mark.parametrize("raw", [b"{not json", doc(customer_id=""), doc(created_at="yesterday")])
def test_invalid_documents_are_rejected(raw):
    with pytest.raises(extract.InvalidDocument):
        extract.parse(raw, "x.json")
