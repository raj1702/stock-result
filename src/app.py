import os
import json
import re
from datetime import timedelta
from urllib.parse import urlencode

from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from services.plan_service import PlanService, WISHLIST_LIMIT, WishlistError
from services.payment_service import PaymentService
from services.secret_loader import load_runtime_secrets
from services.stock_service import StockService

load_dotenv()
load_runtime_secrets()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COGNITO_REDIRECT_URI", "").startswith("https://"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
stock_service = StockService(api_client=None)  # No need to pass api_client
plan_service = PlanService()
payment_service = PaymentService()

COGNITO_REGION = os.getenv("COGNITO_REGION", "ap-south-1")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.getenv("COGNITO_CLIENT_ID", "")
COGNITO_CLIENT_SECRET = os.getenv("COGNITO_CLIENT_SECRET", "")
COGNITO_DOMAIN = os.getenv("COGNITO_DOMAIN", "").rstrip("/")
COGNITO_REDIRECT_URI = os.getenv("COGNITO_REDIRECT_URI", "")
COGNITO_LOGOUT_URI = os.getenv("COGNITO_LOGOUT_URI", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
SEO_BASE_URL = os.getenv("SEO_BASE_URL", "https://resultlens.in").rstrip("/")

oauth = OAuth(app)
cognito = None
if all((COGNITO_USER_POOL_ID, COGNITO_CLIENT_ID, COGNITO_CLIENT_SECRET, COGNITO_DOMAIN)):
    issuer = (
        f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/"
        f"{COGNITO_USER_POOL_ID}"
    )
    cognito = oauth.register(
        name="cognito",
        client_id=COGNITO_CLIENT_ID,
        client_secret=COGNITO_CLIENT_SECRET,
        authorize_url=f"{COGNITO_DOMAIN}/oauth2/authorize",
        access_token_url=f"{COGNITO_DOMAIN}/oauth2/token",
        jwks_uri=f"{issuer}/.well-known/jwks.json",
        client_kwargs={"scope": "openid email profile"},
    )


def _authentication_ready():
    return bool(cognito and app.secret_key and COGNITO_REDIRECT_URI and COGNITO_LOGOUT_URI)


def _stock_slug(symbol):
    """Create a stable, readable URL segment from an NSE symbol."""
    return re.sub(r"[^a-z0-9]+", "-", symbol.lower().replace("&", "-and-")).strip("-")


def _public_stock_universe():
    """Return the current supported index universes without financial calls."""
    stocks = {}
    loaders = (
        ("Nifty 50", stock_service.nifty_50_constituents),
        ("Nifty Next 50", stock_service.nifty_next_50_constituents),
        ("Midcap 150", stock_service.midcap_150_constituents),
        ("Smallcap 250", stock_service.smallcap_250_constituents),
        ("Nifty Microcap 250", stock_service.microcap_250_constituents),
    )
    for index_name, loader in loaders:
        for item in loader():
            symbol = str(item.get("symbol", "")).strip().upper()
            if not symbol:
                continue
            existing = stocks.setdefault(symbol, {
                "symbol": symbol,
                "company": str(item.get("company") or symbol).strip(),
                "slug": _stock_slug(symbol),
                "indices": [],
            })
            if index_name not in existing["indices"]:
                existing["indices"].append(index_name)
    return sorted(stocks.values(), key=lambda item: item["company"].casefold())


def _guest_stock_access(symbol, *, record=False, limit=2, session_key="guest_stock_symbols"):
    """Allow two distinct stocks per guest browser before requiring sign-in."""
    if session.get("user") or not _authentication_ready():
        return None
    viewed = list(dict.fromkeys(session.get(session_key, [])))
    if symbol in viewed:
        return None
    if len(viewed) >= limit:
        return jsonify({
            "auth_required": True,
            "error": "Sign in to continue exploring stock results.",
            "login_url": "/login?next=/",
            "signup_url": "/signup?next=/",
        }), 401
    if record:
        viewed.append(symbol)
        session.permanent = True
        session[session_key] = viewed
    return None


def _plan_limit_response(usage):
    return jsonify({
        "plan_limit_reached": True,
        "error": "Your monthly stock limit is used. Upgrade your plan to continue.",
        **usage,
    }), 403


def _stock_access_gate(symbol, *, screening_preview=False):
    guest_options = {
        "limit": 3,
        "session_key": "guest_screening_symbols",
    } if screening_preview else {}
    blocked = _guest_stock_access(symbol, **guest_options)
    if blocked:
        return blocked
    user = session.get("user")
    if not user:
        return None
    usage = plan_service.can_access_stock(user["sub"], symbol)
    return None if usage["allowed"] else _plan_limit_response(usage)


def _complete_stock_access(symbol, *, screening_preview=False):
    guest_options = {
        "limit": 3,
        "session_key": "guest_screening_symbols",
    } if screening_preview else {}
    _guest_stock_access(symbol, record=True, **guest_options)
    user = session.get("user")
    if not user:
        return None
    usage = plan_service.record_stock_usage(user["sub"], symbol)
    if not usage["allowed"]:
        return _plan_limit_response(usage)
    return None


@app.route('/health', methods=['GET'])
def health():
    """Cheap liveness check for the ECS task and load balancer."""
    return jsonify({"status": "ok"}), 200


@app.route('/api/results-calendar', methods=['GET'])
def results_calendar():
    """Return all announced NSE board-meeting events for today and tomorrow."""
    try:
        return jsonify(stock_service.results_calendar()), 200
    except Exception:
        app.logger.exception("Results calendar lookup failed")
        return jsonify({"error": "Results calendar is temporarily unavailable."}), 502


@app.route('/events-calendar', methods=['GET'])
def events_calendar():
    """Display NSE board-meeting events for today and the coming week."""
    try:
        # Today + tomorrow + seven additional calendar days.
        calendar = stock_service.results_calendar(days=9)
        return render_template('events_calendar.html', calendar=calendar, calendar_error=None)
    except Exception:
        app.logger.exception("Full events calendar lookup failed")
        return render_template(
            'events_calendar.html', calendar={"days": []},
            calendar_error="The events calendar is temporarily unavailable.",
        ), 502


@app.route('/robots.txt', methods=['GET'])
def robots_txt():
    body = "\n".join((
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /auth/",
        "Disallow: /login",
        "Disallow: /signup",
        "Disallow: /logout",
        "Disallow: /search",
        "Disallow: /search-access",
        "Disallow: /screening/",
        "Disallow: /interpretation/",
        "Disallow: /stock/",
        f"Sitemap: {SEO_BASE_URL}/sitemap.xml",
        "",
    ))
    return Response(body, mimetype="text/plain")


@app.route('/sitemap.xml', methods=['GET'])
def sitemap_xml():
    paths = ("/", "/events-calendar", "/methodology", "/privacy", "/terms", "/refund-policy", "/about", "/stocks")
    urls = [f"  <url><loc>{SEO_BASE_URL}{path}</loc></url>" for path in paths]
    try:
        urls.extend(
            f"  <url><loc>{SEO_BASE_URL}/stocks/{stock['slug']}</loc></url>"
            for stock in _public_stock_universe()
        )
    except Exception:
        app.logger.exception("Unable to add stock pages to sitemap")
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls)
        + '\n</urlset>\n'
    )
    return Response(body, mimetype="application/xml")


