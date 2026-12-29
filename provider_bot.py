"""A Telegram bot for scheduled and on-demand provider/model access checks."""

import asyncio
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from telegram import BotCommand, Update
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from test_models import DELAY_BETWEEN_MODELS, check_model, load_providers, redact_secrets


LOGGER = logging.getLogger(__name__)
DEFAULT_INTERVAL_MINUTES = 30
HELP = (
    "🔎 Проверка доступа к моделям\n\n"
    "/providers — провайдеры и наличие ключей\n"
    "/models [провайдер] — настроенные модели\n"
    "/check — проверить всех настроенных провайдеров\n"
    "/check xingchi — проверить одного провайдера\n"
    "/check xingchi gpt-6 — проверить одну модель\n"
    "/track — добавить модель в отслеживание (выбор цифрами)\n"
    "/untrack — удалить модель из отслеживания (выбор цифрами)\n"
    "/tracking — ваш список отслеживания\n"
    "/interval [минуты] — посмотреть или изменить интервал автопроверок\n"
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
    if not value.isascii() or not value.isdigit() or int(value) <= 0:
        raise ValueError("Интервал должен быть положительным целым числом минут, например /interval 30")
    return int(value)


@dataclass(frozen=True)
class TrackingSelection:
    action: str
    options: tuple[str, ...]
    provider_id: str | None = None


class ProviderBot:
    def __init__(self, providers, allowed_user_ids, token="", interval_minutes=DEFAULT_INTERVAL_MINUTES):
        self.providers = providers
        self.allowed_user_ids = allowed_user_ids
        self.secrets = [token, *(provider.api_key for provider in providers.values())]
        self.task = None
        self.cancel_event = threading.Event()
        self.progress = "Проверка ещё не запускалась."
        self.owner_id = None
        self.interval_minutes = interval_minutes
        self.start_lock = asyncio.Lock()
        self.auto_job = None
        # A present but empty set means tracking mode with no active subscriptions.
        # Users who have never enabled tracking retain the original full auto-reports.
        self.tracked_models = {}
        self.tracking_selections = {}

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
        except TelegramError as error:
            # A blocked/unstarted chat must not stop delivery to other users.
            LOGGER.warning("Не удалось отправить автоуведомление пользователю %s: %s", user_id, type(error).__name__)

    async def send_report(self, message, bot, text, *, user_ids=None):
        if message is not None:
            await self.send_text(message, text)
            return
        recipients = self.allowed_user_ids if user_ids is None else self.allowed_user_ids.intersection(user_ids)
        for user_id in sorted(recipients):
            # A user may have enabled tracking while this batch was running.
            if user_id not in self.tracked_models:
                await self.send_private(bot, user_id, text)

    async def notify_tracked_online(self, bot, provider_id, model, subscriptions):
        pair = (provider_id, model)
        stamp = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        text = f"✅ {provider_id} / {model} — OK\nМодель отвечает на запросы.\n{stamp}"
        for user_id, pairs in sorted(subscriptions.items()):
            # Check both the batch snapshot and current subscriptions: removing a
            # model during a slow request must suppress its pending notification.
            if (user_id in self.allowed_user_ids and pair in pairs
                    and pair in self.tracked_models.get(user_id, set())):
                await self.send_private(bot, user_id, text)

    def schedule_checks(self, job_queue, interval_minutes=None):
        minutes = self.interval_minutes if interval_minutes is None else interval_minutes
        seconds = minutes * 60
        # Create the replacement first, so invalid intervals can't remove the existing schedule.
        job = job_queue.run_repeating(
            self.scheduled_check,
            interval=seconds,
            first=seconds,
            name="provider-model-checks",
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        if self.auto_job is not None:
            self.auto_job.schedule_removal()
        self.auto_job = job
        self.interval_minutes = minutes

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
        if not self.allowed_user_ids:
            return
        # Command handlers and scheduler callbacks can run at the same time.
        async with self.start_lock:
            if self.task is not None and not self.task.done():
                LOGGER.info("Автопроверка пропущена: предыдущая проверка ещё выполняется")
                return
            ready = [provider for provider in self.providers.values() if provider.api_key]
            if not ready:
                LOGGER.warning("Автопроверка пропущена: не заданы API-ключи провайдеров")
                return
            report_users = self.allowed_user_ids.difference(self.tracked_models)
            subscriptions = {
                user_id: frozenset(self.tracked_models[user_id])
                for user_id in self.allowed_user_ids if user_id in self.tracked_models
            }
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

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        self.tracking_selections.pop(update.effective_user.id, None)
        await update.effective_message.reply_text(
            f"Автопроверка каждые {self.interval_minutes} мин., начиная через этот интервал после запуска.\n"
            "Без отслеживания приходят общие автоотчёты. После /track для вас остаются только "
            "уведомления об OK выбранных моделей при каждой успешной автопроверке. "
            "После удаления последней модели автоуведомлений не будет. "
            "Ручной /check всегда присылает полный результат.\n"
            "Уведомления доступны пользователям из MODEL_CHECKER_ALLOWED_USER_IDS. "
            "Для получения сообщений сначала нажмите /start у этого бота.\n"
            f"Интервал и список отслеживания хранятся в памяти: после перезапуска снова "
            f"{DEFAULT_INTERVAL_MINUTES} мин. и общие автоотчёты.\n\n" + HELP
        )

    async def id_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.effective_message.reply_text(f"Ваш Telegram User ID: {update.effective_user.id}")

    async def providers_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        lines = ["Провайдеры (наличие ключа ещё не подтверждает доступ):"]
        for provider in self.providers.values():
            key_status = "ключ задан" if provider.api_key else f"не задан {provider.key_env}"
            lines.append(f"• {provider.id}: {key_status}; {provider.api_type}; моделей: {len(provider.models)}")
        await self.send_text(update.effective_message, "\n".join(lines))

    def select_providers(self, name):
        if name == "all":
            return list(self.providers.values())
        if name not in self.providers:
            raise ValueError("Неизвестный провайдер. Доступны: " + ", ".join(self.providers))
        return [self.providers[name]]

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
        if not await self.authorize(update):
            return
        user_id = update.effective_user.id
        self.tracking_selections.pop(user_id, None)
        command = "/track" if action == "add" else "/untrack"
        if context.args:
            await update.effective_message.reply_text(f"Вызовите {command} без аргументов, затем выбирайте номера из списков.")
            return
        pairs = self.tracked_models.get(user_id, set())
        if action == "remove":
            options = tuple(provider_id for provider_id in self.providers if any(pair[0] == provider_id for pair in pairs))
        else:
            options = tuple(self.providers)
        if not options:
            await update.effective_message.reply_text("Список отслеживания пуст. Добавить модель: /track")
            return
        self.tracking_selections[user_id] = TrackingSelection(action, options)
        label = "Добавление в отслеживание" if action == "add" else "Удаление из отслеживания"
        lines = [f"{label}. Выберите провайдера:"]
        for number, provider_id in enumerate(options, 1):
            provider = self.providers[provider_id]
            note = f" (не задан {provider.key_env})" if not provider.api_key else ""
            lines.append(f"{number}. {provider_id}{note}")
        lines.append("Отправьте номер провайдера. Отмена: /cancel")
        await self.send_text(update.effective_message, "\n".join(lines))

    async def track_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.begin_tracking_selection(update, context, "add")

    async def untrack_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.begin_tracking_selection(update, context, "remove")

    async def tracking_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        user_id = update.effective_user.id
        pairs = self.tracked_models.get(user_id, set())
        if user_id not in self.tracked_models:
            text = "Отслеживание не включено: вы получаете общие автоотчёты. Добавить модель: /track"
        elif not pairs:
            text = "Список отслеживания пуст. Автоуведомлений не будет. Добавить модель: /track"
        else:
            lines = [f"Ваше отслеживание (каждые {self.interval_minutes} мин.):"]
            lines.extend(f"{number}. {provider_id} / {model}" for number, (provider_id, model) in enumerate(sorted(pairs), 1))
            lines.append("Уведомления только об OK при каждой успешной автопроверке. Удалить: /untrack")
            text = "\n".join(lines)
        await self.send_text(update.effective_message, text + "\nСписок хранится до перезапуска бота.")

    async def tracking_selection_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user_id = update.effective_user.id
        selection = self.tracking_selections.get(user_id)
        if selection is None or not await self.authorize(update):
            return
        # Use the exact displayed options, so model numbers stay stable throughout
        # the conversation and arbitrary model/provider names cannot be injected.
        options = {str(number): option for number, option in enumerate(selection.options, 1)}
        choice = options.get(update.effective_message.text.strip())
        if choice is None:
            await update.effective_message.reply_text(f"Отправьте номер от 1 до {len(options)} из списка. Отмена: /cancel")
            return
        pairs = self.tracked_models.get(user_id, set())
        if selection.provider_id is None:
            provider = self.providers.get(choice)
            if provider is None:
                self.tracking_selections.pop(user_id, None)
                await update.effective_message.reply_text("Провайдер больше не настроен. Начните выбор заново.")
                return
            if selection.action == "add":
                if not provider.api_key:
                    await self.send_text(update.effective_message, f"Не задан {provider.key_env}. Выберите другого провайдера или /cancel.")
                    return
                models = provider.models
            else:
                models = tuple(model for model in provider.models if (choice, model) in pairs)
            if not models:
                await update.effective_message.reply_text("Нет моделей для выбора. Выберите другого провайдера или /cancel.")
                return
            self.tracking_selections[user_id] = TrackingSelection(selection.action, models, provider_id=choice)
            label = "Настроенные модели" if selection.action == "add" else "Ваши отслеживаемые модели"
            lines = [f"{label} у {choice}:"]
            for number, model in enumerate(models, 1):
                note = " (уже отслеживается)" if selection.action == "add" and (choice, model) in pairs else ""
                lines.append(f"{number}. {model}{note}")
            lines.append("Отправьте номер модели. Отмена: /cancel")
            if selection.action == "add":
                lines.append("Наличие в списке не гарантирует доступ: он проверяется запросом к модели по расписанию.")
            await self.send_text(update.effective_message, "\n".join(lines))
            return

        pair = (selection.provider_id, choice)
        self.tracking_selections.pop(user_id, None)
        if selection.action == "add":
            provider = self.providers.get(selection.provider_id)
            if provider is None or not provider.api_key or choice not in provider.models:
                await update.effective_message.reply_text("Настройки провайдера изменились. Повторите /track.")
                return
            pairs = self.tracked_models.setdefault(user_id, set())
            if pair in pairs:
                await self.send_text(update.effective_message, f"{pair[0]} / {pair[1]} уже отслеживается. Список: /tracking")
                return
            pairs.add(pair)
            text = (
                f"Добавлено: {pair[0]} / {pair[1]}.\nПроверка каждые {self.interval_minutes} мин. "
                "по /interval. Сообщение только при OK, при каждой успешной автопроверке.\n"
                "Для вас общие автоотчёты заменены отслеживанием. Ручной /check сохранён."
            )
        else:
            if pair not in pairs:
                await update.effective_message.reply_text("Эта модель уже удалена из отслеживания. Список: /tracking")
                return
            pairs.remove(pair)
            text = f"Удалено из отслеживания: {pair[0]} / {pair[1]}."
            if not pairs:
                text += "\nСписок пуст: автоуведомлений больше не будет. Добавить: /track"
        await self.send_text(update.effective_message, text + "\nСписок хранится до перезапуска бота.")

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
                if subscriptions is not None and status == "WORKING" and not self.cancel_event.is_set():
                    await self.notify_tracked_online(bot, provider.id, model, subscriptions)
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
                update.effective_message, f"Автопроверка: каждые {self.interval_minutes} мин.\n{self.progress}",
            )

    async def interval_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        if not context.args:
            await update.effective_message.reply_text(
                f"Автопроверка каждые {self.interval_minutes} мин. Изменить: /interval 15\n"
                f"После перезапуска интервал снова {DEFAULT_INTERVAL_MINUTES} мин."
            )
            return
        if len(context.args) != 1:
            await update.effective_message.reply_text("Использование: /interval <минуты>")
            return
        try:
            minutes = parse_check_interval(context.args[0])
            async with self.start_lock:
                self.schedule_checks(context.application.job_queue, minutes)
        except (ValueError, OverflowError):
            await update.effective_message.reply_text("Нужен допустимый положительный целый интервал в минутах. Например: /interval 15")
            return
        await update.effective_message.reply_text(
            f"Общий интервал автопроверок: {minutes} мин. Следующий автозапуск через {minutes} мин.\n"
            "Текущая проверка не прерывается. "
            f"После перезапуска интервал снова {DEFAULT_INTERVAL_MINUTES} мин."
        )

    async def cancel_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.authorize(update):
            return
        if self.tracking_selections.pop(update.effective_user.id, None) is not None:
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
        ("start", "Помощь"), ("providers", "Провайдеры"), ("models", "Настроенные модели"),
        ("check", "Проверить доступ"), ("status", "Ход проверки"), ("cancel", "Отменить проверку"),
        ("interval", "Интервал автопроверок"),
        ("track", "Отслеживать модель"), ("untrack", "Убрать из отслеживания"), ("tracking", "Моё отслеживание"),
        ("id", "Ваш Telegram User ID"),
    ]
    await application.bot.set_my_commands([BotCommand(command, text) for command, text in commands])


async def initialize_bot(application):
    await set_commands(application)
    application.bot_data["checker"].schedule_checks(application.job_queue)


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
    try:
        checker = ProviderBot(
            load_providers(), load_allowed_user_ids(os.environ.get("MODEL_CHECKER_ALLOWED_USER_IDS", "")), token,
        )
        if not checker.allowed_user_ids:
            LOGGER.warning("MODEL_CHECKER_ALLOWED_USER_IDS не задан: проверки закрыты; получите свой ID через /id")
        application = Application.builder().token(token).post_init(initialize_bot).build()
        application.bot_data["checker"] = checker
        for command, handler in (
            ("start", checker.help_command), ("help", checker.help_command), ("id", checker.id_command),
            ("providers", checker.providers_command), ("models", checker.models_command),
            ("check", checker.check_command), ("status", checker.status_command), ("cancel", checker.cancel_command),
            ("interval", checker.interval_command),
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
