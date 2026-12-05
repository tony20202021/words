"""
Генератор реальных графиков для статистики изучения слов.
Создает PNG-изображения гистограмм и диаграмм.

All chart functions use the object-oriented matplotlib Figure API (no pyplot global
state) so they are safe to call from multiple threads concurrently via run_in_executor.
"""

import matplotlib
matplotlib.use("Agg")
matplotlib.rcParams['axes.unicode_minus'] = False

from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator
from collections import Counter
import threading
from contextlib import contextmanager
from io import BytesIO

from PIL import Image
from typing import List, Dict, Tuple
import numpy as np
import datetime
import math
from app.logger import setup_logger


logger = setup_logger(__name__)


# Картинка рисуется под ширину экрана телефона. Было dpi=300 при размере 6×5
# дюймов — 1800×1500 пикселей, почти втрое больше, чем телефон может показать.
# Лишние пиксели оплачивались дважды: временем отрисовки и мегабайтами по сети —
# 17 картинок экрана статистики весили 2,3 МБ, на слабом мобильном это секунды.
_DPI = 180
# Вариант для увеличения — прежние 300 dpi. Владелец увеличивает графики в вебе,
# и там разрешения экрана мало. Этот вариант не показывается сразу: его
# подкачивают фоном, когда экран уже заполнен лёгкими картинками.
ZOOM_DPI = 300

# Разрешение задаётся на время одной отрисовки и живёт в потоке, где она идёт:
# отрисовки выполняются в потоках исполнителя параллельно, и общий параметр
# модуля сбил бы соседнюю.
_render = threading.local()


@contextmanager
def render_dpi(dpi: int):
    previous = getattr(_render, "dpi", None)
    _render.dpi = dpi
    try:
        yield
    finally:
        _render.dpi = previous
# Палитра вместо полноцветного PNG: на графике пара цветов линий и оттенки серого,
# 64 цветов хватает без видимых ступенек. Способ — FASTOCTREE: на группе из 7
# месячных графиков он и быстрее MEDIANCUT (2,28 с против 2,73), и легче
# (189 КБ против 221). Без палитры было бы 1,69 с, но 600 КБ — втрое тяжелее на
# КАЖДОМ открытии экрана, а процессор тратится раз на изменение данных.
_PALETTE_COLORS = 64


def _save_fig(fig: Figure) -> BytesIO:
    """Save figure to PNG BytesIO without touching pyplot global state."""
    raw = BytesIO()
    fig.savefig(raw, format='PNG', dpi=getattr(_render, "dpi", None) or _DPI, bbox_inches='tight',
                facecolor='white', edgecolor='none')
    raw.seek(0)
    image = Image.open(raw).convert("RGB").quantize(
        colors=_PALETTE_COLORS, method=Image.Quantize.FASTOCTREE)
    # FASTOCTREE сводит белый фон к (254, 254, 254). Глазу не видно, но это уже
    # не тот белый, что у экрана; возвращаем фону чистый белый прямо в палитре.
    palette = image.getpalette()
    background = image.getpixel((0, 0))
    palette[background * 3:background * 3 + 3] = [255, 255, 255]
    image.putpalette(palette)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


