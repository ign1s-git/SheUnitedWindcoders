"""Hujjat AI: бот, который знает, какая версия документа последняя.

Всё управление — кнопками в личке с ботом:
  📂 Мои документы  → папки (чаты/группы/каналы) → категории → документы → карточка документа
                       (скачать / открыть, утвердить, история, удалить)
  🔎 Найти          → поиск по смыслу
  📄 Загрузить      → отправить PDF/DOCX боту
  ➕ Группа / канал → добавить бота; кто добавил — владелец
  👥 Согласующие    → назначить, кто может утверждать и удалять
  🔐 Юзербот        → импорт истории чатов (userbot.py)

В группах и каналах бот молчит: всё приходит владельцу и согласующим в личку.
"""
import asyncio
import logging
import os
import re
import uuid
from html import escape as e

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, ChatMemberUpdated, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, User)
from dotenv import load_dotenv

load_dotenv()

import ai  # noqa: E402  (нужны переменные из .env)
from backend import make_drive, registry_path  # noqa: E402
from extract import is_supported  # noqa: E402
from pipeline import Outcome, Pipeline  # noqa: E402
from storage import Storage  # noqa: E402

logging.basicConfig(level=logging.INFO)

if not os.environ.get("BOT_TOKEN"):
    raise SystemExit("❌ Не задан BOT_TOKEN в .env (токен от @BotFather)")

APPROVERS = {int(x) for x in os.environ.get("APPROVERS", "").replace(" ", "").split(",") if x}  # супер-админы

bot = Bot(os.environ["BOT_TOKEN"],
          default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
dp = Dispatcher()
db = Storage(registry_path())
pipe = Pipeline(db, make_drive(), os.environ.get("DRIVE_FOLDER_NAME", "Hujjat AI"))
os.makedirs("files", exist_ok=True)
LOCAL = getattr(pipe.drive, "is_local", False)  # локальное хранилище: файлы отдаёт сам бот

BOT_USERNAME = ""             # заполняется при запуске
BOT_SEES_ALL = True           # режим приватности выключен: бот видит файлы в группах и без прав админа
pending: dict = {}            # файлы, по которым бот ждёт ответа «это новая версия?»
awaiting_admin: dict = {}     # user_id -> chat_id, для которого ждём @username/ID согласующего
awaiting_search: set = set()  # user_id, от которых ждём поисковый запрос

CAT_KEYS = list(ai.CATEGORIES)  # индекс категории используется в callback_data (кириллица слишком длинная)
MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}

private = F.chat.type == ChatType.PRIVATE
in_group = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})

# ---------- кнопки главного меню ----------
BTN_DOCS = "📂 Мои документы"
BTN_FIND = "🔎 Найти"
BTN_UPLOAD = "📄 Загрузить"
BTN_ADD = "➕ Группа / канал"
BTN_ADMINS = "👥 Согласующие"
BTN_USERBOT = "🔐 Юзербот"


def main_kb() -> ReplyKeyboardMarkup:
    rows = [[BTN_DOCS, BTN_FIND], [BTN_UPLOAD, BTN_ADD], [BTN_ADMINS, BTN_USERBOT]]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows],
        resize_keyboard=True, is_persistent=True,
        input_field_placeholder="Отправьте PDF/DOCX или выберите действие",
    )


def btn(text: str, data: str = None, url: str = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url) if url else InlineKeyboardButton(text=text, callback_data=data)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


# ======================= вспомогательное =======================
def user_dict(u: User) -> dict:
    return {"id": u.id, "name": u.full_name, "username": (u.username or "").lower() or None}


def who(person: dict) -> str:
    if not person:
        return "не указан"
    name = e(person.get("name") or "")
    if person.get("username"):
        return f"{name} (@{e(person['username'])})".strip()
    return f"{name} (ID {person['id']})".strip() if person.get("id") else name


def is_manager(group: dict, u: User) -> bool:
    """Владелец чата или назначенный им согласующий."""
    if not group:
        return False
    if (group.get("owner") or {}).get("id") == u.id:
        return True
    username = (u.username or "").lower()
    return any((a["id"] and a["id"] == u.id) or (username and a["username"] == username) for a in group["admins"])


def can_manage(u: User, chat_id) -> bool:
    """Утверждать и удалять могут владелец, согласующие и супер-админы."""
    return u.id in APPROVERS or is_manager(db.group(chat_id), u)


def can_delete_group(u: User, g: dict) -> bool:
    """Удалить группу целиком может только её владелец или супер-админ."""
    return u.id in APPROVERS or (g.get("owner") or {}).get("id") == u.id


async def has_access(u: User, chat_id, g: dict) -> bool:
    """Видеть папку может владелец/согласующий или участник этой группы/канала."""
    if g["kind"] == "private":
        return int(chat_id) == u.id or u.id in APPROVERS
    if u.id in APPROVERS or is_manager(g, u):
        return True
    try:
        member = await bot.get_chat_member(int(chat_id), u.id)
        return member.status in MEMBER_STATUSES
    except (TelegramBadRequest, TelegramForbiddenError):
        return False


