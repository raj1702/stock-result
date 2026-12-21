import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import app as app_module  # noqa: E402
from services import stock_service as stock_service_module  # noqa: E402


class FakeStockService:
    def __init__(self):
        self.fetch_calls = 0
        self.news_stocks = []

    def resolve_symbol(self, query):
        return query.upper() if query else None

    def fetch_stock_data(self, symbol):
        self.fetch_calls += 1
        return {
            "symbol": symbol,
            "pe_ratio": 24.5,
            "profit_margin": 18.2,
            "analysis": {"available": True, "score": 82},
        }

    def search_symbol_candidates(self, query):
        if query.lower() == "shriram":
            return {"exact": False, "options": [
                {"symbol": "SHRIRAMFIN", "company": "Shriram Finance Limited"},
                {"symbol": "DCMSHRIRAM", "company": "DCM Shriram Limited"},
            ]}
        return {"exact": True, "options": [{"symbol": query.upper(), "company": query.upper()}]}

    def results_calendar(self, days=2):
        calendar_days = [
            {"label": "Today", "date": "2026-09-08", "display_date": "08 Sep 2026", "count": 0, "results": []},
            {"label": "Tomorrow", "date": "2026-09-09", "display_date": "09 Sep 2026", "count": 0, "results": []},
        ]
        calendar_days.extend({
            "label": "Wednesday", "date": "2026-09-10", "display_date": "10 Sep 2026",
            "count": 0, "results": [],
        } for _ in range(max(0, days - 2)))
        return {
            "days": calendar_days,
            "source": "NSE corporate board-meeting filings",
        }

    def wishlist_news(self, stocks):
        self.news_stocks.append(stocks)
        return {"items": [], "count": 0, "wishlist_empty": not stocks, "lookback_days": 7}

    def upcoming_stock_events(self, symbol):
        return {"items": [], "count": 0, "lookahead_days": 30, "symbol": symbol}

    def generate_interpretation(self, _symbol, _data):
        return [{"text": "Healthy"}]

    def nifty_50_constituents(self):
        return [{"symbol": "RELIANCE", "company": "Reliance Industries"}]

    def nifty_next_50_constituents(self):
        return [{"symbol": "PIDILITIND", "company": "Pidilite Industries"}]

    def midcap_150_constituents(self):
        return [{"symbol": "FEDERALBNK", "company": "Federal Bank"}]

    def smallcap_250_constituents(self):
        return [{"symbol": "CESC", "company": "CESC Limited"}]

    def microcap_250_constituents(self):
        return [
            {"symbol": f"MICRO{index}", "company": f"Microcap Company {index}"}
            for index in range(1, 5)
        ]


