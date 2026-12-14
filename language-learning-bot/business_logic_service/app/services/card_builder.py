"""
Card builder — sole place that decides what a study card shows and which buttons appear.
Clients (web, Telegram) render whatever this returns; they contain no display logic.
"""

import json
import random
import re
from typing import Any, Dict, List, Optional
from app.hint_constants import HINT_ORDER, HINT_SETTINGS_MAP, HINT_ICONS, HINT_TYPE_MAP


def restart_notice_text(incorrect: int, limit: int) -> Optional[str]:
    """Предупреждение «перезапустите сессию». Офлайн его ставит приложение
    по своему счётчику ошибок (лимит приходит в meta.restart_limit), и
    текст там тот же — StudyActivity.restartNoticeText."""
    if limit <= 0 or incorrect < limit:
        return None
    return (f"⚠️ Ошибок в сессии: {incorrect}, лимит: {limit}. "
            "Рекомендуется перезапустить сессию и повторить слова с начала.")


def build_card(session: Dict[str, Any], word: Dict[str, Any], show_answer: bool) -> Dict[str, Any]:
    """Build a display card for the current word + session state."""
    show_mode = session.get("show_mode", "foreign")
    uwd = (word or {}).get("user_word_data") or {}
    score = uwd.get("score", -1)
    interval = uwd.get("check_interval", 0)
    next_check_date = (uwd.get("next_check_date") or "")
    is_skipped = uwd.get("is_skipped", False)
    score_changed = session.get("score_changed", False)

    settings = session.get("settings") or {}

    all_sounds = _parse_sound_urls(word) if settings.get("show_sounds", True) else []

    content: List[Dict[str, Any]] = []

    if is_skipped:
        content.append({"type": "notice", "variant": "secondary",
                         "text": "⏩ Статус: это слово помечено для пропуска."})

    # Большой плашки «⏱ Вы знали это слово» здесь больше нет. Ту же вещь уже
    # говорит компактный бейдж в шапке — «знал · N дн.» либо «не знал», — а два
    # сообщения об одном и том же на одном экране лишние. Онлайн большой плашки
    # и не было: условие смотрело на значения после ответа, а «Не знаю» их
    # обнуляет раньше, чем строится карточка. Видно её было только офлайн, где
    # карточка рисуется заранее, — то есть она существовала как артефакт.

    session_words = session.get("words", [])
    session_current = session.get("current_index", 0)
    total_processed = session.get("total_words_processed", 0)
    # words_for_today covers all batches; batch calculation is fallback when not set
    session_total = session.get("words_for_today") or (total_processed + max(0, len(session_words) - session_current))

    extra_content: List[Dict[str, Any]] = []

    words_studied = session.get("words_studied", 0)

    unknown_limit = int(settings.get("unknown_limit_new_words", 10))
    word_number = (word or {}).get("word_number")
    # Владелец (03.12.2026): «сейчас выдаётся только когда номер слова больше
    # сессии — надо всегда». Раньше предупреждение показывалось лишь на новых
    # словах (номер не меньше числа изученных); при повторении пройденного
    # ошибки копились молча. Теперь — на любом слове, как только ошибок
    # набралось до лимита.
    restart_notice = restart_notice_text(session.get("incorrect_count", 0), unknown_limit)

    show_skip = settings.get("show_skip_button", True)
    if not show_answer:
        _add_before_answer(content, word, show_mode, settings)
        sounds = all_sounds if show_mode == "sound" else []
        _add_hints(content, word, uwd, settings)
        buttons = _buttons_before(is_skipped, show_skip)
    else:
        _add_after_answer(content, word, settings, extra_content, words_studied,
                          session.get("language_name_ru", ""))
        _add_hints(content, word, uwd, settings)
        sounds = all_sounds
        buttons = _buttons_after(is_skipped, score_changed, show_skip,
                                 session.get("last_wrong_distractor_id"))

    big_word = None
    if show_answer and settings.get("show_big", False) and (word or {}).get("word_foreign"):
        формы = _foreign_forms(word, settings)
        big_word = {
            # Крупное написание — то же самое слово, значит и форма та же:
            # иначе на одном экране стояли бы две разные записи одного слова.
            "word": формы["text"],
            "word_simple": формы.get("text_simple", ""),
            "word_full": формы.get("text_full", ""),
            "transcription": word.get("transcription") or "",
        }

    hint_enabled_types = [ht for ht in HINT_ORDER if settings.get(HINT_SETTINGS_MAP[ht], False)]

    session_pos = total_processed + 1
    words_for_today_val = session.get("words_for_today", 0)
    is_new_word = bool(
        word_number is not None and words_studied > 0 and word_number > words_studied
    )
    show_session_counter = bool(
        word_number is not None and words_studied > 0
        and not is_new_word and words_for_today_val > 0
    )
    session_counter_text = ""
    if show_session_counter:
        if session_pos >= words_for_today_val:
            session_counter_text = f"(завершающее в текущей сессии: {session_pos})"
        else:
            session_counter_text = f"(в сессии: {session_pos} из {session_total})"

    quiz_options = session.get("quiz_options")
    pick_mode_active = session.get("pick_mode_active", False)

    # Show pick options only before the answer; after answer — show normal card
    pick_options = None
    if pick_mode_active and not show_answer and quiz_options:
        # Stamp each option with the rating an offline client should record —
        # so Android reads it straight from the bundle instead of re-deriving it.
        options = []
        for o in quiz_options.get("options", []):
            options.append({**o, "offline_rating": "know" if o.get("is_correct") else "dont_know"})
        pick_options = {
            "target_modality": quiz_options.get("target_modality", "foreign"),
            "options": options,
        }
        # Кнопки пик-режима — тоже отсюда. Раньше карточка отдавала обычные
        # know/show_answer/skip, а каждый клиент выбрасывал buttons[] целиком и
        # рисовал свою «❓ Не знаю». Вместе с массивом терялась и «Пропускать»:
        # настройка show_skip_button в пик-режиме молча не работала ни в одном
        # из трёх клиентов, и снять пометку «пропущено» было нечем.
        buttons = _buttons_pick(is_skipped, show_skip)

    # Forbidden quiz pairs for this word — shown in extra_content after answer
    if show_answer:
        forbidden = ((word or {}).get("user_word_data") or {}).get("forbidden_quiz_pairs") or []
        if forbidden:
            extra_content.append({
                "type": "forbidden_quiz_pairs",
                "word_ids": forbidden,
                "group": "forbidden_quiz_pairs",
            })

    last_wrong_distractor_id = session.get("last_wrong_distractor_id") if show_answer else None
    pick_answer_result = session.get("pick_answer_result") if show_answer else None

    return {
        "show_answer": show_answer,
        "restart_notice": restart_notice,
        "content": content,
        "extra_content": extra_content,
        "sounds": sounds,
        "buttons": buttons,
        "big_word": big_word,
        "pick_options": pick_options,
        "last_wrong_distractor_id": last_wrong_distractor_id,
        "pick_answer_result": pick_answer_result,
        "meta": {
            "word_id": str((word or {}).get("_id") or (word or {}).get("id") or (word or {}).get("word_id") or ""),
            "hint_enabled_types": hint_enabled_types,
            "word_number": (word or {}).get("word_number"),
            "score": score,
            "interval": interval,
            "next_check_date": next_check_date[:10] if next_check_date else "",
            "is_skipped": is_skipped,
            "session_pos": session_pos,
            "session_total": session_total,
            "show_session_counter": show_session_counter,
            "session_counter_text": session_counter_text,
            "is_new_word": is_new_word,
            "new_word_label": "(новое слово, изучается первый раз)" if is_new_word else "",
            "correct_count": session.get("correct_count", 0),
            "incorrect_count": session.get("incorrect_count", 0),
            # Офлайн счётчик ошибок растёт на телефоне, а карточки отрисованы
            # заранее: предупреждение приложение ставит само по этому лимиту.
            "restart_limit": unknown_limit,
            "result_history": session.get("result_history", []),
            "pending_result": ("know" if session.get("score_changed") else "dont_know") if show_answer else None,
            # Засчитано ли текущее слово сервером. Телефон, переходя на свою
            # партию, по этому решает, записывать ли ответ на слово с экрана.
            # Раньше он догадывался по разнице счётчиков и истории — и
            # 14.12.2026 разница от задвоенного ответа на предыдущее слово
            # выбросила ответ на следующее.
            "current_scored": bool(session.get("word_processed")),
            # После ответа: «было — стало». Первая плашка — состояние ДО ответа
            # целиком (цвет, надпись и дни), вторая — результат ответа: новая
            # дата и новый период. Владелец (06.12.2026): «цвет — это состояние
            # до ответа (знал или нет), дней — это тоже до ответа, а вторая
            # плашка — это после ответа»; было красное «не знал · 64д» у слова,
            # которое знали 64 дня, и зелёное «знал · 0д» у незнакомого.
            "score_badge": _score_badge(
                session.get("prev_score", score) if show_answer else score,
                session.get("prev_interval", interval) if show_answer else interval,
                next_check_date,
                new_interval=interval if show_answer else None,
                new_next_date=next_check_date if show_answer else "",
                new_score=score if show_answer else None,
            ),
            "language_name_ru": session.get("language_name_ru", ""),
            "language_name_foreign": session.get("language_name_foreign", ""),
            "words_studied": session.get("words_studied", 0),
            "total_words": session.get("total_words", 0),
            "words_for_today": session.get("words_for_today", 0),
        },
    }