async def my_folders(u: User) -> dict:
    return {cid: g for cid, g in db.groups.items() if await has_access(u, cid, g)}


def parse_person(text: str):
    """'@ivanova', 'ivanova', 't.me/ivanova' или '123456789' -> (id, username)."""
    token = (text or "").strip().split()[0] if (text or "").strip() else ""
    token = re.sub(r"^(https?://)?t\.me/", "", token)
    if token.lstrip("-").isdigit():
        return int(token), None
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", token):
        return None, token.lstrip("@")
    return None, None


async def ensure_chat(m: Message) -> dict:
    """Регистрирует чат, если бот его ещё не знает (например, был в группе до обновления)."""
    g = db.group(m.chat.id)
    if g:
        return g
    if m.chat.type == ChatType.PRIVATE:
        return db.register_group(m.chat.id, f"Личные: {m.from_user.full_name}", "private",
                                 owner=user_dict(m.from_user))
    owner = None
    try:  # владельцем считаем создателя группы
        for member in await bot.get_chat_administrators(m.chat.id):
            if member.status == "creator":
                owner = user_dict(member.user)
    except TelegramBadRequest:
        pass
    default = "Канал" if m.chat.type == ChatType.CHANNEL else "Группа"
    return db.register_group(m.chat.id, m.chat.title or default, m.chat.type, owner=owner)


def folder_icon(g: dict) -> str:
    return {"private": "👤", "channel": "📢"}.get(g["kind"], "👥")


def folder_title(g: dict) -> str:
    return "Личные" if g["kind"] == "private" else g["title"]


def cat_key(d: dict) -> str:
    return d["type"] if d["type"] in ai.CATEGORIES else "прочее"


def where(d: dict) -> str:
    """Ссылка на Google Drive или пометка о локальном хранении."""
    return d["link"] or "📁 хранится локально"


async def say(m: Message, text: str, reply_markup=None):
    """Ответ на команду. В личке: как обычно. Из группы/канала: в личку тому, кто спросил,
    чтобы бот ничего не писал в общий чат."""
    if m.chat.type == ChatType.PRIVATE:
        return await m.answer(text, reply_markup=reply_markup)
    if not m.from_user:
        return
    icon = "📢" if m.chat.type == ChatType.CHANNEL else "👥"
    try:
        await bot.send_message(m.from_user.id, f"{icon} <b>{e(m.chat.title or '')}</b>\n\n{text}",
                               reply_markup=reply_markup)
    except (TelegramForbiddenError, TelegramBadRequest):
        logging.info("Не могу ответить %s в личку: он ещё не писал боту /start", m.from_user.id)


async def show(c: CallbackQuery, text: str, markup=None):
    """Перерисовать текущее сообщение (навигация без засорения чата)."""
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as ex:
        if "not modified" not in str(ex):
            await c.message.answer(text, reply_markup=markup)


# ======================= экраны «Мои документы» =======================
async def screen_folders(u: User):
    folders = await my_folders(u)
    if not folders:
        return ("📂 У вас пока нет папок.\n\nОтправьте мне PDF/DOCX или добавьте меня в группу/канал "
                f"кнопкой «{BTN_ADD}».", None)
    docs = db.docs
    count = {}
    for d in docs.values():
        count[str(d["chat_id"])] = count.get(str(d["chat_id"]), 0) + 1
    ordered = sorted(folders.items(), key=lambda kv: (kv[1]["kind"] != "private", folder_title(kv[1]).lower()))
    rows = [[btn(f"{folder_icon(g)} {folder_title(g)[:40]} · {count.get(cid, 0)}", f"f:{cid}")] for cid, g in ordered]
    return "📂 <b>Ваши папки</b>\nВыберите чат, группу или канал:", kb(rows)


def group_kind_word(g: dict) -> str:
    return {"private": "папку", "channel": "канал"}.get(g["kind"], "группу")


def screen_categories(cid: str, g: dict, u: User):
    docs = [d for d in db.docs.values() if str(d["chat_id"]) == cid]
    head = f"{folder_icon(g)} <b>{e(folder_title(g))}</b>"
    back = [btn("⬅️ Все папки", "home")]
    delete = [btn(f"🗑 Удалить {group_kind_word(g)}", f"gx:{cid}")] if can_delete_group(u, g) else None
    if not docs:
        return f"{head}\n\nВ этой папке пока нет документов.", kb([delete, back])
    count = {}
    for d in docs:
        count[cat_key(d)] = count.get(cat_key(d), 0) + 1
    rows = [[btn(f"📁 {ai.CATEGORIES[key]} · {count[key]}", f"c:{cid}:{i}")]
            for i, key in enumerate(CAT_KEYS) if key in count]
    return f"{head}\nВыберите категорию:", kb(rows + [delete, back])


