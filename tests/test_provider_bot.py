import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Conflict, Forbidden
from telegram.ext import JobQueue

from provider_bot import ProviderBot, initialize_bot, load_allowed_user_ids, on_error, parse_check_interval
from test_models import Provider


class UtilityTests(unittest.TestCase):
    def test_allowlist_is_closed_by_default(self):
        self.assertEqual(load_allowed_user_ids(""), set())
        self.assertEqual(load_allowed_user_ids("123, 456,123"), {123, 456})
        for value in ("-123", "0", "123,", "all", "123.5"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_allowed_user_ids(value)

    def test_interval_parser(self):
        self.assertEqual(parse_check_interval("30"), 30)
        self.assertEqual(parse_check_interval(" 15 "), 15)
        for value in ("", "0", "-5", "1.5", "nan", "inf", "abc"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_check_interval(value)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        clock = patch("provider_bot.monotonic", return_value=0)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.provider = Provider("xingchi", "https://example.test/v1", "private-test-api-key", ("gpt-6", "gpt-6-sol"))
        self.checker = ProviderBot({"xingchi": self.provider}, {123}, "private-test-bot-token")
        self.now.return_value = 1800
        self.message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
        self.update = SimpleNamespace(
            effective_chat=SimpleNamespace(type="private"),
            effective_user=SimpleNamespace(id=123), effective_message=self.message,
        )
        application = Mock()
        application.create_task.side_effect = lambda coroutine, update: asyncio.create_task(coroutine)
        self.context = SimpleNamespace(args=[], application=application, bot=SimpleNamespace(send_message=AsyncMock()))
        self.check_patch = patch("provider_bot.check_model", return_value=("WORKING", "OK"))
        self.check_model = self.check_patch.start()
        self.addCleanup(self.check_patch.stop)
        delay_patch = patch("provider_bot.DELAY_BETWEEN_MODELS", 0)
        delay_patch.start()
        self.addCleanup(delay_patch.stop)

    async def test_unauthorized_user_cannot_spend_credits(self):
        self.update.effective_user.id = 999
        await self.checker.check_command(self.update, self.context)
        self.check_model.assert_not_called()
        self.context.application.create_task.assert_not_called()

    async def test_group_checks_are_rejected(self):
        self.update.effective_chat.type = "group"
        await self.checker.check_command(self.update, self.context)
        self.check_model.assert_not_called()

    async def test_id_is_available_without_access(self):
        self.checker.allowed_user_ids.clear()
        await self.checker.id_command(self.update, self.context)
        self.assertIn("123", self.message.reply_text.call_args.args[0])

    async def test_providers_does_not_disclose_keys(self):
        await self.checker.providers_command(self.update, self.context)
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("xingchi", text)
        self.assertIn("/available", text)
        self.assertNotIn(self.provider.api_key, text)

    async def test_available_fetches_models_for_providers_with_keys(self):
        self.checker.providers["other"] = Provider("other", "https://example.test/v1", "", ("gpt-6",))
        with patch("provider_bot.fetch_available_models",
                   return_value=(("gpt-6", "gpt-6-sol"), None)) as fetch:
            await self.checker.available_command(self.update, self.context)
        fetch.assert_called_once_with(self.provider)
        self.check_model.assert_not_called()
        first = self.message.reply_text.call_args_list[0].args[0]
        self.assertIn("xingchi", first)
        text = "\n".join(call.args[0] for call in self.message.reply_text.call_args_list)
        self.assertIn("• gpt-6", text)
        self.assertIn("• gpt-6-sol", text)
        self.assertIn("Пропущены провайдеры без ключей: other", text)
        self.assertIn("не гарантирует доступ", text)
        self.assertNotIn(self.provider.api_key, text)

    async def test_available_validates_provider_and_requires_keys(self):
        with patch("provider_bot.fetch_available_models") as fetch:
            for args, expected in ((["missing"], "Неизвестный провайдер"),
                                   (["xingchi", "extra"], "Использование: /available"),
                                   (["xingchi", "xingchi"], "Использование: /available")):
                self.context.args = args
                await self.checker.available_command(self.update, self.context)
                self.assertIn(expected, self.message.reply_text.call_args.args[0])
            self.context.args = []
            self.checker.providers["xingchi"] = Provider("xingchi", "https://example.test/v1", "", ("gpt-6",))
            await self.checker.available_command(self.update, self.context)
            self.assertIn("XINGCHI_API_KEY", self.message.reply_text.call_args.args[0])
            fetch.assert_not_called()

    async def test_available_one_provider_redacts_errors_and_rejects_unauthorized(self):
        with patch("provider_bot.fetch_available_models",
                   return_value=((), f"HTTP 401: {self.provider.api_key}")) as fetch:
            self.context.args = ["xingchi"]
            await self.checker.available_command(self.update, self.context)
            fetch.assert_called_once_with(self.provider)
            text = "\n".join(call.args[0] for call in self.message.reply_text.call_args_list)
            self.assertIn("HTTP 401", text)
            self.assertIn("[REDACTED]", text)
            self.assertNotIn(self.provider.api_key, text)

            self.message.reply_text.reset_mock()
            self.context.args = []
            self.update.effective_user.id = 999
            await self.checker.available_command(self.update, self.context)
            self.assertNotIn("xingchi", self.message.reply_text.call_args.args[0])
            self.update.effective_user.id = 123
            self.update.effective_chat.type = "group"
            await self.checker.available_command(self.update, self.context)
            self.assertEqual(fetch.call_count, 1)

    async def test_all_models_produce_text_report_without_attachments(self):
        await self.checker.check_command(self.update, self.context)
        await self.checker.task
        self.assertEqual(self.check_model.call_count, 2)
        self.assertIn("2/2", self.checker.progress)
        self.assertIn("Работают: 2", self.checker.progress)
        text = self.message.reply_text.call_args.args[0]
        self.assertIn("gpt-6-sol", text)
        self.assertNotIn(self.provider.api_key, text)
        self.message.reply_document.assert_not_called()

    async def test_one_model_can_be_selected(self):
        self.context.args = ["xingchi", "gpt-6-sol"]
        await self.checker.check_command(self.update, self.context)
        await self.checker.task
        self.check_model.assert_called_once()
        self.assertEqual(self.check_model.call_args.args[:2], ("gpt-6-sol", self.provider))

    async def test_invalid_provider_or_model_does_not_run(self):
        for args in (["missing"], ["xingchi", "unconfigured"], ["xingchi", "gpt-6", "extra"]):
            self.context.args = args
            await self.checker.check_command(self.update, self.context)
        self.context.application.create_task.assert_not_called()
        self.check_model.assert_not_called()

    async def test_missing_key_does_not_start_task(self):
        self.checker.providers["xingchi"] = Provider("xingchi", "https://example.test/v1", "", ("gpt-6",))
        await self.checker.check_command(self.update, self.context)
        self.context.application.create_task.assert_not_called()
        self.assertIn("XINGCHI_API_KEY", self.message.reply_text.call_args.args[0])

    async def test_providers_without_keys_are_skipped(self):
        self.checker.providers["other"] = Provider("other", "https://example.test/v1", "", ("gpt-6",))
        await self.checker.check_command(self.update, self.context)
        await self.checker.task
        first_reply = self.message.reply_text.call_args_list[0].args[0]
        self.assertIn("other", first_reply)
        self.assertEqual(self.check_model.call_count, 2)

    async def test_duplicate_job_is_rejected(self):
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        await self.checker.check_command(self.update, self.context)
        self.context.application.create_task.assert_not_called()

    async def test_only_owner_can_cancel(self):
        self.checker.allowed_user_ids.add(456)
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        self.checker.owner_id = 456
        await self.checker.cancel_command(self.update, self.context)
        self.assertFalse(self.checker.cancel_event.is_set())
        self.update.effective_user.id = 456
        await self.checker.cancel_command(self.update, self.context)
        self.assertTrue(self.checker.cancel_event.is_set())

    async def test_pre_cancelled_job_makes_no_requests(self):
        self.checker.cancel_event.set()
        await self.checker.run_checks(self.message, [(self.provider, "gpt-6")])
        self.check_model.assert_not_called()
        self.message.reply_document.assert_not_called()

    async def test_errors_are_reported_as_text_and_keys_are_redacted(self):
        self.check_model.return_value = ("ERROR", self.provider.api_key)
        await self.checker.run_checks(self.message, [(self.provider, "gpt-6")])
        text = self.message.reply_text.call_args.args[0]
        self.assertNotIn(self.provider.api_key, text)
        self.assertIn("[REDACTED]", text)
        self.assertIn("ERROR", text)
        self.message.reply_document.assert_not_called()

    async def test_warnings_include_details_in_text_report(self):
        self.check_model.return_value = ("WARNING", "Response incomplete")
        await self.checker.run_checks(self.message, [(self.provider, "gpt-6")])
        self.assertIn("Response incomplete", self.message.reply_text.call_args.args[0])

    async def test_chunking_accounts_for_emoji(self):
        await self.checker.send_text(self.message, "😀" * 5000)
        self.assertEqual(self.message.reply_text.call_count, 3)
        for call in self.message.reply_text.call_args_list:
            self.assertLessEqual(len(call.args[0].encode("utf-16-le")) // 2, 4096)

    async def test_status_does_not_make_api_calls(self):
        await self.checker.status_command(self.update, self.context)
        self.check_model.assert_not_called()
        self.assertIn("30 мин.", self.message.reply_text.call_args.args[0])

    async def test_default_schedule_starts_after_thirty_minutes(self):
        for minute in range(1, 30):
            self.now.return_value = minute * 60
            await self.checker.scheduled_check(self.context)
        self.context.application.create_task.assert_not_called()
        self.now.return_value = 1800
        await self.checker.scheduled_check(self.context)
        await self.checker.task
        self.assertEqual(self.check_model.call_count, 2)
        self.assertEqual(self.checker.global_due, 3600)

    async def test_initialization_keeps_commands_and_registers_schedule(self):
        application = self.context.application
        application.bot.set_my_commands = AsyncMock()
        application.bot_data = {"checker": self.checker}
        await initialize_bot(application)
        names = {command.command for command in application.bot.set_my_commands.call_args.args[0]}
        self.assertTrue({"start", "providers", "available", "addprovider", "editprovider",
                         "delprovider", "models", "check", "status", "cancel", "id", "interval",
                         "modelinterval", "track", "untrack", "tracking"} <= names)
        application.job_queue.run_repeating.assert_called_once()

    async def test_scheduled_check_broadcasts_to_allowed_users(self):
        self.checker.allowed_user_ids.add(456)
        await self.checker.scheduled_check(self.context)
        await self.checker.task
        self.assertEqual(self.check_model.call_count, 2)
        calls = self.context.bot.send_message.call_args_list
        self.assertEqual([call.kwargs["chat_id"] for call in calls], [123, 456])
        for call in calls:
            self.assertIn("Автоотчёт", call.kwargs["text"])
            self.assertIn("gpt-6-sol", call.kwargs["text"])
        self.message.reply_document.assert_not_called()

    async def test_no_auto_requests_without_allowed_recipients(self):
        self.checker.allowed_user_ids.clear()
        await self.checker.scheduled_check(self.context)
        self.context.application.create_task.assert_not_called()
        self.check_model.assert_not_called()

    async def test_no_auto_requests_without_provider_keys(self):
        self.checker.providers["xingchi"] = Provider("xingchi", "https://example.test/v1", "", ("gpt-6",))
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.checker.scheduled_check(self.context)
        self.context.application.create_task.assert_not_called()
        self.check_model.assert_not_called()

    async def test_auto_checks_skip_when_a_check_is_running(self):
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        await self.checker.scheduled_check(self.context)
        self.context.application.create_task.assert_not_called()

    async def test_manual_checks_cannot_overlap_auto_checks(self):
        await self.checker.scheduled_check(self.context)
        await self.checker.check_command(self.update, self.context)
        self.context.application.create_task.assert_called_once()
        await self.checker.task

    async def test_auto_report_mentions_providers_skipped_without_key(self):
        self.checker.providers["other"] = Provider("other", "https://example.test/v1", "", ("gpt-6",))
        await self.checker.scheduled_check(self.context)
        await self.checker.task
        report = self.context.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Пропущены провайдеры без ключей: other", report)
        self.assertEqual(self.check_model.call_count, 2)

    async def test_blocked_chat_does_not_prevent_other_users_receiving_report(self):
        self.checker.allowed_user_ids.add(456)
        self.context.bot.send_message.side_effect = [Forbidden("Bot was blocked"), None]
        await self.checker.scheduled_check(self.context)
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.checker.task
        self.assertEqual(self.context.bot.send_message.call_count, 2)
        self.assertEqual(self.context.bot.send_message.call_args.kwargs["chat_id"], 456)

    async def test_any_allowed_user_can_cancel_an_auto_check(self):
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        self.checker.owner_id = None
        await self.checker.cancel_command(self.update, self.context)
        self.assertTrue(self.checker.cancel_event.is_set())
        self.assertIn("расписание", self.message.reply_text.call_args.args[0])

    async def test_interval_command_reads_current_value(self):
        await self.checker.interval_command(self.update, self.context)
        self.assertIn("30 мин.", self.message.reply_text.call_args.args[0])
        self.context.application.job_queue.run_repeating.assert_not_called()

    async def test_interval_command_updates_global_deadline(self):
        self.context.args = ["15"]
        await self.checker.interval_command(self.update, self.context)
        self.assertEqual(self.checker.interval_minutes, 15)
        self.assertEqual(self.checker.global_due, self.now.return_value + 900)
        self.context.application.job_queue.run_repeating.assert_not_called()
        self.assertIn("снова 30 мин.", self.message.reply_text.call_args.args[0])

    async def test_invalid_interval_does_not_change_schedule(self):
        previous_job = Mock()
        self.checker.auto_job = previous_job
        for args in (["0"], ["-1"], ["abc"], ["1.5"], ["15", "extra"]):
            self.context.args = args
            await self.checker.interval_command(self.update, self.context)
        self.assertEqual(self.checker.interval_minutes, 30)
        self.context.application.job_queue.run_repeating.assert_not_called()
        previous_job.schedule_removal.assert_not_called()

    async def test_unsupported_interval_preserves_existing_job(self):
        previous_job = Mock()
        self.checker.auto_job = previous_job
        self.context.args = ["999999999999999999999"]
        await self.checker.interval_command(self.update, self.context)
        self.assertEqual(self.checker.interval_minutes, 30)
        self.assertIs(self.checker.auto_job, previous_job)
        previous_job.schedule_removal.assert_not_called()

    async def test_unauthorized_user_cannot_change_interval(self):
        self.update.effective_user.id = 999
        self.context.args = ["1"]
        await self.checker.interval_command(self.update, self.context)
        self.assertEqual(self.checker.interval_minutes, 30)
        self.context.application.job_queue.run_repeating.assert_not_called()

    async def test_interval_change_does_not_cancel_running_check(self):
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        self.context.args = ["15"]
        await self.checker.interval_command(self.update, self.context)
        self.assertFalse(self.checker.cancel_event.is_set())

    async def test_new_instance_defaults_to_thirty_without_settings_file(self):
        self.checker.interval_minutes = 15
        restarted = ProviderBot(self.checker.providers, self.checker.allowed_user_ids)
        self.assertEqual(restarted.interval_minutes, 30)

    async def test_real_job_queue_uses_one_minute_timer_across_interval_changes(self):
        job_queue = JobQueue()
        before = datetime.now(timezone.utc)
        self.checker.schedule_checks(job_queue)
        self.assertEqual(self.checker.auto_job.job.trigger.interval, timedelta(minutes=1))
        self.assertGreaterEqual(self.checker.auto_job.job.trigger.start_date, before + timedelta(minutes=1))
        self.context.application.job_queue = job_queue
        self.context.args = ["15"]
        await self.checker.interval_command(self.update, self.context)
        self.assertEqual(len(job_queue.jobs()), 1)
        self.assertEqual(self.checker.interval_minutes, 15)
        self.checker.auto_job.schedule_removal()

    async def test_conflict_stops_polling_and_marks_fatal_error(self):
        self.context.error = Conflict("Another instance is running")
        self.context.application.bot_data = {"checker": self.checker}
        with self.assertLogs("provider_bot", level="ERROR"):
            await on_error(None, self.context)
        self.assertTrue(self.context.application.bot_data["fatal_error"])
        self.assertTrue(self.checker.cancel_event.is_set())
        self.context.application.stop_running.assert_called_once()


if __name__ == "__main__":
    unittest.main()