@app.route('/', methods=['GET'])
def home():
    return render_template('index.html', current_user=session.get("user"))


@app.route('/methodology', methods=['GET'])
def methodology():
    return render_template('methodology.html')


@app.route('/privacy', methods=['GET'])
def privacy():
    return render_template('privacy.html')


@app.route('/terms', methods=['GET'])
def terms():
    return render_template('terms.html')


@app.route('/refund-policy', methods=['GET'])
def refund_policy():
    return render_template('refund_policy.html')


@app.route('/about', methods=['GET'])
def about():
    return render_template('about.html')


@app.route('/stocks', methods=['GET'])
def public_stocks():
    try:
        stocks = _public_stock_universe()
    except Exception:
        app.logger.exception("Public stock directory unavailable")
        return render_template('stocks.html', stocks=[], selected_stock=None), 503
    return render_template('stocks.html', stocks=stocks, selected_stock=None)


@app.route('/stocks/<slug>', methods=['GET'])
def public_stock(slug):
    try:
        stocks = _public_stock_universe()
    except Exception:
        app.logger.exception("Public stock page unavailable")
        return render_template('stocks.html', stocks=[], selected_stock=None), 503
    selected_stock = next((stock for stock in stocks if stock["slug"] == slug.lower()), None)
    if not selected_stock:
        return render_template('stocks.html', stocks=stocks, selected_stock=None), 404
    return render_template('stocks.html', stocks=stocks, selected_stock=selected_stock)


