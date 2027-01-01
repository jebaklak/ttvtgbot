import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests
from telegram.error import TelegramError

from checker_config import CheckerGist, GIST_FILENAME, Watch
from provider_bot import ProviderBot, initialize_bot
from test_models import Provider


class GistTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = 123456789
        self.pair = ("xingchi", "gpt-6")
        self.provider = Provider("xingchi", "https://api.example.test/v1", "provider-key", ("gpt-6",))
        self.files = {"streamers.json": {"content": '[{"login":"streamer"}]'}}
        self.get = self.enterContext(patch("checker_config.requests.get"))
        self.get.return_value.json.side_effect = lambda: {"files": self.files}
        self.write = self.enterContext(patch("checker_config.requests.patch", side_effect=self.store_patch))
        self.now = self.enterContext(patch("provider_bot.monotonic", return_value=0))
        self.check = self.enterContext(patch("provider_bot.check_model", return_value=("WORKING", "OK")))
        self.fetch = self.enterContext(patch(
            "provider_bot.fetch_available_models",
            return_value=(("gpt-6", "model-x"), None),
        ))
        self.bot = SimpleNamespace(send_message=AsyncMock(), set_my_commands=AsyncMock())
        self.app = Mock(bot=self.bot)
        self.app.create_task.side_effect = lambda coro, update: asyncio.create_task(coro)
        self.context = SimpleNamespace(args=[], application=self.app, bot=self.bot)
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=self.user),
                                      effective_chat=SimpleNamespace(type="private"),
                                      effective_message=SimpleNamespace(reply_text=AsyncMock(), delete=AsyncMock()))

    def store_patch(self, url, **kwargs):
        self.assertEqual(url, "https://api.github.com/gists/example")
        self.assertEqual(set(kwargs["json"]["files"]), {GIST_FILENAME})
        self.assertFalse(kwargs["allow_redirects"])
        self.files.update(kwargs["json"]["files"])
        return Mock(status_code=200)

    async def restart(self, bot_token="telegram-token"):
        self.store = CheckerGist("example", "github-token", bot_token)
        self.checker = ProviderBot({"xingchi": self.provider}, {self.user}, bot_token, store=self.store)
        self.app.bot_data = {"checker": self.checker}
        await initialize_bot(self.app)

    async def step(self, text):
        self.update.effective_message.text = text
        await self.checker.tracking_selection_message(self.update, self.context)

    async def add_provider(self, provider_id="openrouter", base_url="https://openrouter.ai/api/v1/",
                           api_type="2", api_key="sk-or-secret-123", models_choice="all",
                           available=None):
        if available is not None:
            self.fetch.return_value = available
        self.context.args = []
        await self.checker.add_provider_command(self.update, self.context)
        for value in (provider_id, base_url, api_type, api_key, models_choice):
            await self.step(value)

    async def select(self, command):
        self.context.args = []
        await command(self.update, self.context)
        self.update.effective_message.text = "1"
        for _ in range(2):
            await self.checker.tracking_selection_message(self.update, self.context)

    async def advance(self, minutes):
        self.now.return_value += minutes * 60
        await self.checker.scheduled_check(self.context)
        if self.checker.task:
            await self.checker.task

    async def test_first_run_creates_only_the_checker_file(self):
        await self.restart()
        self.get.assert_called_once()
        self.write.assert_called_once()
        self.assertEqual(self.files["streamers.json"]["content"], '[{"login":"streamer"}]')
        self.assertEqual(json.loads(self.files[GIST_FILENAME]["content"]),
                         {"version": 1, "interval_minutes": 30, "users": {}})

    async def test_restart_restores_intervals_and_both_online_and_offline_states(self):
        await self.restart()
        await self.select(self.checker.track_command)
        self.context.args = ["17"]
        await self.checker.interval_command(self.update, self.context)
        self.context.args = ["xingchi", "gpt-6", "3"]
        await self.checker.interval_command(self.update, self.context)
        await self.advance(3)
        self.bot.send_message.assert_awaited_once()
        content = self.files[GIST_FILENAME]["content"]
        for private in ("github-token", "telegram-token", "provider-key", str(self.user), "https://", "due_at"):
            self.assertNotIn(private, content)
        self.write.reset_mock()
        await self.restart()
        self.assertEqual(self.checker.interval_minutes, 17)
        watch = self.checker.tracked_models[self.user][self.pair]
        self.assertEqual((watch.interval_minutes, watch.state), (3, "online"))
        await self.advance(2)
        self.check.assert_called_once()
        await self.advance(1)
        self.assertEqual(self.check.call_count, 2)
        self.write.assert_not_called()
        self.bot.send_message.assert_awaited_once()
        self.check.return_value = ("ERROR", "HTTP 503: private provider details")
        await self.advance(3)
        self.assertIn("OFFLINE", self.bot.send_message.call_args.kwargs["text"])
        self.assertNotIn("private provider details", self.files[GIST_FILENAME]["content"])
        await self.restart()
        await self.advance(3)
        self.write.assert_called_once()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.check.return_value = ("WORKING", "OK")
        await self.advance(3)
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertIn("снова", self.bot.send_message.call_args.kwargs["text"])

    async def test_removing_last_watch_preserves_muted_mode_through_restart(self):
        await self.restart()
        await self.select(self.checker.track_command)
        await self.advance(30)
        await self.select(self.checker.untrack_command)
        await self.restart()
        self.assertEqual(self.checker.tracked_models, {self.user: {}})
        await self.advance(30)
        self.check.assert_called_once()
        await self.select(self.checker.track_command)
        await self.advance(30)
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_bad_or_truncated_config_never_gets_overwritten(self):
        for file in ({"truncated": True, "content": "{}"}, {"content": "{"},
                     {"content": '{"version":1,"interval_minutes":0,"users":{}}'},
                     {"content": '{"version":2,"interval_minutes":15,"users":{}}'}):
            self.files[GIST_FILENAME] = file
            with self.subTest(file=file), self.assertLogs("provider_bot", level="ERROR"):
                await self.restart()
                await self.advance(30)
                self.context.args = ["5"]
                await self.checker.interval_command(self.update, self.context)
                self.assertFalse(self.checker.config_ready)
                self.assertIn("паузе", self.update.effective_message.reply_text.call_args.args[0])
        self.write.assert_not_called()
        self.check.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    async def test_read_failure_recovers_before_any_automatic_requests(self):
        self.get.side_effect = requests.Timeout("github-token")
        with self.assertLogs("provider_bot", level="ERROR") as logs:
            await self.restart()
        self.assertNotIn("github-token", str(logs.output))
        self.write.assert_not_called()
        self.get.side_effect = None
        content = self.store.serialize(7, {self.user: {self.pair: Watch(state="online")}})
        self.files[GIST_FILENAME] = {"content": content}
        await self.advance(1)
        self.assertEqual(self.checker.interval_minutes, 7)
        self.check.assert_not_called()
        await self.advance(7)
        self.check.assert_called_once()
        self.bot.send_message.assert_not_awaited()
        self.write.assert_not_called()

    async def test_temporary_write_failure_retries_without_new_alert_or_request(self):
        await self.restart()
        await self.select(self.checker.track_command)
        self.write.side_effect = requests.HTTPError("temporary")
        with self.assertLogs("provider_bot", level="ERROR"):
            await self.advance(30)
        self.assertTrue(self.checker.save_pending)
        self.write.side_effect = self.store_patch
        await self.advance(1)
        self.assertFalse(self.checker.save_pending)
        self.check.assert_called_once()
        self.bot.send_message.assert_awaited_once()
        await self.restart()
        self.assertEqual(self.checker.tracked_models[self.user][self.pair].state, "online")

    async def test_only_allowed_users_restored_and_inactive_settings_preserved(self):
        await self.restart()
        users = {self.user: {}, 456: {self.pair: Watch(2, "offline")}}
        self.files[GIST_FILENAME] = {"content": self.store.serialize(10, users)}
        await self.restart()
        self.assertEqual(self.checker.tracked_models, {self.user: {}})
        await self.advance(10)
        self.check.assert_not_called()
        await self.checker.save_config()
        loaded = self.store.load({self.user, 456})
        self.assertEqual(loaded.interval_minutes, 10)
        self.assertEqual(loaded.tracked_models, users)
        self.assertEqual(loaded.providers, {})

    async def test_add_provider_from_bot_is_encrypted_persisted_and_restored(self):
        await self.restart()
        self.write.reset_mock()
        await self.add_provider()
        self.update.effective_message.delete.assert_awaited_once()
        self.fetch.assert_called_once()
        self.assertEqual(self.fetch.call_args.args[0].base_url, "https://openrouter.ai/api/v1")
        self.assertEqual(self.fetch.call_args.args[0].api_key, "sk-or-secret-123")
        self.write.assert_called_once()
        content = self.files[GIST_FILENAME]["content"]
        raw = json.loads(content)
        self.assertEqual(set(raw["providers"]), {"openrouter"})
        blob = raw["providers"]["openrouter"]
        self.assertTrue(blob.startswith("v1:"))
        for private in ("sk-or-secret-123", "openrouter.ai", "model-x"):
            self.assertNotIn(private, blob)
        self.assertNotIn("sk-or-secret-123", repr(self.checker.persisted_providers["openrouter"]))
        provider = self.checker.providers["openrouter"]
        self.assertEqual((provider.base_url, provider.api_type, provider.models),
                         ("https://openrouter.ai/api/v1", "chat_completions", ("gpt-6", "model-x")))
        self.assertEqual(provider.api_key, "sk-or-secret-123")
        self.assertIn("sk-or-secret-123", self.checker.secrets)
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("openrouter добавлен", confirmation)
        self.assertNotIn("sk-or-secret-123", confirmation)
        self.assertEqual(self.files["streamers.json"]["content"], '[{"login":"streamer"}]')

        self.write.reset_mock()
        await self.restart()
        self.write.assert_not_called()
        restored = self.checker.providers["openrouter"]
        self.assertEqual((restored.base_url, restored.api_type, restored.models, restored.api_key),
                         ("https://openrouter.ai/api/v1", "chat_completions", ("gpt-6", "model-x"),
                          "sk-or-secret-123"))
        self.update.effective_message.reply_text.reset_mock()
        self.context.args = ["openrouter", "model-x"]
        await self.checker.check_command(self.update, self.context)
        await self.checker.task
        self.assertEqual(self.check.call_args.args[0], "model-x")
        self.assertEqual(self.check.call_args.args[1].id, "openrouter")
        self.assertIn("openrouter / model-x: WORKING", self.update.effective_message.reply_text.call_args.args[0])

    async def test_add_provider_validates_each_step_and_never_echoes_key(self):
        await self.restart()
        self.write.reset_mock()
        self.context.args = []
        await self.checker.add_provider_command(self.update, self.context)
        await self.step("Bad-ID")
        self.assertIn("ID провайдера", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_setups[self.user].step, "id")
        await self.step("new_provider")
        self.assertIn("Шаг 2/5", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("ftp://example.test/v1")
        self.assertIn("URL", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("https://new.example.test/v1")
        await self.step("3")
        self.assertIn("Тип API", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_setups[self.user].step, "api_type")
        await self.step("1")
        self.assertIn("Шаг 4/5", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("bad key with spaces")
        error = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("без пробелов", error)
        self.assertNotIn("bad key", error)
        self.assertEqual(self.checker.provider_setups[self.user].step, "api_key")
        self.write.assert_not_called()
        self.assertEqual(self.update.effective_message.delete.await_count, 1)
        await self.step("valid-key-123")
        self.assertEqual(self.update.effective_message.delete.await_count, 2)
        self.assertEqual(self.checker.provider_setups[self.user].step, "models")
        self.fetch.assert_called_once()
        discovery = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Доступные модели", discovery)
        self.assertIn("1. gpt-6", discovery)
        self.assertIn("2. model-x", discovery)
        self.assertNotIn("valid-key-123", discovery)
        self.write.assert_not_called()
        await self.step("2")
        self.write.assert_called_once()
        provider = self.checker.providers["new_provider"]
        self.assertEqual((provider.api_type, provider.base_url, provider.models),
                         ("responses", "https://new.example.test/v1", ("model-x",)))
        self.assertIn("new_provider добавлен", self.bot.send_message.call_args.kwargs["text"])
        self.assertNotIn(self.user, self.checker.provider_setups)

    async def test_discovered_models_selection_validation_and_manual_override(self):
        await self.restart()
        self.write.reset_mock()
        self.context.args = []
        await self.checker.add_provider_command(self.update, self.context)
        for value in ("new_provider", "https://new.example.test/v1", "1", "valid-key-123"):
            await self.step(value)
        for invalid, expected in (("3", "от 1 до 2"), ("missing", "Нет в списке доступных моделей"),
                                  ("bad model", "Отправьте номера моделей")):
            await self.step(invalid)
            self.assertIn(expected, self.bot.send_message.call_args.kwargs["text"])
            self.assertEqual(self.checker.provider_setups[self.user].step, "models")
            self.write.assert_not_called()
        await self.step("manual")
        self.assertIn("Ручной ввод моделей", self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.checker.provider_setups[self.user].step, "models_manual")
        await self.step("custom-model")
        self.assertEqual(self.checker.providers["new_provider"].models, ("custom-model",))
        self.write.assert_called_once()

    async def test_add_provider_falls_back_to_manual_models_when_discovery_fails(self):
        await self.restart()
        self.write.reset_mock()
        await self.add_provider(
            api_key="sk-or-secret-123", models_choice="m1, m2",
            available=((), "HTTP 404: Not Found"),
        )
        messages = "\n".join(call.kwargs["text"] for call in self.bot.send_message.call_args_list)
        self.assertIn("Не удалось получить список доступных моделей", messages)
        self.assertIn("HTTP 404", messages)
        self.assertNotIn("sk-or-secret-123", messages)
        self.assertEqual(self.checker.providers["openrouter"].models, ("m1", "m2"))
        self.assertNotIn(self.user, self.checker.provider_setups)
        self.write.assert_called_once()

    async def test_key_delete_failure_still_adds_and_warns(self):
        await self.restart()
        self.update.effective_message.delete.side_effect = TelegramError("cannot delete")
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.add_provider()
        messages = "\n".join(call.kwargs["text"] for call in self.bot.send_message.call_args_list)
        self.assertIn("Не удалось удалить сообщение с ключом", messages)
        self.assertIn("openrouter", self.checker.providers)
        self.assertNotIn("sk-or-secret-123", self.files[GIST_FILENAME]["content"])
        self.assertNotIn("sk-or-secret-123", messages)

    async def test_edit_provider_models_discovers_selects_and_persists(self):
        await self.restart()
        await self.add_provider()
        self.context.args = []
        await self.checker.track_command(self.update, self.context)
        await self.step("2")
        await self.step("2")
        self.assertIn(("openrouter", "model-x"), self.checker.tracked_models[self.user])
        self.write.reset_mock()
        self.fetch.reset_mock()
        self.fetch.return_value = (("gpt-6", "model-x", "new-model"), None)
        self.bot.send_message.reset_mock()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. openrouter", prompt)
        await self.step("9")
        self.assertIn("от 1 до 1", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_edits[self.user].step, "provider")
        await self.step("1")
        menu = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("URL: https://openrouter.ai/api/v1", menu)
        self.assertIn("Тип API: chat_completions", menu)
        self.assertIn("2. API-ключ", menu)
        self.assertNotIn("sk-or-secret-123", menu)
        await self.step("5")
        self.assertIn("от 1 до 4", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_edits[self.user].step, "menu")
        await self.step("1")
        self.fetch.assert_called_once()
        fetched = self.fetch.call_args.args[0]
        self.assertEqual(
            (fetched.id, fetched.base_url, fetched.api_key, fetched.api_type),
            ("openrouter", "https://openrouter.ai/api/v1", "sk-or-secret-123", "chat_completions"),
        )
        discovery = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("1. gpt-6 (настроена)", discovery)
        self.assertIn("2. model-x (настроена)", discovery)
        self.assertIn("3. new-model", discovery)
        self.assertNotIn("sk-or-secret-123", discovery)
        self.assertEqual(self.checker.provider_edits[self.user].step, "models")
        await self.step("4")
        self.assertIn("от 1 до 3", self.bot.send_message.call_args.kwargs["text"])
        self.write.assert_not_called()
        await self.step("1,3")
        self.write.assert_called_once()
        self.assertNotIn(self.user, self.checker.provider_edits)
        provider = self.checker.providers["openrouter"]
        self.assertEqual(provider.models, ("gpt-6", "new-model"))
        self.assertEqual(
            (provider.base_url, provider.api_type, provider.api_key),
            ("https://openrouter.ai/api/v1", "chat_completions", "sk-or-secret-123"),
        )
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("openrouter обновлён", confirmation)
        self.assertIn("model-x", confirmation)
        self.assertNotIn("sk-or-secret-123", confirmation)
        self.assertIn(("openrouter", "model-x"), self.checker.tracked_models[self.user])
        raw = json.loads(self.files[GIST_FILENAME]["content"])
        blob = raw["providers"]["openrouter"]
        self.assertTrue(blob.startswith("v1:"))
        for private in ("sk-or-secret-123", "new-model", "openrouter.ai"):
            self.assertNotIn(private, blob)
        self.write.reset_mock()
        await self.restart()
        self.write.assert_not_called()
        restored = self.checker.providers["openrouter"]
        self.assertEqual(
            (restored.models, restored.api_key, restored.api_type),
            (("gpt-6", "new-model"), "sk-or-secret-123", "chat_completions"),
        )
        self.assertIn(("openrouter", "model-x"), self.checker.tracked_models[self.user])

    async def test_edit_provider_models_manual_mode_and_validation(self):
        await self.restart()
        await self.add_provider()
        self.write.reset_mock()
        self.bot.send_message.reset_mock()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("1")
        self.assertEqual(self.checker.provider_edits[self.user].step, "models")
        await self.step("missing")
        self.assertIn("Нет в списке доступных моделей", self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.checker.provider_edits[self.user].step, "models")
        await self.step("manual")
        self.assertIn("Ручной ввод моделей", self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.checker.provider_edits[self.user].step, "models_manual")
        await self.step("bad model")
        self.assertIn("без пробелов", self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.checker.provider_edits[self.user].step, "models_manual")
        self.write.assert_not_called()
        await self.step("custom-one, custom-two")
        self.write.assert_called_once()
        self.assertNotIn(self.user, self.checker.provider_edits)
        provider = self.checker.providers["openrouter"]
        self.assertEqual(provider.models, ("custom-one", "custom-two"))
        self.assertEqual(provider.api_key, "sk-or-secret-123")

    async def test_edit_provider_models_falls_back_to_manual_when_discovery_fails(self):
        await self.restart()
        await self.add_provider()
        self.write.reset_mock()
        self.bot.send_message.reset_mock()
        self.fetch.reset_mock()
        self.fetch.return_value = ((), "HTTP 404: sk-or-secret-123 missing")
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("1")
        failure = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Не удалось получить список доступных моделей", failure)
        self.assertIn("HTTP 404", failure)
        self.assertIn("[REDACTED]", failure)
        self.assertNotIn("sk-or-secret-123", failure)
        self.assertEqual(self.checker.provider_edits[self.user].step, "models_manual")
        await self.step("m1, m2")
        self.write.assert_called_once()
        self.assertEqual(self.checker.providers["openrouter"].models, ("m1", "m2"))
        self.assertNotIn(self.user, self.checker.provider_edits)

    async def test_edit_provider_api_key_deletes_message_encrypts_and_redacts(self):
        await self.restart()
        await self.add_provider()
        self.write.reset_mock()
        self.bot.send_message.reset_mock()
        old_blob = json.loads(self.files[GIST_FILENAME]["content"])["providers"]["openrouter"]
        delete_before = self.update.effective_message.delete.await_count
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("2")
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("API-ключа", prompt)
        self.assertIn("без пробелов", prompt)
        await self.step("bad key with spaces")
        self.assertEqual(self.update.effective_message.delete.await_count, delete_before + 1)
        error = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("без пробелов", error)
        self.assertNotIn("bad key", error)
        self.assertEqual(self.checker.provider_edits[self.user].step, "api_key")
        self.write.assert_not_called()
        new_key = "sk-or-new-secret-456"
        await self.step(new_key)
        self.assertEqual(self.update.effective_message.delete.await_count, delete_before + 2)
        self.write.assert_called_once()
        self.assertNotIn(self.user, self.checker.provider_edits)
        provider = self.checker.providers["openrouter"]
        self.assertEqual(provider.api_key, new_key)
        self.assertEqual(
            (provider.base_url, provider.api_type, provider.models),
            ("https://openrouter.ai/api/v1", "chat_completions", ("gpt-6", "model-x")),
        )
        self.assertIn(new_key, self.checker.secrets)
        self.assertNotIn("sk-or-secret-123", self.checker.secrets)
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("API-ключ", confirmation)
        self.assertIn("обновлён", confirmation)
        self.assertNotIn(new_key, confirmation)
        self.assertNotIn("sk-or-secret-123", confirmation)
        self.fetch.assert_called_once()
        content = self.files[GIST_FILENAME]["content"]
        self.assertNotIn(new_key, content)
        self.assertNotIn("sk-or-secret-123", content)
        self.assertNotEqual(json.loads(content)["providers"]["openrouter"], old_blob)
        await self.restart()
        self.assertEqual(self.checker.providers["openrouter"].api_key, new_key)

    async def test_edit_provider_key_delete_failure_still_saves_and_warns(self):
        await self.restart()
        await self.add_provider()
        self.write.reset_mock()
        self.bot.send_message.reset_mock()
        self.update.effective_message.delete.side_effect = TelegramError("cannot delete")
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("2")
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.step("bad key with spaces")
        self.assertIn("Не удалось удалить сообщение с ключом",
                      self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.checker.provider_edits[self.user].step, "api_key")
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.step("sk-or-new-secret-456")
        self.assertIn("Не удалось удалить сообщение с ключом",
                      self.bot.send_message.call_args.kwargs["text"])
        self.write.assert_called_once()
        self.assertEqual(self.checker.providers["openrouter"].api_key, "sk-or-new-secret-456")
        messages = "\n".join(call.kwargs["text"] for call in self.bot.send_message.call_args_list)
        self.assertNotIn("sk-or-new-secret-456", messages)
        self.assertNotIn("bad key", messages)

    async def test_edit_provider_url_and_api_type_validate_and_persist(self):
        await self.restart()
        await self.add_provider()
        self.write.reset_mock()
        self.bot.send_message.reset_mock()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("3")
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Текущий URL: https://openrouter.ai/api/v1", prompt)
        await self.step("ftp://bad")
        self.assertIn("URL", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_edits[self.user].step, "base_url")
        self.write.assert_not_called()
        await self.step("https://new.example.test/api/")
        self.write.assert_called_once()
        self.assertNotIn(self.user, self.checker.provider_edits)
        provider = self.checker.providers["openrouter"]
        self.assertEqual(provider.base_url, "https://new.example.test/api")
        self.assertEqual(
            (provider.api_type, provider.api_key, provider.models),
            ("chat_completions", "sk-or-secret-123", ("gpt-6", "model-x")),
        )
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("https://new.example.test/api", confirmation)
        self.assertNotIn("sk-or-secret-123", confirmation)
        self.fetch.assert_called_once()
        self.write.reset_mock()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.step("4")
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Текущий тип API: chat_completions", prompt)
        await self.step("3")
        self.assertIn("Тип API", self.update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.checker.provider_edits[self.user].step, "api_type")
        self.write.assert_not_called()
        await self.step("1")
        self.write.assert_called_once()
        provider = self.checker.providers["openrouter"]
        self.assertEqual(provider.api_type, "responses")
        self.assertEqual(
            (provider.base_url, provider.api_key, provider.models),
            ("https://new.example.test/api", "sk-or-secret-123", ("gpt-6", "model-x")),
        )
        self.assertIn("responses", self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual(self.fetch.call_count, 1)
        await self.restart()
        restored = self.checker.providers["openrouter"]
        self.assertEqual(
            (restored.base_url, restored.api_type, restored.api_key, restored.models),
            ("https://new.example.test/api", "responses", "sk-or-secret-123", ("gpt-6", "model-x")),
        )

    async def test_edit_provider_requires_bot_provider_access_and_cancel(self):
        await self.restart()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        self.assertIn("Нет провайдеров", self.update.effective_message.reply_text.call_args.args[0])
        self.assertNotIn(self.user, self.checker.provider_edits)
        await self.add_provider()
        self.context.args = ["openrouter"]
        await self.checker.edit_provider_command(self.update, self.context)
        self.assertIn("без аргументов", self.update.effective_message.reply_text.call_args.args[0])
        self.assertNotIn(self.user, self.checker.provider_edits)
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        self.assertEqual(self.checker.provider_edits[self.user].step, "menu")
        await self.checker.help_command(self.update, self.context)
        self.assertNotIn(self.user, self.checker.provider_edits)
        self.assertIn("/editprovider", self.update.effective_message.reply_text.call_args.args[0])
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        await self.checker.cancel_command(self.update, self.context)
        self.assertIn("Редактирование провайдера отменено",
                      self.update.effective_message.reply_text.call_args.args[0])
        self.assertNotIn(self.user, self.checker.provider_edits)
        self.update.effective_user.id = 999
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        self.assertNotIn(999, self.checker.provider_edits)
        self.update.effective_user.id = self.user
        self.update.effective_chat.type = "group"
        await self.checker.edit_provider_command(self.update, self.context)
        self.assertNotIn(self.user, self.checker.provider_edits)
        self.update.effective_chat.type = "private"
        self.checker.config_ready = False
        await self.checker.edit_provider_command(self.update, self.context)
        self.assertNotIn(self.user, self.checker.provider_edits)
        self.assertIn("паузе", self.update.effective_message.reply_text.call_args.args[0])

    async def test_edit_provider_handles_provider_disappearing(self):
        await self.restart()
        await self.add_provider()
        self.bot.send_message.reset_mock()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        await self.step("1")
        self.checker.persisted_providers.pop("openrouter")
        self.checker.refresh_providers()
        await self.step("2")
        self.assertIn("больше не настроен", self.bot.send_message.call_args.kwargs["text"])
        self.assertNotIn(self.user, self.checker.provider_edits)

    async def test_add_provider_rejects_existing_ids_and_requires_access(self):
        await self.restart()
        await self.add_provider()
        for provider_id in ("xingchi", "openrouter"):
            self.context.args = []
            await self.checker.add_provider_command(self.update, self.context)
            await self.step(provider_id)
            text = self.update.effective_message.reply_text.call_args.args[0]
            self.assertIn("уже настроен", text)
            self.assertIn("/delprovider", text)
            self.assertEqual(self.checker.provider_setups[self.user].step, "id")
            await self.checker.cancel_command(self.update, self.context)
            self.assertNotIn(self.user, self.checker.provider_setups)
            self.assertIn("отменено", self.update.effective_message.reply_text.call_args.args[0])

        self.update.effective_user.id = 999
        self.context.args = []
        await self.checker.add_provider_command(self.update, self.context)
        self.assertNotIn(999, self.checker.provider_setups)
        self.update.effective_user.id = self.user
        self.update.effective_chat.type = "group"
        await self.checker.add_provider_command(self.update, self.context)
        self.assertNotIn(self.user, self.checker.provider_setups)
        self.update.effective_chat.type = "private"
        self.checker.config_ready = False
        await self.checker.add_provider_command(self.update, self.context)
        self.assertNotIn(self.user, self.checker.provider_setups)
        self.assertIn("паузе", self.update.effective_message.reply_text.call_args.args[0])

    async def test_delete_provider_keeps_tracked_models_and_allows_re_adding(self):
        await self.restart()
        await self.add_provider()
        await self.checker.track_command(self.update, self.context)
        self.assertIn("2. openrouter", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("2")
        self.assertIn("2. model-x", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("2")
        self.assertEqual(set(self.checker.tracked_models[self.user]), {("openrouter", "model-x")})
        self.write.reset_mock()
        self.context.args = []
        await self.checker.del_provider_command(self.update, self.context)
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. openrouter", prompt)
        await self.step("1")
        self.assertNotIn("openrouter", self.checker.providers)
        self.assertNotIn("openrouter", self.checker.persisted_providers)
        self.assertIn(("openrouter", "model-x"), self.checker.tracked_models[self.user])
        saved = json.loads(self.files[GIST_FILENAME]["content"])
        self.assertNotIn("providers", saved)
        self.write.assert_called_once()
        reply = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("удалён", reply)
        self.assertIn("Отслеживаемые модели", reply)
        await self.restart()
        self.assertNotIn("openrouter", self.checker.providers)
        self.assertIn(("openrouter", "model-x"), self.checker.tracked_models[self.user])
        await self.checker.del_provider_command(self.update, self.context)
        self.assertIn("Нет провайдеров", self.update.effective_message.reply_text.call_args.args[0])

    async def test_wrong_bot_token_marks_provider_unreadable_and_allows_removal(self):
        await self.restart()
        await self.add_provider()
        blob = json.loads(self.files[GIST_FILENAME]["content"])["providers"]["openrouter"]
        self.write.reset_mock()
        with self.assertLogs("provider_bot", level="WARNING") as logs:
            await self.restart(bot_token="different-token")
        self.assertIn("openrouter", "".join(logs.output))
        self.assertNotIn("openrouter", self.checker.providers)
        self.assertEqual(self.checker.unreadable_providers, {"openrouter": blob})
        self.assertEqual(json.loads(self.files[GIST_FILENAME]["content"])["providers"]["openrouter"], blob)
        self.write.assert_not_called()
        await self.checker.providers_command(self.update, self.context)
        text = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("openrouter", text)
        self.assertIn("не удалось расшифровать", text)
        self.assertNotIn("sk-or-secret-123", text)
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        text = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("Нет провайдеров", text)
        self.assertIn("openrouter", text)
        self.assertIn("/delprovider", text)
        self.assertNotIn(self.user, self.checker.provider_edits)
        await self.checker.del_provider_command(self.update, self.context)
        self.assertIn("(не удалось расшифровать)", self.update.effective_message.reply_text.call_args.args[0])
        await self.step("1")
        self.assertEqual(self.checker.unreadable_providers, {})
        self.assertNotIn("providers", json.loads(self.files[GIST_FILENAME]["content"]))
        self.write.assert_called_once()

    async def test_tampered_provider_blob_is_preserved_but_never_used(self):
        await self.restart()
        await self.add_provider()
        raw = json.loads(self.files[GIST_FILENAME]["content"])
        blob = raw["providers"]["openrouter"]
        middle = len(blob) // 2
        raw["providers"]["openrouter"] = blob[:middle] + ("A" if blob[middle] != "A" else "B") + blob[middle + 1:]
        tampered = json.dumps(raw)
        self.files[GIST_FILENAME]["content"] = tampered
        self.write.reset_mock()
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.restart()
        self.assertNotIn("openrouter", self.checker.providers)
        self.assertEqual(self.checker.unreadable_providers["openrouter"], raw["providers"]["openrouter"])
        self.write.assert_not_called()
        self.assertEqual(self.files[GIST_FILENAME]["content"], tampered)