# ── content builders ──────────────────────────────────────────────────────────

def primary_meaning(translation: str) -> str:
    """
    Первое значение перевода — без пометок о других чтениях.

    У омографов перевод многострочный: основное значение, а ниже строка
    «⚠ то же написание читается иначе: …». В подсказке-вопросе и в вариантах
    пик-режима её показывать нельзя — она содержит вторую огласовку и просто
    выдаёт ответ.
    """
    return (translation or "").split("\n", 1)[0].strip()


def _foreign_forms(word: dict, settings: dict) -> Dict[str, Any]:
    """Элемент foreign: обе формы написания и какая показывается первой.

    Владелец: «реальные тексты без огласовок, нужен промежуточный этап — когда
    огласовка включается по простому нажатию». Значит обе формы нужны на экране
    одновременно, а не по запросу к серверу: карточки пререндерятся в офлайн-
    партию, и форма, которой в партии нет, в офлайне не появится никогда.
    Поэтому кладём обе, а переключение остаётся клиентским.

    Когда формы совпадают — огласовки в слове нет вовсе, как у английского, —
    второй формы не отдаём: иконка была бы кнопкой, которая ничего не делает.
    """
    полная = (word.get("word_foreign") or "")
    простая = (word.get("word_foreign_simple") or "").strip()
    if not простая or простая == полная.strip():
        return {"text": полная}
    простой_первым = bool(settings.get("show_simplified", True))
    return {
        "text": простая if простой_первым else полная,
        "text_simple": простая,
        "text_full": полная,
        "simplified_first": простой_первым,
    }


