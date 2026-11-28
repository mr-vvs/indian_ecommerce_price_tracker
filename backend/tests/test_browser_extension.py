import asyncio
import unittest
from pathlib import Path

from playwright.async_api import async_playwright


SCRAPER_FILE = Path(__file__).resolve().parents[2] / "browser-extension" / "scraper.js"


class BrowserExtensionScraperTests(unittest.TestCase):
    def test_extracts_visible_product_title_price_and_specs(self):
        async def run():
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    page = await browser.new_page()
                    await page.set_content("""
                        <html><head><title>Meesho</title></head><body>
                          <main>
                            <h1>Example Cotton Blend T-Shirt</h1>
                            <h4>₹224</h4>
                            <h6>Product Highlights</h6>
                            <div>Fabric</div><p>Cotton Blend</p>
                            <div>Color</div><p>Black</p>
                          </main>
                        </body></html>
                    """)
                    await page.add_script_tag(path=str(SCRAPER_FILE))
                    return await page.evaluate(
                        "scrapeVisibleProduct('https://www.meesho.com/example/p/123')"
                    )
                finally:
                    await browser.close()

        result = asyncio.run(run())
        self.assertEqual(result["title"], "Example Cotton Blend T-Shirt")
        self.assertEqual(result["price"], "224.00")
        self.assertEqual(result["specifications"]["Fabric"], "Cotton Blend")
        self.assertEqual(result["specifications"]["Color"], "Black")

    def test_refuses_to_scrape_access_challenge_pages(self):
        async def run():
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    page = await browser.new_page()
                    await page.set_content("<html><title>Access Denied</title><body>Access Denied</body></html>")
                    await page.add_script_tag(path=str(SCRAPER_FILE))
                    return await page.evaluate(
                        "scrapeVisibleProduct('https://www.myntra.com/example/12345/buy')"
                    )
                finally:
                    await browser.close()

        result = asyncio.run(run())
        self.assertIn("access challenge", result["error"])


if __name__ == "__main__":
    unittest.main()
