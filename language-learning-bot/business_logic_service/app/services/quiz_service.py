"""
Quiz (pick-mode) service.

Generates multiple-choice options for the current word.
The user sees a "source" (determined by show_mode) and must pick the correct
"target" from N+1 options (1 correct + N distractors).

Probability weighting:
  p(word_number) ∝ 1/word_number, with a floor so the ratio between the
  most-probable and least-probable word never exceeds PROB_MAX_RATIO.
  This makes high-frequency words (low numbers) more likely as distractors
  while still keeping lower-frequency words reachable.

  Boost: words the user answered incorrectly (score=0 in user_word_data) get
  a probability boost equal to the maximum weight (i.e. weight of word #1).
  NOTE: boost applies only for words already in the session batch (whose
  user_word_data is loaded). Cross-batch boost is a future improvement.
"""

import random
import math
import re
import json
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple
from app.logger import setup_logger
from app.services.card_builder import primary_meaning

logger = setup_logger(__name__)

PROB_MAX_RATIO = 20  # max(weight) / min(weight) cap

# Modalities that can be used as quiz source / target
MODALITIES = ["translation", "foreign", "transcription", "sound"]

# Combinations that make the answer trivially obvious (the sound IS the transcription),
# so they are never generated as a (show_mode, target_modality) pair — in either direction.
FORBIDDEN_QUIZ_PAIRS = {("sound", "transcription"), ("transcription", "sound")}


def _unit_count(text: str) -> int:
    """
    Count the meaningful units in a text for word-count filtering.
    For CJK text (Chinese characters, no spaces) each character is one syllable,
    so we count characters. For all other text we count whitespace-separated words.
    """
    if any('一' <= c <= '鿿' for c in text):
        return len(text)
    return len(text.split())


def _is_cjk(text: str) -> bool:
    """Иероглифика: только там число единиц ответа предсказуемо по вопросу."""
    return any('一' <= c <= '\u9fff' for c in (text or ""))


def _letter_count(text: str) -> int:
    """Число букв: без огласовок, знаков ударения и долготы, скобок и пробелов.

    Огласовки иврита после NFD — отдельные знаки (категория Mn), ˈ и ː —
    модификаторы (Lm); ни то ни другое длину слова для глаза не меняет.
    """
    return sum(1 for c in unicodedata.normalize("NFD", text or "")
               if unicodedata.category(c) in ("Lu", "Ll", "Lo"))


def _letter_windows(letters: int) -> List[int]:
    """Допуски по числу букв, от узкого к широкому.

    Владелец (03.12.2026, снимок: לה, של, עם, לגבי, עדיין): «делали фильтр,
    чтобы в пик-режиме количество букв в вариантах хотя бы примерно
    совпадало». Делали — но по числу СЛОВ, и для иврита он не срабатывал
    ни разу (см. apply_word_count_filter). Длинный вариант среди коротких
    выдаёт себя сам: угадывают по виду кнопки, а не по слову.

    Сначала берём близкие по длине, недобор добираем из пошире — и лишь
    потом из любых, чтобы кнопок не стало меньше, чем просили.
    """
    узкий = max(1, round(letters * 0.2))
    широкий = max(узкий + 1, round(letters * 0.4))
    return [узкий, широкий]


def _strip_tones(text: str) -> str:
    """Remove combining diacritical marks (tone marks) from pinyin/transcription text."""
    return ''.join(
        c for c in unicodedata.normalize('NFD', text)
        if unicodedata.category(c) != 'Mn'
    )


def _shared_unit_set(correct_text: str, target_modality: str) -> Set[str]:
    """
    Returns the set of 'units' from the correct answer used to boost distractors
    that share parts with the correct answer (making the question harder).
    - foreign + CJK: individual characters (e.g. {'结', '构'} for '结构')
    - transcription: tone-stripped syllables (e.g. {'jie', 'gou'} for '[jié gòu]')
    - other modalities: empty set (no boost)
    """
    if target_modality == "foreign":
        if any('一' <= c <= '鿿' for c in correct_text):
            return set(correct_text)
    elif target_modality == "transcription":
        stripped = _strip_tones(correct_text.lower())
        cleaned = stripped.replace('[', '').replace(']', '').strip()
        return {s for s in cleaned.split() if s}
    return set()


