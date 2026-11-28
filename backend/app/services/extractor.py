import json
import re
from decimal import Decimal
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.services.amazon_browser import AmazonBrowserError, read_amazon_product_page

MARKETPLACE_DOMAINS = {
    "amzn.in": "Amazon India",
    "flipkart.com": "Flipkart",
    "amazon.in": "Amazon India",
    "myntra.com": "Myntra",
    "meesho.com": "Meesho",
    "croma.com": "Croma",
    "apple.com": "Apple India",
    "samsung.com": "Samsung India",
    "oneplus.in": "OnePlus India",
    "mi.com": "Xiaomi India",
    "dell.com": "Dell India",
    "hp.com": "HP India",
    "lenovo.com": "Lenovo India",
    "sony.co.in": "Sony India",
    "asus.com": "ASUS India",
    "realme.com": "realme India",
    "motorola.in": "Motorola India",
}


def identify_marketplace(url: str) -> str:
    host = urlparse(url).hostname or ""
    host = host.lower().removeprefix("www.")
    for domain, name in MARKETPLACE_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return "Unsupported"


def normalize_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title).strip()
    return re.sub(r"[^\w\s.-]", "", title)


def _json_ld_products(value: object):
    if isinstance(value, list):
        for item in value:
            yield from _json_ld_products(item)
    elif isinstance(value, dict):
        product_types = value.get("@type", [])
        if isinstance(product_types, str):
            product_types = [product_types]
        if any(str(product_type).endswith("Product") for product_type in product_types):
            yield value
            return
        for child in value.values():
            yield from _json_ld_products(child)


def _structured_products(soup: BeautifulSoup):
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            yield from _json_ld_products(json.loads(script.string or script.get_text()))
        except (json.JSONDecodeError, TypeError):
            continue


def _price_from_product(product: dict) -> tuple[Decimal | None, str]:
    offers = product.get("offers", {})
    if isinstance(offers, dict):
        offers = [offers]
    if not isinstance(offers, list):
        offers = []
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        raw_price = offer.get("price") or offer.get("lowPrice")
        if raw_price is None:
            continue
        try:
            return Decimal(str(raw_price).replace(",", "")), str(offer.get("priceCurrency", "INR"))
        except (ArithmeticError, ValueError):
            continue
    return None, "INR"


def _product_metadata(soup: BeautifulSoup) -> tuple[str, Decimal | None, str]:
    title = ""
    for selector in (
        'meta[property="og:title"]',
        'meta[name="twitter:title"]',
        'meta[name="title"]',
    ):
        title_tag = soup.select_one(selector)
        if title_tag and title_tag.get("content"):
            title = title_tag["content"].strip()
            break
    generic_titles = {"amazon.in", "amazon india", "marketplace", "flipkart", "myntra", "meesho", "croma"}
    if not title or title.casefold() in generic_titles:
        for selector in ('[itemprop="name"]', "h1"):
            title_tag = soup.select_one(selector)
            if title_tag:
                candidate = title_tag.get("content") or title_tag.get_text(" ", strip=True)
                if candidate and candidate.casefold() not in generic_titles:
                    title = candidate
                    break
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()

    price = None
    currency = "INR"
    for selector in (
        'meta[property="product:price:amount"]',
        'meta[property="og:price:amount"]',
    ):
        price_tag = soup.select_one(selector)
        if price_tag and price_tag.get("content"):
            try:
                price = Decimal(price_tag["content"].replace(",", ""))
                break
            except (ArithmeticError, ValueError):
                continue
    currency_tag = soup.select_one(
        'meta[property="product:price:currency"], meta[property="og:price:currency"]'
    )
    if currency_tag and currency_tag.get("content"):
        currency = currency_tag["content"].strip().upper()
    if price is None:
        item_price = soup.find(attrs={"itemprop": "price"})
        if item_price:
            raw_price = item_price.get("content") or item_price.get_text(strip=True)
            try:
                price = Decimal(re.sub(r"[^\d.]", "", raw_price))
            except (ArithmeticError, ValueError):
                pass
    if price is None:
        price = _amazon_price_from_soup(soup)

    for product in _structured_products(soup):
        structured_title = str(product.get("name", ""))
        if (not title or title.strip().casefold() in generic_titles) and structured_title:
            title = structured_title
        if price is None:
            price, currency = _price_from_product(product)
        if title and price is not None:
            break
    return title, price, currency


