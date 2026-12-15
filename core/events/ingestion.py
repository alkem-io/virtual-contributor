"""Complete, authorized snapshots served by Core's internal ingestion reader."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.events.ingest_space import IngestBodyOfKnowledge
from core.events.ingest_website import IngestWebsite


class IngestionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    title: str
    content: str
    source: str
    type: str


class CoreSpaceIngestion(IngestBodyOfKnowledge):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    type: Literal["space", "knowledge_base"]
    purpose: Literal["knowledge"]
    documents: list[IngestionDocument] = Field(max_length=10000)

    knowledge_revision: str | None = Field(
        default=None, alias="knowledgeRevision", strict=True,
        pattern=r"^[a-f0-9]{64}$", repr=False, exclude=True,
    )

    @model_validator(mode="after")
    def linked_revision(self):
        if self.type == "space":
            if self.knowledge_revision is None:
                raise ValueError("linked snapshot requires knowledge revision")
        elif "knowledge_revision" in self.model_fields_set:
            raise ValueError("owned snapshot must omit knowledge revision")
        return self

    @field_validator("persona_id", "body_of_knowledge_id")
    @classmethod
    def valid_uuid(cls, value: str) -> str:
        UUID(value)
        return value

    @field_validator("documents")
    @classmethod
    def unique_documents(cls, value: list[IngestionDocument]) -> list[IngestionDocument]:
        if len({d.id for d in value}) != len(value):
            raise ValueError("snapshot document IDs must be unique")
        return value


class CoreWebsiteIngestion(IngestWebsite):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    type: Literal["website"]
    purpose: Literal["knowledge"]
    base_url: Literal[
        "https://alkem.io", "https://alkem.io/",
        "https://welcome.alkem.io", "https://welcome.alkem.io/",
        "https://www.alkemio.org", "https://www.alkemio.org/",
    ] = Field(alias="baseUrl")

    @field_validator("persona_id")
    @classmethod
    def valid_uuid(cls, value: str) -> str:
        UUID(value)
        return value


GUIDANCE_URLS = ("https://alkem.io", "https://welcome.alkem.io", "https://www.alkemio.org")


class CoreWebsiteBatchIngestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    persona_id: str = Field(alias="personaId")
    purpose: Literal["knowledge"]
    type: Literal["website"]
    base_urls: list[str] = Field(alias="baseUrls")

    @field_validator("persona_id")
    @classmethod
    def valid_uuid(cls, value: str) -> str:
        UUID(value)
        return value

    @field_validator("base_urls")
    @classmethod
    def fixed_sites(cls, value: list[str]) -> list[str]:
        if value != list(GUIDANCE_URLS):
            raise ValueError("website refresh requires the complete canonical site list")
        return value
