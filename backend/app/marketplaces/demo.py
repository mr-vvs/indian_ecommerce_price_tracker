from app.marketplaces.base import MarketplaceAdapter


class DemoAdapter(MarketplaceAdapter):
    def __init__(self, name: str):
        self.name = name

    async def search(self, query: str) -> list[dict]:
        # Explicit demo behavior; no marketplace is queried or scraped.
        return []
