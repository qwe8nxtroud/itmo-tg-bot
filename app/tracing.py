"""Этапы операции. Контекст локален для asyncio-задачи, входы и ответы не записываются."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from uuid import UUID, uuid4

from app.llm import LLMResponse

logger = logging.getLogger(__name__)


@dataclass
class Span:
    component: str
    operation: str
    started_at: datetime
    duration_ms: int = 0
    status: str = "success"
    tool_name: str | None = None
    model_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error_code: str | None = None

    def usage(self, model: str, answer: LLMResponse) -> None:
        self.model_name = model
        self.input_tokens = answer.prompt_tokens
        self.output_tokens = answer.completion_tokens

    def fail(self, code: str) -> None:
        self.status = "failed"
        self.error_code = code


@dataclass
class Trace:
    owner_id: int
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: UUID = field(default_factory=uuid4)
    request_id: UUID = field(default_factory=uuid4)
    target: str | None = None
    confidence: float | None = None
    spans: list[Span] = field(default_factory=list)

    async def save(self, storage) -> None:
        try:
            await storage.save_trace(self)
        except Exception as exc:
            logger.warning("Трасса %s не сохранена (%s)", self.id, type(exc).__name__)

    def render(self) -> str:
        lines = [f"Трасса {self.id}"]
        if self.target:
            lines.append(f"Маршрут — {self.target}")
        for i, stage in enumerate(self.spans, 1):
            tool = f" · {stage.tool_name}" if stage.tool_name else ""
            error = f" ({stage.error_code})" if stage.error_code else ""
            lines.append(
                f"{i}. {stage.component} · {stage.operation}{tool} · "
                f"{stage.duration_ms} мс · {stage.status}{error}"
            )
        return "\n".join(lines)


_current: ContextVar[Trace | None] = ContextVar("trace", default=None)


@contextmanager
def recording(trace: Trace) -> Iterator[Trace]:
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)


@contextmanager
def span(component: str, operation: str, *, tool: str | None = None) -> Iterator[Span]:
    trace = _current.get()
    stage = Span(component, operation, datetime.now(UTC), tool_name=tool)
    if trace is not None:
        trace.spans.append(stage)
    start = perf_counter()
    try:
        yield stage
    except BaseException as exc:
        stage.fail(type(exc).__name__)
        raise
    finally:
        stage.duration_ms = round((perf_counter() - start) * 1000)


def current_trace() -> Trace | None:
    return _current.get()
