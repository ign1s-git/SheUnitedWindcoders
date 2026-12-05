"""Работа с Google Drive.

Вход через OAuth вашим Google-аккаунтом (не service account: у него нет
своего места на обычном Drive). При первом запуске откроется браузер.
Права drive.file: бот видит только те файлы, которые создал сам.
"""
import os

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
FOLDER_MIME = "application/vnd.google-apps.folder"


class Drive:
    def __init__(self, credentials_path="credentials.json", token_path="token.json"):
        creds = None
        if os.path.exists(token_path):
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not os.path.exists(credentials_path):
                    raise SystemExit(
                        f"\n❌ Нет файла {credentials_path}: это ключ доступа к Google Drive.\n"
                        "Как получить: console.cloud.google.com → включить Google Drive API → "
                        "OAuth consent screen (добавьте свой Gmail в Test users) → "
                        "Credentials → OAuth client ID → Desktop app → Download JSON.\n"
                        f"Переименуйте скачанный файл в {credentials_path} и положите в папку проекта.\n"
                        "Подробно: README.md, раздел «3. Google Drive»."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
                creds = flow.run_local_server(port=0)
            with open(token_path, "w") as f:
                f.write(creds.to_json())
        self.svc = build("drive", "v3", credentials=creds)

    def exists(self, file_id: str) -> bool:
        """Есть ли файл/папка и не лежит ли в корзине (её могли удалить вручную на Drive)."""
        try:
            return not self.svc.files().get(fileId=file_id, fields="trashed").execute()["trashed"]
        except HttpError as ex:
            if ex.resp.status == 404:
                return False
            raise

    def create_folder(self, name: str, parent: str = None) -> str:
        body = {"name": name, "mimeType": FOLDER_MIME}
        if parent:
            body["parents"] = [parent]
        return self.svc.files().create(body=body, fields="id").execute()["id"]

    def upload_new(self, path: str, name: str, folder_id: str, description: str = "") -> dict:
        """Загружает новый файл. Возвращает {"id", "webViewLink"}."""
        return self.svc.files().create(
            body={"name": name, "parents": [folder_id], "description": description},
            media_body=MediaFileUpload(path),
            fields="id,webViewLink",
        ).execute()

    def upload_version(self, file_id: str, path: str, description: str) -> None:
        """Загружает новую версию В ТОТ ЖЕ файл: Drive сохраняет историю версий."""
        self.svc.files().update(
            fileId=file_id,
            media_body=MediaFileUpload(path),
            keepRevisionForever=True,  # иначе Drive со временем удаляет старые версии
            body={"description": description},
        ).execute()

    def delete(self, file_id: str) -> None:
        """В корзину Google Drive (можно восстановить в течение 30 дней), а не навсегда."""
        self.svc.files().update(fileId=file_id, body={"trashed": True}).execute()

    def rename(self, file_id: str, name: str) -> None:
        self.svc.files().update(fileId=file_id, body={"name": name}).execute()
