import asyncio
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from bs4 import BeautifulSoup

import app.services.extractor as extractor
from app.services.amazon_browser import AmazonRenderedProduct
from app.services.extractor import _product_attributes, _product_image, _product_metadata, identify_marketplace


class FakeHttpResponse:
    status_code = 200
    url = "https://www.amazon.in/dp/example"
    text = '<meta property="og:title" content="Example Phone 8GB 256GB">'

    def raise_for_status(self):
        return None


class FakeHttpClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, _url):
        return FakeHttpResponse()


class ExtractorMetadataTests(unittest.TestCase):
    def test_amazon_short_domain_is_supported(self):
        self.assertEqual(identify_marketplace("https://amzn.in/d/0gZsUAhi"), "Amazon India")
        self.assertEqual(identify_marketplace("https://www.apple.com/in/shop/example"), "Apple India")
        self.assertEqual(identify_marketplace("https://www.myntra.com/example/product"), "Myntra")
        self.assertEqual(identify_marketplace("https://www.meesho.com/example/p/123"), "Meesho")

    def test_extracts_product_title_and_price_from_json_ld(self):
        html = """
        <html><head><title>Marketplace</title></head><body>
          <script type="application/ld+json">
            {"@type":"Product","name":"Example Laptop",
             "offers":{"@type":"Offer","price":"54999.00","priceCurrency":"INR"}}
          </script>
        </body></html>
        """
        title, price, currency = _product_metadata(BeautifulSoup(html, "html.parser"))
        self.assertEqual(title, "Example Laptop")
        self.assertEqual(str(price), "54999.00")
        self.assertEqual(currency, "INR")

    def test_does_not_invent_price_when_metadata_is_missing(self):
        title, price, currency = _product_metadata(BeautifulSoup("<title>Example</title>", "html.parser"))
        self.assertEqual(title, "Example")
        self.assertIsNone(price)
        self.assertEqual(currency, "INR")

    def test_uses_product_heading_and_open_graph_price_when_store_title_is_generic(self):
        html = """
        <html><head>
          <meta property="og:title" content="Myntra">
          <meta property="og:price:amount" content="799.00">
          <meta property="og:price:currency" content="INR">
        </head><body><h1>Roadster Casual Shirt for Men</h1></body></html>
        """
        title, price, currency = _product_metadata(BeautifulSoup(html, "html.parser"))
        self.assertEqual(title, "Roadster Casual Shirt for Men")
        self.assertEqual(price, Decimal("799.00"))
        self.assertEqual(currency, "INR")

    def test_extracts_product_image_from_metadata_and_resolves_relative_urls(self):
        html = """
        <script type="application/ld+json">
          {"@type":"Product","name":"Example Phone","image":{"url":"/images/phone.jpg"}}
        </script>
        """
        image_url = _product_image(
            BeautifulSoup(html, "html.parser"),
            "https://shop.example.in/products/phone",
        )
        self.assertEqual(image_url, "https://shop.example.in/images/phone.jpg")

    def test_extracts_product_image_from_amazon_main_image(self):
        html = """
        <img id="landingImage" data-old-hires="//images.example.com/phone.jpg"
             src="https://images.example.com/small-phone.jpg">
        """
        image_url = _product_image(
            BeautifulSoup(html, "html.parser"),
            "https://www.amazon.in/dp/example",
        )
        self.assertEqual(image_url, "https://images.example.com/phone.jpg")

    def test_extracts_amazon_price_from_the_main_buy_box_not_mrp(self):
        html = """
        <div id="corePriceDisplay_desktop_feature_div">
          <span class="a-price"><span class="a-offscreen">₹345.00</span>
            <span class="a-price-whole">345<span class="a-price-decimal">.</span></span>
            <span class="a-price-fraction">00</span></span>
          <span class="a-price a-text-price"><span class="a-offscreen">₹1,499.00</span>
            <span class="a-price-whole">1,499</span></span>
        </div>
        """
        _, price, currency = _product_metadata(BeautifulSoup(html, "html.parser"))
        self.assertEqual(price, Decimal("345.00"))
        self.assertEqual(currency, "INR")

    def test_extract_product_uses_browser_rendered_amazon_price(self):
        async def run():
            with (
                patch.object(extractor.httpx, "AsyncClient", return_value=FakeHttpClient()),
                patch.object(
                    extractor,
                    "read_amazon_product_page",
                    new=AsyncMock(return_value=AmazonRenderedProduct(
                        title="Example Phone 8GB 256GB",
                        price=Decimal("345"),
                    )),
                ),
            ):
                return await extractor.extract_product("https://www.amazon.in/dp/example")

        product = asyncio.run(run())
        self.assertEqual(product["source_price"], Decimal("345"))
        self.assertEqual(product["price_source"], "amazon_browser")

    def test_extract_product_uses_browser_rendered_amazon_image(self):
        async def run():
            with (
                patch.object(extractor.httpx, "AsyncClient", return_value=FakeHttpClient()),
                patch.object(
                    extractor,
                    "read_amazon_product_page",
                    new=AsyncMock(return_value=AmazonRenderedProduct(
                        title="Example Phone 8GB 256GB",
                        price=Decimal("345"),
                        image_url="https://images.example.com/rendered-phone.jpg",
                    )),
                ),
            ):
                return await extractor.extract_product("https://www.amazon.in/dp/example")

        product = asyncio.run(run())
        self.assertEqual(product["image_url"], "https://images.example.com/rendered-phone.jpg")

    def test_extracts_model_and_configurable_specifications(self):
        html = """
        <script type="application/ld+json">
          {"@type":"Product","name":"Example Phone","model":"X-1",
           "brand":{"name":"Example"},
           "additionalProperty":[
             {"@type":"PropertyValue","name":"RAM","value":"8 GB"},
             {"@type":"PropertyValue","name":"Storage","value":"256 GB"}
           ]}
        </script>
        """
        attributes = _product_attributes(BeautifulSoup(html, "html.parser"), "Example Phone")
        self.assertEqual(attributes["brand"], "Example")
        self.assertEqual(attributes["model"], "X-1")
        self.assertIn('"RAM": "8 GB"', attributes["specifications"])
        self.assertIn('"Storage": "256 GB"', attributes["specifications"])


if __name__ == "__main__":
    unittest.main()
