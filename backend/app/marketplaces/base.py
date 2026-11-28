from abc import ABC, abstractmethod


class MarketplaceAdapter(ABC):
    name: str

    @abstractmethod
    async def search(self, query: str) -> list[dict]:
        raise NotImplementedError
