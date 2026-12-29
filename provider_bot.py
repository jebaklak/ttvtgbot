"""A Telegram bot for scheduled and on-demand provider/model access checks."""

import asyncio
import logging
import os
import threading
from datetime import datetime, timezone

from telegram import BotCommand, Update
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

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
    "/interval [минуты] — посмотреть или изменить интервал автопроверок\n"
    "/status — ход проверки\n"
    "/cancel — отменить проверку\n"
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

    def text_chunks(self, text):
        text = redact_secrets(text, self.secrets)
        # Stay below Telegram's UTF-16 message limit, including emoji.
        for offset in range(0, len(text), 1900):
            yield text[offset:offset + 1900]

    async def send_text(self, message, text):
        for chunk in self.text_chunks(text):
            await message.reply_text(chunk)

    async def send_report(self, message, bot, text):
        if message is not None:
            await self.send_text(message, text)
            return
        for user_id in sorted(self.allowed_user_ids):
            try:
                for chunk in self.text_chunks(text):
                    await bot.send_message(chat_id=user_id, text=chunk)
            except TelegramError as error:
                # A blocked/unstarted chat must not stop delivery to other users.
                LOGGER.warning("Не удалось отправить автоотчёт пользователю %s: %s", user_id, type(error).__name__)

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

    def start_check(self, context, plan, *, message=None, update=None, skipped=()):
        self.cancel_event = threading.Event()
        self.owner_id = update.effective_user.id if update is not None else None
        self.progress = f"Проверено: 0/{len(plan)}"
        self.task = context.application.create_task(
            self.run_checks(message, plan, bot=context.bot, skipped=skipped), update=update,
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
            plan = [(provider, model) for provider in ready for model in provider.models]
            skipped = [provider.id for provider in self.providers.values() if not provider.api_key]
            self.start_check(context, plan, skipped=skipped)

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
        await update.effective_message.reply_text(
            f"Автопроверка каждые {self.interval_minutes} мин., начиная через этот интервал после запуска.\n"
            "Автоотчёты приходят в личку пользователям из MODEL_CHECKER_ALLOWED_USER_IDS. "
            "Для получения сообщений сначала нажмите /start у этого бота.\n"
            f"Интервал хранится в памяти: после перезапуска снова {DEFAULT_INTERVAL_MINUTES} мин.\n\n" + HELP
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

    async def run_checks(self, message, plan, *, bot=None, skipped=()):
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
            await self.send_report(message, bot, "\n".join(lines))
        except asyncio.CancelledError:
            self.cancel_event.set()
            raise
        except Exception as error:
            # Exception strings from HTTP clients can contain credential-bearing URLs.
            self.progress = "Проверка прервана из-за внутренней ошибки. Повторите /check."
            LOGGER.error("Ошибка проверки: %s", type(error).__name__)
            try:
                await self.send_report(message, bot, self.progress)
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
        ):
            application.add_handler(CommandHandler(command, handler))
        application.add_error_handler(on_error)
        LOGGER.info("Запускается отдельный бот проверки провайдеров")
        application.run_polling(drop_pending_updates=True, allowed_updates=["message"], bootstrap_retries=0)
        return 1 if application.bot_data.get("fatal_error") else 0
    except (ValueError, TelegramError) as error:
        LOGGER.error("Не удалось запустить бот: %s", redact_secrets(error, (token,)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