@app.route('/login', methods=['GET'])
def login():
    if not _authentication_ready():
        return jsonify({"error": "Authentication is not configured on this server."}), 503
    requested_path = request.args.get("next", "/")
    session["post_login_path"] = (
        requested_path if requested_path.startswith("/") and not requested_path.startswith("//") else "/"
    )
    # Do not silently reuse the last Cognito/Google identity. Cognito handles
    # `login` locally and forwards `select_account` to federated providers.
    return cognito.authorize_redirect(
        COGNITO_REDIRECT_URI,
        prompt="login select_account",
    )


@app.route('/signup', methods=['GET'])
def signup():
    if not _authentication_ready():
        return jsonify({"error": "Authentication is not configured on this server."}), 503
    requested_path = request.args.get("next", "/")
    session["post_login_path"] = (
        requested_path if requested_path.startswith("/") and not requested_path.startswith("//") else "/"
    )
    # Authlib creates and stores the OAuth state/nonce before generating the
    # authorization URL. Cognito's `screen_hint` is ignored for local user-pool
    # accounts, so preserve those secure parameters and open its dedicated
    # managed-login registration endpoint instead.
    authorization_response = cognito.authorize_redirect(COGNITO_REDIRECT_URI)
    signup_url = authorization_response.headers["Location"].replace(
        f"{COGNITO_DOMAIN}/oauth2/authorize",
        f"{COGNITO_DOMAIN}/signup",
        1,
    )
    return redirect(signup_url)


@app.route('/auth/callback', methods=['GET'])
def auth_callback():
    if not _authentication_ready():
        return jsonify({"error": "Authentication is not configured on this server."}), 503
    try:
        token = cognito.authorize_access_token()
        user = token.get("userinfo")
        if not user:
            raise ValueError("Cognito returned no verified OpenID user information")
    except Exception:
        app.logger.exception("Cognito callback failed")
        return redirect(url_for("home", auth_error="signin_failed"))
    post_login_path = session.get("post_login_path", "/")
    session.clear()
    session.permanent = True
    session["user"] = {
        "sub": user.get("sub"),
        "email": user.get("email"),
        "name": user.get("name") or user.get("email"),
    }
    try:
        plan_service.ensure_user(session["user"])
        network_hash = plan_service.hash_network_address(request.remote_addr)
        plan_service.update_login_context(session["user"]["sub"], network_hash)
    except Exception:
        # Authentication should still succeed during a temporary DynamoDB issue.
        # Plan-protected actions will fail closed when they check entitlement.
        app.logger.exception("Unable to initialise the user plan")
    return redirect(post_login_path)


@app.route('/auth/status', methods=['GET'])
def auth_status():
    user = session.get("user")
    return jsonify({"authenticated": bool(user), "user": user if user else None})


@app.route('/api/plan', methods=['GET'])
def plan_status():
    user = session.get("user")
    if not user:
        return jsonify({
            "authenticated": False,
            "error": "Sign in to view your plan.",
            "login_url": "/login?next=/",
        }), 401
    try:
        plan = plan_service.ensure_user(user)
        usage = plan_service.get_usage(user["sub"], plan)
        return jsonify({
            "authenticated": True,
            **plan,
            **usage,
            "payments_enabled": payment_service.ready,
            "paid_plans": payment_service.public_plans(),
        }), 200
    except Exception:
        app.logger.exception("Unable to load the user plan")
        return jsonify({"error": "Your plan is temporarily unavailable."}), 503


