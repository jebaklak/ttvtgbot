"""A Telegram bot for scheduled and on-demand provider/model access checks."""

import asyncio
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic

from telegram import BotCommand, Update
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from checker_config import (
    DEFAULT_INTERVAL_MINUTES, CheckerGist, Pair, StoredProvider, Watch,
    normalize_api_type, parse_provider_models, validate_api_key, validate_base_url,
    validate_interval, validate_provider_id,
)
from test_models import (
    DELAY_BETWEEN_MODELS, ORIGINATOR, USER_AGENT, Provider, check_model,
    fetch_available_models, load_providers, redact_secrets,
)


LOGGER = logging.getLogger(__name__)
HELP = (
    "🔎 Проверка доступа к моделям\n\n"
    "/providers — провайдеры, наличие ключей и модели\n"
    "/available [провайдер] — запросить доступные модели у API через GET /models\n"
    "/addprovider — добавить провайдера через бота\n"
    "/editprovider — изменить модели, ключ, URL или тип API у провайдера из бота\n"
    "/delprovider — удалить провайдера, добавленного через бота\n"
    "/models [провайдер] — настроенные модели\n"
    "/check — проверить всех настроенных провайдеров\n"
    "/check xingchi — проверить одного провайдера\n"
    "/check xingchi gpt-6 — проверить одну модель\n"
    "/track — добавить модель в отслеживание (выбор цифрами)\n"
    "/untrack — удалить модель из отслеживания (выбор цифрами)\n"
    "/tracking — модели, последние статусы и интервалы\n"
    "/interval [минуты] — общий интервал автопроверок\n"
    "/modelinterval — настроить интервал отдельной модели\n"
    "/interval xingchi gpt-6 5 — каждые 5 минут; default вернёт общий интервал\n"
    "/status — ход проверки\n"
    "/cancel — отменить выбор или текущую проверку\n"
    "/id — ваш Telegram User ID\n\n"
    "Проверка выполняет реальные короткие запросы и может расходовать баланс API. "
    "Результаты относятся только к указанному API-ключу и выбранному API-методу."
)


def load_allowed_user_ids(raw):
    if not raw.strip():
        return set()
    values = [value.strip() for value in raw.split(",")]
    if any(not value.isascii() or not value.isdigit() or int(value) <= 0 for value in values):
        raise ValueError("MODEL_CHECKER_ALLOWED_USER_IDS: нужны положительные Telegram User ID через запятую")
    return {int(value) for value in values}


def parse_check_interval(raw):
    value = raw.strip()
    if not value.isascii() or not value.isdigit():
        raise ValueError("Интервал должен быть положительным целым числом минут, например /interval 30")
    return validate_interval(int(value))


