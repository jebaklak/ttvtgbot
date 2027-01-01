"""Persist the model checker's settings without touching the Twitch Gist file."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import quote, urlsplit

import requests


DEFAULT_INTERVAL_MINUTES = 30
GIST_FILENAME = "model_checker.json"
Pair = tuple[str, str]
_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_]*")


def validate_interval(minutes):
    if type(minutes) is not int or minutes <= 0:
        raise ValueError("Нужно положительное целое число минут")
    # Reject values outside the range of a representable duration.
    timedelta(minutes=minutes)
    return minutes


def validate_provider_id(value):
    if (not isinstance(value, str) or len(value) > 64
            or not _PROVIDER_ID.fullmatch(value) or value == "all"):
        raise ValueError("ID провайдера: строчные латинские буквы, цифры и _, начинается с буквы (не all)")
    return value


def validate_base_url(value):
    if not isinstance(value, str) or len(value) > 500 or any(c.isspace() for c in value.strip()):
        raise ValueError("Нужен http(s) URL API без пробелов, ключа, query-параметров и #")
    value = value.strip().rstrip("/")
    url = urlsplit(value)
    try:
        url.port
    except ValueError:
        raise ValueError("Нужен http(s) URL API с корректным портом") from None
    if (url.scheme not in ("http", "https") or not url.hostname
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("Нужен http(s) URL API без ключа, query-параметров и #")
    return value


def normalize_api_type(value):
    if not isinstance(value, str) or value.strip().lower() not in ("responses", "chat_completions"):
        raise ValueError("Тип API: responses или chat_completions")
    return value.strip().lower()


def parse_provider_models(value):
    if isinstance(value, str):
        raw = value.replace("\r", "\n").replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raise ValueError("Модели: укажите ID через запятую")
    if any(not isinstance(item, str) for item in raw):
        raise ValueError("Модели: нужны строковые ID через запятую")
    models = tuple(dict.fromkeys(item.strip() for item in raw if item.strip()))
    if not models or len(models) > 200 or any(
        len(model) > 200 or any(c.isspace() for c in model) for model in models
    ):
        raise ValueError("Модели: нужен непустой список ID через запятую без пробелов внутри имён")
    return models


def validate_api_key(value):
    if (not isinstance(value, str) or not value or len(value) > 512
            or any(c.isspace() for c in value)):
        raise ValueError("API-ключ должен быть непустой строкой без пробелов")
    return value


@dataclass(frozen=True)
class StoredProvider:
    id: str
    base_url: str
    api_key: str = field(repr=False)
    models: tuple[str, ...]
    api_type: str = "responses"

    @classmethod
    def create(cls, provider_id, base_url, api_key, models, api_type="responses"):
        return cls(
            id=validate_provider_id(provider_id),
            base_url=validate_base_url(base_url),
            api_key=validate_api_key(api_key),
            models=parse_provider_models(models),
            api_type=normalize_api_type(api_type),
        )


@dataclass
class LoadedConfig:
    interval_minutes: int
    tracked_models: dict
    providers: dict[str, StoredProvider] = field(default_factory=dict)
    unreadable_providers: dict[str, str] = field(default_factory=dict)


@dataclass
class Watch:
    interval_minutes: int | None = None  # None follows the global schedule.
    state: str | None = None
    due_at: float = 0  # Process-local monotonic clock; never persisted.


class CheckerGist:
    def __init__(self, gist_id, github_token, bot_token):
        self.url = f"https://api.github.com/gists/{quote(gist_id, safe='')}"
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {github_token}",
        }
        self._key = bot_token.encode()
        master = hmac.new(self._key, b"model-checker-provider-secrets-v1", hashlib.sha256).digest()
        self._enc_key = hmac.new(master, b"encryption", hashlib.sha256).digest()
        self._mac_key = hmac.new(master, b"authentication", hashlib.sha256).digest()
        self._other_users = {}

    def _user_key(self, user_id):
        # The same Gist may be shared or public. Don't publish Telegram IDs.
        return hmac.new(self._key, f"model-checker:{user_id}".encode(), hashlib.sha256).hexdigest()

    def _keystream(self, nonce, length):
        stream = bytearray()
        counter = 0
        while len(stream) < length:
            stream.extend(hmac.new(self._enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
            counter += 1
        return bytes(stream[:length])

    def _seal(self, plaintext, associated):
        nonce = os.urandom(16)
        stream = self._keystream(nonce, len(plaintext))
        ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
        tag = hmac.new(
            self._mac_key, b"v1\0" + associated + b"\0" + nonce + ciphertext, hashlib.sha256,
        ).digest()
        return "v1:" + base64.b64encode(nonce + ciphertext + tag).decode("ascii")

    def _open(self, token, associated):
        if not isinstance(token, str) or not token.startswith("v1:"):
            raise ValueError("Invalid provider secret")
        try:
            raw = base64.b64decode(token[3:].encode("ascii"), validate=True)
        except (ValueError, UnicodeError, binascii.Error):
            raise ValueError("Invalid provider secret") from None
        if len(raw) < 16 + 32:
            raise ValueError("Invalid provider secret")
        nonce, ciphertext, tag = raw[:16], raw[16:-32], raw[-32:]
        expected = hmac.new(
            self._mac_key, b"v1\0" + associated + b"\0" + nonce + ciphertext, hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Invalid provider secret")
        plaintext = bytes(a ^ b for a, b in zip(ciphertext, self._keystream(nonce, len(ciphertext))))
        return plaintext

    def _seal_provider(self, provider):
        record = {
            "id": provider.id,
            "base_url": provider.base_url,
            "api_type": provider.api_type,
            "models": list(provider.models),
            "api_key": provider.api_key,
        }
        plaintext = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return self._seal(plaintext, provider.id.encode("utf-8"))

    def _open_provider(self, provider_id, token):
        try:
            record = json.loads(self._open(token, provider_id.encode("utf-8")).decode("utf-8"))
        except (ValueError, UnicodeError):
            raise ValueError("Invalid provider record") from None
        if not isinstance(record, dict) or record.get("id") != provider_id:
            raise ValueError("Invalid provider record")
        return StoredProvider.create(
            provider_id, record.get("base_url"), record.get("api_key"),
            record.get("models"), record.get("api_type", "responses"),
        )

    def load(self, allowed_user_ids):
        response = requests.get(self.url, headers=self.headers, timeout=(5, 10), allow_redirects=False)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("truncated") or not isinstance(data.get("files"), dict):
            raise ValueError("Incomplete Gist response")
        if GIST_FILENAME not in data["files"]:
            return None  # First use of this Gist; a failed GET is never treated as an empty file.
        file = data["files"][GIST_FILENAME]
        if not isinstance(file, dict) or file.get("truncated") or not isinstance(file.get("content"), str):
            raise ValueError("Incomplete checker configuration")
        config = json.loads(file["content"])
        if not isinstance(config, dict) or config.get("version") != 1 or not isinstance(config.get("users"), dict):
            raise ValueError("Unsupported checker configuration")
        minutes = validate_interval(config.get("interval_minutes"))
        users = config["users"]
        tracked = {}
        for user_id in allowed_user_ids:
            key = self._user_key(user_id)
            if key not in users:
                continue
            entries = users.pop(key)
            if not isinstance(entries, list):
                raise ValueError("Invalid watch list")
            tracked[user_id] = {}  # Preserve explicit empty lists (notifications muted).
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid watch")
                pair = (entry.get("provider"), entry.get("model"))
                interval = entry.get("interval_minutes")
                state = entry.get("state")
                if (not all(isinstance(item, str) and item for item in pair)
                        or pair in tracked[user_id] or state not in (None, "online", "offline")):
                    raise ValueError("Invalid model or state")
                if interval is not None:
                    validate_interval(interval)
                tracked[user_id][pair] = Watch(interval, state)
        # Temporarily removing an ID from the allowlist must not erase its settings.
        self._other_users = users

        raw_providers = config.get("providers", {})
        if not isinstance(raw_providers, dict):
            raise ValueError("Invalid provider list")
        providers = {}
        unreadable = {}
        for provider_id, blob in raw_providers.items():
            validate_provider_id(provider_id)
            if not isinstance(blob, str):
                raise ValueError("Invalid provider secret")
            try:
                providers[provider_id] = self._open_provider(provider_id, blob)
            except ValueError:
                # Usually the bot token changed. Keep the blob so a save doesn't
                # destroy it; the bot can list and explicitly remove it.
                unreadable[provider_id] = blob
        return LoadedConfig(minutes, tracked, providers, unreadable)

    def serialize(self, minutes, tracked, providers=None, unreadable_providers=None):
        users = self._other_users.copy()
        for user_id, watches in tracked.items():
            users[self._user_key(user_id)] = [
                {"provider": provider, "model": model, "interval_minutes": watch.interval_minutes, "state": watch.state}
                for (provider, model), watch in sorted(watches.items())
            ]
        config = {"version": 1, "interval_minutes": minutes, "users": users}
        if providers or unreadable_providers:
            sealed = dict(unreadable_providers or {})
            for provider_id, provider in sorted((providers or {}).items()):
                sealed[provider_id] = self._seal_provider(provider)
            config["providers"] = sealed
        return json.dumps(config, ensure_ascii=False, indent=2)

    def save(self, content):
        response = requests.patch(
            self.url, headers=self.headers, timeout=(5, 10), allow_redirects=False,
            json={"files": {GIST_FILENAME: {"content": content}}},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected Gist response")