@app.route('/api/wishlists', methods=['GET', 'POST'])
def wishlists():
    user = session.get("user")
    if not user:
        return jsonify({
            "auth_required": True,
            "error": "Sign in to use your wishlists.",
            "login_url": "/login?next=/",
            "signup_url": "/signup?next=/",
        }), 401
    try:
        if request.method == 'GET':
            return jsonify({
                "wishlists": plan_service.list_wishlists(user["sub"]),
                "limit": WISHLIST_LIMIT,
            }), 200
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Provide a wishlist name."}), 400
        descriptor = plan_service.create_wishlist(user["sub"], payload.get("name"))
        return jsonify({"wishlist": descriptor}), 201
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        app.logger.exception("Wishlist collection request failed")
        return jsonify({"error": "Your wishlists are temporarily unavailable."}), 503


@app.route('/api/wishlist', methods=['GET', 'POST'])
def wishlist():
    user = session.get("user")
    if not user:
        return jsonify({
            "auth_required": True,
            "error": "Sign in to use your wishlist.",
            "login_url": "/login?next=/",
            "signup_url": "/signup?next=/",
        }), 401
    try:
        if request.method == 'GET':
            items = plan_service.list_wishlist(user["sub"], wishlist_id=request.args.get("wishlist_id"))
            return jsonify({"items": items, "count": len(items)}), 200

        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Invalid wishlist request."}), 400
        symbol = str(payload.get("symbol") or "").strip().upper()
        company = str(payload.get("company") or symbol).strip()[:120]
        if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", symbol):
            return jsonify({"error": "Invalid stock symbol."}), 400
        item = plan_service.save_to_wishlist(
            user["sub"], symbol, company, wishlist_id=payload.get("wishlist_id"),
        )
        return jsonify({"saved": True, "item": item}), 201
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        app.logger.exception("Wishlist request failed")
        return jsonify({"error": "Your wishlist is temporarily unavailable."}), 503


@app.route('/api/wishlist/bulk', methods=['POST'])
def bulk_save_wishlist():
    user = session.get("user")
    if not user:
        return jsonify({"auth_required": True, "error": "Sign in to use your wishlist."}), 401
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid wishlist request."}), 400
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"error": "No stocks were provided."}), 400
    if len(raw_items) > 500:
        return jsonify({"error": "Save up to 500 stocks per request."}), 400
    unique = {}
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        symbol = str(raw.get("symbol") or "").strip().upper()
        company = str(raw.get("company") or symbol).strip()[:120]
        if re.fullmatch(r"[A-Z0-9&.-]{1,30}", symbol):
            unique[symbol] = {"symbol": symbol, "company": company}
    if not unique:
        return jsonify({"error": "No valid stock symbols were provided."}), 400
    try:
        items = plan_service.save_many_to_wishlist(
            user["sub"], list(unique.values()), wishlist_id=payload.get("wishlist_id"),
        )
        return jsonify({"saved": True, "items": items, "count": len(items)}), 201
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        app.logger.exception("Unable to bulk-save wishlist items")
        return jsonify({"error": "Your wishlist is temporarily unavailable."}), 503


@app.route('/api/wishlist/news', methods=['GET'])
def wishlist_news():
    """Return recent news for the signed-in user's saved NSE instruments."""
    user = session.get("user")
    if not user:
        return jsonify({"auth_required": True, "error": "Sign in to view wishlist news."}), 401
    try:
        stocks = plan_service.list_wishlist(user["sub"], wishlist_id=request.args.get("wishlist_id"))
        return jsonify(stock_service.wishlist_news(stocks)), 200
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        app.logger.exception("Wishlist news lookup failed")
        return jsonify({"error": "Wishlist news is temporarily unavailable."}), 503


@app.route('/api/stock-updates/<symbol>', methods=['GET'])
def stock_updates(symbol):
    """Return quota-free upcoming events and recent news for one NSE stock."""
    symbol = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", symbol):
        return jsonify({"error": "Invalid stock symbol."}), 400
    result = {"symbol": symbol, "events": {"items": [], "count": 0}, "news": {"items": [], "count": 0}}
    try:
        result["events"] = stock_service.upcoming_stock_events(symbol)
    except Exception:
        app.logger.exception("Upcoming stock-event lookup failed for %s", symbol)
        result["events"]["error"] = "Upcoming events are temporarily unavailable."
    try:
        result["news"] = stock_service.wishlist_news([{"symbol": symbol, "company": symbol}])
    except Exception:
        app.logger.exception("Current stock-news lookup failed for %s", symbol)
        result["news"]["error"] = "Recent news is temporarily unavailable."
    return jsonify(result), 200


