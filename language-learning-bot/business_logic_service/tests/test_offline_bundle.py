"""
Tests for the offline caching support in BLS:
- build_bundle: pre-renders both card sides and must NOT clobber the user's
  active online session (register=False snapshot).
- apply_results_batch: validates events, applies valid ones, idempotent by event_id.

Pure logic — mock api_client, no HTTP, no DB.
"""

import pytest
from unittest.mock import AsyncMock

from app.services import session_service
from app.services.session_service import (
    build_bundle, apply_results_batch, start_session, get_session,
)


def make_word(number: int, word_id: str = None) -> dict:
    return {
        "_id": word_id or f"word-{number}",
        "word_number": number,
        "word_foreign": f"word{number}",
        "translation": f"слово{number}",
        "transcription": f"[w{number}]",
        "language_id": "lang1",
        "sounds": None,
    }


def make_mock_api(words: list = None, settings: dict = None) -> AsyncMock:
    words = words or [make_word(i) for i in range(1, 4)]
    api = AsyncMock()
    api.get_user_language_settings.return_value = {"success": True, "result": settings or {}}
    api.get_study_words.return_value = {"success": True, "result": words}
    api.get_user_word_data.return_value = {"success": True, "result": None}
    uwd = {"score": 1, "check_interval": 1, "next_check_date": "2026-05-21", "is_skipped": False}
    api.create_user_word_data.return_value = {"success": True, "result": uwd}
    api.update_user_word_data.return_value = {"success": True, "result": uwd}
    api.get_user_progress.return_value = {
        "result": {"language_name_ru": "Иврит", "language_name_foreign": "עברית",
                   "words_studied": 5, "total_words": 10, "words_for_today": 3}
    }
    return api


# ── build_bundle ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_build_bundle_pre_renders_both_card_sides():
    api = make_mock_api(words=[make_word(i) for i in range(1, 4)], settings={"random_pick_mode": False})
    bundle = await build_bundle("u1", "lang1", api)
    assert bundle is not None
    assert len(bundle["words"]) == 3
    for unit in bundle["words"]:
        assert unit["word_id"]
        assert unit["card_front"]["show_answer"] is False
        assert unit["card_answer"]["show_answer"] is True
        assert "sounds" in unit
    assert bundle["total_words"] == 10
    assert bundle["words_for_today"] == 3


@pytest.mark.asyncio
async def test_build_bundle_advances_session_position_per_unit():
    """
    Regression: build_bundle rendered every card from the same non-advancing
    snapshot, so meta.session_pos was 1 on all of them and the Android offline
    screen showed "1 из N" for the whole session.
    """
    api = make_mock_api(words=[make_word(i) for i in range(1, 8)], settings={"random_pick_mode": False})
    bundle = await build_bundle("u1", "lang1", api)

    positions = [u["card_front"]["meta"]["session_pos"] for u in bundle["words"]]
    assert positions == list(range(1, len(bundle["words"]) + 1)), positions
    assert len(set(positions)) == len(positions), "session_pos must be unique per unit"

    # The answer side must agree with the question side for the same word.
    for unit in bundle["words"]:
        assert unit["card_answer"]["meta"]["session_pos"] == unit["card_front"]["meta"]["session_pos"]

    # word_number keeps coming from the word itself and must stay distinct too.
    numbers = [u["word_number"] for u in bundle["words"]]
    assert len(set(numbers)) == len(numbers)


@pytest.mark.asyncio
async def test_build_bundle_respects_limit():
    api = make_mock_api(words=[make_word(i) for i in range(1, 11)], settings={"random_pick_mode": False})
    bundle = await build_bundle("u1", "lang1", api, limit=4)
    assert len(bundle["words"]) == 4


