"""Юзербот Hujjat AI: работает от имени ВАШЕГО аккаунта Telegram.

1. Входит в аккаунт (номер телефона, код и пароль 2FA вводятся в консоли).
2. Показывает ваши группы и каналы, вы выбираете нужные.
3. Импортирует документы (PDF/DOCX) из истории этих чатов в Google Drive,
   от старых к новым, чтобы версии связались по порядку.
4. Отправляет отчёт в «Избранное» и дальше следит за новыми документами.

Запуск: python userbot.py
Нужны TG_API_ID и TG_API_HASH в .env (получить на https://my.telegram.org → API development tools).

🔒 Файл userbot.session даёт полный доступ к аккаунту. Не передавайте его и не коммитьте.
"""
import asyncio
import logging
import os

from dotenv import load_dotenv

load_dotenv()

from telethon import TelegramClient, events  # noqa: E402
from telethon.tl.types import InputMessagesFilterDocument  # noqa: E402
from telethon.utils import get_display_name  # noqa: E402

from backend import make_drive, registry_path  # noqa: E402
from extract import is_supported  # noqa: E402
from pipeline import Pipeline  # noqa: E402
from storage import Storage  # noqa: E402

logging.basicConfig(level=logging.WARNING)
log = logging.getLogger("userbot")

HISTORY_LIMIT = int(os.environ.get("USERBOT_HISTORY_LIMIT", "200"))  # сколько последних документов брать из чата

db = Storage(registry_path())
pipe = Pipeline(db, make_drive(), os.environ.get("DRIVE_FOLDER_NAME", "Hujjat AI"))
os.makedirs("files", exist_ok=True)

ICONS = {"new": "📄 новый", "version": "🔄 новая версия", "duplicate": "♻️ дубль", "outdated": "⚠️ старая версия", "unreadable": "⚠️ не прочитан"}


async def save_message(msg, chat_id: int, chat_title: str, owner: dict):
    """Скачивает документ из сообщения и прогоняет через общий pipeline. Возвращает строку отчёта."""
    name = msg.file.name if msg.file else None
    if not name or not is_supported(name):
        return None
    if db.group(chat_id) is None:  # владелец импортированной группы — хозяин аккаунта
        db.register_group(chat_id, chat_title, "group", owner=owner)

    path = await msg.download_media(file=f"files/{abs(chat_id)}_{msg.id}_{name}")
    sender = await msg.get_sender()
    author = get_display_name(sender) if sender else "неизвестно"

    o = await asyncio.to_thread(pipe.process, path, name, author, chat_id, chat_title, False)
    title = o.doc["title"] if o.doc else name
    version = f" v{o.doc['version']}" if o.doc else ""
    line = f"{ICONS.get(o.kind, o.kind)}: {title}{version}"
    print("   ", line)
    return line


async def choose_chats(client):
    dialogs = [d async for d in client.iter_dialogs() if d.is_group or d.is_channel]
    if not dialogs:
        print("Групп и каналов не найдено.")
        return []
    print("\nВаши группы и каналы:")
    for i, d in enumerate(dialogs, 1):
        print(f"{i:>4}. {d.name}")
    raw = input("\nНомера чатов для импорта через запятую (например 1,3,5). Enter — выход: ")
    picked = []
    for part in raw.replace(" ", "").split(","):
        if part.isdigit() and 1 <= int(part) <= len(dialogs):
            picked.append(dialogs[int(part) - 1])
    return picked


async def main():
    client = TelegramClient("userbot", int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await client.start()  # при первом запуске спросит номер, код и пароль 2FA прямо в консоли

    me = await client.get_me()
    owner = {"id": me.id, "name": get_display_name(me), "username": (me.username or "").lower() or None}
    print(f"✅ Вошли как {owner['name']}")

    chats = await choose_chats(client)
    if not chats:
        await client.disconnect()
        return

    # ---------- 1. импорт истории ----------
    report = []
    for d in chats:
        print(f"\n== {d.name}: импорт до {HISTORY_LIMIT} последних документов ==")
        messages = [m async for m in client.iter_messages(d.entity, limit=HISTORY_LIMIT,
                                                          filter=InputMessagesFilterDocument)]
        for msg in reversed(messages):  # от старых к новым: v1, v2, v3...
            try:
                line = await save_message(msg, d.id, d.name, owner)
                if line:
                    report.append(f"{d.name}: {line}")
            except Exception:
                log.exception("Не удалось обработать сообщение %s в «%s»", msg.id, d.name)

    summary = "\n".join(report[-40:]) if report else "PDF/DOCX документов не найдено."
    await client.send_message("me", f"🗂 Hujjat AI: импорт завершён ({len(report)} файлов)\n\n{summary}"[:4000])
    print(f"\nИмпорт завершён: {len(report)} файлов. Отчёт отправлен в «Избранное».")

    # ---------- 2. слежение за новыми документами ----------
    titles = {d.id: d.name for d in chats}

    @client.on(events.NewMessage(chats=list(titles)))
    async def on_new_message(event):
        try:
            await save_message(event.message, event.chat_id, titles.get(event.chat_id, "Чат"), owner)
        except Exception:
            log.exception("Не удалось обработать новый документ")

    print("👀 Слежу за новыми документами в выбранных чатах. Остановить: Ctrl+C")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
