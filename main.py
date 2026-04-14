import logging
import os
import asyncio
import re
import io
import json
import sqlite3
from datetime import datetime
from typing import Optional

import requests
from dotenv import load_dotenv
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


load_dotenv()

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
# Free models on OpenRouter rotate often. Keep model configurable via env.
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "google/gemma-3-27b-it:free")
OPENROUTER_FALLBACK_MODELS = os.getenv(
    "OPENROUTER_FALLBACK_MODELS",
    "openai/gpt-oss-120b:free,qwen/qwen3-next-80b-a3b-instruct:free,meta-llama/llama-3.3-70b-instruct:free,z-ai/glm-4.5-air:free",
)
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DB_PATH = os.getenv("BOT_DB_PATH", "bot_data.sqlite3")
BTN_NEW = "💬 Новый запрос"
BTN_MODEL = "🧠 Текущая модель"
BTN_MODEL_PICKER = "⚙️ Выбрать модель"
BTN_MODE_PICKER = "🎛️ Режим ответа"
BTN_HELP = "ℹ️ Помощь"
BTN_BACK = "⬅️ Назад"
BTN_EXPLAIN = "🧩 Объясни код проще"
MODE_SMART = "🧠 Умный"
MODE_FAST = "⚡ Быстрый"
MODE_CREATIVE = "✍️ Творческий"
MODE_CODE = "💻 Код"

MODE_CONFIG = {
    MODE_SMART: {
        "system_prompt": "Отвечай точно, структурно и практично. Давай лучший баланс качества и краткости.",
        "preferred_model": "openai/gpt-oss-120b:free",
    },
    MODE_FAST: {
        "system_prompt": "Отвечай очень кратко и быстро. Только по делу, без лишнего.",
        "preferred_model": "meta-llama/llama-3.2-3b-instruct:free",
    },
    MODE_CREATIVE: {
        "system_prompt": "Отвечай творчески: варианты, идеи, примеры, живой стиль. Но сохраняй полезность.",
        "preferred_model": "z-ai/glm-4.5-air:free",
    },
    MODE_CODE: {
        "system_prompt": "Ты сильный coding assistant. Давай рабочие решения, шаги и объяснения. Код оформляй аккуратно.",
        "preferred_model": "qwen/qwen3-next-80b-a3b-instruct:free",
    },
}


