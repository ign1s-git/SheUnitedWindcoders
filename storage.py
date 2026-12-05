"""Реестр групп и документов.

Для прототипа: JSON-файл с блокировкой, чтобы бот и юзербот могли работать
одновременно. В продукте заменить на SQLite/PostgreSQL.
"""
import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime

DB_PATH = "db.json"


def _empty() -> dict:
    # removed_groups: владелец и согласующие удалённых групп, чтобы вернуть их при повторном добавлении
    return {"root_folder_id": None, "groups": {}, "docs": {}, "removed_groups": {}}


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now().strftime("%d.%m.%Y %H:%M")


class Storage:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self.lock_path = path + ".lock"

    # ---------- низкий уровень ----------
    def _read(self) -> dict:
        if not os.path.exists(self.path):
            return _empty()
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        for key, value in _empty().items():
            data.setdefault(key, value)
        return data

    def _write(self, data: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)  # атомарная замена: читатель не увидит полфайла

    @contextmanager
    def _tx(self):
        """Прочитать → изменить → записать под блокировкой."""
        with open(self.lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            yield data
            self._write(data)

    # ---------- корневая папка в Drive ----------
    def root_folder_id(self):
        return self._read()["root_folder_id"]

    def set_root_folder_id(self, folder_id: str) -> None:
        with self._tx() as d:
            d["root_folder_id"] = folder_id

    # ---------- группы (и личные чаты) ----------
    @property
    def groups(self) -> dict:
        return self._read()["groups"]

    def group(self, chat_id):
        return self.groups.get(str(chat_id))

    def register_group(self, chat_id, title, kind, owner=None, force_owner=False) -> dict:
        """owner: {"id", "name", "username"}. force_owner: перезаписать владельца (бота добавили заново)."""
        with self._tx() as d:
            g = d["groups"].get(str(chat_id))
            if g is None:  # новая группа или группа, которую раньше удалили: вернуть её владельца и согласующих
                old = d["removed_groups"].pop(str(chat_id), {})
                g = d["groups"][str(chat_id)] = {
                    "title": title, "kind": kind, "owner": old.get("owner"), "admins": old.get("admins", []),
                    "folder_id": None, "category_folders": {}, "added_at": _now(),
                }
                prev = g["owner"]
                if owner and force_owner and prev and prev.get("id") != owner.get("id") \
                        and not any(a["id"] == prev.get("id") for a in g["admins"]):
                    # бота вернул другой человек: он станет владельцем, а прежний владелец останется согласующим
                    g["admins"].append({"id": prev.get("id"), "username": (prev.get("username") or "").lower() or None,
                                        "name": prev.get("name")})
            g["title"] = title
            if owner and (force_owner or not g["owner"]):
                g["owner"] = owner
            return g

    def set_folder(self, chat_id, folder_id) -> None:
        with self._tx() as d:
            if str(chat_id) in d["groups"]:
                d["groups"][str(chat_id)]["folder_id"] = folder_id

    def reset_category_folders(self, chat_id) -> None:
        with self._tx() as d:
            if str(chat_id) in d["groups"]:
                d["groups"][str(chat_id)]["category_folders"] = {}

    def set_category_folder(self, chat_id, category, folder_id) -> None:
        with self._tx() as d:
            g = d["groups"].get(str(chat_id))
            if g is not None:
                g.setdefault("category_folders", {})[category] = folder_id

    def delete_group(self, chat_id):
        """Убирает группу и все её документы из реестра. Возвращает (группа, число документов)."""
        cid = str(chat_id)
        with self._tx() as d:
            g = d["groups"].pop(cid, None)
            if g:
                d["removed_groups"][cid] = {"owner": g.get("owner"), "admins": g.get("admins", [])}
            doc_ids = [doc_id for doc_id, doc in d["docs"].items() if str(doc["chat_id"]) == cid]
            for doc_id in doc_ids:
                del d["docs"][doc_id]
            return g, len(doc_ids)

    def add_admin(self, chat_id, user_id=None, username=None, name=None) -> bool:
        """Добавляет согласующего по ID или @username. False, если уже есть."""
        username = username.lower().lstrip("@") if username else None
        with self._tx() as d:
            admins = d["groups"][str(chat_id)]["admins"]
            for a in admins:
                if (user_id and a["id"] == user_id) or (username and a["username"] == username):
                    return False
            admins.append({"id": user_id, "username": username, "name": name})
            return True

    # ---------- документы ----------
    @property
    def docs(self) -> dict:
        return self._read()["docs"]

    def get(self, doc_id):
        return self.docs.get(doc_id)

    def add_doc(self, title, doc_type, drive_id, link, text, author, chat_id) -> str:
        doc_id = uuid.uuid4().hex[:8]
        with self._tx() as d:
            d["docs"][doc_id] = {
                "title": title, "type": doc_type, "chat_id": chat_id,
                "drive_id": drive_id, "link": link, "text": text,
                "version": 1, "status": "черновик",
                "history": [{"version": 1, "author": author, "date": _now(), "changes": "первая версия",
                             "hash": text_hash(text)}],
            }
        return doc_id

    def add_version(self, doc_id, text, author, changes) -> dict:
        with self._tx() as d:
            doc = d["docs"][doc_id]
            doc["version"] += 1
            doc["text"] = text
            doc["status"] = "черновик"
            doc["history"].append({"version": doc["version"], "author": author, "date": _now(),
                                   "changes": changes, "hash": text_hash(text)})
            return doc

    def delete_doc(self, doc_id):
        """Убирает документ из реестра. Возвращает удалённую запись или None."""
        with self._tx() as d:
            return d["docs"].pop(doc_id, None)

    def approve(self, doc_id, approver) -> dict:
        with self._tx() as d:
            doc = d["docs"][doc_id]
            doc["status"] = "утверждён"
            doc["history"][-1]["approved_by"] = approver
            doc["history"][-1]["approved_at"] = _now()
            return doc