def _add_before_answer(content: list, word: dict, show_mode: str,
                       settings: dict | None = None) -> None:
    if show_mode == "translation":
        content.append({"type": "label", "text": "🔍 Слово на русском:"})
        # Только основное значение: полный перевод с другими чтениями
        # показывается уже на ответной стороне.
        content.append({"type": "translation", "text": primary_meaning(word.get("translation", ""))})
    elif show_mode == "transcription":
        content.append({"type": "label", "text": "🔊 Транскрипция:"})
        content.append({"type": "transcription", "text": f"[{word.get('transcription', '')}]"})
    elif show_mode == "sound":
        content.append({"type": "label", "text": "🎧 Угадайте слово по звуку:", "align": "center"})
    else:
        content.append({"type": "label", "text": "📝 Слово на иностранном:"})
        content.append({"type": "foreign", **_foreign_forms(word, settings or {})})


POS_FULL = {
    "сущ": "существительное", "глаг": "глагол", "прил": "прилагательное",
    "нареч": "наречие", "предл": "предлог", "мест": "местоимение",
    "числ": "числительное", "союз": "союз", "част": "частица",
    "межд": "междометие",
}


def _grammar_note(word: dict) -> str:
    """
    Строка с частью речи и словарной формой.

    Обе величины уже были собраны при подготовке словаря, но до карточки не
    доезжали. Для иврита это особенно полезно: одни и те же согласные бывают и
    существительным, и глаголом, и часть речи снимает половину неоднозначности.
    Словарную форму показываем только когда она отличается от самого слова —
    иначе это шум.
    """
    parts = []
    pos = (word.get("part_of_speech") or "").strip()
    if pos:
        parts.append(POS_FULL.get(pos, pos))
    lemma = (word.get("lemma") or "").strip()
    bare = _strip_niqqud(word.get("word_foreign") or "")
    if lemma and lemma != bare:
        parts.append(f"словарная форма: {lemma}")
    return " · ".join(parts)


def _strip_niqqud(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", text)
                   if unicodedata.category(c) != "Mn")


# Поля tones/references/radicals заводились под китайский, но решают задачи,
# которые есть и в других языках — меняется только чем письмо неоднозначно.
# Поэтому подпись блока зависит от языка, а сами поля переиспользуются.
#   китайский: одна транскрипция, разные тоны -> разные слова
#   иврит:     одни согласные, разная огласовка -> разные слова
# То же с ссылками: у китайского это слова из тех же иероглифов, у иврита —
# слова того же корня.
EXTRA_LABELS_DEFAULT = {
    "tones": "🎵 Тоны:",
    "references": "🔍 Ссылки:",
    "radicals": "🔍 Радикалы:",
    # Звучание русскими буквами. В поле транскрипции оно лежало вторым рядом с
    # международным, и на карточке их было видно сразу два. Владелец: «для
    # начального этапа это было хорошо, сейчас надо оставить только
    # международный стандарт», но и терять русское не хочется — поэтому оно
    # переехало сюда, в нижний блок.
    "translit_ru": "🗣 Звучание русскими буквами:",
}
EXTRA_LABELS_BY_LANGUAGE = {
    "Иврит": {
        "tones": "🔤 То же написание с другой огласовкой:",
        "references": "🌱 Слова с той же основой:",
    },
}



# Разбор блоков огласовок и однокоренных в строки таблицы.
#
# Зачем это здесь, а не в клиентах. Строка вида «[#28] אוֹתְךָ [ʔotˈχa] тебя»
# начинается с ивритской буквы, и любой рендерер берёт направление абзаца по
# первому сильному символу — весь блок уезжал вправо вместе с русским хвостом.
# Задать направление всему абзацу мало: иврит и русский всё равно идут одной
# строкой, и колонки не выстраиваются. Нужны настоящие колонки, а тогда
# выравнивание становится свойством вёрстки, а не догадкой о направлении.
#
# Разбирать в каждом клиенте значило бы держать три копии знания о формате —
# ровно то, что уже дважды расходилось (кнопки пик-режима, запрет комбинации).
# Формат наш собственный, его порождают words/hebrew_tools, и форм всего четыре.
#
# Колонок четыре, те же, что у таблицы тегов: номер, перевод, слово,
# транскрипция. Раньше слово и транскрипция шли одной ячейкой, и таблица
# огласовок выглядела иначе, чем соседняя таблица группы на той же карточке.
# У огласовок номера нет — колонка остаётся пустой, но ширины совпадают.
_REF_ROW = re.compile(r"^<i>\[#(\d+)\]</i>(.+?)\s*(\[[^\]]*\])\s*(.*)$")
# Номер перед формой необязателен: вторая огласовка тех же согласных часто
# сама в словарь не входит (אַתְּ «ты (ж)» при אֵת), и номера у неё нет.
_TONE_ROW = re.compile(
    r"^\s*-\s*(?:<i>\[#(\d+)\]</i>)?<b>(.+?)</b>\s*(\[[^\]]*\])\s*:\s*(.*)$")


