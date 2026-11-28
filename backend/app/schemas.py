from decimal import Decimal
import re
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, HttpUrl, TypeAdapter, field_validator, model_validator

email_adapter = TypeAdapter(EmailStr)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password_strength(cls, password: str) -> str:
        requirements = (
            (r"[a-z]", "a lowercase letter"),
            (r"[A-Z]", "an uppercase letter"),
            (r"\d", "a number"),
            (r"[^A-Za-z0-9\s]", "a special character"),
        )
        missing = [description for pattern, description in requirements if not re.search(pattern, password)]
        if missing:
            raise ValueError(
                "Password must include at least one lowercase letter, one uppercase letter, "
                "one number, and one special character."
            )
        return password


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class NotificationPreferenceRequest(BaseModel):
    channel: Literal["email", "telegram", "whatsapp"]
    contact: str = Field(min_length=3, max_length=255)

    @model_validator(mode="after")
    def validate_contact(self):
        if self.channel == "email":
            email_adapter.validate_python(self.contact)
        elif self.channel == "telegram" and not re.fullmatch(r"-?\d{5,20}", self.contact):
            raise ValueError("Telegram contact must be a numeric chat ID.")
        elif self.channel == "whatsapp" and not re.fullmatch(r"\+[1-9]\d{7,14}", self.contact):
            raise ValueError("WhatsApp contact must be an international number such as +919876543210.")
        return self


class SubmitRequest(BaseModel):
    url: HttpUrl
    target_price: Decimal | None = Field(default=None, gt=0)


class ListingUrlRequest(BaseModel):
    url: HttpUrl


class BrowserCapturedListingRequest(BaseModel):
    url: HttpUrl
    title: str = Field(min_length=1, max_length=500)
    price: Decimal = Field(gt=0)
    currency: Literal["INR"] = "INR"
    brand: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    specifications: dict[str, str] = Field(default_factory=dict)
    image_url: HttpUrl | None = None


class ListingDecision(BaseModel):
    accept: bool


class ManualPriceRequest(BaseModel):
    price: Decimal = Field(gt=0)


class ListingOut(BaseModel):
    id: int
    marketplace: str
    title: str
    product_url: str
    current_price: Decimal | None
    currency: str
    availability: str
    match_score: float
    match_status: str
    is_source: bool