@app.route('/api/wishlist/<symbol>', methods=['DELETE'])
def remove_wishlist_item(symbol):
    user = session.get("user")
    if not user:
        return jsonify({"auth_required": True, "error": "Sign in to use your wishlist."}), 401
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", symbol):
        return jsonify({"error": "Invalid stock symbol."}), 400
    try:
        plan_service.remove_from_wishlist(
            user["sub"], symbol, wishlist_id=request.args.get("wishlist_id"),
        )
        return jsonify({"removed": True, "symbol": symbol}), 200
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception:
        app.logger.exception("Unable to remove wishlist item")
        return jsonify({"error": "Your wishlist is temporarily unavailable."}), 503


@app.route('/api/payments/order', methods=['POST'])
def create_payment_order():
    user = session.get("user")
    if not user:
        return jsonify({"error": "Sign in before purchasing a plan."}), 401
    try:
        payload = request.get_json(silent=True) or {}
        requested_tier = (payload.get("tier") or "").lower()
        current_plan = plan_service.ensure_user(user)
        tier_rank = {"free": 0, "bronze": 1, "silver": 2, "gold": 3}
        if requested_tier not in tier_rank or requested_tier == "free":
            raise ValueError("Unknown paid plan")
        if tier_rank[requested_tier] < tier_rank[current_plan["plan"]]:
            raise ValueError("You cannot purchase a lower plan while your current plan is active")
        return jsonify(payment_service.create_order(user, requested_tier)), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Unable to create Razorpay order")
        return jsonify({"error": "Payment checkout is temporarily unavailable."}), 502


@app.route('/api/payments/verify', methods=['POST'])
def verify_payment():
    user = session.get("user")
    if not user:
        return jsonify({"error": "Sign in before verifying a payment."}), 401
    try:
        payload = request.get_json(silent=True) or {}
        order, payment = payment_service.verify_checkout_payment(user["sub"], payload)
        plan = plan_service.activate_paid_plan(order, payment)
        usage = plan_service.get_usage(user["sub"], plan)
        return jsonify({"verified": True, **plan, **usage}), 200
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        app.logger.exception("Unable to verify Razorpay payment")
        return jsonify({"error": "Payment verification failed. Your plan was not changed."}), 502


@app.route('/api/payments/webhook', methods=['POST'])
def razorpay_webhook():
    raw_body = request.get_data(cache=False)
    signature = request.headers.get("X-Razorpay-Signature", "")
    try:
        payment_service.verify_webhook(raw_body, signature)
        event = json.loads(raw_body)
        order, payment = payment_service.captured_payment_from_webhook(event)
        if order and payment:
            plan_service.activate_paid_plan(order, payment)
        return jsonify({"received": True}), 200
    except Exception:
        app.logger.exception("Rejected Razorpay webhook")
        return jsonify({"error": "Invalid webhook"}), 400


@app.route('/logout', methods=['GET'])
def logout():
    session.clear()
    if not COGNITO_DOMAIN or not COGNITO_CLIENT_ID or not COGNITO_LOGOUT_URI:
        return redirect(url_for("home"))
    query = urlencode({"client_id": COGNITO_CLIENT_ID, "logout_uri": COGNITO_LOGOUT_URI})
    return redirect(f"{COGNITO_DOMAIN}/logout?{query}")


@app.route('/search', methods=['GET'])
def search_stock():
    try:
        query = request.args.get('query', '')
        symbol = stock_service.resolve_symbol(query)
        if not symbol:
            return jsonify({"error": "No NSE equity symbol found for that company name."}), 404
        blocked = _stock_access_gate(symbol)
        if blocked:
            return blocked
        stock_data = stock_service.fetch_stock_data(symbol)
        limit_error = _complete_stock_access(symbol)
        if limit_error:
            return limit_error
        return jsonify(stock_data), 200
    except Exception as exc:
        app.logger.exception("Stock search failed")
        return jsonify({"error": f"Stock search failed: {exc}"}), 502