def _extra_rows(text: str) -> Dict[str, Any]:
    """
    Блок -> {header, rows}. Строка, которую не удалось разобрать, попадает в
    rows как одна ячейка «ru»: терять её нельзя, а угадывать структуру — тем
    более.
    """
    header, header_foreign, header_ru, rows = "", "", "", []
    for line in (text or "").split("\n"):
        if not line.strip():
            continue
        m = _REF_ROW.match(line.strip())
        if m:
            rows.append({"marker": f"[#{m.group(1)}]", "rank": int(m.group(1)),
                         "foreign": m.group(2).strip(),
                         "ipa": m.group(3).strip("[] "),
                         "ru": m.group(4).strip()})
            continue
        m = _TONE_ROW.match(line)
        if m:
            rank = int(m.group(1)) if m.group(1) else None
            # rank кладём, чтобы в таблице был номер, — но по прогрессу
            # варианты огласовки не гасим. Вторая огласовка это
            # предупреждение «то же написание читается иначе»: спрятав её до
            # того, как человек дойдёт до того слова, карточка умолчала бы
            # ровно о том, ради чего блок и заведён.
            rows.append({"marker": f"[#{rank}]" if rank else "",
                         "rank": rank,
                         "foreign": m.group(2).strip(),
                         "ipa": m.group(3).strip("[] "),
                         "ru": m.group(4).strip()})
            continue
        if not header:
            header = line.strip()
            # Заголовок тоже двуязычный: «<b>עם</b>: вариантов огласовки: 2».
            # Отдельной строкой он уезжал вправо ровно по той же причине, что и
            # остальные, — начинается с ивритской буквы. Режем на те же колонки.
            m = re.match(r"^(<b>.*?</b>)\s*:\s*(.*)$", header)
            if m:
                header_foreign = m.group(1)
                header_ru = re.sub(r"</?i>", "", m.group(2)).strip()
        else:
            # Заголовок следующего блока («<b>题</b>: <i>counts: 13</i>» у
            # многосложного слова — по блоку на иероглиф) — такая же строка-
            # шапка, как первый, а не текст в колонке перевода.
            m = re.match(r"^(<b>.*?</b>)\s*:\s*(.*)$", line.strip())
            if m:
                rows.append({"marker": "", "rank": None, "foreign": m.group(1),
                             "ipa": "", "ru": re.sub(r"</?i>", "", m.group(2)).strip(),
                             "heading": True})
            else:
                rows.append({"marker": "", "foreign": "", "ipa": "", "ru": line.strip()})
    return {"header": header, "header_foreign": header_foreign,
            "header_ru": header_ru, "rows": rows}


# Тоны китайского — свой формат (words/tones/tones_2/tones_all.py): по блоку
# на иероглиф слова, в блоке по строке на каждый из пяти тонов его слога, под
# тоном — слова с этим слогом:
#
#   0. <b>de</b>
#   <i>counts: 4</i>:
#    - [<i>1</i>] <b>的</b> [de]: притяжательная частица, ...
#   1. <b>dē</b>: ---
#   2. <b>dé</b>: [<i>35</i>] <b>得</b> [dé]: получать, ...
#
# Владелец (03.12.2026): «сейчас все в одной колонке, надо: номер, слово на
# иностранном, транскрипция, перевод». Разборщик огласовок иврита (_TONE_ROW)
# этот формат не узнавал, и каждая строка шла одной ячейкой.
#
# У слов после №1000 блок старый: без транскрипции, многосложные слова
# замаскированы звёздочками («*答: ***») — разбираем и его, теряя только ***.
_ZH_SYLLABLE = re.compile(r"^(\d)\.\s*<b>([^<]+)</b>\s*(?::\s*(.*))?$")
_ZH_ENTRY = re.compile(
    r"^-?\s*\[<i>(\d+)</i>\]\s*<b>([^<]+)</b>\s*(?:\[([^\]]*)\])?\s*:\s*(.*)$")
_ZH_TONE_NAMES = {"0": "нейтральный тон", "1": "1-й тон", "2": "2-й тон",
                  "3": "3-й тон", "4": "4-й тон"}


def _is_zh_tones(text: str) -> bool:
    """Узнаём формат по первой строке, а не по языку: так не зависим от
    названия языка, которое правит админ."""
    first = next((l.strip() for l in (text or "").split("\n") if l.strip()), "")
    return bool(_ZH_SYLLABLE.match(first))


def _zh_entry_row(m: "re.Match") -> Dict[str, Any]:
    ru = m.group(4).strip()
    return {"marker": f"[#{m.group(1)}]", "rank": int(m.group(1)),
            "foreign": m.group(2).strip(), "ipa": (m.group(3) or "").strip(),
            "ru": "" if ru == "***" else " ".join(ru.split())}


def _zh_tone_rows(text: str, word_foreign: str,
                  limit: Optional[int] = None,
                  keep: Optional[set] = None) -> Dict[str, Any]:
    """Тоны китайского -> {header, rows}: строки-заголовки (heading) для
    иероглифа и тона, под ними строки слов в четырёх колонках.

    limit — граница пройденного: слова дальше неё не показываются (см.
    _visible_limit), а тон, под которым никого не осталось, помечается
    «слов нет» — в колонке слов (третьей), а не приписано к названию тона
    (владелец, 05.12.2026: «слов нет — перенести в 3 колонку»)."""
    rows: List[Dict[str, Any]] = []
    тон_строка: Optional[Dict[str, Any]] = None
    под_тоном = 0

    def закрыть_тон():
        if тон_строка is not None and под_тоном == 0:
            тон_строка["foreign"] = "слов нет"

    def слово(e):
        nonlocal под_тоном
        row = _zh_entry_row(e)
        if limit is not None and row["rank"] > limit and row["foreign"] not in (keep or ()):
            return
        rows.append(row)
        под_тоном += 1

    знаки = [c for c in (word_foreign or "")]
    блок = -1
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line or re.match(r"^-?\s*\*+$", line) or line.startswith("<i>counts:"):
            continue
        m = _ZH_SYLLABLE.match(line)
        if m:
            закрыть_тон()
            тон, слог, хвост = m.group(1), m.group(2).strip(), (m.group(3) or "").strip()
            if тон == "0":
                блок += 1
                # Заголовок иероглифа — только у многосложных: у одного знака
                # он повторял бы само слово карточки.
                if len(знаки) > 1 and блок < len(знаки):
                    rows.append({"marker": "", "rank": None, "foreign": знаки[блок],
                                 "ipa": "", "ru": "", "heading": True})
            пусто = хвост.startswith("---")
            тон_строка = {"marker": "", "rank": None, "foreign": "", "ipa": слог,
                          "ru": _ZH_TONE_NAMES.get(тон, f"{тон}-й тон"),
                          "heading": True}
            rows.append(тон_строка)
            под_тоном = 0
            e = _ZH_ENTRY.match(хвост) if хвост and not пусто else None
            if e:
                слово(e)
            continue
        e = _ZH_ENTRY.match(line)
        if e:
            слово(e)
            continue
        rows.append({"marker": "", "rank": None, "foreign": "", "ipa": "", "ru": line})
    закрыть_тон()
    return {"header": "", "header_foreign": "", "header_ru": "", "rows": rows}


