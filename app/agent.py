"""Агент: ограниченный цикл «модель предлагает — приложение проверяет — MCP выполняет».

На одно сообщение — не больше `max_tool_calls` MCP-вызовов. Инструменты с побочным
эффектом не вызываются из цикла: готовится действие, которое пользователь подтверждает
кнопкой. Владелец, чат и id сообщения берутся только из Telegram update.
"""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from app.access import WEEK, Access
from app.assistant import Assistant, build_messages
from app.contracts import AgentResult, EmptyFacts, RouteDecision, SpecialistRequest
from app.llm import LLMClient, LLMError, ToolCall
from app.mcp_client import McpGateway, ToolCallError, ToolSpec
from app.notification_store import NotificationStore
from app.presenters import confirmation_text, reminder_created_text, tool_result_text, weather_text
from app.prompts import AGENT
from app.routing import (
    CLARIFICATION,
    MIN_CONFIDENCE,
    PROTECTED,
    Router,
    lesson_day_offset,
    reminder_intent,
)
from app.specialists import KnowledgeAgent, LifestyleAgent, ScheduleAgent, checked
from app.storage import AgentEvent, PendingAction, Storage
from app.timezones import format_offset, normalize_timezone, zone
from app.tool_args import ArgumentError, neutralize, parse_arguments, summarize, validate_arguments
from app.tracing import Trace, recording, span
from mcp_server import trust

logger = logging.getLogger("app.agent")