class ProgressChartGenerator:
    """Генератор графиков прогресса изучения."""

    @staticmethod
    def create_words_for_today_histogram(
        word_numbers_for_today: List[int],
        words_studied: int,
        x_axis_limits: str = "one_max"
    ) -> BytesIO:
        fig = Figure(figsize=(6, 5))
        ax = fig.subplots()

        max_word = max(
            max(word_numbers_for_today) if word_numbers_for_today else 0,
            words_studied
        )
        bin_count = min(20, max_word)
        bins = np.linspace(0, max_word, bin_count + 1)

        if word_numbers_for_today:
            ax.hist(word_numbers_for_today, bins=bins, color='#2196F3', alpha=0.7, edgecolor='black')
            ax.set_title(f'Слова для повторения сегодня \n ({len(word_numbers_for_today)} слов)',
                         fontsize=20, fontweight='bold')
        else:
            ax.text(0.5, 0.5, 'Нет слов для повторения сегодня!',
                    transform=ax.transAxes, ha='center', va='center',
                    fontsize=14, fontweight='bold', color='#4CAF50')
            ax.set_title('Слова для повторения сегодня', fontsize=14, fontweight='bold')

        if x_axis_limits == "one_max":
            ax.set_xlim(1, max_word)
        ax.set_xlabel('Номер слова')
        ax.set_ylabel('Количество слов')
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        return _save_fig(fig)

    @staticmethod
    def create_unknown_words_histogram(
        word_numbers_unknown: List[int],
        words_studied: int,
        x_axis_limits: str = "one_max"
    ) -> BytesIO:
        fig = Figure(figsize=(6, 5))
        ax = fig.subplots()

        max_word = max(
            max(word_numbers_unknown) if word_numbers_unknown else 0,
            words_studied
        )
        bin_count = min(20, max_word)
        bins = np.linspace(0, max_word, bin_count + 1)

        if word_numbers_unknown:
            ax.hist(word_numbers_unknown, bins=bins, color='#FF5722', alpha=0.7, edgecolor='black')
            ax.set_title(f'Неизвестные слова \n ({len(word_numbers_unknown)} слов)',
                         fontsize=20, fontweight='bold')
        else:
            ax.text(0.5, 0.5, 'Все изученные слова выучены!',
                    transform=ax.transAxes, ha='center', va='center',
                    fontsize=14, fontweight='bold', color='#4CAF50')
            ax.set_title('Неизвестные слова', fontsize=14, fontweight='bold')

        if x_axis_limits == "one_max":
            ax.set_xlim(1, max_word)
        ax.set_xlabel('Номер слова')
        ax.set_ylabel('Количество слов')
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        return _save_fig(fig)

    @staticmethod
    def create_check_interval_histogram(
        word_check_interval: List[Tuple[int, int]],
        words_studied: int,
        x_axis_limits: str = "one_max"
    ) -> BytesIO:
        fig = Figure(figsize=(6, 5))
        ax = fig.subplots()

        max_word = max(
            max([x[0] for x in word_check_interval]) if word_check_interval else 0,
            words_studied
        )

        BIN_LEN = 20
        bins = []
        for bin_start in range(0, max_word, BIN_LEN):
            bin_end = bin_start + BIN_LEN
            # Точку ставим в середину той части корзины, что видна на оси.
            # Раньше она стояла на левом краю (0, 20, 40…), а ось начинается
            # с единицы, — точка первой корзины срезалась наполовину.
            bin_center = (max(bin_start, 1) + min(bin_end, max_word)) / 2
            bin_values = [x[1] for x in word_check_interval if bin_start <= x[0] < bin_end]
            bin_values_counts = Counter(bin_values)
            for value, count in bin_values_counts.items():
                # Насыщенность точки — доля слов корзины с этим интервалом.
                #
                # Делить на размер корзины можно, только если слов в ней не
                # больше её ширины. В бою это не так: у одного слова бывает
                # несколько записей статистики (их наплодил разбор офлайн-пачки
                # 30.09), и count переваливал за двадцать. matplotlib на alpha
                # больше единицы падает с ValueError, и график «Интервалы
                # повторения» не рисовался вовсе — 63 раза за девять дней.
                bins.append({
                    "x": bin_center, "y": value,
                    "alpha": min(1.0, max(0.05, count / BIN_LEN)), "size": count * 3,
                })

        if word_check_interval:
            x = [b["x"] for b in bins]
            y = [b["y"] for b in bins]
            alpha = [b["alpha"] for b in bins]
            size = [b["size"] for b in bins]
            ax.scatter(x, y, color='blue', alpha=alpha, edgecolor='blue', marker='o', s=size)
            ax.set_title(f'Интервалы повторения слов \n ({len(word_check_interval)} интервалов)',
                         fontsize=20, fontweight='bold')
        else:
            ax.text(0.5, 0.5, 'Нет интервалов повторения слов!',
                    transform=ax.transAxes, ha='center', va='center',
                    fontsize=14, fontweight='bold', color='#4CAF50')
            ax.set_title('Интервалы повторения слов', fontsize=14, fontweight='bold')

        if x_axis_limits == "one_max":
            ax.set_xlim(1, max_word)
        ax.set_xlabel('Номер слова')
        ax.set_ylabel('Интервал повторения')
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        return _save_fig(fig)

    @staticmethod
    def create_counts_plot(
        daily_stats: List[Dict],
        field_name: str,
        title: str,
        title_value: str,
        y_axis_limits: str = "min_max"
    ) -> BytesIO:
        """Картинка по дневным записям. Построение — в counts_figure."""
        return _save_fig(ProgressChartGenerator.counts_figure(
            daily_stats, field_name, title, title_value, y_axis_limits))

    @staticmethod
    def counts_figure(
        daily_stats: List[Dict],
        field_name: str,
        title: str,
        title_value: str,
        y_axis_limits: str = "min_max"
    ) -> Figure:
        """
        Сама отрисовка, отдельно от сохранения.

        Разделено, чтобы ось можно было проверить: у картинки проверяемы только
        пиксели, а у фигуры — положения точек. Жалоба владельца была именно про
        ось, и проверять её по байтам PNG значило бы не проверять вовсе.
        """
        # Даты — датами, а не подписями.
        #
        # Раньше здесь были строки, и matplotlib ставил их как названия
        # категорий: промежутки получались одинаковыми, хотя между точками
        # могли лежать день и три недели. На графике «не знал на первом
        # проходе», где записи шли через пропуски, провал в месяц выглядел
        # таким же шагом, как соседние дни, — читать по нему динамику нельзя.
        dates = [datetime.datetime.fromisoformat(s["date"]).date()
                 for s in daily_stats if s[field_name] is not None]
        counts = [s[field_name] for s in daily_stats if s[field_name] is not None]

        fig = Figure(figsize=(6, 5))
        ax = fig.subplots()

        ax.plot(dates, counts, color='#FF5722', alpha=0.7, linewidth=2, marker='o', markersize=5)
        if title_value == "last":
            ax.set_title(f'{title}\n{len(counts)} записей \n last={counts[-1] if counts else "None"}',
                         fontsize=20, fontweight='bold')
        elif title_value == "max":
            ax.set_title(f'{title}\n{len(counts)} записей \n max={max(counts) if counts else "None"}',
                         fontsize=20, fontweight='bold')

        ax.set_xlabel('Дата')
        # Подписи расставляет календарный локатор: по круглым датам и через
        # равные промежутки ВРЕМЕНИ. Прежний отбор «каждая десятая точка» на
        # пропорциональной оси сбивался бы в кучу там, где записи идут густо.
        if dates:
            ax.xaxis.set_major_locator(AutoDateLocator(minticks=3, maxticks=9))
            ax.xaxis.set_major_formatter(DateFormatter('%Y-%m-%d'))
            # Одна точка: иначе ось вырождается в ноль шириной.
            if len(dates) == 1:
                day = datetime.timedelta(days=1)
                ax.set_xlim(dates[0] - day, dates[0] + day)
            for label in ax.get_xticklabels():
                label.set_rotation(45)
                label.set_horizontalalignment('right')

        ax.set_ylabel('Количество слов')
        # prune='both' срезал крайние метки. Пока точек много, это лишь убирало
        # подписи у краёв; но когда значения почти не расходятся — например один
        # день со значением 0, — крайними оказываются ВСЕ метки, и ось остаётся
        # вовсе без чисел. Читать такой график нельзя: точка есть, а величины нет.
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        if counts:
            if y_axis_limits == "zero_max":
                низ, верх = 0, int(max(counts)) + 1
            else:
                y_min, y_max = ax.get_ylim()
                низ, верх = math.floor(y_min), int(y_max) + 1
            # Низ оси — чуть ниже нижней метки. Владелец (05.12.2026): «не
            # видно нулевых значений, нужно поднять чуть выше». Ось стояла
            # ровно на нуле, и точка 0 ложилась на её линию — оставалась
            # половинка маркера, а линия графика сливалась с осью. То же было
            # и без «от нуля»: при одних нулях int() съедал отступ matplotlib.
            # И верх — с тем же запасом (05.12.2026: «здесь не видно верхних
            # значений, добавить отступ»): точка максимума ложилась на рамку.
            запас = max(верх - низ, 1) * 0.05
            ax.set_ylim(низ - запас, верх + запас)

        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        return fig