@app.route('/search-options', methods=['GET'])
def search_options():
    """Return company matches without checking or consuming stock quota."""
    try:
        matches = stock_service.search_symbol_candidates(request.args.get('query', ''))
        return jsonify(matches), 200
    except Exception:
        app.logger.exception("Stock search suggestions failed")
        return jsonify({"error": "Unable to find matching companies."}), 502


@app.route('/search-access', methods=['GET'])
def search_access():
    """Apply the guest limit before serving a browser-cached stock result."""
    try:
        symbol = stock_service.resolve_symbol(request.args.get('query', ''))
        if not symbol:
            return jsonify({"error": "No NSE equity symbol found for that company name."}), 404
        blocked = _stock_access_gate(symbol)
        if blocked:
            return blocked
        limit_error = _complete_stock_access(symbol)
        if limit_error:
            return limit_error
        return jsonify({"allowed": True, "symbol": symbol}), 200
    except Exception as exc:
        app.logger.exception("Stock access check failed")
        return jsonify({"error": f"Unable to check stock access: {exc}"}), 502


@app.route('/nifty-50', methods=['GET'])
def get_nifty_50():
    try:
        stocks = stock_service.nifty_50_constituents()
        return jsonify({"stocks": stocks, "count": len(stocks)}), 200
    except Exception as exc:
        app.logger.exception("NIFTY 50 constituent lookup failed")
        return jsonify({"error": f"Unable to load the current NIFTY 50 list: {exc}"}), 502


@app.route('/nifty-next-50', methods=['GET'])
def get_nifty_next_50():
    try:
        stocks = stock_service.nifty_next_50_constituents()
        return jsonify({"stocks": stocks, "count": len(stocks)}), 200
    except Exception as exc:
        app.logger.exception("NIFTY Next 50 constituent lookup failed")
        return jsonify({"error": f"Unable to load the current NIFTY Next 50 list: {exc}"}), 502


@app.route('/midcap-150', methods=['GET'])
def get_midcap_150():
    try:
        stocks = stock_service.midcap_150_constituents()
        return jsonify({"stocks": stocks, "count": len(stocks)}), 200
    except Exception as exc:
        app.logger.exception("Midcap 150 constituent lookup failed")
        return jsonify({"error": f"Unable to load the current Midcap 150 list: {exc}"}), 502


@app.route('/smallcap-250', methods=['GET'])
def get_smallcap_250():
    try:
        stocks = stock_service.smallcap_250_constituents()
        return jsonify({"stocks": stocks, "count": len(stocks)}), 200
    except Exception as exc:
        app.logger.exception("Smallcap 250 constituent lookup failed")
        return jsonify({"error": f"Unable to load the current Smallcap 250 list: {exc}"}), 502


@app.route('/microcap-250', methods=['GET'])
def get_microcap_250():
    try:
        stocks = stock_service.microcap_250_constituents()
        return jsonify({"stocks": stocks, "count": len(stocks)}), 200
    except Exception as exc:
        app.logger.exception("Nifty Microcap 250 constituent lookup failed")
        return jsonify({"error": f"Unable to load the current Nifty Microcap 250 list: {exc}"}), 502


@app.route('/screening/<index_name>/<symbol>', methods=['GET'])
def get_screening_result(index_name, symbol):
    """Return a quota-limited screener row without consuming stock allowance."""
    try:
        constituent_loaders = {
            "nifty-50": stock_service.nifty_50_constituents,
            "nifty-next-50": stock_service.nifty_next_50_constituents,
            "midcap-150": stock_service.midcap_150_constituents,
            "smallcap-250": stock_service.smallcap_250_constituents,
            "microcap-250": stock_service.microcap_250_constituents,
        }
        loader = constituent_loaders.get(index_name)
        if not loader:
            return jsonify({"error": "Unknown stock index."}), 404

        constituents = loader()
        symbol = symbol.upper()
        user = session.get("user")
        if user:
            plan = plan_service.get_plan(user["sub"])
            usage = plan_service.get_usage(user["sub"], plan)
            used = set(usage["used_symbols"])
            remaining = usage["stocks_remaining"]
            visible_symbols = []
            for stock in constituents:
                candidate = stock["symbol"].upper()
                if plan["stock_limit"] is None or candidate in used:
                    visible_symbols.append(candidate)
                elif remaining > 0:
                    visible_symbols.append(candidate)
                    remaining -= 1
        else:
            visible_symbols = [stock["symbol"].upper() for stock in constituents[:3]]

        if symbol not in visible_symbols:
            return jsonify({
                "screening_locked": True,
                "error": "This screening row is locked by your current plan.",
            }), 403

        return jsonify(stock_service.fetch_stock_data(symbol)), 200
    except Exception as exc:
        app.logger.exception("Screening result failed")
        return jsonify({"error": f"Screening result unavailable: {exc}"}), 502