def _shares_units(text: str, correct_units: Set[str], target_modality: str) -> bool:
    """True if text shares at least one unit (char or syllable) with correct_units."""
    if not correct_units:
        return False
    if target_modality == "foreign":
        return any(c in correct_units for c in text)
    if target_modality == "transcription":
        stripped = _strip_tones(text.lower())
        cleaned = stripped.replace('[', '').replace(']', '').strip()
        return bool({s for s in cleaned.split() if s} & correct_units)
    return False


def meanings_of(translation: str) -> Set[str]:
    """
    Значения перевода по отдельности — чтобы не предлагать синонимы вариантами.

    Жалоба владельца: «слово 101, в пик-режиме кажется выбрал правильное, но
    ответ не принят — либо ошибка, либо два слова очень похожих».

    Так и было: 35 כָּאן «здесь, тут (чаще на письме)» и 101 פֹּה «здесь, тут
    (чаще в речи)». Отвлекающие отсеивались по совпадению ПОКАЗАННОГО текста, а
    тексты у них разные — и на иврите, и в переводе (уточнение в скобках
    различается). Для алгоритма прекрасная пара, для человека — подбрасывание
    монеты: оба слова значат «здесь», а по какому из них спрашивают, из вопроса
    не видно.

    Поэтому сравниваем не показанный текст, а смысл: уточнения в скобках
    убираем, перечисление разбиваем. Пересеклись — значит, у вопроса два верных
    ответа, и такой вариант предлагать нельзя.
    """
    text = primary_meaning(translation or "")
    text = re.sub(r"\([^)]*\)", " ", text)
    return {part.strip().lower() for part in re.split(r"[;,]", text) if part.strip()}


def interchangeable_tags(word: Dict[str, Any]) -> Set[str]:
    """
    Теги, участники которых годятся друг за друга как ответ.

    Зачем отдельно от совпадения значений. meanings_of сравнивает перевод
    дословно и ловит «как» против «как, подобно». Но владелец ошибся на слове
    51 נָכוֹן «верно, правильно», а среди вариантов стояло 451 צוֹדֵק «прав» —
    дословно не пересекается, по смыслу подходит. Механически такую пару не
    вывести: это разные русские слова.

    Зато человек уже свёл их в тег «верно и ясно» и расписал оттенки в
    примечании. Пометка «взаимозаменяемы» у тега говорит: участники этой
    группы — ответы друг за друга, в варианты их подставлять нельзя.

    Помечен НЕ всякий тег, и это главное. Теги в основном тематические
    («размер», «части тела», «вопросительные слова») и приставочные
    («приставка ה» — 1144 слова). Их участники как раз лучшие отвлекающие:
    близкие по теме, но разные по смыслу. Отсеивать по любому общему тегу
    значило бы выхолостить пик-режим.
    """
    return {t.get("tag") for t in (word.get("tags") or [])
            if isinstance(t, dict) and t.get("взаимозаменяемы") and t.get("tag")}


def _collect_distractors(
    candidates: List[Dict],
    correct_id: str,
    correct_text: str,
    forbidden_ids: Set[str],
    n: int,
    target_modality: str,
    correct_units: Set[str],
    correct_meanings: Set[str],
    correct_tags: Optional[Set[str]] = None,
    unit_count_filter: Optional[int] = None,
    letters_window: Optional[Tuple[int, int]] = None,
    units_modality: Optional[str] = None,
) -> List[Dict]:
    """
    Collect up to n distractors from candidates, preferring those that share
    units (chars/syllables) with the correct answer to produce harder questions.
    Shared-unit candidates appear first; others fill remaining slots.
    Optionally filters by unit count.
    """
    shared: List[Dict] = []
    other: List[Dict] = []
    for c in candidates:
        cid = str(c.get("_id") or c.get("id") or "")
        if cid == correct_id or cid in forbidden_ids:
            continue
        text = _get_text_for_modality(c, target_modality)
        if not text or text == correct_text:
            continue
        # Синоним — не отвлекающий: у вопроса стало бы два верных ответа.
        # Текста это не видно, когда показывают не перевод, а само слово.
        if correct_meanings and meanings_of(c.get("translation") or "") & correct_meanings:
            continue
        # Человек назвал эти слова ответами друг за друга — см.
        # interchangeable_tags. Дословно они не совпадают, и предыдущая
        # проверка их пропускает.
        if correct_tags and interchangeable_tags(c) & correct_tags:
            continue
        if unit_count_filter is not None:
            # Звук не посчитать по ссылкам на файлы — слоги считаем по
            # иероглифам слова (units_modality="foreign").
            units_text = (_get_text_for_modality(c, units_modality) or ""
                          if units_modality else text)
            if _unit_count(units_text) != unit_count_filter:
                continue
        if letters_window is not None:
            букв, допуск = letters_window
            if abs(_letter_count(text) - букв) > допуск:
                continue
        entry = {"word_id": cid, "target_text": text, "is_correct": False}
        if _shares_units(text, correct_units, target_modality):
            shared.append(entry)
        else:
            other.append(entry)
        if len(shared) + len(other) >= n * 4:
            break
    return (shared + other)[:n]


