import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Forbidden

from checker_config import StoredProvider, Watch
from provider_bot import ProviderBot
from test_models import Provider


def make_update(user_id=123, text=""):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type="private"),
        effective_message=SimpleNamespace(text=text, reply_text=AsyncMock()),
    )


class TrackingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        clock = patch("provider_bot.monotonic", return_value=0)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.first = Provider("xingchi", "https://first.example/v1", "first-test-key", ("gpt-6", "gpt-6-sol"))
        self.second = Provider("other", "https://second.example/v1", "second-test-key", ("gpt-6", "gpt-6.1-sol"))
        self.checker = ProviderBot({"xingchi": self.first, "other": self.second}, {123}, "bot-test-token")
        self.update = make_update()
        self.application = Mock()
        self.application.create_task.side_effect = lambda coroutine, update: asyncio.create_task(coroutine)
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.context = SimpleNamespace(args=[], application=self.application, bot=self.bot)
        check_patch = patch("provider_bot.check_model", return_value=("WORKING", "OK"))
        self.check_model = check_patch.start()
        self.addCleanup(check_patch.stop)
        fetch_patch = patch("provider_bot.fetch_available_models",
                            return_value=(("m1", "m2"), None))
        self.fetch = fetch_patch.start()
        self.addCleanup(fetch_patch.stop)
        delay_patch = patch("provider_bot.DELAY_BETWEEN_MODELS", 0)
        delay_patch.start()
        self.addCleanup(delay_patch.stop)

    async def choose(self, number, update=None):
        update = update if update is not None else self.update
        update.effective_message.text = number
        await self.checker.tracking_selection_message(update, self.context)

    async def add_tracking(self, provider="1", model="1", update=None):
        update = update if update is not None else self.update
        await self.checker.track_command(update, self.context)
        await self.choose(provider, update)
        await self.choose(model, update)

    async def run_scheduled(self, minutes=30):
        self.now.return_value += minutes * 60
        await self.checker.scheduled_check(self.context)
        if self.checker.task is not None:
            await self.checker.task

    async def interval(self, *args, update=None):
        self.context.args = list(args)
        await self.checker.interval_command(update or self.update, self.context)
        self.context.args = []

    async def test_add_uses_numbered_provider_then_model_lists(self):
        await self.checker.track_command(self.update, self.context)
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. xingchi", prompt)
        self.assertIn("2. other", prompt)
        await self.choose("2")
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. gpt-6", prompt)
        self.assertIn("2. gpt-6.1-sol", prompt)
        self.assertNotIn("gpt-6-sol", prompt)
        await self.choose("2")
        self.assertEqual(self.checker.tracked_models[123], {("other", "gpt-6.1-sol"): Watch()})
        self.assertNotIn(123, self.checker.tracking_selections)
        self.check_model.assert_not_called()
        self.application.create_task.assert_not_called()

    async def test_invalid_numbers_do_not_advance_either_selection_stage(self):
        await self.checker.track_command(self.update, self.context)
        for stage in ("provider", "model"):
            selection = self.checker.tracking_selections[123]
            for text in ("0", "-1", "3", "hello", "xingchi", "gpt-6", "1.5", "9" * 4000):
                await self.choose(text)
                self.assertEqual(self.checker.tracking_selections[123], selection)
                self.assertNotIn(123, self.checker.tracked_models)
            if stage == "provider":
                await self.choose("1")
        self.check_model.assert_not_called()

    async def test_provider_without_key_is_shown_but_cannot_be_tracked(self):
        self.checker.providers["other"] = Provider("other", "https://second.example/v1", "", self.second.models)
        await self.checker.track_command(self.update, self.context)
        self.assertIn("2. other", self.update.effective_message.reply_text.call_args.args[0])
        await self.choose("2")
        self.assertIn("OTHER_API_KEY", self.update.effective_message.reply_text.call_args.args[0])
        self.assertIsNone(self.checker.tracking_selections[123].provider_id)
        self.assertNotIn(123, self.checker.tracked_models)

    async def test_duplicate_tracking_is_not_added_twice(self):
        await self.add_tracking()
        await self.add_tracking()
        self.assertEqual(self.checker.tracked_models[123], {("xingchi", "gpt-6"): Watch()})
        self.assertIn("уже отслеживается", self.update.effective_message.reply_text.call_args.args[0])

    async def test_same_model_at_two_providers_is_two_distinct_subscriptions(self):
        await self.add_tracking("1", "1")
        await self.add_tracking("2", "1")
        self.assertEqual(set(self.checker.tracked_models[123]), {("xingchi", "gpt-6"), ("other", "gpt-6")})

    async def test_users_have_independent_choices_and_tracking_lists(self):
        self.checker.allowed_user_ids.add(456)
        other_update = make_update(456)
        await self.checker.track_command(self.update, self.context)
        await self.checker.track_command(other_update, self.context)
        await self.choose("1")
        await self.choose("2", other_update)
        await self.choose("1")
        await self.choose("2", other_update)
        self.assertEqual(self.checker.tracked_models[123], {("xingchi", "gpt-6"): Watch()})
        self.assertEqual(self.checker.tracked_models[456], {("other", "gpt-6.1-sol"): Watch()})

    async def test_selected_model_uses_displayed_number_even_if_config_reorders(self):
        await self.checker.track_command(self.update, self.context)
        await self.choose("1")
        self.checker.providers["xingchi"] = Provider("xingchi", self.first.base_url, self.first.api_key, ("gpt-6-sol", "gpt-6"))
        await self.choose("1")
        self.assertEqual(self.checker.tracked_models[123], {("xingchi", "gpt-6"): Watch()})

    async def test_removed_model_cannot_be_added_from_an_old_prompt(self):
        await self.checker.track_command(self.update, self.context)
        await self.choose("1")
        self.checker.providers["xingchi"] = Provider("xingchi", self.first.base_url, self.first.api_key, ("gpt-6-sol",))
        await self.choose("1")
        self.assertNotIn(123, self.checker.tracked_models)
        self.assertIn("изменились", self.update.effective_message.reply_text.call_args.args[0])

    async def test_untrack_lists_only_own_tracked_providers_and_models(self):
        self.checker.tracked_models[123] = {("other", "gpt-6.1-sol"): Watch()}
        self.checker.tracked_models[456] = {("xingchi", "gpt-6"): Watch()}
        await self.checker.untrack_command(self.update, self.context)
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. other", prompt)
        self.assertNotIn("xingchi", prompt)
        await self.choose("1")
        prompt = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("1. gpt-6.1-sol", prompt)
        self.assertNotIn("2.", prompt)
        await self.choose("1")
        self.assertEqual(self.checker.tracked_models[123], {})
        self.assertEqual(self.checker.tracked_models[456], {("xingchi", "gpt-6"): Watch()})
        self.assertIn("автоуведомлений больше не будет", self.update.effective_message.reply_text.call_args.args[0])

    async def test_removal_preserves_other_tracked_pairs(self):
        self.checker.tracked_models[123] = {("xingchi", "gpt-6"): Watch(), ("xingchi", "gpt-6-sol"): Watch()}
        await self.checker.untrack_command(self.update, self.context)
        await self.choose("1")
        await self.choose("2")
        self.assertEqual(self.checker.tracked_models[123], {("xingchi", "gpt-6"): Watch()})

    async def test_untrack_empty_list_does_not_enter_a_conversation(self):
        await self.checker.untrack_command(self.update, self.context)
        self.assertNotIn(123, self.checker.tracking_selections)
        self.assertNotIn(123, self.checker.tracked_models)
        self.assertIn("пуст", self.update.effective_message.reply_text.call_args.args[0])

    async def test_cancel_aborts_selection_without_cancelling_a_running_check(self):
        self.checker.task = Mock()
        self.checker.task.done.return_value = False
        await self.checker.track_command(self.update, self.context)
        await self.choose("1")
        await self.checker.cancel_command(self.update, self.context)
        self.assertNotIn(123, self.checker.tracking_selections)
        self.assertNotIn(123, self.checker.tracked_models)
        self.assertFalse(self.checker.cancel_event.is_set())

    async def test_start_clears_pending_selection_but_keeps_subscriptions(self):
        await self.add_tracking()
        await self.checker.untrack_command(self.update, self.context)
        await self.checker.help_command(self.update, self.context)
        self.assertNotIn(123, self.checker.tracking_selections)
        self.assertEqual(self.checker.tracked_models[123], {("xingchi", "gpt-6"): Watch()})

    async def test_tracking_command_shows_only_own_list_and_current_interval(self):
        self.checker.interval_minutes = 15
        self.checker.tracked_models[123] = {("other", "gpt-6.1-sol"): Watch(5, "online")}
        self.checker.tracked_models[456] = {("xingchi", "gpt-6"): Watch()}
        await self.checker.tracking_command(self.update, self.context)
        text = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("15 мин.", text)
        self.assertIn("5 мин. (свой)", text)
        self.assertIn("OK", text)
        self.assertIn("other / gpt-6.1-sol", text)
        self.assertNotIn("xingchi", text)
        self.check_model.assert_not_called()

    async def test_tracking_command_distinguishes_general_reports_from_empty_tracking(self):
        await self.checker.tracking_command(self.update, self.context)
        self.assertIn("общие автоотчёты", self.update.effective_message.reply_text.call_args.args[0])
        self.checker.tracked_models[123] = {}
        await self.checker.tracking_command(self.update, self.context)
        self.assertIn("Автоуведомлений не будет", self.update.effective_message.reply_text.call_args.args[0])

    async def test_individual_interval_menu_selects_a_tracked_provider_and_model(self):
        await self.add_tracking("2", "2")
        await self.checker.model_interval_command(self.update, self.context)
        self.assertIn("1. other", self.update.effective_message.reply_text.call_args.args[0])
        await self.choose("1")
        self.assertIn("1. gpt-6.1-sol", self.update.effective_message.reply_text.call_args.args[0])
        await self.choose("1")
        watch = self.checker.tracked_models[123]["other", "gpt-6.1-sol"]
        for invalid in ("-1", "invalid", "3.5", "8" * 1000):
            await self.choose(invalid)
            self.assertIn(123, self.checker.tracking_selections)
            self.assertIsNone(watch.interval_minutes)
        await self.choose("7")
        self.assertNotIn(123, self.checker.tracking_selections)
        self.assertEqual(watch.interval_minutes, 7)
        self.assertEqual(self.checker.interval_minutes, 30)
        await self.run_scheduled(6)
        self.check_model.assert_not_called()
        await self.run_scheduled(1)
        self.check_model.assert_called_once()
        self.assertEqual(self.check_model.call_args.args[:2], ("gpt-6.1-sol", self.second))
        await self.checker.model_interval_command(self.update, self.context)
        for value in ("1", "1", "0"):
            await self.choose(value)
        self.assertIsNone(watch.interval_minutes)
        self.assertEqual(watch.state, "online")

    async def test_model_interval_and_global_schedule_are_independent(self):
        await self.add_tracking("1", "1")
        await self.add_tracking("2", "1")
        await self.interval("xingchi", "gpt-6", "5")
        await self.run_scheduled(3)
        await self.interval("7")
        await self.run_scheduled(2)  # minute 5: original personal deadline survives the change
        self.check_model.assert_called_once()
        self.assertEqual(self.check_model.call_args.args[:2], ("gpt-6", self.first))
        await self.run_scheduled(5)  # minute 10: both due for the same model at different providers
        self.assertEqual(self.check_model.call_count, 3)
        self.assertEqual(self.bot.send_message.await_count, 2)
        await self.interval("xingchi", "gpt-6", "default")
        await self.run_scheduled(5)
        self.assertEqual(self.check_model.call_count, 3)
        await self.run_scheduled(2)
        self.assertEqual(self.check_model.call_count, 5)
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_shared_model_checked_once_when_user_intervals_coincide(self):
        self.checker.allowed_user_ids.add(456)
        await self.add_tracking()
        await self.add_tracking(update=make_update(456))
        await self.interval("xingchi", "gpt-6", "5")
        await self.interval("xingchi", "gpt-6", "10", update=make_update(456))
        await self.run_scheduled(5)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], 123)
        await self.run_scheduled(5)
        self.assertEqual(self.check_model.call_count, 2)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], 456)

    async def test_slower_watch_ignores_full_reports_for_other_users(self):
        self.checker.allowed_user_ids.add(456)
        await self.add_tracking()
        await self.interval("xingchi", "gpt-6", "45")
        await self.run_scheduled(30)
        self.assertEqual(self.check_model.call_count, 4)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], 456)
        await self.run_scheduled(15)
        self.assertEqual(self.check_model.call_count, 5)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], 123)

    async def test_busy_check_delays_due_work_without_running_a_backlog(self):
        await self.add_tracking()
        await self.interval("xingchi", "gpt-6", "4")
        pending = asyncio.get_running_loop().create_future()
        self.checker.task = pending
        self.now.return_value = 4 * 60
        await self.checker.scheduled_check(self.context)
        self.check_model.assert_not_called()
        pending.set_result(None)
        await self.run_scheduled(7)  # one batch for the elapsed 4 and 8 minute deadlines
        self.check_model.assert_called_once()
        await self.run_scheduled(1)  # keep the next deadline at 12 minutes
        self.assertEqual(self.check_model.call_count, 2)

    async def test_cannot_assign_interval_for_another_users_model(self):
        self.checker.allowed_user_ids.add(456)
        await self.add_tracking(update=make_update(456))
        await self.interval("xingchi", "gpt-6", "5")
        self.assertIn("/track", self.update.effective_message.reply_text.call_args.args[0])
        self.assertNotIn(123, self.checker.tracked_models)
        self.assertIsNone(self.checker.tracked_models[456]["xingchi", "gpt-6"].interval_minutes)

    async def test_can_untrack_a_provider_no_longer_configured_on_render(self):
        await self.add_tracking()
        del self.checker.providers["xingchi"]
        await self.checker.untrack_command(self.update, self.context)
        await self.choose("1")
        await self.choose("1")
        self.assertEqual(self.checker.tracked_models[123], {})

    async def test_unrelated_text_is_ignored(self):
        await self.choose("1")
        self.update.effective_message.reply_text.assert_not_called()
        self.assertFalse(self.checker.tracked_models)

    async def test_tracking_commands_require_authorization_and_private_chat(self):
        for command in (self.checker.track_command, self.checker.untrack_command, self.checker.tracking_command,
                        self.checker.model_interval_command):
            self.update.effective_user.id = 999
            await command(self.update, self.context)
            self.update.effective_user.id = 123
            self.update.effective_chat.type = "group"
            await command(self.update, self.context)
            self.update.effective_chat.type = "private"
        self.assertFalse(self.checker.tracking_selections)
        self.assertFalse(self.checker.tracked_models)

    async def test_group_text_cannot_complete_private_selection(self):
        await self.checker.track_command(self.update, self.context)
        self.update.effective_chat.type = "group"
        await self.choose("1")
        self.assertIsNone(self.checker.tracking_selections[123].provider_id)

    async def test_command_arguments_do_not_bypass_numbered_selection(self):
        self.context.args = ["xingchi", "gpt-6"]
        await self.checker.track_command(self.update, self.context)
        self.assertFalse(self.checker.tracked_models)
        self.assertFalse(self.checker.tracking_selections)

    async def test_scheduled_checks_only_selected_pair_and_sends_ok(self):
        await self.add_tracking("2", "2")
        await self.run_scheduled()
        self.check_model.assert_called_once()
        self.assertEqual(self.check_model.call_args.args[:2], ("gpt-6.1-sol", self.second))
        self.bot.send_message.assert_awaited_once()
        report = self.bot.send_message.call_args.kwargs
        self.assertEqual(report["chat_id"], 123)
        self.assertIn("other / gpt-6.1-sol — OK", report["text"])
        self.assertNotIn("Автоотчёт", report["text"])

    async def test_unhealthy_tracked_models_produce_no_notifications(self):
        await self.add_tracking()
        for status in ("ERROR", "WARNING", "CONNECTION ERROR", "CANCELLED"):
            self.check_model.return_value = (status, "HTTP or stream error")
            await self.run_scheduled()
        self.bot.send_message.assert_not_awaited()

    async def test_mixed_results_only_notify_about_healthy_tracked_models(self):
        await self.add_tracking("1", "1")
        await self.add_tracking("2", "2")
        self.check_model.side_effect = [("ERROR", "HTTP 503"), ("WORKING", "OK")]
        await self.run_scheduled()
        self.assertEqual(self.check_model.call_count, 2)
        self.bot.send_message.assert_awaited_once()
        text = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("other / gpt-6.1-sol — OK", text)
        self.assertNotIn("xingchi", text)
        self.assertNotIn("503", text)

    async def test_repeated_success_notifies_once(self):
        await self.add_tracking()
        await self.run_scheduled()
        await self.run_scheduled()
        self.assertEqual(self.check_model.call_count, 2)
        self.bot.send_message.assert_awaited_once()

    async def test_only_first_success_outage_and_recovery_are_sent(self):
        await self.add_tracking()
        for status in ("ERROR", "WORKING", "WORKING", "WARNING", "CANCELLED", "WORKING",
                       "CONNECTION ERROR", "ERROR", "WARNING", "WORKING", "WORKING"):
            self.check_model.return_value = (status, "test")
            await self.run_scheduled()
        alerts = [call.kwargs["text"] for call in self.bot.send_message.await_args_list]
        self.assertEqual(len(alerts), 3)
        self.assertIn("— OK", alerts[0])
        self.assertIn("— OFFLINE", alerts[1])
        self.assertIn("— OK", alerts[2])
        self.assertIn("снова", alerts[2])

    async def test_undelivered_notification_retries_next_time(self):
        await self.add_tracking()
        self.bot.send_message.side_effect = [Forbidden("blocked"), None]
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.run_scheduled()
        await self.run_scheduled()
        await self.run_scheduled()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_shared_subscription_makes_one_request_for_multiple_users(self):
        self.checker.allowed_user_ids.add(456)
        self.checker.tracked_models = {user: {("xingchi", "gpt-6"): Watch()} for user in (123, 456)}
        await self.run_scheduled()
        self.check_model.assert_called_once()
        self.assertEqual([call.kwargs["chat_id"] for call in self.bot.send_message.call_args_list], [123, 456])

    async def test_tracking_notifications_do_not_leak_to_other_subscribers(self):
        self.checker.allowed_user_ids.add(456)
        self.checker.tracked_models = {123: {("xingchi", "gpt-6"): Watch()}, 456: {("other", "gpt-6"): Watch()}}
        await self.run_scheduled()
        calls = self.bot.send_message.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["chat_id"], 123)
        self.assertIn("xingchi /", calls[0].kwargs["text"])
        self.assertEqual(calls[1].kwargs["chat_id"], 456)
        self.assertIn("other /", calls[1].kwargs["text"])

    async def test_other_users_retain_full_auto_reports_without_duplicate_requests(self):
        self.checker.allowed_user_ids.add(456)
        self.checker.tracked_models[123] = {("xingchi", "gpt-6"): Watch()}
        await self.run_scheduled()
        self.assertEqual(self.check_model.call_count, 4)
        calls = self.bot.send_message.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["chat_id"], 123)
        self.assertIn("xingchi / gpt-6 — OK", calls[0].kwargs["text"])
        self.assertEqual(calls[1].kwargs["chat_id"], 456)
        self.assertIn("Автоотчёт", calls[1].kwargs["text"])
        self.assertIn("other / gpt-6.1-sol", calls[1].kwargs["text"])

    async def test_empty_tracking_mode_makes_no_scheduled_requests(self):
        self.checker.tracked_models[123] = {}
        await self.run_scheduled()
        self.check_model.assert_not_called()
        self.application.create_task.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    async def test_removed_users_subscriptions_do_not_trigger_requests(self):
        self.checker.tracked_models = {123: {}, 999: {("xingchi", "gpt-6"): Watch()}}
        await self.run_scheduled()
        self.check_model.assert_not_called()

    async def test_notification_rechecks_removal_and_authorization_after_request(self):
        pair = ("xingchi", "gpt-6")
        original = {123: {pair: Watch()}}
        self.checker.tracked_models[123] = {}
        await self.checker.record_result(self.bot, pair, "WORKING", original)
        self.checker.tracked_models[123][pair] = Watch()
        await self.checker.record_result(self.bot, pair, "WORKING", original)
        self.checker.tracked_models[123] = original[123]
        self.checker.allowed_user_ids.clear()
        await self.checker.record_result(self.bot, pair, "WORKING", original)
        self.bot.send_message.assert_not_awaited()

    async def test_new_subscription_does_not_receive_result_from_before_subscription(self):
        self.checker.tracked_models[123] = {("xingchi", "gpt-6"): Watch()}
        await self.checker.record_result(self.bot, ("xingchi", "gpt-6"), "WORKING", {})
        self.bot.send_message.assert_not_awaited()

    async def test_full_report_is_suppressed_if_tracking_was_enabled_during_batch(self):
        self.checker.tracked_models[123] = {("xingchi", "gpt-6"): Watch()}
        await self.checker.send_report(None, self.bot, "HTTP 503", user_ids={123})
        self.bot.send_message.assert_not_awaited()

    async def test_blocked_tracking_chat_does_not_affect_other_subscribers(self):
        self.checker.allowed_user_ids.add(456)
        self.checker.tracked_models = {user: {("xingchi", "gpt-6"): Watch()} for user in (123, 456)}
        self.bot.send_message.side_effect = [Forbidden("Blocked"), None]
        with self.assertLogs("provider_bot", level="WARNING"):
            await self.run_scheduled()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.bot.send_message.call_args.kwargs["chat_id"], 456)

    async def test_internal_check_errors_do_not_send_offline_messages_to_watchers(self):
        await self.add_tracking()
        self.check_model.side_effect = RuntimeError("internal failure")
        with self.assertLogs("provider_bot", level="ERROR"):
            await self.run_scheduled()
        self.bot.send_message.assert_not_awaited()

    async def test_manual_check_remains_a_full_report_for_tracking_user(self):
        await self.add_tracking()
        self.check_model.return_value = ("ERROR", "HTTP 503")
        await self.checker.check_command(self.update, self.context)
        await self.checker.task
        self.assertEqual(self.check_model.call_count, 4)
        report = self.update.effective_message.reply_text.call_args.args[0]
        self.assertIn("HTTP 503", report)
        self.bot.send_message.assert_not_awaited()

    async def test_tracking_lists_reset_with_new_bot_instance_without_gist(self):
        await self.add_tracking()
        restarted = ProviderBot(self.checker.providers, self.checker.allowed_user_ids)
        self.assertEqual(restarted.tracked_models, {})
        self.assertEqual(restarted.tracking_selections, {})

    async def test_provider_can_be_added_in_memory_without_gist(self):
        await self.checker.add_provider_command(self.update, self.context)
        for value in ("third", "https://third.example/v1", "1", "third-secret-key", "all"):
            await self.choose(value)
        provider = self.checker.providers["third"]
        self.assertEqual((provider.base_url, provider.api_type, provider.models, provider.api_key),
                         ("https://third.example/v1", "responses", ("m1", "m2"), "third-secret-key"))
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("только в памяти", confirmation)
        self.assertNotIn("third-secret-key", confirmation)

    async def test_provider_can_be_edited_in_memory_without_gist(self):
        self.checker.persisted_providers["third"] = StoredProvider.create(
            "third", "https://third.example/v1", "third-secret-key", ("m1",), "responses"
        )
        self.checker.refresh_providers()
        self.context.args = []
        await self.checker.edit_provider_command(self.update, self.context)
        for value in ("1", "4", "2"):
            await self.choose(value)
        provider = self.checker.providers["third"]
        self.assertEqual((provider.api_type, provider.models, provider.base_url),
                         ("chat_completions", ("m1",), "https://third.example/v1"))
        confirmation = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("Тип API", confirmation)
        self.assertIn("в памяти", confirmation)


if __name__ == "__main__":
    unittest.main()
