import os
import hashlib
import hmac
import re
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError
from boto3.dynamodb.conditions import Key


TIER_ORDER = ("free", "bronze", "silver", "gold")
TIER_LIMITS = {
    "free": 10,
    "bronze": 25,
    "silver": 40,
    "gold": None,
}
TIER_DURATION = timedelta(days=30)
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")
DISPOSABLE_EMAIL_DOMAINS = {
    "10minutemail.com", "guerrillamail.com", "mailinator.com", "tempmail.com",
    "temp-mail.org", "yopmail.com",
}
WISHLIST_LIMIT = 5
LEGACY_WISHLIST_ID = "legacy"


class WishlistError(ValueError):
    """A wishlist validation error that can be returned to the caller."""

    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


class PlanService:
    """Store and resolve a user's paid plan and stock quota in DynamoDB."""

    def __init__(self):
        region = os.getenv("AWS_REGION", "ap-south-1")
        table_name = os.getenv("DYNAMODB_TABLE_NAME", "earnings-assistant")
        self.referral_secret = os.getenv("REFERRAL_CODE_SECRET") or os.getenv("FLASK_SECRET_KEY", "")
        self.table = boto3.resource("dynamodb", region_name=region).Table(table_name)
        self.table_name = table_name
        self.dynamodb_client = self.table.meta.client

    @staticmethod
    def _now():
        return datetime.now(INDIA_TIMEZONE)

    @staticmethod
    def _parse_datetime(value):
        return datetime.fromisoformat(value) if value else None

    @staticmethod
    def _format_datetime(value):
        return value.isoformat() if value else None

    def ensure_user(self, user):
        plan, _created = self.ensure_user_with_status(user)
        return plan

    def _wishlist_catalog(self, user_id):
        """Expose existing single-list data in place; leave new users empty."""
        key = {"PK": f"USER#{user_id}", "SK": "WISHLISTS"}
        catalog = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if catalog:
            return catalog
        legacy = self.table.query(
            KeyConditionExpression=(
                Key("PK").eq(key["PK"]) & Key("SK").begins_with("WISHLIST#")
            ),
            Limit=1,
            ConsistentRead=True,
        ).get("Items", [])
        if not legacy:
            return {**key, "wishlists": [], "version": 0}
        catalog = {
            **key,
            "version": 1,
            "wishlists": [{
                "id": LEGACY_WISHLIST_ID,
                "name": "My Wishlist",
                "created_at": legacy[0].get("created_at") or self._format_datetime(self._now()),
            }],
        }
        try:
            self.table.put_item(Item=catalog, ConditionExpression="attribute_not_exists(PK)")
            return catalog
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return self.table.get_item(Key=key, ConsistentRead=True)["Item"]

    def list_wishlists(self, user_id):
        return self._wishlist_catalog(user_id)["wishlists"]

    def create_wishlist(self, user_id, name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise WishlistError("Enter a wishlist name between 1 and 40 characters.")
        name = name.strip()
        descriptor = {
            "id": uuid4().hex,
            "name": name,
            "created_at": self._format_datetime(self._now()),
        }
        # One conditional catalog write makes both uniqueness and the cap atomic.
        for _attempt in range(32):
            catalog = self._wishlist_catalog(user_id)
            wishlists = catalog["wishlists"]
            if any(item["name"].casefold() == name.casefold() for item in wishlists):
                raise WishlistError("A wishlist with this name already exists.", 409)
            if len(wishlists) >= WISHLIST_LIMIT:
                raise WishlistError("You can create up to 5 wishlists.", 409)
            version = catalog["version"]
            updated = {**catalog, "wishlists": [*wishlists, descriptor], "version": version + 1}
            condition = {"ConditionExpression": "attribute_not_exists(PK)"}
            if version:
                condition = {
                    "ConditionExpression": "#version = :version",
                    "ExpressionAttributeNames": {"#version": "version"},
                    "ExpressionAttributeValues": {":version": version},
                }
            try:
                self.table.put_item(Item=updated, **condition)
                return descriptor
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
        raise RuntimeError("Wishlist creation encountered repeated concurrent updates")

    def _resolve_wishlist(self, user_id, wishlist_id=None, *, writing=False):
        if wishlist_id is not None and (
            not isinstance(wishlist_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", wishlist_id)
        ):
            raise WishlistError("Invalid wishlist selection.")
        wishlists = self.list_wishlists(user_id)
        if wishlist_id is None:
            if len(wishlists) == 1 and (not writing or wishlists[0]["id"] == LEGACY_WISHLIST_ID):
                return wishlists[0]
            if not wishlists and not writing:
                return None
            raise WishlistError("Select a wishlist first.")
        for descriptor in wishlists:
            if descriptor["id"] == wishlist_id:
                return descriptor
        raise WishlistError("Wishlist not found.", 404)

    @staticmethod
    def _wishlist_item_prefix(descriptor):
        if descriptor["id"] == LEGACY_WISHLIST_ID:
            return "WISHLIST#"
        return f"WISHLIST_ITEM#{descriptor['id']}#"

    def list_wishlist(self, user_id, wishlist_id=None):
        """Return all stocks in the selected owned list without affecting quota."""
        descriptor = self._resolve_wishlist(user_id, wishlist_id)
        if descriptor is None:
            return []
        query = {
            "KeyConditionExpression": (
                Key("PK").eq(f"USER#{user_id}")
                & Key("SK").begins_with(self._wishlist_item_prefix(descriptor))
            ),
            "ConsistentRead": True,
        }
        items = []
        while True:
            response = self.table.query(**query)
            items.extend(response.get("Items", []))
            if not response.get("LastEvaluatedKey"):
                break
            query["ExclusiveStartKey"] = response["LastEvaluatedKey"]
        return sorted(items, key=lambda item: item["symbol"])

    def save_to_wishlist(self, user_id, symbol, company, wishlist_id=None):
        descriptor = self._resolve_wishlist(user_id, wishlist_id, writing=True)
        now = self._format_datetime(self._now())
        item = {
            "PK": f"USER#{user_id}",
            "SK": f"{self._wishlist_item_prefix(descriptor)}{symbol}",
            "symbol": symbol,
            "company": company or symbol,
            "created_at": now,
        }
        self.table.put_item(Item=item)
        return {key: item[key] for key in ("symbol", "company", "created_at")}

    def save_many_to_wishlist(self, user_id, stocks, wishlist_id=None):
        """Save several stocks efficiently without affecting plan usage."""
        descriptor = self._resolve_wishlist(user_id, wishlist_id, writing=True)
        now = self._format_datetime(self._now())
        saved = []
        with self.table.batch_writer(overwrite_by_pkeys=["PK", "SK"]) as batch:
            for stock in stocks:
                symbol = stock["symbol"]
                item = {
                    "PK": f"USER#{user_id}",
                    "SK": f"{self._wishlist_item_prefix(descriptor)}{symbol}",
                    "symbol": symbol,
                    "company": stock.get("company") or symbol,
                    "created_at": now,
                }
                batch.put_item(Item=item)
                saved.append({key: item[key] for key in ("symbol", "company", "created_at")})
        return saved

    def remove_from_wishlist(self, user_id, symbol, wishlist_id=None):
        descriptor = self._resolve_wishlist(user_id, wishlist_id, writing=True)
        self.table.delete_item(Key={
            "PK": f"USER#{user_id}",
            "SK": f"{self._wishlist_item_prefix(descriptor)}{symbol}",
        })

    def ensure_user_with_status(self, user):
        """Create the default Free profile once and report whether it was new."""
        user_id = user.get("sub")
        if not user_id:
            raise ValueError("A Cognito user ID is required")

        now = self._now()
        created = False
        try:
            self.table.put_item(
                Item={
                    "PK": f"USER#{user_id}",
                    "SK": "PROFILE",
                    "email": user.get("email") or "",
                    "plan": "free",
                    "created_at": self._format_datetime(now),
                    "updated_at": self._format_datetime(now),
                },
                ConditionExpression="attribute_not_exists(PK)",
            )
            created = True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        return self.get_plan(user_id), created

    def _email_fingerprint(self, email):
        normalized = (email or "").strip().lower()
        if not normalized:
            return None
        return hmac.new(
            self.referral_secret.encode("utf-8"),
            normalized.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _ensure_email_identity(self, user_id, email):
        fingerprint = self._email_fingerprint(email)
        if not fingerprint:
            return
        try:
            self.table.put_item(
                Item={
                    "PK": f"EMAIL#{fingerprint}",
                    "SK": "IDENTITY",
                    "user_id": user_id,
                    "created_at": self._format_datetime(self._now()),
                },
                ConditionExpression="attribute_not_exists(PK)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            identity = self.table.get_item(
                Key={"PK": f"EMAIL#{fingerprint}", "SK": "IDENTITY"},
                ConsistentRead=True,
            ).get("Item", {})
            if identity.get("user_id") != user_id:
                self.table.update_item(
                    Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
                    UpdateExpression="SET identity_conflict = :value",
                    ExpressionAttributeValues={":value": True},
                )

    def hash_network_address(self, address):
        if not address:
            return None
        return hmac.new(
            self.referral_secret.encode("utf-8"),
            address.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def update_login_context(self, user_id, network_hash):
        if not network_hash:
            return
        self.table.update_item(
            Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
            UpdateExpression="SET last_login_network_hash = :network, updated_at = :updated",
            ExpressionAttributeValues={
                ":network": network_hash,
                ":updated": self._format_datetime(self._now()),
            },
        )

    def _ensure_referral_code(self, user_id):
        """Backfill a stable, non-sequential referral code and its lookup item."""
        digest = hmac.new(
            self.referral_secret.encode("utf-8"),
            user_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        referral_code = digest[:10].upper()
        now = self._format_datetime(self._now())

        lookup = self.table.get_item(
            Key={"PK": f"REFERRAL#{referral_code}", "SK": "LOOKUP"},
            ConsistentRead=True,
        ).get("Item")
        if lookup and lookup.get("referrer_user_id") != user_id:
            raise RuntimeError("Referral-code collision detected")

        self.table.put_item(Item={
            "PK": f"REFERRAL#{referral_code}",
            "SK": "LOOKUP",
            "referrer_user_id": user_id,
            "created_at": lookup.get("created_at", now) if lookup else now,
        })
        self.table.update_item(
            Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
            UpdateExpression="SET referral_code = if_not_exists(referral_code, :code)",
            ExpressionAttributeValues={":code": referral_code},
        )
        return referral_code

    def capture_referral(self, referral_code, current_user_id=None):
        """Validate a share code before preserving it in the browser session."""
        code = (referral_code or "").strip().upper()
        if not code:
            return None
        lookup = self.table.get_item(
            Key={"PK": f"REFERRAL#{code}", "SK": "LOOKUP"},
            ConsistentRead=True,
        ).get("Item")
        if not lookup or lookup.get("referrer_user_id") == current_user_id:
            return None
        return code

    def register_referral(self, referred_user_id, referral_code, email=None, network_hash=None):
        """Bind one inviter to a user; qualification happens after first analysis."""
        code = self.capture_referral(referral_code, current_user_id=referred_user_id)
        if not code:
            return False
        lookup = self.table.get_item(
            Key={"PK": f"REFERRAL#{code}", "SK": "LOOKUP"},
            ConsistentRead=True,
        )["Item"]
        referred_profile = self.table.get_item(
            Key={"PK": f"USER#{referred_user_id}", "SK": "PROFILE"},
            ConsistentRead=True,
        ).get("Item", {})
        if referred_profile.get("identity_conflict"):
            return False
        email_domain = (email or "").strip().lower().rpartition("@")[2]
        if email_domain in DISPOSABLE_EMAIL_DOMAINS:
            return False
        referrer_profile = self.table.get_item(
            Key={"PK": f"USER#{lookup['referrer_user_id']}", "SK": "PROFILE"},
            ConsistentRead=True,
        ).get("Item", {})
        review_flags = []
        if network_hash and network_hash == referrer_profile.get("last_login_network_hash"):
            review_flags.append("shared_network")
        now = self._format_datetime(self._now())
        try:
            self.table.put_item(
                Item={
                    "PK": f"USER#{referred_user_id}",
                    "SK": "REFERRAL",
                    "referral_code": code,
                    "referrer_user_id": lookup["referrer_user_id"],
                    "status": "registered",
                    "registered_at": now,
                    **({"review_flags": review_flags} if review_flags else {}),
                },
                ConditionExpression="attribute_not_exists(PK)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        self.table.update_item(
            Key={"PK": f"USER#{referred_user_id}", "SK": "PROFILE"},
            UpdateExpression="SET referred_by = if_not_exists(referred_by, :referrer)",
            ExpressionAttributeValues={":referrer": lookup["referrer_user_id"]},
        )
        return True

    def qualify_referral(self, referred_user_id):
        """Qualify once and atomically upgrade the inviter by one tier."""
        referral_key = {"PK": f"USER#{referred_user_id}", "SK": "REFERRAL"}
        for _ in range(4):
            referral = self.table.get_item(
                Key=referral_key,
                ConsistentRead=True,
            ).get("Item")
            if not referral or referral.get("status") != "registered":
                return False

            referrer_id = referral["referrer_user_id"]
            plan = self.get_plan(referrer_id)
            if not plan:
                raise RuntimeError("Referrer profile is unavailable")

            current_tier = plan["plan"]
            current_index = TIER_ORDER.index(current_tier)
            next_tier = TIER_ORDER[min(current_index + 1, len(TIER_ORDER) - 1)]
            current_count = plan["successful_referrals"]
            current_quota_cycle = plan["quota_cycle"]
            now = self._now()
            now_text = self._format_datetime(now)

            referral_values = {
                ":registered": "registered",
                ":qualified": "qualified",
                ":qualified_at": now_text,
                ":rewarded_tier": next_tier,
            }
            profile_values = {
                ":current_plan": current_tier,
                ":expected_count": current_count,
                ":next_count": current_count + 1,
                ":next_quota_cycle": current_quota_cycle + 1,
                ":updated_at": now_text,
            }
            if current_tier == "gold":
                profile_values.update({
                    ":started_at": now_text,
                    ":expires_at": self._format_datetime(now + TIER_DURATION),
                })
                profile_update = (
                    "SET tier_started_at = :started_at, tier_expires_at = :expires_at, "
                    "updated_at = :updated_at, successful_referrals = :next_count, "
                    "quota_cycle = :next_quota_cycle REMOVE stock_limit_override"
                )
            else:
                profile_values.update({
                    ":next_plan": next_tier,
                    ":started_at": now_text,
                    ":expires_at": self._format_datetime(now + TIER_DURATION),
                })
                profile_update = (
                    "SET #plan = :next_plan, tier_started_at = :started_at, "
                    "tier_expires_at = :expires_at, updated_at = :updated_at, "
                    "successful_referrals = :next_count, quota_cycle = :next_quota_cycle "
                    "REMOVE stock_limit_override"
                )

            try:
                self.dynamodb_client.transact_write_items(TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": referral_key,
                            "UpdateExpression": (
                                "SET #status = :qualified, qualified_at = :qualified_at, "
                                "rewarded_tier = :rewarded_tier"
                            ),
                            "ConditionExpression": "#status = :registered",
                            "ExpressionAttributeNames": {"#status": "status"},
                            "ExpressionAttributeValues": referral_values,
                        }
                    },
                    {
                        "Update": {
                            "TableName": self.table_name,
                            "Key": {
                                "PK": f"USER#{referrer_id}",
                                "SK": "PROFILE",
                            },
                            "UpdateExpression": profile_update,
                            "ConditionExpression": (
                                "#plan = :current_plan AND successful_referrals = :expected_count"
                            ),
                            "ExpressionAttributeNames": {"#plan": "plan"},
                            "ExpressionAttributeValues": profile_values,
                        }
                    },
                ])
                return True
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                    raise
        raise RuntimeError("Referral qualification was busy; please retry")

    def get_plan(self, user_id):
        response = self.table.get_item(
            Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
            ConsistentRead=True,
        )
        profile = response.get("Item")
        if not profile:
            return None

        profile = self._apply_expired_downgrades(profile)
        tier = profile.get("plan", "free")
        tier_index = TIER_ORDER.index(tier)
        next_tier = TIER_ORDER[tier_index + 1] if tier_index < len(TIER_ORDER) - 1 else None
        configured_limit = TIER_LIMITS[tier]
        effective_limit = profile.get("stock_limit_override", configured_limit)
        return {
            "plan": tier,
            "stock_limit": int(effective_limit) if effective_limit is not None else None,
            "stock_limit_override": (
                int(profile["stock_limit_override"])
                if "stock_limit_override" in profile else None
            ),
            "quota_cycle": int(profile.get("quota_cycle", 0)),
            "expires_at": profile.get("tier_expires_at"),
            "next_tier": next_tier,
        }

    def get_usage(self, user_id, plan=None):
        plan = plan or self.get_plan(user_id)
        month = self._now().strftime("%Y-%m")
        quota_cycle = plan.get("quota_cycle", 0)
        usage_key = f"USAGE#{month}" if quota_cycle == 0 else f"USAGE#{month}#CYCLE#{quota_cycle}"
        item = self.table.get_item(
            Key={"PK": f"USER#{user_id}", "SK": usage_key},
            ConsistentRead=True,
        ).get("Item", {})
        used = len(item.get("symbols", set()))
        limit = plan["stock_limit"]
        return {
            "usage_month": month,
            "quota_cycle": quota_cycle,
            "stocks_used": used,
            "stocks_remaining": None if limit is None else max(limit - used, 0),
            "used_symbols": sorted(item.get("symbols", set())),
        }

    def record_stock_usage(self, user_id, symbol):
        """Count each distinct stock once per calendar month and enforce the tier limit."""
        plan = self.get_plan(user_id)
        month = self._now().strftime("%Y-%m")
        quota_cycle = plan.get("quota_cycle", 0)
        usage_key = f"USAGE#{month}" if quota_cycle == 0 else f"USAGE#{month}#CYCLE#{quota_cycle}"
        now = self._format_datetime(self._now())
        key = {"PK": f"USER#{user_id}", "SK": usage_key}
        values = {":symbol": {symbol.upper()}, ":updated_at": now}
        kwargs = {
            "Key": key,
            "UpdateExpression": "SET updated_at = :updated_at ADD symbols :symbol",
            "ExpressionAttributeValues": values,
        }
        if plan["stock_limit"] is not None:
            values[":limit"] = plan["stock_limit"]
            values[":single_symbol"] = symbol.upper()
            kwargs["ConditionExpression"] = (
                "attribute_not_exists(symbols) OR contains(symbols, :single_symbol) "
                "OR size(symbols) < :limit"
            )
        try:
            self.table.update_item(**kwargs)
            allowed = True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            allowed = False
        return {"allowed": allowed, **self.get_usage(user_id, plan)}

    def can_access_stock(self, user_id, symbol):
        plan = self.get_plan(user_id)
        usage = self.get_usage(user_id, plan)
        allowed = (
            plan["stock_limit"] is None
            or symbol.upper() in usage["used_symbols"]
            or usage["stocks_remaining"] > 0
        )
        return {"allowed": allowed, **usage}

    def activate_paid_plan(self, order, payment):
        """Idempotently activate a captured Razorpay order for 30 days."""
        user_id = order["user_id"]
        tier = order["tier"]
        if tier not in TIER_ORDER[1:]:
            raise ValueError("Invalid paid tier")
        order_id = order["PK"].removeprefix("PAYMENT#")
        payment_id = payment["id"]

        for _ in range(4):
            current_order = self.table.get_item(
                Key={"PK": f"PAYMENT#{order_id}", "SK": "ORDER"},
                ConsistentRead=True,
            ).get("Item")
            if not current_order:
                raise ValueError("Payment order not found")
            if current_order.get("status") == "activated":
                if current_order.get("payment_id") != payment_id:
                    raise ValueError("Order was activated by another payment")
                return self.get_plan(user_id)

            profile = self.table.get_item(
                Key={"PK": f"USER#{user_id}", "SK": "PROFILE"},
                ConsistentRead=True,
            ).get("Item")
            if not profile:
                raise ValueError("User profile not found")
            quota_cycle = int(profile.get("quota_cycle", 0))
            now = self._now()
            current_tier = profile.get("plan", "free")
            current_expiry = self._parse_datetime(profile.get("tier_expires_at"))
            renewal_base = (
                current_expiry
                if current_tier == tier and current_expiry and current_expiry > now
                else now
            )
            expiry = renewal_base + TIER_DURATION
            payment_values = {
                ":created": "created",
                ":activated": "activated",
                ":payment_id": payment_id,
                ":captured_at": self._format_datetime(now),
                ":updated": self._format_datetime(now),
            }
            profile_values = {
                ":tier": tier,
                ":started": self._format_datetime(now),
                ":expiry": self._format_datetime(expiry),
                ":updated": self._format_datetime(now),
                ":cycle": quota_cycle,
                ":next_cycle": quota_cycle + 1,
            }
            try:
                self.dynamodb_client.transact_write_items(TransactItems=[
                    {"Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": f"PAYMENT#{order_id}", "SK": "ORDER"},
                        "UpdateExpression": (
                            "SET #status = :activated, payment_id = :payment_id, "
                            "captured_at = :captured_at, updated_at = :updated"
                        ),
                        "ConditionExpression": "#status = :created",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": payment_values,
                    }},
                    {"Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": f"USER#{user_id}", "SK": "PROFILE"},
                        "UpdateExpression": (
                            "SET #plan = :tier, tier_started_at = :started, "
                            "tier_expires_at = :expiry, quota_cycle = :next_cycle, "
                            "updated_at = :updated REMOVE stock_limit_override"
                        ),
                        "ConditionExpression": (
                            "attribute_exists(PK) AND "
                            "(attribute_not_exists(quota_cycle) OR quota_cycle = :cycle)"
                        ),
                        "ExpressionAttributeNames": {"#plan": "plan"},
                        "ExpressionAttributeValues": profile_values,
                    }},
                ])
                return self.get_plan(user_id)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                    raise
        raise RuntimeError("Paid plan activation was busy; please retry")

    def _apply_expired_downgrades(self, profile):
        tier = profile.get("plan", "free")
        expiry = self._parse_datetime(profile.get("tier_expires_at"))
        original_tier = tier
        original_expiry = profile.get("tier_expires_at")
        now = self._now()
        changed = False

        while tier != "free" and expiry and now >= expiry:
            tier = TIER_ORDER[TIER_ORDER.index(tier) - 1]
            expiry = None if tier == "free" else expiry + TIER_DURATION
            changed = True

        if changed:
            profile["plan"] = tier
            profile["quota_cycle"] = int(profile.get("quota_cycle", 0)) + 1
            if expiry:
                profile["tier_expires_at"] = self._format_datetime(expiry)
            else:
                profile.pop("tier_expires_at", None)
            profile["updated_at"] = self._format_datetime(now)

            expression = (
                "SET #plan = :plan, quota_cycle = :quota_cycle, updated_at = :updated_at "
                "REMOVE stock_limit_override"
            )
            values = {
                ":plan": tier,
                ":quota_cycle": profile["quota_cycle"],
                ":updated_at": profile["updated_at"],
            }
            if expiry:
                expression = expression.replace(
                    " REMOVE stock_limit_override",
                    ", tier_expires_at = :expiry REMOVE stock_limit_override",
                )
                values[":expiry"] = profile["tier_expires_at"]
            else:
                expression += ", tier_expires_at"

            values.update({":original_plan": original_tier, ":original_expiry": original_expiry})
            try:
                self.table.update_item(
                    Key={"PK": profile["PK"], "SK": profile["SK"]},
                    UpdateExpression=expression,
                    ConditionExpression=(
                        "#plan = :original_plan AND tier_expires_at = :original_expiry"
                    ),
                    ExpressionAttributeNames={"#plan": "plan"},
                    ExpressionAttributeValues=values,
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                return self.table.get_item(
                    Key={"PK": profile["PK"], "SK": profile["SK"]},
                    ConsistentRead=True,
                ).get("Item", profile)

        return profile
