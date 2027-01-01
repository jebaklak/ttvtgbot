"""Provider checks shared by the CLI and the Telegram bot (no calls on import)."""

import argparse
import json
import os
import re
import threading
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests


BASE_URL = "https://api.xingchiapi.com/v1"
ORIGINATOR = "codex_cli_rs"
USER_AGENT = f"{ORIGINATOR}/0.180.0"
DELAY_BETWEEN_MODELS = 1
DELAY_BEFORE_RETRY = 2
MAX_RETRIES = 3
TIMEOUT = (15, 90)
MODEL_LIST_TIMEOUT = (15, 30)
MODELS = [
    "gpt-6",
    "gpt-6-astra",
    "gpt-6.1-terra",
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-6-luna",
]


@dataclass(frozen=True)
class Provider:
    id: str
    base_url: str
    api_key: str = field(repr=False)
    models: tuple[str, ...]
    api_type: str = "responses"
    user_agent: str = USER_AGENT
    originator: str = ORIGINATOR

    @property
    def key_env(self):
        return f"{self.id.upper()}_API_KEY"


def load_providers(environ=None):
    """Each provider has its own PREFIX_API_KEY, BASE_URL, MODELS and API_TYPE."""
    env = os.environ if environ is None else environ
    ids = [value.strip().lower() for value in env.get("MODEL_PROVIDERS", "xingchi").split(",")]
    if not ids or any(not re.fullmatch(r"[a-z][a-z0-9_]*", value) for value in ids):
        raise ValueError("MODEL_PROVIDERS: нужны идентификаторы через запятую, например xingchi,openai")
    if len(set(ids)) != len(ids) or "all" in ids:
        raise ValueError("MODEL_PROVIDERS: повторяющиеся идентификаторы и имя all запрещены")

    providers = {}
    for provider_id in ids:
        prefix = provider_id.upper()
        base_url = env.get(f"{prefix}_BASE_URL", BASE_URL if provider_id == "xingchi" else "").strip().rstrip("/")
        url = urlsplit(base_url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username or url.password or url.query or url.fragment):
            raise ValueError(f"{prefix}_BASE_URL: нужен URL API без ключа, query-параметров и логина")
        api_type = env.get(f"{prefix}_API_TYPE", "responses").strip().lower()
        if api_type not in ("responses", "chat_completions"):
            raise ValueError(f"{prefix}_API_TYPE: допустимы responses или chat_completions")
        models = tuple(dict.fromkeys(
            value.strip() for value in env.get(f"{prefix}_MODELS", ",".join(MODELS)).split(",")
            if value.strip()
        ))
        if not models or any(len(model) > 200 or any(c.isspace() for c in model) for model in models):
            raise ValueError(f"{prefix}_MODELS: нужен непустой список моделей через запятую без пробелов внутри имён")
        providers[provider_id] = Provider(
            id=provider_id,
            base_url=base_url,
            api_key=env.get(f"{prefix}_API_KEY", "").strip(),
            models=models,
            api_type=api_type,
            user_agent=env.get("MODEL_CHECK_USER_AGENT", USER_AGENT),
            originator=env.get("MODEL_CHECK_ORIGINATOR", ORIGINATOR),
        )
    return providers


def redact_secrets(value, secrets=()):
    text = str(value)
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return re.sub(r"(?i)bearer\s+[^\s\"']+", "Bearer [REDACTED]", text)


def extract_text(data):
    if not isinstance(data, dict):
        return ""
    if isinstance(data.get("output_text"), str) and data["output_text"]:
        return data["output_text"]
    result = []
    for item in data.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []) or []:
            if isinstance(content, dict) and content.get("type") in ("output_text", "text"):
                text = content.get("text", "")
                if isinstance(text, str):
                    result.append(text)
    for choice in data.get("choices", []) or []:
        if isinstance(choice, dict):
            message = choice.get("message") or choice.get("delta") or {}
            text = message.get("content", "") if isinstance(message, dict) else ""
            if isinstance(text, str):
                result.append(text)
    return "".join(result)


def read_json_response(data):
    if not isinstance(data, dict):
        return "WARNING", "HTTP 200 but unexpected JSON response"
    if data.get("error") or data.get("status") in ("failed", "cancelled"):
        return "ERROR", json.dumps(data.get("error") or data, ensure_ascii=False)
    answer = extract_text(data).strip()
    if data.get("status") == "incomplete":
        return "WARNING", "Response incomplete: " + answer
    if answer or data.get("status") == "completed":
        return "WORKING", answer or "Response completed"
    return "WARNING", "HTTP 200 but no completed response"


def read_response(response, cancel_event=None):
    """Read Responses/Chat Completions SSE, or non-streaming JSON fallbacks."""
    if "application/json" in response.headers.get("Content-Type", "").lower():
        return read_json_response(response.json())
    output = []
    completed = False
    incomplete = False
    for line in response.iter_lines():
        if cancel_event is not None and cancel_event.is_set():
            return "CANCELLED", "Проверка отменена"
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if not line or not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            break
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type", "")
        if event_type in ("response.failed", "response.cancelled", "error") or event.get("error"):
            return "ERROR", json.dumps(event, ensure_ascii=False)
        if event_type == "response.output_text.delta":
            delta = event.get("delta", "")
            if isinstance(delta, str):
                output.append(delta)
        elif event_type in ("response.completed", "response.incomplete"):
            completed = event_type == "response.completed"
            incomplete = event_type == "response.incomplete"
            if not output:
                output.append(extract_text(event.get("response", {})))
            # These are terminal events; don't wait for the provider to close SSE.
            break
        elif "choices" in event:
            output.append(extract_text(event))
            incomplete = incomplete or any(
                choice.get("finish_reason") in ("length", "content_filter")
                for choice in event.get("choices", []) if isinstance(choice, dict)
            )
    answer = "".join(output).strip()
    if incomplete:
        return "WARNING", "Response incomplete: " + answer
    if completed or answer:
        return "WORKING", answer or "Response completed"
    return "WARNING", "HTTP 200 but no completed response"


