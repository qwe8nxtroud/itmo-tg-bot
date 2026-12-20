"""Внутренние контракты ЛР3. Модель заполняет только RouteDecision."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from app.timezones import normalize_timezone

Target = Literal["schedule", "knowledge", "lifestyle", "clarify", "general"]
ToolName = Literal["get_schedule", "get_weather", "search_materials", "add_reminder"]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )


class RouteDecision(Contract):
    target: Target
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


class SpecialistRequest(Contract):
    request_id: UUID
    trace_id: UUID
    actor_id: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=4096)
    intent: Literal["user_query", "daily_briefing"]
    occurred_at: AwareDatetime
    timezone: str

    @field_validator("timezone")
    @classmethod
    def validate_zone(cls, value: str) -> str:
        if normalize_timezone(value) != value:
            raise ValueError("Нужна зона IANA")
        return value


class EmptyFacts(Contract):
    kind: Literal["empty"] = "empty"


class ScheduleFacts(Contract):
    kind: Literal["schedule"] = "schedule"
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    lesson_count: int = Field(ge=0)


class KnowledgeFacts(Contract):
    kind: Literal["knowledge"] = "knowledge"
    sources: tuple[str, ...] = Field(min_length=1, max_length=5)


class WeatherFacts(Contract):
    kind: Literal["lifestyle"] = "lifestyle"
    temperature_c: float = Field(allow_inf_nan=False)
    wind_speed: float = Field(ge=0, allow_inf_nan=False)
    condition: str = Field(min_length=1)


class AgentResult(Contract):
    status: Literal["success", "needs_clarification", "not_found", "failed"]
    message: str = Field(min_length=1)
    facts: Annotated[
        EmptyFacts | ScheduleFacts | KnowledgeFacts | WeatherFacts, Field(discriminator="kind")
    ] = EmptyFacts()
    used_tools: tuple[ToolName, ...] = ()
    error_code: str | None = None
