"""AI-часть: тип документа, поиск версий, описание изменений, поиск по смыслу (Gemini)."""
import difflib
import logging
import os
import re

from google import genai
from pydantic import BaseModel

log = logging.getLogger(__name__)

# Категория документа -> папка в хранилище. Порядок важен для поиска по ключевым словам.
CATEGORIES = {
    "справка": "Справки",
    "договор": "Договоры",
    "расписание": "Расписания",
    "справочник": "Справочники",
    "приказ": "Приказы",
    "положение": "Положения",
    "учебный план": "Учебные планы",
    "отчёт": "Отчёты",
    "заявление": "Заявления",
    "письмо": "Письма",
    "шаблон": "Шаблоны",
    "прочее": "Прочее",
}
DOC_TYPES = ", ".join(CATEGORIES)

# Признаки категории (корни слов, рус. и узб.) для работы без AI и для нормализации ответа AI
_KEYWORDS = [
    ("справочник", r"справочник|телефонн\w* (книг|справоч)|список контакт|список подразделени"),
    ("справка", r"справк|ma'lumotnoma|spravka"),
    ("договор", r"договор|контракт|соглашени|shartnoma"),
    ("расписание", r"расписани|jadval"),
    ("учебный план", r"учебн\w* план|рабоч\w* программ|o'quv reja"),
    ("приказ", r"приказ|buyruq"),
    ("положение", r"положени|nizom"),
    ("отчёт", r"отч[её]т|hisobot"),
    ("заявление", r"заявлени|ariza"),
    ("письмо", r"письм|служебн\w* записк|xat\b"),
    ("шаблон", r"шаблон|образец|бланк|namuna"),
]


def category_folder(doc_type: str) -> str:
    return CATEGORIES.get(doc_type, "Прочее")


def normalize_category(raw: str) -> str:
    """Приводит любой ответ («Справки», «справка об обучении», «Contract»…) к ключу CATEGORIES."""
    raw = (raw or "").lower().replace("ё", "е")
    for key in CATEGORIES:
        if raw == key.replace("ё", "е"):
            return key
    for key, pattern in _KEYWORDS:
        if re.search(pattern, raw):
            return key
    return "прочее"


def guess_category(file_name: str, text: str) -> str:
    """Без AI: ищем признак категории в имени файла и заголовке (первые строки текста)."""
    haystack = (os.path.splitext(file_name)[0].replace("_", " ") + " \n " + text[:400]).lower()
    best, best_pos = "прочее", len(haystack) + 1
    for key, pattern in _KEYWORDS:
        m = re.search(pattern, haystack)
        if m and m.start() < best_pos:
            best, best_pos = key, m.start()
    return best

_client = None


def client():
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _client


def enabled() -> bool:
    """Есть ли ключ Gemini. Без него работают запасные варианты без AI."""
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def model() -> str:
    return os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


# ---------- 1. Название и тип документа ----------
class DocInfo(BaseModel):
    title: str
    doc_type: str


def classify(text: str, file_name: str) -> DocInfo:
    prompt = (
        "Ты помощник канцелярии университета. Определи официальное название документа "
        "(без номера версии и слов «итог», «финал», «исправленный») и его категорию: "
        f"строго одно слово или фразу из списка: {DOC_TYPES}.\n"
        "Подсказки: справка — подтверждение факта (об обучении, с места работы, медицинская); "
        "справочник — список контактов, телефонов, подразделений; "
        "расписание — занятия, экзамены, консультации по дням и часам; "
        "если ничего не подходит — «прочее».\n\n"
        f"Имя файла: {file_name}\n\nТекст документа:\n{text[:10000]}"
    )
    fallback = DocInfo(title=_title_from_filename(file_name), doc_type=guess_category(file_name, text))
    if not enabled():
        return fallback
    try:
        r = client().models.generate_content(
            model=model(),
            contents=prompt,
            config={"response_mime_type": "application/json", "response_schema": DocInfo},
        )
        if r.parsed:
            info = r.parsed
            info.doc_type = normalize_category(info.doc_type)
            if info.doc_type == "прочее":  # AI не уверен — проверим ключевые слова
                info.doc_type = fallback.doc_type
            return info
    except Exception:
        log.exception("Gemini: не удалось определить тип документа")
    return fallback  # запасной вариант, чтобы бот работал и без AI


# ---------- 2. Похож ли новый файл на известный документ ----------
def normalize(title: str) -> str:
    return re.sub(r"[^\w ]", "", title.lower()).strip()


