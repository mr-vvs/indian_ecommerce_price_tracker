import unittest
from decimal import Decimal
from unittest.mock import patch

from app.services.google_shopping import search_google_shopping_price


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.params = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, _url, params):
        self.params = params
        return self.response


class GoogleShoppingTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_matching_marketplace_price_in_inr_region(self):
        client = FakeClient(FakeResponse({
            "shopping_results": [
                {
                    "title": "Example Phone 8GB RAM 256GB",
                    "source": "Amazon.in",
                    "extracted_price": 54999,
                    "product_id": "google-product-1",
                    "product_link": "https://www.google.com/shopping/product/1",
                },
                {
                    "title": "Example Phone 8GB RAM 256GB",
                    "source": "Flipkart",
                    "extracted_price": 53999,
                },
            ],
        }))

        with patch("app.services.google_shopping.httpx.AsyncClient", return_value=client):
            result = await search_google_shopping_price(
                "Example Phone 8GB RAM 256GB",
                "Amazon India",
                "test-api-key",
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.price, Decimal("54999"))
        self.assertEqual(result.marketplace, "Amazon India")
        self.assertEqual(client.params["gl"], "in")
        self.assertEqual(client.params["engine"], "google_shopping")

    async def test_rejects_different_product_or_marketplace(self):
        client = FakeClient(FakeResponse({
            "shopping_results": [
                {
                    "title": "Example Phone Case",
                    "source": "Amazon.in",
                    "extracted_price": 999,
                },
                {
                    "title": "Example Phone 8GB RAM 256GB",
                    "source": "Flipkart",
                    "extracted_price": 54999,
                },
            ],
        }))

        with patch("app.services.google_shopping.httpx.AsyncClient", return_value=client):
            result = await search_google_shopping_price(
                "Example Phone 8GB RAM 256GB",
                "Amazon India",
                "test-api-key",
            )

        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