def screen_docs(cid: str, g: dict, idx: int):
    key = CAT_KEYS[idx]
    docs = [(doc_id, d) for doc_id, d in db.docs.items() if str(d["chat_id"]) == cid and cat_key(d) == key]
    head = f"{folder_icon(g)} {e(folder_title(g))} / 📁 <b>{ai.CATEGORIES[key]}</b>"
    back = [btn("⬅️ Категории", f"f:{cid}")]
    if not docs:
        return f"{head}\n\nДокументов не осталось.", kb([back])
    rows = [[btn(f"{'✅' if d['status'] == 'утверждён' else '📝'} {d['title'][:40]} · v{d['version']}", f"d:{doc_id}")]
            for doc_id, d in sorted(docs, key=lambda x: x[1]["title"].lower())]
    return f"{head}\nВыберите документ:", kb(rows + [back])


def screen_doc(doc_id: str, u: User):
    d = db.get(doc_id)
    if not d:
        return "🗑 Документ удалён.", kb([[btn("📂 Мои документы", "home")]])
    g = db.group(d["chat_id"]) or {"kind": "group", "title": "?"}
    last = d["history"][-1]
    if d["status"] == "утверждён":
        status = f"✅ утверждён: {e(last.get('approved_by', ''))}, {last.get('approved_at', '')}"
    else:
        status = "📝 черновик"
    text = (f"📄 <b>{e(d['title'])}</b>\n"
            f"{folder_icon(g)} {e(folder_title(g))} / 📁 {ai.category_folder(d['type'])}\n\n"
            f"Версия {d['version']} · {status}\n"
            f"Изменено: {last['date']} · {e(last['author'])}")
    if d["version"] > 1:
        text += f"\n\nЧто изменилось в v{d['version']}:\n{e(last['changes'])}"

    manage = can_manage(u, d["chat_id"])
    open_btn = btn("📎 Скачать", f"dl:{doc_id}") if LOCAL else (
        btn("🔗 Открыть в Google Drive", url=d["link"]) if d.get("link") else None)
    rows = [
        [btn("✅ Утвердить", f"a:{doc_id}:{d['version']}")] if manage and d["status"] != "утверждён" else None,
        [open_btn] if open_btn else None,
        [btn("🕓 История", f"h:{doc_id}")] + ([btn("🗑 Удалить", f"x:{doc_id}")] if manage else []),
        [btn("⬅️ Назад", f"c:{d['chat_id']}:{CAT_KEYS.index(cat_key(d))}")],
    ]
    return text, kb(rows)


def doc_card_btn(doc_id: str) -> list:
    return [btn("📂 Открыть карточку документа", f"d:{doc_id}")]


# ======================= ответы на загрузку документа =======================
def approve_kb(doc_id: str, version: int) -> InlineKeyboardMarkup:
    return kb([
        [btn("✅ Утвердить", f"ok:{doc_id}:{version}")],
        [btn("📎 Скачать", f"dl:{doc_id}")] if LOCAL else None,
        doc_card_btn(doc_id),
    ])


def info_kb(doc_id: str) -> InlineKeyboardMarkup:
    return kb([[btn("📎 Скачать актуальную", f"dl:{doc_id}")] if LOCAL else None, doc_card_btn(doc_id)])


def render(o: Outcome):
    """Текст ответа и клавиатура для результата обработки."""
    d = o.doc
    if o.kind == "new":
        return (f"📄 <b>{e(d['title'])}</b>\n📁 {ai.category_folder(d['type'])} · версия 1 · черновик\n{where(d)}",
                approve_kb(o.doc_id, 1))
    if o.kind == "version":
        return (f"🔄 <b>{e(d['title'])}</b>: новая версия {d['version']} · черновик\n"
                f"Что изменилось:\n{e(o.changes)}\n{where(d)}", approve_kb(o.doc_id, d["version"]))
    if o.kind == "outdated":
        return (f"⚠️ Это <b>устаревшая</b> версия {o.old_version} документа <b>{e(d['title'])}</b>.\n"
                f"Актуальная: версия {d['version']} · {d['status']}\n{where(d)}", info_kb(o.doc_id))
    if o.kind == "duplicate":
        return (f"♻️ Этот файл уже есть: <b>{e(d['title'])}</b>, версия {d['version']}\n{where(d)}",
                info_kb(o.doc_id))
    return "⚠️ Не смог прочитать текст (возможно, это скан). Поддержку сканов добавим позже.", None


# ======================= тексты =======================
UPLOAD_TEXT = (
    "📄 <b>Загрузка документа</b>\n\n"
    "Отправьте сюда PDF или DOCX. Я:\n"
    "• разложу его по папке нужной категории (справки, договоры, расписания…);\n"
    "• сам пойму, новый это документ или новая версия уже известного;\n"
    "• опишу, что изменилось, и дам кнопку «Утвердить»."
)

ADD_TEXT = (
    "➕ <b>Добавить в группу или канал</b>\n\n"
    "Нажмите кнопку и выберите группу или канал."
)

