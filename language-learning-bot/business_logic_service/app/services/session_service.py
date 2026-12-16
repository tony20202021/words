"""
Study session business logic — no aiogram dependencies.
Sessions are stored in-memory (keyed by user_id + language_id).
Replace the _sessions store with Redis for multi-process deployments.
"""

import uuid
import random
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List
from common.study_day import same_study_day, settings_of as study_day_settings
from app.logger import setup_logger
from app.services.word_service import update_word_score, MAX_INTERVAL_DAYS
from app.services.settings_service import get_settings

logger = setup_logger(__name__)

# In-memory session store: session_id → session dict
_sessions: Dict[str, Dict[str, Any]] = {}
# Index for fast lookup: (user_id, language_id) → session_id
_session_index: Dict[tuple, str] = {}

# Сколько ПОДХОДЯЩИХ слов в партии. Раньше это было окно номеров: бэкенд брал
# сотню слов подряд по номеру и лишь потом выбрасывал непригодные, так что в
# партии могло оказаться одно слово или ни одного. Теперь бэкенд отбирает в
# самом запросе и отдаёт ровно столько подходящих, сколько попросили.
BATCH_SIZE = 100


def _session_key(user_id: str, language_id: str) -> tuple:
    return (user_id, language_id)


def _pick_show_mode(settings: Dict[str, Any]) -> str:
    """Randomly pick what to show before the answer, based on user settings."""
    options = ["translation", "foreign"]  # always included
    if settings.get("random_transcription", True):
        options.append("transcription")
    if settings.get("random_sound", True) and settings.get("show_sounds", True):
        options.append("sound")
    return random.choice(options)


def _pick_quiz_mode(settings: Dict[str, Any]) -> bool:
    """Return True if this word should use pick mode (multiple-choice)."""
    return bool(settings.get("random_pick_mode", False)) and random.random() < 0.5


