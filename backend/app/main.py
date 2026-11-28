import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.core.config import (
    SERPAPI_API_KEY,
    SESSION_COOKIE_SECURE,
    SESSION_SECRET,
    TRACKING_INTERVAL_HOURS,
)
from app.db.session import Base, SessionLocal, engine, get_db
from app.models import (
    MarketplaceListing,
    NotificationPreference,
    PriceAlert,
    PriceHistory,
    Product,
    TrackedProduct,
    User,
)
from app.schemas import (
    BrowserCapturedListingRequest,
    ListingDecision,
    ListingUrlRequest,
    LoginRequest,
    ManualPriceRequest,
    NotificationPreferenceRequest,
    RegisterRequest,
    SubmitRequest,
)
from app.services.extractor import MARKETPLACE_DOMAINS, extract_product, identify_marketplace
from app.services.google_shopping import GoogleShoppingError, search_google_shopping_price
from app.services.matcher import match_score
from app.services.notifications import AlertDeliveryError, provider_configured, send_notification

ROOT = Path(__file__).resolve().parents[2]
Base.metadata.create_all(bind=engine)
if "observation_source" not in {column["name"] for column in inspect(engine).get_columns("price_history")}:
    with engine.begin() as connection:
        connection.execute(text(
            "ALTER TABLE price_history ADD COLUMN observation_source "
            "VARCHAR(20) NOT NULL DEFAULT 'automatic'"
        ))
if "price_source" not in {column["name"] for column in inspect(engine).get_columns("marketplace_listings")}:
    with engine.begin() as connection:
        connection.execute(text(
            "ALTER TABLE marketplace_listings ADD COLUMN price_source "
            "VARCHAR(30) NOT NULL DEFAULT 'retailer_page'"
        ))
if "image_url" not in {column["name"] for column in inspect(engine).get_columns("products")}:
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE products ADD COLUMN image_url TEXT"))
logger = logging.getLogger(__name__)
MINIMUM_PRICE_DROP = Decimal("50.00")
OFFICIAL_PAGE_ONLY_MARKETPLACES = frozenset({"Meesho", "Myntra"})
TRACKING_QUERY_PARAMETERS = {"fbclid", "gclid", "ref", "tag", "linkcode", "linkid", "source", "campaign"}
SEARCH_SOURCE_DOMAINS = re.compile(
    r"(?i)(?<![\w])(?:"
    + "|".join(re.escape(domain) for domain in sorted(MARKETPLACE_DOMAINS, key=len, reverse=True))
    + r")(?![\w])"
)
SEARCH_SOURCE_LABELS = re.compile(
    r"(?i)(?:\b(?:at|from|on|via)\s+|[-–—|]\s*|^)(?:"
    + "|".join(
        re.escape(label)
        for label in sorted(set(MARKETPLACE_DOMAINS.values()), key=len, reverse=True)
    )
    + r")\s*$"
)


def product_search_name(name: str) -> str:
    cleaned = SEARCH_SOURCE_DOMAINS.sub(" ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,-–—|")
    cleaned = re.sub(r"\s+\b(?:at|from|on|via)\b\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:buy|shop)\s+", "", cleaned, flags=re.IGNORECASE)
    while True:
        cleaned, count = SEARCH_SOURCE_LABELS.subn("", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,-–—|")
        if not count:
            break
    return cleaned or name


def retailer_fetch_exception(exc: httpx.HTTPError) -> HTTPException:
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        logger.warning("Retailer page returned HTTP %s during product lookup", status_code)
        detail = f"The retailer returned HTTP {status_code}; automated page access may be restricted."
    elif isinstance(exc, httpx.TimeoutException):
        logger.warning("Retailer page request timed out during product lookup")
        detail = "The retailer did not respond before the product lookup timed out."
    elif isinstance(exc, httpx.RequestError):
        logger.warning("Retailer page request failed with %s", type(exc).__name__)
        detail = f"Could not connect to the retailer ({type(exc).__name__})."
    else:
        logger.warning("Retailer page request failed with %s", type(exc).__name__)
        detail = "Could not fetch the retailer page."
    return HTTPException(status_code=502, detail=detail)


def canonical_listing_url(url: str) -> str:
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").casefold()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    port = parsed.port
    default_port = (parsed.scheme.casefold() == "https" and port == 443) or (
        parsed.scheme.casefold() == "http" and port == 80
    )
    netloc = hostname if port is None or default_port else f"{hostname}:{port}"
    query = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING_QUERY_PARAMETERS
    )
    return urlunsplit((
        parsed.scheme.casefold(),
        netloc,
        parsed.path.rstrip("/") or "/",
        urlencode(query),
        "",
    ))