def _visible_limit(word: dict, words_studied: int) -> Optional[int]:
    """Докуда показывать строки однокоренных и тонов.

    Владелец (03.12.2026, снимок однокоренных 地: после 975 серые 1093, 1393,
    1873…): «после границы изученных слов таблица рисуется серым — слишком
    много, убрать лишние вообще». Раньше (до 6.20) непройденные гасились, а не
    вырезались: когда их вырезали по одному счётчику, у нового слова пропадала
    и его собственная строка, и почти вся парадигма. Поэтому граница —
    пройденное ИЛИ номер самого слова карточки, смотря что дальше.
    """
    if words_studied <= 0:
        return None
    return max(words_studied, int((word or {}).get("word_number") or 0))


def _drop_unstudied(parsed: Dict[str, Any], limit: Optional[int],
                    keep: Optional[set] = None) -> Dict[str, Any]:
    """Строки с номером дальше границы убрать; без номера — оставить.

    keep — слова, которые остаются при любом номере: одиночные иероглифы из
    состава многосложного слова карточки (_own_characters).

    Блок, у которого вырезаны все слова, уходит вместе с заголовком (владелец,
    05.12.2026, карточка 问题: «если все слова в разделе отфильтрованы по
    номеру, то и заголовок не надо» — под «题: counts: 13» не было ни строки).
    """
    if limit is None:
        return parsed
    keep = keep or set()

    def видно(r):
        return (r.get("rank") is None or r["rank"] <= limit
                or _plain(r.get("foreign")) in keep)

    # Блоки: первый — с заголовком в header, следующие — со строкой-шапкой.
    блоки, шапка, строки = [], None, []
    for r in parsed.get("rows") or []:
        if r.get("heading"):
            блоки.append((шапка, строки))
            шапка, строки = r, []
        else:
            строки.append(r)
    блоки.append((шапка, строки))

    rows, итог = [], dict(parsed)
    for i, (шапка, строки) in enumerate(блоки):
        оставить = [r for r in строки if видно(r)]
        пусто = bool(строки) and not оставить
        if i == 0:
            if пусто:
                итог.update(header="", header_foreign="", header_ru="")
        elif not пусто:
            rows.append(шапка)
        rows.extend(оставить)
    итог["rows"] = rows
    return итог


def _own_first(parsed: Dict[str, Any], keep: Optional[set]) -> Dict[str, Any]:
    """В каждом блоке ссылок — сначала одиночные иероглифы самого слова, потом
    сочетания по номеру. Владелец (09.12.2026, 企业): «если исходное из многих —
    то сначала хотелось бы видеть значение каждого отдельного иероглифа, а уже
    потом все варианты сочетаний с другими». У однослоговой карточки keep пуст,
    порядок прежний — по номеру."""
    if not keep:
        return parsed
    rows, блок = [], []

    def сбросить():
        свои = [r for r in блок if _plain(r.get("foreign")) in keep]
        rows.extend(свои + [r for r in блок if r not in свои])
        блок.clear()

    for r in parsed.get("rows") or []:
        if r.get("heading"):
            сбросить()
            rows.append(r)
        else:
            блок.append(r)
    сбросить()
    return {**parsed, "rows": rows}


def _plain(html: Optional[str]) -> str:
    return re.sub(r"<[^>]+>", "", html or "").strip()


def _own_characters(word: dict) -> set:
    """Иероглифы многосложного слова карточки. Их одиночные слова показываются
    всегда, дальше пройденного тоже: чтобы понимать слово по частям."""
    знаки = (word or {}).get("word_foreign") or ""
    if len(знаки) < 2 or not all('一' <= c <= '\u9fff' for c in знаки):
        return set()
    return set(знаки)


def _mark_studied(parsed: Dict[str, Any], words_studied: int) -> Dict[str, Any]:
    """Отметить строки, до которых человек ещё не дошёл.

    Слова изучаются по порядку частотности, поэтому номер строки против
    счётчика пройденных и есть ответ. Клиент такую строку гасит; правило
    считается здесь, чтобы не держать три копии в клиентах.
    """
    rows = []
    for row in parsed.get("rows") or []:
        rank = row.get("rank")
        rows.append(dict(row, studied=(words_studied <= 0 or rank is None or rank <= words_studied)))
    return {**parsed, "rows": rows}