USERBOT_TEXT = (
    "🔐 <b>Юзербот: импорт истории чатов</b>\n\n"
    "Обычный бот видит только новые сообщения. Юзербот входит в <b>ваш</b> аккаунт Telegram, "
    "забирает документы из истории выбранных чатов, раскладывает их по папкам и дальше "
    "следит за новыми.\n\n"
    "Как запустить (на компьютере, где лежит проект):\n"
    "1. Получите api_id и api_hash на my.telegram.org → API development tools.\n"
    "2. Впишите их в .env (TG_API_ID, TG_API_HASH).\n"
    "3. Запустите <code>python userbot.py</code>, введите номер телефона и код "
    "<b>в консоли</b> (не пересылайте код в Telegram: Telegram заблокирует вход).\n"
    "4. Выберите чаты для импорта.\n\n"
    "🔒 Файл сессии <code>userbot.session</code> даёт полный доступ к аккаунту: не передавайте его никому."
)


def add_kb() -> InlineKeyboardMarkup:
    return kb([
        [btn("👥 Выбрать группу", url=f"https://t.me/{BOT_USERNAME}?startgroup=true")],
        [btn("📢 Выбрать канал", url=f"https://t.me/{BOT_USERNAME}?startchannel&admin=post_messages")],
    ])


def admins_text(g: dict) -> str:
    lines = [f"👑 Владелец: {who(g.get('owner'))}"]
    for a in g["admins"]:
        lines.append(f"✅ {who(a)}" if a.get("name") else f"✅ @{e(a['username'])}" if a["username"] else f"✅ ID {a['id']}")
    if not g["admins"]:
        lines.append("Согласующих пока нет.")
    return "\n".join(lines)


# ======================= действия главного меню =======================
async def act_docs(m: Message):
    text, markup = await screen_folders(m.from_user)
    await say(m, text, reply_markup=markup)


async def act_find(m: Message):
    awaiting_search.add(m.from_user.id)
    await say(m, "🔎 Напишите, что ищете. Например: <i>положение о стипендиях</i>, "
                 "<i>договор аренды</i> или <i>stipendiya haqida nizom</i>.")


async def act_upload(m: Message):
    await say(m, UPLOAD_TEXT)


async def act_add(m: Message):
    await say(m, ADD_TEXT, reply_markup=add_kb())


async def act_admins(m: Message):
    owned = {cid: g for cid, g in db.groups.items()
             if g["kind"] != "private" and (g.get("owner") or {}).get("id") == m.from_user.id}
    if not owned:
        return await say(m, f"Вы пока не владелец ни одной группы или канала.\nДобавьте меня кнопкой «{BTN_ADD}».")
    rows = [[btn(f"{folder_icon(g)} {g['title'][:40]} · согласующих: {len(g['admins'])}", f"sa:{cid}")]
            for cid, g in owned.items()]
    await say(m, "👥 <b>Согласующие</b> могут утверждать и удалять документы.\nВыберите группу или канал:",
              reply_markup=kb(rows))


async def act_userbot(m: Message):
    status = "🟢 сессия юзербота уже создана" if os.path.exists("userbot.session") else "⚪ юзербот ещё не запускался"
    await say(m, f"{USERBOT_TEXT}\n\nСтатус: {status}")


MENU = {BTN_DOCS: act_docs, BTN_FIND: act_find, BTN_UPLOAD: act_upload,
        BTN_ADD: act_add, BTN_ADMINS: act_admins, BTN_USERBOT: act_userbot}


async def do_search(m: Message, query: str):
    if m.chat.type == ChatType.PRIVATE:
        folders = await my_folders(m.from_user)
        docs = {k: d for k, d in db.docs.items() if str(d["chat_id"]) in folders}
    else:
        docs = {k: d for k, d in db.docs.items() if d["chat_id"] == m.chat.id}
    doc_id = await asyncio.to_thread(ai.pick_document, query, docs) if docs else None
    if not doc_id:
        return await say(m, f"🔎 По запросу «{e(query)}» ничего не нашёл 🤷")
    text, markup = screen_doc(doc_id, m.from_user)
    await say(m, "🔎 Нашёл:\n\n" + text, reply_markup=markup)


# ======================= /start и текст в личке =======================
@dp.message(CommandStart(), private)
@dp.message(Command("help", "menu"), private)
async def on_start(m: Message):
    await ensure_chat(m)
    await m.answer(
        "👋 Я <b>Hujjat AI</b>: слежу, какая версия документа последняя, и раскладываю документы по папкам.\n\n"
        "Отправьте мне PDF/DOCX или выберите действие на клавиатуре 👇",
        reply_markup=main_kb(),
    )


@dp.message(Command("done", "skip"), private)
async def on_done(m: Message):
    chat_id = awaiting_admin.pop(m.from_user.id, None)
    g = db.group(chat_id) if chat_id else None
    text = f"Готово. Согласующие <b>{e(g['title'])}</b>:\n{admins_text(g)}" if g else "Готово."
    await m.answer(text, reply_markup=main_kb())


