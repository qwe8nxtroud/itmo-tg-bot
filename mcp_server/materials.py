"""Поиск по фиксированному корпусу учебных материалов."""

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from mcp_server.errors import ToolFailure

CORPUS = Path(__file__).resolve().parent.parent / "data" / "materials.json"


class DocumentInfo(BaseModel):
    document_id: str
    title: str
    source: str


class Material(DocumentInfo):
    text: str


class MaterialMatch(DocumentInfo):
    excerpt: str


class MaterialSearch(BaseModel):
    matches: list[MaterialMatch] = Field(default_factory=list)


class MaterialCatalog(BaseModel):
    documents: list[DocumentInfo]


def load_materials() -> list[Material]:
    try:
        # Путь постоянный и никогда не формируется из аргументов инструмента.
        data = json.loads(CORPUS.read_text(encoding="utf-8-sig"))
        return [Material.model_validate(item) for item in data]
    except (OSError, ValueError, TypeError):
        raise ToolFailure("materials_unavailable", "Учебные материалы недоступны.") from None


def catalog() -> MaterialCatalog:
    return MaterialCatalog(
        documents=[DocumentInfo(**m.model_dump(exclude={"text"})) for m in load_materials()]
    )


# Слова о форме запроса не должны сами по себе давать совпадение по теме.
_STOP = {
    "матер",
    "учебн",
    "консп",
    "докум",
    "объяс",
    "найди",
    "какие",
    "какой",
    "такое",
    "прави",
    "расск",
    "опред",
    "тему",
    "какая",
    "соста",
    "кратк",
    "что",
    "как",
    "для",
    "или",
    "покаж",
    "есть",
    "про",
    "что-то",
    "относ",
    "назна",
    "инфор",
    "это",
    "мне",
}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-zа-я0-9]{3,}", text.casefold().replace("ё", "е")))


def search(query: str, limit: int = 5) -> MaterialSearch:
    words = {w[:5] for w in _words(query)} - _STOP
    scored = []
    for material in load_materials():
        # Учитываем основы слов для русских падежей.
        title = {word[:5] for word in _words(material.title)}
        body = {word[:5] for word in _words(material.text)}
        score = 3 * len(words & title) + len(words & body)
        if score:
            scored.append((score, material))
    scored.sort(key=lambda pair: (-pair[0], pair[1].document_id))
    return MaterialSearch(
        matches=[
            MaterialMatch(**m.model_dump(exclude={"text"}), excerpt=m.text[:600])
            for _, m in scored[: max(1, min(limit, 5))]
        ]
    )
