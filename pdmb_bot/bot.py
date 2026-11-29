# -*- coding: utf-8 -*-

import asyncio
import html
import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
import urllib3
from aiogram import Bot, Dispatcher, F, types
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputPollOption
from aiogram.utils.keyboard import InlineKeyboardBuilder
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from training_data import build_training_questions
from poll_summary import build_game_day_reminder
from sport_filter import filter_sport_quizzes
from team_members import apply_private_ids, remember_team_user, resolve_team_members


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
with open(os.path.join(BASE_DIR, "team_roster.json"), encoding="utf-8") as roster_file:
    TEAM_ROSTER = json.load(roster_file)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID_RAW = os.getenv("CHAT_ID")
TRAINING_URL = os.getenv("TRAINING_URL")
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
SPORT_URL = "https://findquiz.ru/category/sport"
QUIZ_EVENTS_URL = os.getenv(
    "QUIZ_EVENTS_URL",
    "https://raw.githubusercontent.com/AmiryanVDS/quiz-bot/main/events.json",
)

if not BOT_TOKEN:
    raise ValueError("Не найдена переменная BOT_TOKEN")
if not CHAT_ID_RAW:
    raise ValueError("Не найдена переменная CHAT_ID")
if not TRAINING_URL or not TRAINING_URL.startswith("https://"):
    raise ValueError("TRAINING_URL должен быть публичным адресом https://")

try:
    CHAT_ID = int(CHAT_ID_RAW)
except ValueError as error:
    raise ValueError("CHAT_ID должен быть числом") from error

bot = Bot(token=BOT_TOKEN)
dispatcher = Dispatcher()
training_sessions: dict[int, dict] = {}
DEFAULT_STATE_DIR = (
    os.path.join(os.path.dirname(BASE_DIR), "state")
    if os.path.basename(BASE_DIR) == "current"
    else BASE_DIR
)
STATE_DIR = os.getenv("PDMB_STATE_DIR", DEFAULT_STATE_DIR)
os.makedirs(STATE_DIR, exist_ok=True)
PRIVATE_TEAM_IDS_FILE = os.path.join(STATE_DIR, "private_team_ids.json")
if os.path.exists(PRIVATE_TEAM_IDS_FILE):
    with open(PRIVATE_TEAM_IDS_FILE, encoding="utf-8") as ids_file:
        TEAM_ROSTER = apply_private_ids(TEAM_ROSTER, json.load(ids_file))
POLL_STATE_FILE = os.path.join(STATE_DIR, "weekly_poll_state.json")
EVENTS_CACHE_FILE = os.path.join(STATE_DIR, "quiz_events_cache.json")

WEEKDAY_MAP = {
    "ПН": "понедельник",
    "ВТ": "вторник",
    "СР": "среда",
    "ЧТ": "четверг",
    "ПТ": "пятница",
    "СБ": "суббота",
    "ВС": "воскресенье",
}

MONTH_MAP = {
    "янв": 1, "январь": 1, "января": 1,
    "фев": 2, "февраль": 2, "февраля": 2,
    "мар": 3, "март": 3, "марта": 3,
    "апр": 4, "апрель": 4, "апреля": 4,
    "май": 5, "мая": 5,
    "июн": 6, "июнь": 6, "июня": 6,
    "июл": 7, "июль": 7, "июля": 7,
    "авг": 8, "август": 8, "августа": 8,
    "сен": 9, "сент": 9, "сентябрь": 9, "сентября": 9,
    "окт": 10, "октябрь": 10, "октября": 10,
    "ноя": 11, "ноябрь": 11, "ноября": 11,
    "дек": 12, "декабрь": 12, "декабря": 12,
}


DATE_WEEKDAY_SHORT = {
    0: "ПН",
    1: "ВТ",
    2: "СР",
    3: "ЧТ",
    4: "ПТ",
    5: "СБ",
    6: "ВС",
}


