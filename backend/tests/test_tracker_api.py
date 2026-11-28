import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main
from app.db.session import Base, get_db
from app.models import MarketplaceListing, PriceAlert, PriceHistory, Product, TrackedProduct, User
from app.services.google_shopping import GoogleShoppingPrice


class TrackerApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.previous_session_factory = main.SessionLocal
        main.SessionLocal = self.session_factory

        def override_db():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        main.app.dependency_overrides[get_db] = override_db
        with self.session_factory() as db:
            user = User(
                email="test@example.com",
                password_hash=main.password_hash("test-password"),
            )
            product = Product(name="Example Laptop i5 16GB", category="Laptop")
            db.add_all([user, product])
            db.flush()
            tracked = TrackedProduct(
                user_id=user.id,
                product_id=product.id,
                source_url="https://www.flipkart.com/item",
                tracking_interval_hours=12,
            )
            db.add(tracked)
            db.flush()
            source = MarketplaceListing(
                tracked_product_id=tracked.id,
                marketplace="Flipkart",
                external_product_id="source",
                title=product.name,
                product_url="https://www.flipkart.com/item",
                current_price=Decimal("50000"),
                currency="INR",
                availability="available",
                match_score=100,
                match_status="accepted",
                is_source=True,
                next_check_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            db.add(source)
            db.commit()
            self.tracked_id = tracked.id
            self.product_id = product.id
            self.user_id = user.id
            self.source_id = source.id
            self.user_email = user.email

    def tearDown(self):
        main.app.dependency_overrides.clear()
        main.SessionLocal = self.previous_session_factory
        self.engine.dispose()

    def login(self, client):
        response = client.post(
            "/api/auth/login",
            json={"email": self.user_email, "password": "test-password"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_api_requires_login_and_saves_channel_preferences(self):
        with TestClient(main.app) as client:
            self.assertEqual(client.get("/api/tracked-products").status_code, 401)
            self.assertEqual(client.get("/api/pricing/status").status_code, 401)
            self.login(client)
            preference = client.put(
                "/api/me/notification-preference",
                json={"channel": "whatsapp", "contact": "+919876543210"},
            )
            self.assertEqual(preference.status_code, 200, preference.text)
            self.assertEqual(preference.json()["channel"], "whatsapp")
            self.assertEqual(client.get("/api/me").json()["notification_preference"]["contact"], "+919876543210")
            invalid_whatsapp = client.put(
                "/api/me/notification-preference",
                json={"channel": "whatsapp", "contact": "not-a-phone-number"},
            )
            self.assertEqual(invalid_whatsapp.status_code, 422)
            pricing = client.get("/api/pricing/status")
            self.assertEqual(pricing.status_code, 200)
            self.assertIn("configured", pricing.json())

        with TestClient(main.app) as other_client:
            registration = other_client.post(
                "/api/auth/register",
                json={"email": "other@example.com", "password": "Strong#Password1"},
            )
            self.assertEqual(registration.status_code, 200, registration.text)
            self.assertEqual(other_client.get("/api/tracked-products").json(), [])
            self.assertEqual(other_client.delete(f"/api/listings/{self.source_id}").status_code, 404)
            self.assertEqual(
                other_client.delete(f"/api/tracked-products/{self.tracked_id}").status_code,
                404,
            )

    def test_registration_requires_a_strong_password(self):
        weak_passwords = (
            "lowercase123!",
            "UPPERCASE123!",
            "NoNumber!!",
            "NoSymbol123",
        )
        with TestClient(main.app) as client:
            for index, password in enumerate(weak_passwords):
                response = client.post(
                    "/api/auth/register",
                    json={"email": f"weak{index}@example.com", "password": password},
                )
                self.assertEqual(response.status_code, 422, response.text)
            accepted = client.post(
                "/api/auth/register",
                json={"email": "strong@example.com", "password": "Strong#Password1"},
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)

    def add_history_and_alert(self):
        with self.session_factory() as db:
            db.add(
                PriceHistory(
                    listing_id=self.source_id,
                    price=Decimal("50000"),
                    currency="INR",
                    availability="available",
                    observation_source="automatic",
                )
            )
            db.add(
                PriceAlert(
                    listing_id=self.source_id,
                    event_key="delete-test-alert",
                    previous_price=Decimal("51000"),
                    current_price=Decimal("50000"),
                    alert_type="price_drop",
                    message="Price dropped.",
                )
            )
            db.commit()

    def test_delete_listing_cascades_history_and_alerts(self):
        self.add_history_and_alert()
        with TestClient(main.app) as client:
            self.login(client)
            response = client.delete(f"/api/listings/{self.source_id}")
            self.assertEqual(response.status_code, 200, response.text)
            trackers = client.get("/api/tracked-products").json()
            self.assertEqual(trackers[0]["listings"], [])
            self.assertEqual(client.get("/api/alerts").json(), [])

        with self.session_factory() as db:
            self.assertEqual(db.query(MarketplaceListing).filter_by(id=self.source_id).count(), 0)
            self.assertEqual(db.query(PriceHistory).filter_by(listing_id=self.source_id).count(), 0)
            self.assertEqual(db.query(PriceAlert).filter_by(listing_id=self.source_id).count(), 0)
            self.assertEqual(db.query(TrackedProduct).filter_by(id=self.tracked_id).count(), 1)

    def test_delete_tracked_product_cascades_all_marketplace_data(self):
        self.add_history_and_alert()
        with TestClient(main.app) as client:
            self.login(client)
            response = client.delete(f"/api/tracked-products/{self.tracked_id}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.get("/api/tracked-products").json(), [])
            self.assertEqual(client.get("/api/alerts").json(), [])

        with self.session_factory() as db:
            self.assertEqual(db.query(TrackedProduct).filter_by(id=self.tracked_id).count(), 0)
            self.assertEqual(db.query(MarketplaceListing).filter_by(id=self.source_id).count(), 0)
            self.assertEqual(db.query(PriceHistory).filter_by(listing_id=self.source_id).count(), 0)
            self.assertEqual(db.query(PriceAlert).filter_by(listing_id=self.source_id).count(), 0)
            self.assertEqual(db.query(Product).count(), 0)

    def test_price_alert_thresholds(self):
        self.assertEqual(
            main.price_alert_reason(
                Decimal("50000"),
                Decimal("49950"),
                None,
                is_lowest_price=True,
            ),
            "price_drop",
        )
        self.assertIsNone(
            main.price_alert_reason(
                Decimal("50000"),
                Decimal("49951"),
                None,
                is_lowest_price=True,
            ),
        )
        self.assertIsNone(
            main.price_alert_reason(
                Decimal("50000"),
                Decimal("49000"),
                None,
                is_lowest_price=False,
            ),
        )
        self.assertEqual(
            main.price_alert_reason(None, Decimal("49000"), Decimal("50000")),
            "target_reached",
        )
        self.assertIsNone(
            main.price_alert_reason(Decimal("49000"), Decimal("50000"), None),
        )

    def test_unchanged_automatic_prices_are_not_duplicated(self):
        with self.session_factory() as db:
            db.add(
                PriceHistory(
                    listing_id=self.source_id,
                    price=Decimal("50000"),
                    currency="INR",
                    availability="available",
                    observation_source="automatic",
                    checked_at=datetime.now(timezone.utc) - timedelta(days=1),
                )
            )
            db.add(
                PriceHistory(
                    listing_id=self.source_id,
                    price=Decimal("50000"),
                    currency="INR",
                    availability="available",
                    observation_source="automatic",
                    checked_at=datetime.now(timezone.utc) - timedelta(hours=12),
                )
            )
            db.commit()

        prices = [Decimal("50000"), Decimal("49999"), Decimal("49999")]

        async def fake_extract(url):
            return {
                "name": "Example Laptop i5 16GB",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Flipkart",
                "source_price": prices.pop(0),
                "currency": "INR",
            }

        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "SERPAPI_API_KEY", None),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                for _ in range(3):
                    response = client.post(f"/api/listings/{self.source_id}/refresh")
                    self.assertEqual(response.status_code, 200, response.text)
                history = client.get(f"/api/listings/{self.source_id}/history").json()
                self.assertEqual(client.get("/api/alerts").json(), [])

        self.assertEqual([point["price"] for point in history], ["50000.00", "49999.00"])

    def test_price_drop_alert_requires_listing_to_be_cheapest(self):
        with self.session_factory() as db:
            db.add(
                MarketplaceListing(
                    tracked_product_id=self.tracked_id,
                    marketplace="Amazon India",
                    external_product_id="cheaper",
                    title="Example Laptop i5 16GB",
                    product_url="https://www.amazon.in/dp/cheaper",
                    current_price=Decimal("49000"),
                    currency="INR",
                    availability="available",
                    match_score=100,
                    match_status="accepted",
                    is_source=False,
                    next_check_at=datetime.now(timezone.utc) + timedelta(days=1),
                )
            )
            db.commit()

        prices = [Decimal("49900"), Decimal("49800")]

        async def fake_extract(url):
            return {
                "name": "Example Laptop i5 16GB",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Flipkart",
                "source_price": prices.pop(0),
                "currency": "INR",
            }

        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "SERPAPI_API_KEY", None),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                first = client.post(f"/api/listings/{self.source_id}/refresh")
                self.assertEqual(first.status_code, 200, first.text)
                self.assertIsNone(first.json()["alert_status"])
                with self.session_factory() as db:
                    cheaper = db.query(MarketplaceListing).filter_by(external_product_id="cheaper").one()
                    cheaper.current_price = Decimal("51000")
                    db.commit()
                second = client.post(f"/api/listings/{self.source_id}/refresh")
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(second.json()["alert_status"], "disabled")
                alerts = client.get("/api/alerts").json()

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["previous_price"], "49900.00")
        self.assertEqual(alerts[0]["current_price"], "49800.00")
        self.assertIn("at least ₹50 below", alerts[0]["message"])

    def test_submit_records_an_available_initial_price(self):
        async def fake_extract(url):
            return {
                "name": "Example Laptop i5 16GB",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Flipkart",
                "source_price": Decimal("47000"),
                "currency": "INR",
                "image_url": "https://images.example.com/product.jpg",
            }

        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "provider_configured", return_value=False),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    "/api/tracked-products",
                    json={
                        "url": "https://www.flipkart.com/new-item",
                        "target_price": "50000",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("Initial price recorded: INR 47000", response.json()["message"])
                self.assertEqual(
                    response.json()["product"]["image_url"],
                    "https://images.example.com/product.jpg",
                )
                tracked_id = response.json()["id"]
                rows = client.get("/api/tracked-products").json()
                row = next(item for item in rows if item["id"] == tracked_id)
                self.assertEqual(row["image_url"], "https://images.example.com/product.jpg")
                listing = row["listings"][0]
                history = client.get(f"/api/listings/{listing['id']}/history").json()
                self.assertEqual(history[0]["price"], "47000.00")
                self.assertEqual(history[0]["observation_source"], "automatic")
                alert = client.get("/api/alerts").json()[0]
                self.assertEqual(alert["alert_type"], "target_reached")
                self.assertIsNone(alert["previous_price"])
                self.assertEqual(alert["current_price"], "47000.00")

    def test_price_history_and_candidate_confirmation(self):
        async def fake_extract(url):
            if "amazon.in" in url:
                marketplace = "Amazon India"
                name = "Example Laptop i5 16GB"
            elif "myntra.com" in url:
                marketplace = "Myntra"
                name = "Roadster Casual Shirt for Men"
            elif "meesho.com" in url:
                marketplace = "Meesho"
                name = "Floral Kurta Set for Women"
            else:
                marketplace = "Flipkart"
                name = "Example Laptop i5 16GB"
            return {
                "name": name,
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": marketplace,
                "source_price": Decimal("47000"),
                "currency": "INR",
            }

        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "provider_configured", return_value=False),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                links = client.get(f"/api/tracked-products/{self.tracked_id}/search-links")
                self.assertEqual(len(links.json()), 7)
                self.assertEqual(
                    {link["marketplace"] for link in links.json()} - {"Google Shopping", "Official stores"},
                    {"Flipkart", "Amazon India", "Myntra", "Meesho", "Croma"},
                )

                observation = client.post(
                    f"/api/listings/{self.source_id}/observations",
                    json={"price": "48000"},
                )
                self.assertEqual(observation.status_code, 200)

                refresh = client.post(f"/api/listings/{self.source_id}/refresh")
                self.assertEqual(refresh.status_code, 200)
                self.assertEqual(refresh.json()["alert_status"], "disabled")

                candidate = client.post(
                    f"/api/tracked-products/{self.tracked_id}/listings",
                    json={"url": "https://www.amazon.in/dp/B0001"},
                )
                self.assertEqual(candidate.status_code, 200, candidate.text)
                candidate_id = candidate.json()["id"]
                decision = client.post(
                    f"/api/listings/{candidate_id}/decision",
                    json={"accept": True},
                )
                self.assertEqual(decision.json()["match_status"], "accepted")
                for marketplace, url in (
                    ("Myntra", "https://www.myntra.com/example/product"),
                    ("Meesho", "https://www.meesho.com/example/p/123"),
                ):
                    candidate = client.post(
                        f"/api/tracked-products/{self.tracked_id}/listings",
                        json={"url": url},
                    )
                    self.assertEqual(candidate.status_code, 200, candidate.text)
                    self.assertEqual(candidate.json()["match_status"], "pending")

                with self.session_factory() as db:
                    self.assertEqual(
                        db.query(MarketplaceListing)
                        .filter(
                            MarketplaceListing.tracked_product_id == self.tracked_id,
                            MarketplaceListing.marketplace.in_(("Myntra", "Meesho")),
                        )
                        .count(),
                        2,
                    )

                history = client.get(f"/api/listings/{self.source_id}/history").json()
                self.assertEqual(
                    [Decimal(point["price"]) for point in history],
                    [Decimal("48000"), Decimal("47000")],
                )
                self.assertEqual(
                    [point["observation_source"] for point in history],
                    ["manual", "automatic"],
                )
                alerts = client.get("/api/alerts").json()
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0]["previous_price"], "48000.00")
                self.assertEqual(alerts[0]["current_price"], "47000.00")
                self.assertIn("Previous price: INR 48,000.00", alerts[0]["message"])
                self.assertIn("Current price: INR 47,000.00", alerts[0]["message"])
                self.assertEqual(
                    client.post(f"/api/alerts/{alerts[0]['id']}/retry").status_code,
                    503,
                )

    def test_candidate_rejects_conflicting_brand_model_or_specifications(self):
        with self.session_factory() as db:
            product = db.get(Product, self.product_id)
            product.brand = "Example"
            product.model = "L-100"
            product.specifications = '{"RAM":"16 GB","Storage":"512 GB"}'
            db.commit()

        candidates = {
            "brand": {"brand": "Different Brand"},
            "model": {"model": "L-200"},
            "specifications": {"specifications": '{"RAM":"8 GB","Storage":"512 GB"}'},
        }

        async def fake_extract(url):
            name = url.rsplit("/", 1)[-1]
            return {
                "name": "Example Laptop i5 16GB",
                "brand": "Example",
                "model": "L-100",
                "category": "Laptop",
                "specifications": '{"RAM":"16 GB","Storage":"512 GB"}',
                "source_url": url,
                "source_marketplace": "Amazon India",
                "source_price": Decimal("47000"),
                "currency": "INR",
                **candidates[name],
            }

        with patch.object(main, "extract_product", new=fake_extract):
            with TestClient(main.app) as client:
                self.login(client)
                for detail, url_suffix in (
                    ("brand", "brand"),
                    ("model", "model"),
                    ("specifications", "specifications"),
                ):
                    response = client.post(
                        f"/api/tracked-products/{self.tracked_id}/listings",
                        json={"url": f"https://www.amazon.in/dp/{url_suffix}"},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn(detail, response.json()["detail"])

        with self.session_factory() as db:
            self.assertEqual(
                db.query(MarketplaceListing)
                .filter_by(tracked_product_id=self.tracked_id, marketplace="Amazon India")
                .count(),
                0,
            )

    def test_browser_capture_adds_visible_page_data_and_records_its_source(self):
        with TestClient(main.app) as client:
            self.login(client)
            response = client.post(
                f"/api/tracked-products/{self.tracked_id}/listings/captured",
                json={
                    "url": "https://www.meesho.com/example-tshirt/p/123",
                    "title": "Example Laptop i5 16GB",
                    "price": "47000",
                    "currency": "INR",
                    "brand": "Example",
                    "model": "L-100",
                    "category": "Laptop",
                    "specifications": {"RAM": "16 GB"},
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["marketplace"], "Meesho")
            self.assertEqual(response.json()["match_status"], "pending")

        with self.session_factory() as db:
            listing = db.query(MarketplaceListing).filter_by(
                tracked_product_id=self.tracked_id,
                marketplace="Meesho",
            ).one()
            self.assertEqual(listing.current_price, Decimal("47000"))
            self.assertEqual(listing.price_source, "browser_capture")
            observation = db.query(PriceHistory).filter_by(listing_id=listing.id).one()
            self.assertEqual(observation.observation_source, "browser_capture")

    def test_browser_capture_allows_low_title_similarity_for_confirmation(self):
        with TestClient(main.app) as client:
            self.login(client)
            response = client.post(
                f"/api/tracked-products/{self.tracked_id}/listings/captured",
                json={
                    "url": "https://www.myntra.com/floral-kurta/12345/buy",
                    "title": "Floral Kurta Set for Women",
                    "price": "1299",
                    "currency": "INR",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["match_status"], "pending")
            self.assertLess(response.json()["match_score"], 70)

        with self.session_factory() as db:
            listing = db.query(MarketplaceListing).filter_by(
                tracked_product_id=self.tracked_id,
                marketplace="Myntra",
            ).one()
            self.assertEqual(listing.match_status, "pending")

    def test_search_links_remove_the_source_store_from_product_name(self):
        with self.session_factory() as db:
            product = db.get(Product, self.product_id)
            product.name = "Buy Example Phone 16GB at Amazon.in"
            db.commit()

        with TestClient(main.app) as client:
            self.login(client)
            links = client.get(f"/api/tracked-products/{self.tracked_id}/search-links")
            self.assertEqual(links.status_code, 200, links.text)
            searches = {item["marketplace"]: item["search_url"] for item in links.json()}
            for marketplace in ("Google Shopping", "Official stores"):
                self.assertIn("q=Example+Phone+16GB", searches[marketplace])
                self.assertNotIn("Amazon.in", searches[marketplace])

    def test_candidate_fetch_error_reports_store_http_status(self):
        async def blocked_store(url):
            request = httpx.Request("GET", url)
            response = httpx.Response(403, request=request)
            raise httpx.HTTPStatusError("Forbidden", request=request, response=response)

        with patch.object(main, "extract_product", new=blocked_store):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    f"/api/tracked-products/{self.tracked_id}/listings",
                    json={"url": "https://www.meesho.com/example/p/123"},
                )
                self.assertEqual(response.status_code, 502)
                self.assertIn("HTTP 403", response.json()["detail"])
                self.assertIn("automated page access may be restricted", response.json()["detail"])

    def test_candidate_rejects_another_listing_from_an_attached_marketplace(self):
        with self.session_factory() as db:
            db.add(
                MarketplaceListing(
                    tracked_product_id=self.tracked_id,
                    marketplace="Amazon India",
                    external_product_id="amazon-existing",
                    title="Example Laptop i5 16GB",
                    product_url="https://www.amazon.in/dp/existing",
                    current_price=Decimal("48000"),
                    currency="INR",
                    availability="available",
                    match_score=100,
                    match_status="accepted",
                    is_source=False,
                    next_check_at=datetime.now(timezone.utc) + timedelta(days=1),
                )
            )
            db.commit()

        redirected_extract = AsyncMock(
            return_value={
                "name": "Example Laptop i5 16GB",
                "source_url": "https://www.amazon.in/dp/redirected",
                "source_marketplace": "Amazon India",
                "source_price": Decimal("47000"),
                "currency": "INR",
            }
        )
        with patch.object(main, "extract_product", new=redirected_extract):
            with TestClient(main.app) as client:
                self.login(client)
                duplicate_store = client.post(
                    f"/api/tracked-products/{self.tracked_id}/listings",
                    json={"url": "https://www.amazon.in/dp/different"},
                )
                self.assertEqual(duplicate_store.status_code, 409)
                self.assertIn("Amazon India listing is already attached", duplicate_store.json()["detail"])
                redirected_store = client.post(
                    f"/api/tracked-products/{self.tracked_id}/listings",
                    json={"url": "https://www.myntra.com/example/product"},
                )
                self.assertEqual(redirected_store.status_code, 409)
                self.assertIn("Amazon India listing is already attached", redirected_store.json()["detail"])

        redirected_extract.assert_awaited_once()
        with self.session_factory() as db:
            self.assertEqual(
                db.query(MarketplaceListing)
                .filter_by(tracked_product_id=self.tracked_id, marketplace="Amazon India")
                .count(),
                1,
            )

    def test_submit_merges_duplicate_product_groups_and_skips_duplicate_platform(self):
        with self.session_factory() as db:
            duplicate_product = Product(
                name="Example Laptop i5 16GB",
                category="Laptop",
                image_url="https://images.example.com/duplicate.jpg",
            )
            db.add(duplicate_product)
            db.flush()
            duplicate_tracked = TrackedProduct(
                user_id=self.user_id,
                product_id=duplicate_product.id,
                source_url="https://www.amazon.in/dp/duplicate",
                tracking_interval_hours=12,
            )
            db.add(duplicate_tracked)
            db.flush()
            duplicate_listing = MarketplaceListing(
                tracked_product_id=duplicate_tracked.id,
                marketplace="Amazon India",
                external_product_id="duplicate-amazon",
                title=duplicate_product.name,
                product_url=duplicate_tracked.source_url,
                current_price=Decimal("46000"),
                currency="INR",
                availability="available",
                match_score=100,
                match_status="accepted",
                is_source=True,
            )
            db.add(duplicate_listing)
            db.flush()
            db.add(PriceHistory(
                listing_id=duplicate_listing.id,
                price=Decimal("46000"),
                currency="INR",
                availability="available",
                observation_source="automatic",
            ))
            db.commit()

        async def fake_extract(url):
            return {
                "name": "Example Laptop i5 16GB",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Amazon India",
                "source_price": Decimal("45500"),
                "currency": "INR",
                "image_url": "https://images.example.com/new.jpg",
            }

        with patch.object(main, "extract_product", new=fake_extract):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    "/api/tracked-products",
                    json={"url": "https://www.amazon.in/dp/another"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["id"], self.tracked_id)
                self.assertIn("duplicate item was skipped", response.json()["message"])

        with self.session_factory() as db:
            self.assertEqual(db.query(Product).count(), 1)
            self.assertEqual(db.query(TrackedProduct).filter_by(user_id=self.user_id).count(), 1)
            self.assertEqual(db.query(MarketplaceListing).filter_by(tracked_product_id=self.tracked_id).count(), 2)
            moved = db.query(MarketplaceListing).filter_by(external_product_id="duplicate-amazon").one()
            self.assertEqual(moved.tracked_product_id, self.tracked_id)
            self.assertEqual(db.query(PriceHistory).filter_by(listing_id=moved.id).count(), 1)
            self.assertEqual(
                db.get(Product, self.product_id).image_url,
                "https://images.example.com/duplicate.jpg",
            )

    def test_submit_duplicate_url_does_not_create_another_product(self):
        async def fake_extract(url):
            return {
                "name": "Different title from the same URL",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": "https://flipkart.com/item/?utm_source=app#details",
                "source_marketplace": "Flipkart",
                "source_price": Decimal("47000"),
                "currency": "INR",
            }

        with patch.object(main, "extract_product", new=fake_extract):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    "/api/tracked-products",
                    json={"url": "https://www.flipkart.com/item"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["id"], self.tracked_id)
                self.assertIn("already tracked", response.json()["message"])

        with self.session_factory() as db:
            self.assertEqual(db.query(Product).count(), 1)
            self.assertEqual(db.query(TrackedProduct).filter_by(user_id=self.user_id).count(), 1)

    def test_submit_groups_a_matching_product_from_another_marketplace(self):
        async def fake_extract(url):
            return {
                "name": "Example Laptop i5 16GB",
                "brand": None,
                "model": None,
                "category": "Laptop",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Amazon India",
                "source_price": Decimal("47000"),
                "currency": "INR",
                "image_url": "https://images.example.com/candidate.jpg",
            }

        with patch.object(main, "extract_product", new=fake_extract):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    "/api/tracked-products",
                    json={"url": "https://www.amazon.in/dp/example"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["id"], self.tracked_id)
                self.assertIn("added to the existing product", response.json()["message"])

        with self.session_factory() as db:
            self.assertEqual(db.query(Product).count(), 1)
            self.assertEqual(db.query(TrackedProduct).filter_by(user_id=self.user_id).count(), 1)
            self.assertEqual(db.query(MarketplaceListing).filter_by(tracked_product_id=self.tracked_id).count(), 2)
            candidate = db.query(MarketplaceListing).filter_by(marketplace="Amazon India").one()
            self.assertEqual(candidate.match_status, "pending")
            self.assertFalse(candidate.is_source)
            self.assertEqual(db.get(Product, self.product_id).image_url, "https://images.example.com/candidate.jpg")

    def test_google_shopping_supplies_initial_and_scheduled_prices(self):
        async def fake_extract(url):
            return {
                "name": "Example Phone 8GB RAM 256GB",
                "brand": "Example",
                "model": "X-1",
                "category": "Phone",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": "Amazon India",
                "source_price": None,
                "currency": "INR",
            }

        offers = [
            GoogleShoppingPrice(
                title="Example Phone 8GB RAM 256GB",
                marketplace="Amazon India",
                price=Decimal("54999"),
                product_link="https://www.google.com/shopping/product/1",
                product_id="google-product-1",
                match_score=100,
            ),
            GoogleShoppingPrice(
                title="Example Phone 8GB RAM 256GB",
                marketplace="Amazon India",
                price=Decimal("52999"),
                product_link="https://www.google.com/shopping/product/1",
                product_id="google-product-1",
                match_score=100,
            ),
        ]

        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "SERPAPI_API_KEY", "test-api-key"),
            patch.object(main, "search_google_shopping_price", new=AsyncMock(side_effect=offers)),
            patch.object(main, "provider_configured", return_value=False),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                response = client.post(
                    "/api/tracked-products",
                    json={"url": "https://www.amazon.in/dp/B0001"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("INR 54999 (Google Shopping)", response.json()["message"])
                listing = client.get("/api/tracked-products").json()[-1]["listings"][0]
                self.assertEqual(listing["price_source"], "google_shopping")

                refresh = client.post(f"/api/listings/{listing['id']}/refresh")
                self.assertEqual(refresh.status_code, 200, refresh.text)
                self.assertEqual(refresh.json()["price"], "52999")
                self.assertEqual(refresh.json()["price_source"], "google_shopping")

                history = client.get(f"/api/listings/{listing['id']}/history").json()
                self.assertEqual(
                    [point["price"] for point in history],
                    ["54999.00", "52999.00"],
                )
                alerts = client.get("/api/alerts").json()
                self.assertEqual(alerts[0]["previous_price"], "54999.00")
                self.assertEqual(alerts[0]["current_price"], "52999.00")

    def test_meesho_and_myntra_refreshes_do_not_use_google_shopping(self):
        listing_ids = []
        with self.session_factory() as db:
            for marketplace in ("Meesho", "Myntra"):
                listing = MarketplaceListing(
                    tracked_product_id=self.tracked_id,
                    marketplace=marketplace,
                    external_product_id=f"{marketplace}-official-only",
                    title="Example Laptop i5 16GB",
                    product_url=f"https://www.{marketplace.lower()}.com/product",
                    current_price=Decimal("47000"),
                    currency="INR",
                    availability="available",
                    match_score=100,
                    match_status="accepted",
                    is_source=False,
                )
                db.add(listing)
                db.flush()
                listing_ids.append(listing.id)
            db.commit()

        async def blocked_retailer_page(url):
            request = httpx.Request("GET", url)
            response = httpx.Response(403, request=request)
            raise httpx.HTTPStatusError("Forbidden", request=request, response=response)

        shopping_fallback = AsyncMock()
        with (
            patch.object(main, "extract_product", new=blocked_retailer_page),
            patch.object(main, "SERPAPI_API_KEY", "test-api-key"),
            patch.object(main, "search_google_shopping_price", new=shopping_fallback),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                for listing_id in listing_ids:
                    response = client.post(f"/api/listings/{listing_id}/refresh")
                    self.assertEqual(response.status_code, 502, response.text)

        shopping_fallback.assert_not_awaited()

    def test_initial_meesho_and_myntra_prices_do_not_use_google_shopping(self):
        async def fake_extract(url):
            marketplace = "Meesho" if "meesho.com" in url else "Myntra"
            return {
                "name": f"{marketplace} sample t-shirt",
                "brand": None,
                "model": None,
                "category": "Clothing",
                "specifications": "{}",
                "source_url": url,
                "source_marketplace": marketplace,
                "source_price": None,
                "currency": "INR",
            }

        shopping_fallback = AsyncMock()
        with (
            patch.object(main, "extract_product", new=fake_extract),
            patch.object(main, "SERPAPI_API_KEY", "test-api-key"),
            patch.object(main, "search_google_shopping_price", new=shopping_fallback),
        ):
            with TestClient(main.app) as client:
                self.login(client)
                for url in (
                    "https://www.meesho.com/example-shirt/p/123",
                    "https://www.myntra.com/example-shirt/12345/buy",
                ):
                    response = client.post("/api/tracked-products", json={"url": url})
                    self.assertEqual(response.status_code, 200, response.text)

        shopping_fallback.assert_not_awaited()
        with self.session_factory() as db:
            for marketplace in ("Meesho", "Myntra"):
                listing = db.query(MarketplaceListing).filter_by(marketplace=marketplace).one()
                self.assertIsNone(listing.current_price)


if __name__ == "__main__":
    unittest.main()