@dp.message(private, F.text, ~F.text.startswith("/"))
async def on_private_text(m: Message):
    uid = m.from_user.id
    action = MENU.get(m.text)
    if action:  # нажата кнопка главного меню: отменяем незаконченный ввод
        awaiting_search.discard(uid)
        awaiting_admin.pop(uid, None)
        return await action(m)

    if uid in awaiting_admin:
        chat_id = awaiting_admin[uid]
        user_id, username = parse_person(m.text)
        if not (user_id or username):
            return await m.answer("Не понял. Введите @username (например, @ivanova) или числовой ID.",
                                  reply_markup=kb([[btn("✔️ Готово", "sadone")]]))
        added = db.add_admin(chat_id, user_id=user_id, username=username)
        label = f"@{e(username)}" if username else f"ID {user_id}"
        return await m.answer(f"{'✅' if added else 'ℹ️ Уже был:'} {label} — согласующий в "
                              f"<b>{e(db.group(chat_id)['title'])}</b>.\nВведите следующего или нажмите «Готово».",
                              reply_markup=kb([[btn("✔️ Готово", "sadone")]]))

    if uid in awaiting_search:
        awaiting_search.discard(uid)
        return await do_search(m, m.text)

    await m.answer("Отправьте мне PDF/DOCX или выберите действие на клавиатуре 👇", reply_markup=main_kb())


# ======================= навигация «Мои документы» =======================
@dp.callback_query(F.data == "home")
async def cb_home(c: CallbackQuery):
    text, markup = await screen_folders(c.from_user)
    await show(c, text, markup)
    await c.answer()


@dp.callback_query(F.data.startswith("f:"))
async def cb_folder(c: CallbackQuery):
    cid = c.data[2:]
    g = db.group(cid)
    if not g or not await has_access(c.from_user, cid, g):
        return await c.answer("Нет доступа к этой папке", show_alert=True)
    await show(c, *screen_categories(cid, g, c.from_user))
    await c.answer()


@dp.callback_query(F.data.startswith("c:"))
async def cb_category(c: CallbackQuery):
    _, cid, idx = c.data.split(":")
    g = db.group(cid)
    if not g or not await has_access(c.from_user, cid, g):
        return await c.answer("Нет доступа к этой папке", show_alert=True)
    await show(c, *screen_docs(cid, g, int(idx)))
    await c.answer()


@dp.callback_query(F.data.startswith("d:"))
async def cb_doc(c: CallbackQuery):
    d = db.get(c.data[2:])
    g = db.group(d["chat_id"]) if d else None
    if d and not (c.from_user.id in APPROVERS or (g and await has_access(c.from_user, str(d["chat_id"]), g))):
        return await c.answer("Нет доступа к этому документу", show_alert=True)
    await show(c, *screen_doc(c.data[2:], c.from_user))
    await c.answer()


@dp.callback_query(F.data.startswith("h:"))
async def cb_history(c: CallbackQuery):
    doc_id = c.data[2:]
    d = db.get(doc_id)
    if not d:
        return await c.answer("Документ удалён", show_alert=True)
    lines = []
    for h in d["history"]:
        line = f"<b>v{h['version']}</b> · {h['date']} · {e(h['author'])}\n{e(h['changes'])}"
        if h.get("approved_by"):
            line += f"\n✅ утвердил(а): {e(h['approved_by'])}, {h['approved_at']}"
        lines.append(line)
    await show(c, (f"🕓 <b>{e(d['title'])}</b>\n\n" + "\n\n".join(lines))[:4000],
               kb([[btn("⬅️ К документу", f"d:{doc_id}")]]))
    await c.answer()


# ======================= удаление =======================
@dp.callback_query(F.data.startswith("x:"))
async def cb_delete_ask(c: CallbackQuery):
    doc_id = c.data[2:]
    d = db.get(doc_id)
    if not d:
        return await c.answer("Документ уже удалён", show_alert=True)
    if not can_manage(c.from_user, d["chat_id"]):
        return await c.answer("Удалять может владелец или согласующий", show_alert=True)
    where_to = "в папку «_Корзина» на компьютере" if LOCAL else "в корзину Google Drive (восстановить можно 30 дней)"
    await show(c, f"🗑 Удалить <b>{e(d['title'])}</b>?\n\nВсе версии ({d['version']}) будут перемещены {where_to}, "
                  "а документ пропадёт из списков бота.",
               kb([[btn("🗑 Да, удалить", f"xx:{doc_id}"), btn("Отмена", f"d:{doc_id}")]]))
    await c.answer()