def _extra_label(language_ru: str, key: str) -> str:
    # Ищем без учёта регистра и пробелов: название языка редактируется админом,
    # а промах по ключу здесь ничего не ломает заметно — просто изучающий иврит
    # видит «Тоны:» вместо «То же написание с другой огласовкой:». Такой отказ
    # молчаливый, поэтому лучше не зависеть от точного совпадения строки.
    needle = (language_ru or "").strip().casefold()
    for name, labels in EXTRA_LABELS_BY_LANGUAGE.items():
        if name.casefold() == needle:
            return labels.get(key) or EXTRA_LABELS_DEFAULT[key]
    return EXTRA_LABELS_DEFAULT[key]


def _add_after_answer(content: list, word: dict, settings: dict, extra: list,
                      words_studied: int = 0, language_ru: str = "") -> None:
    content.append({"type": "label", "text": "🔍 Перевод:"})
    content.append({"type": "translation", "text": word.get("translation", "")})
    if word.get("transcription"):
        content.append({"type": "label", "text": "🔊 Транскрипция:"})
        content.append({"type": "transcription", "text": f"[{word.get('transcription')}]"})
    content.append({"type": "label", "text": "📝 Слово на иностранном:"})
    content.append({"type": "foreign", **_foreign_forms(word, settings)})
    # Часть речи и словарная форма — тип label, потому что его рисуют все три
    # клиента; новый тип пришлось бы добавлять в каждый.
    grammar = _grammar_note(word)
    if grammar:
        content.append({"type": "label", "text": f"📚 {grammar}"})
    if (word.get("transcription_ru") or "").strip():
        extra.append({"type": "label", "text": _extra_label(language_ru, "translit_ru"),
                      "group": "translit_ru"})
        extra.append({"type": "extra", "text": word["transcription_ru"],
                      "group": "translit_ru"})

    if settings.get("show_tones") and (word.get("tones") or "").strip():
        # Обрезки по прогрессу здесь не было никогда: у огласовок нет номеров
        # строк — ни в одной из 108 записей с непустым tones, — и _filter_refs
        # на них ничего не делал. Вызов убран, чтобы не выглядел работающим.
        tones = word.get("tones", "")
        if tones.strip():
            extra.append({"type": "label", "text": _extra_label(language_ru, "tones"), "group": "tones"})
            if _is_zh_tones(tones):
                # Номера здесь есть — непройденные убираем, как у однокоренных.
                parsed = _mark_studied(
                    _zh_tone_rows(tones, word.get("word_foreign", ""),
                                  _visible_limit(word, words_studied),
                                  _own_characters(word)), words_studied)
            else:
                parsed = _extra_rows(tones)
            extra.append({"type": "extra", "text": tones, "group": "tones", **parsed})
    if settings.get("show_references") and (word.get("references") or "").strip():
        # Непройденные однокоренные не показываем (владелец, 03.12.2026), но
        # граница — не только счётчик пройденного, а и номер самого слова
        # (_visible_limit): раньше по одному счётчику у «знаю» из двенадцати
        # форм на экран попадала одна, у «хочу» — ни одной.
        refs = word.get("references", "")
        # studied проставляем и оставшимся: клиенты читают его отсутствие как
        # «не пройдено» (в андроиде Gson даёт false) и красили бы всё серым.
        все = _extra_rows(refs)
        свои = _own_characters(word)
        parsed = _mark_studied(_own_first(_drop_unstudied(
            все, _visible_limit(word, words_studied), свои), свои), words_studied)
        # Блок, от которого после обрезки ничего не осталось, не показываем.
        # Блок, где строк не было и до неё (не разобрался), — показываем текстом.
        if parsed["rows"] or not все["rows"]:
            extra.append({"type": "label", "text": _extra_label(language_ru, "references"), "group": "references"})
            extra.append({"type": "extra", "text": refs, "group": "references", **parsed})
    if settings.get("show_radicals") and (word.get("radicals") or "").strip():
        extra.append({"type": "label", "text": _extra_label(language_ru, "radicals"), "group": "radicals"})
        extra.append({"type": "extra", "text": word.get("radicals"), "group": "radicals"})
    if settings.get("show_tags", True):
        _add_tag_groups(word, extra, words_studied)
    _add_reading(word, extra, settings)


# Сколько примеров показывать за раз. Сочинено по пять на слово, но запас может
# дорасти до десяти, и тогда одни и те же пять надоедают: показываем выборку.
ЧТЕНИЕ_ПОКАЗЫВАТЬ = 5


def _add_reading(word: dict, extra: list, settings: dict) -> None:
    """Примеры для чтения — предложения только из уже пройденных слов.

    Зачем это на карточке. Разбор Крашена (задача 33) сводится к одному: язык
    усваивается из понятного ввода, а не из упражнений. Отдельное слово ввода не
    образует — нужна фраза, и обязательно понятная целиком. Поэтому предложения
    собраны заранее из слов с номером не больше этого (words/reading), состав
    проверен машинно, и на карточку они едут готовыми.

    Строк на предложение ДВЕ: иностранная и под ней русская. Так переводы не
    лезут в глаза вместе с текстом — владелец просил именно этого. Номер стоит
    только у иностранной строки, русская идёт без номера, под ней.

    Транскрипция (поле ipa) — у иностранной строки. Владелец (09.11.2026):
    таблица как у однокоренных, четыре колонки, лесенкой — иврит и
    транскрипция в первой строке, русский во второй. Поле то же, что у таблицы
    тега: тип строки на клиенте общий, и версии приложения до 6.4.0 незнакомое
    для этого блока поле просто пропустят.
    """
    if not settings.get("show_reading", True):
        return
    предложения = [п for п in (word.get("reading_sentences") or [])
                   if (п or {}).get("text")]
    if not предложения:
        return
    if len(предложения) > ЧТЕНИЕ_ПОКАЗЫВАТЬ:
        предложения = random.sample(предложения, ЧТЕНИЕ_ПОКАЗЫВАТЬ)
    rows = []
    for i, п in enumerate(предложения, 1):
        # Озвучка: в базе файлы всеми голосами, на карточку — один наугад
        # (владелец, 21.11.2026). Пустая строка — 🔊 у строки не будет.
        звуки = [з for з in (п.get("sounds") or []) if з]
        rows.append({"marker": str(i), "rank": i,
                     "foreign": п.get("text", ""), "ru": "",
                     "ipa": п.get("tr", "") or "",
                     "sound": random.choice(звуки) if звуки else ""})
        # Перевод отдельной строкой и без номера: номер связывает её с
        # предложением выше, а повтор номера читался бы как шестой пример.
        rows.append({"marker": "", "rank": None,
                     "foreign": "", "ru": п.get("ru", ""), "ipa": ""})
    extra.append({"type": "label", "text": "📖 Примеры для чтения:",
                  "group": "reading"})
    extra.append({"type": "reading", "group": "reading", "rows": rows})