def load_poll_state() -> dict:
    if not os.path.exists(POLL_STATE_FILE):
        return {"polls": {}, "last_schedule_date": None, "last_poll_date": None}
    try:
        with open(POLL_STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
            return data if isinstance(data, dict) else {"polls": {}, "last_schedule_date": None, "last_poll_date": None}
    except Exception:
        logging.exception("Не удалось прочитать weekly_poll_state.json")
        return {
            "polls": {},
            "last_schedule_date": None,
            "last_poll_date": None,
        }


def save_poll_state(state: dict) -> None:
    try:
        with open(POLL_STATE_FILE + ".tmp", "w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)
        os.replace(POLL_STATE_FILE + ".tmp", POLL_STATE_FILE)
    except Exception:
        logging.exception("Не удалось сохранить weekly_poll_state.json")
        raise


def save_events_cache(events: list[dict]) -> None:
    serializable = []
    for event in filter_sport_quizzes(events):
        item = dict(event)
        event_date = item.get("event_date")
        item["event_date"] = event_date.isoformat() if event_date else None
        serializable.append(item)

    try:
        with open(EVENTS_CACHE_FILE, "w", encoding="utf-8") as file:
            json.dump(
                {
                    "saved_at": datetime.now(MOSCOW_TZ).isoformat(),
                    "events": serializable,
                },
                file,
                ensure_ascii=False,
                indent=2,
            )
    except Exception:
        logging.exception("Не удалось сохранить кэш расписания")


def load_events_cache() -> list[dict]:
    if not os.path.exists(EVENTS_CACHE_FILE):
        return []

    try:
        with open(EVENTS_CACHE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        result = []
        for event in data.get("events", []):
            item = dict(event)
            raw_date = item.get("event_date")
            item["event_date"] = date.fromisoformat(raw_date) if raw_date else None
            result.append(item)
        return filter_sport_quizzes(result)
    except Exception:
        logging.exception("Не удалось прочитать кэш расписания")
        return []


def display_user_name(user: types.User) -> str:
    name = user.full_name.strip() if user.full_name else ""
    if user.username:
        return f"{name} (@{user.username})" if name else f"@{user.username}"
    return name or f"ID {user.id}"


def poll_period(reference: date | None = None) -> tuple[date, date]:
    reference = reference or datetime.now(MOSCOW_TZ).date()
    week_start = reference - timedelta(days=reference.weekday())
    week_end = week_start + timedelta(days=7)
    return week_start, week_end


async def training_deep_link() -> str:
    me = await bot.get_me()
    return f"https://t.me/{me.username}?start=training"


async def training_keyboard(private: bool = False) -> InlineKeyboardMarkup:
    keyboard = InlineKeyboardBuilder()
    if private:
        keyboard.add(
            InlineKeyboardButton(
                text="🧠 Тренировка в Telegram",
                callback_data="training:start",
            )
        )
    else:
        keyboard.add(
            InlineKeyboardButton(
                text="🧠 Тренировка в Telegram",
                url=await training_deep_link(),
            )
        )

    keyboard.add(
        InlineKeyboardButton(
            text="⚽ Открыть командный тренажёр",
            url=TRAINING_URL,
        )
    )
    return keyboard.as_markup()


def question_keyboard(question: dict) -> InlineKeyboardMarkup:
    keyboard = InlineKeyboardBuilder()
    for index, option in enumerate(question["options"]):
        keyboard.add(
            InlineKeyboardButton(
                text=f"{index + 1}. {option}",
                callback_data=f"training:answer:{index}",
            )
        )
    keyboard.adjust(1)
    return keyboard.as_markup()


def question_text(number: int, total: int, question: dict) -> str:
    return f"🧠 <b>Вопрос {number}/{total}</b>\n\n{html.escape(question['question'])}"


async def send_training_question(chat_id: int, user_id: int) -> None:
    session = training_sessions[user_id]
    question = session["questions"][session["index"]]
    await bot.send_message(
        chat_id=chat_id,
        text=question_text(session["index"] + 1, len(session["questions"]), question),
        parse_mode="HTML",
        reply_markup=question_keyboard(question),
    )


async def start_training(chat_id: int, user_id: int) -> None:
    training_sessions[user_id] = {
        "index": 0,
        "score": 0,
        "questions": build_training_questions(),
    }
    await bot.send_message(
        chat_id=chat_id,
        text=(
            "🧠 <b>Смешанная тренировка «Симпл Квиз»</b>\n"
            "Вопросы случайно собраны из всех разделов тренажёра. "
            "Выберите правильный ответ — в конце бот покажет результат."
        ),
        parse_mode="HTML",
    )
    await send_training_question(chat_id, user_id)


def request_headers() -> dict:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    }


def month_number(month_text: str) -> int | None:
    normalized = month_text.strip().lower().replace(".", "")
    if normalized in MONTH_MAP:
        return MONTH_MAP[normalized]
    for alias, number in MONTH_MAP.items():
        if len(alias) >= 3 and normalized.startswith(alias):
            return number
    return None


def resolve_event_date(
    day_text: str,
    month_text: str,
    reference: date | None = None,
) -> date | None:
    if not day_text.isdigit():
        return None

    month = month_number(month_text)
    if month is None:
        return None

    reference = reference or datetime.now(MOSCOW_TZ).date()
    day = int(day_text)

    try:
        candidate = date(reference.year, month, day)
    except ValueError:
        return None

    if candidate < reference - timedelta(days=180):
        candidate = date(reference.year + 1, month, day)
    elif candidate > reference + timedelta(days=180):
        candidate = date(reference.year - 1, month, day)

    return candidate


def _fetch_quiz_events_once() -> list[dict]:
    response = requests.get(
        SPORT_URL,
        headers=request_headers(),
        timeout=20,
        verify=False,
    )
    response.raise_for_status()
    response.encoding = "utf-8"

    soup = BeautifulSoup(response.text, "html.parser")
    quiz_items = soup.find_all("li", class_="top")
    events: list[dict] = []

    for item in quiz_items:
        title_h2 = item.find("h2", class_="title")
        if not title_h2:
            continue

        name = title_h2.get_text(strip=True)
        org_span = item.find("span", class_="org")
        org = org_span.get_text(strip=True) if org_span else "Не указан"

        day, weekday, month = "?", "", "???"
        event_date = None
        start_dt = None
        start_meta = item.find("meta", attrs={"itemprop": "startDate"})
        if start_meta and start_meta.get("content"):
            try:
                start_dt = datetime.fromisoformat(
                    start_meta["content"].replace("Z", "+00:00")
                )
                event_date = start_dt.date()
            except ValueError:
                logging.warning(
                    "Не удалось разобрать startDate для %s: %s",
                    name,
                    start_meta.get("content"),
                )

        date_box = item.find("div", class_="date-small-box")
        if date_box:
            day_span = date_box.find("span", class_="date-small-date")
            if day_span:
                raw_day = day_span.get_text(strip=True)
                digits = "".join(char for char in raw_day if char.isdigit())
                day = digits or "?"
                letters = "".join(char for char in raw_day if char.isalpha()).upper()
                weekday = WEEKDAY_MAP.get(letters, letters.lower())

            month_span = date_box.find("span", class_="date-small-month1")
            if month_span:
                month = month_span.get_text(strip=True).lower()

        desc_list = item.find_all("p", class_="desc")
        time_text = start_dt.strftime("%H:%M") if start_dt else "20:00"
        for paragraph in desc_list:
            if "Начало игры" not in paragraph.get_text(" ", strip=True):
                continue
            time_span = paragraph.find("span", class_="info-text")
            if time_span:
                parsed_time = time_span.get_text(strip=True).split()[0]
                if ":" in parsed_time:
                    time_text = parsed_time
            break

        location_link = item.find("a", class_="location-href")
        location = (
            location_link.get_text(strip=True)
            if location_link
            else "Место не указано"
        )

        price_text = "Цена не указана"
        for paragraph in desc_list:
            paragraph_text = paragraph.get_text(" ", strip=True)
            if "Цена" not in paragraph_text and "руб" not in paragraph_text:
                continue
            price_span = paragraph.find("span", class_="info-text")
            if price_span:
                price_text = price_span.get_text(strip=True)
            break

        formatted_date = (
            f"{day} {month}, {weekday}, {time_text}"
            if weekday
            else f"{day} {month}, {time_text}"
        )

        events.append(
            {
                "name": name,
                "org": org,
                "day": day,
                "month": month,
                "weekday": weekday,
                "time": time_text,
                "formatted_date": formatted_date,
                "event_date": event_date or resolve_event_date(day, month),
                "location": location,
                "price": price_text,
            }
        )

    if not events:
        raise RuntimeError("FindQuiz вернул пустое расписание")
    return filter_sport_quizzes(events)



def _events_from_api_payload(payload: dict) -> list[dict]:
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "Источник расписания вернул ошибку")

    events = []
    for raw in payload.get("events", []):
        raw_date = raw.get("event_date")
        event_date = date.fromisoformat(raw_date) if raw_date else None

        weekday_short = (raw.get("weekday") or "").upper()
        weekday = WEEKDAY_MAP.get(weekday_short, weekday_short.lower())

        day = raw.get("day") or (
            event_date.strftime("%d") if event_date else "?"
        )
        month = raw.get("month") or "???"
        time_text = raw.get("time") or "20:00"

        formatted_date = (
            f"{day} {month}, {weekday}, {time_text}"
            if weekday
            else f"{day} {month}, {time_text}"
        )

        events.append(
            {
                "name": raw.get("name") or "Без названия",
                "org": raw.get("org") or "Не указан",
                "day": day,
                "month": month,
                "weekday": weekday,
                "time": time_text,
                "formatted_date": formatted_date,
                "event_date": event_date,
                "location": raw.get("location") or "Место не указано",
                "price": raw.get("price") or "Цена не указана",
                "event_url": raw.get("event_url"),
                "source_channel": raw.get("source_channel"),
            }
        )

    if not events:
        raise RuntimeError("Источник расписания вернул пустой список")
    return filter_sport_quizzes(events)


def _fetch_quiz_events_from_api() -> list[dict]:
    response = requests.get(
        QUIZ_EVENTS_URL,
        headers={"User-Agent": "PDMB-Quiz-Bot/1.0"},
        timeout=45,
    )
    response.raise_for_status()
    return _events_from_api_payload(response.json())


def fetch_quiz_events() -> list[dict]:
    """
    Основной источник — Render API старого quiz-bot, который уже имеет
    рабочий доступ к FindQuiz. Прямой FindQuiz оставлен как резерв.
    Последний успешный результат кэшируется локально на VDS.
    """
    last_error: Exception | None = None

    for attempt in range(1, 4):
        try:
            events = _fetch_quiz_events_from_api()
            save_events_cache(events)
            logging.info(
                "Расписание получено через quiz-bot API: %s событий",
                len(events),
            )
            return events
        except Exception as error:
            last_error = error
            logging.warning(
                "Не удалось получить расписание через API, попытка %s/3: %s",
                attempt,
                error,
            )
            if attempt < 3:
                time.sleep(3 * attempt)

    # Резерв: прямой запрос с VDS. Сейчас FindQuiz может блокировать/таймаутить
    # этот IP, но оставляем путь на случай восстановления доступности.
    try:
        events = _fetch_quiz_events_once()
        save_events_cache(events)
        logging.info("Расписание получено напрямую с FindQuiz")
        return events
    except Exception as error:
        last_error = error
        logging.warning("Прямой FindQuiz тоже недоступен: %s", error)

    cached = load_events_cache()
    if cached:
        logging.warning(
            "Использую последнее сохранённое расписание: %s событий",
            len(cached),
        )
        return cached

    assert last_error is not None
    raise last_error


def format_quiz_schedule(events: list[dict]) -> str:
    if not events:
        return "❌ Спортивных квизов в расписании не найдено."

    result = "🗓 <b>Расписание спортивных квизов</b>\n\n"
    for index, event in enumerate(events[:10], start=1):
        result += f"<b>{index}. {html.escape(event['name'])}</b>\n"
        result += f"🏢 Организатор: {html.escape(event['org'])}\n"
        result += f"📅 {html.escape(event['formatted_date'])}\n"
        result += f"📍 {html.escape(event['location'])}\n"
        result += f"💰 {html.escape(event['price'])}\n"
        event_url = event.get("event_url")
        if isinstance(event_url, str) and event_url.startswith("https://"):
            result += f'🔗 <a href="{html.escape(event_url, quote=True)}">Анонс и запись</a>\n'
        result += "\n"

    return result + "⚽ Готов к спортивной баталии?"


def parse_quiz_schedule() -> str:
    try:
        return format_quiz_schedule(fetch_quiz_events())
    except requests.RequestException as error:
        logging.exception("Ошибка запроса к findquiz.ru")
        return f"❌ Ошибка при подключении к сайту: {html.escape(str(error))}"
    except Exception as error:
        logging.exception("Ошибка при парсинге расписания")
        return f"❌ Ошибка при парсинге: {html.escape(str(error))}"


def weekly_events(events: list[dict], reference: date | None = None) -> list[dict]:
    """Квизы с понедельника текущей недели до следующего понедельника включительно."""
    reference = reference or datetime.now(MOSCOW_TZ).date()
    week_start = reference - timedelta(days=reference.weekday())
    week_end = week_start + timedelta(days=7)

    result = [
        event
        for event in events
        if event.get("event_date") is not None
        and week_start <= event["event_date"] <= week_end
    ]

    return sorted(
        result,
        key=lambda event: (
            event["event_date"],
            event.get("time", "23:59"),
            event["name"],
        ),
    )


def poll_option_text(event: dict) -> str:
    weekday = DATE_WEEKDAY_SHORT[event["event_date"].weekday()]
    option = (
        f"{event['event_date'].strftime('%d.%m')} ({weekday}) "
        f"{event['time']} — {event['name']}"
    )
    if len(option) > 100:
        return option[:97].rstrip() + "..."
    return option


def unpolled_weekly_events(
    events: list[dict], state: dict, chat_id: int, reference: date | None = None,
) -> list[dict]:
    already_polled = {
        (item.get("event_date"), item.get("time"), item.get("name"))
        for poll in state.get("polls", {}).values()
        if poll.get("chat_id") == chat_id
        and poll.get("scope", "weekly") == "weekly"
        for item in poll.get("events", {}).values()
        if isinstance(item, dict)
    }
    return [
        event for event in weekly_events(events, reference=reference)
        if (event["event_date"].isoformat(), event["time"], event["name"])
        not in already_polled
    ]


async def send_weekly_poll(
    events: list[dict],
    chat_id: int = CHAT_ID,
    reference: date | None = None,
) -> bool:
    selected_events = unpolled_weekly_events(
        events, load_poll_state(), chat_id, reference=reference,
    )
    if not selected_events:
        logging.info("На период до следующего понедельника нет новых событий для опроса")
        return False

    week_start, week_end = poll_period(reference)

    # Telegram допускает максимум 12 вариантов.
    # Оставляем одно место для «не иду», а свой вариант участники
    # теперь могут добавлять нативно прямо в опрос.
    chunks = [
        selected_events[index:index + 11]
        for index in range(0, len(selected_events), 11)
    ]
    total_parts = len(chunks)
    for part_number, chunk in enumerate(chunks, start=1):
        option_texts = [poll_option_text(event) for event in chunk]
        option_texts.append(
            "❌ Не иду никуда"
            if total_parts == 1
            else "❌ Ничего из этой части"
        )

        question = "⚽ Кто куда идёт до следующего понедельника включительно?"
        if total_parts > 1:
            question += f" Часть {part_number}/{total_parts}"

        sent_poll = await bot.send_poll(
            chat_id=chat_id,
            question=question,
            options=[InputPollOption(text=text) for text in option_texts],
            is_anonymous=False,
            allows_multiple_answers=True,
            allow_adding_options=True,
        )

        if sent_poll.poll is None:
            raise RuntimeError("Telegram вернул сообщение без poll")

        state = load_poll_state()
        state.setdefault("polls", {})[sent_poll.poll.id] = {
            "chat_id": chat_id,
            "message_id": sent_poll.message_id,
            "scope": "weekly",
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "part_number": part_number,
            "total_parts": total_parts,
            "options": option_texts,
            "events": {
                str(index): {
                    "event_date": event["event_date"].isoformat(),
                    "name": event["name"],
                    "time": event["time"],
                }
                for index, event in enumerate(chunk)
            },
            "answers": {},
        }
        save_poll_state(state)

    logging.info(
        "Опрос по посещению отправлен в чат %s: %s событий",
        chat_id,
        len(selected_events),
    )
    return True


def all_schedule_events(
    events: list[dict],
    now: datetime | None = None,
) -> list[dict]:
    """Все ещё не начавшиеся квизы из текущего расписания, без недельного лимита."""
    now = now or datetime.now(MOSCOW_TZ)
    result = []

    for event in events:
        event_date = event.get("event_date")
        if event_date is None or event_date < now.date():
            continue

        if event_date == now.date():
            raw_time = event.get("time") or ""
            try:
                hour, minute = (int(part) for part in raw_time.split(":", 1))
                if (hour, minute) <= (now.hour, now.minute):
                    continue
            except (TypeError, ValueError):
                pass

        result.append(event)

    return sorted(
        result,
        key=lambda event: (
            event["event_date"],
            event.get("time", "23:59"),
            event["name"],
        ),
    )


async def send_all_schedule_poll(
    events: list[dict],
    chat_id: int = CHAT_ID,
) -> bool:
    """Ручной опрос по всем актуальным квизам в расписании."""
    selected_events = all_schedule_events(events)
    if not selected_events:
        logging.info("В актуальном расписании нет будущих квизов для общего опроса")
        return False

    period_start = min(event["event_date"] for event in selected_events)
    period_end = max(event["event_date"] for event in selected_events)

    # Telegram допускает максимум 12 вариантов.
    # Оставляем одно место для варианта отказа.
    chunks = [
        selected_events[index:index + 11]
        for index in range(0, len(selected_events), 11)
    ]
    total_parts = len(chunks)

    for part_number, chunk in enumerate(chunks, start=1):
        option_texts = [poll_option_text(event) for event in chunk]
        option_texts.append(
            "❌ Не иду никуда"
            if total_parts == 1
            else "❌ Ничего из этой части"
        )

        question = "⚽ Кто куда идёт? Все квизы из расписания"
        if total_parts > 1:
            question += f" — часть {part_number}/{total_parts}"

        sent_poll = await bot.send_poll(
            chat_id=chat_id,
            question=question,
            options=[InputPollOption(text=text) for text in option_texts],
            is_anonymous=False,
            allows_multiple_answers=True,
            allow_adding_options=True,
        )

        if sent_poll.poll is None:
            raise RuntimeError("Telegram вернул сообщение без poll")

        state = load_poll_state()
        state.setdefault("polls", {})[sent_poll.poll.id] = {
            "chat_id": chat_id,
            "message_id": sent_poll.message_id,
            "scope": "all_schedule",
            # Эти поля оставляем для совместимости со старыми функциями.
            "week_start": period_start.isoformat(),
            "week_end": period_end.isoformat(),
            "part_number": part_number,
            "total_parts": total_parts,
            "options": option_texts,
            "events": {
                str(index): {
                    "event_date": event["event_date"].isoformat(),
                    "name": event["name"],
                    "time": event["time"],
                }
                for index, event in enumerate(chunk)
            },
            "answers": {},
        }
        save_poll_state(state)

    logging.info(
        "Ручной опрос по всему расписанию отправлен в чат %s: %s событий",
        chat_id,
        len(selected_events),
    )
    return True


async def send_game_day_reminder(
    chat_id: int = CHAT_ID,
    now: datetime | None = None,
) -> bool:
    now = now or datetime.now(MOSCOW_TZ)
    # В день игры напоминаем об уже опубликованном недельном опросе.
    if not (10 <= now.hour < 17):
        return False

    today = now.date().isoformat()
    reminder_key = f"{chat_id}:{today}"
    state = load_poll_state()
    if reminder_key in state.get("sent_game_reminders", {}):
        return False
    reminder = build_game_day_reminder(
        state,
        chat_id,
        now.date(),
        current_time=(now.hour, now.minute),
    )
    if reminder is None:
        return False

    try:
        reply = (
            types.ReplyParameters(
                message_id=reminder["poll_message_id"],
                allow_sending_without_reply=True,
            )
            if reminder["poll_message_id"] else None
        )
        message = await bot.send_message(
            chat_id=chat_id,
            text=reminder["text"],
            parse_mode="HTML",
            reply_parameters=reply,
        )
        state = load_poll_state()
        state.setdefault("sent_game_reminders", {})[reminder_key] = {
            "event_date": today,
            "message_id": message.message_id,
            "sent_at": now.isoformat(),
        }
        save_poll_state(state)
        logging.info("Утреннее напоминание о квизах отправлено в чат %s", chat_id)
        return True
    except Exception:
        logging.exception("Не удалось отправить напоминание о сегодняшнем квизе")
        return False


async def send_quiz_schedule(
    chat_id: int = CHAT_ID,
    private: bool = False,
    events: list[dict] | None = None,
) -> list[dict]:
    if events is None:
        try:
            events = await asyncio.to_thread(fetch_quiz_events)
            message = format_quiz_schedule(events)
        except requests.RequestException as error:
            logging.exception("Ошибка запроса к findquiz.ru")
            events = []
            message = f"❌ Ошибка при подключении к сайту: {html.escape(str(error))}"
        except Exception as error:
            logging.exception("Ошибка при парсинге расписания")
            events = []
            message = f"❌ Ошибка при парсинге: {html.escape(str(error))}"
    else:
        message = format_quiz_schedule(events)

    await bot.send_message(
        chat_id=chat_id,
        text=message,
        parse_mode="HTML",
        reply_markup=await training_keyboard(private=private),
    )
    logging.info("Расписание отправлено в чат %s", chat_id)
    return events


async def send_weekly_package() -> None:
    today = datetime.now(MOSCOW_TZ).date().isoformat()
    events = await asyncio.to_thread(fetch_quiz_events)

    # Сначала расписание, затем опрос. Состояния раздельные:
    # если Telegram принял расписание, но опрос временно упал,
    # повторная попытка не продублирует расписание.
    state = load_poll_state()
    if state.get("last_schedule_date") != today:
        await send_quiz_schedule(
            chat_id=CHAT_ID,
            private=False,
            events=events,
        )
        state = load_poll_state()
        state["last_schedule_date"] = today
        save_poll_state(state)

    state = load_poll_state()
    if state.get("last_poll_date") == today:
        return

    try:
        await send_weekly_poll(events, chat_id=CHAT_ID)
    except Exception as error:
        logging.exception("Автоматический опрос создать не удалось")
        await bot.send_message(
            chat_id=CHAT_ID,
            text=(
                "⚠️ Расписание опубликовано, но недельный опрос создать не удалось. "
                f"Ошибка: {html.escape(str(error))}"
            ),
            parse_mode="HTML",
        )
        raise

    state = load_poll_state()
    state["last_poll_date"] = today
    save_poll_state(state)


@dispatcher.message(CommandStart())
async def handle_start(message: types.Message) -> None:
    if message.chat.type != ChatType.PRIVATE:
        return

    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip().lower() if len(parts) > 1 else ""

    if payload == "training":
        await start_training(message.chat.id, message.from_user.id)
        return

    await message.answer(
        "Бот показывает расписание спортивных квизов и открывает командный "
        "тренажёр.\n\n"
        "/training — открыть тренажёр\n"
        "/schedule — получить расписание\n"
        "/allpoll — опрос по всем квизам из расписания",
        reply_markup=await training_keyboard(private=True),
    )


@dispatcher.message(Command("help"))
async def handle_help(message: types.Message) -> None:
    if message.chat.type != ChatType.PRIVATE:
        return

    await message.answer(
        "Бот показывает расписание спортивных квизов и открывает командный "
        "тренажёр.\n\n"
        "/training — открыть тренажёр\n"
        "/schedule — получить расписание\n"
        "/allpoll — опрос по всем квизам из расписания",
        reply_markup=await training_keyboard(private=True),
    )


@dispatcher.message(Command("training", "trainer"))
async def handle_training(message: types.Message) -> None:
    if message.chat.type != ChatType.PRIVATE:
        try:
            await bot.send_message(
                chat_id=message.from_user.id,
                text=(
                    "Командный тренажёр «Симпл Квиз». Выберите формат:\n\n"
                    "🧠 тренировка прямо в Telegram с подсчётом результата;\n"
                    "⚽ HTML-версия с карточками по всем разделам."
                ),
                reply_markup=await training_keyboard(private=True),
            )
        except TelegramForbiddenError:
            logging.info(
                "Не удалось написать пользователю %s в личку: он ещё не запускал бота",
                message.from_user.id,
            )
        return

    await message.answer(
        "Командный тренажёр «Симпл Квиз». Выберите формат:\n\n"
        "🧠 тренировка прямо в Telegram с подсчётом результата;\n"
        "⚽ HTML-версия с карточками по всем разделам.",
        reply_markup=await training_keyboard(private=True),
    )


@dispatcher.callback_query(F.data == "training:start")
async def handle_training_start(callback: CallbackQuery) -> None:
    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer(
            "Тренировка запускается только в личном чате с ботом. "
            "Нажмите новую кнопку в расписании.",
            show_alert=True,
        )
        return

    user_id = callback.from_user.id
    await callback.answer("Тренировка началась")
    await start_training(callback.message.chat.id, user_id)


@dispatcher.callback_query(F.data.startswith("training:answer:"))
async def handle_training_answer(callback: CallbackQuery) -> None:
    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer(
            "Ответы принимаются только в личном чате с ботом.",
            show_alert=True,
        )
        return

    user_id = callback.from_user.id
    session = training_sessions.get(user_id)
    if not session:
        await callback.answer(
            "Запустите новую тренировку командой /training",
            show_alert=True,
        )
        return

    selected = int(callback.data.rsplit(":", 1)[1])
    question = session["questions"][session["index"]]
    correct = selected == question["correct"]
    if correct:
        session["score"] += 1

    correct_answer = html.escape(question["options"][question["correct"]])
    result = (
        "✅ Правильно!"
        if correct
        else f"❌ Неверно. Правильный ответ: {correct_answer}"
    )
    source_note = (
        f"\n\n📚 Источник: {html.escape(question.get('source', 'не указан'))}"
        f"\nЛицензия: {html.escape(question.get('license', 'не указана'))}"
        f"\nПроверено: {html.escape(question.get('checked_at', 'не указано'))}"
    )
    await callback.answer("Правильно!" if correct else "Неверно")
    await callback.message.edit_text(
        f"{result}\n\n💡 {html.escape(question['explanation'])}{source_note}",
        parse_mode="HTML",
    )

    session["index"] += 1
    if session["index"] >= len(session["questions"]):
        score = session["score"]
        total = len(session["questions"])
        training_sessions.pop(user_id, None)
        await callback.message.answer(
            f"🏁 <b>Тренировка завершена</b>\n\n"
            f"Результат: <b>{score}/{total}</b>\n"
            f"HTML-версия доступна по кнопке ниже.",
            parse_mode="HTML",
            reply_markup=await training_keyboard(private=True),
        )
        return

    await send_training_question(callback.message.chat.id, user_id)


@dispatcher.poll()
async def handle_poll_update(poll: types.Poll) -> None:
    state = load_poll_state()
    saved_poll = state.get("polls", {}).get(poll.id)
    if not saved_poll:
        return

    saved_poll["options"] = [option.text for option in poll.options]
    save_poll_state(state)


@dispatcher.poll_answer()
async def handle_poll_answer(poll_answer: types.PollAnswer) -> None:
    state = load_poll_state()
    poll = state.get("polls", {}).get(poll_answer.poll_id)
    if not poll:
        return

    user = poll_answer.user
    if user is None:
        return

    poll.setdefault("answers", {})[str(user.id)] = {
        "name": display_user_name(user),
        "full_name": user.full_name,
        "username": user.username,
        "option_ids": list(poll_answer.option_ids),
        "updated_at": datetime.now(MOSCOW_TZ).isoformat(),
    }
    if poll.get("chat_id") == CHAT_ID:
        remember_team_user(
            state, CHAT_ID, user, TEAM_ROSTER,
            datetime.now(MOSCOW_TZ).isoformat(),
        )
    save_poll_state(state)


@dispatcher.message(Command("schedule"))
async def handle_schedule(message: types.Message) -> None:
    await send_quiz_schedule(
        message.chat.id,
        private=message.chat.type == ChatType.PRIVATE,
    )


@dispatcher.message(Command("allpoll", "poll"))
async def handle_allpoll(message: types.Message) -> None:
    try:
        events = await asyncio.to_thread(fetch_quiz_events)
        created = await send_all_schedule_poll(events, chat_id=message.chat.id)
        if created:
            try:
                await message.delete()
            except Exception:
                logging.exception(
                    "Общий опрос создан, но не удалось удалить команду /allpoll."
                )
        else:
            await message.answer("ℹ️ В актуальном расписании нет будущих квизов.")
    except Exception:
        logging.exception("Не удалось создать общий опрос по расписанию")
        await message.answer("❌ Не удалось создать общий опрос по расписанию.")


@dispatcher.message(Command("weekpoll"))
async def handle_weekpoll(message: types.Message) -> None:
    try:
        events = await asyncio.to_thread(fetch_quiz_events)
        created = await send_weekly_poll(events, chat_id=message.chat.id)
        if created:
            try:
                await message.delete()
            except Exception:
                logging.exception(
                    "Опрос создан, но не удалось удалить команду /weekpoll. "
                    "Проверьте право бота на удаление сообщений."
                )
        else:
            await message.answer(
                "ℹ️ До следующего понедельника включительно квизов не найдено."
            )
    except Exception:
        logging.exception("Не удалось создать недельный опрос")
        await message.answer("❌ Не удалось создать опрос по расписанию.")


@dispatcher.message(F.chat.id == CHAT_ID)
async def handle_team_message(message: types.Message) -> None:
    user = message.from_user
    if user is None:
        return
    state = load_poll_state()
    if remember_team_user(
        state, CHAT_ID, user, TEAM_ROSTER,
        datetime.now(MOSCOW_TZ).isoformat(),
    ):
        save_poll_state(state)


async def run_scheduled_tasks(now: datetime) -> None:
    # В понедельник сначала публикуем расписание и опрос.
    if now.weekday() == 0 and (now.hour, now.minute) >= (10, 0):
        state = load_poll_state()
        today = now.date().isoformat()
        if (
            state.get("last_schedule_date") != today
            or state.get("last_poll_date") != today
        ):
            try:
                await send_weekly_package()
            except Exception:
                logging.exception("Не удалось выполнить еженедельную рассылку")

    # Одно напоминание в день игры, включая понедельник.
    await send_game_day_reminder(now=now)


async def weekly_schedule_loop() -> None:
    while True:
        try:
            await run_scheduled_tasks(datetime.now(MOSCOW_TZ))
        except Exception:
            logging.exception("Ошибка проверки запланированных сообщений")
        await asyncio.sleep(30)


async def on_startup() -> None:
    state = load_poll_state()
    members = resolve_team_members(state, CHAT_ID, TEAM_ROSTER)
    known = state.setdefault("team_users", {}).setdefault(str(CHAT_ID), {})
    for member in members:
        if member.get("user_id"):
            known.setdefault(str(member["user_id"]), {}).update({"roster_name": member["name"]})
    save_poll_state(state)
    logging.info(
        "Состав команды: %s участников, Telegram ID известны для %s",
        len(members), sum(bool(member.get("user_id")) for member in members),
    )
    asyncio.create_task(weekly_schedule_loop())
    await bot.set_my_commands(
        [
            types.BotCommand(command="training", description="Открыть командный тренажёр"),
            types.BotCommand(command="schedule", description="Показать расписание квизов"),
            types.BotCommand(command="allpoll", description="Опрос по всем квизам из расписания"),
            types.BotCommand(command="weekpoll", description="Создать опрос до следующего понедельника"),
            types.BotCommand(command="help", description="Справка"),
        ]
    )
    logging.info("PDMB-бот запущен")


async def main() -> None:
    dispatcher.startup.register(on_startup)
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