@dp.callback_query(F.data.startswith("xx:"))
async def cb_delete(c: CallbackQuery):
    doc_id = c.data[3:]
    d = db.get(doc_id)
    if not d:
        return await c.answer("Документ уже удалён", show_alert=True)
    if not can_manage(c.from_user, d["chat_id"]):
        return await c.answer("Удалять может владелец или согласующий", show_alert=True)
    try:
        await asyncio.to_thread(pipe.delete, doc_id)
    except Exception:
        logging.exception("Не удалось удалить документ %s", doc_id)
        return await c.answer("Не получилось удалить файл в хранилище. Попробуйте позже.", show_alert=True)
    logging.info("Документ «%s» удалён пользователем %s", d["title"], c.from_user.id)
    cid = str(d["chat_id"])
    g = db.group(cid)
    text, markup = screen_docs(cid, g, CAT_KEYS.index(cat_key(d))) if g else await screen_folders(c.from_user)
    await show(c, f"🗑 <b>{e(d['title'])}</b> удалён.\n\n{text}", markup)
    await c.answer("Удалено")


@dp.callback_query(F.data.startswith("gx:"))
async def cb_group_delete_ask(c: CallbackQuery):
    cid = c.data[3:]
    g = db.group(cid)
    if not g:
        return await c.answer("Группа уже удалена", show_alert=True)
    if not can_delete_group(c.from_user, g):
        return await c.answer("Удалить группу может только её владелец", show_alert=True)
    count = sum(1 for d in db.docs.values() if str(d["chat_id"]) == cid)
    where_to = "в папку «_Корзина» на компьютере" if LOCAL else "в корзину Google Drive (восстановить можно 30 дней)"
    text = (f"🗑 Удалить {group_kind_word(g)} {folder_icon(g)} <b>{e(folder_title(g))}</b>?\n\n"
            f"Документов: {count}. Папка со всеми версиями будет перемещена {where_to}, "
            "а группа пропадёт из списков бота.")
    if g["kind"] != "private":
        text += "\n\nЯ выйду из этого чата. Чтобы подключить его снова, добавьте меня кнопкой «➕ Группа / канал»."
    await show(c, text, kb([[btn("🗑 Да, удалить", f"gxx:{cid}"), btn("Отмена", f"f:{cid}")]]))
    await c.answer()


@dp.callback_query(F.data.startswith("gxx:"))
async def cb_group_delete(c: CallbackQuery):
    cid = c.data[4:]
    g = db.group(cid)
    if not g:
        return await c.answer("Группа уже удалена", show_alert=True)
    if not can_delete_group(c.from_user, g):
        return await c.answer("Удалить группу может только её владелец", show_alert=True)
    try:
        count = await asyncio.to_thread(pipe.delete_group, cid)
    except Exception:
        logging.exception("Не удалось удалить группу %s", cid)
        return await c.answer("Не получилось удалить папку в хранилище. Попробуйте позже.", show_alert=True)
    logging.info("Группа «%s» (%s) удалена пользователем %s, документов: %s", g["title"], cid, c.from_user.id, count)
    if g["kind"] != "private":
        # выходим из чата: иначе повторное «Добавить в группу» Telegram превращает в «Сделать админом»,
        # а новые документы из чата снова создавали бы папку
        try:
            await bot.leave_chat(int(cid))
        except (TelegramBadRequest, TelegramForbiddenError):
            logging.info("Не удалось выйти из чата %s (возможно, бота уже удалили)", cid)
    text, markup = await screen_folders(c.from_user)
    await show(c, f"🗑 <b>{e(folder_title(g))}</b> удалена (документов: {count}).\n\n{text}", markup)
    await c.answer("Удалено")


# ======================= утверждение =======================
async def do_approve(c: CallbackQuery, doc_id: str, version: int):
    d = db.get(doc_id)
    if not d:
        await c.answer("Документ удалён", show_alert=True)
        return None
    if not can_manage(c.from_user, d["chat_id"]):
        await c.answer("Утверждать может владелец или назначенный согласующий", show_alert=True)
        return None
    if version != d["version"]:
        await c.answer(f"Это устаревшая версия. Актуальная: v{d['version']}", show_alert=True)
        return None
    if d["status"] == "утверждён":
        await c.answer("Уже утверждён")
        return None
    d = db.approve(doc_id, c.from_user.full_name)
    await asyncio.to_thread(pipe.drive.rename, d["drive_id"], f"✅ {d['title']}")
    await c.answer("Утверждено ✅")
    return d


@dp.callback_query(F.data.startswith("ok:"))  # кнопка в уведомлении о загрузке
async def cb_approve_from_notice(c: CallbackQuery):
    _, doc_id, version = c.data.split(":")
    d = await do_approve(c, doc_id, int(version))
    if d:
        await c.message.edit_reply_markup(reply_markup=info_kb(doc_id))
        await c.message.reply(f"✅ <b>{e(d['title'])}</b>, версия {d['version']}, утверждён.\n"
                              f"Утвердил(а): {e(c.from_user.full_name)}")


@dp.callback_query(F.data.startswith("a:"))  # кнопка в карточке документа
async def cb_approve_from_card(c: CallbackQuery):
    _, doc_id, version = c.data.split(":")
    if await do_approve(c, doc_id, int(version)):
        await show(c, *screen_doc(doc_id, c.from_user))