class TestTakingBackAKnowWithoutNetwork:
    """
    «Ой, все-таки не знаю» без сети.

    Офлайн показывалась card_answer — ответная сторона ДО ответа, где этой
    кнопки нет: отменить засчитанное знакомым было нечем, слово уходило
    выученным, а интервал повторения растягивался. В партию добавлена третья
    карточка — ответная сторона ПОСЛЕ «Знаю».
    """

    async def _bundle(self):
        api = make_mock_api(words=[make_word(1)], settings={"random_pick_mode": False})
        return await build_bundle("u1", "lang1", api, limit=1)

    @pytest.mark.asyncio
    async def test_the_bundle_carries_the_card_shown_after_know(self):
        bundle = await self._bundle()
        unit = bundle["words"][0]
        assert "card_known" in unit, "в партии нет карточки ответа после «Знаю»"
        assert unit["card_known"]["show_answer"] is True

    @pytest.mark.asyncio
    async def test_that_card_offers_to_take_the_know_back(self):
        bundle = await self._bundle()
        buttons = {b["id"]: b for b in bundle["words"][0]["card_known"]["buttons"]}
        assert "reconsider" in buttons, f"нечем отменить «знаю»: {list(buttons)}"
        assert "все-таки не знаю" in buttons["reconsider"]["text"]

    @pytest.mark.asyncio
    async def test_taking_back_carries_the_corrected_rating(self):
        """
        Без сети отмена — это более поздний ответ в очереди: сервер применяет
        ответы по времени, и последний перекрывает прежний.
        """
        bundle = await self._bundle()
        reconsider = [b for b in bundle["words"][0]["card_known"]["buttons"]
                      if b["id"] == "reconsider"][0]
        assert reconsider["offline_rating"] == "dont_know"
        # Действие прежнее — приложения старых версий не потеряют кнопку.
        assert reconsider["offline_effect"] == "reveal_question"

    @pytest.mark.asyncio
    async def test_moving_on_from_that_card_does_not_record_anything(self):
        """Оценка уже записана кнопкой «Знаю» — иначе результат ушёл бы дважды."""
        bundle = await self._bundle()
        rate = [b for b in bundle["words"][0]["card_known"]["buttons"]
                if b["id"] == "rate"][0]
        assert rate["offline_effect"] == "advance"

    @pytest.mark.asyncio
    async def test_the_card_before_the_answer_is_unchanged(self):
        """card_answer остаётся такой, как была: её показывают до ответа."""
        bundle = await self._bundle()
        ids = [b["id"] for b in bundle["words"][0]["card_answer"]["buttons"]]
        assert "reconsider" not in ids


class TestBundleSizeIsTheUsersChoice:
    """
    Размер офлайн-партии — настройка человека: это про автономность, и знает о
    ней только он. На час в метро хватает сотни, на десять часов в самолёте нет.
    Границы нужны, чтобы один запрос не собирал полсловаря: сотня слов — это
    около полутора мегабайт карточек и почти двух мегабайт звуков.
    """

    def test_default_when_the_setting_is_not_set(self):
        assert session_service.bundle_size({}) == session_service.BATCH_SIZE
        assert session_service.bundle_size(None) == session_service.BATCH_SIZE

    def test_the_users_number_is_taken_as_is(self):
        assert session_service.bundle_size({"offline_bundle_size": 250}) == 250

    def test_nonsense_falls_back_to_the_default(self):
        for value in ("", None, "много", 0, -5):
            assert session_service.bundle_size(
                {"offline_bundle_size": value}) == session_service.BATCH_SIZE

    def test_a_number_written_as_text_still_works(self):
        assert session_service.bundle_size({"offline_bundle_size": "250"}) == 250

    def test_too_big_and_too_small_are_pulled_into_the_bounds(self):
        assert session_service.bundle_size(
            {"offline_bundle_size": 100000}) == session_service.MAX_BUNDLE_SIZE
        assert session_service.bundle_size(
            {"offline_bundle_size": 3}) == session_service.MIN_BUNDLE_SIZE

    @pytest.mark.asyncio
    async def test_the_bundle_is_built_to_the_users_size(self):
        api = make_mock_api(words=[make_word(i) for i in range(1, 51)],
                            settings={"offline_bundle_size": 20, "random_pick_mode": False})
        bundle = await build_bundle("u1", "lang1", api)
        assert len(bundle["words"]) == 20
        # И у бэкенда спрошено ровно столько же — лишнего не читаем.
        assert api.get_study_words.await_args.kwargs["limit"] == 20

    @pytest.mark.asyncio
    async def test_an_explicit_limit_still_wins(self):
        api = make_mock_api(words=[make_word(i) for i in range(1, 51)],
                            settings={"offline_bundle_size": 20, "random_pick_mode": False})
        bundle = await build_bundle("u1", "lang1", api, limit=5)
        assert len(bundle["words"]) == 5


