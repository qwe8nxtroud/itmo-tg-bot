"""Двухэтапный выбор города. Геокодер доступен только явной команде пользователя."""

from datetime import UTC, datetime
from uuid import UUID

from app.notification_store import NotificationStore
from mcp_server.errors import ToolFailure
from mcp_server.weather import resolve_city


class CityError(Exception):
    pass


async def propose(store: NotificationStore, user: int, query: str) -> tuple[dict, UUID]:
    if not query or len(query) > 160:
        raise CityError("Укажите город и страну. Например, /city Санкт-Петербург, Россия")
    try:
        city = await resolve_city(query)
    except ToolFailure as exc:
        raise CityError(f"Не удалось найти город. {exc.message}") from None
    token = await store.propose_city(user, city, datetime.now(UTC))
    return city, token


async def confirm(store: NotificationStore, user: int, token: UUID) -> bool:
    proposal = await store.city_proposal(user, token, datetime.now(UTC))
    if proposal is None:
        return False
    query = ", ".join(str(proposal[k]) for k in ("name", "region", "country") if proposal[k])
    try:
        resolved = await resolve_city(query)
    except ToolFailure:
        raise CityError("Не удалось подтвердить город. Попробуйте ещё раз.") from None
    return await store.confirm_city(user, token, datetime.now(UTC), resolved)
