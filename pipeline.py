"""Общая логика обработки документа: её используют и бот, и юзербот.

файл → текст → (дубль?) → AI: название и тип → новая версия или новый документ → Google Drive
"""
from dataclasses import dataclass
from typing import Optional

import ai
from extract import extract_text
from storage import Storage, text_hash

AUTO_VERSION = 0.75  # сходство, при котором файл точно считается новой версией
ASK_VERSION = 0.40   # между ASK и AUTO бот спрашивает у автора


@dataclass
class Outcome:
    kind: str                       # new | version | duplicate | outdated | ask | unreadable
    doc_id: Optional[str] = None
    doc: Optional[dict] = None
    changes: str = ""
    score: float = 0.0
    old_version: int = 0           # для outdated: какую старую версию прислали
    info: Optional[ai.DocInfo] = None
    text: str = ""


class Pipeline:
    def __init__(self, db: Storage, drive, root_folder_name: str):  # drive: Drive или LocalDrive
        self.db, self.drive = db, drive
        self.root_folder_name = root_folder_name
        self.root_id()

    def root_id(self) -> str:
        """Корневая папка. Если её удалили вручную (в корзину), создаём заново."""
        rid = self.db.root_folder_id()
        if not rid or not self.drive.exists(rid):
            rid = self.drive.create_folder(self.root_folder_name)
            self.db.set_root_folder_id(rid)
        return rid

    def folder_for(self, chat_id, chat_title, category=None) -> str:
        """Hujjat AI / <группа или «Личные: имя»> / <категория>.
        Папка категории создаётся, когда в неё попадает первый документ.
        Папки, удалённые вручную, создаются заново, иначе файлы попадали бы в корзину."""
        root = self.root_id()
        g = self.db.group(chat_id)
        group_folder = g.get("folder_id") if g else None
        if not group_folder or not self.drive.exists(group_folder):
            group_folder = self.drive.create_folder(chat_title, parent=root)
            self.db.set_folder(chat_id, group_folder)
            self.db.reset_category_folders(chat_id)  # старые папки категорий остались в удалённой папке
        if not category:
            return group_folder

        g = self.db.group(chat_id) or {}
        known = (g.get("category_folders") or {}).get(category)
        if known and self.drive.exists(known):
            return known
        folder_id = self.drive.create_folder(ai.category_folder(category), parent=group_folder)
        self.db.set_category_folder(chat_id, category, folder_id)
        return folder_id

    def process(self, path, file_name, author, chat_id, chat_title, allow_ask=True) -> Outcome:
        text = extract_text(path)
        if not text:
            return Outcome("unreadable")

        docs = self.db.docs
        h = text_hash(text)
        for doc_id, d in docs.items():  # этот текст уже встречался?
            for past in d["history"]:
                if past.get("hash") == h:
                    if past["version"] == d["version"]:
                        return Outcome("duplicate", doc_id, d)
                    # прислали СТАРУЮ версию: не делаем её новой, а предупреждаем
                    return Outcome("outdated", doc_id, d, old_version=past["version"])

        info = ai.classify(text, file_name)
        doc_id, score = ai.best_match(info, text, docs)

        if doc_id and score >= AUTO_VERSION:
            return self.add_version(doc_id, path, text, author)
        if doc_id and score >= ASK_VERSION and allow_ask:
            return Outcome("ask", doc_id, docs[doc_id], score=score, info=info, text=text)
        return self.create(info, path, text, author, chat_id, chat_title)

    def create(self, info, path, text, author, chat_id, chat_title) -> Outcome:
        folder_id = self.folder_for(chat_id, chat_title, info.doc_type)
        f = self.drive.upload_new(path, info.title, folder_id, "v1: первая версия")
        doc_id = self.db.add_doc(info.title, info.doc_type, f["id"], f["webViewLink"], text, author, chat_id)
        return Outcome("new", doc_id, self.db.get(doc_id), info=info)

    def delete(self, doc_id):
        """Удаляет документ со всеми версиями: из хранилища (в корзину) и из реестра."""
        d = self.db.get(doc_id)
        if not d:
            return None
        self.drive.delete(d["drive_id"])
        return self.db.delete_doc(doc_id)

    def delete_group(self, chat_id):
        """Удаляет группу: её папку со всеми документами (в корзину) и записи из реестра.
        Возвращает число удалённых документов."""
        g = self.db.group(chat_id)
        if not g:
            return 0
        if g.get("folder_id"):  # папка группы в корзину: вместе с ней уходят все документы внутри
            if self.drive.exists(g["folder_id"]):
                self.drive.delete(g["folder_id"])
        else:  # папки нет (старые записи): удаляем документы по одному
            for d in self.db.docs.values():
                if str(d["chat_id"]) == str(chat_id):
                    self.drive.delete(d["drive_id"])
        _, count = self.db.delete_group(chat_id)
        return count

    def add_version(self, doc_id, path, text, author) -> Outcome:
        old = self.db.get(doc_id)
        changes = ai.describe_changes(old["text"], text)
        d = self.db.add_version(doc_id, text, author, changes)
        self.drive.upload_version(d["drive_id"], path, f"v{d['version']}: {changes}")
        self.drive.rename(d["drive_id"], d["title"])  # снять ✅ со старой версии
        return Outcome("version", doc_id, d, changes=changes)
