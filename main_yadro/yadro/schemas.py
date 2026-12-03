"""JSON shapes the LLM must answer with (sent as response schemas, validated with pydantic).

Kept flat and simple: provider-side JSON schema support is limited (deep nesting, unions and
length constraints are rejected or ignored), so ranges are checked in code instead.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

Service = Literal["umra", "bank", "mfo", "lombard", "payment", "developer", "crypto", "medical", "education", "none"]
AdvertiserType = Literal["company", "individual", "unknown"]
SERVICE_VALUES = Service.__args__
ADVERTISER_TYPES = AdvertiserType.__args__


def _all_required(schema: dict) -> None:
    # The model is asked to fill every field; validation still accepts older answers without them.
    schema["required"] = list(schema.get("properties", {}))


class ClassifyOut(BaseModel):
    model_config = ConfigDict(json_schema_extra=_all_required)

    is_ad: bool
    ad_confidence: float = Field(description="0..1")
    categories: list[str] = Field(description="category codes from the list given")
    # "advertiser_guess" is the pre-v3 name of the field (cached answers, older test handlers).
    advertiser_name: str | None = Field(default=None, validation_alias=AliasChoices("advertiser_name",
                                                                                    "advertiser_guess"),
                                        description="who is advertised, as named in the material")
    advertiser_type: AdvertiserType = Field(default="unknown", description="company | individual | unknown")
    license_claimed: bool = Field(default=False, description="the material mentions the advertiser's licence")
    license_text: str | None = Field(default=None, description="that mention copied verbatim, else null")
    service_requires_license: Service = Field(default="none", description="licensed service advertised, else none")
    reason: str = Field(description="one or two sentences")

    @field_validator("advertiser_type", mode="before")
    @classmethod
    def _known_type(cls, v):
        v = v.strip().lower() if isinstance(v, str) else v
        return v if v in ADVERTISER_TYPES else "unknown"

    @field_validator("service_requires_license", mode="before")
    @classmethod
    def _known_service(cls, v):
        v = v.strip().lower() if isinstance(v, str) else v
        return v if v in SERVICE_VALUES else "none"

    @field_validator("license_claimed", mode="before")
    @classmethod
    def _bool(cls, v):
        return False if v is None else v


class ImageOut(BaseModel):
    text: str = Field(description="every piece of text visible in the image, verbatim, line by line")
    visual_description: str = Field(description="short description of what is shown")
    languages: list[str] = Field(default_factory=list, description="languages of the text: uz-latn, uz-cyrl, ru, en")
    brands: list[str] = Field(default_factory=list)
    has_price: bool = False


class FrameOut(BaseModel):
    frame: int = Field(description="frame number as given")
    text: str = Field(description="visible text, verbatim")
    visual_description: str


class FramesOut(BaseModel):
    frames: list[FrameOut]


class ViolationOut(BaseModel):
    rule_id: str
    evidence_quote: str = Field(description="verbatim excerpt of the material, original script")
    evidence_source: str = Field(description="id of the material part the quote comes from")
    explanation: str = Field(description="in Uzbek (Latin script)")
    confidence: float = Field(description="0..1")


class LegalOut(BaseModel):
    violations: list[ViolationOut] = Field(default_factory=list)
    no_violation_rules: list[str] = Field(default_factory=list)
    notes: str | None = None


class SummaryOut(BaseModel):
    summary_uz: str = Field(description="2-3 sentences in Uzbek (Latin script)")