# ======================= скачивание (локальное хранилище) =======================
@dp.callback_query(F.data.startswith("dl:"))
async def cb_download(c: CallbackQuery):
    d = db.get(c.data[3:])
    path = pipe.drive.latest_path(d["drive_id"]) if d and LOCAL else None
    if not path or not os.path.exists(path):
        return await c.answer("Файл не найден (возможно, удалён)", show_alert=True)
    ext = os.path.splitext(path)[1]
    filename = f"{d['title']} v{d['version']}{ext}".replace("/", "_")
    await c.message.answer_document(
        FSInputFile(path, filename=filename),
        caption=f"📎 <b>{e(d['title'])}</b>\nАктуальная версия {d['version']} · {d['status']}",
    )
    await c.answer()


# ======================= согласующие =======================
@dp.callback_query(F.data.startswith("sa:"))
async def cb_pick_for_admin(c: CallbackQuery):
    cid = c.data[3:]
    g = db.group(cid)
    if not g or (g.get("owner") or {}).get("id") != c.from_user.id:
        return await c.answer("Это может только владелец", show_alert=True)
    awaiting_admin[c.from_user.id] = int(cid)
    await c.message.answer(f"{folder_icon(g)} <b>{e(g['title'])}</b>\n\n{admins_text(g)}\n\n"
                           "Введите <b>@username</b> или <b>ID</b> нового согласующего. "
                           "Можно несколько, по одному сообщению.",
                           reply_markup=kb([[btn("✔️ Готово", "sadone")]]))
    await c.answer()


@dp.callback_query(F.data == "sadone")
async def cb_admin_done(c: CallbackQuery):
    chat_id = awaiting_admin.pop(c.from_user.id, None)
    g = db.group(chat_id) if chat_id else None
    await show(c, f"✔️ Готово. Согласующие <b>{e(g['title'])}</b>:\n{admins_text(g)}" if g else "✔️ Готово.")
    await c.answer()


# ======================= старые инлайн-кнопки (из прежних сообщений) =======================
@dp.callback_query(F.data.startswith("menu:"))
async def cb_old_menu(c: CallbackQuery):
    texts = {"menu:upload": (UPLOAD_TEXT, None), "menu:userbot": (USERBOT_TEXT, None), "menu:addgroup": (ADD_TEXT, add_kb())}
    text, markup = texts.get(c.data, ("Выберите действие на клавиатуре 👇", None))
    await c.message.answer(text, reply_markup=markup)
    await c.answer()


# ======================= команды (работают и без кнопок; из группы ответ приходит в личку) =======================
@dp.message(Command("list"))
async def on_list(m: Message):
    await act_docs(m)


@dp.message(Command("find"))
async def on_find(m: Message, command: CommandObject):
    if command.args:
        return await do_search(m, command.args)
    await act_find(m)


@dp.message(Command("upload"))
async def on_upload(m: Message):
    await act_upload(m)


@dp.message(Command("addgroup"))
async def on_addgroup(m: Message):
    await act_add(m)


@dp.message(Command("userbot"))
async def on_userbot(m: Message):
    await act_userbot(m)


@dp.message(Command("setadmin"), private)
async def on_setadmin_private(m: Message):
    await act_admins(m)


@dp.message(Command("setadmin"), in_group)
async def on_setadmin_group(m: Message, command: CommandObject):
    g = await ensure_chat(m)
    if (g.get("owner") or {}).get("id") != m.from_user.id and m.from_user.id not in APPROVERS:
        return await say(m, "Назначать согласующих может только владелец группы.")
    if m.reply_to_message and m.reply_to_message.from_user:
        u = m.reply_to_message.from_user
        user_id, username, name = u.id, u.username, u.full_name
    else:
        user_id, username = parse_person(command.args or "")
        name = None
    if not (user_id or username):
        return await say(m, f"Удобнее назначать в личке со мной: кнопка «{BTN_ADMINS}».")
    added = db.add_admin(m.chat.id, user_id=user_id, username=username, name=name)
    await say(m, ("✅ Согласующий добавлен.\n\n" if added else "ℹ️ Уже в списке.\n\n") + admins_text(db.group(m.chat.id)))


@dp.message(Command("admins"))
async def on_admins(m: Message):
    g = await ensure_chat(m)
    await say(m, admins_text(g))


@dp.message(Command("help"), in_group)
async def on_group_help(m: Message):
    await say(m, "Отправляйте PDF/DOCX в чат: я сохраню их по папкам и свяжу версии. "
                 "В чат я не пишу. Всё управление — кнопками у меня в личке: откройте бота и нажмите «Start».")