def _add_tag_groups(word: dict, extra: list, words_studied: int = 0) -> None:
    """Группы слов для совместного повторения — числительные, родственники, части тела.

    Показ выключается настройкой show_tags, как у огласовок и однокоренных:
    группа числительных это 21 строка, и кому-то она на карточке лишняя.

    Состав группы собран заранее (words/hebrew_tools/build_tag_groups.py) и лежит
    в самом слове, поэтому здесь только перекладывается в карточку: собирать его
    на каждый показ значило бы искать по всему словарю ради строки таблицы.

    В отличие от однокоренных группа НЕ обрезается по прогрессу. Однокоренные —
    про уже встреченное, а тег — про набор, который учат целиком: числовой ряд с
    дырами на месте непройденных чисел пользы не имеет.

    Тип свой, tag_group, а не общий extra: у таблицы четыре колонки вместо двух,
    и подмешивать её в двухколоночный разбор значило бы ломать его для всех.
    """
    for group in (word.get("tag_groups") or []):
        rows = group.get("rows") or []
        if not rows:
            continue
        extra.append({"type": "label", "text": group.get("label") or group.get("tag", ""),
                      "group": "tags"})
        # Отметка «пройдено» — по номеру в частотном списке: слова изучаются
        # по порядку, и всё, что дальше счётчика, человек ещё не видел. Клиент
        # такую строку гасит серым, чтобы в группе было видно, докуда дошли.
        # Считает сервер: правило одно на три клиента.
        marked = [dict(r, studied=(words_studied <= 0 or r.get("rank", 0) <= words_studied))
                  for r in rows]
        extra.append({"type": "tag_group", "group": "tags",
                      "tag": group.get("tag", ""),
                      "rows": marked})


def _add_hints(content: list, word: dict, uwd: dict, settings: dict) -> None:
    """Append hint content items for each enabled hint type that has a value."""
    for ht in HINT_ORDER:
        if not settings.get(HINT_SETTINGS_MAP[ht], False):
            continue
        field = HINT_TYPE_MAP[ht][0]           # e.g. "hint_meaning"
        icon  = HINT_ICONS.get(ht, "💡")
        val   = (uwd.get(field) or "").strip() or (word.get(field) or "").strip()
        if val:
            content.append({"type": "hint", "text": f"{icon} {val}"})


# ── buttons ───────────────────────────────────────────────────────────────────

# Offline action semantics per button — the single source of truth for how an
# offline client (Android) interprets each button without any of its own rules.
#
#   reveal_answer      показать ответную сторону, ничего не записывать
#   reveal_question    вернуться к вопросу (reconsider)
#   record_and_reveal  записать оценку и показать ответ, НЕ листать дальше
#   submit             записать оценку и перейти к следующему слову
#   advance            только перейти дальше, оценка уже записана
#
#   offline_rating: оценка для record_and_reveal и submit (иначе отсутствует)
#
# Пара know -> rate повторяет онлайн: know_word() показывает результат без
# перехода, а rate_word("know") затем листает и НЕ начисляет повторно. Если
# офлайн пометить know как submit, ответная карточка не покажется вовсе —
# пользователь увидит, что его перебрасывает сразу на следующее слово.
def _offline(effect: str, rating: str = None) -> Dict[str, Any]:
    d = {"offline_effect": effect}
    if rating is not None:
        d["offline_rating"] = rating
    return d


def _skip_button(is_skipped: bool) -> Dict[str, Any]:
    return {
        "id": "toggle_skip",
        "text": "⏩ Не пропускать" if is_skipped else "⏩ Пропускать",
        "style": "outline-secondary",
        **_offline("submit", "skip"),
    }


def _buttons_before(is_skipped: bool, show_skip: bool = True) -> List[Dict[str, Any]]:
    """
    Вопросная сторона: только «знаю» и «не знаю».

    «Пропускать» здесь не место. Решение исключить слово принимают, УВИДЕВ его
    целиком — с переводом и произношением, — а на вопросной стороне перевода нет.
    Кнопка там же путала: она появлялась на одних словах и не появлялась на
    других (пик-режим включается случайно), и это выглядело как зависимость от
    прошлого ответа. Теперь она живёт на экране ответа и всегда.

    show_skip остаётся в сигнатуре: вызывающий код общий с _buttons_after, и
    выкидывать параметр ради двух строк значило бы разводить их сигнатуры.
    """
    return [
        {"id": "know", "text": "✅ Знаю", "style": "success", **_offline("record_and_reveal", "know")},
        {"id": "show_answer", "text": "❓ Не знаю", "style": "outline-danger", **_offline("reveal_answer")},
    ]