def _weighted_sample(word_numbers: List[int], count: int, exclude: int) -> List[int]:
    """
    Sample `count` unique word numbers from `word_numbers` (excluding `exclude`),
    using weights inversely proportional to log10(word_number).
    Ratio between word #1 and word #1000 is ~4x (log10 scale:
    1→×1, 10→×2, 100→×3, 1000→×4), much flatter than the old 1/n formula.
    """
    # Повторы в пуле — это способ поднять вероятность (boosted_pool дублирует
    # нужные номера PROB_MAX_RATIO-1 раз). Но выборка идёт БЕЗ повторений, а из
    # remaining удалялся выбранный ИНДЕКС, а не значение: остальные копии того
    # же номера оставались, и он мог выпасть снова. Дистракторы дублировались,
    # и их получалось меньше запрошенного. Сворачиваем повторы в вес.
    counts: Dict[int, int] = {}
    for n in word_numbers:
        if n != exclude:
            counts[n] = counts.get(n, 0) + 1
    pool = list(counts)
    if not pool:
        return []
    count = min(count, len(pool))

    raw = [counts[n] / (math.log10(n) + 1) for n in pool]
    max_w = max(raw)
    floor_w = max_w / PROB_MAX_RATIO
    weights = [max(w, floor_w) for w in raw]

    # random.choices allows repeats — use without-replacement loop
    chosen: List[int] = []
    remaining = list(zip(pool, weights))
    for _ in range(count):
        if not remaining:
            break
        nums, wts = zip(*remaining)
        idx = random.choices(range(len(nums)), weights=wts, k=1)[0]
        chosen.append(nums[idx])
        remaining = [r for i, r in enumerate(remaining) if i != idx]
    return chosen


def _get_text_for_modality(word: Dict[str, Any], modality: str) -> Optional[str]:
    """Extract the display text for a given modality from a word dict."""
    if modality == "translation":
        # Вариант ответа — только основное значение. Полный перевод у омографов
        # содержит вторую огласовку, и кнопка выдала бы ответ.
        from app.services.card_builder import primary_meaning
        return primary_meaning(word.get("translation") or "") or None
    if modality == "foreign":
        return (word.get("word_foreign") or "").strip() or None
    if modality == "transcription":
        t = (word.get("transcription") or "").strip()
        return f"[{t}]" if t else None
    if modality == "sound":
        raw = word.get("sounds")
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if isinstance(data, str):
                data = json.loads(data)
            urls = [data[k] for k in sorted(data.keys()) if data[k]]
            # Return ALL sound variants (pipe-separated) so the quiz option can
            # offer a single "play all" button. Options are matched by word_id,
            # not by this text, so joining is safe.
            return "|".join(urls) if urls else None
        except Exception:
            return None
    return None


def _choose_target_modality(show_mode: str, settings: Dict[str, Any]) -> str:
    """
    Pick a target modality different from show_mode, from the enabled pool.
    Pool: always [translation, foreign]; add transcription / sound when enabled.
    """
    pool = ["translation", "foreign"]
    if settings.get("random_transcription", True):
        pool.append("transcription")
    if settings.get("random_sound", True) and settings.get("show_sounds", True):
        pool.append("sound")

    def _ok(m: str) -> bool:
        return m != show_mode and (show_mode, m) not in FORBIDDEN_QUIZ_PAIRS

    candidates = [m for m in pool if _ok(m)]
    if not candidates:
        # fallback: any modality that's allowed and different from show_mode
        candidates = [m for m in MODALITIES if _ok(m)]
    if not candidates:
        # last resort: anything different from show_mode (should never happen)
        candidates = [m for m in MODALITIES if m != show_mode]
    return random.choice(candidates)