# ======================= бота добавили в группу или канал =======================
@dp.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def on_added_to_group(event: ChatMemberUpdated):
    chat, adder = event.chat, event.from_user  # from_user — тот, кто добавил бота
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
        return
    is_channel = chat.type == ChatType.CHANNEL
    title = chat.title or ("Канал" if is_channel else "Группа")
    db.register_group(chat.id, title, chat.type, owner=user_dict(adder), force_owner=True)

    # в группу/канал ничего не пишем: владельцу в личку только короткое «добавлен»
    text = (f"✅ {'Канал' if is_channel else 'Группа'} <b>{e(title)}</b> "
            f"успешно добавлен{'' if is_channel else 'а'}.")
    if not is_channel and not BOT_SEES_ALL and event.new_chat_member.status != "administrator":
        # без прав админа и при включённом режиме приватности Telegram не присылает боту файлы из группы
        text += "\n\n⚠️ Чтобы я видел файлы в этой группе, сделайте меня администратором."
    try:
        await bot.send_message(adder.id, text)
    except (TelegramForbiddenError, TelegramBadRequest):
        logging.info("Не могу написать %s: он ещё не открыл переписку с ботом", adder.id)

    try:  # папку в хранилище создаём заранее; если не вышло, она создастся с первым документом
        await asyncio.to_thread(pipe.folder_for, chat.id, title)
    except Exception:
        logging.exception("Не удалось создать папку для %s", title)


# ======================= приём документов (личка, группы, каналы) =======================
async def notify_managers(g: dict, text: str, markup=None) -> None:
    """Личное сообщение владельцу и согласующим (у кого известен ID и открыта переписка с ботом)."""
    ids = {(g.get("owner") or {}).get("id")} | {a["id"] for a in g["admins"] if a.get("id")}
    for user_id in filter(None, ids):
        try:
            await bot.send_message(user_id, text, reply_markup=markup)
        except (TelegramForbiddenError, TelegramBadRequest):
            logging.info("Не могу написать %s: он ещё не открыл переписку с ботом", user_id)


async def respond(m: Message, g: dict, text: str, markup=None) -> None:
    """В личке: ответ на сообщение. В группе и канале: в личку владельцу и согласующим."""
    if m.chat.type == ChatType.PRIVATE:
        await m.reply(text, reply_markup=markup)
    else:
        icon = "📢 Канал" if m.chat.type == ChatType.CHANNEL else "👥 Группа"
        await notify_managers(g, f"{icon} <b>{e(g['title'])}</b>\n\n{text}", markup)


@dp.message(F.document)
@dp.channel_post(F.document)
async def on_document(m: Message):
    name = m.document.file_name or "file"
    if not is_supported(name):
        if m.chat.type == ChatType.PRIVATE:
            await m.reply("Я понимаю только PDF и DOCX.")
        return
    g = await ensure_chat(m)
    path = f"files/{m.document.file_unique_id}_{name}"
    await bot.download(m.document, destination=path)
    if m.from_user:
        author = m.from_user.full_name
    else:  # пост в канале: подпись автора, если включена, иначе название канала
        author = m.author_signature or m.chat.title or "канал"

    o = await asyncio.to_thread(pipe.process, path, name, author, m.chat.id, g["title"])

    if o.kind == "ask":
        key = uuid.uuid4().hex[:8]
        pending[key] = {"path": path, "text": o.text, "info": o.info, "doc_id": o.doc_id,
                        "author": author, "chat_id": m.chat.id, "chat_title": g["title"]}
        title = o.doc["title"]
        markup = kb([
            [btn(f"Да, новая версия «{title[:30]}»", f"v:yes:{key}")],
            [btn("Нет, это новый документ", f"v:no:{key}")],
        ])
        return await respond(m, g, f"🤔 Похоже на новую версию <b>{e(title)}</b> (сходство {o.score:.0%}). Это так?",
                             markup)

    text, markup = render(o)
    await respond(m, g, text, markup)


@dp.callback_query(F.data.startswith("v:"))
async def cb_version_answer(c: CallbackQuery):
    _, answer, key = c.data.split(":")
    p = pending.pop(key, None)
    if not p:
        return await c.answer("Уже обработано")
    if answer == "yes":
        o = await asyncio.to_thread(pipe.add_version, p["doc_id"], p["path"], p["text"], p["author"])
    else:
        o = await asyncio.to_thread(pipe.create, p["info"], p["path"], p["text"], p["author"],
                                    p["chat_id"], p["chat_title"])
    await show(c, *render(o))
    await c.answer()


# ======================= запуск =======================
async def main():
    global BOT_USERNAME, BOT_SEES_ALL
    me = await bot.get_me()
    BOT_USERNAME, BOT_SEES_ALL = me.username, bool(me.can_read_all_group_messages)
    # в меню команд только /start: всё остальное — кнопками
    await bot.set_my_commands([BotCommand(command="start", description="Главное меню")])
    logging.info("Hujjat AI запущен: @%s", BOT_USERNAME)
    if LOCAL:
        logging.info("Хранилище: локальная папка %s", pipe.drive.path(db.root_folder_id()))
    else:
        logging.info("Хранилище: Google Drive")
    if not ai.enabled():
        logging.warning("GEMINI_API_KEY не задан: работаю без AI (название из имени файла, поиск по словам)")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