def fetch_available_models(provider, cancel_event=None):
    """Return (models, error) from an OpenAI-compatible GET /models endpoint."""
    if cancel_event is not None and cancel_event.is_set():
        return (), "Проверка отменена"

    def safe(text):
        return redact_secrets(text, (provider.api_key,))[:300]

    headers = {
        "Authorization": f"Bearer {provider.api_key}",
        "Accept": "application/json",
        "User-Agent": provider.user_agent,
        "originator": provider.originator,
        "Connection": "close",
    }
    try:
        with requests.get(
            f"{provider.base_url}/models", headers=headers,
            timeout=MODEL_LIST_TIMEOUT, allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                return (), safe(f"HTTP {response.status_code}: {response.text}")
            try:
                data = response.json()
            except ValueError:
                return (), "Ответ /models не является JSON"
    except requests.exceptions.RequestException as error:
        return (), safe(f"Ошибка запроса /models: {error}")

    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        candidates = data.get("data")
        if not isinstance(candidates, list) or not candidates:
            fallback = data.get("models")
            if isinstance(fallback, list):
                candidates = fallback
    else:
        candidates = None
    if not isinstance(candidates, list):
        return (), "Неожиданный формат ответа /models"
    models = []
    for item in candidates:
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("id"), str):
            model_id = item["id"].strip()
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            model_id = item["name"].strip()
        else:
            continue
        if model_id and len(model_id) <= 200 and not any(c.isspace() for c in model_id):
            models.append(model_id)
    models = tuple(dict.fromkeys(models))
    if not models:
        return (), "Список моделей пуст или не распознан"
    return models, None


def check_model(model, provider=None, cancel_event=None):
    provider = provider or next(iter(load_providers().values()))
    cancel_event = cancel_event if cancel_event is not None else threading.Event()
    if not provider.api_key:
        return "ERROR", f"Не задана переменная {provider.key_env}"

    headers = {
        "Authorization": f"Bearer {provider.api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": provider.user_agent,
        "originator": provider.originator,
        "Connection": "close",
    }
    if provider.api_type == "responses":
        endpoint = "responses"
        payload = {"model": model, "input": "Reply with OK", "max_output_tokens": 20, "stream": True, "store": False}
    else:
        endpoint = "chat/completions"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with OK"}],
            "max_completion_tokens": 20,
            "stream": True,
        }

    def result(status, details):
        # Redact before truncation, otherwise part of a long key could leak.
        return status, redact_secrets(details, (provider.api_key,))[:300]

    for attempt in range(MAX_RETRIES + 1):
        if cancel_event.is_set():
            return "CANCELLED", "Проверка отменена"
        wait = DELAY_BEFORE_RETRY
        try:
            with requests.post(
                f"{provider.base_url}/{endpoint}", headers=headers, json=payload,
                stream=True, timeout=TIMEOUT, allow_redirects=False,
            ) as response:
                if response.status_code == 200:
                    return result(*read_response(response, cancel_event))
                status = response.status_code
                details = response.text
                if status not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES:
                    return result("ERROR", f"HTTP {status}: {details}")
                wait = 15 if status == 429 else DELAY_BEFORE_RETRY
        except requests.exceptions.RequestException as error:
            if attempt == MAX_RETRIES:
                return result("CONNECTION ERROR", str(error))
        except (ValueError, TypeError) as error:
            return result("ERROR", f"Invalid API response: {error}")
        if cancel_event.wait(wait):
            return "CANCELLED", "Проверка отменена"
    return "ERROR", "Maximum retries exceeded"


def main():
    parser = argparse.ArgumentParser(description="Проверка реального доступа к моделям провайдеров")
    parser.add_argument("provider", nargs="?", default="all")
    parser.add_argument("model", nargs="?")
    args = parser.parse_args()
    try:
        providers = load_providers()
    except ValueError as error:
        parser.error(str(error))
    if args.provider != "all" and args.provider not in providers:
        parser.error("Неизвестный провайдер; доступные: " + ", ".join(providers))
    selected = list(providers.values()) if args.provider == "all" else [providers[args.provider]]
    if args.model and any(args.model not in provider.models for provider in selected):
        parser.error("Модель должна быть указана в PREFIX_MODELS выбранных провайдеров")
    if not any(provider.api_key for provider in selected):
        parser.error("Задайте API-ключ: " + ", ".join(provider.key_env for provider in selected))
    cancel_event = threading.Event()
    results = []
    try:
        for provider in selected:
            for model in (args.model,) if args.model else provider.models:
                status, details = check_model(model, provider, cancel_event)
                results.append(status)
                print(f"[{provider.id}] {model}: {status} — {details}", flush=True)
                cancel_event.wait(DELAY_BETWEEN_MODELS)
    except KeyboardInterrupt:
        cancel_event.set()
        raise SystemExit(130)
    print(f"WORKING: {results.count('WORKING')}/{len(results)}; WARNINGS: {results.count('WARNING')}")
    return 0 if all(status == "WORKING" for status in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