async def generate_quiz_options(
    session: Dict[str, Any],
    word: Dict[str, Any],
    api_client,
) -> Optional[Dict[str, Any]]:
    """
    Generate quiz options for the current word.

    Returns a dict:
      {
        "target_modality": str,
        "options": [
          {"word_id": str, "target_text": str, "is_correct": bool},
          ...
        ]
      }
    or None if quiz mode is not possible (not enough words, no valid target text, etc.).
    """
    settings = session.get("settings", {})
    words_studied = session.get("words_studied", 0)
    # Настройка подписана «Вариантов в режиме выбора» и означает столько,
    # сколько кнопок увидит человек. Правильный ответ — одна из них, поэтому
    # отвлекающих на один меньше. Раньше настройка бралась как число
    # отвлекающих, и при «5» на экране выходило шесть кнопок.
    n_options = max(2, int(settings.get("quiz_options_count", 3)))
    n_distractors = n_options - 1
    language_id = session.get("language_id", "")
    show_mode = session.get("show_mode", "foreign")
    current_word_number = (word or {}).get("word_number", 0)

    # Need at least 1 distractor
    if words_studied < 2:
        logger.info("quiz: not enough studied words, skipping pick mode")
        return None

    target_modality = _choose_target_modality(show_mode, settings)

    # Correct answer text
    correct_text = _get_text_for_modality(word, target_modality)
    if not correct_text:
        logger.info(f"quiz: no text for target_modality={target_modality} on current word")
        return None

    correct_id = str(word.get("_id") or word.get("id") or word.get("word_id") or "")
    forbidden_ids = set((word.get("user_word_data") or {}).get("forbidden_quiz_pairs") or [])

    # Фильтр по числу единиц осмыслен только там, где длина ответа предсказуема
    # по вопросу. Это китайский: иероглиф — слог, и «你好» из двух знаков имеет
    # ровно двухсложную транскрипцию. Не зная слова, можно посчитать и угадать.
    #
    # Для алфавитных языков такого соответствия нет. У иврита в словаре на 9995
    # слов НИ ОДНОГО многословного написания или транскрипции — фильтр там
    # просто не срабатывает ни разу. Зато переводов из нескольких слов 71%, и
    # пока условие смотрело на модальность ВОПРОСА, фильтр применялся к
    # вариантам-переводам: отвлекающие подбирались по числу русских слов —
    # признаку, который ничего не выдаёт, — и вместо пяти вариантов человек
    # получал четыре.
    #
    # Поэтому проверяем не модальность, а само свойство: считаются ли единицы
    # посимвольно, то есть иероглифика ли это.
    #
    # Иероглифика ли — смотрим по САМОМУ СЛОВУ, а не по тексту ответа. Владелец
    # (05.12.2026, 自己 и варианты [yòu] [zì jǐ] [zhǒng] [zhe] [dàn]): «делали
    # проверку на одинаковое число слов и букв — почему опять разные». Ответ-
    # транскрипция «[zì jǐ]» написан латиницей, и по нему китайский сходил за
    # алфавитный язык: число слогов не сравнивалось вовсе, а фильтр по буквам
    # пропускал односложные (zi ji — 4 буквы, zhong — 5).
    иероглифика = _is_cjk((word or {}).get("word_foreign") or "") or _is_cjk(correct_text)
    #
    # Варианты-звуки тоже: владелец (14.12.2026, 国家 и пять вариантов
    # «по 1 слову, а в вопросе — из 2»). Односложный звук против двусложного
    # отличается на слух сразу. Слоги звука считаем по иероглифам слова.
    apply_word_count_filter = (target_modality in ("foreign", "transcription", "sound")
                               and иероглифика)
    units_modality = "foreign" if target_modality == "sound" else None
    units_text = (_get_text_for_modality(word, "foreign") or ""
                  if units_modality else correct_text)
    correct_word_count = _unit_count(units_text) if apply_word_count_filter else 0
    # Для алфавитных языков вместо числа слогов сравниваем число букв.
    apply_letter_filter = (target_modality in ("foreign", "transcription")
                           and not иероглифика)
    correct_letters = _letter_count(correct_text) if apply_letter_filter else 0

    # Shared-unit boost: prefer distractors sharing chars (CJK) or syllables (transcription)
    # with the correct answer — produces harder, more plausible questions.
    correct_units = _shared_unit_set(correct_text, target_modality)

    # Boost: words in the current session batch that have score=0 get high weight
    session_words = session.get("words", [])
    boosted_numbers = {
        w.get("word_number")
        for w in session_words
        if w.get("word_number") and
        ((w.get("user_word_data") or {}).get("score") == 0)
    }

    # Generate candidate word numbers using weighted sampling.
    # Fetch more candidates when unit-count filter or shared-unit boost is active.
    has_strict_filter = (apply_word_count_filter or bool(correct_letters)
                         or bool(correct_units))
    fetch_multiplier = 12 if has_strict_filter else 4
    fetch_n = min(n_distractors * fetch_multiplier, words_studied - 1)
    fetch_n = max(fetch_n, n_distractors + 1)

    all_numbers = list(range(1, words_studied + 1))
    # Apply boost: duplicate boosted numbers proportionally (simple approach)
    boosted_pool = all_numbers + [n for n in boosted_numbers if 1 <= n <= words_studied] * (PROB_MAX_RATIO - 1)
    candidate_numbers = _weighted_sample(boosted_pool, fetch_n, current_word_number)

    if not candidate_numbers:
        return None

    # Batch-fetch candidate words from backend
    resp = await api_client.get_words_by_numbers_for_quiz(language_id, candidate_numbers)
    if not resp or not resp.get("success") or not resp.get("result"):
        logger.warning("quiz: failed to fetch distractor words")
        return None

    candidates = resp["result"]

    # Augment with targeted same-unit-count candidates from backend index.
    # This guarantees same-count distractors even for rare multi-char words.
    if apply_word_count_filter:
        unit_resp = await api_client.get_words_by_unit_count(
            language_id, units_modality or target_modality, correct_word_count, words_studied,
            limit=n_distractors * 4,
        )
        if unit_resp and unit_resp.get("success") and unit_resp.get("result"):
            seen_ids = {str(c.get("_id") or c.get("id") or "") for c in candidates}
            for w in unit_resp["result"]:
                wid = str(w.get("_id") or w.get("id") or w.get("word_id") or "")
                if wid not in seen_ids:
                    candidates.append(w)
                    seen_ids.add(wid)

    correct_meanings = meanings_of(word.get("translation") or "")
    correct_tags = interchangeable_tags(word)
    # Шаги от строгого к свободному. Недобор добирается следующим шагом, а
    # уже взятые остаются: так самые похожие по длине идут первыми. Раньше
    # добор только для китайского и целиком заменял отобранное. И ещё раньше
    # он шёл лишь при падении ниже половины: три отвлекающих из пяти
    # считались достаточными, и человек молча получал меньше кнопок.
    шаги: List[Dict[str, Any]] = []
    if apply_word_count_filter:
        шаги.append({"unit_count_filter": correct_word_count,
                     "units_modality": units_modality})
    if correct_letters:
        шаги.extend({"letters_window": (correct_letters, д)}
                    for д in _letter_windows(correct_letters))
    шаги.append({})

    distractors: List[Dict] = []
    for шаг in шаги:
        взяты = {d["word_id"] for d in distractors}
        тексты = {d["target_text"] for d in distractors}
        for d in _collect_distractors(
            candidates, correct_id, correct_text, forbidden_ids,
            # С запасом на уже взятых: иначе шаг вернёт их же и ничего нового.
            n_distractors + len(distractors), target_modality, correct_units,
            correct_meanings, correct_tags=correct_tags, **шаг,
        ):
            if len(distractors) >= n_distractors:
                break
            if d["word_id"] in взяты or d["target_text"] in тексты:
                continue
            distractors.append(d)
            взяты.add(d["word_id"])
            тексты.add(d["target_text"])
        if len(distractors) >= n_distractors:
            break
        if шаг:
            logger.info(f"quiz: шаг {шаг} дал {len(distractors)} из "
                        f"{n_distractors} отвлекающих, добираем шире")

    if not distractors:
        logger.info("quiz: no valid distractors found")
        return None

    options = [{"word_id": correct_id, "target_text": correct_text, "is_correct": True}] + distractors
    random.shuffle(options)

    return {"target_modality": target_modality, "options": options}
