"""Проверка ключа Gemini и список доступных моделей.

Запуск: python check_gemini.py
"""
import os

from dotenv import load_dotenv
from google import genai

load_dotenv()
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

print("Модели, которые умеют генерировать текст:")
for m in client.models.list():
    actions = getattr(m, "supported_actions", None) or []
    if not actions or "generateContent" in actions:
        print("  ", m.name.removeprefix("models/"))

model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
r = client.models.generate_content(model=model, contents="Ответь одним словом: работает?")
print(f"\nПроверка модели {model}: {r.text!r}")