@pytest.mark.asyncio
async def test_build_bundle_does_not_clobber_active_session():
    """A background prefetch must not disturb the user's active online session."""
    api = make_mock_api(words=[make_word(i) for i in range(1, 4)], settings={"random_pick_mode": False})
    active = await start_session("u_clobber", "lang1", api)  # registered
    active_id = active["session_id"]
    assert get_session("u_clobber", "lang1")["session_id"] == active_id

    await build_bundle("u_clobber", "lang1", api)

    still = get_session("u_clobber", "lang1")
    assert still is not None
    assert still["session_id"] == active_id, "bundle prefetch clobbered the active session"


# ── apply_results_batch ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_apply_results_batch_validation_ok_and_idempotency():
    session_service._processed_event_ids.clear()
    api = make_mock_api(settings={})
    events = [
        {"event_id": "e-empty", "word_id": "", "rating": "know", "ts": "001"},
        {"event_id": "e-badrate", "word_id": "word-1", "rating": "maybe", "ts": "002"},
        {"event_id": "e-ok", "word_id": "word-1", "rating": "know", "ts": "003"},
        {"event_id": "e-skip", "word_id": "word-2", "rating": "skip", "ts": "004"},
    ]
    res = await apply_results_batch("u1", "lang1", events, api)
    acks = {a["event_id"]: a["status"] for a in res["acks"]}
    assert acks["e-empty"] == "invalid"
    assert acks["e-badrate"] == "invalid"
    assert acks["e-ok"] == "ok"
    assert acks["e-skip"] == "ok"

    # Re-posting the same batch: previously-applied events come back as duplicates.
    res2 = await apply_results_batch("u1", "lang1", events, api)
    acks2 = {a["event_id"]: a["status"] for a in res2["acks"]}
    assert acks2["e-ok"] == "duplicate"
    assert acks2["e-skip"] == "duplicate"
    # Invalid events are never marked processed → still invalid on repost.
    assert acks2["e-empty"] == "invalid"
    assert acks2["e-badrate"] == "invalid"


@pytest.mark.asyncio
async def test_apply_results_batch_applies_in_timestamp_order():
    session_service._processed_event_ids.clear()
    api = make_mock_api(settings={})
    seen = []

    async def spy_get_user_word_data(user_id, word_id):
        seen.append(word_id)
        return {"success": True, "result": None}

    api.get_user_word_data.side_effect = spy_get_user_word_data
    # Deliberately out of order; must be applied by ts ascending.
    events = [
        {"event_id": "b", "word_id": "word-2", "rating": "know", "ts": "020"},
        {"event_id": "a", "word_id": "word-1", "rating": "know", "ts": "010"},
        {"event_id": "c", "word_id": "word-3", "rating": "know", "ts": "030"},
    ]
    await apply_results_batch("u1", "lang1", events, api)
    # update_word_score reads each word more than once; collapse consecutive
    # duplicates and assert the words were processed in ascending-ts order.
    ordered = [w for i, w in enumerate(seen) if i == 0 or w != seen[i - 1]]
    assert ordered == ["word-1", "word-2", "word-3"]

# ── большой плашки «Вы знали это слово» больше нет ───────────────────────────

