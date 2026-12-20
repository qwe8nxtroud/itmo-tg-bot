"""Специалисты. Для сводки используются только чтения без участия языковой модели."""

import re
from datetime import date, datetime, timedelta

from app.access import CATALOG, WEEK, Access
from app.contracts import (
    AgentResult,
    KnowledgeFacts,
    ScheduleFacts,
    SpecialistRequest,
    WeatherFacts,
)
from app.mcp_client import ToolCallError
from app.presenters import schedule_text, weather_text, week_text
from app.routing import RELATIVE_DAYS
from app.tool_args import neutralize

BASE = "https://github.com/qwe8nxtroud/itmo-tg-bot/blob/lab3/"


def checked(data: dict) -> dict:
    clean, flagged = neutralize(data)
    if flagged:
        raise ToolCallError("unsafe_data", "Данные отклонены из-за посторонних инструкций.")
    return clean


class ScheduleAgent:
    name = "schedule"
    instructions = (
        "Работай только с занятиями и напоминаниями. Для расписания вызови get_schedule. "
        "Предлагай add_reminder только по явной просьбе пользователя и с точным временем."
    )

    @staticmethod
    def relative_reminder(text: str, now: datetime) -> dict | None:
        """Разбираем явные дату и время из сообщения пользователя в его зоне."""
        match = re.fullmatch(
            r"напомни(?:те)?\s+(?:мне\s+)?(сегодня|завтра|послезавтра)\s+"
            r"(?:в\s+)?([01]?\d|2[0-3]):([0-5]\d)\s+(.+)",
            text.strip(),
            re.I,
        )
        if not match:
            return None
        day, hour, minute, body = match.groups()
        if re.search(r"\d+:\d+|\b(?:сегодня|завтра|послезавтра|напомни(?:те)?)\b", body, re.I):
            return None
        when = (now + timedelta(days=RELATIVE_DAYS[day.lower()])).replace(
            hour=int(hour), minute=int(minute), second=0, microsecond=0
        )
        return {"text": body.rstrip("."), "remind_at": when.isoformat()}

    @staticmethod
    def weekday_reminder(text: str, now: datetime) -> dict | None:
        """Однозначное «напомни в <день недели> в ЧЧ:ММ <текст>» при лишнем уточнении."""
        match = re.fullmatch(
            r"напомни(?:те)?\s+(?:мне\s+)?во?\s+(\w+)\s+в\s+([01]?\d|2[0-3]):([0-5]\d)"
            r"\s+(.+)",
            text.strip(),
            re.I,
        )
        if not match:
            return None
        days = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")
        day, hour, minute, body = match.groups()
        if day.lower() not in days or re.search(r"\d+:\d+", body):
            return None
        delta = (days.index(day.lower()) - now.weekday()) % 7
        when = (now + timedelta(days=delta)).replace(
            hour=int(hour), minute=int(minute), second=0, microsecond=0
        )
        return {"text": body.rstrip("."), "remind_at": when.isoformat()}

    @staticmethod
    def facts(data: dict) -> ScheduleFacts:
        return ScheduleFacts(date=data["date"], lesson_count=len(data["lessons"]))

    async def day(self, access: Access, day: date) -> AgentResult:
        data = checked(await access.call("get_schedule", {"date": day.isoformat()}))
        return AgentResult(
            status="success",
            message=schedule_text(data),
            facts=self.facts(data),
            used_tools=tuple(access.called),
        )

    async def week(self, access: Access) -> AgentResult:
        data = checked(await access.read(WEEK))
        return AgentResult(
            status="success",
            message=week_text(data),
            facts=ScheduleFacts(
                date=data["week_start"], lesson_count=sum(len(d["lessons"]) for d in data["days"])
            ),
        )


class KnowledgeAgent:
    name = "knowledge"

    async def answer(self, request: SpecialistRequest, access: Access) -> AgentResult:
        # Каталог входит только в контекст поиска. Совпадение ID и источника обязательно.
        docs = checked(await access.read(CATALOG))["documents"]
        focus = request.intent == "daily_briefing"
        query = request.text[:500]
        if focus and docs:
            day = request.occurred_at.date().toordinal()
            query = docs[day % len(docs)]["title"]
        items = []
        if docs:
            data = checked(await access.call("search_materials", {"query": query, "limit": 1}))
            catalog = {(d["document_id"], d["source"]) for d in docs}
            for hit in data["matches"]:
                if (hit["document_id"], hit["source"]) not in catalog:
                    raise ToolCallError("unknown_source", "Документ отсутствует в каталоге.")
                if not hit["source"].startswith("docs/labs-guide.md#"):
                    raise ToolCallError("unknown_source", "Неизвестный источник материала.")
                items.append(hit)
        if not items:
            return AgentResult(
                status="not_found",
                message="В учебных материалах нет ответа.",
                used_tools=tuple(access.called),
            )
        hit = items[0]
        body = hit["excerpt"].split(". ")[0].rstrip(".") + "." if focus else hit["excerpt"]
        if focus:
            body = f"Повторите тему «{hit['title']}». {body}"
        link = BASE + hit["source"]
        return AgentResult(
            status="success",
            message=f"{body}\nИсточник — {hit['title']}\n{link}",
            facts=KnowledgeFacts(sources=(link,)),
            used_tools=tuple(access.called),
        )


class LifestyleAgent:
    name = "lifestyle"
    instructions = (
        "Узнай текущую погоду через get_weather. Объясни, как температура, ветер и осадки "
        "влияют на планы. Если город не указан, запроси город через ask_clarification."
    )

    @staticmethod
    def facts(data: dict) -> WeatherFacts:
        current = data["current"]
        return WeatherFacts(
            temperature_c=current["temperature_c"],
            wind_speed=current["wind_speed"],
            condition=current["condition"],
        )

    @staticmethod
    def advice(data: dict) -> str:
        current = data["current"]
        advice = []
        if current["condition_code"] >= 51:
            advice.append("Из-за осадков пригодится непромокаемая куртка.")
        else:
            advice.append("Сейчас осадков нет. Перед выходом проверьте прогноз дождя.")
        if current["wind_speed"] >= 8:
            advice.append("При таком ветре лучше надеть ветровку.")
        if current["temperature_c"] < 10:
            advice.append("На улице прохладно, оденьтесь теплее.")
        elif current["temperature_c"] >= 25:
            advice.append("В жару возьмите с собой воду.")
        else:
            advice.append("Подойдёт лёгкая куртка, которую можно снять.")
        return " ".join(advice)

    async def home(self, access: Access, city: dict) -> AgentResult:
        data = checked(
            await access.call(
                "get_weather",
                {
                    "city": city["name"],
                    "latitude": city["latitude"],
                    "longitude": city["longitude"],
                },
            )
        )
        data["location"]["country"] = city["country"]
        return AgentResult(
            status="success",
            message=weather_text(data) + "\n" + self.advice(data),
            facts=self.facts(data),
            used_tools=tuple(access.called),
        )
