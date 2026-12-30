"""Persist the model checker's settings without touching the Twitch Gist file."""

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote

import requests


DEFAULT_INTERVAL_MINUTES = 30
GIST_FILENAME = "model_checker.json"
Pair = tuple[str, str]


def validate_interval(minutes):
    if type(minutes) is not int or minutes <= 0:
        raise ValueError("Нужно положительное целое число минут")
    # Reject values outside the range of a representable duration.
    timedelta(minutes=minutes)
    return minutes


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
        self._other_users = {}

    def _user_key(self, user_id):
        # The same Gist may be shared or public. Don't publish Telegram IDs.
        return hmac.new(self._key, f"model-checker:{user_id}".encode(), hashlib.sha256).hexdigest()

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
        return minutes, tracked

    def serialize(self, minutes, tracked):
        users = self._other_users.copy()
        for user_id, watches in tracked.items():
            users[self._user_key(user_id)] = [
                {"provider": provider, "model": model, "interval_minutes": watch.interval_minutes, "state": watch.state}
                for (provider, model), watch in sorted(watches.items())
            ]
        return json.dumps({"version": 1, "interval_minutes": minutes, "users": users}, ensure_ascii=False, indent=2)

    def save(self, content):
        response = requests.patch(
            self.url, headers=self.headers, timeout=(5, 10), allow_redirects=False,
            json={"files": {GIST_FILENAME: {"content": content}}},
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected Gist response")