@pytest.mark.asyncio
async def test_no_big_you_knew_it_notice_anywhere():
    """
    Ту же вещь говорит компактный бейдж в шапке — «знал · N дн.» либо «не знал».
    Большая плашка дублировала его и при этом онлайн не показывалась никогда:
    условие смотрело на значения ПОСЛЕ ответа, а «Не знаю» обнуляет их раньше,
    чем строится карточка. Видеть её можно было только офлайн, где карточка
    рисуется заранее, — то есть она жила как артефакт.
    """
    from app.services import session_service as ss
    from app.services.card_builder import build_card

    word = make_word(1)
    word["user_word_data"] = {"score": 1, "check_interval": 5, "is_skipped": False,
                              "next_check_date": "2026-08-14"}
    api = make_mock_api(words=[word], settings={"random_pick_mode": False})

    # Онлайн: оба перехода, обе стороны карточки.
    for action in (ss.show_answer_word, ss.know_word):
        session = await ss.start_session(f"u_no_notice_{action.__name__}", "lang1", api)
        await action(session, api)
        current = ss.get_current_word(session)
        for show_answer in (False, True):
            card = build_card(session, current, show_answer=show_answer)
            texts = [c["text"] for c in card["content"] if c["type"] == "notice"]
            assert not any("Вы знали это слово" in t for t in texts), (action.__name__, texts)

    # И в офлайн-партии.
    bundle = await build_bundle("u_no_notice_bundle", "lang1", api)
    for unit in bundle["words"]:
        for card in (unit["card_front"], unit["card_answer"]):
            texts = [c["text"] for c in card["content"] if c["type"] == "notice"]
            assert not any("Вы знали это слово" in t for t in texts), texts


@pytest.mark.asyncio
async def test_the_compact_badge_still_carries_the_interval():
    """Контроль: то, ради чего плашку убрали, обязано остаться на месте."""
    from app.services import session_service as ss
    from app.services.card_builder import build_card

    word = make_word(1)
    word["user_word_data"] = {"score": 1, "check_interval": 5, "is_skipped": False,
                              "next_check_date": "2026-08-14"}
    api = make_mock_api(words=[word], settings={"random_pick_mode": False})
    session = await ss.start_session("u_badge_small", "lang1", api)
    await ss.show_answer_word(session, api)

    card = build_card(session, ss.get_current_word(session), show_answer=True)
    badge = card["meta"]["score_badge"]
    assert badge, card["meta"]
    assert "5" in str(badge), badge

# ── возврат в онлайн после офлайна ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_online_session_resumes_where_offline_left_off():
    """
    Пачка офлайн-результатов записывала оценки и не трогала сессию — та стояла
    на слове, где пропала сеть. Вернувшись в онлайн, человек попадал назад и
    заново проходил всё, что уже сделал офлайн.
    """
    from app.services import session_service as ss

    words = [make_word(i) for i in range(1, 5)]
    api = make_mock_api(words=words, settings={"random_pick_mode": False})
    session = await ss.start_session("u_resume", "lang1", api)
    assert session["current_index"] == 0

    # Офлайн ответили на первые два слова партии.
    events = [
        {"event_id": "e1", "word_id": "word-1", "rating": "know", "ts": "2026-08-15T10:00:00"},
        {"event_id": "e2", "word_id": "word-2", "rating": "dont_know", "ts": "2026-08-15T10:01:00"},
    ]
    await ss.apply_results_batch("u_resume", "lang1", events, api)

    assert session["current_index"] == 2, "сессия осталась на пройденном слове"
    assert session["correct_count"] == 1
    assert session["incorrect_count"] == 1
    assert session["result_history"] == ["know", "dont_know"]
    current = ss.get_current_word(session)
    assert str(current["_id"]) == "word-3", "вернулись не на то слово"


