from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

import httpx

from app.services.extractor import identify_marketplace
from app.services.matcher import match_score

GOOGLE_SHOPPING_API_URL = "https://serpapi.com/search.json"
MINIMUM_MATCH_SCORE = 90


class GoogleShoppingError(Exception):
    pass


@dataclass(frozen=True)
class GoogleShoppingPrice:
    title: str
    marketplace: str
    price: Decimal
    product_link: str | None
    product_id: str | None
    match_score: float


def _marketplace_for_source(source: object) -> str:
    if not isinstance(source, str):
        return "Unsupported"
    marketplace = identify_marketplace(source)
    if marketplace != "Unsupported":
        return marketplace

    normalized = source.casefold()
    aliases = {
        "amazon": "Amazon India",
        "flipkart": "Flipkart",
        "myntra": "Myntra",
        "meesho": "Meesho",
        "croma": "Croma",
        "apple": "Apple India",
        "samsung": "Samsung India",
        "oneplus": "OnePlus India",
        "xiaomi": "Xiaomi India",
        "dell": "Dell India",
        "hp": "HP India",
        "lenovo": "Lenovo India",
        "sony": "Sony India",
        "asus": "ASUS India",
        "realme": "realme India",
        "motorola": "Motorola India",
    }
    return next(
        (marketplace for alias, marketplace in aliases.items() if alias in normalized),
        "Unsupported",
    )


def _result_price(result: dict) -> Decimal | None:
    raw_price = result.get("extracted_price")
    if raw_price is None and isinstance(result.get("price"), str):
        match = re.search(r"\d[\d,]*(?:\.\d+)?", result["price"])
        raw_price = match.group(0).replace(",", "") if match else None
    if raw_price is None:
        return None
    try:
        price = Decimal(str(raw_price).replace(",", ""))
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


async def search_google_shopping_price(
    query: str,
    marketplace: str,
    api_key: str,
) -> GoogleShoppingPrice | None:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                GOOGLE_SHOPPING_API_URL,
                params={
                    "api_key": api_key,
                    "engine": "google_shopping",
                    "q": query,
                    "google_domain": "google.co.in",
                    "gl": "in",
                    "hl": "en",
                },
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise GoogleShoppingError("Google Shopping price lookup failed.") from exc

    if not isinstance(payload, dict) or payload.get("error"):
        raise GoogleShoppingError("Google Shopping returned an error for this price lookup.")

    candidates = []
    results = payload.get("shopping_results", [])
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict):
            continue
        if _marketplace_for_source(result.get("source")) != marketplace:
            continue
        title = result.get("title")
        price = _result_price(result)
        if not isinstance(title, str) or price is None:
            continue
        score = match_score(query, title)
        if score < MINIMUM_MATCH_SCORE:
            continue
        candidates.append(
            GoogleShoppingPrice(
                title=title,
                marketplace=marketplace,
                price=price,
                product_link=result.get("product_link"),
                product_id=str(result["product_id"]) if result.get("product_id") is not None else None,
                match_score=score,
            )
        )

    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate.match_score)