def _image_url_from_value(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return next((url for item in value if (url := _image_url_from_value(item))), None)
    if isinstance(value, dict):
        for key in ("url", "contentUrl", "@id"):
            if url := _image_url_from_value(value.get(key)):
                return url
    return None


def _product_image(soup: BeautifulSoup, page_url: str) -> str | None:
    candidates = []
    for product in _structured_products(soup):
        if image := _image_url_from_value(product.get("image")):
            candidates.append(image)
    for selector in (
        'meta[property="og:image"]',
        'meta[property="og:image:secure_url"]',
        'meta[name="twitter:image"]',
    ):
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            candidates.append(tag["content"])

    for selector in (
        "#landingImage",
        "#imgTagWrapperId img",
        'img[itemprop="image"]',
        "img[data-old-hires]",
    ):
        tag = soup.select_one(selector)
        if tag is None:
            continue
        candidates.extend(
            tag.get(attribute, "")
            for attribute in ("data-old-hires", "src", "data-src")
            if tag.get(attribute)
        )
        dynamic_images = tag.get("data-a-dynamic-image")
        if dynamic_images:
            try:
                images = json.loads(dynamic_images)
            except json.JSONDecodeError:
                images = {}
            if isinstance(images, dict):
                candidates.extend(images.keys())

    for candidate in candidates:
        image_url = urljoin(page_url, candidate.strip())
        parsed = urlparse(image_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return image_url
    return None


def _amazon_price_from_soup(soup: BeautifulSoup) -> Decimal | None:
    selectors = (
        "#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price)",
        "#apex_desktop .a-price:not(.a-text-price)",
    )
    for selector in selectors:
        price_container = soup.select_one(selector)
        if price_container is None:
            continue
        accessible_price = price_container.select_one(".a-offscreen")
        if accessible_price is not None:
            raw_price = re.sub(r"[^\d.]", "", accessible_price.get_text(strip=True).replace(",", ""))
            try:
                return Decimal(raw_price)
            except (ArithmeticError, ValueError):
                continue
        whole = price_container.select_one(".a-price-whole")
        if whole is None:
            continue
        whole_digits = re.sub(r"[^\d]", "", whole.get_text())
        fraction = price_container.select_one(".a-price-fraction")
        fraction_digits = re.sub(r"[^\d]", "", fraction.get_text()) if fraction else ""
        if whole_digits:
            try:
                return Decimal(whole_digits + (f".{fraction_digits}" if fraction_digits else ""))
            except (ArithmeticError, ValueError):
                continue
    return None


def _product_attributes(soup: BeautifulSoup, title: str) -> dict:
    product = next(_structured_products(soup), {})
    brand = product.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")
    if not brand:
        lowered = title.lower()
        brand = next(
            (known for known in ("Lenovo", "Apple", "Samsung", "Sony", "Dell", "HP") if known.lower() in lowered),
            None,
        )

    specifications = {}
    for key in ("color", "size", "weight", "width", "height", "depth"):
        value = product.get(key)
        if value is not None:
            specifications[key] = value.get("value", value) if isinstance(value, dict) else value
    properties = product.get("additionalProperty", [])
    if isinstance(properties, dict):
        properties = [properties]
    for prop in properties if isinstance(properties, list) else []:
        if isinstance(prop, dict) and prop.get("name") and prop.get("value") is not None:
            specifications[str(prop["name"])] = prop["value"]

    return {
        "brand": str(brand) if brand else None,
        "model": str(product["model"]) if product.get("model") else None,
        "category": str(product["category"]) if product.get("category") else "Product",
        "specifications": json.dumps(specifications, ensure_ascii=True, sort_keys=True),
    }


async def extract_product(url: str) -> dict:
    marketplace = identify_marketplace(url)
    if marketplace == "Unsupported":
        raise ValueError("This URL is not from a supported marketplace or official brand store.")

    async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
        response = await client.get(url)
        response.raise_for_status()

    final_url = str(response.url)
    final_marketplace = identify_marketplace(final_url)
    if final_marketplace == "Unsupported":
        raise ValueError("The product link redirected to an unsupported marketplace")

    soup = BeautifulSoup(response.text, "html.parser")
    title, price, currency = _product_metadata(soup)
    image_url = _product_image(soup, final_url)
    rendered_image_url = None

    generic_titles = {
        "amazon.in",
        "amazon india",
        marketplace.casefold(),
    }
    title_is_missing = not title or title.strip().casefold() in generic_titles
    price_source = "retailer_page"
    price_error = None
    if final_marketplace == "Amazon India" and (title_is_missing or price is None):
        try:
            rendered = await read_amazon_product_page(final_url)
            rendered_image_url = rendered.image_url
            if title_is_missing and rendered.title:
                title = rendered.title
                title_is_missing = False
            if price is None and rendered.price is not None:
                price = rendered.price
                price_source = "amazon_browser"
        except AmazonBrowserError as exc:
            price_error = str(exc)

    if title_is_missing:
        raise ValueError(
            f"Could not read product details from {final_marketplace}. "
            "Automated access may be restricted; use an authorized marketplace API "
            "or try a source that permits metadata extraction."
        )
    title = normalize_title(title)
    attributes = _product_attributes(soup, title)
    return {
        "name": title,
        **attributes,
        "source_url": final_url,
        "source_marketplace": final_marketplace,
        "source_price": price,
        "currency": currency,
        "image_url": image_url or rendered_image_url,
        "price_source": price_source,
        "price_error": price_error,
    }