@pytest.mark.asyncio
async def test_advance_stops_at_the_first_unanswered_word():
    """
    Сдвигаем до первого слова, которого нет среди отвеченных, а не на N шагов:
    порядок в партии свой, и слепой сдвиг перескочил бы через непройденное.
    """
    from app.services import session_service as ss

    words = [make_word(i) for i in range(1, 5)]
    api = make_mock_api(words=words, settings={"random_pick_mode": False})
    session = await ss.start_session("u_gap", "lang1", api)

    # Отвечено первое и ТРЕТЬЕ — второе пропущено.
    events = [
        {"event_id": "g1", "word_id": "word-1", "rating": "know", "ts": "2026-08-15T10:00:00"},
        {"event_id": "g3", "word_id": "word-3", "rating": "know", "ts": "2026-08-15T10:02:00"},
    ]
    await ss.apply_results_batch("u_gap", "lang1", events, api)

    assert session["current_index"] == 1, "перескочили через неотвеченное слово"
    assert str(ss.get_current_word(session)["_id"]) == "word-2"


@pytest.mark.asyncio
async def test_a_batch_does_not_make_a_stale_session_fresh():
    """
    Владелец 16.12.2026: утром не было плашки «сессия устарела». Телефон
    отправляет накопленное до запроса сессии, а пачка ставила отметку
    активности — и вчерашняя сессия переставала считаться устаревшей.
    """
    from datetime import datetime, timedelta
    from app.services import session_service as ss

    api = make_mock_api(words=[make_word(i) for i in range(1, 4)], settings={"random_pick_mode": False})
    session = await ss.start_session("u_stale", "lang1", api)
    session["last_activity_at"] = (datetime.utcnow() - timedelta(days=1)).isoformat()
    assert ss.is_session_expired(session)
    await ss.apply_results_batch("u_stale", "lang1", [
        {"event_id": "st1", "word_id": "word-1", "rating": "know", "ts": "2026-12-16T05:00:00"},
    ], api)
    assert ss.is_session_expired(session), "пачка освежила устаревшую сессию"


@pytest.mark.asyncio
async def test_batch_without_an_active_session_is_harmless():
    """Пачка может прийти, когда сессии уже нет — это не повод падать."""
    from app.services import session_service as ss

    api = make_mock_api(words=[make_word(1)], settings={})
    res = await ss.apply_results_batch("u_nosession", "lang1", [
        {"event_id": "n1", "word_id": "word-1", "rating": "know", "ts": "2026-08-15T10:00:00"},
    ], api)
    assert res["acks"][0]["status"] == "ok"



# ── плашки ответных карточек партии ──────────────────────────────────────────

class TestBundleAnswerBadgesShowTheResult:
    """Ответные карточки партии рисуются заранее, до ответа. Плашки на них
    обязаны показывать результат ответа, а не состояние слова до него: после
    «Неверно» висело зелёное «знал · 16д», после «Правильно» — прежние 4д."""

    async def _unit(self, interval: int):
        word = make_word(1)
        word["user_word_data"] = {"score": 1, "check_interval": interval,
                                  "is_skipped": False,
                                  "next_check_date": "2020-01-01T00:00:00"}
        api = make_mock_api(words=[word], settings={"random_pick_mode": False})
        bundle = await build_bundle("u_badges", "lang1", api, limit=1)
        return bundle["words"][0]

    @pytest.mark.asyncio
    async def test_wrong_answer_keeps_the_old_state_first_and_red_second(self):
        # «Было — стало» (владелец, 06.12.2026): первая — до ответа.
        badge = (await self._unit(16))["card_answer"]["meta"]["score_badge"]
        assert badge["text"] == "✓ знал · 16д"
        assert badge["variant"] == "success"
        assert badge["new_interval"] == 0
        assert badge["new_variant"] == "danger"

    @pytest.mark.asyncio
    async def test_right_answer_doubles_the_interval(self):
        # Первая плашка — прежний период, вторая — новый (владелец 03.12.2026:
        # «должна быть одна со старым периодом повторения, другая с новым»).
        badge = (await self._unit(4))["card_known"]["meta"]["score_badge"]
        assert badge["text"] == "✓ знал · 4д"
        assert badge["new_interval"] == 8
        assert badge["new_variant"] == "success"

    @pytest.mark.asyncio
    async def test_front_card_keeps_the_state_before_answer(self):
        badge = (await self._unit(4))["card_front"]["meta"]["score_badge"]
        assert badge["text"] == "✓ знал · 4д"
        assert "new_interval" not in badge