def normalized_product_text(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(re.sub(r"[\W_]+", " ", value.casefold()).split())


def compatible_product_specifications(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return True
    try:
        first_values = json.loads(first)
        second_values = json.loads(second)
    except json.JSONDecodeError:
        return first == second
    if not isinstance(first_values, dict) or not isinstance(second_values, dict):
        return first_values == second_values
    normalized_first = {
        normalized_product_text(str(key)): re.sub(r"\s+", "", normalized_product_text(str(value)))
        for key, value in first_values.items()
    }
    normalized_second = {
        normalized_product_text(str(key)): re.sub(r"\s+", "", normalized_product_text(str(value)))
        for key, value in second_values.items()
    }
    return all(
        normalized_first[key] == normalized_second[key]
        for key in normalized_first.keys() & normalized_second.keys()
    )


def same_product_identity(first: Product, second: Product) -> bool:
    if not normalized_product_text(first.name) or normalized_product_text(first.name) != normalized_product_text(second.name):
        return False
    for attribute in ("brand", "model"):
        first_value = normalized_product_text(getattr(first, attribute))
        second_value = normalized_product_text(getattr(second, attribute))
        if first_value and second_value and first_value != second_value:
            return False
    return compatible_product_specifications(first.specifications, second.specifications)


def product_detail_conflict(first: Product, second: Product) -> str | None:
    for attribute in ("brand", "model"):
        first_value = normalized_product_text(getattr(first, attribute))
        second_value = normalized_product_text(getattr(second, attribute))
        if first_value and second_value and first_value != second_value:
            return attribute
    if not compatible_product_specifications(first.specifications, second.specifications):
        return "specifications"
    return None


def ensure_candidate_marketplace_is_new(tracked: TrackedProduct, marketplace: str) -> None:
    if marketplace == "Unsupported":
        raise HTTPException(422, "This URL is not from a supported marketplace or official brand store.")
    if marketplace in {listing.marketplace for listing in tracked.listings}:
        raise HTTPException(409, f"A {marketplace} listing is already attached to this product.")


def create_candidate_listing(db: Session, tracked: TrackedProduct, extracted: dict) -> dict:
    marketplace = extracted["source_marketplace"]
    ensure_candidate_marketplace_is_new(tracked, marketplace)
    submitted_url = canonical_listing_url(extracted["source_url"])
    if submitted_url in tracked_product_urls(tracked):
        raise HTTPException(409, "This listing is already attached to the tracker.")

    candidate_product = Product(
        name=extracted["name"],
        brand=extracted.get("brand"),
        model=extracted.get("model"),
        category=extracted.get("category"),
        specifications=extracted.get("specifications"),
    )
    detail_conflict = product_detail_conflict(tracked.product, candidate_product)
    if detail_conflict:
        raise HTTPException(
            422,
            f"The candidate's {detail_conflict} conflicts with the tracked product; it was not added.",
        )
    score = match_score(tracked.product.name, extracted["name"])

    if not tracked.product.image_url and extracted.get("image_url"):
        tracked.product.image_url = extracted["image_url"]
    listing = MarketplaceListing(
        tracked_product_id=tracked.id,
        marketplace=marketplace,
        external_product_id=extracted["source_url"],
        title=extracted["name"],
        product_url=extracted["source_url"],
        current_price=extracted["source_price"],
        currency=extracted["currency"],
        price_source=extracted.get("price_source", "retailer_page"),
        availability="available" if extracted["source_price"] is not None else "unknown",
        match_score=score,
        match_status="pending",
        is_source=False,
        next_check_at=datetime.now(timezone.utc)
        + timedelta(hours=tracked.tracking_interval_hours or TRACKING_INTERVAL_HOURS),
    )
    db.add(listing)
    db.flush()
    add_price_observation(
        db,
        listing,
        source=extracted.get("observation_source", "automatic"),
    )
    db.commit()
    return {
        "id": listing.id,
        "title": listing.title,
        "marketplace": listing.marketplace,
        "match_score": score,
        "match_status": listing.match_status,
        "message": extracted.get("message", "Candidate saved for your confirmation."),
    }


def tracked_product_urls(tracked: TrackedProduct) -> set[str]:
    return {
        canonical_listing_url(url)
        for url in (
            tracked.source_url,
            *(listing.product_url for listing in tracked.listings),
        )
    }


def merge_duplicate_tracked_products(db: Session, user_id: int) -> None:
    trackers = (
        db.query(TrackedProduct)
        .filter_by(user_id=user_id)
        .order_by(TrackedProduct.id)
        .all()
    )
    keepers: list[TrackedProduct] = []
    for duplicate in trackers:
        duplicate_urls = tracked_product_urls(duplicate)
        keeper = next(
            (
                candidate
                for candidate in keepers
                if duplicate_urls.intersection(tracked_product_urls(candidate))
                or same_product_identity(candidate.product, duplicate.product)
            ),
            None,
        )
        if keeper is None:
            keepers.append(duplicate)
            continue

        for attribute in ("brand", "model", "category", "specifications", "image_url"):
            if not getattr(keeper.product, attribute):
                setattr(keeper.product, attribute, getattr(duplicate.product, attribute))

        for listing in list(duplicate.listings):
            listing_url = canonical_listing_url(listing.product_url)
            already_attached = any(
                listing.marketplace == attached.marketplace
                and (
                    listing_url == canonical_listing_url(attached.product_url)
                    or listing.external_product_id == attached.external_product_id
                )
                for attached in keeper.listings
            )
            if already_attached:
                db.delete(listing)
            else:
                listing.tracked = keeper
                listing.is_source = False

        duplicate_product_id = duplicate.product_id
        db.delete(duplicate)
        db.flush()
        if not db.query(TrackedProduct.id).filter_by(product_id=duplicate_product_id).first():
            product = db.get(Product, duplicate_product_id)
            if product is not None and product.id != keeper.product_id:
                db.delete(product)
    db.flush()


def price_alert_reason(
    previous_price: Decimal | None,
    current_price: Decimal,
    target_price: Decimal | None,
    *,
    is_lowest_price: bool = False,
) -> str | None:
    dropped = (
        is_lowest_price
        and previous_price is not None
        and previous_price - current_price >= MINIMUM_PRICE_DROP
    )
    target_reached = (
        target_price is not None
        and current_price <= target_price
        and (previous_price is None or previous_price > target_price)
    )
    if dropped and target_reached:
        return "price_drop_and_target_reached"
    if dropped:
        return "price_drop"
    if target_reached:
        return "target_reached"
    return None


def is_lowest_accepted_listing(db: Session, listing: MarketplaceListing) -> bool:
    if (
        listing.match_status != "accepted"
        or listing.currency != "INR"
        or listing.current_price is None
        or listing.availability != "available"
    ):
        return False
    cheaper_listing = (
        db.query(MarketplaceListing.id)
        .filter(
            MarketplaceListing.tracked_product_id == listing.tracked_product_id,
            MarketplaceListing.match_status == "accepted",
            MarketplaceListing.currency == "INR",
            MarketplaceListing.availability == "available",
            MarketplaceListing.current_price.is_not(None),
            MarketplaceListing.current_price < listing.current_price,
        )
        .first()
    )
    return cheaper_listing is None


async def dispatch_price_alert(
    db: Session,
    listing: MarketplaceListing,
    observation_id: int,
    previous_price: Decimal | None,
    current_price: Decimal,
    target_price: Decimal | None,
) -> PriceAlert | None:
    alert_type = price_alert_reason(
        previous_price,
        current_price,
        target_price,
        is_lowest_price=is_lowest_accepted_listing(db, listing),
    )
    if alert_type is None:
        return None

    event_key = hashlib.sha256(
        f"{listing.id}:{observation_id}:{alert_type}".encode()
    ).hexdigest()
    existing = db.query(PriceAlert).filter_by(event_key=event_key).first()
    if existing is not None:
        return existing

    previous = f"{listing.currency} {previous_price:,.2f}" if previous_price is not None else "not recorded"
    current = f"{listing.currency} {current_price:,.2f}"
    message = (
        f"Price update: {listing.title}\n"
        f"Marketplace: {listing.marketplace}\n"
        f"Previous price: {previous}\n"
        f"Current price: {current}\n"
        f"Product: {listing.product_url}"
    )
    if alert_type in ("price_drop", "price_drop_and_target_reached"):
        message += "\nThis is the lowest accepted INR price and is at least ₹50 below this listing's previous price."
    if alert_type in ("target_reached", "price_drop_and_target_reached"):
        message += f"\nTarget price reached: {listing.currency} {target_price:,.2f}"

    alert = PriceAlert(
        listing_id=listing.id,
        event_key=event_key,
        previous_price=previous_price,
        current_price=current_price,
        alert_type=alert_type,
        message=message,
        status="pending",
    )
    db.add(alert)
    db.commit()

    preference = listing.tracked.user.notification_preference
    if preference is None:
        alert.status = "disabled"
        alert.error = "Choose a notification channel in account settings."
    elif not provider_configured(preference.channel):
        alert.status = "disabled"
        alert.error = f"{preference.channel.title()} delivery is not configured on the server."
    else:
        try:
            await send_notification(
                preference.channel,
                preference.contact,
                f"Price update: {listing.title}",
                message,
            )
            alert.status = "sent"
            alert.sent_at = datetime.now(timezone.utc)
            alert.error = None
        except AlertDeliveryError as exc:
            alert.status = "failed"
            alert.error = str(exc)
            logger.warning(
                "%s alert delivery failed for listing %s: %s",
                preference.channel,
                listing.id,
                exc,
            )
    db.commit()
    return alert


async def check_listing(listing_id: int) -> dict:
    db = SessionLocal()
    try:
        listing = db.get(MarketplaceListing, listing_id)
        if listing is None:
            raise ValueError("Listing not found")
        interval = listing.tracked.tracking_interval_hours or TRACKING_INTERVAL_HOURS
        now = datetime.now(timezone.utc)
        try:
            previous_price = listing.current_price
            target_price = listing.tracked.target_price
            price = None
            currency = listing.currency
            price_source = listing.price_source
            extraction_error = None
            extracted = None
            try:
                extracted = await extract_product(listing.product_url)
                if extracted["source_marketplace"] != listing.marketplace:
                    raise ValueError("The listing redirected to a different marketplace.")
                price = extracted["source_price"]
                currency = extracted["currency"]
                if price is not None:
                    price_source = extracted.get("price_source", "retailer_page")
            except (ValueError, httpx.HTTPError) as exc:
                extraction_error = exc

            if (
                price is None
                and SERPAPI_API_KEY
                and listing.marketplace not in OFFICIAL_PAGE_ONLY_MARKETPLACES
            ):
                offer = await search_google_shopping_price(
                    listing.title,
                    listing.marketplace,
                    SERPAPI_API_KEY,
                )
                if offer is not None:
                    price = offer.price
                    currency = "INR"
                    price_source = "google_shopping"
            if price is None:
                if extraction_error is not None:
                    raise extraction_error
                if extracted and extracted.get("price_error"):
                    raise ValueError(extracted["price_error"])
                raise ValueError(
                    "No current price was exposed by the product page or a matching Google Shopping result."
                )

            listing.current_price = price
            listing.currency = currency
            listing.price_source = price_source
            listing.availability = "available"
            listing.last_checked_at = now
            listing.next_check_at = now + timedelta(hours=interval)
            if extracted and not listing.tracked.product.image_url and extracted.get("image_url"):
                listing.tracked.product.image_url = extracted["image_url"]
            latest_observation = (
                db.query(PriceHistory)
                .filter_by(listing_id=listing.id)
                .order_by(PriceHistory.checked_at.desc(), PriceHistory.id.desc())
                .first()
            )
            observation = None
            if (
                latest_observation is None
                or latest_observation.price != price
                or latest_observation.currency != currency
            ):
                observation = PriceHistory(
                    listing_id=listing.id,
                    price=price,
                    currency=currency,
                    availability=listing.availability,
                    observation_source="automatic",
                    checked_at=now,
                )
                db.add(observation)
                db.flush()
            compact_unchanged_price_history(db, listing.id)
            db.commit()
            alert = None
            if observation is not None:
                alert = await dispatch_price_alert(
                    db,
                    listing,
                    observation.id,
                    previous_price,
                    listing.current_price,
                    target_price,
                )
            return {
                "listing_id": listing.id,
                "price": str(listing.current_price),
                "price_source": listing.price_source,
                "checked_at": now.isoformat(),
                "alert_status": alert.status if alert is not None else None,
            }
        except (ValueError, httpx.HTTPError, GoogleShoppingError):
            listing.last_checked_at = now
            listing.next_check_at = now + timedelta(hours=interval)
            listing.availability = "check_failed"
            db.commit()
            raise
    finally:
        db.close()


async def periodic_price_checks():
    while True:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            due_ids = [
                row[0]
                for row in db.query(MarketplaceListing.id)
                .join(TrackedProduct)
                .filter(
                    TrackedProduct.is_active.is_(True),
                    MarketplaceListing.match_status == "accepted",
                    (MarketplaceListing.next_check_at.is_(None)) | (MarketplaceListing.next_check_at <= now),
                )
                .all()
            ]
        finally:
            db.close()
        for listing_id in due_ids:
            try:
                await check_listing(listing_id)
            except (ValueError, httpx.HTTPError, GoogleShoppingError):
                logger.info("Price check could not update listing %s", listing_id, exc_info=True)
        await asyncio.sleep(60)


async def lifespan(_app: FastAPI):
    with SessionLocal() as db:
        user_ids = [row[0] for row in db.query(TrackedProduct.user_id).distinct().all()]
        for user_id in user_ids:
            merge_duplicate_tracked_products(db, user_id)
        db.commit()

    task = asyncio.create_task(periodic_price_checks())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Indian E-commerce Price Tracker", version="1.0", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie="price_tracker_session",
    max_age=12 * 60 * 60,
    same_site="lax",
    https_only=SESSION_COOKIE_SECURE,
)


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> tuple[bool, str | None]:
    if stored_hash.startswith("scrypt$"):
        try:
            _, salt_hex, digest_hex = stored_hash.split("$", 2)
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(digest_hex)
            actual = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
        except (ValueError, TypeError):
            return False, None
        return hmac.compare_digest(actual, expected), None

    legacy_hash = hashlib.sha256(password.encode()).hexdigest()
    matches = hmac.compare_digest(legacy_hash, stored_hash)
    return (matches, password_hash(password) if matches else None)


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.session.get("user_id")
    if not isinstance(user_id, int):
        raise HTTPException(401, "Please log in.")
    user = db.get(User, user_id)
    if user is None:
        request.session.clear()
        raise HTTPException(401, "Please log in.")
    return user


def add_price_observation(db: Session, listing: MarketplaceListing, *, source: str = "automatic"):
    if listing.current_price is None:
        return None
    observation = PriceHistory(
        listing_id=listing.id,
        price=listing.current_price,
        currency=listing.currency,
        availability=listing.availability,
        observation_source=source,
    )
    db.add(observation)
    db.flush()
    return observation


def compact_unchanged_price_history(db: Session, listing_id: int) -> None:
    points = (
        db.query(PriceHistory)
        .filter_by(listing_id=listing_id)
        .order_by(PriceHistory.checked_at, PriceHistory.id)
        .all()
    )
    previous: PriceHistory | None = None
    for point in points:
        if point.price is None:
            continue
        if (
            previous is not None
            and previous.currency == point.currency
            and previous.price == point.price
        ):
            db.delete(point)
        else:
            previous = point


@app.get("/")
def dashboard():
    return FileResponse(ROOT / "frontend" / "index.html")


@app.post("/api/auth/register")
def register(payload: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    email = str(payload.email).lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(409, "Email already registered")
    user = User(email=email, password_hash=password_hash(payload.password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Email already registered") from exc
    db.refresh(user)
    request.session.clear()
    request.session["user_id"] = user.id
    return {"id": user.id, "email": user.email}


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    email = str(payload.email).lower()
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        raise HTTPException(401, "Email or password is incorrect.")
    valid, upgraded_hash = verify_password(payload.password, user.password_hash)
    if not valid:
        raise HTTPException(401, "Email or password is incorrect.")
    if upgraded_hash is not None:
        user.password_hash = upgraded_hash
        db.commit()
    request.session.clear()
    request.session["user_id"] = user.id
    return {"id": user.id, "email": user.email}


@app.post("/api/auth/logout")
def logout(request: Request):
    request.session.clear()
    return {"message": "Logged out."}


@app.get("/api/me")
def current_account(user: User = Depends(get_current_user)):
    preference = user.notification_preference
    return {
        "id": user.id,
        "email": user.email,
        "notification_preference": (
            {"channel": preference.channel, "contact": preference.contact}
            if preference is not None
            else None
        ),
    }


@app.put("/api/me/notification-preference")
def save_notification_preference(
    payload: NotificationPreferenceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    preference = db.query(NotificationPreference).filter_by(user_id=user.id).first()
    if preference is None:
        preference = NotificationPreference(
            user_id=user.id,
            channel=payload.channel,
            contact=payload.contact,
        )
        db.add(preference)
    else:
        preference.channel = payload.channel
        preference.contact = payload.contact
    db.commit()
    return {
        "channel": preference.channel,
        "contact": preference.contact,
        "provider_configured": provider_configured(preference.channel),
    }


@app.post("/api/tracked-products")
async def submit(
    payload: SubmitRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        extracted = await extract_product(str(payload.url))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise retailer_fetch_exception(exc) from exc
    merge_duplicate_tracked_products(db, user.id)
    submitted_url = canonical_listing_url(extracted["source_url"])
    existing_trackers = (
        db.query(TrackedProduct)
        .filter_by(user_id=user.id)
        .order_by(TrackedProduct.id)
        .all()
    )
    duplicate_url_tracker = next(
        (
            tracked
            for tracked in existing_trackers
            if submitted_url in tracked_product_urls(tracked)
        ),
        None,
    )
    if duplicate_url_tracker is not None:
        db.commit()
        return {
            "id": duplicate_url_tracker.id,
            "product": {
                "name": duplicate_url_tracker.product.name,
                "image_url": duplicate_url_tracker.product.image_url,
            },
            "message": "This product URL is already tracked. The duplicate was skipped.",
        }

    matching_tracker = next(
        (
            tracked
            for tracked in existing_trackers
            if same_product_identity(tracked.product, Product(
                name=extracted["name"],
                brand=extracted["brand"],
                model=extracted["model"],
                category=extracted["category"],
                specifications=extracted["specifications"],
            ))
        ),
        None,
    )
    if matching_tracker is not None:
        if not matching_tracker.product.image_url and extracted.get("image_url"):
            matching_tracker.product.image_url = extracted["image_url"]
        if any(
            listing.marketplace == extracted["source_marketplace"]
            for listing in matching_tracker.listings
        ):
            db.commit()
            return {
                "id": matching_tracker.id,
                "product": {
                    "name": matching_tracker.product.name,
                    "image_url": matching_tracker.product.image_url,
                },
                "message": (
                    f"This product is already tracked on {extracted['source_marketplace']}. "
                    "The duplicate item was skipped."
                ),
            }

        listing = MarketplaceListing(
            tracked_product_id=matching_tracker.id,
            marketplace=extracted["source_marketplace"],
            external_product_id=extracted["source_url"],
            title=extracted["name"],
            product_url=extracted["source_url"],
            current_price=extracted["source_price"],
            currency=extracted["currency"],
            price_source=extracted.get("price_source", "retailer_page"),
            availability="available" if extracted["source_price"] is not None else "unknown",
            match_score=match_score(matching_tracker.product.name, extracted["name"]),
            match_status="pending",
            is_source=False,
            next_check_at=datetime.now(timezone.utc)
            + timedelta(hours=matching_tracker.tracking_interval_hours or TRACKING_INTERVAL_HOURS),
        )
        db.add(listing)
        db.flush()
        add_price_observation(db, listing)
        db.commit()
        return {
            "id": matching_tracker.id,
            "product": {
                "name": matching_tracker.product.name,
                "image_url": matching_tracker.product.image_url,
            },
            "message": (
                f"This product is already tracked. The {extracted['source_marketplace']} link "
                "was added to the existing product for your confirmation."
            ),
        }

    source_price = extracted["source_price"]
    source_currency = extracted["currency"]
    price_source = extracted.get("price_source", "retailer_page")
    if (
        source_price is None
        and SERPAPI_API_KEY
        and extracted["source_marketplace"] not in OFFICIAL_PAGE_ONLY_MARKETPLACES
    ):
        try:
            offer = await search_google_shopping_price(
                extracted["name"],
                extracted["source_marketplace"],
                SERPAPI_API_KEY,
            )
        except GoogleShoppingError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if offer is not None:
            source_price = offer.price
            source_currency = "INR"
            price_source = "google_shopping"
    product = Product(
        name=extracted["name"],
        brand=extracted["brand"],
        model=extracted["model"],
        category=extracted["category"],
        specifications=extracted["specifications"],
        image_url=extracted.get("image_url"),
    )
    db.add(product)
    db.flush()
    tracked = TrackedProduct(
        user_id=user.id,
        product_id=product.id,
        source_url=extracted["source_url"],
        target_price=payload.target_price,
        currency="INR",
        tracking_interval_hours=TRACKING_INTERVAL_HOURS,
    )
    db.add(tracked)
    db.flush()
    listing = MarketplaceListing(
        tracked_product_id=tracked.id,
        marketplace=extracted["source_marketplace"],
        external_product_id=str(tracked.id),
        title=product.name,
        product_url=extracted["source_url"],
        current_price=source_price,
        currency=source_currency,
        price_source=price_source,
        availability="available" if source_price is not None else "unknown",
        match_score=100.0,
        match_status="accepted",
        is_source=True,
        next_check_at=datetime.now(timezone.utc) + timedelta(hours=TRACKING_INTERVAL_HOURS),
    )
    db.add(listing)
    db.flush()
    observation = add_price_observation(db, listing)
    db.commit()
    db.refresh(tracked)
    if observation is not None:
        await dispatch_price_alert(
            db,
            listing,
            observation.id,
            None,
            listing.current_price,
            tracked.target_price,
        )
    price_source_label = {
        "google_shopping": "Google Shopping",
        "amazon_browser": "Amazon browser",
    }.get(price_source, "product page")
    initial_price = (
        f" Initial price recorded: {source_currency} {source_price} ({price_source_label})."
        if source_price is not None
        else (
            " No matching current price was exposed by the product page or Google Shopping. "
            "Automatic checks will retry."
            + (f" {extracted['price_error']}" if extracted.get("price_error") else "")
        )
    )
    return {
        "id": tracked.id,
        "product": {
            "name": product.name,
            "brand": product.brand,
            "model": product.model,
            "category": product.category,
            "image_url": product.image_url,
        },
        "source": extracted["source_marketplace"],
        "price_source": price_source if source_price is not None else None,
        "message": "Product added." + initial_price,
    }


@app.get("/api/tracked-products")
def list_tracked(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rows = db.query(TrackedProduct).filter_by(user_id=user.id).all()
    result = []
    for row in rows:
        listings = [
            {
                "id": listing.id,
                "marketplace": listing.marketplace,
                "title": listing.title,
                "product_url": listing.product_url,
                "current_price": listing.current_price,
                "currency": listing.currency,
                "price_source": listing.price_source,
                "availability": listing.availability,
                "match_score": listing.match_score,
                "match_status": listing.match_status,
                "is_source": listing.is_source,
                "last_checked_at": listing.last_checked_at.isoformat() if listing.last_checked_at else None,
            }
            for listing in row.listings
        ]
        result.append({
            "id": row.id,
            "name": row.product.name,
            "brand": row.product.brand,
            "model": row.product.model,
            "category": row.product.category,
            "image_url": row.product.image_url,
            "target_price": row.target_price,
            "is_active": row.is_active,
            "tracking_interval_hours": row.tracking_interval_hours,
            "listings": listings,
        })
    return result


@app.delete("/api/tracked-products/{tracked_id}")
def delete_tracked_product(
    tracked_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = db.get(TrackedProduct, tracked_id)
    if tracked is None or tracked.user_id != user.id:
        raise HTTPException(404, "Tracked product not found")
    product_id = tracked.product_id
    db.delete(tracked)
    db.flush()
    if db.query(TrackedProduct.id).filter_by(product_id=product_id).first() is None:
        product = db.get(Product, product_id)
        if product is not None:
            db.delete(product)
    db.commit()
    return {"message": "Product and all its marketplace links, price history, and alerts were deleted."}


@app.get("/api/tracked-products/{tracked_id}/search-links")
def search_links(
    tracked_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = db.get(TrackedProduct, tracked_id)
    if tracked is None or tracked.user_id != user.id:
        raise HTTPException(404, "Tracked product not found")
    query = quote_plus(product_search_name(tracked.product.name))
    templates = {
        "Flipkart": f"https://www.flipkart.com/search?q={query}",
        "Amazon India": f"https://www.amazon.in/s?k={query}",
        "Myntra": f"https://www.myntra.com/search?q={query}",
        "Meesho": f"https://www.meesho.com/search?q={query}",
        "Croma": f"https://www.croma.com/searchB?q={query}",
        "Google Shopping": f"https://www.google.com/search?tbm=shop&q={query}",
        "Official stores": f"https://www.google.com/search?q={query}+official+store+India",
    }
    return [{"marketplace": name, "search_url": url} for name, url in templates.items()]


@app.post("/api/tracked-products/{tracked_id}/listings")
async def add_candidate_listing(
    tracked_id: int,
    payload: ListingUrlRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = db.get(TrackedProduct, tracked_id)
    if tracked is None or tracked.user_id != user.id:
        raise HTTPException(404, "Tracked product not found")
    ensure_candidate_marketplace_is_new(tracked, identify_marketplace(str(payload.url)))
    try:
        extracted = await extract_product(str(payload.url))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise retailer_fetch_exception(exc) from exc
    return create_candidate_listing(db, tracked, extracted)


@app.post("/api/tracked-products/{tracked_id}/listings/captured")
def add_browser_captured_candidate(
    tracked_id: int,
    payload: BrowserCapturedListingRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tracked = db.get(TrackedProduct, tracked_id)
    if tracked is None or tracked.user_id != user.id:
        raise HTTPException(404, "Tracked product not found")
    marketplace = identify_marketplace(str(payload.url))
    if marketplace not in {"Meesho", "Myntra"}:
        raise HTTPException(422, "Browser capture is supported only for Meesho and Myntra product pages.")
    ensure_candidate_marketplace_is_new(tracked, marketplace)
    extracted = {
        "name": payload.title.strip(),
        "brand": payload.brand,
        "model": payload.model,
        "category": payload.category,
        "specifications": json.dumps(payload.specifications, ensure_ascii=True, sort_keys=True),
        "source_url": str(payload.url),
        "source_marketplace": marketplace,
        "source_price": payload.price,
        "currency": payload.currency,
        "price_source": "browser_capture",
        "observation_source": "browser_capture",
        "image_url": str(payload.image_url) if payload.image_url else None,
        "message": "Browser-captured product saved for your confirmation.",
    }
    return create_candidate_listing(db, tracked, extracted)


@app.post("/api/listings/{listing_id}/decision")
async def decide_listing(
    listing_id: int,
    payload: ListingDecision,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    listing = db.get(MarketplaceListing, listing_id)
    if listing is None or listing.tracked.user_id != user.id:
        raise HTTPException(404, "Listing not found")
    if listing.is_source:
        raise HTTPException(400, "The original source listing cannot be rejected.")
    listing.match_status = "accepted" if payload.accept else "rejected"
    db.commit()
    if payload.accept and listing.current_price is not None:
        observation = (
            db.query(PriceHistory)
            .filter(PriceHistory.listing_id == listing.id, PriceHistory.price.is_not(None))
            .order_by(PriceHistory.checked_at.desc())
            .first()
        )
        if observation is not None:
            await dispatch_price_alert(
                db,
                listing,
                observation.id,
                None,
                listing.current_price,
                listing.tracked.target_price,
            )
    return {"id": listing.id, "match_status": listing.match_status}


@app.post("/api/listings/{listing_id}/refresh")
async def refresh_listing(
    listing_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    listing = db.get(MarketplaceListing, listing_id)
    if listing is None or listing.tracked.user_id != user.id:
        raise HTTPException(404, "Listing not found")
    try:
        return await check_listing(listing_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not refresh this listing. The marketplace may restrict automated access.") from exc
    except GoogleShoppingError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.delete("/api/listings/{listing_id}")
def delete_listing(
    listing_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    listing = db.get(MarketplaceListing, listing_id)
    if listing is None or listing.tracked.user_id != user.id:
        raise HTTPException(404, "Listing not found")
    db.delete(listing)
    db.commit()
    return {"message": "Marketplace link, price history, and alerts were deleted."}


@app.post("/api/listings/{listing_id}/observations")
def record_price_observation(
    listing_id: int,
    payload: ManualPriceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    listing = db.get(MarketplaceListing, listing_id)
    if listing is None or listing.tracked.user_id != user.id:
        raise HTTPException(404, "Listing not found")
    now = datetime.now(timezone.utc)
    listing.current_price = payload.price
    listing.price_source = "manual"
    listing.availability = "available"
    listing.last_checked_at = now
    db.add(PriceHistory(
        listing_id=listing.id,
        price=payload.price,
        currency=listing.currency,
        availability="available",
        observation_source="manual",
        checked_at=now,
    ))
    db.commit()
    return {"listing_id": listing.id, "price": str(payload.price), "checked_at": now.isoformat()}


@app.get("/api/listings/{listing_id}/history")
def listing_history(
    listing_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    listing = db.get(MarketplaceListing, listing_id)
    if listing is None or listing.tracked.user_id != user.id:
        raise HTTPException(404, "Listing not found")
    return [
        {"price": str(point.price) if point.price is not None else None,
         "currency": point.currency, "observation_source": point.observation_source,
         "checked_at": point.checked_at.isoformat()}
        for point in sorted(listing.history, key=lambda point: point.checked_at)
    ]


@app.get("/api/notifications/status")
def notification_status(user: User = Depends(get_current_user)):
    preference = user.notification_preference
    return {
        "channel": preference.channel if preference else None,
        "configured": bool(preference and provider_configured(preference.channel)),
        "message": (
            f"{preference.channel.title()} notifications are configured."
            if preference and provider_configured(preference.channel)
            else "Choose a notification channel and contact in account settings, then configure its provider in backend/.env."
        ),
    }


@app.get("/api/pricing/status")
def pricing_status(_user: User = Depends(get_current_user)):
    return {
        "provider": "Retailer pages with optional Google Shopping fallback",
        "configured": bool(SERPAPI_API_KEY),
        "message": (
            "Retailer pages are checked directly. Google Shopping fallback is available for supported stores except Meesho and Myntra."
            if SERPAPI_API_KEY
            else "Retailer pages are checked directly when accessible. Meesho and Myntra do not use a third-party price fallback."
        ),
    }


@app.get("/api/alerts")
def list_alerts(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    alerts = (
        db.query(PriceAlert)
        .join(MarketplaceListing)
        .join(TrackedProduct)
        .filter(TrackedProduct.user_id == user.id)
        .order_by(PriceAlert.created_at.desc())
        .limit(25)
        .all()
    )
    return [
        {
            "id": alert.id,
            "listing_id": alert.listing_id,
            "title": alert.listing.title,
            "previous_price": str(alert.previous_price) if alert.previous_price is not None else None,
            "current_price": str(alert.current_price),
            "alert_type": alert.alert_type,
            "message": alert.message,
            "status": alert.status,
            "error": alert.error,
            "created_at": alert.created_at.isoformat(),
            "sent_at": alert.sent_at.isoformat() if alert.sent_at else None,
        }
        for alert in alerts
    ]


@app.post("/api/alerts/{alert_id}/retry")
async def retry_alert(
    alert_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    alert = db.get(PriceAlert, alert_id)
    if alert is None or alert.listing.tracked.user_id != user.id:
        raise HTTPException(404, "Alert not found")
    if alert.status == "sent":
        raise HTTPException(409, "This alert was already sent.")
    preference = user.notification_preference
    if preference is None or not provider_configured(preference.channel):
        raise HTTPException(503, "Set up a notification channel and provider before retrying.")
    try:
        await send_notification(
            preference.channel,
            preference.contact,
            f"Price update: {alert.listing.title}",
            alert.message,
        )
    except AlertDeliveryError as exc:
        alert.status = "failed"
        alert.error = str(exc)
        db.commit()
        raise HTTPException(502, str(exc)) from exc
    alert.status = "sent"
    alert.sent_at = datetime.now(timezone.utc)
    alert.error = None
    db.commit()
    return {"id": alert.id, "status": alert.status}


@app.get("/api/marketplaces")
def marketplaces():
    return {
        "supported": ["Flipkart", "Amazon India", "Myntra", "Meesho", "Croma"],
        "discovery": "Search links open marketplace sites; users select and confirm candidate listings.",
        "automated_search": False,
    }