def _db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    with _db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                mode TEXT,
                model TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def _save_message(user_id: int, role: str, content: str, mode: str, model: Optional[str]) -> None:
    with _db_connect() as conn:
        conn.execute(
            """
            INSERT INTO chat_messages (user_id, role, content, mode, model, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, role, content, mode, model or "", datetime.utcnow().isoformat(timespec="seconds")),
        )
        conn.commit()


def _load_history(user_id: int, limit: int = 12) -> list[dict]:
    with _db_connect() as conn:
        rows = conn.execute(
            """
            SELECT role, content
            FROM chat_messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
    ordered = list(reversed(rows))
    return [{"role": row["role"], "content": row["content"]} for row in ordered if row["role"] in ("user", "assistant")]


def _load_recent_messages(user_id: int, limit: int = 12) -> list[sqlite3.Row]:
    with _db_connect() as conn:
        return conn.execute(
            """
            SELECT role, content, mode, model, created_at
            FROM chat_messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()


def _clear_history(user_id: int) -> None:
    with _db_connect() as conn:
        conn.execute("DELETE FROM chat_messages WHERE user_id = ?", (user_id,))
        conn.commit()


def _export_history_json(user_id: int) -> bytes:
    with _db_connect() as conn:
        rows = conn.execute(
            """
            SELECT role, content, mode, model, created_at
            FROM chat_messages
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,),
        ).fetchall()
    payload = [
        {
            "role": row["role"],
            "content": row["content"],
            "mode": row["mode"],
            "model": row["model"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _extract_error_message(response: requests.Response) -> str:
    try:
        error_payload = response.json()
        return error_payload.get("error", {}).get("message") or str(error_payload)
    except ValueError:
        return response.text or "unknown error"


def _get_model_candidates() -> list[str]:
    models = [OPENROUTER_MODEL]
    for model in OPENROUTER_FALLBACK_MODELS.split(","):
        model = model.strip()
        if model and model not in models:
            models.append(model)
    return models


def _short_model_name(model: str, max_len: int = 24) -> str:
    core = model.split("/")[-1]
    core = core.replace(":free", "")
    if len(core) <= max_len:
        return core
    return f"{core[:max_len - 1]}…"


def _build_main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_NEW), KeyboardButton(BTN_MODEL)],
            [KeyboardButton(BTN_MODEL_PICKER), KeyboardButton(BTN_MODE_PICKER)],
            [KeyboardButton(BTN_EXPLAIN)],
            [KeyboardButton(BTN_HELP)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Напиши сообщение для ИИ...",
    )


def _build_models_menu() -> ReplyKeyboardMarkup:
    model_buttons = [
        KeyboardButton(f"✅ {idx + 1}. {_short_model_name(model)}")
        for idx, model in enumerate(_get_model_candidates())
    ]
    rows = [model_buttons[i : i + 2] for i in range(0, len(model_buttons), 2)]
    rows.append([KeyboardButton(BTN_BACK)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, input_field_placeholder="Выбери модель")


def _build_modes_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(MODE_SMART), KeyboardButton(MODE_FAST)],
            [KeyboardButton(MODE_CREATIVE), KeyboardButton(MODE_CODE)],
            [KeyboardButton(BTN_BACK)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери режим ответа",
    )


async def _send_long_message(update: Update, text: str) -> None:
    if not update.message:
        return
    chunk_size = 3500
    parts = [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)] or [text]
    for part in parts:
        await update.message.reply_text(part)


async def _send_markdown_response(update: Update, answer: str, model_used: Optional[str] = None) -> None:
    if not update.message:
        return

    header = "✨ *Ответ готов*"
    if model_used:
        header += f"\n_Модель: `{model_used}`_"
    text = f"{header}\n\n{_format_answer_for_markdown(answer)}"

    try:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        await _send_long_message(update, answer)


