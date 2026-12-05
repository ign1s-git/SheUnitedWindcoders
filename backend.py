"""Выбор хранилища по настройке STORAGE в .env: local (по умолчанию) или google.

У каждого хранилища свой реестр (db_local.json / db_google.json): ID папок
и файлов локального режима и Google Drive несовместимы, поэтому переключение
между режимами не должно смешивать их.
"""
import os


def storage_kind() -> str:
    kind = os.environ.get("STORAGE", "local").strip().lower()
    if kind not in ("local", "google"):
        raise SystemExit(f"❌ STORAGE={kind!r}: допустимо local или google")
    return kind


def registry_path() -> str:
    path = f"db_{storage_kind()}.json"
    # старый общий db.json создавался в локальном режиме: переносим его в db_local.json
    if storage_kind() == "local" and not os.path.exists(path) and os.path.exists("db.json"):
        os.replace("db.json", path)
    return path


def make_drive():
    if storage_kind() == "google":
        from drive import Drive  # Google-библиотеки грузим только если они нужны
        return Drive()
    from local_drive import LocalDrive
    return LocalDrive(os.environ.get("LOCAL_STORAGE_DIR", "local_storage"))
