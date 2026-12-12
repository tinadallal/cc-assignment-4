"""Cosmos DB access with the managed identity (Cosmos DB Built-in Data Contributor).

Container `tickets`, partition key /customerId - see README Part C.1 for why.
"""
from __future__ import annotations

import os
from functools import lru_cache


@lru_cache(maxsize=1)
def container():
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential

    client = CosmosClient(os.environ["COSMOS_ENDPOINT"], credential=DefaultAzureCredential())
    db = client.get_database_client(os.environ.get("COSMOS_DATABASE", "support"))
    return db.get_container_client(os.environ.get("COSMOS_CONTAINER", "tickets"))


def last_charge(c) -> float:
    return float(c.client_connection.last_response_headers.get("x-ms-request-charge", 0))


def get(customer_id: str, ticket_id: str):
    from azure.cosmos.exceptions import CosmosResourceNotFoundError

    c = container()
    try:
        item = c.read_item(ticket_id, partition_key=customer_id)      # point read: ~1 RU
    except CosmosResourceNotFoundError:
        return None, last_charge(c)
    return item, last_charge(c)


def upsert(record: dict) -> float:
    c = container()
    c.upsert_item(record)
    return last_charge(c)


def query(sql: str, params: list[dict], partition: str | None = None, limit: int = 50):
    """partition=None means a cross-partition query: fanned out to every physical partition."""
    c = container()
    kwargs = {"partition_key": partition} if partition else {"enable_cross_partition_query": True}
    items = list(c.query_items(sql, parameters=params, max_item_count=limit, **kwargs))[:limit]
    return items, last_charge(c)
