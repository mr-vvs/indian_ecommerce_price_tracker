import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright


AMAZON_PRICE_SELECTOR = (
    "#corePriceDisplay_desktop_feature_div "
    ".a-price:not(.a-text-price) .a-price-whole"
)


class AmazonBrowserError(Exception):
    pass


@dataclass(frozen=True)
class AmazonRenderedProduct:
    title: str | None
    price: Decimal | None
    image_url: str | None = None


def _price_from_text(value: str) -> Decimal | None:
    normalized = value.replace(",", "")
    match = re.search(r"\d+(?:\.\d+)?", normalized)
    if match is None:
        return None
    try:
        price = Decimal(match.group())
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


async def read_amazon_product_page(url: str) -> AmazonRenderedProduct:
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page(locale="en-IN")
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                title_locator = page.locator("#productTitle").first
                title = (await title_locator.inner_text()).strip() if await title_locator.count() else None
                image_url = None
                image_locator = page.locator("#landingImage, #imgTagWrapperId img").first
                if await image_locator.count():
                    for attribute in ("data-old-hires", "src", "data-src"):
                        candidate = await image_locator.get_attribute(attribute)
                        if candidate and candidate.startswith(("http://", "https://")):
                            image_url = candidate
                            break
                whole_price = page.locator(AMAZON_PRICE_SELECTOR).first
                try:
                    await whole_price.wait_for(state="visible", timeout=7000)
                except PlaywrightTimeoutError:
                    return AmazonRenderedProduct(title=title or None, price=None, image_url=image_url)

                accessible_price = whole_price.locator("xpath=ancestor::span[contains(@class,'a-price')][1]").locator(
                    ".a-offscreen"
                ).first
                if await accessible_price.count():
                    parsed_accessible_price = _price_from_text(await accessible_price.inner_text())
                    if parsed_accessible_price is not None:
                        return AmazonRenderedProduct(
                            title=title or None,
                            price=parsed_accessible_price,
                            image_url=image_url,
                        )

                whole = re.sub(r"[^\d]", "", await whole_price.inner_text())
                price_element = whole_price.locator("xpath=ancestor::span[contains(@class,'a-price')][1]")
                fraction_locator = price_element.locator(".a-price-fraction")
                fraction = ""
                if await fraction_locator.count():
                    fraction = re.sub(r"[^\d]", "", await fraction_locator.first.inner_text())
                if not whole:
                    return AmazonRenderedProduct(title=title or None, price=None, image_url=image_url)
                try:
                    price = Decimal(whole + (f".{fraction}" if fraction else ""))
                except InvalidOperation:
                    return AmazonRenderedProduct(title=title or None, price=None, image_url=image_url)
                if not price.is_finite() or price <= 0:
                    price = None
                return AmazonRenderedProduct(title=title or None, price=price, image_url=image_url)
            finally:
                await browser.close()
    except PlaywrightError as exc:
        raise AmazonBrowserError("Amazon's product page could not be rendered for price extraction.") from exc
