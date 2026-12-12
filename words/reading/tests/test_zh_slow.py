"""
Медленная озвучка предложений: слова не обрываются.

Владелец (12.12.2026, «有什么问题？»): «в некоторых слышно, что слова обрезаны
до того, как они заканчивают звучать». Причина — нарезка готовой фразы по
границам слов: в слитной речи тишины между словами нет, и разрез ложился
внутрь слога. Теперь слова идут синтезатору через запятую, а детектор обрыва
сторожит, чтобы речь перед паузой затухала.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pydub = pytest.importorskip("pydub")
from pydub.generators import Sine                       # noqa: E402
from pydub import AudioSegment                          # noqa: E402

import zh_slow                                          # noqa: E402


def _слово(мс=300):
    return Sine(220).to_audio_segment(duration=мс).apply_gain(-6)


def test_words_go_to_the_synthesizer_separated_by_commas():
    ch = [("有", 0, 0), ("什么", 0, 0), ("问题", 0, 0)]
    assert zh_slow.с_запятыми(ch, "有什么问题？") == "有，什么，问题？"
    assert zh_slow.с_запятыми([("好", 0, 0)], "好") == "好。"


def test_a_word_cut_at_full_volume_is_caught():
    тишина = AudioSegment.silent(350)
    обрубленное = _слово() + тишина + _слово()          # обрыв на полной громкости
    assert zh_slow.обрыв(обрубленное)


def test_a_word_that_fades_out_is_fine():
    тишина = AudioSegment.silent(350)
    договорённое = _слово().fade_out(150) + тишина + _слово().fade_out(150)
    assert zh_slow.обрыв(договорённое) == []


def test_paths_move_to_the_new_slow_voice_and_fall_back_when_the_file_is_gone():
    есть = {"sounds/zh/reading/xiaoxiao_slow2/a.mp3", "sounds/zh/reading/gtts/b.mp3",
            "sounds/zh/reading/yunyang/c.mp3"}.__contains__
    # прежний медленный (нарезанный) -> новый
    assert zh_slow.новый_путь("sounds/zh/reading/xiaoxiao_slow/a.mp3", есть) == \
        "sounds/zh/reading/xiaoxiao_slow2/a.mp3"
    # медленного файла нет -> обычный, а не ссылка в пустоту
    assert zh_slow.новый_путь("sounds/zh/reading/gtts_slow/b.mp3", есть) == \
        "sounds/zh/reading/gtts/b.mp3"
    assert zh_slow.новый_путь("sounds/zh/reading/yunyang_slow/c.mp3", есть) == \
        "sounds/zh/reading/yunyang/c.mp3"
    # чужие пути не трогаются
    assert zh_slow.новый_путь("sounds/sound_1/x.mp3", есть) == "sounds/sound_1/x.mp3"