class FakePlanService:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.recorded = []
        self.bulk_saved = []
        self.wishlists = [{
            "id": "legacy", "name": "My Wishlist", "created_at": "2026-09-07T10:00:00+05:30",
        }]
        self.wishlist_items = {"legacy": [
            {"symbol": "INFY", "company": "Infosys", "created_at": "2026-09-07T10:00:00+05:30"},
        ]}

    def can_access_stock(self, _user_id, _symbol):
        return {
            "allowed": self.allowed,
            "usage_month": "2026-09",
            "stocks_used": 10 if not self.allowed else 0,
            "stocks_remaining": 0 if not self.allowed else 10,
            "used_symbols": [],
        }

    def record_stock_usage(self, _user_id, symbol):
        self.recorded.append(symbol)
        return {
            "allowed": self.allowed,
            "usage_month": "2026-09",
            "stocks_used": 1,
            "stocks_remaining": 9,
            "used_symbols": [symbol],
        }

    def get_plan(self, _user_id):
        return {"stock_limit": 10}

    def get_usage(self, _user_id, _plan=None):
        return {
            "stocks_remaining": 10,
            "used_symbols": [],
        }

    def list_wishlists(self, _user_id):
        return self.wishlists

    def create_wishlist(self, _user_id, name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise app_module.WishlistError("Invalid wishlist name.")
        name = name.strip()
        if any(item["name"].casefold() == name.casefold() for item in self.wishlists):
            raise app_module.WishlistError("A wishlist with this name already exists.", 409)
        if len(self.wishlists) >= 5:
            raise app_module.WishlistError("You can create up to 5 wishlists.", 409)
        descriptor = {
            "id": f"list-{len(self.wishlists)}", "name": name, "created_at": "2026-09-13T10:00:00+05:30",
        }
        self.wishlists.append(descriptor)
        self.wishlist_items[descriptor["id"]] = []
        return descriptor

    def _selected_wishlist(self, wishlist_id, writing=False):
        if wishlist_id is None:
            if len(self.wishlists) == 1 and (not writing or self.wishlists[0]["id"] == "legacy"):
                return self.wishlists[0]["id"]
            if not self.wishlists and not writing:
                return None
            raise app_module.WishlistError("Select a wishlist first.")
        if not isinstance(wishlist_id, str) or not wishlist_id:
            raise app_module.WishlistError("Invalid wishlist selection.")
        if wishlist_id not in self.wishlist_items:
            raise app_module.WishlistError("Wishlist not found.", 404)
        return wishlist_id

    def list_wishlist(self, _user_id, wishlist_id=None):
        selected = self._selected_wishlist(wishlist_id)
        return self.wishlist_items.get(selected, [])

    def save_to_wishlist(self, _user_id, symbol, company, wishlist_id=None):
        selected = self._selected_wishlist(wishlist_id, writing=True)
        item = {"symbol": symbol, "company": company, "created_at": "2026-09-07T10:00:00+05:30"}
        self.wishlist_items[selected] = [
            stock for stock in self.wishlist_items[selected] if stock["symbol"] != symbol
        ] + [item]
        return item

    def remove_from_wishlist(self, _user_id, symbol, wishlist_id=None):
        selected = self._selected_wishlist(wishlist_id, writing=True)
        self.wishlist_items[selected] = [
            stock for stock in self.wishlist_items[selected] if stock["symbol"] != symbol
        ]

    def save_many_to_wishlist(self, user_id, stocks, wishlist_id=None):
        self._selected_wishlist(wishlist_id, writing=True)
        self.bulk_saved.extend(stocks)
        return [self.save_to_wishlist(user_id, stock["symbol"], stock["company"], wishlist_id) for stock in stocks]


@pytest.fixture
def client(monkeypatch):
    stock = FakeStockService()
    plan = FakePlanService()
    monkeypatch.setattr(app_module, "stock_service", stock)
    monkeypatch.setattr(app_module, "plan_service", plan)
    app_module.app.config.update(TESTING=True, SECRET_KEY="test-secret")
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session["user"] = {"sub": "user-1", "email": "user@example.com"}
    return client, stock, plan


def test_direct_stock_endpoint_cannot_bypass_limit(client):
    browser, stock, plan = client
    plan.allowed = False
    response = browser.get("/stock/RELIANCE")
    assert response.status_code == 403
    assert response.get_json()["plan_limit_reached"] is True
    assert stock.fetch_calls == 0


def test_results_calendar_is_public_and_does_not_consume_quota(client):
    browser, stock, plan = client
    response = browser.get("/api/results-calendar")
    assert response.status_code == 200
    assert [day["label"] for day in response.get_json()["days"]] == ["Today", "Tomorrow"]
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_full_events_calendar_is_public_and_does_not_consume_quota(client):
    browser, stock, plan = client
    response = browser.get("/events-calendar")

    assert response.status_code == 200
    assert b"Today" in response.data
    assert b"Tomorrow" in response.data
    assert b"Next 7 days" in response.data
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_wishlist_news_uses_saved_stocks_without_consuming_quota(client):
    browser, stock, plan = client
    response = browser.get("/api/wishlist/news")
    assert response.status_code == 200
    assert response.get_json()["count"] == 0
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_single_stock_updates_do_not_consume_quota(client):
    browser, stock, plan = client
    response = browser.get("/api/stock-updates/INFY")
    assert response.status_code == 200
    assert response.get_json()["symbol"] == "INFY"
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_interpretation_endpoint_records_usage(client):
    browser, stock, plan = client
    response = browser.get("/interpretation/HDFCBANK")
    assert response.status_code == 200
    assert stock.fetch_calls == 1
    assert plan.recorded == ["HDFCBANK"]


def test_search_access_checks_quota_before_cached_result(client):
    browser, _stock, plan = client
    plan.allowed = False
    response = browser.get("/search-access?query=INFY")
    assert response.status_code == 403
    assert plan.recorded == []


def test_search_options_are_returned_without_consuming_quota(client):
    browser, stock, plan = client
    plan.allowed = False
    response = browser.get("/search-options?query=shriram")
    assert response.status_code == 200
    assert response.get_json()["exact"] is False
    assert [item["symbol"] for item in response.get_json()["options"]] == [
        "SHRIRAMFIN", "DCMSHRIRAM",
    ]
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_candidate_ranking_keeps_only_strong_company_matches(monkeypatch):
    csv_text = """SYMBOL,NAME OF COMPANY,SERIES
HDFCBANK,HDFC Bank Limited,EQ
HDFCLIFE,HDFC Life Insurance Company Limited,EQ
HDFCAMC,HDFC Asset Management Company Limited,EQ
SHRIRAMFIN,Shriram Finance Limited,EQ
DCMSHRIRAM,DCM Shriram Limited,EQ
SHIVAMAUTO,Shivam Autotech Limited,EQ
SHREERAMA,Shree Rama Multi-Tech Limited,EQ
"""

    class Response:
        text = csv_text

        @staticmethod
        def raise_for_status():
            return None

    monkeypatch.setattr(stock_service_module.requests, "get", lambda *args, **kwargs: Response())
    service = stock_service_module.StockService(api_client=None)

    hdfc = service.search_symbol_candidates("hdfc")
    assert hdfc["exact"] is False
    assert {item["symbol"] for item in hdfc["options"]} == {
        "HDFCBANK", "HDFCLIFE", "HDFCAMC",
    }

    shriram = service.search_symbol_candidates("shriram")
    assert {item["symbol"] for item in shriram["options"]} == {
        "SHRIRAMFIN", "DCMSHRIRAM",
    }


def test_screening_result_does_not_consume_quota(client):
    browser, stock, plan = client
    response = browser.get("/screening/nifty-50/RELIANCE")
    assert response.status_code == 200
    assert stock.fetch_calls == 1
    assert plan.recorded == []


def test_advanced_screener_is_free_and_returns_filter_metrics(client):
    browser, stock, plan = client
    plan.allowed = False
    response = browser.get("/screener-data/nifty-50/RELIANCE")
    assert response.status_code == 200
    assert response.get_json()["metrics"] == {
        "earnings_quality_score": 82,
        "pe_ratio": 24.5,
        "profit_margin": 18.2,
    }
    assert stock.fetch_calls == 1
    assert plan.recorded == []


def test_advanced_screener_rejects_stock_outside_selected_index(client):
    browser, stock, plan = client
    response = browser.get("/screener-data/nifty-50/PIDILITIND")
    assert response.status_code == 404
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_midcap_150_list_and_screeners_are_available(client):
    browser, stock, plan = client
    listing = browser.get("/midcap-150")
    screening = browser.get("/screening/midcap-150/FEDERALBNK")
    advanced = browser.get("/screener-data/midcap-150/FEDERALBNK")

    assert listing.status_code == 200
    assert listing.get_json()["count"] == 1
    assert screening.status_code == 200
    assert advanced.status_code == 200
    assert advanced.get_json()["symbol"] == "FEDERALBNK"
    assert plan.recorded == []


def test_smallcap_250_list_and_screeners_are_available(client):
    browser, stock, plan = client
    listing = browser.get("/smallcap-250")
    screening = browser.get("/screening/smallcap-250/CESC")
    advanced = browser.get("/screener-data/smallcap-250/CESC")

    assert listing.status_code == 200
    assert listing.get_json()["count"] == 1
    assert screening.status_code == 200
    assert advanced.status_code == 200
    assert advanced.get_json()["symbol"] == "CESC"
    assert plan.recorded == []


def test_wishlist_actions_do_not_consume_stock_quota(client):
    browser, stock, plan = client
    saved = browser.post("/api/wishlist", json={"symbol": "INFY", "company": "Infosys"})
    listed = browser.get("/api/wishlist")
    removed = browser.delete("/api/wishlist/INFY")
    assert saved.status_code == 201
    assert listed.status_code == 200
    assert listed.get_json()["items"][0]["symbol"] == "INFY"
    assert removed.status_code == 200
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_named_wishlist_collection_starts_empty_and_validates_creation(client):
    browser, stock, plan = client
    plan.wishlists = []
    plan.wishlist_items = {}
    assert browser.get("/api/wishlists").get_json() == {"wishlists": [], "limit": 5}
    assert browser.get("/api/wishlist").get_json() == {"items": [], "count": 0}
    created = browser.post("/api/wishlists", json={"name": "  Long term  "})
    assert created.status_code == 201
    descriptor = created.get_json()["wishlist"]
    assert set(descriptor) == {"id", "name", "created_at"}
    assert descriptor["name"] == "Long term"
    assert browser.get("/api/wishlists").get_json() == {"wishlists": [descriptor], "limit": 5}
    assert browser.post("/api/wishlists", json={"name": "LONG TERM"}).status_code == 409
    for name in ("", " \n ", "x" * 41, None, ["name"]):
        assert browser.post("/api/wishlists", json={"name": name}).status_code == 400
    assert browser.post("/api/wishlists", json=["invalid"]).status_code == 400
    for index in range(4):
        assert browser.post("/api/wishlists", json={"name": f"List {index}"}).status_code == 201
    assert browser.post("/api/wishlists", json={"name": "Sixth"}).status_code == 409
    assert len(browser.get("/api/wishlists").get_json()["wishlists"]) == 5
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_selected_wishlist_actions_news_and_screener_stay_in_selected_universe(client):
    browser, stock, plan = client
    plan.allowed = False
    created = browser.post("/api/wishlists", json={"name": "Other stocks"}).get_json()["wishlist"]
    wishlist_id = created["id"]
    assert browser.post("/api/wishlist", json={
        "wishlist_id": wishlist_id, "symbol": "TCS", "company": "Tata Consultancy Services",
    }).status_code == 201
    assert browser.post("/api/wishlist/bulk", json={
        "wishlist_id": wishlist_id, "items": [{"symbol": "HDFCBANK"}, {"symbol": "TCS"}],
    }).status_code == 201
    selected = browser.get(f"/api/wishlist?wishlist_id={wishlist_id}").get_json()
    assert {item["symbol"] for item in selected["items"]} == {"TCS", "HDFCBANK"}
    assert [item["symbol"] for item in browser.get("/api/wishlist?wishlist_id=legacy").get_json()["items"]] == ["INFY"]
    assert browser.get(f"/api/wishlist/news?wishlist_id={wishlist_id}").status_code == 200
    assert {item["symbol"] for item in stock.news_stocks[-1]} == {"TCS", "HDFCBANK"}
    assert browser.get(f"/screener-data/wishlist/INFY?wishlist_id={wishlist_id}").status_code == 404
    assert stock.fetch_calls == 0
    assert browser.get(f"/screener-data/wishlist/TCS?wishlist_id={wishlist_id}").status_code == 200
    assert browser.delete(f"/api/wishlist/TCS?wishlist_id={wishlist_id}").status_code == 200
    assert [item["symbol"] for item in browser.get(f"/api/wishlist?wishlist_id={wishlist_id}").get_json()["items"]] == ["HDFCBANK"]
    assert plan.recorded == []


@pytest.mark.parametrize(("method", "endpoint", "payload"), [
    ("get", "/api/wishlist?wishlist_id=unknown", None),
    ("get", "/api/wishlist/news?wishlist_id=unknown", None),
    ("get", "/screener-data/wishlist/INFY?wishlist_id=unknown", None),
    ("delete", "/api/wishlist/INFY?wishlist_id=unknown", None),
    ("post", "/api/wishlist", {"wishlist_id": "unknown", "symbol": "INFY"}),
    ("post", "/api/wishlist/bulk", {"wishlist_id": "unknown", "items": [{"symbol": "INFY"}]}),
])
def test_unknown_wishlist_is_rejected_before_stock_work(client, method, endpoint, payload):
    browser, stock, plan = client
    response = getattr(browser, method)(endpoint, json=payload)
    assert response.status_code == 404
    assert stock.fetch_calls == 0
    assert stock.news_stocks == []
    assert plan.recorded == []


@pytest.mark.parametrize(("method", "endpoint", "payload"), [
    ("post", "/api/wishlist", {"symbol": "INFY"}),
    ("post", "/api/wishlist/bulk", {"items": [{"symbol": "INFY"}]}),
    ("delete", "/api/wishlist/INFY", None),
])
def test_new_user_wishlist_writes_require_explicit_creation_and_selection(client, method, endpoint, payload):
    browser, stock, plan = client
    plan.wishlists = []
    plan.wishlist_items = {}
    response = getattr(browser, method)(endpoint, json=payload)
    assert response.status_code == 400
    assert browser.get("/api/wishlists").get_json()["wishlists"] == []
    assert stock.fetch_calls == 0
    assert plan.recorded == []


@pytest.mark.parametrize(("method", "endpoint", "payload"), [
    ("get", "/api/wishlists", None),
    ("post", "/api/wishlists", {"name": "New"}),
    ("get", "/api/wishlist?wishlist_id=legacy", None),
    ("get", "/api/wishlist/news?wishlist_id=legacy", None),
    ("get", "/screener-data/wishlist/INFY?wishlist_id=legacy", None),
    ("delete", "/api/wishlist/INFY?wishlist_id=legacy", None),
    ("post", "/api/wishlist", {"wishlist_id": "legacy", "symbol": "INFY"}),
    ("post", "/api/wishlist/bulk", {"wishlist_id": "legacy", "items": [{"symbol": "INFY"}]}),
])
def test_wishlist_endpoints_require_signin(client, method, endpoint, payload):
    browser, stock, plan = client
    with browser.session_transaction() as session:
        session.clear()
    response = getattr(browser, method)(endpoint, json=payload)
    assert response.status_code == 401
    assert response.get_json()["auth_required"] is True
    assert stock.fetch_calls == 0
    assert stock.news_stocks == []
    assert plan.recorded == []


def test_microcap_screening_and_details_preserve_quota_rules(client):
    browser, stock, plan = client
    plan.allowed = False
    listing = browser.get("/microcap-250")
    assert listing.status_code == 200
    assert listing.get_json()["count"] == 4
    assert stock.fetch_calls == 0

    screening = browser.get("/screening/microcap-250/MICRO1")
    advanced = browser.get("/screener-data/microcap-250/MICRO1")
    assert screening.status_code == 200
    assert advanced.status_code == 200
    assert advanced.get_json()["metrics"]["pe_ratio"] == 24.5
    assert plan.recorded == []

    details = browser.get("/search?query=MICRO1")
    assert details.status_code == 403
    assert details.get_json()["plan_limit_reached"] is True
    assert stock.fetch_calls == 2
    plan.allowed = True
    assert browser.get("/search?query=MICRO1").status_code == 200
    assert plan.recorded == ["MICRO1"]


def test_microcap_guest_preview_limit_does_not_restrict_advanced_screener(client):
    browser, stock, plan = client
    with browser.session_transaction() as session:
        session.clear()

    assert browser.get("/microcap-250").status_code == 200
    assert browser.get("/screening/microcap-250/MICRO3").status_code == 200
    locked = browser.get("/screening/microcap-250/MICRO4")
    assert locked.status_code == 403
    assert locked.get_json()["screening_locked"] is True
    assert stock.fetch_calls == 1
    assert browser.get("/screener-data/microcap-250/MICRO4").status_code == 200
    assert plan.recorded == []


@pytest.mark.parametrize(("endpoint", "status"), [
    ("screening", 403), ("screener-data", 404),
])
def test_microcap_screeners_reject_nonmembers_before_fetching(client, endpoint, status):
    browser, stock, plan = client
    response = browser.get(f"/{endpoint}/microcap-250/RELIANCE")
    assert response.status_code == status
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_wishlist_can_be_screened_and_results_bulk_saved_without_quota(client):
    browser, stock, plan = client
    screened = browser.get("/screener-data/wishlist/INFY")
    saved = browser.post("/api/wishlist/bulk", json={"items": [
        {"symbol": "INFY", "company": "Infosys"},
        {"symbol": "TCS", "company": "Tata Consultancy Services"},
        {"symbol": "INFY", "company": "Infosys"},
    ]})

    assert screened.status_code == 200
    assert saved.status_code == 201
    assert saved.get_json()["count"] == 2
    assert {item["symbol"] for item in plan.bulk_saved} == {"INFY", "TCS"}
    assert plan.recorded == []


@pytest.mark.parametrize(("count", "status"), [(500, 201), (501, 400)])
def test_bulk_wishlist_limit_rejects_oversized_requests_without_partial_saves(client, count, status):
    browser, stock, plan = client
    response = browser.post("/api/wishlist/bulk", json={
        "wishlist_id": "legacy",
        "items": [{"symbol": f"STOCK{index}"} for index in range(count)],
    })
    assert response.status_code == status
    if status == 201:
        assert response.get_json()["count"] == count
        assert len(plan.bulk_saved) == count
    else:
        assert "500" in response.get_json()["error"]
        assert plan.bulk_saved == []
        assert [item["symbol"] for item in plan.wishlist_items["legacy"]] == ["INFY"]
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_paid_plan_prices_match_checkout_amounts():
    from services.payment_service import PAID_PLANS

    assert PAID_PLANS == {
        "bronze": {"amount": 1000, "price_rupees": 10, "valid_days": 30},
        "silver": {"amount": 2500, "price_rupees": 25, "valid_days": 30},
        "gold": {"amount": 5000, "price_rupees": 50, "valid_days": 30},
    }


def test_robots_txt_allows_home_and_advertises_sitemap(client):
    browser, _stock, _plan = client
    response = browser.get("/robots.txt")
    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert "Allow: /" in response.text
    assert "Disallow: /api/" in response.text
    assert "Sitemap: https://resultlens.in/sitemap.xml" in response.text


def test_sitemap_contains_canonical_homepage(client):
    browser, _stock, _plan = client
    response = browser.get("/sitemap.xml")
    assert response.status_code == 200
    assert response.mimetype == "application/xml"
    assert "<loc>https://resultlens.in/</loc>" in response.text
    assert "<loc>https://resultlens.in/methodology</loc>" in response.text
    assert "<loc>https://resultlens.in/privacy</loc>" in response.text
    assert "<loc>https://resultlens.in/terms</loc>" in response.text
    assert "<loc>https://resultlens.in/refund-policy</loc>" in response.text
    assert "<loc>https://resultlens.in/about</loc>" in response.text
    assert "<loc>https://resultlens.in/stocks</loc>" in response.text
    assert "<loc>https://resultlens.in/stocks/reliance</loc>" in response.text
    assert "<loc>https://resultlens.in/stocks/pidilitind</loc>" in response.text
    assert "<loc>https://resultlens.in/stocks/micro1</loc>" in response.text


def test_public_stock_pages_are_indexable_without_fetching_financial_data(client):
    browser, stock, plan = client
    directory = browser.get("/stocks")
    assert directory.status_code == 200
    assert 'href="/stocks/reliance"' in directory.text
    assert 'data-index="Nifty Microcap 250"' in directory.text
    assert 'data-indices="Nifty Microcap 250" href="/stocks/micro1"' in directory.text
    assert stock.fetch_calls == 0
    assert plan.recorded == []

    page = browser.get("/stocks/reliance")
    assert page.status_code == 200
    assert "Reliance Industries Quarterly Results Analysis" in page.text
    assert '<link rel="canonical" href="https://resultlens.in/stocks/reliance">' in page.text
    assert 'href="/?query=RELIANCE"' in page.text
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_microcap_public_company_page_opens_correct_symbol_without_quota(client):
    browser, stock, plan = client
    with browser.session_transaction() as session:
        session.clear()
    page = browser.get("/stocks/micro1")
    assert page.status_code == 200
    assert "Microcap Company 1" in page.text
    assert "Nifty Microcap 250" in page.text
    assert 'href="/?query=MICRO1"' in page.text
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_unknown_public_stock_page_returns_not_found(client):
    browser, stock, plan = client
    response = browser.get("/stocks/not-a-stock")
    assert response.status_code == 404
    assert stock.fetch_calls == 0
    assert plan.recorded == []


def test_homepage_exposes_canonical_search_metadata(client):
    browser, _stock, _plan = client
    response = browser.get("/")
    assert response.status_code == 200
    assert '<link rel="canonical" href="https://resultlens.in/">' in response.text
    assert '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">' in response.text
    assert '<meta name="description"' in response.text
    assert '"@type": "WebApplication"' in response.text
    assert 'mailto:resultlens.support@gmail.com' in response.text
    assert 'href="/refund-policy"' in response.text
    assert 'href="/stocks"' in response.text
    assert "By purchasing, you agree to our" in response.text
    assert 'data-index-endpoint="/microcap-250"' in response.text
    assert '<option value="microcap-250">Nifty Microcap 250</option>' in response.text


def test_methodology_page_is_public_and_canonical(client):
    browser, _stock, _plan = client
    response = browser.get("/methodology")
    assert response.status_code == 200
    assert '<link rel="canonical" href="https://resultlens.in/methodology">' in response.text
    assert "Operating-company model" in response.text
    assert "Bank and lender model" in response.text


def test_privacy_page_is_public_and_identifies_contact(client):
    browser, _stock, _plan = client
    response = browser.get("/privacy")
    assert response.status_code == 200
    assert '<link rel="canonical" href="https://resultlens.in/privacy">' in response.text
    assert "G-RY1QK5K7ZT" in response.text
    assert "Optional Google Analytics" in response.text
    assert "resultlens.support@gmail.com" in response.text
    assert "Razorpay processes payment credentials" in response.text


@pytest.mark.parametrize(
    ("path", "canonical", "expected_text"),
    [
        ("/terms", "https://resultlens.in/terms", "Financial-information disclaimer"),
        ("/refund-policy", "https://resultlens.in/refund-policy", "one-time purchases valid for 30 days"),
    ],
)
def test_commercial_policy_pages_are_public(client, path, canonical, expected_text):
    browser, _stock, _plan = client
    response = browser.get(path)
    assert response.status_code == 200
    assert f'<link rel="canonical" href="{canonical}">' in response.text
    assert expected_text in response.text


def test_about_page_identifies_product_operator(client):
    browser, _stock, _plan = client
    response = browser.get("/about")
    assert response.status_code == 200
    assert '<link rel="canonical" href="https://resultlens.in/about">' in response.text
    assert "Raj Gopalachari" in response.text
    assert "resultlens.support@gmail.com" in response.text