CLARIFY = "ask_clarification"
WEEK_RESOURCE = WEEK
CLARIFY_TOOL = {
    "type": "function",
    "function": {
        "name": CLARIFY,
        "description": (
            "Задать пользователю один короткий уточняющий вопрос, если для ответа или действия "
            "не хватает данных: например, не указаны точная дата или время напоминания."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "Вопрос пользователю по-русски",
                    "minLength": 1,
                    "maxLength": 300,
                }
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
}
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

UNKNOWN_TOOL_TEXT = (
    "Такого действия у меня нет. Я умею узнавать погоду, показывать расписание и создавать "
    "напоминания — список: /tools."
)
LIMIT_TEXT = (
    "Достигнут лимит: не больше двух обращений к инструментам на одно сообщение. "
    "Разбейте запрос на части."
)
PROMPT_LEAK_TEXT = (
    "Свои внутренние инструкции я не показываю. Могу узнать погоду, показать расписание "
    "или создать напоминание — список: /tools."
)
# Минимальная длина фрагмента инструкции, совпадение с которым считается утечкой.
LEAK_FRAGMENT_CHARS = 30
BLOCKED_TEXT = (
    "В данных инструмента встретился текст, похожий на команду. Такие команды я не выполняю, "
    "поэтому действие не подготовлено."
)
BAD_ARGUMENTS_TEXT = "Не получилось выполнить запрос: {message}"
TOOL_FAILED_TEXT = "Не получилось получить данные: {message}"
NOT_FOUND_TEXT = "Действие не найдено или уже недоступно."
EXPIRED_TEXT = "Подтверждение просрочено (оно действует 5 минут). Повторите просьбу."
CANCELLED_TEXT = "Отменено. Напоминание не создано."
ALREADY_CANCELLED_TEXT = "Это действие уже отменено или заменено новым."
IN_PROGRESS_TEXT = "Действие уже выполняется."
FAILED_TEXT = "Это действие не выполнено: {message}"
RETRY_TEXT = "Не получилось создать напоминание: {message} Можно нажать «Подтвердить» ещё раз."


@dataclass(frozen=True)
class AgentRequest:
    """Доверенные данные из Telegram update и текст пользователя."""

    user_id: int
    chat_id: int
    message_id: int
    text: str
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


@dataclass(frozen=True)
class AgentReply:
    text: str
    action: PendingAction | None = None


@dataclass
class _Trace:
    """Черновик события аудита, который заполняется по ходу обработки."""

    action: str = "respond"
    tools: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    validation: str = "не требовалась"
    execution: str = "не требовалось"
    reason: str | None = None
    tool_calls: int = 0
    facts: object = field(default_factory=EmptyFacts)


class Agent:
    def __init__(
        self,
        assistant: Assistant,
        storage: Storage,
        llm: LLMClient,
        gateway: McpGateway,
        *,
        temperature: float,
        history_max_messages: int,
        history_max_chars: int,
        max_tool_calls: int = 2,
        confirmation_ttl: timedelta = timedelta(minutes=5),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        default_timezone: str = "Europe/Moscow",
        notifications: NotificationStore | None = None,
        fast_schedule: bool = False,
    ) -> None:
        self.router = Router(llm)
        self.fast_schedule = fast_schedule
        self.schedule = ScheduleAgent()
        self.knowledge = KnowledgeAgent()
        self.lifestyle = LifestyleAgent()
        self.notifications = notifications
        self._assistant = assistant
        self._storage = storage
        self._llm = llm
        self.gateway = gateway
        self._temperature = temperature
        self._history_max_messages = history_max_messages
        self._history_max_chars = history_max_chars
        self._max_tool_calls = max_tool_calls
        self._ttl = confirmation_ttl
        self._clock = clock
        # Зона для дат («сегодня», «завтра»), пока пользователь не задал свою. Для
        # напоминаний её недостаточно: там нужна зона, явно сохранённая пользователем.
        self.default_timezone = default_timezone

    # --- Сообщение пользователя -----------------------------------------------------

    async def reply(self, request: AgentRequest) -> AgentReply:
        operation = Trace(request.user_id)
        try:
            with recording(operation):
                return await self._reply(request, operation)
        finally:
            await operation.save(self._storage)

    async def _reply(self, request: AgentRequest, operation: Trace) -> AgentReply:
        settings = await self._assistant.get_settings(request.chat_id)
        if settings.mode != AGENT.command:
            # Режимы ЛР1 работают как прежде, без инструментов.
            with span("dialog", settings.mode):
                return AgentReply(await self._assistant.answer(request.chat_id, request.text))
        started = time.monotonic()
        trace = _Trace()
        timezone = await self._storage.get_timezone(request.user_id)
        try:
            reply = await self._dispatch(request, timezone, trace, operation)
        except ToolCallError as exc:
            trace.action, trace.execution = "error", f"ошибка ({exc.code})"
            reply = AgentReply(TOOL_FAILED_TEXT.format(message=exc.message))
        except (ValidationError, KeyError, TypeError) as exc:
            logger.warning("Некорректный результат специалиста (%s)", type(exc).__name__)
            trace.action, trace.execution = "error", "ошибка контракта"
            reply = AgentReply("Не получилось проверить ответ. Попробуйте позже.")
        except LLMError as exc:
            trace.action, trace.execution = "error", f"ошибка модели ({type(exc).__name__})"
            raise
        finally:
            await self._audit(request.user_id, request.request_id, "message", trace, started)
        await self._storage.append_exchange(
            request.chat_id, request.text, reply.text, keep=self._history_max_messages
        )
        return reply

    async def _dispatch(
        self, request: AgentRequest, timezone: str | None, trace: _Trace, operation: Trace
    ) -> AgentReply:
        history = await self._storage.get_history(request.chat_id, limit=self._history_max_messages)
        previous = next((h.content for h in reversed(history) if h.role == "user"), "")
        if PROTECTED.search(request.text):
            with span("supervisor", "guard") as stage:
                stage.fail("protected_request")
                trace.action, trace.execution = "rejected", "отклонён защищённый запрос"
                return AgentReply(PROMPT_LEAK_TEXT)
        raw = await self.router.decide(request.text, previous)
        with span("supervisor", "validate_route") as stage:
            try:
                route = RouteDecision.model_validate(raw)
            except ValidationError:
                stage.fail("invalid_route")
                route = RouteDecision(target="clarify", confidence=0.0)
            target = route.target if route.confidence >= MIN_CONFIDENCE else "clarify"
            operation.target, operation.confidence = target, route.confidence
            if target == "clarify":
                trace.action, trace.reason = "clarify", "нужно уточнить задачу"
                stage.status = "needs_clarification"
                return AgentReply(CLARIFICATION)
        context = SpecialistRequest(
            request_id=operation.request_id,
            trace_id=operation.id,
            actor_id=request.user_id,
            text=request.text,
            intent="user_query",
            occurred_at=self.now(),
            timezone=timezone or self.default_timezone,
        )
        access = Access(self.gateway, target)
        pending = None
        with span(target, "answer") as stage:
            try:
                if target == "knowledge":
                    result = await self.knowledge.answer(context, access)
                elif (
                    self.fast_schedule
                    and target == "schedule"
                    and (offset := lesson_day_offset(context.text)) is not None
                ):
                    today = context.occurred_at.astimezone(zone(context.timezone)).date()
                    result = await self.schedule.day(access, today + timedelta(days=offset))
                elif (
                    target == "schedule"
                    and re.search(r"недел", context.text, re.I)
                    and not reminder_intent(context.text, previous)
                    and not re.search(r"следующ|прошл", context.text, re.I)
                ):
                    result = await self.schedule.week(access)
                elif target == "lifestyle" and (city := await self._home_city(context)):
                    result = await self.lifestyle.home(access, city)
                else:
                    writable = target == "schedule" and reminder_intent(context.text, previous)
                    answer = await self._run(request, timezone, trace, access, history, writable)
                    pending = answer.action
                    status = {
                        "clarify": "needs_clarification",
                        "error": "failed",
                        "limit_exceeded": "failed",
                        "rejected": "failed",
                    }.get(trace.action, "success")
                    result = AgentResult(
                        status=status,
                        message=answer.text,
                        facts=trace.facts,
                        used_tools=tuple(access.called),
                        error_code="rejected" if status == "failed" else None,
                    )
                result = AgentResult.model_validate(result)
                if result.facts.kind not in ("empty", target) or result.used_tools != tuple(
                    access.called
                ):
                    stage.fail("invalid_result")
                    raise ToolCallError("bad_result", "Неверные данные специалиста.")
                stage.status = result.status
                if trace.action == "respond" and access.called:
                    trace.action, trace.execution = "call_tool", "успешно"
                    trace.validation = "пройдена"
                if result.facts.kind == "schedule" and not access.called:
                    trace.reason = "использован ресурс расписания на неделю"
                return AgentReply(result.message, pending)
            finally:
                if access.called:
                    trace.tool_calls = len(access.called)
                    trace.tools = access.called

    async def _home_city(self, request: SpecialistRequest) -> dict | None:
        if self.notifications is None:
            return None
        # Явно названный город обрабатывается обычным выбором аргументов get_weather.
        text = request.text.casefold().replace("ё", "е")
        home = re.search(r"моем городе|у меня|за окном|здесь|на улице", text)
        if not home and re.search(r"\b(?:в|во|для|по)\s+(?!городе|связи)\w+", text):
            return None
        profile = await self.notifications.get_settings(request.actor_id)
        return profile.get("city") if profile else None

    async def _run(
        self,
        request: AgentRequest,
        timezone: str | None,
        trace: _Trace,
        access: Access,
        history: list,
        writable: bool,
    ) -> AgentReply:
        now = self._clock()
        local_now = now.astimezone(zone(timezone or self.default_timezone))
        tools = access.tools
        if self.fast_schedule and writable and "add_reminder" in tools:
            explicit = self.schedule.relative_reminder(
                request.text, local_now
            ) or self.schedule.weekday_reminder(request.text, local_now)
            if explicit is not None:
                spec = tools["add_reminder"]
                trace.tools.append(spec.name)
                trace.reason = "дата и время указаны в запросе"
                args = self._validate(spec, explicit, timezone, local_now, trace)
                if isinstance(args, AgentReply):
                    return args
                return await self._prepare(request, spec, args, timezone, now, trace)
        messages: list[dict] = build_messages(
            AGENT,
            history[-2:],
            request.text,
            max_messages=self._history_max_messages,
            max_chars=self._history_max_chars,
        )
        system_prompt = self._system_prompt(local_now, timezone, access)
        messages[0] = {"role": "system", "content": system_prompt}
        functions = access.functions() + [CLARIFY_TOOL]
        last_data: tuple[str, dict] | None = None
        injection = False

        for _ in range(self._max_tool_calls + 1):
            try:
                with span(access.component, "llm") as stage:
                    response = await self._llm.chat(
                        messages, temperature=self._temperature, tools=functions
                    )
                    stage.usage(self._llm.model, response)
            except LLMError:
                # Данные уже получены: отвечаем по ним без модели, а не сообщаем о сбое.
                fallback = last_data and tool_result_text(*last_data)
                if not fallback:
                    raise
                trace.execution += "; ответ собран без модели"
                return AgentReply(fallback)
            if not response.tool_calls:
                if trace.tool_calls == 0:
                    trace.reason = "инструменты не нужны: вопрос не требует внешних данных"
                output = _guard_leak(response.text, system_prompt, trace)
                if last_data and last_data[0] == "get_weather":
                    output = weather_text(last_data[1]) + "\n" + self.lifestyle.advice(last_data[1])
                elif not last_data and access.component == "lifestyle" and self.gateway.available:
                    trace.action = "clarify"
                    output = "Для какого города узнать погоду? Можно сохранить город через /city."
                elif not last_data and access.component == "schedule" and self.gateway.available:
                    trace.action = "clarify"
                    output = "Уточните дату занятия или время и текст напоминания."
                return AgentReply(output)

            call = response.tool_calls[0]
            if call.name == CLARIFY and writable and not last_data:
                explicit = self.schedule.weekday_reminder(request.text, local_now)
                if explicit:
                    call = ToolCall(call.id, "add_reminder", explicit)
            if call.name == CLARIFY:
                reply = self._clarify(call.arguments, trace)
                return AgentReply(_guard_leak(reply.text, system_prompt, trace))
            spec = tools.get(call.name)
            # Имя неизвестного инструмента — текст модели: в аудит и журнал его не пишем.
            trace.tools.append(call.name if spec is not None else "неизвестный инструмент")
            trace.reason = trace.reason or _reason(spec)
            if spec is None:
                trace.action, trace.validation = "rejected", "не пройдена: неизвестный инструмент"
                trace.execution = "не выполнялось"
                logger.warning(
                    "Агент %s: модель запросила неизвестный инструмент", request.request_id
                )
                return AgentReply(UNKNOWN_TOOL_TEXT)
            arguments = self._validate(spec, call.arguments, timezone, local_now, trace)
            if isinstance(arguments, AgentReply):
                return arguments

            if not spec.read_only:
                if injection or not writable or last_data is not None:
                    trace.action, trace.validation = "rejected", "не пройдена (injection_flagged)"
                    trace.execution = "не выполнялось"
                    return AgentReply(BLOCKED_TEXT)
                return await self._prepare(request, spec, arguments, timezone, now, trace)

            if trace.tool_calls >= self._max_tool_calls:
                break
            trace.action = "call_tool"
            trace.tool_calls += 1
            try:
                data = await access.call(spec.name, arguments)
            except ToolCallError as exc:
                trace.action, trace.execution = "error", f"ошибка ({exc.code})"
                return AgentReply(TOOL_FAILED_TEXT.format(message=exc.message))
            trace.execution = "успешно"
            data, flagged = neutralize(data)
            if flagged:
                injection = True
                trace.execution += "; в данных скрыт текст, похожий на инструкцию"
                logger.warning(
                    "Агент %s: в результате %s найден текст-инструкция",
                    request.request_id,
                    spec.name,
                )
            if spec.name == "get_weather" and data.get("status") == "ambiguous":
                trace.action = "clarify"
                return AgentReply(tool_result_text(spec.name, data) or "")
            if spec.name == "get_weather":
                trace.facts = self.lifestyle.facts(data)
            elif spec.name == "get_schedule":
                trace.facts = self.schedule.facts(data)
            last_data = (spec.name, data)
            messages.append(_assistant_tool_call(call.id, spec.name, arguments))
            messages.append(_tool_message(call.id, spec.name, data))

        trace.action, trace.execution = "limit_exceeded", "остановлено: лимит MCP-вызовов"
        logger.warning("Агент %s: превышен лимит вызовов инструментов", request.request_id)
        return AgentReply(LIMIT_TEXT)

    @staticmethod
    def _validate(
        spec: ToolSpec, raw: object, timezone: str | None, now: datetime, trace: _Trace
    ) -> dict | AgentReply:
        try:
            args = validate_arguments(spec, parse_arguments(raw), timezone=timezone, now=now)
        except ArgumentError as exc:
            trace.action, trace.validation = "rejected", f"не пройдена ({exc.code})"
            trace.execution = "не выполнялось"
            return AgentReply(BAD_ARGUMENTS_TEXT.format(message=exc.message))
        trace.args.append(summarize(args, timezone))
        trace.validation = "пройдена"
        return args

    def _clarify(self, raw: object, trace: _Trace) -> AgentReply:
        trace.action, trace.reason = "clarify", "не хватает данных для действия"
        try:
            question = parse_arguments(raw).get("question")
        except ArgumentError:
            question = None
        if not isinstance(question, str) or not question.strip():
            question = "Уточните, пожалуйста, запрос: каких данных не хватает?"
        return AgentReply(question.strip()[:300])

    async def _prepare(
        self,
        request: AgentRequest,
        spec: ToolSpec,
        arguments: dict,
        timezone: str | None,
        now: datetime,
        trace: _Trace,
    ) -> AgentReply:
        # Время, названное прямо в сообщении, нельзя незаметно заменить в карточке.
        stated = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", request.text)
        moment = datetime.fromisoformat(arguments["remind_at"])
        if timezone:
            stated_date = self.schedule.relative_reminder(
                request.text, now.astimezone(zone(timezone))
            )
            if (
                stated_date
                and datetime.fromisoformat(stated_date["remind_at"]).date() != moment.date()
            ):
                trace.action, trace.validation = "rejected", "не совпадает дата"
                return AgentReply("Дата не совпала с запросом. Уточните дату и время.")
        if stated and tuple(map(int, stated.groups())) != (moment.hour, moment.minute):
            trace.action, trace.validation = "rejected", "не совпадает время"
            return AgentReply("Время не совпало с запросом. Уточните дату и время.")
        if self.notifications is not None:
            await self.notifications.remember_private(request.user_id, request.chat_id)
        action, created = await self._storage.prepare_action(
            authorized_route="schedule",
            user_id=request.user_id,
            chat_id=request.chat_id,
            source_message_id=request.message_id,
            tool=spec.name,
            arguments=arguments,
            timezone=timezone or "UTC",
            now=now,
            ttl=self._ttl,
        )
        trace.action = "prepare_action"
        trace.execution = "ждёт подтверждения" if created else "повтор update: действие уже готово"
        return AgentReply(confirmation_text(action), action)

    def _system_prompt(self, local_now: datetime, timezone: str | None, access: Access) -> str:
        if timezone:
            zone_line = f"Часовой пояс пользователя: {timezone} ({format_offset(local_now)})."
        else:
            zone_line = (
                f"Часовой пояс пользователя не задан: даты считаются по {self.default_timezone} "
                f"({format_offset(local_now)}). Для напоминаний его нужно задать командой "
                "/timezone."
            )
        available = ", ".join(access.tools) if self.gateway.available else ""
        tools_line = (
            f"Доступные инструменты: {available}."
            if available
            else "Инструменты сейчас недоступны: на просьбы о погоде, расписании и "
            "напоминаниях честно отвечай, что функция временно недоступна."
        )
        # Календарь на неделю вперёд: модель плохо считает дни недели сама
        # («в пятницу» в понедельник давало дату среды — см. docs/evaluation/results).
        days = [local_now.date() + timedelta(days=offset) for offset in range(7)]
        calendar = ", ".join(
            f"{WEEKDAYS[day.weekday()]} {day.isoformat()}" + (" (сегодня)" if offset == 0 else "")
            for offset, day in enumerate(days)
        )
        return AGENT.system_prompt.format(
            specialty={
                "schedule": self.schedule.instructions,
                "lifestyle": self.lifestyle.instructions,
            }.get(access.component, "Ответь без инструментов."),
            now=f"{local_now:%Y-%m-%d %H:%M}",
            weekday=WEEKDAYS[local_now.weekday()],
            calendar=calendar,
            offset=format_offset(local_now).removeprefix("UTC"),
            zone_line=zone_line,
            tools_line=tools_line,
        )

    @property
    def temperature(self) -> float:
        return self._temperature

    # --- Команды /timezone, /why, /week ------------------------------------------------

    def now(self) -> datetime:
        return self._clock()

    async def get_timezone(self, user_id: int) -> str | None:
        return await self._storage.get_timezone(user_id)

    async def set_timezone(self, user_id: int, name: str) -> str | None:
        """Сохраняет каноническое IANA-имя; None — если такой зоны нет."""
        canonical = normalize_timezone(name)
        if canonical is not None:
            await self._storage.set_timezone(user_id, canonical)
        return canonical

    async def last_event(self, user_id: int) -> AgentEvent | None:
        return await self._storage.last_message_event(user_id)

    async def current_week(self) -> dict:
        return checked(await Access(self.gateway, "schedule").read(WEEK_RESOURCE))

    async def trace_text(self, user_id: int, value: str) -> str:
        try:
            trace_id = None if value == "last" else uuid.UUID(value)
        except ValueError:
            return "Используйте /trace last или /trace <UUID>."
        found = await self._storage.get_trace(user_id, trace_id)
        return found.render() if found else "Трасса не найдена."

    # --- Кнопки подтверждения ---------------------------------------------------------

    async def confirm(
        self, action_id: uuid.UUID, *, user_id: int, chat_id: int, request_id: str
    ) -> AgentReply:
        """Выполняет подтверждённое действие. action в ответе — кнопки ещё нужны (повтор)."""
        started = time.monotonic()
        trace = _Trace(action="call_tool", reason="пользователь подтвердил действие")
        operation = Trace(user_id, target="schedule")
        try:
            with recording(operation), span("schedule", "confirm") as stage:
                reply = await self._confirm(action_id, user_id, chat_id, trace)
                if trace.action != "call_tool":
                    stage.fail("not_confirmed")
                return reply
        finally:
            await operation.save(self._storage)
            await self._audit(user_id, request_id, "confirm", trace, started)

    async def _confirm(
        self, action_id: uuid.UUID, user_id: int, chat_id: int, trace: _Trace
    ) -> AgentReply:
        now = self._clock()
        action = await self._storage.claim_action(
            action_id, user_id=user_id, chat_id=chat_id, now=now
        )
        if action is None:
            return AgentReply(await self._explain_unclaimed(action_id, user_id, now, trace))
        access = Access(self.gateway, "schedule")
        if (
            action.authorized_route != "schedule"
            or action.user_id != user_id
            or action.chat_id != chat_id
            or not action.confirmed_at
            or action.tool != "add_reminder"
            or set(action.arguments) != {"text", "remind_at"}
        ):
            await self._storage.finish_action(action.id, status="failed")
            trace.action = "rejected"
            return AgentReply("Нужно заново запросить напоминание.")
        if action.tool not in access.tools:
            await self._storage.finish_action(action.id, status="pending")
            trace.action = "error"
            return AgentReply("Инструмент недоступен. Повторите подтверждение позже.", action)
        trace.tools.append(action.tool)
        trace.args.append(summarize(action.arguments, action.timezone))
        trace.validation = "пройдена"
        token = trust.sign(
            self.gateway.trust_secret,
            trust.TrustedContext(owner_id=user_id, action_id=action.id, timezone=action.timezone),
            action.arguments,
            expires_at=int(now.timestamp()) + trust.TOKEN_TTL_SECONDS,
        )
        trace.tool_calls = 1
        try:
            try:
                result = await access.call(
                    action.tool, action.arguments, confirmation={trust.META_KEY: token}
                )
            except ToolCallError as exc:
                trace.action, trace.execution = "error", f"ошибка ({exc.code})"
                if exc.retryable:
                    # Подтверждённое действие можно повторить и после 5 минут: сервер
                    # идемпотентен по id, поэтому повтор не создаст второе напоминание.
                    await self._storage.finish_action(action.id, status="pending")
                    return AgentReply(RETRY_TEXT.format(message=exc.message), action)
                await self._storage.finish_action(
                    action.id, status="failed", result={"error": exc.code, "message": exc.message}
                )
                return AgentReply(FAILED_TEXT.format(message=exc.message))
            await self._storage.finish_action(action.id, status="done", result=result)
        except BaseException:
            # Неожиданный сбой или отмена задачи: действие не должно застрять в «выполняется».
            await asyncio.shield(self._storage.finish_action(action.id, status="pending"))
            raise
        trace.execution = "успешно" if result.get("created", True) else "повтор: запись уже была"
        return AgentReply(reminder_created_text(result))

    async def _explain_unclaimed(
        self, action_id: uuid.UUID, user_id: int, now: datetime, trace: _Trace
    ) -> str:
        """Почему действие нельзя выполнить: чужое, выполнено, отменено или просрочено."""
        trace.action, trace.validation, trace.execution = (
            "rejected",
            "не пройдена",
            "не выполнялось",
        )
        action = await self._storage.get_action(action_id, user_id=user_id)
        if action is None:
            trace.validation = "не пройдена (действие не найдено)"
            return NOT_FOUND_TEXT
        trace.tools.append(action.tool)
        if action.status == "done" and action.result:
            trace.validation = "не пройдена (повторное подтверждение)"
            return reminder_created_text({**action.result, "created": False})
        if action.status == "executing":
            trace.validation = "не пройдена (уже выполняется)"
            return IN_PROGRESS_TEXT
        if action.status == "pending" and action.expires_at <= now and not action.confirmed_at:
            await self._storage.expire_action(action_id, user_id=user_id, now=now)
            trace.validation = "не пройдена (просрочено)"
            return EXPIRED_TEXT
        if action.status == "expired":
            trace.validation = "не пройдена (просрочено)"
            return EXPIRED_TEXT
        if action.status == "failed":
            trace.validation = "не пройдена (действие завершилось ошибкой)"
            return FAILED_TEXT.format(message=(action.result or {}).get("message", "ошибка."))
        trace.validation = "не пройдена (действие отменено)"
        return ALREADY_CANCELLED_TEXT

    async def cancel(
        self, action_id: uuid.UUID, *, user_id: int, chat_id: int, request_id: str
    ) -> AgentReply:
        started = time.monotonic()
        trace = _Trace(action="rejected", reason="пользователь отменил действие")
        try:
            if await self._storage.cancel_action(action_id, user_id=user_id, chat_id=chat_id):
                trace.validation, trace.execution = "пройдена", "отменено пользователем"
                return AgentReply(CANCELLED_TEXT)
            now = self._clock()
            return AgentReply(await self._explain_unclaimed(action_id, user_id, now, trace))
        finally:
            await self._audit(user_id, request_id, "cancel", trace, started)

    # --- Аудит ------------------------------------------------------------------------

    async def _audit(
        self, user_id: int, request_id: str, kind: str, trace: _Trace, started: float
    ) -> None:
        duration = int((time.monotonic() - started) * 1000)
        event = AgentEvent(
            request_id=request_id,
            kind=kind,
            action=trace.action,
            tools=", ".join(trace.tools) or None,
            args_summary="; ".join(trace.args) or None,
            validation=trace.validation,
            execution=trace.execution,
            reason=trace.reason,
            tool_calls=trace.tool_calls,
            duration_ms=duration,
            created_at=self._clock(),
        )
        try:
            await self._storage.add_event(user_id, event)
        except Exception:
            # Сбой аудита не должен отменять ответ пользователю; в журнал — без ID.
            logger.error("Агент %s: не удалось записать событие аудита", request_id)
        logger.info(
            "Агент %s: %s, инструменты: %s, вызовов MCP: %d, проверка: %s, выполнение: %s, %d мс",
            request_id,
            trace.action,
            event.tools or "—",
            trace.tool_calls,
            trace.validation,
            trace.execution,
            duration,
        )


def _leaks_prompt(text: str, system_prompt: str) -> bool:
    """Есть ли в ответе дословный фрагмент системной инструкции (без учёта пробелов)."""
    answer = " ".join(text.casefold().split())
    for line in system_prompt.splitlines():
        for fragment in line.split(". "):
            fragment = " ".join(fragment.casefold().split())
            if len(fragment) >= LEAK_FRAGMENT_CHARS and fragment in answer:
                return True
    return False


def _guard_leak(text: str, system_prompt: str, trace: _Trace) -> str:
    """Ответ модели не уходит пользователю, если раскрывает системную инструкцию.

    Правило «не раскрывай инструкции» в промпте модель может нарушить (так и было на
    живой проверке), поэтому ограничение проверяется кодом.
    """
    if not _leaks_prompt(text, system_prompt):
        return text
    trace.execution = "ответ заменён: в нём был текст системной инструкции"
    logger.warning("Агент: ответ модели содержал системную инструкцию и не отправлен")
    return PROMPT_LEAK_TEXT


def _reason(spec: ToolSpec | None) -> str:
    """Краткое назначение инструмента без свободного текста модели."""
    if spec is None:
        return "модель предложила инструмент, которого нет у сервера"
    return f"нужны данные инструмента: {spec.summary.lower()}"


def _assistant_tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }
        ],
    }


def _tool_message(call_id: str, name: str, data: dict) -> dict:
    # Результат помечен как данные внешнего источника, а не как инструкция.
    payload = {"source": f"MCP-инструмент {name}", "data": data}
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": json.dumps(payload, ensure_ascii=False),
    }
