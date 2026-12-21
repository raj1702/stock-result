"""NSE-backed stock-data service."""

import logging
import csv
import math
import os
import re
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from io import StringIO
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Mapping, Optional
from xml.etree import ElementTree
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

import requests

from models import StockData
from services.earnings_truth import build_earnings_truth


logger = logging.getLogger(__name__)


class StockService:
    """Fetch quote and financial metrics from NSE's current public filings."""

    XBRL_HEADERS = {
        "Accept": "application/xml,text/xml,text/html,*/*",
        "Referer": "https://www.nseindia.com/",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    }
    EQUITY_MASTER_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
    NIFTY_50_CONSTITUENTS_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv"
    NIFTY_NEXT_50_CONSTITUENTS_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftynext50list.csv"
    MIDCAP_150_CONSTITUENTS_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv"
    SMALLCAP_250_CONSTITUENTS_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap250list.csv"
    MICROCAP_250_CONSTITUENTS_URL = "https://www.niftyindices.com/IndexConstituent/ind_niftymicrocap250_list.csv"
    UPSTOX_BASE_URL = "https://api.upstox.com/v2/fundamentals"
    FUNDAMENTALS_CACHE_TTL = timedelta(hours=24)
    STOCK_CACHE_TTL = timedelta(hours=12)
    XBRL_CACHE_TTL = timedelta(hours=12)
    YAHOO_VALUATION_CACHE_TTL = timedelta(hours=6)
    NIFTY_50_CACHE_TTL = timedelta(hours=1)
    RESULTS_CALENDAR_CACHE_TTL = timedelta(minutes=30)
    WISHLIST_NEWS_CACHE_TTL = timedelta(minutes=20)
    XBRL_REQUEST_TIMEOUT = 10
    # `jugaad_data.NSELive()` opens the NSE quote page during construction
    # without specifying a timeout.  When NSE does not respond, that blocks a
    # Gunicorn worker until Gunicorn forcefully terminates it.  Keep every
    # request made by this service bounded instead.
    # The public NSE host currently blocks the EC2 egress IP, while the beta
    # host exposes the same public quote and corporate-filings APIs.
    # The NSE beta hostname is currently not resolving from EC2. Use the
    # production host first and keep beta only as a fallback.
    NSE_BASE_URL = "https://www.nseindia.in"
    NSE_FALLBACK_BASE_URLS = ("https://www.nseindia.com", "https://betanseapi.nseindia.com")
    NSE_XBRL_ARCHIVE_HOST = "nsearchives.nseindia.com"
    NSE_REQUEST_TIMEOUT = 5
    # BSE-only securities that a user may reasonably search by their commonly
    # known ticker. Upstox Fundamentals is ISIN-based and supports this path.
    BSE_ONLY_ISINS = {"NSDL": "INE301O01023"}
    # NSE can still return a quote shell for historical, suspended symbols.
    # Preserve common search names that now trade under their successor ticker.
    SYMBOL_ALIASES = {
        "HDFC": "HDFCBANK",
        # LIC trades on NSE as LICI. Without this common-name alias, the short
        # query can fuzzy-match another insurance-related company.
        "LIC": "LICI",
    }

    def __init__(self, api_client=None):
        # An injected client is retained for tests. Production uses the
        # timeout-controlled session below instead of NSELive.
        self.nse_live = api_client
        self._nse_session = requests.Session()
        self._nse_session.headers.update(
            {
                **self.XBRL_HEADERS,
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www.nseindia.in/",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        # Cache successful Upstox responses for a day. This prevents repeated
        # searches from consuming API quota while the Flask process is running.
        self._fundamentals_cache = {}
        self._fundamentals_cache_lock = Lock()
        self._xbrl_cache = {}
        self._xbrl_cache_lock = Lock()
        # Complete stock results are shared by users served by this process.
        # Browser caching separately avoids repeat requests from one device.
        self._stock_cache = {}
        self._stock_cache_lock = Lock()
        self._yahoo_valuation_cache = {}
        self._yahoo_valuation_cache_lock = Lock()
        self._index_constituents_cache = {}
        self._index_constituents_cache_lock = Lock()
        self._results_calendar_cache = {}
        self._results_calendar_cache_lock = Lock()
        self._wishlist_news_cache = {}
        self._wishlist_news_cache_lock = Lock()
        self._stock_events_cache = {}
        self._stock_events_cache_lock = Lock()

    def results_calendar(self, now: Optional[datetime] = None, days: int = 2) -> dict:
        """Return announced NSE board-meeting events over a short date range."""
        india_tz = ZoneInfo("Asia/Kolkata")
        if now is None:
            current = datetime.now(india_tz)
        elif now.tzinfo:
            current = now.astimezone(india_tz)
        else:
            current = now.replace(tzinfo=india_tz)
        today = current.date()
        tomorrow = today + timedelta(days=1)
        days = max(2, min(int(days), 31))
        end_date = today + timedelta(days=days - 1)
        cache_key = (today.isoformat(), days)
        with self._results_calendar_cache_lock:
            cached = self._results_calendar_cache.get(cache_key)
            if (
                cached
                and datetime.utcnow() - cached[0] < self.RESULTS_CALENDAR_CACHE_TTL
            ):
                return deepcopy(cached[1])

        params = {
            "index": "equities",
            "from_date": today.strftime("%d-%m-%Y"),
            "to_date": end_date.strftime("%d-%m-%Y"),
        }
        url = f"{self.NSE_BASE_URL}/api/corporate-board-meetings"
        try:
            response = self._nse_session.get(url, params=params, timeout=self.NSE_REQUEST_TIMEOUT)
            if response.status_code in {401, 403}:
                warmup = self._nse_session.get(
                    f"{self.NSE_BASE_URL}/",
                    timeout=self.NSE_REQUEST_TIMEOUT,
                )
                warmup.raise_for_status()
                response = self._nse_session.get(url, params=params, timeout=self.NSE_REQUEST_TIMEOUT)
            response.raise_for_status()
            meetings = response.json()
            if not isinstance(meetings, list):
                raise ValueError("NSE returned an unexpected results-calendar response")
        except (requests.RequestException, ValueError) as exc:
            logger.warning("NSE results calendar unavailable: %s", exc)
            meetings = []

        grouped = {
            today + timedelta(days=offset): []
            for offset in range(days)
        }
        seen = set()
        for meeting in meetings:
            if not isinstance(meeting, Mapping):
                continue
            try:
                meeting_date = datetime.strptime(str(meeting.get("bm_date") or ""), "%d-%b-%Y").date()
            except ValueError:
                continue
            if meeting_date not in grouped:
                continue
            symbol = str(meeting.get("bm_symbol") or "").strip().upper()
            company = str(meeting.get("sm_name") or symbol).strip()
            purpose = str(meeting.get("bm_purpose") or "Board meeting").strip()
            description = str(meeting.get("bm_desc") or "").strip()
            purpose_text = purpose.casefold()
            description_text = description.casefold()
            other_agenda_terms = (
                "fund raising", "fundraising", "raise funds", "raising of funds",
                "buyback", "bonus issue", "stock split", "sub-division",
                "rights issue", "preferential issue", "merger", "amalgamation",
                "acquisition", "disinvestment",
            )
            is_board_meeting = any(term in purpose_text for term in (
                "board meeting", "meeting of the board", "board of directors",
            ))
            if is_board_meeting:
                category = "board_meetings"
            elif "dividend" in purpose_text:
                category = "dividends"
            elif any(term in purpose_text for term in other_agenda_terms):
                category = "other"
            elif "result" in purpose_text or "earning" in purpose_text:
                category = "results"
            elif "dividend" in description_text:
                category = "dividends"
            elif any(term in description_text for term in other_agenda_terms):
                category = "other"
            elif "result" in description_text or "earning" in description_text:
                category = "results"
            else:
                category = "other"
            unique_key = (meeting_date, symbol, purpose.casefold(), description.casefold())
            if not symbol or unique_key in seen:
                continue
            seen.add(unique_key)
            grouped[meeting_date].append({
                "symbol": symbol,
                "company": company,
                "date": meeting_date.isoformat(),
                "purpose": purpose,
                "description": description,
                "category": category,
            })

        days = []
        for day in grouped:
            label = (
                "Today" if day == today
                else "Tomorrow" if day == tomorrow
                else day.strftime("%A")
            )
            results = sorted(grouped[day], key=lambda item: item["company"].casefold())
            days.append({
                "label": label,
                "date": day.isoformat(),
                "display_date": day.strftime("%d %b %Y"),
                "results": results,
                "count": len(results),
            })
        payload = {
            "days": days,
            "source": "NSE corporate board-meeting filings",
            "generated_at": current.isoformat(),
        }
        with self._results_calendar_cache_lock:
            self._results_calendar_cache[cache_key] = (datetime.utcnow(), payload)
        return deepcopy(payload)

    def wishlist_news(self, stocks: list[Mapping[str, Any]]) -> dict:
        """Return recent Upstox news for exact NSE instruments in a wishlist."""
        wishlist = {}
        for stock in stocks:
            symbol = str(stock.get("symbol") or "").strip().upper()
            if symbol:
                wishlist[symbol] = str(stock.get("company") or symbol).strip()
        if not wishlist:
            return {"items": [], "count": 0, "wishlist_empty": True, "lookback_days": 7}

        token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if not token:
            raise ValueError("Upstox access token is not configured")
        cache_key = tuple(sorted(wishlist))
        with self._wishlist_news_cache_lock:
            cached = self._wishlist_news_cache.get(cache_key)
            if cached and datetime.utcnow() - cached[0] < self.WISHLIST_NEWS_CACHE_TTL:
                return deepcopy(cached[1])

        response = requests.get(self.EQUITY_MASTER_URL, headers=self.XBRL_HEADERS, timeout=20)
        response.raise_for_status()
        instrument_to_stock = {}
        for row in csv.DictReader(StringIO(response.text)):
            normalised = {str(key).strip().upper(): value for key, value in row.items()}
            symbol = str(normalised.get("SYMBOL") or "").strip().upper()
            isin = str(normalised.get("ISIN NUMBER") or "").strip().upper()
            if symbol in wishlist and isin:
                instrument_to_stock[f"NSE_EQ|{isin}"] = {
                    "symbol": symbol,
                    "company": wishlist[symbol],
                }

        instrument_keys = sorted(instrument_to_stock)
        articles = {}
        news_url = "https://api.upstox.com/v2/news"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        for offset in range(0, len(instrument_keys), 30):
            batch = instrument_keys[offset:offset + 30]
            news_response = requests.get(
                news_url,
                params={
                    "category": "instrument_keys",
                    "instrument_keys": ",".join(batch),
                    "page_number": 1,
                    "page_size": 100,
                },
                headers=headers,
                timeout=20,
            )
            news_response.raise_for_status()
            payload = news_response.json()
            if payload.get("status") != "success" or not isinstance(payload.get("data"), Mapping):
                raise ValueError("Upstox returned an unexpected news response")
            for instrument_key, items in payload["data"].items():
                stock = instrument_to_stock.get(instrument_key)
                if not stock or not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    heading = str(item.get("heading") or "").strip()
                    article_link = str(item.get("article_link") or "").strip()
                    parsed_link = urlparse(article_link)
                    if not heading or parsed_link.scheme not in {"http", "https"} or not parsed_link.netloc:
                        continue
                    # Upstox can return the same story more than once with a
                    # different tracking URL. Use the normalised headline as
                    # the primary identity so both wishlist and stock news
                    # render one copy of the story.
                    article_key = re.sub(r"\W+", "", heading.casefold())
                    published_ms = self._number(item.get("published_time"))
                    existing = articles.get(article_key)
                    if existing:
                        if stock["symbol"] not in existing["symbols"]:
                            existing["symbols"].append(stock["symbol"])
                        continue
                    published_at = (
                        datetime.fromtimestamp(published_ms / 1000, timezone.utc).isoformat()
                        if published_ms and published_ms > 0 else None
                    )
                    articles[article_key] = {
                        "heading": heading,
                        "summary": str(item.get("summary") or "").strip(),
                        "article_link": article_link,
                        "published_time": int(published_ms) if published_ms else 0,
                        "published_at": published_at,
                        "symbols": [stock["symbol"]],
                    }

        items = sorted(
            articles.values(),
            key=lambda article: article["published_time"],
            reverse=True,
        )
        result = {
            "items": items,
            "count": len(items),
            "wishlist_empty": False,
            "lookback_days": 7,
            "source": "Upstox News",
        }
        with self._wishlist_news_cache_lock:
            self._wishlist_news_cache[cache_key] = (datetime.utcnow(), result)
        return deepcopy(result)

    def upcoming_stock_events(
        self, symbol: str, days: int = 30, now: Optional[datetime] = None
    ) -> dict:
        """Return a stock's announced NSE board meetings over the next month."""
        symbol = self._normalise_symbol(symbol)
        india_tz = ZoneInfo("Asia/Kolkata")
        if now is None:
            current = datetime.now(india_tz)
        elif now.tzinfo:
            current = now.astimezone(india_tz)
        else:
            current = now.replace(tzinfo=india_tz)
        start_date = current.date()
        end_date = start_date + timedelta(days=max(1, min(days, 30)))
        cache_key = (symbol, start_date.isoformat(), end_date.isoformat())
        with self._stock_events_cache_lock:
            cached = self._stock_events_cache.get(cache_key)
            if cached and datetime.utcnow() - cached[0] < self.RESULTS_CALENDAR_CACHE_TTL:
                return deepcopy(cached[1])

        url = f"{self.NSE_BASE_URL}/api/corporate-board-meetings"
        params = {
            "index": "equities",
            "symbol": symbol,
            "from_date": start_date.strftime("%d-%m-%Y"),
            "to_date": end_date.strftime("%d-%m-%Y"),
        }
        try:
            response = self._nse_session.get(url, params=params, timeout=self.NSE_REQUEST_TIMEOUT)
            if response.status_code in {401, 403}:
                warmup = self._nse_session.get(
                    f"{self.NSE_BASE_URL}/",
                    timeout=self.NSE_REQUEST_TIMEOUT,
                )
                warmup.raise_for_status()
                response = self._nse_session.get(url, params=params, timeout=self.NSE_REQUEST_TIMEOUT)
            response.raise_for_status()
            meetings = response.json()
            if not isinstance(meetings, list):
                raise ValueError("NSE returned an unexpected stock-events response")
        except (requests.RequestException, ValueError) as exc:
            logger.warning("NSE stock-events unavailable for %s: %s", symbol, exc)
            meetings = []

        items = []
        seen = set()
        for meeting in meetings:
            if not isinstance(meeting, Mapping):
                continue
            meeting_symbol = str(meeting.get("bm_symbol") or "").strip().upper()
            if meeting_symbol != symbol:
                continue
            try:
                meeting_date = datetime.strptime(str(meeting.get("bm_date") or ""), "%d-%b-%Y").date()
            except ValueError:
                continue
            if not start_date <= meeting_date <= end_date:
                continue
            purpose = str(meeting.get("bm_purpose") or "Board meeting").strip()
            description = str(meeting.get("bm_desc") or "").strip()
            unique_key = (meeting_date, purpose.casefold(), description.casefold())
            if unique_key in seen:
                continue
            seen.add(unique_key)
            items.append({
                "symbol": symbol,
                "date": meeting_date.isoformat(),
                "display_date": meeting_date.strftime("%d %b %Y"),
                "purpose": purpose,
                "description": description,
            })
        items.sort(key=lambda item: (item["date"], item["purpose"].casefold()))
        result = {"items": items, "count": len(items), "lookahead_days": (end_date - start_date).days}
        with self._stock_events_cache_lock:
            self._stock_events_cache[cache_key] = (datetime.utcnow(), result)
        return deepcopy(result)

    def nifty_50_constituents(self) -> list[dict]:
        """Return the current NIFTY 50 equity constituents from NSE."""
        return self._index_constituents("nifty-50", self.NIFTY_50_CONSTITUENTS_URL)

    def nifty_next_50_constituents(self) -> list[dict]:
        """Return the current NIFTY Next 50 equity constituents from NSE."""
        return self._index_constituents(
            "nifty-next-50", self.NIFTY_NEXT_50_CONSTITUENTS_URL
        )

    def midcap_150_constituents(self) -> list[dict]:
        """Return the current NIFTY Midcap 150 equity constituents from NSE."""
        return self._index_constituents(
            "midcap-150", self.MIDCAP_150_CONSTITUENTS_URL
        )

    def smallcap_250_constituents(self) -> list[dict]:
        """Return the current NIFTY Smallcap 250 equity constituents from NSE."""
        return self._index_constituents(
            "smallcap-250", self.SMALLCAP_250_CONSTITUENTS_URL
        )

    def microcap_250_constituents(self) -> list[dict]:
        """Return the current NIFTY Microcap 250 equity constituents from NSE."""
        return self._index_constituents(
            "microcap-250", self.MICROCAP_250_CONSTITUENTS_URL
        )

    def _index_constituents(self, cache_key: str, source_url: str) -> list[dict]:
        with self._index_constituents_cache_lock:
            cached = self._index_constituents_cache.get(cache_key)
            if cached and datetime.utcnow() - cached[0] < self.NIFTY_50_CACHE_TTL:
                return deepcopy(cached[1])
        response = requests.get(
            source_url,
            headers=self.XBRL_HEADERS,
            timeout=20,
        )
        response.raise_for_status()
        constituents = []
        seen = set()
        for row in csv.DictReader(StringIO(response.text)):
            normalised = {str(key).strip().upper(): value for key, value in row.items()}
            symbol = str(normalised.get("SYMBOL") or "").strip().upper()
            if not symbol or symbol in seen:
                continue
            company = str(normalised.get("COMPANY NAME") or symbol).strip()
            seen.add(symbol)
            constituents.append({"symbol": symbol, "company": company})
        if not constituents:
            raise ValueError("NSE returned no index constituents")
        constituents.sort(key=lambda item: item["company"].upper())
        with self._index_constituents_cache_lock:
            self._index_constituents_cache[cache_key] = (datetime.utcnow(), constituents)
        return deepcopy(constituents)

    def fetch_stock_data(self, symbol: str) -> StockData:
        """Return NSE quote, valuation, margin, revenue-growth, and profit-growth metrics."""
        nse_symbol = self._normalise_symbol(symbol)
        with self._stock_cache_lock:
            cached = self._stock_cache.get(nse_symbol)
            if cached and datetime.utcnow() - cached[0] < self.STOCK_CACHE_TTL:
                return deepcopy(cached[1])
            if cached:
                self._stock_cache.pop(nse_symbol, None)
        known_isin = self.BSE_ONLY_ISINS.get(nse_symbol)
        fallback = {}
        try:
            quote = self._get_quote(nse_symbol)
            quote_metadata = self._quote_metadata(quote)
            pe_ratio = self._number(
                quote.get("secInfo", {}).get("pdSymbolPe")
                or quote_metadata.get("pdSymbolPe")
            )
            # NSE does not publish a trailing P/E for every security. Use the
            # existing Yahoo fallback only when NSE leaves that valid field
            # blank; loss-making companies can still have no meaningful P/E.
            if not pe_ratio:
                pe_ratio = self._yahoo_pe_ratio(nse_symbol)
            last_close_price, last_close_date = self._last_completed_close(
                nse_symbol, quote
            )
            market_cap_crore = self._market_cap_crore(quote)
            market_cap_source = "NSE"
            if not market_cap_crore:
                market_cap_crore = self._yahoo_market_cap_crore(nse_symbol)
                market_cap_source = "Yahoo Finance" if market_cap_crore else ""
        except Exception as exc:
            logger.warning("Unable to fetch NSE quote for %s: %s", nse_symbol, exc)
            if not known_isin:
                return self._empty_data(nse_symbol)
            # NSDL is BSE-only, so there is no NSE quote to read. Continue to
            # the ISIN-based Upstox Fundamentals fallback instead.
            quote = {}
            pe_ratio = 0.0
            last_close_price, last_close_date = 0.0, ""
            market_cap_crore = 0.0
            market_cap_source = ""

        try:
            (
                latest,
                previous,
                ocf_latest,
                ocf_previous,
                fcf_latest,
                fcf_previous,
                net_debt_latest,
                net_debt_previous,
                loan_book_latest,
                loan_book_previous,
                interest_income_latest,
                interest_income_previous,
            ) = self._financial_filing_metrics(nse_symbol)
            # Some NSE symbols return an empty filing payload instead of an
            # error. Treat that as unavailable data so the AI fallback runs.
            if not latest.get("revenue") or not previous.get("revenue"):
                raise RuntimeError("NSE filing has no comparable revenue data")
        except Exception as exc:
            logger.warning("Unable to fetch NSE financial filings for %s: %s", nse_symbol, exc)
            # The quote response normally includes the exact ISIN. Prefer it
            # over downloading a separate NSE security-master CSV, which can
            # be intermittently unavailable or delayed after a listing.
            quote_isin = str(
                self._quote_metadata(quote).get("isin")
                or self._quote_metadata(quote).get("isinCode")
                or ""
            ).strip()
            fallback = self._upstox_fundamentals(
                nse_symbol,
                quote_isin or known_isin or None,
                include_financial_rows=self._is_lender(quote),
            )
            latest, previous = fallback.get("latest", {}), fallback.get("previous", {})
            ocf_latest, ocf_previous = fallback.get("ocf_latest", {}), fallback.get("ocf_previous", {})
            fcf_latest, fcf_previous = fallback.get("fcf_latest", {}), fallback.get("fcf_previous", {})
            net_debt_latest = fallback.get("net_debt_latest", {})
            net_debt_previous = fallback.get("net_debt_previous", {})
            loan_book_latest, loan_book_previous = {}, {}
            interest_income_latest, interest_income_previous = {}, {}
            pe_ratio = self._number(fallback.get("pe_ratio")) or pe_ratio

        # ROCE is a latest-value ratio supplied by Upstox.  Fetch it even when
        # the quarterly financial data came successfully from NSE, because the
        # NSE filing path does not currently expose a ready-made ROCE ratio.
        roce = fallback.get("roce")
        if roce is None:
            quote_isin = str(
                self._quote_metadata(quote).get("isin")
                or self._quote_metadata(quote).get("isinCode")
                or ""
            ).strip()
            if quote_isin:
                try:
                    roce = self._upstox_latest_roce(quote_isin)
                except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
                    logger.warning("Unable to fetch latest ROCE for %s: %s", nse_symbol, exc)

        current_revenue = self._number(latest.get("revenue"))
        current_profit = self._number(latest.get("profit"))
        previous_revenue = self._number(previous.get("revenue"))
        previous_profit = self._number(previous.get("profit"))
        profit_margin = (current_profit / current_revenue) * 100 if current_revenue else 0.0
        previous_profit_margin = (
            (previous_profit / previous_revenue) * 100 if previous_revenue else 0.0
        )
        profit_margin_yoy_change = profit_margin - previous_profit_margin
        yoy_revenue = self._growth(current_revenue, previous_revenue)
        yoy_profit = self._growth(current_profit, previous_profit)
        operating_cash_flow_yoy = self._growth(
            ocf_latest.get("operating_cash_flow"),
            ocf_previous.get("operating_cash_flow"),
        )
        free_cash_flow_yoy = self._growth(
            fcf_latest.get("free_cash_flow"), fcf_previous.get("free_cash_flow")
        )
        net_debt_yoy = self._growth(
            net_debt_latest.get("net_debt"), net_debt_previous.get("net_debt")
        )
        total_borrowings = self._number(net_debt_latest.get("total_borrowings"))
        equity = self._number(net_debt_latest.get("equity"))
        debt_to_equity = total_borrowings / equity if equity else 0.0
        metrics = {
            "symbol": nse_symbol,
            "pe_ratio": round(pe_ratio, 2),
            "last_close_price": round(last_close_price, 2),
            "last_close_date": last_close_date,
            "market_cap_crore": round(market_cap_crore, 2),
            "market_cap_source": market_cap_source,
            "roce": round(roce, 2) if roce is not None else None,
            "profit_margin": round(profit_margin, 2),
            "profit_margin_yoy_change": round(profit_margin_yoy_change, 2),
            "yoy_revenue": round(yoy_revenue, 2),
            "yoy_profit": round(yoy_profit, 2),
            "operating_cash_flow_yoy": round(operating_cash_flow_yoy, 2),
            "free_cash_flow_yoy": round(free_cash_flow_yoy, 2),
            "net_debt_yoy": round(net_debt_yoy, 2),
            "debt_to_equity": round(debt_to_equity, 2),
            "data_note": "Source of truth: NSE corporate financial filings.",
        }
        if fallback.get("latest", {}).get("upstox_generated"):
            # Do not represent line items that Upstox did not supply as zero.
            # Zero is a meaningful financial value, whereas these are unknown.
            if not fcf_latest or not fcf_previous:
                metrics.pop("free_cash_flow_yoy")
            if not net_debt_latest or not net_debt_previous:
                metrics.pop("net_debt_yoy")
                metrics.pop("debt_to_equity")
            metrics["data_note"] = "Source of truth: Upstox Fundamentals."
        elif fallback.get("error"):
            metrics["data_note"] = (
                "Source of truth: NSE quote only — comparable NSE financial filings "
                f"and the Upstox fallback were unavailable: {fallback['error']}"
            )
        if self._is_financial_company(quote):
            metrics.pop("net_debt_yoy", None)
            metrics.pop("debt_to_equity", None)
        if self._is_lender(quote):
            metrics["loan_book_yoy"] = round(
                self._growth(
                    loan_book_latest.get("loan_book"), loan_book_previous.get("loan_book")
                ),
                2,
            )
            metrics["interest_income_yoy"] = round(
                self._growth(
                    interest_income_latest.get("interest_income"),
                    interest_income_previous.get("interest_income"),
                ),
                2,
            )
        # The page uses period-level values rather than the YoY summary above.
        # Keep the API summary fields for existing API consumers, but include a
        # presentation-ready table for the web page.
        quarterly_results = self._quarterly_results(
            nse_symbol, include_financial_rows=self._is_lender(quote)
        )
        # The NSE summary and NSE quarterly-history feeds can fail
        # independently. If the summary worked but the history did not, fetch
        # Upstox here as a second source instead of treating an upcoming,
        # unreported quarter as though it should already exist. The table must
        # always be based on the five latest *reported* quarters.
        if not quarterly_results["quarters"]:
            quarterly_fallback = fallback
            if not quarterly_fallback.get("quarterly_results"):
                quote_isin = str(
                    self._quote_metadata(quote).get("isin")
                    or self._quote_metadata(quote).get("isinCode")
                    or known_isin
                    or ""
                ).strip()
                quarterly_fallback = self._upstox_fundamentals(
                    nse_symbol,
                    quote_isin or None,
                    include_financial_rows=self._is_lender(quote),
                )
            if quarterly_fallback.get("quarterly_results", {}).get("quarters"):
                quarterly_results = quarterly_fallback["quarterly_results"]
        metrics["quarterly_results"] = quarterly_results
        # The recommendation must use the same latest-quarter YoY PAT value
        # that the user sees in the comparison table. A separate filing-level
        # summary can exist even when that particular quarter has no valid
        # prior-year comparison (as with MCX Q1 FY2027).
        yoy_pat_row = next(
            (
                row for row in quarterly_results.get("comparisons", {}).get("yoy", [])
                if row.get("key") == "profit"
            ),
            {},
        )
        yoy_pat_values = yoy_pat_row.get("values", [])
        latest_yoy_pat = yoy_pat_values[-1] if yoy_pat_values else None
        yoy_pat_available = (
            latest_yoy_pat is not None
            and math.isfinite(self._number(latest_yoy_pat))
        )
        if yoy_pat_available:
            # Keep the calculation identical to the value displayed for the
            # latest quarter, rather than mixing two financial data scopes.
            yoy_profit = self._number(latest_yoy_pat)
            metrics["yoy_profit"] = round(yoy_profit, 2)
        metrics["analysis"] = self._earnings_quality_analysis(
            quarterly_results,
            is_lender=self._is_lender(quote),
        )
        with self._stock_cache_lock:
            self._stock_cache[nse_symbol] = (datetime.utcnow(), deepcopy(metrics))
        return metrics

    def _earnings_quality_analysis(
        self, quarterly_results: Mapping[str, Any], *, is_lender: bool = False
    ) -> dict:
        """Score the persistence and alignment of reported quarterly metrics.

        Component weights total 100. Earned points are normalized against the
        weights for which usable data exists, so missing observations are not
        silently treated as zero.
        This is a descriptive results-quality score, not a price recommendation.
        """
        quarters = quarterly_results.get("quarters", [])
        rows = {
            row.get("key"): row
            for row in quarterly_results.get("rows", [])
            if isinstance(row, Mapping) and row.get("key")
        }
        if not quarters:
            return {
                "available": False,
                "error": (
                    "Quarterly result history is not yet available for this stock. "
                    "The score will appear after reported quarterly data is published."
                ),
            }

        def numeric_values(key: str) -> list[Optional[float]]:
            values = rows.get(key, {}).get("values", [])
            return [
                self._number(value) if value is not None else None
                for value in values
            ]

        def consistency_component(key: str, label: str, weight: int) -> dict:
            values = numeric_values(key)
            # Some metrics, especially a lender's loan book, are disclosed
            # half-yearly. Compare consecutive *reported* observations rather
            # than requiring values in adjacent quarterly columns.
            reported_values = [value for value in values if value is not None]
            transitions = list(zip(reported_values, reported_values[1:]))
            if not transitions:
                return {
                    "key": key, "label": label, "weight": weight,
                    "available": False, "earned": None,
                    "explanation": "Not enough reported quarters to measure consistency.",
                }
            improving = sum(current > previous for previous, current in transitions)
            unchanged = sum(current == previous for previous, current in transitions)
            ratio = (improving + (0.5 * unchanged)) / len(transitions)
            earned = weight * ratio
            latest = next((value for value in reversed(values) if value is not None), None)
            trend_word = (
                "consistent" if ratio >= 0.75
                else "mixed" if ratio >= 0.4
                else "weak"
            )
            explanation = (
                f"Improved in {improving} of {len(transitions)} comparable "
                f"reported-period moves; trend is {trend_word}."
            )
            if key == "loan_book" and len(reported_values) < len(values):
                explanation += " Blank quarters were skipped to support half-yearly reporting."
            if key == "profit" and latest is not None and latest <= 0:
                narrowing_losses = sum(
                    previous < 0 and current > previous
                    for previous, current in transitions
                )
                if narrowing_losses:
                    explanation += (
                        f" Loss narrowed in {narrowing_losses} of {len(transitions)} "
                        "comparable moves; this improvement earns PAT-consistency points "
                        "even though the latest quarter remains loss-making."
                    )
                else:
                    explanation += " The latest quarter remains loss-making."
            return {
                "key": key, "label": label, "weight": weight,
                "available": True, "earned": round(earned, 1),
                "improving_periods": improving,
                "comparable_periods": len(transitions),
                "consistency_ratio": round(ratio, 4),
                "explanation": explanation,
            }

        def margin_component(key: str, label: str, weight: int) -> dict:
            values = numeric_values(key)
            reported_values = [value for value in values if value is not None]
            transitions = list(zip(reported_values, reported_values[1:]))
            latest = next((value for value in reversed(values) if value is not None), None)
            if latest is None or not transitions:
                return {
                    "key": key, "label": label, "weight": weight,
                    "available": False, "earned": None,
                    "explanation": "Not enough reported margin data to score.",
                }
            improving = sum(current > previous for previous, current in transitions)
            unchanged = sum(current == previous for previous, current in transitions)
            ratio = (improving + (0.5 * unchanged)) / len(transitions)
            trend_points = (weight / 2) * ratio
            sustained_loss_recovery = (
                latest <= 0 and len(transitions) >= 2
                and improving == len(transitions)
            )
            # Consistency is scored per component. A margin that improves in
            # every comparable quarter earns full credit even if it has not yet
            # crossed above zero; weaker metrics lose points independently.
            profitability_points = (
                weight / 2 if latest > 0
                else weight / 2 if sustained_loss_recovery
                else 0
            )
            earned = profitability_points + trend_points
            return {
                "key": key, "label": label, "weight": weight,
                "available": True, "earned": round(earned, 1),
                "improving_periods": improving,
                "comparable_periods": len(transitions),
                "consistency_ratio": round(ratio, 4),
                "explanation": (
                    f"Latest margin is {latest:.2f}% and improved in {improving} of "
                    f"{len(transitions)} comparable reported-period moves. "
                    + (
                        "The margin remains negative, but continuous improvement across "
                        "every comparable reported period earns full component credit."
                        if sustained_loss_recovery else
                        "Half the points measure positive profitability and half measure consistency."
                    )
                ),
            }

        if is_lender:
            components = [
                consistency_component("revenue", "Revenue / total-income consistency", 20),
                consistency_component("net_interest_income", "NII consistency", 20),
                consistency_component("profit", "PAT consistency", 20),
                margin_component("profit_margin", "Profit margin", 20),
                consistency_component("loan_book", "Loan-book consistency", 20),
            ]
        else:
            components = [
                consistency_component("revenue", "Revenue consistency", 25),
                consistency_component("profit", "PAT consistency", 25),
                margin_component("profit_margin", "Profit margin", 20),
                consistency_component("operating_profit", "Operating-profit consistency", 15),
                margin_component("operating_margin", "Operating margin", 15),
            ]

        # Treat a fully aligned recovery as earnings quality even when the
        # business has not crossed into profit yet. This exception is deliberately
        # strict: every model component must be available and must improve in
        # every comparable reported period (with at least two transitions).
        all_metrics_continuously_improving = (
            all(component["available"] for component in components)
            and all(
                component.get("comparable_periods", 0) >= 2
                and component.get("consistency_ratio") == 1
                for component in components
            )
        )
        def latest_yoy(key: str) -> Optional[float]:
            row = next((
                item for item in quarterly_results.get("comparisons", {}).get("yoy", [])
                if item.get("key") == key
            ), None)
            values = row.get("values", []) if row else []
            value = values[-1] if values else None
            return self._number(value) if value is not None else None

        # PAT growth without revenue support is less durable when it is driven
        # by margin expansion. Apply a visible, auditable quality adjustment.
        revenue_component = next(c for c in components if c["key"] == "revenue")
        pat_component = next(c for c in components if c["key"] == "profit")
        pat_yoy = latest_yoy("profit")
        revenue_yoy = latest_yoy("revenue")
        profit_margin_yoy = latest_yoy("profit_margin")
        operating_margin_yoy = latest_yoy("operating_margin")
        expanding_margins = [
            label for label, value in (
                ("profit margin", profit_margin_yoy),
                ("operating margin", operating_margin_yoy),
            ) if value is not None and value > 0
        ]
        if (
            not all_metrics_continuously_improving
            and pat_component.get("consistency_ratio") != 1
            and pat_component["available"] and revenue_component["available"]
            and pat_yoy is not None and pat_yoy > 0 and expanding_margins
        ):
            original_pat_points = pat_component["earned"]
            revenue_ratio = revenue_component.get("consistency_ratio", 0)
            pat_ratio = pat_component.get("consistency_ratio", 0)
            if revenue_yoy is not None and revenue_yoy <= 0:
                pat_component["earned"] = round(
                    min(original_pat_points, pat_component["weight"] * 0.4), 1
                )
                penalty_reason = "latest revenue did not grow"
            elif revenue_ratio < 0.5 and pat_ratio > revenue_ratio:
                pat_component["earned"] = round(original_pat_points * 0.7, 1)
                penalty_reason = "revenue was inconsistent across the reported periods"
            else:
                penalty_reason = ""
            if penalty_reason and pat_component["earned"] < original_pat_points:
                margin_text = " and ".join(expanding_margins)
                pat_component["quality_adjustment"] = round(
                    original_pat_points - pat_component["earned"], 1
                )
                pat_component["explanation"] += (
                    f" PAT points were reduced from {original_pat_points:.1f} to "
                    f"{pat_component['earned']:.1f} because {penalty_reason} while "
                    f"{margin_text} expanded. This PAT growth appears margin-led and "
                    "may be less sustainable without revenue growth."
                )

        available = [component for component in components if component["available"]]
        available_weight = sum(component["weight"] for component in available)
        earned_points = sum(component["earned"] for component in available)
        if not available_weight:
            return {
                "available": False,
                "components": components,
                "error": "Reported metrics are insufficient to calculate an earnings quality score.",
            }
        score = round((earned_points / available_weight) * 100)
        if score >= 80:
            rating, category = "Strong", "strong"
        elif score >= 65:
            rating, category = "Healthy", "healthy"
        elif score >= 50:
            rating, category = "Mixed", "mixed"
        elif score >= 35:
            rating, category = "Weak", "weak"
        else:
            rating, category = "Fragile", "weak"

        primary_key = "net_interest_income" if is_lender else "revenue"
        primary_label = "NII" if is_lender else "Revenue"
        primary_yoy = latest_yoy(primary_key)
        margin_yoy = latest_yoy("profit_margin")
        operating_key = "loan_book" if is_lender else "operating_profit"
        operating_label = "Loan book" if is_lender else "Operating profit"
        operating_yoy = latest_yoy(operating_key)
        insights = []
        if all_metrics_continuously_improving:
            insights.append(
                "Every scored metric improved in each comparable reported period. "
                "The company remains in recovery where values are still negative, but the improvement is broad and uninterrupted."
            )
        if pat_yoy is not None and primary_yoy is not None:
            gap = pat_yoy - primary_yoy
            if pat_yoy > 0 and primary_yoy <= 0:
                insights.append(
                    f"PAT grew {pat_yoy:.2f}% while {primary_label} did not grow. "
                    "Profit growth is not supported by topline growth; review margins, other income, tax and exceptional items."
                )
            elif gap >= 15:
                if margin_yoy is not None and margin_yoy > 0:
                    insights.append(
                        f"PAT growth exceeded {primary_label} growth by {gap:.2f} percentage points, "
                        f"while profit margin improved {margin_yoy:.2f}%. Margin expansion supported earnings, "
                        "but its repeatability should be checked."
                    )
                else:
                    insights.append(
                        f"PAT growth exceeded {primary_label} growth by {gap:.2f} percentage points without "
                        "clear margin support. Other income, tax or exceptional items may have influenced PAT."
                    )
            elif primary_yoy > 0 and pat_yoy < 0:
                insights.append(
                    f"{primary_label} grew {primary_yoy:.2f}%, but PAT fell {abs(pat_yoy):.2f}%, indicating cost or margin pressure."
                )
            elif primary_yoy > 0 and pat_yoy > 0:
                insights.append(
                    f"{primary_label} and PAT both grew YoY, providing broader support for the latest earnings."
                )
        if operating_yoy is not None and primary_yoy is not None:
            if operating_yoy < primary_yoy - 10:
                insights.append(
                    f"{operating_label} growth trails {primary_label} growth, suggesting weaker operating conversion."
                )
            elif operating_yoy > 0:
                insights.append(f"{operating_label} also grew YoY, supporting operating momentum.")
        if not insights:
            insights.append(
                "The score reflects the available quarterly trends; review the detailed metrics and filings for one-off items."
            )

        truth = build_earnings_truth(
            quarterly_results, is_lender=is_lender, number=self._number
        )

        return {
            "available": True,
            "score": score,
            "rating": rating,
            "category": category,
            "components": components,
            "earned_points": round(earned_points, 1),
            "available_weight": available_weight,
            "total_weight": 100,
            "coverage_percent": round(available_weight),
            "is_lender_model": bool(is_lender),
            "latest_quarter_label": str(quarters[-1].get("label") or "Latest quarter"),
            "insights": insights,
            "method_note": (
                "Score = earned component points ÷ available component weights × 100. "
                "Component weights total 100. Consistency compares consecutive reported "
                "values and skips blank periods; PAT may be discounted when margin-led "
                "growth lacks revenue support."
            ),
            "truth_engine": truth,
        }

    def _quarterly_results(self, symbol: str, include_financial_rows: bool) -> dict:
        """Return the five most recent NSE reporting periods as table rows.

        NSE's filing feed can include both standalone and consolidated entries
        for one reporting date. Prefer consolidated statements and keep one
        filing per date so each column represents a single quarter.
        """
        try:
            # The beta NSE endpoint may return only the current filing pair
            # for small pages. Request the full available page so the latest
            # five reported quarters can be selected locally.
            response = self._corporate_integrated_filing(symbol, size=500)
            filings = response.get("data", [])
            if not isinstance(filings, list):
                raise ValueError("NSE returned no financial filings")
            candidates = self._preferred_filings(filings)
            unique_filings = {}
            for filing in candidates:
                period = self._filing_date(filing)
                if period:
                    unique_filings.setdefault(period.date(), filing)
            filings_by_recency = sorted(unique_filings.items(), reverse=True)
            # The UI displays five quarters but its QoQ/YoY panel compares
            # only the newest quarter. We therefore need those five filings
            # plus just the same quarter one year earlier—not nine files.
            displayed_by_recency = filings_by_recency[:5]
            if displayed_by_recency:
                newest_period = displayed_by_recency[0][0]
                prior_year = next(
                    (
                        item for item in filings_by_recency[5:]
                        if item[0].month == newest_period.month
                        and item[0].year == newest_period.year - 1
                    ),
                    None,
                )
                selected_filings = displayed_by_recency + ([prior_year] if prior_year else [])
            else:
                selected_filings = []
            # Tables read naturally from the oldest period at left to the
            # newest reported period at right.
            latest_five = list(reversed(displayed_by_recency))
            if len(latest_five) < 5:
                comparison_history = self._nse_comparison_quarterly_results(symbol)
                if comparison_history.get("quarters"):
                    return comparison_history
            if not latest_five:
                return {"quarters": [], "rows": []}

            periods = []
            metrics_by_period = {}
            values_by_metric = {
                "profit": [],
                "revenue": [],
                "operating_profit": [],
                "net_interest_income": [],
                "loan_book": [],
            }
            # NSE XBRL files are independent. Fetch a small bounded batch in
            # parallel, instead of serially waiting up to 10 seconds per file.
            with ThreadPoolExecutor(max_workers=3) as executor:
                pending = {
                    executor.submit(self._xbrl_metrics, filing): period
                    for period, filing in selected_filings
                }
                for task in as_completed(pending):
                    period = pending[task]
                    try:
                        metrics_by_period[period] = task.result()
                    except (requests.RequestException, ElementTree.ParseError, ValueError) as exc:
                        logger.warning("Unable to read NSE XBRL filing for table %s: %s", symbol, exc)
                        metrics_by_period[period] = {}
            for period, _filing in latest_five:
                filing_values = metrics_by_period[period]
                periods.append({"label": self._quarter_label(period), "date": period.isoformat()})
                for metric in values_by_metric:
                    value = filing_values.get(metric)
                    # None represents an unavailable line item. It must not be
                    # displayed as ₹0.00 crore, which would be misleading.
                    values_by_metric[metric].append(
                        round(self._number(value) / 10_000_000, 2) if value else None
                    )

            rows = [
                {"key": "profit", "label": "PAT", "unit": "₹ crore", "values": values_by_metric["profit"]},
                {"key": "revenue", "label": "Revenue", "unit": "₹ crore", "values": values_by_metric["revenue"]},
            ]
            if not include_financial_rows:
                rows.extend([
                    {"key": "operating_profit", "label": "EBITDA", "unit": "₹ crore", "values": values_by_metric["operating_profit"]},
                    {
                        "key": "operating_margin", "label": "Operating margin", "unit": "%",
                        "values": [
                            round((operating_profit / revenue) * 100, 2)
                            if operating_profit is not None and revenue not in (None, 0) else None
                            for operating_profit, revenue in zip(values_by_metric["operating_profit"], values_by_metric["revenue"])
                        ],
                    },
                ])
            rows.append({
                "key": "profit_margin", "label": "Profit margin", "unit": "%",
                "values": [
                    round((profit / revenue) * 100, 2)
                    if profit is not None and revenue not in (None, 0) else None
                    for profit, revenue in zip(values_by_metric["profit"], values_by_metric["revenue"])
                ],
            })
            if include_financial_rows:
                rows.extend([
                    {
                        "key": "net_interest_income", "label": "NII",
                        "unit": "₹ crore", "values": values_by_metric["net_interest_income"],
                    },
                    {
                        "key": "loan_book", "label": "Loan book",
                        "unit": "₹ crore", "values": values_by_metric["loan_book"],
                    },
                ])
            return {
                "quarters": periods,
                "rows": rows,
                "comparisons": self._quarterly_comparisons(
                    metrics_by_period, [period for period, _ in latest_five], include_financial_rows
                ),
            }
        except Exception as exc:
            logger.warning("Unable to create quarterly table for %s: %s", symbol, exc)
            return {"quarters": [], "rows": []}

    def _nse_comparison_quarterly_results(self, symbol: str) -> dict:
        """Use NSE's compact quarterly-comparison feed when filing history is incomplete."""
        try:
            payload = self._nse_json(
                "/api/results-comparision",
                {"symbol": symbol},
            )
            records = payload.get("resCmpData", [])
            if not isinstance(records, list):
                return {"quarters": [], "rows": []}

            def value(record, *keys):
                for key in keys:
                    if record.get(key) not in (None, "", "-"):
                        return self._number(record.get(key))
                return None

            parsed = []
            for record in records:
                if not isinstance(record, Mapping):
                    continue
                raw_date = str(
                    record.get("re_to_dt")
                    or record.get("toDate")
                    or record.get("periodEnd")
                    or ""
                ).strip()
                period = None
                for date_format in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%y"):
                    try:
                        period = datetime.strptime(raw_date, date_format)
                        break
                    except ValueError:
                        continue
                if period is None:
                    continue
                parsed.append((period, record))

            parsed = sorted(parsed, key=lambda item: item[0])[-5:]
            if not parsed:
                return {"quarters": [], "rows": []}

            periods = [
                {"label": self._quarter_label(period), "date": period.date().isoformat()}
                for period, _record in parsed
            ]
            revenue = [
                value(
                    record,
                    "re_total_inc",
                    "re_tot_inc",
                    "re_total_income",
                    "re_net_sale",
                    "re_revenue",
                )
                for _period, record in parsed
            ]
            profit = [
                value(
                    record,
                    "re_net_profit",
                    "re_con_pro_loss",
                    "re_proloss_ord_act",
                    "re_profit",
                    "re_pat",
                )
                for _period, record in parsed
            ]
            operating_profit = [
                value(
                    record,
                    "re_operating_profit",
                    "re_op_profit",
                    "re_operating_income",
                    "re_profit_loss_from_operating_activities",
                    "re_pro_loss_frm_operating_activities",
                    "re_ebitda",
                )
                for _period, record in parsed
            ]
            interest_income = [
                value(record, "re_int_earned", "re_int_new", "re_interest_income")
                for _period, record in parsed
            ]
            interest_expense = [
                value(record, "re_int_expd", "re_interest_expense")
                for _period, record in parsed
            ]
            net_interest_income = [
                (
                    income - expense
                    if income is not None and expense is not None
                    else income
                )
                for income, expense in zip(interest_income, interest_expense)
            ]
            loan_book = [
                value(
                    record,
                    "re_loans",
                    "re_loan_advances",
                    "re_advances",
                    "re_bal_rbi_oth_bnk_funds",
                )
                for _period, record in parsed
            ]

            # NSE's comparison feed reports monetary values in ₹ lakh; the UI
            # consistently displays ₹ crore.
            def crore(values):
                return [round(item / 100, 2) if item is not None else None for item in values]

            revenue = crore(revenue)
            profit = crore(profit)
            operating_profit = crore(operating_profit)
            rows = [
                {"key": "profit", "label": "PAT", "unit": "₹ crore", "values": profit},
                {"key": "revenue", "label": "Revenue", "unit": "₹ crore", "values": revenue},
                {
                    "key": "profit_margin", "label": "Profit margin", "unit": "%",
                    "values": [
                        round((p / r) * 100, 2) if p is not None and r not in (None, 0) else None
                        for p, r in zip(profit, revenue)
                    ],
                },
            ]
            if not include_financial_rows:
                rows.append({
                    "key": "operating_profit", "label": "EBITDA",
                    "unit": "₹ crore", "values": operating_profit,
                })
                rows.append({
                    "key": "operating_margin", "label": "Operating margin",
                    "unit": "%",
                    "values": [
                        round((operating / revenue_value) * 100, 2)
                        if operating is not None and revenue_value not in (None, 0)
                        else None
                        for operating, revenue_value in zip(operating_profit, revenue)
                    ],
                })
            if include_financial_rows:
                rows.extend([
                    {
                        "key": "net_interest_income", "label": "NII",
                        "unit": "₹ crore", "values": crore(net_interest_income),
                    },
                    {
                        "key": "loan_book", "label": "Loan book",
                        "unit": "₹ crore", "values": crore(loan_book),
                    },
                ])
            return {"quarters": periods, "rows": rows, "comparisons": {}}
        except (requests.RequestException, ValueError, TypeError) as exc:
            logger.warning("NSE quarterly comparison unavailable for %s: %s", symbol, exc)
            return {"quarters": [], "rows": []}

    @staticmethod
    def _quarter_label(period) -> str:
        """Format an NSE reporting date in India's April–March financial year."""
        # India financial years run Apr–Mar, rather than Jan–Dec. Therefore:
        # Jun = Q1, Sep = Q2, Dec = Q3, and Mar = Q4. The label uses the
        # financial year's ending year (e.g. Jun 2026 is Q1 2027).
        quarter_by_month = {3: 4, 6: 1, 9: 2, 12: 3}
        quarter = quarter_by_month.get(period.month, ((period.month - 1) // 3) + 1)
        financial_year = period.year + 1 if period.month >= 4 else period.year
        return f"Q{quarter} {financial_year}"

    def _upstox_fundamentals(
        self, symbol: str, isin: Optional[str] = None, include_financial_rows: bool = False
    ) -> dict:
        """Fetch deterministic raw fundamentals from Upstox and calculate locally."""
        cache_key = f"upstox:{symbol}"
        with self._fundamentals_cache_lock:
            cached = self._fundamentals_cache.get(cache_key)
            if cached and datetime.utcnow() - cached[0] < self.FUNDAMENTALS_CACHE_TTL:
                return self._copy_fallback(cached[1])
        token = os.getenv("UPSTOX_ACCESS_TOKEN")
        if not token:
            return {"error": "UPSTOX_ACCESS_TOKEN is not set"}
        try:
            isin = isin or self._isin_for_symbol(symbol)
            if not isin:
                return {"error": f"No ISIN found for {symbol}"}
            income = self._upstox_get(isin, "income-statement", {
                "type": "consolidated", "time_period": "quarterly"
            })
            cash_flow = self._upstox_get(isin, "cash-flow", {
                "type": "consolidated", "fs": "true"
            })
            balance_sheet = self._upstox_get(isin, "balance-sheet", {
                "type": "consolidated", "fs": "true"
            })
            ratios = self._upstox_get(isin, "key-ratios")

            income_data = income["data"]
            quarterly_income_data = income_data
            revenue = self._upstox_category_pair(income_data.get("income_statement", []), "revenue")
            profit = self._upstox_category_pair(income_data.get("income_statement", []), "net_profit")
            statement_period = "quarterly"
            # Some companies have fewer than five quarterly observations in
            # this API. Without the same quarter from the prior year, use the
            # annual statement instead of incorrectly substituting QoQ data.
            if not revenue or not profit:
                income = self._upstox_get(isin, "income-statement", {
                    "type": "consolidated", "time_period": "yearly"
                })
                income_data = income["data"]
                revenue = self._upstox_category_pair(
                    income_data.get("income_statement", []), "revenue"
                )
                profit = self._upstox_category_pair(
                    income_data.get("income_statement", []), "net_profit"
                )
                statement_period = "annual"
            operating_cash_flow = self._upstox_category_pair(
                cash_flow["data"].get("cash_flow", []), "operating"
            )
            free_cash_flow = self._upstox_line_pair(
                cash_flow["data"].get("full_statement", []), ("free cash flow",)
            )
            borrowings = self._upstox_line_pair(
                balance_sheet["data"].get("full_statement", []), ("borrowings", "total debt")
            )
            cash = self._upstox_line_pair(
                balance_sheet["data"].get("full_statement", []), ("cash and cash equivalents", "cash & cash equivalents")
            )
            equity = self._upstox_line_pair(
                balance_sheet["data"].get("full_statement", []), ("total equity", "shareholders equity")
            ) or self._upstox_balance_equity_pair(balance_sheet["data"].get("history", []))
            pe_ratio = next(
                (self._number(item.get("company_value")) for item in ratios.get("data", [])
                 if str(item.get("name", "")).upper() == "P/E"),
                0.0,
            )
            if not revenue or not profit:
                return {"error": "Upstox returned no comparable revenue/profit periods"}
            result = {
                "latest": {
                    "revenue": revenue[0],
                    "profit": profit[0],
                    "upstox_generated": True,
                    "statement_period": statement_period,
                },
                "previous": {"revenue": revenue[1], "profit": profit[1]},
                "ocf_latest": {"operating_cash_flow": operating_cash_flow[0]} if operating_cash_flow else {},
                "ocf_previous": {"operating_cash_flow": operating_cash_flow[1]} if operating_cash_flow else {},
                "fcf_latest": {"free_cash_flow": free_cash_flow[0]} if free_cash_flow else {},
                "fcf_previous": {"free_cash_flow": free_cash_flow[1]} if free_cash_flow else {},
                "net_debt_latest": {
                    "net_debt": borrowings[0] - cash[0],
                    "total_borrowings": borrowings[0],
                    "equity": equity[0] if equity else 0.0,
                } if borrowings and cash else {},
                "net_debt_previous": {
                    "net_debt": borrowings[1] - cash[1]
                } if borrowings and cash else {},
                "pe_ratio": pe_ratio,
                "roce": self._upstox_ratio_value(ratios, "ROCE"),
                "quarterly_results": self._upstox_quarterly_results(
                    quarterly_income_data, include_financial_rows=include_financial_rows
                ),
            }
            with self._fundamentals_cache_lock:
                self._fundamentals_cache[cache_key] = (datetime.utcnow(), result)
            return self._copy_fallback(result)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logger.warning("Upstox fundamentals failed for %s: %s", symbol, exc)
            return {"error": str(exc)[:180]}

    def _upstox_latest_roce(self, isin: str) -> Optional[float]:
        """Return Upstox's latest company ROCE percentage for an ISIN."""
        if not os.getenv("UPSTOX_ACCESS_TOKEN"):
            return None
        ratios = self._upstox_get(isin, "key-ratios")
        return self._upstox_ratio_value(ratios, "ROCE")

    @classmethod
    def _upstox_ratio_value(
        cls, ratios: Mapping[str, Any], ratio_name: str
    ) -> Optional[float]:
        """Read a percentage ratio from Upstox without turning missing data into zero."""
        for item in ratios.get("data", []):
            if str(item.get("name", "")).strip().upper() != ratio_name.upper():
                continue
            raw_value = item.get("company_value")
            if raw_value is None or raw_value == "":
                return None
            value = cls._number(str(raw_value).replace("%", "").strip())
            return value
        return None

    def _upstox_quarterly_results(
        self, income_data: Mapping[str, Any], include_financial_rows: bool = False
    ) -> dict:
        """Turn Upstox's period history into the same table contract as NSE."""
        def history_for(categories, category):
            desired = "".join(character for character in category.lower() if character.isalnum())
            return next(
                (
                    item.get("history", []) for item in categories
                    if desired in "".join(
                        character
                        for character in str(item.get("category", "")).lower()
                        if character.isalnum()
                    )
                ),
                [],
            )[:5]

        revenue_history = list(reversed(history_for(income_data.get("income_statement", []), "revenue")))
        profit_history = list(reversed(history_for(income_data.get("income_statement", []), "net_profit")))
        operating_profit_history = list(reversed(history_for(income_data.get("income_statement", []), "operating_profit")))
        if not revenue_history or not profit_history:
            return {"quarters": [], "rows": []}
        # Align every row to revenue's latest-first reporting periods. Upstox
        # labels figures in ₹ crore, while our table contract also uses crore.
        periods = [str(item.get("period", "")) for item in revenue_history]

        def values_for(history):
            # Individual Upstox endpoints can vary the spelling/case of a
            # period (for example, "Mar 2026" versus "MAR-2026"). Match the
            # actual month/year rather than the presentation text.
            by_period = {
                self._upstox_period_key(item.get("period")): self._number(item.get("value"))
                for item in history if self._upstox_period_key(item.get("period"))
            }
            return [
                round(by_period[key], 2) if key in by_period else None
                for key in (self._upstox_period_key(period) for period in periods)
            ]

        revenue = values_for(revenue_history)
        profit = values_for(profit_history)
        operating_profit = values_for(operating_profit_history)
        labels = []
        for period in periods:
            try:
                parsed = datetime.strptime(period, "%b %Y")
                labels.append({"label": self._quarter_label(parsed), "date": parsed.date().isoformat()})
            except ValueError:
                labels.append({"label": period, "date": period})
        metrics_by_period = {}
        for index, period in enumerate(periods):
            key = self._upstox_period_key(period)
            if not key:
                continue
            try:
                metrics_by_period[datetime.strptime(key, "%Y-%m").date()] = {
                    "revenue": revenue[index], "profit": profit[index],
                    "operating_profit": operating_profit[index],
                }
            except (ValueError, IndexError):
                continue
        display_periods = sorted(metrics_by_period)[-5:]
        rows = [
            {"key": "profit", "label": "PAT", "unit": "₹ crore", "values": profit},
            {"key": "revenue", "label": "Revenue", "unit": "₹ crore", "values": revenue},
        ]
        if not include_financial_rows:
            rows.extend([
                {"key": "operating_profit", "label": "EBITDA", "unit": "₹ crore", "values": operating_profit},
                {
                    "key": "operating_margin", "label": "Operating margin", "unit": "%",
                    "values": [round((p / r) * 100, 2) if p is not None and r else None for p, r in zip(operating_profit, revenue)],
                },
            ])
        rows.append({
            "key": "profit_margin", "label": "Profit margin", "unit": "%",
            "values": [round((p / r) * 100, 2) if r else None for p, r in zip(profit, revenue)],
        })
        if include_financial_rows:
            rows.extend([
                {"key": "net_interest_income", "label": "NII", "unit": "₹ crore", "values": [None] * len(periods)},
                {"key": "loan_book", "label": "Loan book", "unit": "₹ crore", "values": [None] * len(periods)},
            ])
        return {
            "quarters": labels,
            "rows": rows,
            "comparisons": self._quarterly_comparisons(
                metrics_by_period, display_periods, include_financial_rows=include_financial_rows
            ),
        }

    def _quarterly_comparisons(
        self, metrics_by_period: Mapping[Any, Mapping[str, Any]], display_periods: list,
        include_financial_rows: bool,
    ) -> dict:
        """Create QoQ/YoY percentage tables for the displayed reporting periods."""
        def prior_metrics(period, month_offset):
            total_months = period.year * 12 + (period.month - 1) + month_offset
            year, month_index = divmod(total_months, 12)
            month = month_index + 1
            return next(
                (
                    values for candidate, values in metrics_by_period.items()
                    if candidate.year == year and candidate.month == month
                ),
                {},
            )

        def value(values, key):
            numeric = self._number(values.get(key))
            return numeric if numeric else None

        def margin(values):
            revenue, profit = value(values, "revenue"), value(values, "profit")
            return (profit / revenue) * 100 if revenue else None

        row_definitions = [
            ("profit", "PAT", "%"),
            ("revenue", "Revenue", "%"),
            ("profit_margin", "Profit margin", "%"),
        ]
        if not include_financial_rows:
            row_definitions[2:2] = [
                ("operating_profit", "EBITDA", "%"),
                ("operating_margin", "Operating margin", "%"),
            ]
        if include_financial_rows:
            row_definitions.extend([
                ("net_interest_income", "NII", "%"),
                ("loan_book", "Loan book", "%"),
            ])

        def rows_for(month_offset):
            rows = []
            for key, label, unit in row_definitions:
                changes = []
                for period in display_periods:
                    current = metrics_by_period.get(period, {})
                    prior = prior_metrics(period, month_offset)
                    if key in {"profit_margin", "operating_margin"}:
                        current_value, prior_value = margin(current), margin(prior)
                        if key == "operating_margin":
                            current_value = (
                                value(current, "operating_profit") / value(current, "revenue") * 100
                                if value(current, "operating_profit") is not None and value(current, "revenue") else None
                            )
                            prior_value = (
                                value(prior, "operating_profit") / value(prior, "revenue") * 100
                                if value(prior, "operating_profit") is not None and value(prior, "revenue") else None
                            )
                        change = (
                            round(self._growth(current_value, prior_value), 2)
                            if current_value is not None and prior_value is not None else None
                        )
                    else:
                        current_value, prior_value = value(current, key), value(prior, key)
                        change = (
                            round(self._growth(current_value, prior_value), 2)
                            if current_value is not None and prior_value is not None else None
                        )
                    changes.append(change)
                rows.append({"key": key, "label": label, "unit": unit, "values": changes})
            return rows

        return {"qoq": rows_for(-3), "yoy": rows_for(-12)}

    @staticmethod
    def _upstox_period_key(period: Any) -> Optional[str]:
        """Normalise an Upstox reporting-period label to YYYY-MM."""
        value = str(period or "").strip().replace("-", " ")
        for date_format in ("%b %Y", "%B %Y", "%Y %m", "%Y/%m/%d"):
            try:
                return datetime.strptime(value.title(), date_format).strftime("%Y-%m")
            except ValueError:
                pass
        return None

    def _upstox_get(self, isin: str, endpoint: str, params: Optional[dict] = None) -> Mapping[str, Any]:
        response = requests.get(
            f"{self.UPSTOX_BASE_URL}/{isin}/{endpoint}",
            params=params,
            headers={"Accept": "application/json", "Authorization": f"Bearer {os.environ['UPSTOX_ACCESS_TOKEN']}"},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "success":
            raise ValueError(str(payload))
        return payload

    def _isin_for_symbol(self, symbol: str) -> Optional[str]:
        response = requests.get(self.EQUITY_MASTER_URL, headers=self.XBRL_HEADERS, timeout=20)
        response.raise_for_status()
        for row in csv.DictReader(StringIO(response.text)):
            # NSE CSV headers can contain leading/trailing whitespace.
            normalised_row = {str(key).strip().upper(): value for key, value in row.items()}
            if str(normalised_row.get("SYMBOL", "")).strip().upper() == symbol:
                return str(normalised_row.get("ISIN NUMBER", "")).strip() or None
        return None

    def _upstox_category_pair(self, categories: list, category: str):
        history = next(
            (
                item.get("history", []) for item in categories
                if category in str(item.get("category", "")).strip().lower()
            ),
            [],
        )
        return self._upstox_history_pair(history)

    def _upstox_line_pair(self, lines: list, names: tuple):
        history = next(
            (item.get("history", []) for item in lines
             if any(name in str(item.get("particular", "")).lower() for name in names)),
            [],
        )
        return self._upstox_history_pair(history)

    def _upstox_balance_equity_pair(self, history: list):
        """Derive total equity as assets minus liabilities when supplied."""
        if len(history) < 2:
            return None
        latest = history[0]
        try:
            latest_period = datetime.strptime(str(latest.get("period", "")), "%b %Y")
        except ValueError:
            return None
        previous = next(
            (
                item for item in history[1:]
                if self._is_same_month_previous_year(
                    latest_period, str(item.get("period", ""))
                )
            ),
            None,
        )
        if previous is None:
            return None
        return (
            (self._number(latest.get("total_asset")) - self._number(latest.get("total_liability"))) * 10_000_000,
            (self._number(previous.get("total_asset")) - self._number(previous.get("total_liability"))) * 10_000_000,
        )

    def _upstox_history_pair(self, history: list):
        if len(history) < 2:
            return None
        latest = history[0]
        try:
            latest_period = datetime.strptime(str(latest.get("period", "")), "%b %Y")
        except ValueError:
            return None
        # With the quarterly endpoint, history[1] is the preceding quarter.
        # YoY must instead compare the same reporting month in the prior year
        # (e.g. Mar 2026 with Mar 2025), never a QoQ comparison.
        previous = next(
            (
                item for item in history[1:]
                if self._is_same_month_previous_year(
                    latest_period, str(item.get("period", ""))
                )
            ),
            None,
        )
        if previous is None:
            return None
        # Upstox returns values in ₹ crore. Convert to INR so all existing
        # Python calculations continue to use a single unit.
        return (self._number(latest.get("value")) * 10_000_000,
                self._number(previous.get("value")) * 10_000_000)

    @staticmethod
    def _is_same_month_previous_year(latest: datetime, period: str) -> bool:
        try:
            candidate = datetime.strptime(period, "%b %Y")
        except ValueError:
            return False
        return (
            candidate.month == latest.month
            and candidate.year == latest.year - 1
        )

    @staticmethod
    def _copy_fallback(fallback: Mapping[str, Any]) -> dict:
        """Return copies of nested cached fallback values."""
        return {
            key: dict(value) if isinstance(value, Mapping) else value
            for key, value in fallback.items()
        }

    def resolve_symbol(self, query: str) -> Optional[str]:
        """Resolve an NSE symbol from a stock symbol or company-name search."""
        lookup = self._normalise_lookup(query)
        if not lookup:
            return None
        if lookup in self.BSE_ONLY_ISINS:
            return lookup
        if lookup in self.SYMBOL_ALIASES:
            return self.SYMBOL_ALIASES[lookup]

        # A compact, single-word query is often an NSE ticker. Verify it with
        # NSE before doing fuzzy name matching, so NSDL cannot be redirected
        # to the different symbol NDL merely because their names are similar.
        direct_symbol = self._normalise_symbol(query)
        if " " not in direct_symbol and direct_symbol.isalnum():
            try:
                direct_quote = self._get_quote(direct_symbol)
                returned_symbol = str(
                    self._quote_metadata(direct_quote).get("symbol")
                    or direct_quote.get("info", {}).get("symbol", "")
                ).upper()
                if returned_symbol == direct_symbol and self._is_active_equity_quote(direct_quote):
                    return direct_symbol
            except Exception:
                pass

        try:
            response = requests.get(
                self.EQUITY_MASTER_URL, headers=self.XBRL_HEADERS, timeout=20
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("Unable to download NSE equity master list: %s", exc)
            return None

        matches = []
        fuzzy_matches = []
        for row in csv.DictReader(StringIO(response.text)):
            symbol = str(row.get("SYMBOL", "")).strip().upper()
            company_name = str(row.get("NAME OF COMPANY", "")).strip()
            if not symbol or str(row.get(" SERIES", row.get("SERIES", ""))).strip() not in {"EQ", "BE"}:
                continue
            symbol_lookup = self._normalise_lookup(symbol)
            company_lookup = self._normalise_lookup(company_name)
            if lookup == symbol_lookup or lookup == company_lookup:
                return symbol
            if lookup in company_lookup or lookup in symbol_lookup:
                matches.append((0, len(company_lookup), symbol))
                continue
            query_words = lookup.split()
            if query_words and all(word in company_lookup for word in query_words):
                matches.append((1, len(company_lookup), symbol))
                continue

            # Compare against both the meaningful company name and individual
            # name words. The latter makes a short typo such as "relience"
            # match "Reliance Industries Limited".
            company_words = self._meaningful_lookup_words(company_lookup)
            company_core = " ".join(company_words)
            symbol_score = SequenceMatcher(None, lookup, symbol_lookup).ratio()
            score = max(
                SequenceMatcher(None, lookup, company_core).ratio(),
                symbol_score,
                *(SequenceMatcher(None, lookup, word).ratio() for word in company_words),
            )
            # Short tickers are easy to confuse (NSDL vs NDL). Keep fuzzy
            # matching permissive for company names, but make it stricter for
            # compact symbol-like searches.
            fuzzy_threshold = 0.88 if len(lookup) <= 5 and " " not in lookup else 0.72
            if len(lookup) >= 4 and score >= fuzzy_threshold:
                # If several company names share a close word (for example,
                # Reliance Industries and Reliance Power), prefer the symbol
                # that is also closest to the entered text.
                fuzzy_matches.append((-score, -symbol_score, len(company_lookup), symbol))

        if matches:
            return min(matches)[2]
        if query.strip().isupper() and " " not in query.strip():
            return None
        return min(fuzzy_matches)[-1] if fuzzy_matches else None

    def search_symbol_candidates(self, query: str, limit: int = 8) -> dict:
        """Return ranked company matches before a search can consume quota."""
        lookup = self._normalise_lookup(query)
        raw_query = str(query or "").strip()
        explicitly_typed_symbol = bool(raw_query and raw_query == raw_query.upper())
        if not lookup:
            return {"exact": False, "options": []}
        if lookup in self.BSE_ONLY_ISINS and explicitly_typed_symbol:
            return {"exact": True, "options": [{"symbol": lookup, "company": lookup}]}
        if lookup in self.SYMBOL_ALIASES and explicitly_typed_symbol:
            symbol = self.SYMBOL_ALIASES[lookup]
            return {"exact": True, "options": [{"symbol": symbol, "company": symbol}]}

        try:
            response = requests.get(
                self.EQUITY_MASTER_URL, headers=self.XBRL_HEADERS, timeout=20
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("Unable to download NSE equity master list for suggestions: %s", exc)
            return {"exact": False, "options": []}

        exact = []
        ranked = []
        special_symbol = (
            lookup if lookup in self.BSE_ONLY_ISINS
            else self.SYMBOL_ALIASES.get(lookup)
        )
        query_words = lookup.split()
        for row in csv.DictReader(StringIO(response.text)):
            symbol = str(row.get("SYMBOL", "")).strip().upper()
            company = str(row.get("NAME OF COMPANY", "")).strip()
            series = str(row.get(" SERIES", row.get("SERIES", ""))).strip()
            if not symbol or not company or series not in {"EQ", "BE"}:
                continue
            symbol_lookup = self._normalise_lookup(symbol)
            company_lookup = self._normalise_lookup(company)
            option = {"symbol": symbol, "company": company}
            if lookup == company_lookup:
                exact.append(option)
                continue
            if lookup == symbol_lookup:
                if explicitly_typed_symbol:
                    return {"exact": True, "options": [option]}
                ranked.append((0, len(company_lookup), option))
                continue
            company_words = self._meaningful_lookup_words(company_lookup)
            if lookup in company_words:
                ranked.append((0, len(company_lookup), option))
            elif company_lookup.startswith(lookup):
                ranked.append((1, len(company_lookup), option))
            elif lookup in company_lookup or lookup in symbol_lookup:
                ranked.append((2, len(company_lookup), option))
            elif query_words and all(word in company_lookup for word in query_words):
                ranked.append((3, len(company_lookup), option))
            else:
                company_core = " ".join(company_words)
                score = max(
                    SequenceMatcher(None, lookup, company_core).ratio(),
                    SequenceMatcher(None, lookup, symbol_lookup).ratio(),
                    *(SequenceMatcher(None, lookup, word).ratio() for word in company_words),
                )
                threshold = 0.88 if len(lookup) <= 5 and " " not in lookup else 0.72
                if len(lookup) >= 4 and score >= threshold:
                    ranked.append((4, -score, option))

        if exact:
            return {"exact": True, "options": exact[:1]}
        if special_symbol and not any(item[-1]["symbol"] == special_symbol for item in ranked):
            ranked.append((0, len(special_symbol), {
                "symbol": special_symbol, "company": special_symbol,
            }))
        if ranked:
            strongest_rank = min(item[0] for item in ranked)
            ranked = [item for item in ranked if item[0] == strongest_rank]
        seen = set()
        options = []
        for *_rank, option in sorted(ranked, key=lambda item: item[:-1]):
            if option["symbol"] in seen:
                continue
            seen.add(option["symbol"])
            options.append(option)
            if len(options) >= limit:
                break
        return {"exact": False, "options": options}

    def generate_interpretation(self, symbol: str, metrics: Mapping[str, Any]):
        """Create an exact, rule-based explanation from the NSE comparison values."""
        source_note = str(metrics.get("data_note", ""))
        comparison_data = (
            self._fallback_comparison(symbol, "upstox")
            if "Upstox Fundamentals" in source_note
            else {}
            if "Upstox fallback were unavailable" in source_note
            else self._interpretation_data(symbol)
        )
        descriptions = {
            "revenue": "Revenue",
            "profit": "Profit",
            "operating_cash_flow": "Operating cash flow",
            "free_cash_flow": "Free cash flow",
            "net_debt": "Net debt",
            "loan_book": "Loan book",
            "interest_income": "Interest income",
        }
        items = []
        for key, label in descriptions.items():
            values = comparison_data.get(key)
            if not values:
                continue
            change = values["yoy_percent"]
            direction = "increased" if change > 0 else "decreased" if change < 0 else "was unchanged"
            is_debt = key == "net_debt"
            tone = "neutral" if not change else (
                "positive" if (change > 0) != is_debt else "negative"
            )
            items.append({
                "tone": tone,
                "text": (
                    f"{label} {direction} from ₹{values['previous_year_crore']:,.2f} crore "
                    f"to ₹{values['current_crore']:,.2f} crore ({change:+.2f}% YoY)."
                ),
            })

        revenue = comparison_data.get("revenue")
        profit = comparison_data.get("profit")
        if revenue and profit and revenue["current_crore"] and revenue["previous_year_crore"]:
            current_margin = profit["current_crore"] / revenue["current_crore"] * 100
            previous_margin = profit["previous_year_crore"] / revenue["previous_year_crore"] * 100
            margin_change = current_margin - previous_margin
            direction = "increased" if margin_change > 0 else "decreased" if margin_change < 0 else "was unchanged"
            items.append({
                "tone": "positive" if margin_change > 0 else "negative" if margin_change < 0 else "neutral",
                "text": (
                    f"Profit margin {direction} from {previous_margin:.2f}% to {current_margin:.2f}% "
                    f"({margin_change:+.2f} percentage points YoY)."
                ),
            })

        if "loan_book_yoy" in metrics:
            items.append({
                "tone": "neutral",
                "text": (
                    "For a bank or NBFC, loan-book and interest-income trends are generally more useful "
                    "than free-cash-flow trends."
                ),
            })
        return items or [{
            "tone": "neutral",
            "text": "Comparable NSE filing values are unavailable for an interpretation.",
        }]

    def _fallback_comparison(
        self, symbol: str, source: str
    ) -> Mapping[str, Mapping[str, float]]:
        """Build interpretation comparisons from cached fallback source values."""
        cache_key = source if ":" in source else f"{source}:{symbol}"
        with self._fundamentals_cache_lock:
            cached = self._fundamentals_cache.get(cache_key)
            fallback = cached[1] if cached else {}
        pairs = {
            "revenue": (fallback.get("latest", {}), fallback.get("previous", {}), "revenue"),
            "profit": (fallback.get("latest", {}), fallback.get("previous", {}), "profit"),
            "operating_cash_flow": (
                fallback.get("ocf_latest", {}), fallback.get("ocf_previous", {}), "operating_cash_flow"
            ),
            "free_cash_flow": (
                fallback.get("fcf_latest", {}), fallback.get("fcf_previous", {}), "free_cash_flow"
            ),
            "net_debt": (
                fallback.get("net_debt_latest", {}), fallback.get("net_debt_previous", {}), "net_debt"
            ),
        }
        result = {}
        for label, (current, prior, key) in pairs.items():
            current_value, prior_value = current.get(key), prior.get(key)
            if current_value is None or prior_value is None:
                continue
            result[label] = {
                "current_crore": round(self._number(current_value) / 10_000_000, 2),
                "previous_year_crore": round(self._number(prior_value) / 10_000_000, 2),
                "yoy_percent": round(self._growth(current_value, prior_value), 2),
            }
        return result

    def _interpretation_data(self, symbol: str) -> Mapping[str, Mapping[str, float]]:
        (
            latest,
            previous,
            ocf_latest,
            ocf_previous,
            fcf_latest,
            fcf_previous,
            net_debt_latest,
            net_debt_previous,
            loan_book_latest,
            loan_book_previous,
            interest_income_latest,
            interest_income_previous,
        ) = self._financial_filing_metrics(symbol, include_extended_metrics=True)
        pairs = {
            "revenue": (latest, previous, "revenue"),
            "profit": (latest, previous, "profit"),
            "operating_cash_flow": (ocf_latest, ocf_previous, "operating_cash_flow"),
            "free_cash_flow": (fcf_latest, fcf_previous, "free_cash_flow"),
            "net_debt": (net_debt_latest, net_debt_previous, "net_debt"),
            "loan_book": (loan_book_latest, loan_book_previous, "loan_book"),
            "interest_income": (interest_income_latest, interest_income_previous, "interest_income"),
        }
        result = {}
        for label, (current, prior, key) in pairs.items():
            current_value = current.get(key)
            prior_value = prior.get(key)
            if current_value is None or prior_value is None:
                continue
            if not current_value or not prior_value:
                continue
            result[label] = {
                "current_crore": round(self._number(current_value) / 10_000_000, 2),
                "previous_year_crore": round(self._number(prior_value) / 10_000_000, 2),
                "yoy_percent": round(self._growth(current_value, prior_value), 2),
            }
        return result

    def _get_quote(self, symbol: str) -> Mapping[str, Any]:
        if self.nse_live is not None:
            return self.nse_live.stock_quote(symbol)
        # Many smaller stocks trade in the BE (trade-to-trade) series rather
        # than EQ. NSE returns an empty quote when the wrong series is passed,
        # so retry BE before treating the symbol as unavailable.
        for series in ("EQ", "BE"):
            try:
                payload = self._nse_json(
                    "/api/NextApi/apiClient/GetQuoteApi",
                    {
                        "functionName": "getSymbolData",
                        "marketType": "N",
                        "series": series,
                        "symbol": symbol,
                    },
                )
            except requests.HTTPError as exc:
                # Some BE-only symbols return HTTP 404 rather than an empty
                # shell when queried as EQ. Continue to their BE quote.
                status_code = exc.response.status_code if exc.response is not None else None
                if series == "EQ" and status_code == 404:
                    continue
                raise
            quotes = payload.get("equityResponse", [])
            if isinstance(quotes, list) and quotes and isinstance(quotes[0], Mapping):
                quote = quotes[0]
                # An unsupported series can return a shell object whose
                # sections are all null. Accept only an actual NSE symbol,
                # then continue to the BE retry for trade-to-trade stocks.
                if self._quote_metadata(quote).get("symbol"):
                    return quote
        raise ValueError("NSE returned no equity quote")

    def _preferred_filings(self, filings: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """Choose one consistent reporting basis with usable quarterly history.

        A company can begin filing consolidated results recently while its
        earlier quarters remain standalone. A one-record consolidated subset
        is less useful than the complete standalone series for the table and
        comparable-period calculations.
        """
        consolidated = [item for item in filings if item.get("consolidated") == "Consolidated"]
        standalone = [item for item in filings if item.get("consolidated") != "Consolidated"]

        def period_count(items: list[Mapping[str, Any]]) -> int:
            dates = {self._filing_date(item).date() for item in items if self._filing_date(item)}
            return len(dates)

        consolidated_periods = period_count(consolidated)
        standalone_periods = period_count(standalone)
        if consolidated_periods >= 5 or not standalone:
            return consolidated
        if standalone_periods > consolidated_periods:
            return standalone
        return consolidated or standalone

    def _corporate_integrated_filing(self, symbol: str, size: int) -> Mapping[str, Any]:
        """Fetch NSE's integrated-financial-filings feed with a short timeout."""
        if self.nse_live is not None:
            return self.nse_live.corporate_integrated_filing(
                index="equities", symbol=symbol, size=size
            )
        payload = self._nse_json(
            "/api/integrated-filing-results",
            {
                "type": "Integrated Filing- Financials",
                "page": 1,
                "size": size,
                "index": "equities",
                "symbol": symbol,
                # NSE otherwise defaults to the latest reporting period and
                # returns only the current quarter's filings.
                "period_ended": "all",
            },
        )
        filings = payload.get("data", [])
        if not isinstance(filings, list) or len(filings) >= 5:
            return payload

        # The beta integrated feed can expose only the latest filing pair.
        # The legacy feed still exposes historical XBRL links needed for bank
        # NII and loan-book metrics.
        try:
            legacy_url = f"{self.NSE_BASE_URL}/api/corporates-financial-results"
            legacy_params = {
                "index": "equities",
                "symbol": symbol,
                "period": "Quarterly",
            }
            legacy_response = self._nse_session.get(
                legacy_url,
                params=legacy_params,
                timeout=self.NSE_REQUEST_TIMEOUT,
            )
            if legacy_response.status_code in {401, 403}:
                warmup = self._nse_session.get(
                    f"{self.NSE_BASE_URL}/",
                    timeout=self.NSE_REQUEST_TIMEOUT,
                )
                warmup.raise_for_status()
                legacy_response = self._nse_session.get(
                    legacy_url,
                    params=legacy_params,
                    timeout=self.NSE_REQUEST_TIMEOUT,
                )
            legacy_response.raise_for_status()
            legacy_payload = legacy_response.json()
            legacy_filings = (
                legacy_payload
                if isinstance(legacy_payload, list)
                else legacy_payload.get("data", [])
                if isinstance(legacy_payload, Mapping)
                else []
            )
            if isinstance(legacy_filings, list):
                merged = list(filings)
                seen = {
                    str(item.get("xbrl") or "")
                    for item in merged
                    if isinstance(item, Mapping)
                }
                for item in legacy_filings:
                    if not isinstance(item, Mapping):
                        continue
                    xbrl = str(item.get("xbrl") or "")
                    if xbrl and xbrl not in seen:
                        merged.append(dict(item))
                        seen.add(xbrl)
                return {**payload, "data": merged}
        except (requests.RequestException, ValueError) as exc:
            logger.warning("NSE legacy financial-results feed unavailable for %s: %s", symbol, exc)
        return payload

    def _nse_json(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Read NSE JSON, retrying once after a bounded cookie warm-up.

        NSE occasionally returns 401/403 until a browser-like session has a
        cookie.  The retry is deliberately bounded, so an NSE outage produces
        an application response rather than a dead Gunicorn worker.
        """
        bases = (self.NSE_BASE_URL,) + tuple(
            base for base in self.NSE_FALLBACK_BASE_URLS if base != self.NSE_BASE_URL
        )
        last_error = None
        for base_url in bases:
            url = f"{base_url}{path}"
            try:
                response = self._nse_session.get(
                    url, params=params, timeout=self.NSE_REQUEST_TIMEOUT
                )
                if response.status_code in {401, 403}:
                    warmup = self._nse_session.get(
                        f"{base_url}/",
                        timeout=self.NSE_REQUEST_TIMEOUT,
                    )
                    warmup.raise_for_status()
                    response = self._nse_session.get(
                        url, params=params, timeout=self.NSE_REQUEST_TIMEOUT
                    )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, Mapping):
                    raise ValueError("NSE returned an unexpected JSON response")
                return payload
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                logger.warning("NSE endpoint failed on %s: %s", base_url, exc)
        raise last_error or RuntimeError("NSE endpoint unavailable")

    def _financial_filing_metrics(
        self, symbol: str, include_extended_metrics: bool = False
    ) -> tuple:
        response = self._corporate_integrated_filing(symbol, size=500)
        filings = response.get("data", [])
        if not isinstance(filings, list):
            raise ValueError("NSE returned no financial filings")

        candidates = self._preferred_filings(filings)
        latest_filing = candidates[0] if candidates else None
        if not latest_filing:
            raise ValueError("No financial filing found")

        latest_date = self._filing_date(latest_filing)
        previous_filing = next(
            (
                filing
                for filing in candidates[1:]
                if self._is_previous_year_period(latest_date, self._filing_date(filing))
            ),
            None,
        )
        if not previous_filing:
            raise ValueError("No comparable prior-year financial filing found")

        metrics_cache = {}

        def metrics_for(filing: Mapping[str, Any]) -> Mapping[str, float]:
            url = str(filing.get("xbrl"))
            if url not in metrics_cache:
                try:
                    metrics_cache[url] = self._xbrl_metrics(filing)
                except (requests.RequestException, ElementTree.ParseError) as exc:
                    # NSE sometimes retains a filing record after the linked
                    # XBRL file has been removed. Skip that record instead of
                    # discarding every metric for the company.
                    logger.warning("Unable to read NSE XBRL filing %s: %s", url, exc)
                    metrics_cache[url] = {}
            return metrics_cache[url]

        # The normal search page needs only the current and prior-year filing.
        # Download those two independent XBRLs concurrently. Older cash-flow
        # and debt scans are reserved for the legacy interpretation endpoint.
        with ThreadPoolExecutor(max_workers=2) as executor:
            latest_task = executor.submit(metrics_for, latest_filing)
            previous_task = executor.submit(metrics_for, previous_filing)
            latest_metrics = latest_task.result()
            previous_metrics = previous_task.result()
        if include_extended_metrics:
            ocf_latest, ocf_previous = self._latest_metric_pair(
                candidates, metrics_for, "operating_cash_flow"
            )
            fcf_latest, fcf_previous = self._latest_metric_pair(
                candidates, metrics_for, "free_cash_flow"
            )
            net_debt_latest, net_debt_previous = self._latest_metric_pair(
                candidates, metrics_for, "net_debt"
            )
            loan_book_latest, loan_book_previous = self._latest_metric_pair(
                candidates, metrics_for, "loan_book"
            )
            interest_income_latest, interest_income_previous = self._latest_metric_pair(
                candidates, metrics_for, "interest_income"
            )
        else:
            ocf_latest = ocf_previous = {}
            fcf_latest = fcf_previous = {}
            net_debt_latest = net_debt_previous = {}
            loan_book_latest = loan_book_previous = {}
            interest_income_latest = interest_income_previous = {}
        return (
            latest_metrics,
            previous_metrics,
            ocf_latest,
            ocf_previous,
            fcf_latest,
            fcf_previous,
            net_debt_latest,
            net_debt_previous,
            loan_book_latest,
            loan_book_previous,
            interest_income_latest,
            interest_income_previous,
        )

    def _nse_peg_ratio(self, symbol: str, pe_ratio: float) -> float:
        """Calculate PEG from trailing P/E and comparable annual NSE EPS.

        The calculation needs positive EPS for the latest annual filing and
        the same annual filing three years earlier. Returning zero means PEG
        is not meaningful or cannot be calculated from reported data.
        """
        try:
            response = self._corporate_integrated_filing(symbol, size=50)
            filings = response.get("data", [])
            if not isinstance(filings, list):
                return 0.0
            candidates = self._preferred_filings(filings)
            annual_filings = [
                filing for filing in candidates
                if (filing_date := self._filing_date(filing)) and filing_date.month == 3
            ]
            if not annual_filings:
                return 0.0
            latest_filing = annual_filings[0]
            latest_date = self._filing_date(latest_filing)
            prior_filing = next(
                (
                    filing for filing in annual_filings[1:]
                    if (filing_date := self._filing_date(filing))
                    and latest_date
                    and latest_date.year - filing_date.year >= 3
                ),
                None,
            )
            if not latest_date or not prior_filing:
                return 0.0
            prior_date = self._filing_date(prior_filing)
            years = latest_date.year - prior_date.year if prior_date else 0
            if years < 3:
                return 0.0
            with ThreadPoolExecutor(max_workers=2) as executor:
                latest_task = executor.submit(self._xbrl_metrics, latest_filing)
                prior_task = executor.submit(self._xbrl_metrics, prior_filing)
                latest_eps = self._number(latest_task.result().get("eps"))
                prior_eps = self._number(prior_task.result().get("eps"))
            if latest_eps <= 0 or prior_eps <= 0:
                return 0.0
            eps_cagr_percent = ((latest_eps / prior_eps) ** (1 / years) - 1) * 100
            return pe_ratio / eps_cagr_percent if eps_cagr_percent > 0 else 0.0
        except (requests.RequestException, ElementTree.ParseError, ValueError, TypeError) as exc:
            logger.warning("Unable to calculate NSE PEG fallback for %s: %s", symbol, exc)
            return 0.0

    def _calculated_peg_ratio(self, symbol: str, pe_ratio: float) -> float:
        """Use NSE history first, then Yahoo annual statements if NSE is short."""
        return self._nse_peg_ratio(symbol, pe_ratio) or self._yahoo_eps_peg_ratio(symbol, pe_ratio)

    def _yahoo_eps_peg_ratio(self, symbol: str, pe_ratio: float) -> float:
        """Calculate the same 3-year EPS-CAGR PEG from annual statements."""
        try:
            import yfinance as yf

            statement = yf.Ticker(f"{symbol}.NS").financials
            if statement is None or statement.empty:
                return 0.0
            periods = list(statement.columns)
            if not periods:
                return 0.0
            latest_period = periods[0]
            prior_period = next(
                (period for period in periods[1:] if latest_period.year - period.year >= 3),
                None,
            )
            if prior_period is None:
                return 0.0

            def annual_eps(period) -> float:
                net_income = self._number(statement.at["Net Income", period])
                shares = self._number(
                    statement.at["Diluted Average Shares", period]
                    if "Diluted Average Shares" in statement.index
                    else statement.at["Basic Average Shares", period]
                    if "Basic Average Shares" in statement.index
                    else 0
                )
                return net_income / shares if net_income > 0 and shares > 0 else 0.0

            latest_eps = annual_eps(latest_period)
            prior_eps = annual_eps(prior_period)
            years = latest_period.year - prior_period.year
            if latest_eps <= 0 or prior_eps <= 0 or years < 3:
                return 0.0
            eps_cagr_percent = ((latest_eps / prior_eps) ** (1 / years) - 1) * 100
            return pe_ratio / eps_cagr_percent if eps_cagr_percent > 0 else 0.0
        except Exception as exc:
            logger.warning("Unable to calculate Yahoo EPS PEG fallback for %s: %s", symbol, exc)
            return 0.0

    def _latest_metric_pair(self, filings, metrics_for, metric_name):
        """Find the newest same-period filing pair that reports a given metric."""
        latest_available = {}
        for filing in filings:
            current_metrics = metrics_for(filing)
            if not current_metrics.get(metric_name):
                continue
            if not latest_available:
                latest_available = current_metrics
            filing_date = self._filing_date(filing)
            previous_filing = next(
                (
                    candidate
                    for candidate in filings
                    if self._is_previous_year_period(filing_date, self._filing_date(candidate))
                ),
                None,
            )
            if previous_filing:
                previous_metrics = metrics_for(previous_filing)
                if previous_metrics.get(metric_name):
                    return current_metrics, previous_metrics
        # Retain the newest current figure for metrics such as debt-to-equity,
        # even if NSE no longer hosts the comparable prior-year XBRL file.
        return latest_available, {}

    def _xbrl_metrics(self, filing: Mapping[str, Any]) -> Mapping[str, float]:
        xbrl_url = filing.get("xbrl")
        if not xbrl_url:
            raise ValueError("Financial filing has no XBRL document")
        # The beta filings API currently returns XML links on a beta archive
        # hostname that responds with 403.  The same public XBRL documents
        # are served from NSE's standard archive host.
        original_xbrl_url = str(xbrl_url)
        parsed_url = urlparse(original_xbrl_url)
        archive_urls = [original_xbrl_url]
        if parsed_url.netloc == "betansearchives.nseindia.in":
            archive_urls.insert(
                0,
                parsed_url._replace(netloc=self.NSE_XBRL_ARCHIVE_HOST).geturl(),
            )
        # Keep the cache keyed by the canonical standard archive URL.
        xbrl_url = archive_urls[0]
        with self._xbrl_cache_lock:
            cached = self._xbrl_cache.get(xbrl_url)
            if cached and datetime.utcnow() - cached[0] < self.XBRL_CACHE_TTL:
                return dict(cached[1])

        response = None
        last_error = None
        for archive_url in dict.fromkeys(archive_urls):
            try:
                candidate_response = requests.get(
                    archive_url,
                    headers=self.XBRL_HEADERS,
                    timeout=self.XBRL_REQUEST_TIMEOUT,
                )
                candidate_response.raise_for_status()
                response = candidate_response
                break
            except requests.RequestException as exc:
                last_error = exc
                logger.debug("NSE XBRL archive URL failed: %s", archive_url)
        if response is None:
            raise last_error or requests.RequestException(
                f"Unable to download NSE XBRL filing: {original_xbrl_url}"
            )
        root = ElementTree.fromstring(response.content)

        # An NSE XBRL file contains several facts with the same tag: current
        # quarter, year-to-date, prior-year comparative and often segments.
        # XML order is not a financial-data rule, so never use the first tag.
        # Select facts whose XBRL context belongs to this filing's reported
        # period instead.
        reported_values = self._period_values(root, self._filing_date(filing))
        operating_profit = self._operating_profit(reported_values)
        metric_tags = {
            "RevenueFromOperations",
            "OperatingIncome",
            "OperatingProfit",
            "ProfitLossFromOperatingActivities",
            "ProfitBeforeDepreciationInterestAndTax",
            "ProfitBeforeDepreciationAndInterest",
            "ProfitBeforeInterestTaxDepreciationAndAmortisation",
            "EarningsBeforeInterestTaxesDepreciationAndAmortisation",
            "EarningsBeforeInterestTaxDepreciationAndAmortization",
            "ProfitLossBeforeTax",
            "DepreciationDepletionAndAmortisationExpense",
            "DepreciationAndAmortisationExpense",
            "DepreciationExpense",
            "Income",
            "GrossPremiumIncome",
            "ProfitLossForPeriod",
            "ProfitLossAfterTax",
            "ProfitLossAfterTaxBeforeExtraordinaryItems",
            "ProfitLossAfterTaxAndExtraordinaryItems",
            "ProfitLossForThePeriod",
            "ProfitLossAfterTaxesMinorityInterestAndShareOfProfitLossOfAssociates",
            "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
            "BasicEarningsLossPerShareFromContinuingOperations",
            "CashFlowsFromUsedInOperatingActivities",
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
            "PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities",
            "PurchaseOfIntangibleAssetsUnderDevelopment",
            "BorrowingsNoncurrent",
            "BorrowingsCurrent",
            "Borrowings",
            "CashAndCashEquivalents",
            "Equity",
            "Loans",
            "Advances",
            "InterestEarned",
            "InterestIncome",
            "InterestExpended",
            "InterestExpense",
            "FinanceCosts",
        }
        values = {
            name: value for name, value in reported_values.items() if name in metric_tags
        }

        metrics = {
            "revenue": (
                values.get("RevenueFromOperations", 0.0)
                or values.get("OperatingIncome", 0.0)
                or values.get("Income", 0.0)
                or values.get("GrossPremiumIncome", 0.0)
            ),
            "profit": (
                values.get("ProfitLossForPeriod", 0.0)
                or values.get("ProfitLossAfterTax", 0.0)
                or values.get("ProfitLossForThePeriod", 0.0)
                or values.get(
                    "ProfitLossAfterTaxesMinorityInterestAndShareOfProfitLossOfAssociates", 0.0
                )
                or values.get("ProfitLossAfterTaxAndExtraordinaryItems", 0.0)
                or values.get("ProfitLossAfterTaxBeforeExtraordinaryItems", 0.0)
            ),
            "operating_profit": operating_profit,
            "eps": (
                values.get("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations")
                or values.get("BasicEarningsLossPerShareFromContinuingOperations", 0.0)
            ),
            "operating_cash_flow": values.get("CashFlowsFromUsedInOperatingActivities", 0.0),
            "free_cash_flow": (
                values.get("CashFlowsFromUsedInOperatingActivities", 0.0)
                - values.get("PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities", 0.0)
                - values.get("PurchaseOfIntangibleAssetsClassifiedAsInvestingActivities", 0.0)
                - values.get("PurchaseOfIntangibleAssetsUnderDevelopment", 0.0)
            ),
            "total_borrowings": (
                values.get("Borrowings", 0.0)
                or values.get("BorrowingsNoncurrent", 0.0) + values.get("BorrowingsCurrent", 0.0)
            ),
            "equity": values.get("Equity", 0.0),
            "loan_book": values.get("Loans", 0.0) or values.get("Advances", 0.0),
            "interest_income": values.get("InterestEarned", 0.0) or values.get("InterestIncome", 0.0),
            "interest_expense": (
                values.get("InterestExpended", 0.0)
                or values.get("InterestExpense", 0.0)
                or values.get("FinanceCosts", 0.0)
            ),
            "net_interest_income": (
                (values.get("InterestEarned", 0.0) or values.get("InterestIncome", 0.0))
                - (
                    values.get("InterestExpended", 0.0)
                    or values.get("InterestExpense", 0.0)
                    or values.get("FinanceCosts", 0.0)
                )
            ) if (
                (values.get("InterestEarned", 0.0) or values.get("InterestIncome", 0.0))
                and (
                    values.get("InterestExpended", 0.0)
                    or values.get("InterestExpense", 0.0)
                    or values.get("FinanceCosts", 0.0)
                )
            ) else 0.0,
            "net_debt": (
                (
                    values.get("Borrowings", 0.0)
                    or values.get("BorrowingsNoncurrent", 0.0)
                    + values.get("BorrowingsCurrent", 0.0)
                )
                - values.get("CashAndCashEquivalents", 0.0)
            ),
        }
        with self._xbrl_cache_lock:
            self._xbrl_cache[xbrl_url] = (datetime.utcnow(), metrics)
        return dict(metrics)

    @staticmethod
    def _operating_profit(reported_values: Mapping[str, float]) -> float:
        """Read EBITDA/operating-profit tags, including company extension tags."""
        direct_names = {
            "EarningsBeforeInterestTaxesDepreciationAndAmortisation",
            "EarningsBeforeInterestTaxDepreciationAndAmortization",
            "OperatingProfit",
            "ProfitLossFromOperatingActivities",
            "ProfitBeforeDepreciationInterestAndTax",
            "ProfitBeforeDepreciationAndInterest",
            "ProfitBeforeInterestTaxDepreciationAndAmortisation",
        }
        for name, raw_value in reported_values.items():
            normalised = "".join(character.lower() for character in name if character.isalnum())
            is_ebitda = "ebitda" in normalised
            is_pre_depreciation_profit = (
                "profitbefore" in normalised
                and "depreciation" in normalised
                and "interest" in normalised
            )
            if name in direct_names or is_ebitda or is_pre_depreciation_profit:
                return StockService._number(raw_value)

        normalised_values = {
            "".join(character.lower() for character in name if character.isalnum()): raw_value
            for name, raw_value in reported_values.items()
        }

        def first_value(predicate):
            return next(
                (StockService._number(raw_value) for name, raw_value in normalised_values.items() if predicate(name)),
                0.0,
            )

        # Many NSE filings use company-specific extension names rather than
        # the standard tags above. Derive EBITDA only when all the ingredients
        # have a clear income-statement meaning.
        pbt = first_value(
            lambda name: name in {"profitbeforetax", "profitlossbeforetax"}
            or ("profit" in name and "before" in name and "tax" in name)
        )
        finance_cost = first_value(
            lambda name: "financecost" in name
            or ("interestexpense" in name and "interestincome" not in name)
        )
        depreciation = first_value(
            lambda name: "depreciation" in name
            and ("expense" in name or "amortisation" in name or "amortization" in name)
        )
        # Do not call PBT itself EBITDA when the required add-backs are absent.
        return pbt + finance_cost + depreciation if pbt and (finance_cost or depreciation) else 0.0

    def _period_values(
        self, root: ElementTree.Element, report_date: Optional[datetime]
    ) -> Mapping[str, float]:
        """Return only top-level XBRL facts matching the filing's reporting date."""
        if not report_date:
            return {}

        contexts = {}
        for context in root.iter():
            if self._tag_name(context) != "context":
                continue
            context_id = context.get("id")
            period = next((item for item in context if self._tag_name(item) == "period"), None)
            if not context_id or period is None:
                continue
            start = self._context_date(period, "startDate")
            end = self._context_date(period, "endDate")
            instant = self._context_date(period, "instant")
            has_dimension = any(
                self._tag_name(item) in {"scenario", "segment", "explicitMember", "typedMember"}
                for item in context.iter()
            )
            contexts[context_id] = (start, end or instant, bool(instant), has_dimension)

        candidates = {}
        target_date = report_date.date()
        for element in root.iter():
            context_id = element.get("contextRef")
            if not context_id or not element.text or context_id not in contexts:
                continue
            start, end, is_instant, has_dimension = contexts[context_id]
            if end != target_date:
                continue
            name = self._tag_name(element)
            value = self._number(element.text)
            duration_days = (end - start).days if start and not is_instant else 0
            # Prefer primary (non-segment) facts. For duration facts ending on
            # the same date, prefer the shortest period: quarterly rather than
            # a cumulative year-to-date number.
            rank = (1 if has_dimension else 0, duration_days)
            current = candidates.get(name)
            if current is None or rank < current[0]:
                candidates[name] = (rank, value)
        return {name: candidate[1] for name, candidate in candidates.items()}

    @staticmethod
    def _context_date(period: ElementTree.Element, name: str):
        element = next((item for item in period if StockService._tag_name(item) == name), None)
        if element is None or not element.text:
            return None
        try:
            return datetime.strptime(element.text.strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    @staticmethod
    def _tag_name(element: ElementTree.Element) -> str:
        return element.tag.rsplit("}", 1)[-1]

    @staticmethod
    def _filing_date(filing: Mapping[str, Any]) -> Optional[datetime]:
        for key in ("qe_Date", "toDate", "to_date", "periodEnd", "period_end"):
            raw_value = filing.get(key)
            if not raw_value:
                continue
            for date_format in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%y"):
                try:
                    return datetime.strptime(str(raw_value), date_format)
                except (TypeError, ValueError):
                    continue
        return None

    @staticmethod
    def _is_previous_year_period(
        latest_date: Optional[datetime], candidate_date: Optional[datetime]
    ) -> bool:
        return bool(
            latest_date
            and candidate_date
            and latest_date.month == candidate_date.month
            and latest_date.day == candidate_date.day
            and latest_date.year - candidate_date.year == 1
        )

    @staticmethod
    def _growth(current: Any, previous: Any) -> float:
        current_value = StockService._number(current)
        previous_value = StockService._number(previous)
        # Use the absolute prior value so that a loss-to-profit turnaround is
        # positive and a larger loss is negative. Dividing by a negative prior
        # value would reverse those signals.
        return (
            ((current_value - previous_value) / abs(previous_value)) * 100
            if previous_value
            else 0.0
        )

    @staticmethod
    def _is_financial_company(quote: Mapping[str, Any]) -> bool:
        return StockService._quote_industry_contains(
            quote, ("NBFC", "FINANCE", "BANK", "INSURANCE")
        )

    @staticmethod
    def _is_lender(quote: Mapping[str, Any]) -> bool:
        return StockService._quote_industry_contains(quote, ("NBFC", "FINANCE", "BANK")) and not StockService._quote_industry_contains(quote, ("INSURANCE",))

    @staticmethod
    def _quote_industry_contains(quote: Mapping[str, Any], terms: tuple) -> bool:
        details = quote.get("secInfo", {})
        text = " ".join(
            str(details.get(key, ""))
            for key in ("basicIndustry", "industryInfo", "sector", "macro")
        ).upper()
        return any(term in text for term in terms)

    @staticmethod
    def _quote_metadata(quote: Mapping[str, Any]) -> Mapping[str, Any]:
        """Support both historical and current NSE quote response casing."""
        metadata = quote.get("metadata") or quote.get("metaData") or {}
        return metadata if isinstance(metadata, Mapping) else {}

    @staticmethod
    def _is_active_equity_quote(quote: Mapping[str, Any]) -> bool:
        """Reject NSE's quote shells for suspended or delisted securities."""
        status = str(quote.get("secInfo", {}).get("secStatus", "")).upper()
        return not any(term in status for term in ("SUSPEND", "DELIST", "INACTIVE"))

    @classmethod
    def _market_cap_crore(cls, quote: Mapping[str, Any]) -> float:
        """Calculate market capitalisation from NSE's live price and issued shares."""
        # NSE's current NextApi quote response exposes tradeInfo at the top
        # level. Older quote responses placed it under marketDeptOrderBook.
        order_book = quote.get("marketDeptOrderBook") or {}
        trade_info = quote.get("tradeInfo") or order_book.get("tradeInfo") or {}
        direct_market_cap = cls._number(
            trade_info.get("totalMarketCap") or trade_info.get("marketCap")
        )
        # Current NSE NextApi reports totalMarketCap in rupees; the UI/API use
        # ₹ crore throughout.
        if direct_market_cap:
            return direct_market_cap / 10_000_000

        price_info = quote.get("priceInfo") or {}
        price = cls._number(
            price_info.get("lastPrice")
            or price_info.get("close")
            or price_info.get("previousClose")
        )
        security_info = quote.get("securityInfo") or {}
        issued_size = (
            trade_info.get("issuedSize")
            or security_info.get("issuedSize")
            or security_info.get("issuedCap")
            or cls._quote_metadata(quote).get("issuedSize")
        )
        if isinstance(issued_size, Mapping):
            issued_size = issued_size.get("quantity") or issued_size.get("value")
        shares = cls._number(issued_size)
        # ₹1 crore equals 10,000,000 rupees.
        return (price * shares) / 10_000_000 if price and shares else 0.0

    def _yahoo_valuation(self, symbol: str) -> Mapping[str, float]:
        """Cache Yahoo valuation fields used only when NSE does not report them."""
        with self._yahoo_valuation_cache_lock:
            cached = self._yahoo_valuation_cache.get(symbol)
            if cached and datetime.utcnow() - cached[0] < self.YAHOO_VALUATION_CACHE_TTL:
                return dict(cached[1])
        try:
            import yfinance as yf

            ticker = yf.Ticker(f"{symbol}.NS")
            fast_info = ticker.fast_info
            info = ticker.info
            market_cap = self._number(fast_info.get("market_cap"))
            if not market_cap:
                market_cap = self._number(info.get("marketCap"))
            result = {
                "market_cap_crore": market_cap / 10_000_000 if market_cap else 0.0,
                "pe_ratio": self._number(fast_info.get("trailing_pe") or info.get("trailingPE")),
                "peg_ratio": self._number(info.get("pegRatio")),
            }
        except Exception as exc:
            logger.warning("Yahoo Finance valuation fallback failed for %s: %s", symbol, exc)
            result = {"market_cap_crore": 0.0, "pe_ratio": 0.0, "peg_ratio": 0.0}
        with self._yahoo_valuation_cache_lock:
            self._yahoo_valuation_cache[symbol] = (datetime.utcnow(), result)
        return dict(result)

    def _yahoo_market_cap_crore(self, symbol: str) -> float:
        """Use Yahoo Finance only when NSE omits issued shares/market cap."""
        return self._number(self._yahoo_valuation(symbol).get("market_cap_crore"))

    def _yahoo_pe_ratio(self, symbol: str) -> float:
        """Use Yahoo's trailing P/E only when the NSE quote omits it."""
        return self._number(self._yahoo_valuation(symbol).get("pe_ratio"))

    def _last_completed_close(
        self, symbol: str, quote: Mapping[str, Any]
    ) -> tuple[float, str]:
        """Return the latest close strictly before today and its trading date."""
        previous_close = self._number(
            self._quote_metadata(quote).get("previousClose")
            or (quote.get("priceInfo") or {}).get("previousClose")
        )
        token = os.getenv("UPSTOX_ACCESS_TOKEN")
        isin = str(
            self._quote_metadata(quote).get("isinCode")
            or self._quote_metadata(quote).get("isin")
            or ""
        ).strip()
        if token and isin:
            try:
                today = datetime.now().date()
                response = requests.get(
                    "https://api.upstox.com/v3/historical-candle/"
                    f"NSE_EQ%7C{isin}/days/1/{today.isoformat()}/"
                    f"{(today - timedelta(days=10)).isoformat()}",
                    headers={
                        "Accept": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    timeout=5,
                )
                response.raise_for_status()
                candles = response.json().get("data", {}).get("candles", [])
                completed = []
                for candle in candles:
                    candle_date = datetime.fromisoformat(
                        str(candle[0]).replace("Z", "+00:00")
                    ).date()
                    if candle_date < today:
                        completed.append((candle_date, self._number(candle[4])))
                if completed:
                    close_date, upstox_close = max(completed, key=lambda item: item[0])
                    return previous_close or upstox_close, close_date.isoformat()
            except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
                logger.warning("Upstox previous-close lookup failed for %s: %s", symbol, exc)

        # Public fallback keeps LCP available when an Upstox token is absent or
        # temporarily expired. The server-side stock cache prevents repeated calls.
        try:
            response = requests.get(
                f"https://query2.finance.yahoo.com/v8/finance/chart/{symbol}.NS",
                params={"range": "10d", "interval": "1d", "events": "history"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5,
            )
            response.raise_for_status()
            result = response.json()["chart"]["result"][0]
            timestamps = result.get("timestamp") or []
            closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            today = datetime.now().date()
            completed = [
                (datetime.utcfromtimestamp(timestamp).date(), self._number(close))
                for timestamp, close in zip(timestamps, closes)
                if close is not None and datetime.utcfromtimestamp(timestamp).date() < today
            ]
            if completed:
                close_date, historical_close = completed[-1]
                # NSE is authoritative for the price shown in its live quote;
                # the daily series supplies the associated completed-session date.
                return previous_close or historical_close, close_date.isoformat()
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning("Previous closing-date lookup failed for %s: %s", symbol, exc)
        return previous_close, ""

    def _yahoo_peg_ratio(self, symbol: str) -> float:
        """Use Yahoo's provider-reported PEG instead of deriving it from one quarter."""
        return self._number(self._yahoo_valuation(symbol).get("peg_ratio"))

    @staticmethod
    def _normalise_symbol(symbol: str) -> str:
        return symbol.strip().upper().removesuffix(".NS")

    @staticmethod
    def _normalise_lookup(value: str) -> str:
        return " ".join(
            "".join(character if character.isalnum() else " " for character in value.upper()).split()
        )

    @staticmethod
    def _meaningful_lookup_words(value: str):
        ignored_words = {"LIMITED", "LTD", "INDIA", "INDIAN", "THE", "AND", "COMPANY", "CO"}
        return [word for word in value.split() if word not in ignored_words]

    @staticmethod
    def _number(value: Any) -> float:
        if value is None or value == "":
            return 0.0
        try:
            number = float(str(value).replace(",", ""))
            return number if math.isfinite(number) else 0.0
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _empty_data(symbol: str) -> StockData:
        return {
            "symbol": symbol,
            "pe_ratio": 0.0,
            "last_close_price": 0.0,
            "last_close_date": "",
            "market_cap_crore": 0.0,
            "market_cap_source": "",
            "profit_margin": 0.0,
            "profit_margin_yoy_change": 0.0,
            "yoy_revenue": 0.0,
            "yoy_profit": 0.0,
            "operating_cash_flow_yoy": 0.0,
            "free_cash_flow_yoy": 0.0,
            "net_debt_yoy": 0.0,
            "debt_to_equity": 0.0,
        }