def next_deadline(previous, minutes, now):
    """Preserve the cadence, coalescing any ticks missed during a slow batch."""
    period = minutes * 60
    return previous + ((now - previous) // period + 1) * period


@dataclass(frozen=True)
class TrackingSelection:
    action: str
    options: tuple[str, ...]
    provider_id: str | None = None
    model: str | None = None


@dataclass
class ProviderSetup:
    step: str
    provider_id: str = ""
    base_url: str = ""
    api_type: str = ""
    api_key: str = field(default="", repr=False)
    available_models: tuple[str, ...] | None = None


@dataclass
class ProviderEdit:
    step: str
    provider_id: str = ""
    options: tuple[str, ...] = ()
    available_models: tuple[str, ...] | None = None


class ProviderBot:
    def __init__(self, providers, allowed_user_ids, token="", interval_minutes=DEFAULT_INTERVAL_MINUTES, *, store=None):
        self.env_providers = dict(providers)
        self.providers = dict(providers)
        self.allowed_user_ids = allowed_user_ids
        self.token = token
        self.persisted_providers = {}
        self.unreadable_providers = {}
        self.provider_setups = {}
        self.provider_edits = {}
        self.provider_deletions = {}
        self.refresh_secrets()
        self.task = None
        self.cancel_event = threading.Event()
        self.progress = "Проверка ещё не запускалась."
        self.owner_id = None
        self.interval_minutes = interval_minutes
        self.global_due = monotonic() + interval_minutes * 60
        self.start_lock = asyncio.Lock()
        self.auto_job = None
        self.store = store
        self.config_ready = store is None
        self.save_lock = asyncio.Lock()
        self.save_pending = False
        # A present but empty dict means tracking mode with no active subscriptions.
        # Users who have never enabled tracking retain the original full auto-reports.
        self.tracked_models: dict[int, dict[Pair, Watch]] = {}
        self.tracking_selections = {}

    @property
    def storage_note(self):
        if not self.config_ready:
            return "Не удалось загрузить Gist. Настройки и автопроверки на паузе. Повтор через минуту."
        if self.store is None:
            return f"Без GIST_ID и GITHUB_TOKEN настройки и статусы хранятся в памяти. После перезапуска снова {DEFAULT_INTERVAL_MINUTES} мин. и общие автоотчёты."
        if self.save_pending:
            return "Не удалось сохранить изменения в Gist. Повтор через минуту."
        return "Настройки и статусы сохраняются в Gist."

    def refresh_secrets(self):
        self.secrets = [self.token, *(provider.api_key for provider in self.providers.values())]

    def _provider_from_stored(self, stored):
        return Provider(
            stored.id, stored.base_url, stored.api_key, stored.models, stored.api_type,
            user_agent=os.environ.get("MODEL_CHECK_USER_AGENT", USER_AGENT),
            originator=os.environ.get("MODEL_CHECK_ORIGINATOR", ORIGINATOR),
        )

    def refresh_providers(self):
        providers = dict(self.env_providers)
        for provider_id, stored in self.persisted_providers.items():
            providers[provider_id] = self._provider_from_stored(stored)
        self.providers = providers
        self.refresh_secrets()

    def clear_provider_setup(self, user_id):
        setup = self.provider_setups.pop(user_id, None)
        if setup is not None:
            setup.api_key = ""

    def clear_provider_edit(self, user_id):
        self.provider_edits.pop(user_id, None)

    def clear_provider_flows(self, user_id):
        self.clear_provider_setup(user_id)
        self.clear_provider_edit(user_id)
        self.provider_deletions.pop(user_id, None)

    async def fetch_provider_models(self, provider):
        try:
            return await asyncio.to_thread(fetch_available_models, provider)
        except Exception as error:
            LOGGER.error("Ошибка запроса списка моделей: %s", type(error).__name__)
            return (), "Внутренняя ошибка запроса списка моделей"

    async def restore_config(self):
        if self.config_ready:
            return
        try:
            loaded = await asyncio.to_thread(self.store.load, self.allowed_user_ids)
        except (OSError, ValueError, OverflowError) as error:
            # Don't replace a temporarily unreadable file with defaults or send
            # generic auto-reports to users who chose tracking-only notifications.
            LOGGER.error("Не удалось загрузить настройки из Gist: %s", type(error).__name__)
            return
        if loaded is not None:
            self.interval_minutes = loaded.interval_minutes
            self.tracked_models = loaded.tracked_models
            self.persisted_providers = loaded.providers
            self.unreadable_providers = loaded.unreadable_providers
            self.refresh_providers()
            if self.unreadable_providers:
                LOGGER.warning(
                    "Не удалось расшифровать сохранённых провайдеров: %s",
                    ", ".join(sorted(self.unreadable_providers)),
                )
        now = monotonic()
        self.global_due = now + self.interval_minutes * 60
        for watches in self.tracked_models.values():
            for watch in watches.values():
                if watch.interval_minutes is not None:
                    watch.due_at = now + watch.interval_minutes * 60
        self.config_ready = True
        if loaded is None:
            await self.save_config()

    async def save_config(self):
        if self.store is None or not self.config_ready:
            return
        # Serialize inside the lock, on the event loop. Only immutable JSON goes
        # to the HTTP thread, and an older PATCH cannot overtake a newer one.
        async with self.save_lock:
            content = self.store.serialize(
                self.interval_minutes, self.tracked_models,
                providers=self.persisted_providers, unreadable_providers=self.unreadable_providers,
            )
            try:
                await asyncio.to_thread(self.store.save, content)
                self.save_pending = False
            except (OSError, ValueError) as error:
                self.save_pending = True
                LOGGER.error("Не удалось обновить настройки в Gist: %s", type(error).__name__)

    def text_chunks(self, text):
        text = redact_secrets(text, self.secrets)
        # Stay below Telegram's UTF-16 message limit, including emoji.
        for offset in range(0, len(text), 1900):
            yield text[offset:offset + 1900]

    async def send_text(self, message, text):
        for chunk in self.text_chunks(text):
            await message.reply_text(chunk)

    async def send_private(self, bot, user_id, text):
        try:
            for chunk in self.text_chunks(text):
                await bot.send_message(chat_id=user_id, text=chunk)
            return True
        except TelegramError as error:
            # A blocked/unstarted chat must not stop delivery to other users.
            LOGGER.warning("Не удалось отправить автоуведомление пользователю %s: %s", user_id, type(error).__name__)
            return False

    async def send_report(self, message, bot, text, *, user_ids=None):
        if message is not None:
            await self.send_text(message, text)
            return
        recipients = self.allowed_user_ids if user_ids is None else self.allowed_user_ids.intersection(user_ids)
        for user_id in sorted(recipients):
            # A user may have enabled tracking while this batch was running.
            if user_id not in self.tracked_models:
                await self.send_private(bot, user_id, text)

    async def record_result(self, bot, pair, status, subscriptions):
        if status == "WORKING":
            state = "online"
        elif status in ("ERROR", "CONNECTION ERROR"):
            state = "offline"
        else:
            # An incomplete response or cancellation does not establish an outage.
            return
        provider_id, model = pair
        stamp = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        changed = False
        for user_id, watches in sorted(subscriptions.items()):
            watch = watches.get(pair)
            # A removal (even followed by a new subscription) invalidates the
            # previous watch while the provider request is in flight.
            if (not watch or user_id not in self.allowed_user_ids
                    or self.tracked_models.get(user_id, {}).get(pair) is not watch or watch.state == state):
                continue
            if state == "online":
                message = "Модель снова отвечает." if watch.state == "offline" else "Модель отвечает."
                text = f"✅ {provider_id} / {model} — OK\n{message}\n{stamp}"
            elif watch.state == "online":
                text = f"🔴 {provider_id} / {model} — OFFLINE\nМодель перестала отвечать на проверку.\n{stamp}"
            else:
                text = None  # Record an initially offline model without alerting.
            if text and not await self.send_private(bot, user_id, text):
                continue  # Retry an undelivered transition on the next check.
            watch.state = state
            changed = True
        if changed:
            await self.save_config()

    def schedule_checks(self, job_queue):
        # One clock for all intervals, including subscriptions faster than the
        # global schedule. A tick without due work makes no provider requests.
        self.auto_job = job_queue.run_repeating(
            self.scheduled_check,
            interval=60,
            first=60,
            name="provider-model-checks",
            job_kwargs={"max_instances": 1, "coalesce": True},
        )

    def start_check(self, context, plan, *, message=None, update=None, skipped=(), report_users=None, subscriptions=None):
        self.cancel_event = threading.Event()
        self.owner_id = update.effective_user.id if update is not None else None
        self.progress = f"Проверено: 0/{len(plan)}"
        self.task = context.application.create_task(
            self.run_checks(
                message, plan, bot=context.bot, skipped=skipped,
                report_users=report_users, subscriptions=subscriptions,
            ), update=update,
        )

    async def scheduled_check(self, context: ContextTypes.DEFAULT_TYPE):
        if not self.config_ready:
            await self.restore_config()
            return
        if self.save_pending:
            await self.save_config()
        if not self.allowed_user_ids:
            return
        # Command handlers and scheduler callbacks can run at the same time.
        async with self.start_lock:
            if self.task is not None and not self.task.done():
                LOGGER.info("Автопроверка пропущена: предыдущая проверка ещё выполняется")
                return
            now = monotonic()
            global_due = now >= self.global_due
            if global_due:
                self.global_due = next_deadline(self.global_due, self.interval_minutes, now)
            report_users = self.allowed_user_ids.difference(self.tracked_models) if global_due else set()
            subscriptions = {}
            for user_id in self.allowed_user_ids:
                for pair, watch in self.tracked_models.get(user_id, {}).items():
                    if watch.interval_minutes is None:
                        if not global_due:
                            continue
                    elif now < watch.due_at:
                        continue
                    else:
                        watch.due_at = next_deadline(watch.due_at, watch.interval_minutes, now)
                    subscriptions.setdefault(user_id, {})[pair] = watch
            if not subscriptions and not report_users:
                return
            ready = [provider for provider in self.providers.values() if provider.api_key]
            if not ready:
                LOGGER.warning("Автопроверка пропущена: не заданы API-ключи провайдеров")
                return
            targets = {pair for pairs in subscriptions.values() for pair in pairs}
            # Check a pair only once per interval, even if several users watch it
            # or a full auto-report also needs the same result.
            plan = [
                (provider, model) for provider in ready for model in provider.models
                if report_users or (provider.id, model) in targets
            ]
            if not plan:
                return
            skipped = [provider.id for provider in self.providers.values() if not provider.api_key]
            self.start_check(context, plan, skipped=skipped, report_users=report_users, subscriptions=subscriptions)

    async def authorize(self, update):
        if update.effective_chat.type != "private":
            await update.effective_message.reply_text("Используйте бота в личном чате.")
            return False
        if update.effective_user.id not in self.allowed_user_ids:
            await update.effective_message.reply_text(
                "Доступ к проверкам закрыт. Добавьте свой User ID из /id "
                "в MODEL_CHECKER_ALLOWED_USER_IDS на Render."
            )
            return False
        return True

    async def can_edit_settings(self, update):
        if not await self.authorize(update):
            return False
        if not self.config_ready:
            await update.effective_message.reply_text(self.storage_note)
            return False
        return True

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        await update.effective_message.reply_text(
            f"Общий интервал: {self.interval_minutes} мин.\n"
            "По умолчанию приходят полные автоотчёты. После /track бот сообщит о первом OK, "
            "затем только о потере доступа и восстановлении. После удаления последней модели "
            "уведомлений не будет. Ручной /check всегда показывает полный результат.\n"
            "Провайдеров из Render можно дополнить через /addprovider: после ввода ключа бот "
            "запросит доступные модели через GET /models. Изменять модели, ключ, URL и тип API "
            "добавленных через бота провайдеров можно через /editprovider. "
            "При сохранении в Gist API-ключи шифруются.\n"
            f"{self.storage_note}\n\n" + HELP
        )

    async def id_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.effective_message.reply_text(f"Ваш Telegram User ID: {update.effective_user.id}")

    async def providers_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        lines = ["Провайдеры (наличие ключа ещё не подтверждает доступ):"]
        for provider in self.providers.values():
            source = " (из бота)" if provider.id in self.persisted_providers else ""
            key_status = "ключ задан" if provider.api_key else f"не задан {provider.key_env}"
            lines.append(f"• {provider.id}{source}: {key_status}; {provider.api_type}; моделей: {len(provider.models)}")
        for provider_id in sorted(self.unreadable_providers):
            lines.append(
                f"• {provider_id}: не удалось расшифровать (возможно, сменился токен бота); "
                "удалить: /delprovider"
            )
        lines.append("Доступные модели по версии API: /available [провайдер]")
        await self.send_text(update.effective_message, "\n".join(lines))

    def select_providers(self, name):
        if name == "all":
            return list(self.providers.values())
        if name not in self.providers:
            raise ValueError("Неизвестный провайдер. Доступны: " + ", ".join(self.providers))
        return [self.providers[name]]

    async def available_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        try:
            if len(context.args) > 1:
                raise ValueError("Использование: /available [провайдер]")
            selected = self.select_providers(context.args[0].lower() if context.args else "all")
        except ValueError as error:
            await self.send_text(update.effective_message, str(error))
            return
        ready = [provider for provider in selected if provider.api_key]
        skipped = [provider.id for provider in selected if not provider.api_key]
        if not ready:
            await update.effective_message.reply_text(
                "Не заданы API-ключи: " + ", ".join(provider.key_env for provider in selected)
            )
            return
        await update.effective_message.reply_text(
            "Запрашиваю доступные модели: " + ", ".join(provider.id for provider in ready)
            + ".\nGET /models; это список API, а не проверка генерации."
        )
        sections = []
        for provider in ready:
            models, error = await self.fetch_provider_models(provider)
            if error is not None:
                sections.append(f"{provider.id}: ❌ {error}")
            else:
                lines = [f"{provider.id}: доступно моделей — {len(models)}"]
                lines.extend(f"• {model}" for model in models)
                sections.append("\n".join(lines))
        if skipped:
            sections.append("Пропущены провайдеры без ключей: " + ", ".join(skipped))
        sections.append("Наличие модели в списке не гарантирует доступ к генерации; его проверяет /check.")
        await self.send_text(update.effective_message, "\n\n".join(sections))

    async def models_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        try:
            if len(context.args) > 1:
                raise ValueError("Использование: /models [провайдер]")
            selected = self.select_providers(context.args[0].lower() if context.args else "all")
        except ValueError as error:
            await self.send_text(update.effective_message, str(error))
            return
        text = "\n\n".join(f"{provider.id}:\n" + "\n".join(provider.models) for provider in selected)
        await self.send_text(update.effective_message, "Настроенные модели (доступ проверяет /check):\n\n" + text)

    async def begin_tracking_selection(self, update, context, action):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        command, label = {
            "add": ("/track", "Добавление в отслеживание"),
            "remove": ("/untrack", "Удаление из отслеживания"),
            "interval": ("/modelinterval", "Интервал модели"),
        }[action]
        if context.args:
            await update.effective_message.reply_text(f"Вызовите {command} без аргументов, затем выбирайте номера из списков.")
            return
        pairs = self.tracked_models.get(user_id, {})
        if action == "add":
            options = tuple(self.providers)
        else:
            # Keep persisted subscriptions removable after a provider is disabled.
            watched = {provider_id for provider_id, _ in pairs}
            options = tuple(p for p in self.providers if p in watched) + tuple(sorted(watched - self.providers.keys()))
        if not options:
            await update.effective_message.reply_text("Список отслеживания пуст. Добавить модель: /track")
            return
        self.tracking_selections[user_id] = TrackingSelection(action, options)
        lines = [f"{label}. Выберите провайдера:"]
        for number, provider_id in enumerate(options, 1):
            provider = self.providers.get(provider_id)
            note = " (отключён)" if not provider else f" (не задан {provider.key_env})" if not provider.api_key else ""
            lines.append(f"{number}. {provider_id}{note}")
        lines.append("Отправьте номер провайдера. Отмена: /cancel")
        await self.send_text(update.effective_message, "\n".join(lines))

    def provider_prompt(self, setup):
        if setup.step == "id":
            return (
                "Добавление провайдера. Шаг 1/5: отправьте ID провайдера, например openrouter.\n"
                "Строчные латинские буквы, цифры и _, начинается с буквы. Отмена: /cancel"
            )
        if setup.step == "base_url":
            return (
                "Шаг 2/5: отправьте базовый URL API, например https://openrouter.ai/api/v1.\n"
                "Бот сам добавит /responses или /chat/completions. Отмена: /cancel"
            )
        if setup.step == "api_type":
            return (
                "Шаг 3/5: тип API. Отправьте 1 для responses или 2 для chat_completions.\n"
                "Отмена: /cancel"
            )
        if setup.step == "models":
            return (
                "Шаг 5/5: выберите модели из списка выше.\n"
                "Отправьте номера через запятую (например 1,3), all — все модели, "
                "manual — ввести ID вручную.\nОтмена: /cancel"
            )
        if setup.step == "models_manual":
            return (
                "Шаг 5/5: отправьте ID моделей через запятую, например gpt-6,model-2.\n"
                "Пробелы внутри ID недопустимы. Отмена: /cancel"
            )
        return (
            "Шаг 4/5: отправьте API-ключ одним сообщением без пробелов.\n"
            "Я попытаюсь удалить это сообщение из чата, затем запрошу доступные модели через GET /models.\n"
            "Ключ сохранится в Gist в зашифрованном виде только после выбора моделей. Отмена: /cancel"
        )

    def provider_setup_provider(self, setup):
        return Provider(
            setup.provider_id, setup.base_url, setup.api_key, (), setup.api_type,
            user_agent=os.environ.get("MODEL_CHECK_USER_AGENT", USER_AGENT),
            originator=os.environ.get("MODEL_CHECK_ORIGINATOR", ORIGINATOR),
        )

    def parse_discovered_models(self, available, text):
        available = available or ()
        if text.lower() == "all":
            if len(available) > 200:
                raise ValueError(
                    "В списке больше 200 моделей: выберите нужные номера через запятую или отправьте manual."
                )
            return parse_provider_models(available)
        parts = [part.strip() for part in text.split(",")]
        if all(part.isascii() and part.isdigit() for part in parts):
            if any(len(part) > 9 for part in parts):
                raise ValueError(f"Номера моделей должны быть от 1 до {len(available)}.")
            numbers = [int(part) for part in parts]
            if any(number < 1 or number > len(available) for number in numbers):
                raise ValueError(f"Номера моделей должны быть от 1 до {len(available)}.")
            return parse_provider_models(tuple(available[number - 1] for number in numbers))
        try:
            chosen = parse_provider_models(text)
        except ValueError:
            raise ValueError("Отправьте номера моделей через запятую, all или manual.") from None
        missing = [model for model in chosen if model not in available]
        if missing:
            preview = ", ".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            raise ValueError(
                f"Нет в списке доступных моделей: {preview}. Используйте номера, all или manual."
            )
        return chosen

    async def complete_provider_setup(self, context, user_id, setup, models):
        try:
            stored = StoredProvider.create(
                setup.provider_id, setup.base_url, setup.api_key, models, setup.api_type
            )
        except ValueError as error:
            await self.send_private(
                context.bot, user_id, f"{error}\nПопробуйте ещё раз. Отмена: /cancel"
            )
            return
        self.persisted_providers[stored.id] = stored
        self.clear_provider_setup(user_id)
        self.refresh_providers()
        await self.save_config()
        if self.store is None:
            key_note = "Gist не настроен: провайдер и ключ хранятся только в памяти до перезапуска."
        else:
            key_note = (
                "Ключ хранится в Gist в зашифрованном виде; "
                "при смене токена бота провайдера нужно добавить заново."
            )
        await self.send_private(
            context.bot, user_id,
            f"Провайдер {stored.id} добавлен: {len(stored.models)} моделей, {stored.api_type}.\n"
            f"Проверить: /check {stored.id}\n"
            "Добавить модели в отслеживание: /track\n"
            f"{key_note}\n{self.storage_note}",
        )

    async def delete_secret_message(self, message):
        delete = getattr(message, "delete", None)
        if not callable(delete):
            return True
        try:
            await delete()
            return True
        except TelegramError:
            LOGGER.warning("Не удалось удалить сообщение с API-ключом; удалите его вручную")
            return False

    def model_preview(self, models, limit=5):
        preview = ", ".join(models[:limit])
        if len(models) > limit:
            preview += f" и ещё {len(models) - limit}"
        return preview

    def provider_edit_menu(self, stored):
        return (
            f"Провайдер {stored.id}:\n"
            f"URL: {stored.base_url}\n"
            f"Тип API: {stored.api_type}\n"
            "API-ключ: задан (скрыт)\n"
            f"Модели ({len(stored.models)}): {self.model_preview(stored.models)}\n\n"
            "Что изменить?\n"
            "1. Модели\n"
            "2. API-ключ\n"
            "3. URL\n"
            "4. Тип API\n"
            "Отправьте номер. Отмена: /cancel"
        )

    def provider_edit_prompt(self, edit):
        stored = self.persisted_providers.get(edit.provider_id)
        if edit.step == "menu" and stored is not None:
            return self.provider_edit_menu(stored)
        if edit.step == "models":
            return (
                "Выберите модели из списка выше.\n"
                "Отправьте номера через запятую (например 1,3), all — все модели, "
                "manual — ввести ID вручную.\nОтмена: /cancel"
            )
        if edit.step == "models_manual":
            return (
                "Отправьте новый список ID моделей через запятую, например gpt-6,model-2.\n"
                "Список заменит текущие модели. Пробелы внутри ID недопустимы. Отмена: /cancel"
            )
        if edit.step == "api_key":
            return (
                f"Изменение API-ключа для {edit.provider_id}. "
                "Отправьте новый ключ одним сообщением без пробелов.\n"
                "Я попытаюсь удалить это сообщение из чата. Отмена: /cancel"
            )
        if edit.step == "base_url":
            current = f"\nТекущий URL: {stored.base_url}" if stored is not None else ""
            return (
                f"Изменение URL для {edit.provider_id}.{current}\n"
                "Отправьте новый базовый URL API, например https://openrouter.ai/api/v1.\n"
                "Бот сам добавит /responses или /chat/completions. Отмена: /cancel"
            )
        if edit.step == "api_type":
            current = f"\nТекущий тип API: {stored.api_type}" if stored is not None else ""
            return (
                f"Изменение типа API для {edit.provider_id}.{current}\n"
                "Отправьте 1 для responses или 2 для chat_completions. Отмена: /cancel"
            )
        return "Начните редактирование заново: /editprovider"

    async def restore_edit_provider(self, context, user_id, edit):
        stored = self.persisted_providers.get(edit.provider_id)
        if stored is not None:
            return stored
        self.clear_provider_edit(user_id)
        await self.send_private(
            context.bot, user_id,
            "Провайдер больше не настроен. Начните заново: /editprovider",
        )
        return None

    async def update_persisted_provider(self, context, user_id, edit, **changes):
        if self.provider_edits.get(user_id) is not edit:
            return None
        stored = await self.restore_edit_provider(context, user_id, edit)
        if stored is None:
            return None
        try:
            updated = StoredProvider.create(
                stored.id,
                changes.get("base_url", stored.base_url),
                changes.get("api_key", stored.api_key),
                changes.get("models", stored.models),
                changes.get("api_type", stored.api_type),
            )
        except ValueError as error:
            await self.send_private(
                context.bot, user_id, f"{error}\nПопробуйте ещё раз. Отмена: /cancel"
            )
            return None
        self.persisted_providers[stored.id] = updated
        self.clear_provider_edit(user_id)
        self.refresh_providers()
        await self.save_config()
        return updated

    async def begin_provider_models_edit(self, context, user_id, edit):
        stored = await self.restore_edit_provider(context, user_id, edit)
        if stored is None:
            return
        edit.step = "discovering"
        await self.send_private(
            context.bot, user_id,
            redact_secrets(
                f"Запрашиваю доступные модели: GET {stored.base_url}/models ...",
                (stored.api_key,),
            ),
        )
        provider = self.providers.get(stored.id) or self._provider_from_stored(stored)
        models, error = await self.fetch_provider_models(provider)
        if self.provider_edits.get(user_id) is not edit:
            return
        current = await self.restore_edit_provider(context, user_id, edit)
        if current is None:
            return
        if error is not None:
            edit.available_models = None
            edit.step = "models_manual"
            lines = [
                f"Не удалось получить список доступных моделей: {error}",
                f"Текущие модели ({len(current.models)}): {self.model_preview(current.models)}",
                self.provider_edit_prompt(edit),
            ]
            await self.send_private(
                context.bot, user_id,
                redact_secrets("\n".join(lines), (current.api_key,)),
            )
            return
        edit.available_models = models
        edit.step = "models"
        lines = [f"Доступные модели ({len(models)}) из GET /models:"]
        lines.extend(
            f"{number}. {model}" + (" (настроена)" if model in current.models else "")
            for number, model in enumerate(models, 1)
        )
        lines.append(f"Текущие модели ({len(current.models)}): {self.model_preview(current.models)}")
        lines.append("Наличие в списке не гарантирует доступ к генерации: его проверяет /check.")
        lines.append(self.provider_edit_prompt(edit))
        await self.send_private(
            context.bot, user_id,
            redact_secrets("\n".join(lines), (current.api_key,)),
        )

    async def complete_provider_models_edit(self, context, user_id, edit, models):
        updated = await self.update_persisted_provider(context, user_id, edit, models=models)
        if updated is None:
            return
        text = (
            f"Провайдер {updated.id} обновлён: моделей — {len(updated.models)}, "
            f"тип API — {updated.api_type}.\n"
            f"Проверить: /check {updated.id}\n"
        )
        removed = sorted({
            model for watches in self.tracked_models.values()
            for provider_id, model in watches
            if provider_id == updated.id and model not in updated.models
        })
        if removed:
            text += (
                "Отслеживаемые модели, которых больше нет в настройках, сохранены; "
                "проверки по ним приостановлены: " + ", ".join(removed) + "\n"
            )
        await self.send_private(context.bot, user_id, text + self.storage_note)

    async def edit_provider_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        if context.args:
            await update.effective_message.reply_text(
                "Вызовите /editprovider без аргументов, затем выберите провайдера. Отмена: /cancel"
            )
            return
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        options = tuple(sorted(self.persisted_providers))
        if not options:
            text = (
                "Нет провайдеров, добавленных через бота, для редактирования. "
                "Добавить: /addprovider. Провайдеры из Render меняются в Render."
            )
            if self.unreadable_providers:
                text += "\nНе удалось расшифровать: " + ", ".join(sorted(self.unreadable_providers)) + ". Удалить: /delprovider."
            await update.effective_message.reply_text(text)
            return
        self.provider_edits[user_id] = ProviderEdit("provider", options=options)
        lines = ["Редактирование провайдера. Выберите номер:"]
        lines.extend(f"{number}. {provider_id}" for number, provider_id in enumerate(options, 1))
        lines.append("Отправьте номер. Отмена: /cancel")
        if self.unreadable_providers:
            lines.append(
                "Не удалось расшифровать (только удаление): "
                + ", ".join(sorted(self.unreadable_providers)) + "; /delprovider"
            )
        await self.send_text(update.effective_message, "\n".join(lines))

    async def provider_edit_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        edit = self.provider_edits.get(user_id)
        if edit is None:
            return
        text = (update.effective_message.text or "").strip()
        if edit.step == "discovering":
            await update.effective_message.reply_text(
                "Список моделей ещё запрашивается. Подождите или /cancel."
            )
            return
        if edit.step == "provider":
            choices = {str(number): provider_id for number, provider_id in enumerate(edit.options, 1)}
            choice = choices.get(text)
            if choice is None:
                await update.effective_message.reply_text(
                    f"Отправьте номер от 1 до {len(edit.options)} из списка. Отмена: /cancel"
                )
                return
            stored = self.persisted_providers.get(choice)
            if stored is None:
                self.clear_provider_edit(user_id)
                await update.effective_message.reply_text(
                    "Провайдер больше не настроен. Начните заново: /editprovider"
                )
                return
            edit.provider_id = choice
            edit.step = "menu"
            await self.send_text(update.effective_message, self.provider_edit_menu(stored))
            return
        if edit.step == "menu":
            stored = await self.restore_edit_provider(context, user_id, edit)
            if stored is None:
                return
            if text not in ("1", "2", "3", "4"):
                await update.effective_message.reply_text(
                    "Отправьте номер от 1 до 4 из меню. Отмена: /cancel"
                )
                return
            if text == "1":
                await self.begin_provider_models_edit(context, user_id, edit)
                return
            edit.step = {"2": "api_key", "3": "base_url", "4": "api_type"}[text]
            await self.send_text(update.effective_message, self.provider_edit_prompt(edit))
            return
        stored = await self.restore_edit_provider(context, user_id, edit)
        if stored is None:
            return
        if edit.step == "api_key":
            deleted = await self.delete_secret_message(update.effective_message)
            try:
                api_key = validate_api_key(text)
            except ValueError as error:
                note = "" if deleted else "\nНе удалось удалить сообщение с ключом — удалите его вручную."
                await self.send_private(
                    context.bot, user_id,
                    redact_secrets(
                        f"{error}\nОтправьте ключ ещё раз. Отмена: /cancel{note}", (text,)
                    ),
                )
                return
            updated = await self.update_persisted_provider(
                context, user_id, edit, api_key=api_key
            )
            if updated is None:
                return
            warning = (
                "" if deleted
                else "\n⚠️ Не удалось удалить сообщение с ключом — удалите его из чата вручную."
            )
            if self.store is None:
                key_note = "Gist не настроен: новый ключ хранится только в памяти до перезапуска."
            else:
                key_note = (
                    "Новый ключ зашифрован и сохраняется в Gist; "
                    "при смене токена бота его нужно задать заново."
                )
            await self.send_private(
                context.bot, user_id,
                redact_secrets(
                    f"API-ключ провайдера {updated.id} обновлён.\n"
                    "URL, тип API и модели сохранены.\n"
                    f"{key_note}\n"
                    f"Проверить: /available {updated.id} или /check {updated.id}\n"
                    f"{self.storage_note}{warning}",
                    (api_key,),
                ),
            )
            return
        if edit.step == "base_url":
            try:
                base_url = validate_base_url(text)
            except ValueError as error:
                await update.effective_message.reply_text(
                    f"{error}\n{self.provider_edit_prompt(edit)}"
                )
                return
            updated = await self.update_persisted_provider(
                context, user_id, edit, base_url=base_url
            )
            if updated is None:
                return
            await self.send_private(
                context.bot, user_id,
                f"URL провайдера {updated.id} обновлён: {updated.base_url}\n"
                f"API-ключ, тип API и модели сохранены. Доступные модели: /available {updated.id}\n"
                f"{self.storage_note}",
            )
            return
        if edit.step == "api_type":
            api_type = {"1": "responses", "2": "chat_completions"}.get(text.lower(), text)
            try:
                api_type = normalize_api_type(api_type)
            except ValueError as error:
                await update.effective_message.reply_text(
                    f"{error}\n{self.provider_edit_prompt(edit)}"
                )
                return
            updated = await self.update_persisted_provider(
                context, user_id, edit, api_type=api_type
            )
            if updated is None:
                return
            await self.send_private(
                context.bot, user_id,
                f"Тип API провайдера {updated.id} изменён: {updated.api_type}.\n"
                f"URL, ключ и модели сохранены. Проверить: /check {updated.id}\n"
                f"{self.storage_note}",
            )
            return
        if edit.step == "models":
            if text.lower() in ("manual", "вручную"):
                edit.step = "models_manual"
                await self.send_private(
                    context.bot, user_id,
                    redact_secrets(
                        f"Ручной ввод моделей. Текущие модели ({len(stored.models)}): "
                        f"{self.model_preview(stored.models)}\n"
                        f"{self.provider_edit_prompt(edit)}",
                        (stored.api_key,),
                    ),
                )
                return
            try:
                models = self.parse_discovered_models(edit.available_models, text)
            except ValueError as error:
                message = redact_secrets(
                    f"{error}\n{self.provider_edit_prompt(edit)}", (stored.api_key,)
                )
                await self.send_private(context.bot, user_id, message)
                return
            await self.complete_provider_models_edit(context, user_id, edit, models)
            return
        if edit.step == "models_manual":
            try:
                models = parse_provider_models(text)
            except ValueError as error:
                await self.send_private(
                    context.bot, user_id, f"{error}\nПопробуйте ещё раз. Отмена: /cancel"
                )
                return
            await self.complete_provider_models_edit(context, user_id, edit, models)
            return
        self.clear_provider_edit(user_id)
        await self.send_private(
            context.bot, user_id, "Неизвестный шаг редактирования; начните заново: /editprovider"
        )

    async def add_provider_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        if context.args:
            await update.effective_message.reply_text(
                "Вызовите /addprovider без аргументов, затем отправьте данные по шагам. Отмена: /cancel"
            )
            return
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        setup = ProviderSetup("id")
        self.provider_setups[user_id] = setup
        await update.effective_message.reply_text(self.provider_prompt(setup))

    async def provider_setup_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        setup = self.provider_setups.get(user_id)
        if setup is None:
            return
        text = (update.effective_message.text or "").strip()
        if setup.step == "discovering":
            await update.effective_message.reply_text(
                "Список моделей ещё запрашивается. Подождите или /cancel."
            )
            return
        if setup.step == "api_key":
            deleted = await self.delete_secret_message(update.effective_message)
            try:
                setup.api_key = validate_api_key(text)
            except ValueError as error:
                note = "" if deleted else "\nНе удалось удалить сообщение с ключом — удалите его вручную."
                await self.send_private(
                    context.bot, user_id, f"{error}\nОтправьте ключ ещё раз. Отмена: /cancel{note}"
                )
                return
            setup.step = "discovering"
            waiting = f"Ключ принят. Запрашиваю доступные модели: GET {setup.base_url}/models ..."
            if not deleted:
                waiting += "\n⚠️ Не удалось удалить сообщение с ключом — удалите его из чата вручную."
            await self.send_private(context.bot, user_id, redact_secrets(waiting, (setup.api_key,)))
            provider = self.provider_setup_provider(setup)
            models, error = await self.fetch_provider_models(provider)
            if self.provider_setups.get(user_id) is not setup:
                return
            if error is not None:
                setup.available_models = None
                setup.step = "models_manual"
                message = (
                    f"Не удалось получить список доступных моделей: {error}\n"
                    + self.provider_prompt(setup)
                )
                await self.send_private(context.bot, user_id, redact_secrets(message, (setup.api_key,)))
                return
            setup.available_models = models
            setup.step = "models"
            lines = [f"Доступные модели ({len(models)}) из GET /models:"]
            lines.extend(f"{number}. {model}" for number, model in enumerate(models, 1))
            lines.append("Наличие в списке не гарантирует доступ к генерации: его проверяет /check.")
            lines.append(self.provider_prompt(setup))
            await self.send_private(
                context.bot, user_id, redact_secrets("\n".join(lines), (setup.api_key,))
            )
            return
        if setup.step == "models":
            if text.lower() in ("manual", "вручную"):
                setup.step = "models_manual"
                await self.send_private(
                    context.bot, user_id, "Ручной ввод моделей.\n" + self.provider_prompt(setup)
                )
                return
            try:
                models = self.parse_discovered_models(setup.available_models, text)
            except ValueError as error:
                message = redact_secrets(
                    f"{error}\n{self.provider_prompt(setup)}", (setup.api_key,)
                )
                await self.send_private(context.bot, user_id, message)
                return
            await self.complete_provider_setup(context, user_id, setup, models)
            return
        if setup.step == "models_manual":
            try:
                models = parse_provider_models(text)
            except ValueError as error:
                await self.send_private(
                    context.bot, user_id, f"{error}\nПопробуйте ещё раз. Отмена: /cancel"
                )
                return
            await self.complete_provider_setup(context, user_id, setup, models)
            return
        try:
            if setup.step == "id":
                provider_id = validate_provider_id(text)
                if provider_id in self.providers or provider_id in self.unreadable_providers:
                    raise ValueError("Провайдер с таким ID уже настроен. Удалить добавленного ботом: /delprovider")
                setup.provider_id = provider_id
                setup.step = "base_url"
            elif setup.step == "base_url":
                setup.base_url = validate_base_url(text)
                setup.step = "api_type"
            elif setup.step == "api_type":
                api_type = {"1": "responses", "2": "chat_completions"}.get(text.lower(), text)
                setup.api_type = normalize_api_type(api_type)
                setup.step = "api_key"
            else:
                raise ValueError("Неизвестный шаг добавления; начните заново: /addprovider")
        except ValueError as error:
            await update.effective_message.reply_text(f"{error}\nПопробуйте ещё раз. Отмена: /cancel")
            return
        await update.effective_message.reply_text(self.provider_prompt(setup))

    async def del_provider_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        if context.args:
            await update.effective_message.reply_text(
                "Вызовите /delprovider без аргументов, затем выберите номер."
            )
            return
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        options = tuple(sorted(set(self.persisted_providers) | set(self.unreadable_providers)))
        if not options:
            await update.effective_message.reply_text(
                "Нет провайдеров, добавленных через бота. Провайдеры из переменных Render удаляются только в Render."
            )
            return
        self.provider_deletions[user_id] = options
        lines = ["Удаление провайдера. Выберите номер:"]
        for number, provider_id in enumerate(options, 1):
            note = " (не удалось расшифровать)" if provider_id in self.unreadable_providers else ""
            lines.append(f"{number}. {provider_id}{note}")
        lines.append("Отправьте номер. Отмена: /cancel")
        await self.send_text(update.effective_message, "\n".join(lines))

    async def provider_deletion_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        options = self.provider_deletions.get(user_id)
        if options is None:
            return
        choices = {str(number): option for number, option in enumerate(options, 1)}
        choice = choices.get((update.effective_message.text or "").strip())
        if choice is None:
            await update.effective_message.reply_text(
                f"Отправьте номер от 1 до {len(options)} из списка. Отмена: /cancel"
            )
            return
        self.provider_deletions.pop(user_id, None)
        self.persisted_providers.pop(choice, None)
        self.unreadable_providers.pop(choice, None)
        self.refresh_providers()
        await self.save_config()
        text = f"Провайдер {choice} удалён из настроек бота."
        if choice in self.env_providers:
            text += "\nОн снова используется из переменных Render."
        if any(provider_id == choice for watches in self.tracked_models.values() for provider_id, _ in watches):
            text += "\nОтслеживаемые модели с этим провайдером сохранены; проверки по ним приостановлены."
        await self.send_text(update.effective_message, text + "\n" + self.storage_note)

    async def track_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.begin_tracking_selection(update, context, "add")

    async def untrack_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.begin_tracking_selection(update, context, "remove")

    async def model_interval_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.begin_tracking_selection(update, context, "interval")

    def interval_label(self, watch):
        if watch.interval_minutes is None:
            return f"{self.interval_minutes} мин. (общий)"
        return f"{watch.interval_minutes} мин. (свой)"

    async def set_model_interval(self, update, pair, value):
        user_id = update.effective_user.id
        watch = self.tracked_models.get(user_id, {}).get(pair)
        if watch is None:
            await update.effective_message.reply_text("Сначала добавьте эту модель через /track. Ваши модели: /tracking")
            return
        try:
            minutes = None if value.lower() in ("0", "default") else parse_check_interval(value)
        except (ValueError, OverflowError):
            await update.effective_message.reply_text("Отправьте целое число минут от 1 или 0 для общего интервала.")
            return
        self.tracking_selections.pop(user_id, None)
        watch.interval_minutes = minutes
        watch.due_at = monotonic() + minutes * 60 if minutes is not None else 0
        await self.save_config()
        await self.send_text(update.effective_message, f"{pair[0]} / {pair[1]}: {self.interval_label(watch)}.\n{self.storage_note}")

    async def tracking_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        pairs = self.tracked_models.get(user_id, {})
        if user_id not in self.tracked_models:
            text = "Отслеживание не включено: вы получаете общие автоотчёты. Добавить модель: /track"
        elif not pairs:
            text = "Список отслеживания пуст. Автоуведомлений не будет. Добавить модель: /track"
        else:
            lines = [f"Ваши модели. Общий интервал: {self.interval_minutes} мин."]
            labels = {None: "нет данных", "online": "✅ OK", "offline": "🔴 OFFLINE"}
            for number, ((provider_id, model), watch) in enumerate(sorted(pairs.items()), 1):
                provider = self.providers.get(provider_id)
                active = provider and provider.api_key and model in provider.models
                state = labels[watch.state] if active else "проверки отключены"
                lines.append(f"{number}. {provider_id} / {model} — {state}, {self.interval_label(watch)}")
            lines.append("Изменить интервал: /modelinterval. Удалить: /untrack")
            text = "\n".join(lines)
        await self.send_text(update.effective_message, text + "\n" + self.storage_note)

    async def tracking_selection_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        if user_id in self.provider_setups:
            await self.provider_setup_message(update, context)
            return
        if user_id in self.provider_edits:
            await self.provider_edit_message(update, context)
            return
        if user_id in self.provider_deletions:
            await self.provider_deletion_message(update, context)
            return
        selection = self.tracking_selections.get(user_id)
        if selection is None or not await self.can_edit_settings(update):
            return
        if selection.model is not None:
            await self.set_model_interval(update, (selection.provider_id, selection.model), update.effective_message.text.strip())
            return
        # Use the exact displayed options, so model numbers stay stable throughout
        # the conversation and arbitrary model/provider names cannot be injected.
        options = {str(number): option for number, option in enumerate(selection.options, 1)}
        choice = options.get(update.effective_message.text.strip())
        if choice is None:
            await update.effective_message.reply_text(f"Отправьте номер от 1 до {len(options)} из списка. Отмена: /cancel")
            return
        pairs = self.tracked_models.get(user_id, {})
        if selection.provider_id is None:
            provider = self.providers.get(choice)
            if provider is None and selection.action == "add":
                self.tracking_selections.pop(user_id, None)
                await update.effective_message.reply_text("Провайдер больше не настроен. Начните выбор заново.")
                return
            if selection.action == "add":
                if not provider.api_key:
                    await self.send_text(update.effective_message, f"Не задан {provider.key_env}. Выберите другого провайдера или /cancel.")
                    return
                models = provider.models
            else:
                watched = {model for provider_id, model in pairs if provider_id == choice}
                configured = provider.models if provider else ()
                models = tuple(m for m in configured if m in watched) + tuple(sorted(watched.difference(configured)))
            if not models:
                await update.effective_message.reply_text("Нет моделей для выбора. Выберите другого провайдера или /cancel.")
                return
            self.tracking_selections[user_id] = TrackingSelection(selection.action, models, provider_id=choice)
            label = "Настроенные модели" if selection.action == "add" else "Ваши отслеживаемые модели"
            lines = [f"{label} у {choice}:"]
            for number, model in enumerate(models, 1):
                note = " (уже отслеживается)" if selection.action == "add" and (choice, model) in pairs else ""
                if selection.action == "interval":
                    note = " — " + self.interval_label(pairs[choice, model])
                lines.append(f"{number}. {model}{note}")
            lines.append("Отправьте номер модели. Отмена: /cancel")
            if selection.action == "add":
                lines.append("Наличие в списке не гарантирует доступ: он проверяется запросом к модели по расписанию.")
            await self.send_text(update.effective_message, "\n".join(lines))
            return

        pair = (selection.provider_id, choice)
        self.tracking_selections.pop(user_id, None)
        if selection.action == "interval":
            self.tracking_selections[user_id] = TrackingSelection("interval", (), selection.provider_id, choice)
            await self.send_text(
                update.effective_message,
                f"{pair[0]} / {pair[1]}: {self.interval_label(pairs[pair])}.\n"
                f"Отправьте количество минут или 0 для общего интервала ({self.interval_minutes} мин.). Отмена: /cancel",
            )
            return
        if selection.action == "add":
            provider = self.providers.get(selection.provider_id)
            if provider is None or not provider.api_key or choice not in provider.models:
                await update.effective_message.reply_text("Настройки провайдера изменились. Повторите /track.")
                return
            pairs = self.tracked_models.setdefault(user_id, {})
            if pair in pairs:
                await self.send_text(update.effective_message, f"{pair[0]} / {pair[1]} уже отслеживается. Список: /tracking")
                return
            pairs[pair] = Watch()
            text = (
                f"Добавлено: {pair[0]} / {pair[1]}. Интервал: {self.interval_minutes} мин.\n"
                "Бот сообщит о первом OK, потере доступа и восстановлении. "
                "Задать свой интервал: /modelinterval."
            )
        else:
            if pair not in pairs:
                await update.effective_message.reply_text("Эта модель уже удалена из отслеживания. Список: /tracking")
                return
            del pairs[pair]
            text = f"Удалено из отслеживания: {pair[0]} / {pair[1]}."
            if not pairs:
                text += "\nСписок пуст: автоуведомлений больше не будет. Добавить: /track"
        await self.save_config()
        await self.send_text(update.effective_message, text + "\n" + self.storage_note)

    async def check_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        async with self.start_lock:
            if self.task is not None and not self.task.done():
                await update.effective_message.reply_text("Уже идёт проверка. Используйте /status или /cancel.")
                return
            try:
                if len(context.args) > 2:
                    raise ValueError("Использование: /check [провайдер|all] [модель]")
                selected = self.select_providers(context.args[0].lower() if context.args else "all")
                model = context.args[1] if len(context.args) == 2 else None
                if model and any(model not in provider.models for provider in selected):
                    raise ValueError("Модель не настроена для выбранных провайдеров. Смотрите /models.")
                ready = [provider for provider in selected if provider.api_key]
                if not ready:
                    raise ValueError("Не заданы API-ключи: " + ", ".join(provider.key_env for provider in selected))
            except ValueError as error:
                await self.send_text(update.effective_message, str(error))
                return
            plan = [(provider, name) for provider in ready for name in ((model,) if model else provider.models)]
            skipped = [provider.id for provider in selected if not provider.api_key]
            text = f"Запускаю {len(plan)} проверок. Это реальные API-запросы; возможны списания. Ход: /status."
            if skipped:
                text += "\nПропущены провайдеры без ключей: " + ", ".join(skipped)
            await self.send_text(update.effective_message, text)
            self.start_check(context, plan, message=update.effective_message, update=update, skipped=skipped)

    async def run_checks(self, message, plan, *, bot=None, skipped=(), report_users=None, subscriptions=None):
        results = []
        try:
            for provider, model in plan:
                if self.cancel_event.is_set():
                    break
                self.progress = f"Проверено: {len(results)}/{len(plan)}\nСейчас: {provider.id} / {model}"
                status, details = await asyncio.to_thread(check_model, model, provider, self.cancel_event)
                if status == "CANCELLED":
                    break
                results.append({
                    "provider": provider.id, "model": model, "status": status,
                    "details": redact_secrets(details, self.secrets),
                })
                if subscriptions and not self.cancel_event.is_set():
                    await self.record_result(bot, (provider.id, model), status, subscriptions)
                if len(results) < len(plan):
                    await asyncio.to_thread(self.cancel_event.wait, DELAY_BETWEEN_MODELS)
            working = sum(row["status"] == "WORKING" for row in results)
            warnings = sum(row["status"] == "WARNING" for row in results)
            failed = len(results) - working - warnings
            heading = "Проверка отменена" if self.cancel_event.is_set() else "Проверка завершена"
            self.progress = (
                f"{heading}: {len(results)}/{len(plan)}\n"
                f"✅ Работают: {working} | ⚠️ Предупреждения: {warnings} | ❌ Ошибки: {failed}"
            )
            stamp = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            kind = "Автоотчёт" if message is None else "Отчёт"
            lines = [f"🔎 {kind} · {stamp}", self.progress]
            if skipped:
                lines.append("Пропущены провайдеры без ключей: " + ", ".join(skipped))
            for row in results:
                symbol = "✅" if row["status"] == "WORKING" else "⚠️" if row["status"] == "WARNING" else "❌"
                lines.append(f"{symbol} {row['provider']} / {row['model']}: {row['status']}")
                if row["status"] != "WORKING":
                    lines.append("  " + row["details"])
            await self.send_report(message, bot, "\n".join(lines), user_ids=report_users)
        except asyncio.CancelledError:
            self.cancel_event.set()
            raise
        except Exception as error:
            # Exception strings from HTTP clients can contain credential-bearing URLs.
            self.progress = "Проверка прервана из-за внутренней ошибки. Повторите /check."
            LOGGER.error("Ошибка проверки: %s", type(error).__name__)
            try:
                await self.send_report(message, bot, self.progress, user_ids=report_users)
            except TelegramError:
                LOGGER.error("Не удалось отправить сообщение о завершении проверки")
        finally:
            self.owner_id = None

    async def status_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if await self.authorize(update):
            await self.send_text(
                update.effective_message, f"Общий интервал: {self.interval_minutes} мин. Интервалы моделей: /tracking\n"
                f"{self.progress}\n{self.storage_note}",
            )

    async def interval_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.can_edit_settings(update):
            return
        user_id = update.effective_user.id
        self.tracking_selections.pop(user_id, None)
        self.clear_provider_flows(user_id)
        if not context.args:
            await update.effective_message.reply_text(
                f"Общий интервал: {self.interval_minutes} мин. Изменить: /interval 15\n"
                "Для одной модели: /modelinterval или /interval xingchi gpt-6 5.\n"
                f"Вернуть общий: /interval xingchi gpt-6 default\n{self.storage_note}"
            )
            return
        if len(context.args) == 3:
            provider_id, model, value = context.args
            await self.set_model_interval(update, (provider_id.lower(), model), value)
            return
        if len(context.args) != 1:
            await update.effective_message.reply_text("Использование: /interval [провайдер модель] <минуты>")
            return
        try:
            minutes = parse_check_interval(context.args[0])
        except (ValueError, OverflowError):
            await update.effective_message.reply_text("Нужен допустимый положительный целый интервал в минутах. Например: /interval 15")
            return
        self.interval_minutes = minutes
        self.global_due = monotonic() + minutes * 60
        await self.save_config()
        await update.effective_message.reply_text(
            f"Общий интервал автопроверок: {minutes} мин. Индивидуальные интервалы сохранены.\n{self.storage_note}"
        )

    async def cancel_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        user_id = update.effective_user.id
        setup = self.provider_setups.get(user_id)
        if setup is not None:
            self.clear_provider_setup(user_id)
            await update.effective_message.reply_text(
                "Добавление провайдера отменено. Настройки не изменены.\n"
                "Если нужно остановить текущую проверку, отправьте /cancel ещё раз."
            )
            return
        if user_id in self.provider_edits:
            self.clear_provider_edit(user_id)
            await update.effective_message.reply_text(
                "Редактирование провайдера отменено. Настройки не изменены.\n"
                "Если нужно остановить текущую проверку, отправьте /cancel ещё раз."
            )
            return
        if self.provider_deletions.pop(user_id, None) is not None:
            await update.effective_message.reply_text(
                "Удаление провайдера отменено. Настройки не изменены.\n"
                "Если нужно остановить текущую проверку, отправьте /cancel ещё раз."
            )
            return
        if self.tracking_selections.pop(user_id, None) is not None:
            await update.effective_message.reply_text(
                "Выбор отменён. Список отслеживания не изменён.\n"
                "Если нужно остановить текущую проверку, отправьте /cancel ещё раз."
            )
            return
        if self.task is None or self.task.done():
            await update.effective_message.reply_text("Сейчас нет активной проверки.")
        elif self.owner_id is not None and update.effective_user.id != self.owner_id:
            await update.effective_message.reply_text("Отменить проверку может запустивший её пользователь.")
        else:
            self.cancel_event.set()
            await update.effective_message.reply_text(
                "Отмена запрошена. Дождусь текущего сетевого чтения; новые запросы этой проверки запускаться не будут.\n"
                "Отменяется только текущая проверка — расписание автопроверок сохранено."
            )


async def set_commands(application):
    commands = [
        ("start", "Помощь"), ("providers", "Провайдеры"), ("available", "Доступные модели API"),
        ("addprovider", "Добавить провайдера"), ("editprovider", "Изменить провайдера бота"),
        ("delprovider", "Удалить провайдера бота"),
        ("models", "Настроенные модели"),
        ("check", "Проверить доступ"), ("status", "Ход проверки"), ("cancel", "Отменить проверку"),
        ("interval", "Общий интервал автопроверок"), ("modelinterval", "Интервал отдельной модели"),
        ("track", "Отслеживать модель"), ("untrack", "Убрать из отслеживания"), ("tracking", "Моё отслеживание"),
        ("id", "Ваш Telegram User ID"),
    ]
    await application.bot.set_my_commands([BotCommand(command, text) for command, text in commands])


async def initialize_bot(application):
    checker = application.bot_data["checker"]
    await checker.restore_config()
    await set_commands(application)
    checker.schedule_checks(application.job_queue)


async def on_error(update, context):
    LOGGER.error("Ошибка Telegram: %s", type(context.error).__name__)
    if isinstance(context.error, (Conflict, InvalidToken)):
        # The supervisor must not leave an HTTP-healthy service with a dead poller.
        context.application.bot_data["fatal_error"] = True
        checker = context.application.bot_data["checker"]
        checker.cancel_event.set()
        context.application.stop_running()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    token = os.environ.get("MODEL_CHECKER_BOT_TOKEN", "").strip()
    if not token:
        LOGGER.error("Не задана переменная MODEL_CHECKER_BOT_TOKEN")
        return 1
    gist_id = os.environ.get("GIST_ID", "").strip()
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    store = CheckerGist(gist_id, github_token, token) if gist_id and github_token else None
    if store is None:
        LOGGER.warning("Задайте GIST_ID и GITHUB_TOKEN для сохранения настроек и статусов после перезапуска")
    try:
        checker = ProviderBot(
            load_providers(), load_allowed_user_ids(os.environ.get("MODEL_CHECKER_ALLOWED_USER_IDS", "")), token,
            store=store,
        )
        if not checker.allowed_user_ids:
            LOGGER.warning("MODEL_CHECKER_ALLOWED_USER_IDS не задан: проверки закрыты; получите свой ID через /id")
        application = Application.builder().token(token).post_init(initialize_bot).build()
        application.bot_data["checker"] = checker
        for command, handler in (
            ("start", checker.help_command), ("help", checker.help_command), ("id", checker.id_command),
            ("providers", checker.providers_command), ("available", checker.available_command),
            ("addprovider", checker.add_provider_command), ("editprovider", checker.edit_provider_command),
            ("delprovider", checker.del_provider_command),
            ("models", checker.models_command),
            ("check", checker.check_command), ("status", checker.status_command), ("cancel", checker.cancel_command),
            ("interval", checker.interval_command), ("modelinterval", checker.model_interval_command),
            ("track", checker.track_command), ("untrack", checker.untrack_command), ("tracking", checker.tracking_command),
        ):
            application.add_handler(CommandHandler(command, handler))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, checker.tracking_selection_message))
        application.add_error_handler(on_error)
        LOGGER.info("Запускается отдельный бот проверки провайдеров")
        application.run_polling(drop_pending_updates=True, allowed_updates=["message"], bootstrap_retries=0)
        return 1 if application.bot_data.get("fatal_error") else 0
    except (ValueError, TelegramError) as error:
        LOGGER.error("Не удалось запустить бот: %s", redact_secrets(error, (token,)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