def _sanitize_answer(answer: str) -> str:
    cleaned = answer
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"</?analysis>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</?final>", "", cleaned, flags=re.IGNORECASE)
    # Convert LaTeX isotope notation like \prescript{14}{6}{\text{C}} -> C-14 (Z=6)
    cleaned = re.sub(
        r"\\prescript\{(\d+)\}\{(\d+)\}\{\\text\{([^}]+)\}\}",
        r"\3-\1 (Z=\2)",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Convert isotope notation like ^{12}_{6}C -> C-12 (Z=6)
    cleaned = re.sub(
        r"\^\{(\d+)\}_\{(\d+)\}\s*([A-Za-zА-Яа-я]{1,3})",
        r"\3-\1 (Z=\2)",
        cleaned,
    )
    # Convert isotope notation like ^{12}{6}C or ^{12}{6}\!C -> C-12 (Z=6)
    cleaned = re.sub(
        r"\^\{(\d+)\}\{(\d+)\}\s*\\?!?\s*([A-Za-zА-Яа-я]{1,3})",
        r"\3-\1 (Z=\2)",
        cleaned,
    )
    # Convert ion notation like ^{23}{11}Na^{+} -> Na-23 (Z=11), charge +1
    cleaned = re.sub(
        r"\^\{(\d+)\}\{(\d+)\}\s*\\?!?\s*([A-Za-zА-Яа-я]{1,3})\^\{\s*([0-9]*)([+-])\s*\}",
        lambda m: (
            f"{m.group(3)}-{m.group(1)} (Z={m.group(2)}), charge "
            f"{m.group(5)}{m.group(4) if m.group(4) else '1'}"
        ),
        cleaned,
    )
    # Convert generic template ^{A}_{Z}\text{Symbol} -> Symbol-A (Z=Z)
    cleaned = re.sub(
        r"\^\{([A-Za-z0-9]+)\}_\{([A-Za-z0-9]+)\}\\text\{([^}]+)\}",
        r"\3-\1 (Z=\2)",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Remove display-math wrappers that look noisy in Telegram replies.
    cleaned = re.sub(r"\\\[\s*", "", cleaned)
    cleaned = re.sub(r"\s*\\\]", "", cleaned)
    # Remove inline math wrappers.
    cleaned = re.sub(r"\\\(\s*", "", cleaned)
    cleaned = re.sub(r"\s*\\\)", "", cleaned)
    # Remove TeX spacing/formatting commands that can leak into text.
    cleaned = cleaned.replace(r"\!", "")
    cleaned = cleaned.replace(r"\displaystyle", "")
    cleaned = cleaned.strip()
    return cleaned or "Не удалось сформировать ответ. Попробуй переформулировать запрос."


def _detect_code_language(text: str) -> str:
    if re.search(r"\b(def |import |print\(|class )", text):
        return "python"
    if re.search(r"\b(function|const |let |var |console\.log)\b", text):
        return "javascript"
    return "text"


def _looks_like_code(text: str) -> bool:
    # Do not wrap educational markdown/math/table snippets as code.
    non_code_markers = [
        r"\\\(",
        r"\\\)",
        r"\\\[",
        r"\\\]",
        r"\\text\{",
        r"\^\{.+?\}_\{.+?\}",
        r"^\s*\|.+\|\s*$",  # markdown table row
        r"^\s*\|[-:\s|]+\|\s*$",  # markdown table separator
        r"^\s*[-*]\s+",  # bullet list
        r"^\s*#{1,6}\s+",  # markdown heading
    ]
    if any(re.search(pattern, text, flags=re.MULTILINE) for pattern in non_code_markers):
        return False

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return False

    strong_patterns = [
        r"^\s*(def|class)\s+\w+",
        r"^\s*(import|from)\s+\w+",
        r"^\s*(if|for|while|try|except|with)\b.*:\s*$",
        r"^\s*(const|let|var|function)\b",
        r"^\s*#include\s+<[^>]+>",
        r"^\s*public\s+class\b",
    ]
    weak_patterns = [
        r"[{}();]",
        r"=\s*[^=]",
        r"\breturn\b",
        r"\bprint\(",
        r"\bconsole\.log\(",
        r"\w+\.\w+\(",
    ]

    strong_hits = sum(
        1 for line in lines if any(re.search(pattern, line) for pattern in strong_patterns)
    )
    weak_hits = sum(
        1 for line in lines if any(re.search(pattern, line) for pattern in weak_patterns)
    )
    return strong_hits >= 1 and (strong_hits + weak_hits) >= 2


def _format_answer_for_markdown(answer: str) -> str:
    if "```" in answer:
        return answer
    if _looks_like_code(answer):
        lang = _detect_code_language(answer)
        return f"```{lang}\n{answer}\n```"
    return answer


def ask_openrouter(messages: list[dict], preferred_model: Optional[str] = None) -> tuple[str, Optional[str], bool]:
    if not OPENROUTER_API_KEY:
        return "Ошибка: не задан OPENROUTER_API_KEY в переменных окружения.", None, False

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        last_error = "unknown error"
        last_status = 500
        candidate_models = [preferred_model] if preferred_model else []
        candidate_models.extend(model for model in _get_model_candidates() if model not in candidate_models)

        for model in candidate_models:
            payload = {
                "model": model,
                "messages": messages,
            }

            response = requests.post(OPENROUTER_URL, headers=headers, json=payload, timeout=60)
            if response.status_code < 400:
                data = response.json()
                raw_answer = data["choices"][0]["message"]["content"].strip()
                return _sanitize_answer(raw_answer), model, True

            last_status = response.status_code
            last_error = _extract_error_message(response)
            logger.warning("Model '%s' failed: %s %s", model, last_status, last_error)

            # If not rate-limit/temporary/provider issue, don't continue blindly.
            if response.status_code not in (429, 500, 502, 503, 504):
                break

        if last_status == 429:
            return (
                f"Ошибка OpenRouter (429): {last_error}\n"
                "Лимит free-провайдера исчерпан. Подожди 1-5 минут или смени модель в OPENROUTER_MODEL."
            ), None, False

        return (
            f"Ошибка OpenRouter ({last_status}): {last_error}\n"
            "Проверь OPENROUTER_MODEL/OPENROUTER_FALLBACK_MODELS в .env."
        ), None, False
    except requests.RequestException as exc:
        logger.exception("Ошибка запроса к OpenRouter")
        return f"Ошибка запроса к OpenRouter: {exc}", None, False
    except (KeyError, IndexError, TypeError):
        logger.exception("Некорректный формат ответа OpenRouter")
        return "Ошибка: OpenRouter вернул неожиданный формат ответа.", None, False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Привет! Я AI-бот на OpenRouter.\n"
        "Отправь сообщение, и я отвечу.\n\n"
        "Используй меню ниже или команды: /menu /help /model",
        reply_markup=_build_main_menu(),
    )


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Меню готово. Выбери кнопку или просто напиши вопрос.",
        reply_markup=_build_main_menu(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Что я умею:\n"
        "- Отвечаю на твои вопросы через OpenRouter\n"
        "- Автоматически пробую fallback-модели при ошибках\n\n"
        "Команды:\n"
        "/start - приветствие\n"
        "/menu - показать кнопки\n"
        "/clear - очистить контекст диалога\n"
        "/history - последние сообщения\n"
        "/export - выгрузить всю историю JSON\n"
        "/model - текущая модель\n"
        "/help - помощь"
    )


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    selected_model = context.user_data.get("selected_model", OPENROUTER_MODEL)
    models = _get_model_candidates()
    await update.message.reply_text(
        f"Текущая модель: {selected_model}\n\n"
        "Доступные модели:\n"
        + "\n".join(
            f"{idx + 1}. {_short_model_name(model)}  ->  {model}"
            for idx, model in enumerate(models)
        )
    )


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    context.user_data["history"] = []
    context.user_data["last_answer"] = ""
    context.user_data["last_mode"] = MODE_SMART
    _clear_history(update.effective_user.id)
    await update.message.reply_text(
        "Контекст очищен. Начинаем диалог с чистого листа ✨",
        reply_markup=_build_main_menu(),
    )


async def open_models_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Выбери модель кнопкой ниже:",
        reply_markup=_build_models_menu(),
    )


