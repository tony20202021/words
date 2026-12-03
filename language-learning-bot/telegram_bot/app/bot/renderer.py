"""
Renders a BLS card dict into Telegram-safe HTML text.
No display logic here — just formatting of what BLS already decided.
"""

import logging
from html import escape
from typing import Dict, Any

logger = logging.getLogger(__name__)


def _extra_text(item: Dict[str, Any]) -> str:
    """
    Блок из разобранных строк, а при их отсутствии — исходный текст.

    Строки приходят с сервера: формат один на три клиента, и разбирать его в
    каждом значило бы держать три копии знания о нём.
    """
    rows = item.get("rows")
    if not rows:
        return item.get("text") or ""
    out = [item.get("header") or ""]
    for row in rows:
        # Порядок колонок тот же, что у группы тега: номер, перевод, слово,
        # транскрипция. Прежде здесь стояла пометка «[#28]» и слитая ячейка
        # «слово [транскрипция]» — две таблицы на одной карточке читались
        # по-разному.
        rank = row.get("rank")
        ipa = (row.get("ipa") or "").strip()
        parts = [str(rank) if rank else "", row.get("ru") or "", row.get("foreign") or ""]
        if ipa:
            parts.append(f"[{ipa}]")
        line = "  ".join(p for p in parts if p)
        # Непройденное — курсивом: заливки в Telegram нет, а отличать «уже
        # встречал» от «ещё не дошёл» нужно так же, как в таблицах остальных
        # клиентов. Строку не вырезаем: у глагола так пропадала вся парадигма.
        if row.get("heading"):
            # Заголовок внутри блока (иероглиф, тон) — жирным: таблиц нет,
            # и отделить группу от её строк больше нечем.
            out.append(f"<b>{line}</b>")
        else:
            out.append(f"<i>{line}</i>" if not row.get("studied", True) else line)
    return "\n".join(p for p in out if p.strip())


LRM = "\u200e"


def _tag_group_text(item: Dict[str, Any]) -> str:
    """Группа тега строками: номер, перевод, транскрипция, слово.

    Таблиц в Telegram нет, поэтому колонки складываются в строку. Текущее слово
    выделено жирным — в списке из двадцати одного числительного своё иначе не
    найти; в вебе и андроиде ту же роль играет подсветка строки.

    Перевод и транскрипция приходят из базы и экранируются: символ < или & в них
    ломает разбор HTML, и тогда Telegram не показывает сообщение целиком.
    """
    lines = []
    for row in item.get("rows") or []:
        rank = row.get("rank")
        ipa = (row.get("ipa") or "").strip()
        # Порядок тот же, что в таблицах веба и андроида: номер, перевод, слово,
        # транскрипция. Номер без «#» — в колонке он занимал место, а здесь
        # держать своё обозначение значило бы разойтись с остальными клиентами.
        parts = [str(rank) if rank else "", escape(row.get("ru") or "", quote=False)]
        parts.append(escape(row.get("foreign") or "", quote=False))
        if ipa:
            parts.append(f"[{escape(ipa, quote=False)}]")
        line = "  ".join(p for p in parts if p)
        if row.get("self"):
            lines.append(f"<b>{line}</b>")
        elif row.get("studied", True):
            lines.append(line)
        else:
            # Непройденное — курсивом: заливки в Telegram нет, а отличать
            # «уже встречал» от «ещё нет» нужно так же, как в таблицах.
            lines.append(f"<i>{line}</i>")
    return "\n".join(lines)


def _reading_text(item: Dict[str, Any]) -> str:
    """Примеры для чтения: номер, текст и транскрипция, перевод строкой ниже.

    Таблиц в Telegram нет, поэтому колонок тоже нет — остаётся порядок строк.
    Перевод идёт следующей строкой и курсивом: так он не лезет в глаза вместе
    с текстом, ради чего блок и затевался. Сервер уже разложил предложение на
    две строки, здесь только оформление.

    Экранируем: текст предложений — данные, а сообщение уходит с parse_mode
    HTML. Апостроф в английском примере разбор не ломает, а вот «<» сломал бы
    всю карточку, как это уже бывало с переводами.
    """
    lines = []
    for row in item.get("rows") or []:
        foreign = (row.get("foreign") or "").strip()
        ru = (row.get("ru") or "").strip()
        if foreign:
            marker = (row.get("marker") or "").strip()
            номер = f"{escape(marker, quote=False)}. " if marker else ""
            # Транскрипция — в той же строке, что текст, как в таблице
            # приложения: текст и транскрипция сверху, перевод под ними.
            ipa = (row.get("ipa") or "").strip()
            хвост = f" [{escape(ipa, quote=False)}]" if ipa else ""
            lines.append(f"{номер}<b>{escape(foreign, quote=False)}</b>{хвост}")
        elif ru:
            lines.append(f"<i>{escape(ru, quote=False)}</i>")
    return "\n".join(lines)


def _ltr_lines(text: str) -> str:
    """Задать строкам направление слева направо, не трогая сам текст."""
    return "\n".join(LRM + line if line.strip() else line for line in (text or "").split("\n"))


def _esc(item: Dict[str, Any]) -> str:
    """
    Текст из базы — не разметка.

    Сообщение уходит с parse_mode="HTML", а слова, переводы и подсказки приходят
    из БД и от пользователя. Символ < или & в них ломал разбор — Telegram
    отвечал ошибкой и карточка не показывалась вовсе, — а сочетание вроде
    <b> подменяло оформление.

    Тип "extra" НЕ экранируется намеренно: варианты огласовки и однокоренные
    card_builder отдаёт уже с <b>/<i>, это его разметка, а не пользовательский
    ввод.
    """
    return escape(item.get("text") or "", quote=False)


