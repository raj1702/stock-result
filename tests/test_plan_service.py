from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local

import boto3
import pytest
from moto import mock_aws

from src.services.plan_service import INDIA_TIMEZONE, PlanService, WishlistError


@pytest.fixture
def plan_service(monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_REGION", "ap-south-1")
        monkeypatch.setenv("DYNAMODB_TABLE_NAME", "earnings-assistant")
        dynamodb = boto3.resource("dynamodb", region_name="ap-south-1")
        dynamodb.create_table(
            TableName="earnings-assistant",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield PlanService()


def user(user_id):
    return {"sub": user_id, "email": f"{user_id}@example.com"}


def payment_order(service, user_id, tier, order_id="order_1"):
    service.table.put_item(Item={
        "PK": f"PAYMENT#{order_id}", "SK": "ORDER", "user_id": user_id,
        "tier": tier, "status": "created", "amount": 2500, "currency": "INR",
    })
    return service.table.get_item(
        Key={"PK": f"PAYMENT#{order_id}", "SK": "ORDER"}
    )["Item"]


def test_free_plan_counts_distinct_stocks_and_enforces_limit(plan_service):
    plan_service.ensure_user(user("owner"))
    for index in range(10):
        assert plan_service.record_stock_usage("owner", f"STOCK{index}")["allowed"]
    assert plan_service.record_stock_usage("owner", "STOCK0")["allowed"]
    blocked = plan_service.record_stock_usage("owner", "STOCK10")
    assert not blocked["allowed"]
    assert blocked["stocks_remaining"] == 0


def test_wishlist_items_are_stored_separately_from_usage(plan_service):
    plan_service.ensure_user(user("owner"))
    wishlist_id = plan_service.create_wishlist("owner", "Long term")["id"]
    saved = plan_service.save_to_wishlist("owner", "INFY", "Infosys", wishlist_id)
    assert saved["symbol"] == "INFY"
    assert plan_service.list_wishlist("owner")[0]["company"] == "Infosys"
    assert plan_service.get_usage("owner")["used_symbols"] == []

    bulk = plan_service.save_many_to_wishlist("owner", [
        {"symbol": "TCS", "company": "Tata Consultancy Services"},
        {"symbol": "HDFCBANK", "company": "HDFC Bank"},
    ], wishlist_id)
    assert len(bulk) == 2
    assert {item["symbol"] for item in plan_service.list_wishlist("owner")} == {"INFY", "TCS", "HDFCBANK"}
    assert plan_service.get_usage("owner")["used_symbols"] == []

    plan_service.remove_from_wishlist("owner", "INFY", wishlist_id)
    assert {item["symbol"] for item in plan_service.list_wishlist("owner")} == {"TCS", "HDFCBANK"}


def test_new_user_reads_and_missing_selection_do_not_create_wishlists(plan_service):
    assert plan_service.list_wishlists("new") == []
    assert plan_service.list_wishlist("new") == []
    for action in (
        lambda: plan_service.save_to_wishlist("new", "INFY", "Infosys"),
        lambda: plan_service.save_many_to_wishlist("new", [{"symbol": "INFY"}]),
        lambda: plan_service.remove_from_wishlist("new", "INFY"),
    ):
        with pytest.raises(WishlistError, match="Select a wishlist") as error:
            action()
        assert error.value.status_code == 400
    assert plan_service.table.scan()["Items"] == []


@pytest.mark.parametrize("name", [None, "", " \n ", "x" * 41, 10, ["name"]])
def test_wishlist_names_are_validated_without_writes(plan_service, name):
    with pytest.raises(WishlistError) as error:
        plan_service.create_wishlist("owner", name)
    assert error.value.status_code == 400
    assert plan_service.table.scan()["Items"] == []


def test_wishlist_names_are_trimmed_unique_and_limited(plan_service):
    first = plan_service.create_wishlist("owner", "  Long Term  ")
    assert first["name"] == "Long Term"
    with pytest.raises(WishlistError, match="already exists") as error:
        plan_service.create_wishlist("owner", "long TERM")
    assert error.value.status_code == 409
    for index in range(4):
        plan_service.create_wishlist("owner", f"List {index}")
    with pytest.raises(WishlistError, match="up to 5") as error:
        plan_service.create_wishlist("owner", "Sixth")
    assert error.value.status_code == 409
    assert len(plan_service.list_wishlists("owner")) == 5
    assert plan_service.create_wishlist("other", "Long Term")["id"] != first["id"]


@pytest.mark.parametrize("same_name", [False, True])
def test_concurrent_creates_enforce_cap_and_name_uniqueness(plan_service, monkeypatch, same_name):
    original_catalog = plan_service._wishlist_catalog
    barrier = Barrier(10)
    thread_state = local()

    def simultaneous_catalog(user_id):
        catalog = original_catalog(user_id)
        if not getattr(thread_state, "started", False):
            thread_state.started = True
            barrier.wait(timeout=15)
        return catalog

    monkeypatch.setattr(plan_service, "_wishlist_catalog", simultaneous_catalog)

    def create(index):
        try:
            return plan_service.create_wishlist("owner", "Shared" if same_name else f"List {index}")
        except WishlistError as exc:
            assert exc.status_code == 409
            return None

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(create, range(10)))
    expected = 1 if same_name else 5
    assert len([result for result in results if result]) == expected
    assert len(original_catalog("owner")["wishlists"]) == expected


def test_legacy_wishlist_is_preserved_in_place_with_paginated_items(plan_service, monkeypatch):
    original_items = []
    for symbol in ("TCS", "INFY", "HDFCBANK"):
        item = {
            "PK": "USER#owner", "SK": f"WISHLIST#{symbol}",
            "symbol": symbol, "company": symbol, "created_at": "2026-09-01T00:00:00+05:30",
        }
        original_items.append(item)
        plan_service.table.put_item(Item=item)
    original_query = plan_service.table.query
    queries = []

    def paginated_query(**kwargs):
        queries.append(kwargs.copy())
        return original_query(**{**kwargs, "Limit": 1})

    monkeypatch.setattr(plan_service.table, "query", paginated_query)
    catalog = plan_service.list_wishlists("owner")
    assert catalog == [{
        "id": "legacy", "name": "My Wishlist", "created_at": "2026-09-01T00:00:00+05:30",
    }]
    assert [item["symbol"] for item in plan_service.list_wishlist("owner", "legacy")] == [
        "HDFCBANK", "INFY", "TCS",
    ]
    assert any(query.get("ExclusiveStartKey") for query in queries)
    for item in original_items:
        assert plan_service.table.get_item(Key={"PK": item["PK"], "SK": item["SK"]})["Item"] == item
    plan_service.save_to_wishlist("owner", "RELIANCE", "Reliance")
    assert len(plan_service.list_wishlist("owner")) == 4
    with pytest.raises(WishlistError, match="already exists"):
        plan_service.create_wishlist("owner", "my wishlist")
    for index in range(4):
        plan_service.create_wishlist("owner", f"New {index}")
    with pytest.raises(WishlistError, match="up to 5"):
        plan_service.create_wishlist("owner", "Sixth")
    assert len(plan_service.list_wishlists("owner")) == 5


def test_selected_wishlists_isolate_stocks_and_enforce_ownership(plan_service):
    first = plan_service.create_wishlist("owner", "First")["id"]
    second = plan_service.create_wishlist("owner", "Second")["id"]
    foreign = plan_service.create_wishlist("other", "Foreign")["id"]
    plan_service.save_to_wishlist("owner", "INFY", "Infosys", first)
    plan_service.save_many_to_wishlist("owner", [{"symbol": "INFY"}, {"symbol": "TCS"}], second)
    plan_service.remove_from_wishlist("owner", "INFY", first)
    assert plan_service.list_wishlist("owner", first) == []
    assert {item["symbol"] for item in plan_service.list_wishlist("owner", second)} == {"INFY", "TCS"}
    assert plan_service.list_wishlist("other", foreign) == []
    for action in (
        lambda: plan_service.list_wishlist("owner", foreign),
        lambda: plan_service.save_to_wishlist("owner", "INFY", "Infosys", foreign),
        lambda: plan_service.save_many_to_wishlist("owner", [{"symbol": "INFY"}], foreign),
        lambda: plan_service.remove_from_wishlist("owner", "INFY", foreign),
    ):
        with pytest.raises(WishlistError) as error:
            action()
        assert error.value.status_code == 404
    assert plan_service.list_wishlist("other", foreign) == []
    with pytest.raises(WishlistError, match="Select a wishlist"):
        plan_service.list_wishlist("owner")


def test_sole_named_list_still_requires_selection_for_writes(plan_service):
    plan_service.create_wishlist("owner", "Only list")
    with pytest.raises(WishlistError, match="Select a wishlist"):
        plan_service.save_to_wishlist("owner", "INFY", "Infosys")
    assert plan_service.list_wishlist("owner") == []


def test_paid_upgrade_starts_with_fresh_quota(plan_service):
    plan_service.ensure_user(user("owner"))
    plan_service.record_stock_usage("owner", "RELIANCE")
    plan = plan_service.activate_paid_plan(
        payment_order(plan_service, "owner", "bronze"), {"id": "pay_1"}
    )
    usage = plan_service.get_usage("owner", plan)
    assert plan["plan"] == "bronze"
    assert usage["stocks_used"] == 0
    assert usage["stocks_remaining"] == 25


def test_same_tier_renewal_extends_existing_expiry(plan_service):
    now = datetime(2026, 9, 5, 12, 0, tzinfo=INDIA_TIMEZONE)
    plan_service._now = lambda: now
    plan_service.ensure_user(user("owner"))
    first = plan_service.activate_paid_plan(
        payment_order(plan_service, "owner", "bronze", "order_1"), {"id": "pay_1"}
    )
    second = plan_service.activate_paid_plan(
        payment_order(plan_service, "owner", "bronze", "order_2"), {"id": "pay_2"}
    )
    assert datetime.fromisoformat(second["expires_at"]) == now + timedelta(days=60)
    assert first["quota_cycle"] + 1 == second["quota_cycle"]


def test_paid_activation_is_idempotent(plan_service):
    plan_service.ensure_user(user("owner"))
    order = payment_order(plan_service, "owner", "silver")
    first = plan_service.activate_paid_plan(order, {"id": "pay_1"})
    second = plan_service.activate_paid_plan(order, {"id": "pay_1"})
    assert first["quota_cycle"] == second["quota_cycle"]


def test_expired_tiers_step_down_every_thirty_days(plan_service):
    now = datetime(2026, 9, 5, 12, 0, tzinfo=INDIA_TIMEZONE)
    plan_service._now = lambda: now
    plan_service.ensure_user(user("owner"))
    plan_service.table.update_item(
        Key={"PK": "USER#owner", "SK": "PROFILE"},
        UpdateExpression="SET #plan = :gold, tier_expires_at = :expiry",
        ExpressionAttributeNames={"#plan": "plan"},
        ExpressionAttributeValues={
            ":gold": "gold", ":expiry": (now - timedelta(days=31)).isoformat(),
        },
    )
    plan = plan_service.get_plan("owner")
    assert plan["plan"] == "bronze"
    assert datetime.fromisoformat(plan["expires_at"]) == now + timedelta(days=29)