async def open_modes_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    current_mode = context.user_data.get("mode", MODE_SMART)
    await update.message.reply_text(
        f"Текущий режим: {current_mode}\nВыбери новый режим:",
        reply_markup=_build_modes_menu(),
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    rows = _load_recent_messages(update.effective_user.id, limit=12)
    if not rows:
        await update.message.reply_text("История пустая. Отправь любой запрос, и я сохраню диалог.")
        return
    lines = []
    for row in reversed(rows):
        role = "Ты" if row["role"] == "user" else "Бот"
        content = row["content"].replace("\n", " ").strip()
        short = (content[:120] + "...") if len(content) > 120 else content
        lines.append(f"- {role}: {short}")
    await update.message.reply_text("Последние сообщения:\n" + "\n".join(lines))


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    payload = _export_history_json(update.effective_user.id)
    if payload == b"[]":
        await update.message.reply_text("Пока нечего экспортировать: история пустая.")
        return
    bio = io.BytesIO(payload)
    bio.name = f"history_{update.effective_user.id}.json"
    bio.seek(0)
    await update.message.reply_document(document=bio, caption="Экспорт истории в JSON")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return

    user_text = (update.message.text or "").strip()
    if not user_text:
        await update.message.reply_text("Отправь, пожалуйста, текстовое сообщение.")
        return

    if user_text == BTN_NEW:
        await update.message.reply_text("Отлично! Напиши, с чем помочь.")
        return
    if user_text == BTN_MODEL:
        await model_command(update, context)
        return
    if user_text == BTN_MODEL_PICKER:
        await open_models_menu(update, context)
        return
    if user_text == BTN_MODE_PICKER:
        await open_modes_menu(update, context)
        return
    if user_text == BTN_HELP:
        await help_command(update, context)
        return
    if user_text == BTN_EXPLAIN:
        last_answer = context.user_data.get("last_answer", "").strip()
        if not last_answer:
            await update.message.reply_text("Пока нечего объяснять. Сначала получи ответ с кодом.")
            return
        user_text = (
            "Объясни этот код максимально просто для новичка. "
            "Разбей на шаги и добавь короткий пример:\n\n"
            f"{last_answer}"
        )
    if user_text == BTN_BACK:
        await menu(update, context)
        return
    if user_text.startswith("✅ "):
        match = re.match(r"^✅\s*(\d+)\.", user_text)
        candidates = _get_model_candidates()
        if match:
            idx = int(match.group(1)) - 1
            chosen_model = candidates[idx] if 0 <= idx < len(candidates) else None
        else:
            chosen_model = None

        if chosen_model:
            context.user_data["selected_model"] = chosen_model
            await update.message.reply_text(
                f"Готово! Выбрана модель:\n`{chosen_model}`",
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=_build_main_menu(),
            )
        else:
            await update.message.reply_text("Эта модель недоступна в текущем списке.")
        return
    if user_text in MODE_CONFIG:
        context.user_data["mode"] = user_text
        await update.message.reply_text(
            f"Готово! Режим переключен на: {user_text}",
            reply_markup=_build_main_menu(),
        )
        return

    await update.message.chat.send_action(action="typing")
    thinking_msg = await update.message.reply_text("🤔 Думаю...")
    user_id = update.effective_user.id
    history = _load_history(user_id, limit=12)
    selected_model = context.user_data.get("selected_model", OPENROUTER_MODEL)
    current_mode = context.user_data.get("mode", MODE_SMART)
    mode_cfg = MODE_CONFIG.get(current_mode, MODE_CONFIG[MODE_SMART])
    preferred_model = mode_cfg["preferred_model"]
    request_messages = [
        {
            "role": "system",
            "content": (
                "Ты полезный и краткий ассистент. Отвечай красиво и структурно в markdown. "
                "Не выводи служебные теги и команды вроде <think>, <analysis>, <final>. "
                "По умолчанию не используй LaTeX и математические блоки вида \\[...\\], "
                "пиши в обычном текстовом формате. "
                + mode_cfg["system_prompt"]
            ),
        },
        *history,
        {"role": "user", "content": user_text},
    ]
    forced_model = selected_model if selected_model in _get_model_candidates() else preferred_model
    answer, model_used, success = await asyncio.to_thread(ask_openrouter, request_messages, forced_model)

    try:
        await thinking_msg.delete()
    except Exception:
        logger.debug("Не удалось удалить сообщение 'Думаю...'", exc_info=True)

    if success:
        _save_message(user_id, "user", user_text, current_mode, model_used)
        _save_message(user_id, "assistant", answer, current_mode, model_used)
        context.user_data["last_answer"] = answer
        context.user_data["last_mode"] = current_mode
        await _send_markdown_response(update, answer, model_used=model_used)
        return

    await _send_long_message(update, answer)


def main() -> None:
    if not TG_BOT_TOKEN:
        raise ValueError("Не найден TG_BOT_TOKEN в переменных окружения.")

    app = ApplicationBuilder().token(TG_BOT_TOKEN).build()
    _init_db()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("model", model_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CommandHandler("export", export_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
