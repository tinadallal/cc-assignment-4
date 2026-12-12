#!/usr/bin/env python3
"""Write synthetic support tickets as one JSON document per file.

    python3 data/make_tickets.py                  # 40 tickets -> data/tickets/
    python3 data/make_tickets.py --n 300 --out /tmp/burst   # for the rate-limit test

Seeded and standard library only. Includes a few Spanish tickets (the model reports the
language) and one deliberately malformed document (bad.json) to exercise validation.
"""
import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

TEMPLATES = [
    ("Charged twice", "Hi, I was charged twice for order {order}. Please refund the duplicate "
     "payment of {amount} EUR as soon as possible, this is not acceptable."),
    ("Refund still not received", "I returned the {product} three weeks ago (order {order}) "
     "and I still have not received my refund. What is going on?"),
    ("Cannot log in", "Since this morning I cannot log in to my account, the password reset "
     "email never arrives. I am blocked and cannot see my invoices."),
    ("{product} stopped working", "My {product} stopped turning on after two days. I tried "
     "another cable and another socket. Order {order}. Can you send a replacement?"),
    ("Where is my parcel?", "Tracking for order {order} has said 'in transit' for nine days. "
     "Could you check with the courier please?"),
    ("Great service", "Just wanted to say the {product} arrived a day early and works "
     "perfectly. Thanks to the team!"),
    ("Change delivery address", "Could you change the delivery address for order {order}? "
     "I moved last week. Not urgent, it ships next month."),
    ("App crashes on startup", "The mobile app crashes every time I open it on Android 15 "
     "after the latest update. Clearing the cache did not help."),
    ("Factura incorrecta", "Hola, la factura del pedido {order} tiene un NIF equivocado. "
     "¿Podéis emitir una nueva? Gracias."),
    ("Pedido dañado", "El {product} llegó con la caja rota y la pantalla rayada. Pedido "
     "{order}. Quiero una devolución, estoy bastante molesto."),
    ("Suggestion", "It would be nice if the {product} came in more colours. Otherwise very "
     "happy with it."),
    ("Delete my account", "Please delete my account and all my personal data under GDPR. "
     "Confirm by email to me@example.com when done."),
]
PRODUCTS = ["Laptop", "Headphones", "Monitor", "Keyboard", "Office chair", "Coffee maker"]
CHANNELS = ["email", "web", "chat", "phone"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=40)
    p.add_argument("--customers", type=int, default=12)
    p.add_argument("--seed", type=int, default=4)
    p.add_argument("--out", default="data/tickets")
    p.add_argument("--prefix", default="T")
    a = p.parse_args()
    rng = random.Random(a.seed)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    for i in range(1, a.n + 1):
        subject, body = rng.choice(TEMPLATES)
        values = {"order": f"ORD-{rng.randint(100000, 999999)}", "product": rng.choice(PRODUCTS),
                  "amount": f"{rng.uniform(20, 900):.2f}"}
        ticket = {
            "ticket_id": f"{a.prefix}-{i:05d}",
            "customer_id": f"c-{rng.randint(1, a.customers):04d}",
            "created_at": (start + timedelta(minutes=rng.randrange(60 * 24 * 11))).isoformat(),
            "channel": rng.choice(CHANNELS),
            "product": values["product"],
            "subject": subject.format(**values),
            "body": body.format(**values),
        }
        (out / f"{ticket['ticket_id']}.json").write_text(json.dumps(ticket, indent=2,
                                                                    ensure_ascii=False))
    (out / "bad.json").write_text('{"ticket_id": "T-BAD", "subject": "no customer, no body"')
    print(f"wrote {a.n} tickets (+ bad.json) to {out}/")


if __name__ == "__main__":
    main()
