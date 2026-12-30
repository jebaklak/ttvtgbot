import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests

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
        self.bot = SimpleNamespace(send_message=AsyncMock(), set_my_commands=AsyncMock())
        self.app = Mock(bot=self.bot)
        self.app.create_task.side_effect = lambda coro, update: asyncio.create_task(coro)
        self.context = SimpleNamespace(args=[], application=self.app, bot=self.bot)
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=self.user),
                                      effective_chat=SimpleNamespace(type="private"),
                                      effective_message=SimpleNamespace(reply_text=AsyncMock()))

    def store_patch(self, url, **kwargs):
        self.assertEqual(url, "https://api.github.com/gists/example")
        self.assertEqual(set(kwargs["json"]["files"]), {GIST_FILENAME})
        self.assertFalse(kwargs["allow_redirects"])
        self.files.update(kwargs["json"]["files"])
        return Mock(status_code=200)

    async def restart(self):
        self.store = CheckerGist("example", "github-token", "telegram-token")
        self.checker = ProviderBot({"xingchi": self.provider}, {self.user}, "telegram-token", store=self.store)
        self.app.bot_data = {"checker": self.checker}
        await initialize_bot(self.app)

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
        self.assertEqual(self.store.load({self.user, 456}), (10, users))