async def start_session(
    user_id: str,
    language_id: str,
    api_client,
    settings: Optional[Dict[str, Any]] = None,
    session_mode: Optional[str] = None,
    register: bool = True,
    limit: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Load words from backend and create a new study session.
    Returns the session dict or None on failure.

    When ``register`` is False the session is built but NOT stored in the global
    session registry — used to produce a read-only snapshot (e.g. an offline
    bundle) without disturbing the user's active online session.
    """
    if settings is None:
        settings = await get_settings(user_id, language_id, api_client)

    if session_mode == "ignore_dates":
        settings = dict(settings)
        settings.update({"use_check_date": False, "skip_marked": False, "start_word": 1})

    limit = limit or BATCH_SIZE
    start_shift = settings.get("start_word", 1)
    words, next_start = await _load_words(
        api_client, user_id, language_id, settings, shift=start_shift, limit=limit)
    if not words:
        # Подходящих слов нет вовсе: всё пройдено и даты проверки впереди.
        # Прежде здесь требовалось ещё и «окно ушло за десятитысячный номер» —
        # условие от старого цикла, которого больше нет.
        return None

    progress = ((await api_client.get_user_progress(user_id, language_id)) or {}).get("result") or {}

    session_id = str(uuid.uuid4())
    session = {
        "session_id": session_id,
        "user_id": user_id,
        "language_id": language_id,
        "words": words,
        "current_index": 0,
        "batch_start": start_shift,
        # С какого номера брать следующую партию. Не «плюс сто»: номера идут с
        # пропусками (в английском словаре 1534 номера из 10 000 пустые).
        "next_start": next_start,
        "total_words_processed": 0,
        "correct_count": 0,
        "incorrect_count": 0,
        "result_history": [],
        "active_hints": [],
        "used_hints": [],
        "word_processed": False,
        "show_answer": False,
        "score_changed": False,
        # Копия, а не ссылка: снимок обязан быть неподвижным. По ссылке любой,
        # кто изменит словарь настроек, незаметно менял бы и снимок сессии —
        # и тогда «что изменилось» вычислить уже нельзя.
        "settings": dict(settings),
        "show_mode": _pick_show_mode(settings),
        "pick_mode_active": _pick_quiz_mode(settings),
        "quiz_options": None,
        "pick_answer_was_used": False,
        "pick_answer_result": None,
        "last_wrong_distractor_id": None,
        "language_name_ru": progress.get("language_name_ru", ""),
        "language_name_foreign": progress.get("language_name_foreign", ""),
        "words_studied": progress.get("words_studied", 0),
        "total_words": progress.get("total_words", 0),
        "words_for_today": progress.get("words_for_today", 0),
    }

    session["last_activity_at"] = datetime.utcnow().isoformat()
    if register:
        key = _session_key(user_id, language_id)
        # Индекс перезаписывался, а сам словарь прежней сессии оставался в
        # _sessions навсегда: end_session снимает только текущий id. Каждое
        # «начать заново» подвешивало батч слов (до BATCH_SIZE) и настройки до
        # перезапуска процесса.
        previous = _session_index.get(key)
        if previous and previous != session_id:
            _sessions.pop(previous, None)
            logger.info(f"Session replaced: {previous} -> {session_id} "
                        f"user={user_id} lang={language_id}")
        _sessions[session_id] = session
        _session_index[key] = session_id
        logger.info(f"Session started: {session_id} user={user_id} lang={language_id} words={len(words)}")
    else:
        logger.info(f"Session snapshot built (unregistered): user={user_id} lang={language_id} words={len(words)}")
    return session


# Настройки, от которых зависит СОСТАВ порции. Остальные влияют только на показ
# уже выбранных слов. Список ровно повторяет параметры _load_words:
# если добавится четвёртый — добавлять и сюда, иначе смена снова не подействует.
SELECTION_SETTINGS = frozenset({"start_word", "skip_marked", "use_check_date"})


def apply_settings_change(user_id: str, language_id: str,
                          settings: Dict[str, Any],
                          changed_key: Optional[str] = None) -> str:
    """Донести изменённые настройки до активной сессии.

    Сессия держит СНИМОК настроек, сделанный при старте, а клиент, возвращаясь
    на экран учёбы, сначала просит существующую сессию и только при неудаче
    создаёт новую. Без этого переключатель не действовал до конца порции:
    человек выключал «учитывать дату», получал слова подряд с первого, возвращал
    настройку обратно — и продолжал получать их подряд, потому что сессия жила
    со старым снимком.

    Настройки показа доносятся обновлением снимка: _advance перечитывает их на
    каждом слове. Настройки отбора так донести нельзя — список слов уже набран,
    поэтому сессия завершается, и следующий заход наберёт порцию заново.
    """
    session = get_session(user_id, language_id)
    if session is None:
        return "нет активной сессии"

    if changed_key is not None:
        # Роутер знает ключ из адреса — это надёжнее сравнения словарей.
        changed = {changed_key}
    else:
        old = session.get("settings") or {}
        changed = {k for k in set(old) | set(settings) if old.get(k) != settings.get(k)}
    if not changed:
        return "без изменений"

    if changed & SELECTION_SETTINGS:
        end_session(user_id, language_id)
        logger.info(f"Session dropped after settings change {sorted(changed & SELECTION_SETTINGS)} "
                    f"user={user_id} lang={language_id}")
        return "сессия завершена"

    session["settings"] = dict(settings)
    logger.info(f"Session settings refreshed {sorted(changed)} user={user_id} lang={language_id}")
    return "снимок обновлён"


def get_session(user_id: str, language_id: str) -> Optional[Dict[str, Any]]:
    """Return active session for user+language, or None."""
    session_id = _session_index.get(_session_key(user_id, language_id))
    return _sessions.get(session_id) if session_id else None


def get_session_by_id(session_id: str) -> Optional[Dict[str, Any]]:
    return _sessions.get(session_id)


def is_session_expired(session: Dict[str, Any]) -> bool:
    """Пора ли начинать сессию заново.

    Два случая:
      те же учебные сутки — сброс, если перерыв дошёл до reset_same_day_hours
      новые учебные сутки — сброс всегда

    Граница суток у человека своя: часовой пояс и час начала берутся из
    настроек (см. common/study_day.py). Прежде здесь была отдельная третья
    граница — «час после полуночи по UTC», по умолчанию 6, — и она не
    совпадала ни со сменой суток в статистике, ни с выдачей слов. Для Рима
    получалось так: сутки для статистики менялись в 02:00 по-местному, а
    вчерашнюю сессию можно было досидеть до 08:00. Объяснить это было нечем,
    и владелец попросил свести границы в одну.

    Примеры (пояс Europe/Rome, начало суток 4, перерыв 16 ч):
      занимались в 23:00, вернулись в 03:00  → та же сессия ✓
      занимались в 23:00, вернулись в 05:00  → новые сутки, сброс ✓
      занимались в 06:00, вернулись в 23:00  → 17 часов перерыва, сброс ✓
    """
    last_activity = session.get("last_activity_at")
    if not last_activity:
        return False
    settings = session.get("settings", {})
    same_day_hours = int(settings.get("reset_same_day_hours", 16))
    tz_name, day_start = study_day_settings(settings)
    last_dt = datetime.fromisoformat(last_activity)
    now = datetime.utcnow()
    if not same_study_day(last_dt, now, tz_name, day_start):
        return True
    return (now - last_dt).total_seconds() / 3600 >= same_day_hours


def touch_session(session: Dict[str, Any]) -> None:
    """Update last_activity_at to now."""
    session["last_activity_at"] = datetime.utcnow().isoformat()


def get_current_word(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return word dict at the current index, or None if exhausted."""
    words = session.get("words", [])
    idx = session.get("current_index", 0)
    if 0 <= idx < len(words):
        return words[idx]
    return None


async def rate_word(
    session: Dict[str, Any],
    rating: str,
    api_client,
) -> Dict[str, Any]:
    """
    Process a rating ('know' | 'dont_know' | 'skip') for the current word.
    Advances to the next word and returns updated session.
    """
    word = get_current_word(session)
    if word is None:
        return session

    user_id = session["user_id"]
    word_id = str(word.get("_id") or word.get("id") or word.get("word_id", ""))

    if not session.get("word_processed"):
        session["word_processed"] = True   # см. know_word: до записи, не после
        max_interval = int(session.get("settings", {}).get("max_check_interval", MAX_INTERVAL_DAYS))
        tz_name, day_start = study_day_settings(session.get("settings"))
        if rating == "know":
            await update_word_score(api_client, user_id, word_id, score=1, word=word, is_skipped=False, max_interval=max_interval,
                                    timezone=tz_name, day_start_hour=day_start)
            session["correct_count"] = session.get("correct_count", 0) + 1
        elif rating == "dont_know":
            await update_word_score(api_client, user_id, word_id, score=0, word=word, is_skipped=False, max_interval=max_interval,
                                    timezone=tz_name, day_start_hour=day_start)
            session["incorrect_count"] = session.get("incorrect_count", 0) + 1
        elif rating == "skip":
            await update_word_score(api_client, user_id, word_id, score=0, word=word, is_skipped=True, max_interval=max_interval,
                                    timezone=tz_name, day_start_hour=day_start)
        session["word_processed"] = True

    session.setdefault("result_history", []).append(rating)
    _advance(session)
    return session


async def load_next_batch(session: Dict[str, Any], api_client) -> bool:
    """
    Load the next batch of words when the current batch is exhausted.
    Continues from the number right after the last word given out.
    Returns True if new words were loaded.
    """
    settings = session.get("settings", {})
    shift = session.get("next_start") or (session["batch_start"] + BATCH_SIZE)
    processed = session.get("offline_processed_results", {})
    while True:
        words, next_start = await _load_words(
            api_client, session["user_id"], session["language_id"], settings, shift
        )
        if not words:
            return False
        # Офлайн-партия может быть больше серверной. Уже пройденные
        # «не знаю» всё ещё подходят под запрос слов, но в этом круге
        # повторно показываться не должны. Их оценки/история уже учтены.
        words = [w for w in words if str(w.get("_id") or w.get("id") or
                                       w.get("word_id", "")) not in processed]
        if words:
            break
        if next_start <= shift:
            return False
        shift = next_start

    session["words"] = words
    session["current_index"] = 0
    session["batch_start"] = shift
    session["next_start"] = next_start
    session["word_processed"] = False
    session["active_hints"] = []
    session["used_hints"] = []
    logger.info(f"Loaded next batch: {len(words)} words starting at {shift}")
    return True


def get_progress(session: Dict[str, Any]) -> Dict[str, Any]:
    """Return progress summary for the session."""
    words = session.get("words", [])
    idx = session.get("current_index", 0)
    total_processed = session.get("total_words_processed", 0)
    remaining = max(0, len(words) - idx)
    return {
        "session_id": session["session_id"],
        "current_index": idx,
        "batch_size": len(words),
        "remaining_in_batch": remaining,
        "total_words_processed": total_processed,
        "has_more": idx < len(words),
    }


async def know_word(session: Dict[str, Any], api_client) -> Dict[str, Any]:
    """
    Mark current word as known (score=1) and show result without advancing.
    Sets word_processed=True and score_changed=True so the card shows the new interval.
    Call rate_word("know") afterwards to advance — it will skip re-scoring.
    """
    word = get_current_word(session)
    if word is None or session.get("word_processed"):
        return session

    user_id = session["user_id"]
    word_id = str(word.get("_id") or word.get("id") or word.get("word_id", ""))

    uwd = (word or {}).get("user_word_data") or {}
    session["prev_score"] = uwd.get("score", -1)
    session["prev_interval"] = uwd.get("check_interval", 0)
    session["prev_next_check_date"] = uwd.get("next_check_date", "")

    # Занять слово ДО записи в базу. Запись — await, и пока она идёт, тот же
    # ответ может прийти ещё раз: телефон повторяет запрос, не дождавшись
    # ответа. 14.12.2026 ответ на 以 пришёл четырежды (два обрыва по
    # таймауту, затем два одновременных повтора), и все четыре прошли
    # проверку word_processed: «правильных» стало на три больше, чем ответов
    # в истории. По этой разнице телефон решил, что следующее слово уже
    # засчитано, и молча выбросил ответ на него — сессия застряла на нём.
    session["word_processed"] = True
    session["score_changed"] = True
    session["show_answer"] = True
    session["correct_count"] = session.get("correct_count", 0) + 1
    max_interval = int(session.get("settings", {}).get("max_check_interval", MAX_INTERVAL_DAYS))
    tz_name, day_start = study_day_settings(session.get("settings"))
    success, result = await update_word_score(
        api_client, user_id, word_id, score=1, word=word, is_skipped=False, max_interval=max_interval, timezone=tz_name, day_start_hour=day_start
    )
    if success and result:
        if "user_word_data" not in word:
            word["user_word_data"] = {}
        word["user_word_data"].update(result)

    logger.info(f"Word marked as known: {word_id}")
    return session


async def show_answer_word(session: Dict[str, Any], api_client) -> Dict[str, Any]:
    """
    Mark answer as revealed and immediately record score=0.
    Sets word_processed=True so subsequent rate_word just advances without re-scoring.
    """
    if session.get("word_processed"):
        session["show_answer"] = True
        return session

    word = get_current_word(session)
    if word is None:
        session["show_answer"] = True
        return session

    user_id = session["user_id"]
    word_id = str(word.get("_id") or word.get("id") or word.get("word_id", ""))

    uwd = (word or {}).get("user_word_data") or {}
    session["prev_score"] = uwd.get("score", -1)
    session["prev_interval"] = uwd.get("check_interval", 0)
    session["prev_next_check_date"] = uwd.get("next_check_date", "")

    # См. know_word: слово занимается до записи, повтор запроса не считается.
    session["word_processed"] = True
    session["show_answer"] = True
    session["incorrect_count"] = session.get("incorrect_count", 0) + 1
    max_interval = int(session.get("settings", {}).get("max_check_interval", MAX_INTERVAL_DAYS))
    tz_name, day_start = study_day_settings(session.get("settings"))
    success, result = await update_word_score(
        api_client, user_id, word_id, score=0, word=word, is_skipped=False, max_interval=max_interval, timezone=tz_name, day_start_hour=day_start
    )
    if success and result:
        if "user_word_data" not in word:
            word["user_word_data"] = {}
        word["user_word_data"].update(result)

    logger.info(f"Word marked as unknown: {word_id}")
    return session


async def reconsider_word(session: Dict[str, Any], api_client) -> Dict[str, Any]:
    """
    User said 'know' but reconsiders — overwrite score to 0.
    Adjusts counters: correct_count-1, incorrect_count+1.
    Keeps word_processed=True so rate_word won't re-score.
    """
    if not session.get("score_changed"):
        return session

    word = get_current_word(session)
    if word is None:
        return session

    user_id = session["user_id"]
    word_id = str(word.get("_id") or word.get("id") or word.get("word_id", ""))

    max_interval = int(session.get("settings", {}).get("max_check_interval", MAX_INTERVAL_DAYS))
    tz_name, day_start = study_day_settings(session.get("settings"))
    success, result = await update_word_score(
        api_client, user_id, word_id, score=0, word=word, is_skipped=False, max_interval=max_interval, timezone=tz_name, day_start_hour=day_start
    )
    if success and result:
        if "user_word_data" not in word:
            word["user_word_data"] = {}
        word["user_word_data"].update(result)

    session["score_changed"] = False
    session["correct_count"] = max(0, session.get("correct_count", 0) - 1)
    session["incorrect_count"] = session.get("incorrect_count", 0) + 1
    logger.info(f"Word reconsidered (know→dont_know): {word_id}")
    return session


async def toggle_word_skip(session: Dict[str, Any], api_client) -> Dict[str, Any]:
    """
    Toggle is_skipped on the current word. Does not advance the session.
    Returns updated session.
    """
    from app.services.word_service import ensure_user_word_data

    word = get_current_word(session)
    if word is None:
        return session

    user_id = session["user_id"]
    word_id = str(word.get("_id") or word.get("id") or word.get("word_id", ""))
    uwd = word.get("user_word_data") or {}
    new_skip = not uwd.get("is_skipped", False)

    success, result = await ensure_user_word_data(
        api_client, user_id, word_id, {"is_skipped": new_skip}, word=word
    )
    if success:
        if "user_word_data" not in word:
            word["user_word_data"] = {}
        word["user_word_data"]["is_skipped"] = new_skip
        logger.info(f"Toggled skip word={word_id} is_skipped={new_skip}")

    return session


def end_session(user_id: str, language_id: str) -> None:
    """Remove session from store."""
    key = _session_key(user_id, language_id)
    session_id = _session_index.pop(key, None)
    if session_id:
        _sessions.pop(session_id, None)
        logger.info(f"Session ended: {session_id}")


# ── internals ─────────────────────────────────────────────────────────────────

def _advance(session: Dict[str, Any]) -> None:
    settings = session.get("settings", {})
    session["current_index"] += 1
    session["total_words_processed"] += 1
    # Кеш мог пройти следующие слова раньше этой серверной карточки.
    # Их оценки/история уже учтены при ACK — здесь только пропускаем позиции.
    words = session.get("words") or []
    processed = session.get("offline_processed_results", {})
    while session["current_index"] < len(words):
        word = words[session["current_index"]]
        wid = str(word.get("_id") or word.get("id") or word.get("word_id", ""))
        if wid not in processed:
            break
        session["current_index"] += 1
    session["word_processed"] = False
    session["score_changed"] = False
    session["show_answer"] = False
    session["active_hints"] = []
    session["used_hints"] = []
    session["show_mode"] = _pick_show_mode(settings)
    session["pick_mode_active"] = _pick_quiz_mode(settings)
    session["quiz_options"] = None
    session["pick_answer_was_used"] = False
    session["pick_answer_result"] = None
    session["last_wrong_distractor_id"] = None


async def _load_words(
    api_client,
    user_id: str,
    language_id: str,
    settings: Dict[str, Any],
    shift: int,
    limit: Optional[int] = None,
) -> tuple:
    """
    Взять до `limit` подходящих слов, начиная с номера `shift`.

    Прежде здесь был цикл: спросить сотню номеров, получить пусто, сдвинуться
    на сотню, спросить снова — и так до десятитысячного номера. Отбор переехал
    в запрос к базе (backend get_words_for_study), и цикл не нужен: один запрос
    возвращает столько подходящих, сколько есть, просмотрев ровно столько слов,
    сколько понадобилось.

    Возвращает (слова, номер, с которого продолжать). Продолжать надо со
    следующего номера ПОСЛЕ последнего выданного, а не «плюс сто»: номера идут
    с пропусками, и шаг в сто номеров попадал внутрь уже просмотренного.
    """
    limit = limit or BATCH_SIZE
    params = {
        "start_word": shift,
        "skip_marked": settings.get("skip_marked", True),
        "use_check_date": settings.get("use_check_date", True),
    }
    response = await api_client.get_study_words(
        user_id=user_id,
        language_id=language_id,
        params=params,
        limit=limit,
    )
    if not response["success"]:
        logger.error(f"Failed to load words user={user_id} lang={language_id}: {response}")
        return [], shift

    words = response.get("result") or []
    if not words:
        logger.info(f"No words for study from word_number={shift}")
        return [], shift

    numbers = [w.get("word_number") for w in words if isinstance(w.get("word_number"), int)]
    next_start = max(numbers) + 1 if numbers else shift
    logger.info(f"Found {len(words)} words from {shift}, next batch starts at {next_start}")
    return words, next_start


# ── Offline bundle + batch results ──────────────────────────────────────────────

# Границы размера офлайн-партии. Снизу — чтобы партия имела смысл, сверху —
# чтобы один запрос не собирал полсловаря: сотня слов это ~1,5 МБ карточек и
# ~1,8 МБ звуков, и время сборки растёт вместе с числом.
MIN_BUNDLE_SIZE = 10
MAX_BUNDLE_SIZE = 500


def bundle_size(settings: Optional[Dict[str, Any]]) -> int:
    """Сколько слов класть в офлайн-партию по настройкам человека."""
    raw = (settings or {}).get("offline_bundle_size")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return BATCH_SIZE
    if value <= 0:
        return BATCH_SIZE
    return max(MIN_BUNDLE_SIZE, min(MAX_BUNDLE_SIZE, value))


def _answered(word: Dict[str, Any], score: int,
              settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Копия слова с user_word_data после ответа score — тем же расчётом,
    что применит сервер, когда получит результат."""
    from app.services.word_service import _calculate_update

    uwd = dict(word.get("user_word_data") or {})
    max_interval = int((settings or {}).get("max_check_interval", MAX_INTERVAL_DAYS))
    tz_name, day_start = study_day_settings(settings)
    uwd.update(_calculate_update(uwd, score, False, max_interval,
                                 timezone=tz_name, day_start_hour=day_start))
    return {**word, "user_word_data": uwd}


# In-process idempotency guard for replayed offline results (bounded).
_processed_event_ids: "set[str]" = set()


async def build_bundle(
    user_id: str,
    language_id: str,
    api_client,
    settings: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Build an offline study bundle: the current batch of words, each pre-rendered
    for both the question and answer sides (plus pick options where applicable),
    so an Android client can run the study loop without the network.

    Размер партии — настройка человека (offline_bundle_size): это про
    автономность, и знает о ней только он сам. На час в метро хватает и сотни,
    на десять часов в самолёте — нет. Онлайн-партия (BATCH_SIZE) остаётся
    прежней: её размер человеку не виден.
    """
    from app.services.card_builder import build_card, _parse_sound_urls
    from app.services import quiz_service

    if settings is None:
        settings = await get_settings(user_id, language_id, api_client)
    if limit is None:
        limit = bundle_size(settings)

    # register=False: build a read-only snapshot without clobbering the user's
    # active online session in the global registry.
    #
    # Партия набирается одним запросом: бэкенд отбирает подходящие слова сам и
    # отдаёт столько, сколько попросили. Прежде здесь был добор окнами по сто
    # номеров с отсевом повторов — потому что окно номеров могло дать всего
    # несколько слов. Добор обрывался, как только окно не приносило нового, а
    # из-за пропусков в нумерации соседние окна перекрывались: у живого
    # пользователя в офлайн-партии оказывалось 13 слов вместо ста.
    session = await start_session(user_id, language_id, api_client, settings,
                                  register=False, limit=limit)
    if session is None:
        return None

    words = list(session.get("words") or [])[:limit]
    session["words"] = words
    # The snapshot never advances, so every card would otherwise be rendered at the
    # same position ("1 из N" on all of them). Walk the counters forward per unit —
    # card_builder derives session_pos as total_words_processed + 1.
    base_processed = session.get("total_words_processed", 0)
    base_current = session.get("current_index", 0)
    units: List[Dict[str, Any]] = []
    for i, w in enumerate(words):
        wid = str(w.get("_id") or w.get("id") or w.get("word_id", ""))
        ctx = dict(session)
        ctx["total_words_processed"] = base_processed + i
        ctx["current_index"] = base_current + i
        ctx["show_mode"] = _pick_show_mode(session["settings"])
        ctx["pick_mode_active"] = _pick_quiz_mode(session["settings"])
        ctx["quiz_options"] = None
        ctx["word_processed"] = False
        ctx["score_changed"] = False
        if ctx["pick_mode_active"]:
            opts = await quiz_service.generate_quiz_options(ctx, w, api_client)
            if opts:
                ctx["quiz_options"] = opts
            else:
                ctx["pick_mode_active"] = False
        # Третья карточка — ответная сторона ПОСЛЕ «Знаю».
        #
        # Онлайн она другая: там есть «Ой, все-таки не знаю» и переход
        # «К следующему слову», который ничего не записывает. Офлайн же
        # показывалась card_answer — та, что рисуется до ответа, — и отменить
        # засчитанное знакомым было нечем: слово уходило выученным, а интервал
        # повторения растягивался. Заранее отрисовать её дешевле, чем учить
        # телефон собирать карточки самому.
        # Прежнее состояние — для первой плашки ответной стороны (см. build_card).
        # Из сессии его брать нельзя: там он от слова, отвеченного онлайн.
        ctx["prev_interval"] = (w.get("user_word_data") or {}).get("check_interval", 0)
        ctx["prev_score"] = (w.get("user_word_data") or {}).get("score", -1)
        known_ctx = dict(ctx)
        known_ctx["word_processed"] = True
        known_ctx["score_changed"] = True
        units.append({
            "word_id": wid,
            "word_number": w.get("word_number"),
            "card_front": build_card(ctx, w, False),
            # Ответные стороны рисуем по слову, к которому ответ уже применён:
            # вторая плашка — новое состояние (после «Правильно» 8д, а не
            # прежние 4д). Первая — прежнее из prev_score/prev_interval.
            "card_answer": build_card(ctx, _answered(w, 0, settings), True),
            "card_known": build_card(known_ctx, _answered(w, 1, settings), True),
            "sounds": _parse_sound_urls(w),
        })

    return {
        "session_id": session["session_id"],
        "words": units,
        "settings": session.get("settings", {}),
        "language_name_ru": session.get("language_name_ru", ""),
        "language_name_foreign": session.get("language_name_foreign", ""),
        "total_words": session.get("total_words", 0),
        "words_for_today": session.get("words_for_today", 0),
    }


async def apply_results_batch(
    user_id: str,
    language_id: str,
    events: List[Dict[str, Any]],
    api_client,
) -> Dict[str, Any]:
    """
    Apply a list of study results (accumulated offline) directly by word_id,
    idempotently by event_id, in timestamp order. rating ∈ {know, dont_know, skip}.
    """
    settings = await get_settings(user_id, language_id, api_client)
    max_interval = int(settings.get("max_check_interval", MAX_INTERVAL_DAYS))
    tz_name, day_start = study_day_settings(settings)

    acks: List[Dict[str, Any]] = []
    applied: List[tuple] = []
    for ev in sorted(events, key=lambda e: e.get("ts", "")):
        eid = ev.get("event_id", "")
        word_id = ev.get("word_id", "")
        rating = ev.get("rating", "")
        if eid and eid in _processed_event_ids:
            acks.append({"event_id": eid, "status": "duplicate"})
            continue
        if not word_id or rating not in ("know", "dont_know", "skip"):
            acks.append({"event_id": eid, "status": "invalid"})
            continue
        score = 1 if rating == "know" else 0
        is_skipped = rating == "skip"
        ok, _ = await update_word_score(
            api_client, user_id, word_id, score=score,
            word={"language_id": language_id}, is_skipped=is_skipped,
            max_interval=max_interval,
            timezone=tz_name,
            day_start_hour=day_start,
        )
        if ok and eid:
            _processed_event_ids.add(eid)
        if ok:
            applied.append((word_id, rating))
        acks.append({"event_id": eid, "status": "ok" if ok else "error"})

    _advance_session_past(user_id, language_id, applied)
    return {"acks": acks}


def _advance_session_past(user_id: str, language_id: str,
                          applied: List[tuple]) -> None:
    """
    Сдвинуть онлайн-сессию за слова, отвеченные офлайн.

    Раньше пачка результатов записывала оценки и не трогала сессию — та так и
    стояла на слове, где пропала сеть. Вернувшись в онлайн, человек попадал
    назад, на это слово, и заново проходил всё, что уже сделал офлайн; счётчики
    внизу тоже не знали про эту работу.

    Двигаем не на N шагов, а до первого слова, которого нет среди отвеченных:
    порядок в партии свой, и слепой сдвиг перескочил бы через непройденное.
    """
    if not applied:
        return
    session = get_session(user_id, language_id)
    if session is None:
        return
    was_expired = is_session_expired(session)
    # Оценки считаются по реально пройденным на телефоне словам, а не
    # только по текущей серверной партии (она может быть гораздо короче).
    # Индекс истории позволяет исправить ранее подтверждённую оценку.
    processed = session.setdefault("offline_processed_results", {})
    history = session.setdefault("result_history", [])
    before_history = len(history)
    before_total = session.get("total_words_processed", 0)
    words = session.get("words") or []

    def change_counts(old, new):
        for key, rating in (("correct_count", "know"), ("incorrect_count", "dont_know")):
            session[key] = session.get(key, 0) + int(new == rating) - int(old == rating)

    if session.get("word_processed") and session.get("current_index", 0) < len(words):
        word = words[session["current_index"]]
        wid = str(word.get("_id") or word.get("id") or word.get("word_id", ""))
        if wid not in processed:
            # Оценка перед обрывом уже вошла в счётчики, но ещё не в историю.
            old = "know" if session.get("score_changed") else "dont_know"
            processed[wid] = {"rating": old, "history_index": len(history)}
            history.append(old)

    for wid, rating in dict(applied).items():
        previous = processed.get(wid)
        if previous is not None:
            change_counts(previous["rating"], rating)
            history[previous["history_index"]] = rating
            previous["rating"] = rating
        else:
            change_counts(None, rating)
            processed[wid] = {"rating": rating, "history_index": len(history)}
            history.append(rating)

    moved = 0
    while session.get("current_index", 0) < len(words):
        word = words[session["current_index"]]
        wid = str(word.get("_id") or word.get("id") or word.get("word_id", ""))
        if wid not in processed:
            break
        _advance(session)
        moved += 1
    # _advance считает шаги серверного курсора. Офлайн мог пройти больше:
    # за границей этой партии или в другом порядке. Считаем новые результаты.
    session["total_words_processed"] = before_total + len(history) - before_history
    # Устаревшую сессию пачка не освежает. Владелец (16.12.2026): «должно
    # быть сообщение, что сессия устарела, — его не было». Телефон отправляет
    # накопленное ДО того, как спросить сессию, и отметка активности
    # переставляла её в сегодня: вчерашний круг молча продолжался. Решать,
    # продолжить его или начать заново, должен человек, по плашке.
    if not was_expired:
        touch_session(session)
    if moved:
        logger.info(f"Session advanced past {moved} offline result(s): "
                    f"user={user_id} lang={language_id} index={session.get('current_index')}")
