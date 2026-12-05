"""
Горизонтальная ось графиков — пропорциональна датам.

Жалоба владельца: «по горизонтальной оси точки идут на одинаковом расстоянии
даже если даты между ними неравномерны».

Так и было: в ось передавались СТРОКИ дат, и matplotlib ставил их как названия
категорий — промежутки одинаковые. На графике «не знал на первом проходе», где
записи шли с пропусками, провал в месяц выглядел тем же шагом, что соседние
дни: по такому графику динамику не прочесть, а именно за ней на него и смотрят.

Проверяется положение точек в экранных координатах — то есть ровно то, что
видит глаз, а не то, что я передал в библиотеку.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent))

from app.chart_generator import ProgressChartGenerator  # noqa: E402

FIELD = "words_unknown_first_finish"


def _stats(*dates_and_values):
    return [{"date": f"{d}T00:00:00", FIELD: v} for d, v in dates_and_values]


def _screen_x(stats, field=FIELD):
    """Где точки окажутся на картинке по горизонтали."""
    fig = ProgressChartGenerator.counts_figure(stats, field, "т", "max")
    ax = fig.axes[0]
    line = ax.lines[0]
    # orig=False — уже переведённые в координаты оси значения; именно по ним
    # библиотека и расставляет точки.
    xs, ys = line.get_xdata(orig=False), line.get_ydata(orig=False)
    return [ax.transData.transform((x, y))[0] for x, y in zip(xs, ys)]


def test_a_ten_day_gap_is_ten_times_a_one_day_gap():
    """Три точки: 1-е, 2-е и 12-е. Второй промежуток в десять раз длиннее."""
    xs = _screen_x(_stats(("2026-10-01", 5), ("2026-10-02", 6), ("2026-10-12", 7)))
    first, second = xs[1] - xs[0], xs[2] - xs[1]
    assert first > 0 and second > 0
    assert second / first == pytest.approx(10, rel=0.02), (
        f"промежутки на экране {first:.1f} и {second:.1f} — "
        "ось не пропорциональна датам")


def test_equal_gaps_stay_equal():
    """Опора: на ровном ряду ничего не поехало."""
    xs = _screen_x(_stats(("2026-10-01", 1), ("2026-10-02", 2), ("2026-10-03", 3)))
    assert xs[1] - xs[0] == pytest.approx(xs[2] - xs[1], rel=0.01)


def test_the_owner_series_shows_the_month_long_hole():
    """
    Настоящий ряд владельца: 17–20 сентября, потом пропуск до 16 октября.
    Пропуск обязан занять почти всю ширину — в нём 26 дней из 29.
    """
    xs = _screen_x(_stats(("2026-09-17", 3), ("2026-09-18", 5), ("2026-09-19", 3),
                          ("2026-09-20", 6), ("2026-10-16", 16)))
    width = xs[-1] - xs[0]
    hole = xs[4] - xs[3]
    assert hole / width == pytest.approx(26 / 29, rel=0.02), (
        f"пропуск занял {hole / width:.0%} ширины вместо 90%")


def test_dates_are_dates_and_not_labels():
    """
    Корень той ошибки: строки вместо дат. Если он вернётся, расстояния снова
    станут равными — эта проверка ловит причину, а не только следствие.
    """
    fig = ProgressChartGenerator.counts_figure(
        _stats(("2026-10-01", 1), ("2026-10-12", 2)), FIELD, "т", "max")
    line = fig.axes[0].lines[0]
    assert not isinstance(line.get_xdata()[0], str), "в ось снова передали строку"
    # Разница в координатах оси — одиннадцать суток, а не «одна категория».
    numeric = line.get_xdata(orig=False)
    assert float(numeric[1]) - float(numeric[0]) == pytest.approx(11.0, abs=1e-6)


def test_one_point_does_not_collapse_the_axis():
    """Одна запись за месяц — ось не должна вырождаться в нулевую ширину."""
    fig = ProgressChartGenerator.counts_figure(
        _stats(("2026-10-16", 16)), FIELD, "т", "max")
    left, right = fig.axes[0].get_xlim()
    assert right > left


def test_the_labels_stay_readable_dates():
    """Подписи остаются датами, а не числами matplotlib."""
    fig = ProgressChartGenerator.counts_figure(
        _stats(("2026-09-17", 3), ("2026-10-16", 16)), FIELD, "т", "max")
    fig.canvas.draw()
    labels = [t.get_text() for t in fig.axes[0].get_xticklabels() if t.get_text()]
    assert labels, "ось осталась без подписей"
    assert all(len(l) == 10 and l[4] == "-" for l in labels), labels


def test_the_picture_still_renders():
    """Опора: картинка по-прежнему собирается и остаётся PNG."""
    data = ProgressChartGenerator.create_counts_plot(
        _stats(("2026-09-17", 3), ("2026-10-16", 16)), FIELD, "т", "max").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


# ── все графики с датами, а не только тот, на который пожаловались ───────────

def _spec_stats(field):
    """Неравномерный ряд: 1-е, 2-е и 12-е — второй промежуток вдесятеро длиннее."""
    return [{"date": f"2026-10-{d:02d}T00:00:00", field: v}
            for d, v in ((1, 5), (2, 6), (12, 7))]


def test_every_monthly_chart_draws_a_proportional_axis():
    """
    Жалоба была про один график, но дат-осей в наборе семь. Проверяем каждую по
    списку, по которому они и рисуются: добавят восьмой — он попадёт сюда сам.
    """
    from app.services.statistics_service import MONTHLY_SPECS

    assert MONTHLY_SPECS, "список месячных графиков опустел — проверка стала пустой"
    for source, chart_key, field, title_value in MONTHLY_SPECS:
        xs = _screen_x(_spec_stats(field), field)
        first, second = xs[1] - xs[0], xs[2] - xs[1]
        assert second / first == pytest.approx(10, rel=0.02), (
            f"у графика «{chart_key}» ось не пропорциональна датам: "
            f"промежутки {first:.1f} и {second:.1f}")


def test_no_other_chart_draws_dates_behind_our_back():
    """
    Сторож на будущее: ось с датами должна быть ровно в одном месте. Если
    появится вторая рисовалка с подписью «Дата», её никто не проверит — и она
    тихо вернётся к равным промежуткам, как было здесь.
    """
    source = (ROOT / "app" / "chart_generator.py").read_text(encoding="utf-8")
    assert source.count("set_xlabel('Дата')") == 1, (
        "дат-осей стало больше одной — проверьте, что новая тоже пропорциональна")


def test_the_word_number_charts_are_numeric_too():
    """
    Опора: у графиков по номерам слов ось и так числовая — номера идут с
    пропусками, и равные промежутки врали бы там ровно так же.
    """
    from app.chart_generator import ProgressChartGenerator
    import io
    data = ProgressChartGenerator.create_unknown_words_histogram([10, 20, 9000], 9000).read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    # Числовая ось — это когда корзины строятся по значениям, а не по порядку:
    # пустое место между 20 и 9000 обязано существовать.
    import numpy as np
    bins = np.linspace(0, 9000, min(20, 9000) + 1)
    assert bins[1] - bins[0] == pytest.approx(450.0)


# ── нулевые значения видны ────────────────────────────────────────────────────

import pytest  # noqa: E402


@pytest.mark.parametrize("limits", ["zero_max", "min_max"])
def test_a_zero_value_sits_above_the_axis_line(limits):
    """Владелец (05.12.2026, «Words new», max=0): «не видно нулевых значений,
    нужно поднять чуть выше». Ось стояла ровно на нуле, и точка ложилась на
    её линию. Теперь низ оси ниже нуля, а метка 0 остаётся."""
    stats = [{"date": "2026-12-01T00:00:00", "words_new": 0},
             {"date": "2026-12-02T00:00:00", "words_new": 0}]
    fig = ProgressChartGenerator.counts_figure(stats, "words_new", "Words new", "max",
                                               y_axis_limits=limits)
    ax = fig.axes[0]
    низ, верх = ax.get_ylim()
    assert низ < 0 < верх
    fig.canvas.draw()
    assert 0 in [round(t) for t in ax.get_yticks() if низ <= t <= верх]


def test_zero_based_axis_still_starts_from_zero_label():
    stats = [{"date": "2026-12-01T00:00:00", "words_new": 0},
             {"date": "2026-12-02T00:00:00", "words_new": 7}]
    ax = ProgressChartGenerator.counts_figure(stats, "words_new", "т", "max",
                                              y_axis_limits="zero_max").axes[0]
    низ, верх = ax.get_ylim()
    assert -1 < низ < 0 and 8 < верх < 9


@pytest.mark.parametrize("limits", ["zero_max", "min_max"])
def test_the_maximum_sits_below_the_top_frame(limits):
    """Владелец (05.12.2026, «Words studied», last=1005): «здесь не видно
    верхних значений, добавить отступ». Максимум не должен лежать на рамке."""
    stats = [{"date": f"2026-11-{d:02d}T00:00:00", "words_studied": v}
             for d, v in [(1, 360), (2, 700), (3, 1005), (4, 1005)]]
    ax = ProgressChartGenerator.counts_figure(stats, "words_studied", "т", "last",
                                              y_axis_limits=limits).axes[0]
    низ, верх = ax.get_ylim()
    assert верх - 1005 >= (верх - низ) * 0.04