def _buttons_pick(is_skipped: bool, show_skip: bool = True) -> List[Dict[str, Any]]:
    """
    Кнопки вопросной стороны в пик-режиме.

    Сами варианты лежат в pick_options — здесь только «не знаю» и, если включена
    настройка, «Пропускать».

    id=pick_dont_know, а не show_answer: это pick_answer с
    selected_word_id="dont_know", то есть ответ ЗАСЧИТЫВАЕТСЯ как незнание, а
    клиент дополнительно показывает баннер из pick_answer_result. Обычный
    show_answer ничего не записывает — перепутав их, клиент потерял бы оценку.
    """
    return [{"id": "pick_dont_know", "text": "❓ Не знаю", "style": "outline-secondary",
             **_offline("record_and_reveal", "dont_know")}]


def _buttons_after(is_skipped: bool, score_changed: bool, show_skip: bool = True,
                   ban_distractor_id: str = None) -> List[Dict[str, Any]]:
    """
    Ответная сторона: переход дальше, «Пропускать» и — в пик-режиме — запрет
    комбинации.

    Запрет показывается, только когда есть ЧТО запрещать: конкретный вариант,
    который сбил с толку. После верного ответа такого варианта нет, и после
    «не знаю» тоже — там учащегося никто не путал.
    """
    skip_btn = _skip_button(is_skipped)
    ban_btn = ({"id": "ban_pair", "text": "🚫 Не показывать такую комбинацию",
                "style": "outline-warning", "bad_word_id": ban_distractor_id}
               if ban_distractor_id else None)
    if score_changed:
        # Оценка уже записана кнопкой know — здесь только переход, иначе
        # офлайн запишет результат дважды.
        btns = [{"id": "rate", "text": "✅ К следующему слову", "style": "success",
                 "rating": "know", **_offline("advance")}]
        # «Ой, все-таки не знаю» показываем всегда, когда слово засчитано знакомым,
        # включая верный ответ в пик-режиме. Раньше там кнопку прятали, и отменить
        # угаданный вариант было нечем: слово уходило как выученное и интервал
        # повторения растягивался. В режиме выбора из N вариантов угадать легко,
        # так что возможность отменить нужна там даже больше, чем при обычном вводе.
        # offline_rating здесь — поправка к уже записанному «знаю»: без сети
        # отменить оценку можно только дописав в очередь более поздний ответ,
        # и сервер применит последний по времени. Действие осталось прежним
        # (reveal_question), чтобы приложения старых версий не потеряли кнопку.
        btns.append({"id": "reconsider", "text": "❌ Ой, все-таки не знаю",
                     "style": "outline-danger", **_offline("reveal_question", "dont_know")})
        if show_skip:
            btns.append(skip_btn)
        if ban_btn:
            btns.append(ban_btn)
        return btns
    btns = [{"id": "rate", "text": "➡️ Дальше", "style": "success",
             "rating": "dont_know", **_offline("submit", "dont_know")}]
    if show_skip:
        btns.append(skip_btn)
    if ban_btn:
        btns.append(ban_btn)
    return btns


# ── badge ─────────────────────────────────────────────────────────────────────

_МЕСЯЦЫ = ("янв", "фев", "мар", "апр", "май", "июн",
           "июл", "авг", "сен", "окт", "ноя", "дек")


def _short_date(d: str) -> str:
    """«2026-12-07…» → «дек-07»: без года (владелец, 06.12.2026) и с месяцем
    словом (владелец, 07.12.2026: «сделать в формате дек-12»)."""
    m = re.match(r"\d{4}-(\d{2})-(\d{2})", d or "")
    if not m or not 1 <= int(m.group(1)) <= 12:
        return d or ""
    return f"{_МЕСЯЦЫ[int(m.group(1)) - 1]}-{m.group(2)}"


def _score_badge(score: int, interval: int, next_check_date: str,
                 new_interval: Optional[int] = None, new_next_date: str = "",
                 new_score: int = None) -> Dict[str, Any]:
    if score == 1:
        badge: Dict[str, Any] = {
            # Число дней — всегда, и 0 тоже (владелец, 05.12.2026: «надо не
            # просто знал, а сколько дней было раньше»).
            "text": f"✓ знал · {interval}д",
            "variant": "success",
            "next_date": _short_date(next_check_date),
        }
    elif score == 0:
        # После ответа и здесь прежний период (владелец, 05.12.2026: «плашка
        # предыдущего срока неправильная — показывает новый срок»), но не 0:
        # «из первой плашки не знал убрать 0 дней — это и так понятно; если
        # знал — то оставить» (владелец, 06.12.2026). До ответа — без числа.
        с_днями = new_interval is not None and interval
        badge = {"text": f"✗ не знал · {interval}д" if с_днями else "✗ не знал",
                 "variant": "danger", "next_date": ""}
    else:
        badge = {"text": "новое", "variant": "secondary", "next_date": ""}
    # Интервал 0 («снова сегодня») — тоже результат, плашку показываем.
    if new_interval is not None and new_next_date:
        badge["new_interval"] = new_interval
        badge["new_next_date"] = _short_date(new_next_date)
        badge["new_variant"] = (
            "success" if new_score == 1 else
            "danger" if new_score == 0 else
            "secondary"
        )
    return badge


# ── sounds ────────────────────────────────────────────────────────────────────

def _parse_sound_urls(word: dict) -> List[str]:
    raw = (word or {}).get("sounds")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, str):
            data = json.loads(data)
        return [data[k] for k in sorted(data.keys()) if data[k]]
    except Exception:
        return []
