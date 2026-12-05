"""Локальное хранилище: тот же интерфейс, что у Drive (drive.py), но без Google.

Структура на диске:
    local_storage/
    └── Hujjat AI/
        └── Кафедра информатики/                    ← папка группы
            └── Положение о стипендиях (положение)/ ← папка документа
                ├── v1.docx
                ├── v2.docx
                ├── v3.docx                         ← актуальная версия = максимальный номер
                ├── versions.txt                    ← кто/когда/что изменилось
                └── ✅ УТВЕРЖДЕНО.txt                ← появляется после утверждения
"""
import os
import re
import shutil
from datetime import datetime

APPROVED_MARKER = "✅ УТВЕРЖДЕНО.txt"
TRASH = "_Корзина"


def _safe(name: str) -> str:
    """Имя, допустимое для папки на любой ОС."""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip(" .")
    return name[:120] or "без названия"


class LocalDrive:
    is_local = True

    def __init__(self, root: str = "local_storage"):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    # ---------- пути ----------
    def path(self, rel: str) -> str:
        return os.path.join(self.root, rel) if rel else self.root

    def _unique(self, rel: str) -> str:
        candidate, i = rel, 2
        while os.path.exists(self.path(candidate)):
            candidate, i = f"{rel} ({i})", i + 1
        return candidate

    # ---------- тот же интерфейс, что у Drive ----------
    def exists(self, file_id: str) -> bool:
        return bool(file_id) and os.path.isdir(self.path(file_id))

    def create_folder(self, name: str, parent: str = None) -> str:
        rel = os.path.join(parent or "", _safe(name))
        os.makedirs(self.path(rel), exist_ok=True)
        return rel  # «id» папки = путь относительно local_storage

    def upload_new(self, path: str, name: str, folder_id: str, description: str = "") -> dict:
        rel = self._unique(os.path.join(folder_id, _safe(name)))
        os.makedirs(self.path(rel))
        self._store(rel, path, 1, description)
        return {"id": rel, "webViewLink": None}  # ссылки нет: файл отдаёт сам бот

    def upload_version(self, file_id: str, path: str, description: str) -> None:
        self._store(file_id, path, len(self.versions(file_id)) + 1, description)

    def rename(self, file_id: str, name: str) -> None:
        """Папку не переименовываем (на неё ссылается реестр), а ставим/снимаем отметку утверждения."""
        marker = os.path.join(self.path(file_id), APPROVED_MARKER)
        if name.startswith("✅"):
            with open(marker, "w", encoding="utf-8") as f:
                f.write(f"Утверждена версия: {self.versions(file_id)[-1]}\n{datetime.now():%d.%m.%Y %H:%M}\n")
        elif os.path.exists(marker):
            os.remove(marker)

    def delete(self, file_id: str) -> None:
        """Не удаляем навсегда, а переносим папку документа в local_storage/_Корзина."""
        src = self.path(file_id)
        if not os.path.exists(src):
            return
        os.makedirs(self.path(TRASH), exist_ok=True)
        dst = self._unique(os.path.join(TRASH, os.path.basename(file_id)))
        shutil.move(src, self.path(dst))

    # ---------- только для локального режима ----------
    def versions(self, file_id: str) -> list:
        folder = self.path(file_id)
        files = [f for f in os.listdir(folder) if re.fullmatch(r"v\d+\.\w+", f)]
        return sorted(files, key=lambda f: int(re.match(r"v(\d+)", f).group(1)))

    def latest_path(self, file_id: str):
        versions = self.versions(file_id)
        return os.path.join(self.path(file_id), versions[-1]) if versions else None

    def _store(self, rel: str, src: str, n: int, description: str) -> None:
        ext = os.path.splitext(src)[1].lower()
        shutil.copy2(src, os.path.join(self.path(rel), f"v{n}{ext}"))
        with open(os.path.join(self.path(rel), "versions.txt"), "a", encoding="utf-8") as f:
            f.write(f"v{n} · {datetime.now():%d.%m.%Y %H:%M} · исходный файл: {os.path.basename(src)}\n"
                    f"{description}\n\n")