@app.route('/screener-data/<index_name>/<symbol>', methods=['GET'])
def get_screener_data(index_name, symbol):
    """Return filterable index metrics without consuming a stock allowance."""
    try:
        constituent_loaders = {
            "nifty-50": stock_service.nifty_50_constituents,
            "nifty-next-50": stock_service.nifty_next_50_constituents,
            "midcap-150": stock_service.midcap_150_constituents,
            "smallcap-250": stock_service.smallcap_250_constituents,
            "microcap-250": stock_service.microcap_250_constituents,
        }
        symbol = symbol.upper()
        if index_name == "wishlist":
            user = session.get("user")
            if not user:
                return jsonify({"auth_required": True, "error": "Sign in to screen your wishlist."}), 401
            constituents = plan_service.list_wishlist(
                user["sub"], wishlist_id=request.args.get("wishlist_id"),
            )
        else:
            loader = constituent_loaders.get(index_name)
            if not loader:
                return jsonify({"error": "Unknown stock index."}), 404
            constituents = loader()
        constituent = next(
            (stock for stock in constituents if stock["symbol"].upper() == symbol),
            None,
        )
        if not constituent:
            return jsonify({"error": "Stock is not a current constituent of this index."}), 404

        data = stock_service.fetch_stock_data(symbol)
        analysis = data.get("analysis") or {}
        metric_keys = (
            "pe_ratio", "market_cap_crore", "last_close_price", "roce", "profit_margin",
            "yoy_revenue", "yoy_profit", "profit_margin_yoy_change",
        )
        metrics = {key: data[key] for key in metric_keys if data.get(key) is not None}
        for positive_only_metric in ("pe_ratio", "market_cap_crore", "last_close_price"):
            if metrics.get(positive_only_metric, 0) <= 0:
                metrics.pop(positive_only_metric, None)
        if analysis.get("available") and analysis.get("score") is not None:
            metrics["earnings_quality_score"] = analysis["score"]

        return jsonify({
            "symbol": symbol,
            "company": constituent.get("company") or symbol,
            "metrics": metrics,
        }), 200
    except WishlistError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    except Exception as exc:
        app.logger.exception("Advanced screener data lookup failed")
        return jsonify({"error": f"Screener data unavailable: {exc}"}), 502


@app.route('/interpretation/<symbol>', methods=['GET'])
def get_interpretation(symbol):
    try:
        symbol = symbol.upper()
        blocked = _stock_access_gate(symbol)
        if blocked:
            return blocked
        stock_data = stock_service.fetch_stock_data(symbol)
        limit_error = _complete_stock_access(symbol)
        if limit_error:
            return limit_error
        interpretation_items = stock_service.generate_interpretation(symbol, stock_data)
        return jsonify({
            "symbol": stock_data["symbol"],
            # Keep a plain-text version for API clients or an older browser
            # page that expects a single interpretation string.
            "interpretation": "\n".join(item["text"] for item in interpretation_items),
            "interpretation_items": interpretation_items,
        }), 200
    except Exception as exc:
        app.logger.exception("Interpretation failed")
        return jsonify({"error": f"Interpretation unavailable: {exc}"}), 502

@app.route('/stock/<symbol>', methods=['GET'])
def get_stock_results(symbol):
    try:
        symbol = symbol.upper()
        screening_preview = request.args.get("preview") == "screening" and not session.get("user")
        blocked = _stock_access_gate(symbol, screening_preview=screening_preview)
        if blocked:
            return blocked
        stock_data = stock_service.fetch_stock_data(symbol)
        limit_error = _complete_stock_access(symbol, screening_preview=screening_preview)
        if limit_error:
            return limit_error
        return jsonify(stock_data), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    app.run(debug=True, port=5050)