def forbidden_pairs_count(card: Dict[str, Any]) -> int:
    """Сколько комбинаций забанено для текущего слова (0 — если ни одной)."""
    for item in card.get("extra_content") or []:
        if item.get("type") == "forbidden_quiz_pairs":
            return len(item.get("word_ids") or [])
    return 0


_ITEM_RENDERERS = {
    "label":         lambda i: f"\n{_esc(i)}",
    "foreign":       lambda i: f"<b>{_esc(i)}</b>",
    "transcription": lambda i: f"<b>{_esc(i)}</b>",
    "translation":   lambda i: f"<b>{_esc(i)}</b>",
    "hint":          lambda i: f"<i>{_esc(i)}</i>",
    "notice":        lambda i: _esc(i),
    # Таблиц в Telegram нет, но колонки уже разобраны сервером — собираем из них
    # ровные строки «иврит — русский». Каждую начинаем с LEFT-TO-RIGHT MARK:
    # направление абзаца задать нечем, а строка начинается с ивритской буквы, и
    # клиент прижимает её вправо вместе с русским хвостом.
    "extra":         lambda i: _ltr_lines(_extra_text(i)),
    # Группа тега — свой тип, потому что колонок четыре, а не две. Без рендерера
    # блок молча исчезал бы: _warn_unknown_type сообщает о таком в лог, но
    # пользователь всё равно ничего бы не увидел.
    "tag_group":     lambda i: _ltr_lines(_tag_group_text(i)),
    # Примеры для чтения — свой тип: у них две колонки, номер и текст, а не
    # четыре. Без рендерера блок исчезал бы молча, как когда-то исчезали
    # запрещённые дистракторы.
    "reading":       lambda i: _ltr_lines(_reading_text(i)),
    # card_builder кладёт сюда список запрещённых дистракторов (без "text").
    # Пока рендерера не было, блок молча пропадал: пользователь Telegram не
    # видел, что запреты копятся, и не мог их снять.
    "forbidden_quiz_pairs":
        lambda i: f"🚫 Запрещённые варианты в режиме выбора: {len(i.get('word_ids') or [])}",
}

# Типы, с которых начинается новое сообщение в extra_content: label открывает
# очередную группу, а forbidden_quiz_pairs приходит отдельным блоком в конце и
# не должен приклеиваться к предыдущей группе.
_BLOCK_START_TYPES = {"label", "forbidden_quiz_pairs"}


def render_card_text(card: Dict[str, Any]) -> str:
    """Convert card.content items to Telegram HTML text with a meta header.
    Extra content (tones, references, radicals) is intentionally excluded — send via render_extra_texts()."""
    meta = card.get("meta") or {}
    lines = []

    header = _render_header(meta)
    if header:
        lines.append(header)

    for item in card.get("content", []):
        renderer = _ITEM_RENDERERS.get(item.get("type", ""))
        if renderer:
            lines.append(renderer(item))
        else:
            _warn_unknown_type(item)

    return "\n".join(lines).strip()


def _warn_unknown_type(item: Dict[str, Any]) -> None:
    """Расхождение с card_builder не должно проходить молча — иначе новый тип
    просто исчезает с экрана, как это случилось с forbidden_quiz_pairs."""
    logger.warning("renderer: неизвестный тип элемента карточки %r — пропущен",
                   item.get("type", ""))


def render_extra_texts(card: Dict[str, Any]) -> list:
    """Return list of strings for extra_content (tones/references/radicals).
    Each label+content block is a separate message, like the old bot.
    Long content is split at 4000 chars. Returns [] if nothing to show."""
    extra = card.get("extra_content") or []
    if not extra:
        return []

    MAX = 4000
    messages = []
    current_block = ""

    for item in extra:
        renderer = _ITEM_RENDERERS.get(item.get("type", ""))
        if not renderer:
            _warn_unknown_type(item)
            continue
        chunk = renderer(item)

        if item.get("type") in _BLOCK_START_TYPES:
            # Each label starts a new message block
            if current_block.strip():
                messages.append(current_block.strip())
            current_block = chunk
        else:
            # Content: append to current block, split if too long
            candidate = (current_block + "\n" + chunk) if current_block else chunk
            if len(candidate) > MAX:
                if current_block.strip():
                    messages.append(current_block.strip())
                # Split oversized content into chunks
                while len(chunk) > MAX:
                    messages.append(chunk[:MAX])
                    chunk = chunk[MAX:]
                current_block = chunk
            else:
                current_block = candidate

    if current_block.strip():
        messages.append(current_block.strip())

    return messages


def _render_header(meta: Dict[str, Any]) -> str:
    name_ru = meta.get("language_name_ru", "")
    name_foreign = meta.get("language_name_foreign", "")
    word_number = meta.get("word_number")
    words_studied = meta.get("words_studied", 0)
    total_words = meta.get("total_words", 0)

    if not name_ru and not word_number:
        return ""

    lines = []

    if name_ru:
        lang_label = f"{name_ru} ({name_foreign})" if name_foreign else name_ru
        lines.append(f"📝 Язык: <b>{lang_label}</b>")

    if word_number:
        lines.append(f"\nСлово номер: <b>{word_number}</b> / <b>{words_studied}</b> / <b>{total_words}</b>")
        if meta.get("is_new_word") and meta.get("new_word_label"):
            lines.append(meta["new_word_label"])

    correct = meta.get("correct_count", 0)
    incorrect = meta.get("incorrect_count", 0)

    if meta.get("show_session_counter") and meta.get("session_counter_text"):
        lines.append(meta["session_counter_text"])

    done = (meta.get("session_pos", 1) - 1)

    if done > 0 or correct > 0 or incorrect > 0:
        lines.append(f"(правильных: {correct}, ошибок: {incorrect})")

    return "\n".join(lines)