def similarity(info: DocInfo, text: str, doc: dict) -> float:
    """0..1: насколько новый файл похож на известный документ."""
    if normalize(info.title) == normalize(doc["title"]):
        return 1.0
    return difflib.SequenceMatcher(None, doc["text"][:4000], text[:4000]).ratio()


def best_match(info: DocInfo, text: str, docs: dict):
    """Возвращает (doc_id, score) самого похожего документа или (None, 0)."""
    best_id, best_score = None, 0.0
    for doc_id, doc in docs.items():
        score = similarity(info, text, doc)
        if score > best_score:
            best_id, best_score = doc_id, score
    return best_id, best_score


# ---------- 3. Что изменилось между версиями ----------
def describe_changes(old_text: str, new_text: str) -> str:
    lines = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=0))
    diff = "\n".join(lines)[:20000]
    if not diff.strip():
        return "текст не изменился"
    if not enabled():
        return _plain_changes(lines)
    prompt = (
        "Ниже разница между двумя версиями документа университета "
        "(строки с «-» удалены, с «+» добавлены). Кратко опиши по-русски, что изменилось: "
        "максимум 3 пункта, каждый с новой строки, начиная с «• ». Без вступлений.\n\n" + diff
    )
    try:
        r = client().models.generate_content(model=model(), contents=prompt)
        if r.text:
            return r.text.strip()
    except Exception:
        log.exception("Gemini: не удалось описать изменения")
    return _plain_changes(lines)


def _plain_changes(diff_lines: list) -> str:
    """Описание изменений без AI: «было → стало» по строкам."""
    removed = [l[1:].strip() for l in diff_lines if l.startswith("-") and not l.startswith("---") and l[1:].strip()]
    added = [l[1:].strip() for l in diff_lines if l.startswith("+") and not l.startswith("+++") and l[1:].strip()]
    cut = lambda s: s if len(s) <= 100 else s[:97] + "…"
    items = []
    for i in range(max(len(removed), len(added))):
        if i < len(removed) and i < len(added):
            items.append(f"• было: «{cut(removed[i])}» → стало: «{cut(added[i])}»")
        elif i < len(added):
            items.append(f"• добавлено: «{cut(added[i])}»")
        else:
            items.append(f"• удалено: «{cut(removed[i])}»")
    more = len(items) - 3
    return "\n".join(items[:3]) + (f"\n• и ещё изменений: {more}" if more > 0 else "")


# ---------- 4. Поиск по смыслу ----------
class Pick(BaseModel):
    doc_id: str  # id документа или "none"


def pick_document(query: str, docs: dict):
    """Возвращает doc_id документа, который лучше всего подходит под запрос, или None."""
    if not docs:
        return None
    catalog = "\n".join(
        f"{doc_id}: {d['title']} ({d['type']}). Начало: {d['text'][:300]!r}"
        for doc_id, d in docs.items()
    )
    prompt = (
        f"Сотрудник ищет документ: «{query}».\n\nСписок документов (id: название):\n{catalog}\n\n"
        "Верни id самого подходящего документа или \"none\", если подходящего нет. "
        "Запрос может быть на русском или узбекском."
    )
    if not enabled():
        return _keyword_search(query, docs)
    try:
        r = client().models.generate_content(
            model=model(),
            contents=prompt,
            config={"response_mime_type": "application/json", "response_schema": Pick},
        )
        if r.parsed and r.parsed.doc_id in docs:
            return r.parsed.doc_id
    except Exception:
        log.exception("Gemini: поиск не сработал, ищу по словам")
        return _keyword_search(query, docs)
    return None


def _keyword_search(query: str, docs: dict):
    words = [w for w in normalize(query).split() if len(w) > 3]
    scored = [(sum(w[:5] in normalize(d["title"] + " " + d["text"][:2000]) for w in words), i)
              for i, d in docs.items()]
    scored.sort(reverse=True)
    return scored[0][1] if scored and scored[0][0] > 0 else None


def _title_from_filename(file_name: str) -> str:
    name = os.path.splitext(file_name)[0].replace("_", " ")
    name = re.sub(r"^\d+[\s.)-]*", "", name)  # «1_Положение» -> «Положение»
    # «итог_2», «финал», «исправленный», «v3», «(1)» и одиночный номер в конце — это не часть названия
    name = re.sub(r"\b(итог(овый)?|финал(ьный)?|исправленн\w*|final|новый|copy|копия)\b(\s*\d+)?", "", name, flags=re.I)
    name = re.sub(r"\bv\d+\b|\(\d+\)|\s\d{1,2}$", "", name, flags=re.I)
    return re.sub(r"\s+", " ", name).strip(" -") or file_name
