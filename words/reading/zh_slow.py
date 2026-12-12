#!/usr/bin/env python3
"""Медленная озвучка китайских предложений: слова раздельно, с паузами.

Владелец (05.12.2026): «предложения озвучены слишком быстро, нужно замедлить
каждое слово и паузы между словами». Обычные файлы (gen_reading_sounds.py)
звучат дикторским темпом, и на слух не разобрать, где кончается слово.

КАК. Слова идут синтезатору через запятую («有，什么，问题？»), темп −30%:
паузу между словами ставит сам синтезатор, и каждое слово он договаривает.
Слова (границы) берутся из WordBoundary Edge на целой фразе.

До 12.12.2026 фраза синтезировалась целиком и резалась по границам слов, а
между кусками вставлялась тишина. В слитной речи тишины между словами нет, и
«самое тихое место около границы» оказывалось внутри слога: владелец
(12.12.2026, 有什么问题？): «в некоторых слышно, что слова обрезаны до того,
как они заканчивают звучать». Детектор обрывов нашёл такое почти в каждом
файле Edge. Распознаватель этого не ловил: обрубленный слог он всё равно узнаёт.

Частицы (了, 的, 吗, …) приклеиваются к слову перед ними, 不/没 — к слову после:
пауза перед 了 или после 不 звучит как оборванная речь.

gTTS границ не отдаёт, поэтому ему слова дают через запятую — паузы ставит сам
синтезатор (одна просьба на фразу, как раньше).

ПРОВЕРКА БЕЗ ЧЕЛОВЕКА (владелец: «найди способ верифицировать звуки без моего
участия»). Каждый файл распознаётся офлайн-моделью (sherpa-onnx Paraformer zh),
и распознанное сравнивается с текстом по пиньиню без тонов. Не совпало — у Edge
берётся та же медленная фраза без пауз; что не прошло и так, идёт в отчёт и в
базу не попадает. Вторая проверка — обрыв(): речь перед паузой должна затухать,
а не обрываться на полной громкости.

Каталоги — новые (xiaoxiao_slow2, yunyang_slow2; gtts_slow прежний — он и раньше
шёл через запятые): у прежних путей могли остаться копии в кеше телефона. Пути в базе меняет --apply-db.

Запуск:
    python words/reading/zh_slow.py --limit 10          # проба
    python words/reading/zh_slow.py                     # всё, с продолжением
    python words/reading/zh_slow.py --apply-db          # пути в базу
Распознаватель: --asr-dir (каталог с verify/asr.py и pylib).
"""
import argparse
import asyncio
import io
import json
import sys
import time
from pathlib import Path

ТУТ = Path(__file__).resolve().parent
sys.path.insert(0, str(ТУТ))
from sounds import КОРЕНЬ, ключ  # noqa: E402

ДАННЫЕ = ТУТ.parent / "data" / "reading" / "zh" / "sentences.json"
ТЕМП = "-30%"
ПАУЗА = 350           # мс между словами
ЧАСТИЦЫ = set("了的吗呢吧啊呀着过得地们么嘛啦")
ПЕРЕД = ("不", "没")
ЗНАКИ = set("。，！？、；：,.!?;:“”\"'（）()…《》—")
ГОЛОСА = [("xiaoxiao_slow2", "zh-CN-XiaoxiaoNeural"),
          ("yunyang_slow2", "zh-CN-YunyangNeural"),
          ("gtts_slow", None)]
# новый каталог -> каталоги, пути из которых в базе на него меняются
ПРЕЖНИЕ = {"xiaoxiao_slow2": ("xiaoxiao", "xiaoxiao_slow"),
           "yunyang_slow2": ("yunyang", "yunyang_slow"),
           "gtts_slow": ("gtts",)}


def путь(голос: str, текст: str) -> str:
    return f"sounds/zh/reading/{голос}/{ключ(текст)}.mp3"


def куски(слова):
    """[(слово, начало, конец)] Edge -> куски с паузами между ними."""
    итог = []
    for w, a, b in слова:
        if all(c in ЗНАКИ for c in w):
            continue
        if итог and (all(c in ЧАСТИЦЫ for c in w) or итог[-1][0] in ПЕРЕД):
            итог[-1] = (итог[-1][0] + w, итог[-1][1], b)
        else:
            итог.append((w, a, b))
    return итог


def с_запятыми(ch, текст: str) -> str:
    """«有，什么，问题？» — слова через запятую, конечный знак фразы сохраняется."""
    конец = текст.rstrip()[-1:] if текст.rstrip()[-1:] in ЗНАКИ else "。"
    return "，".join(c[0] for c in ch) + конец


def обрыв(seg, тишина_мс=250, порог=9.0) -> list:
    """Места, где речь перед паузой обрывается, а не затухает: [(мс, дБ)].

    Огибающая по 5 мс; пауза — от 250 мс тише пика на 45 дБ. Смотрим уровень
    за 20–35 мс до начала паузы: у договорённого слова он уже упал, у
    обрубленного — около пика. Обрубленные куски прежней нарезки давали от −1
    до −11 дБ к пику (37–50% концов выше −12), у gTTS через запятые — ни
    одного выше −8. Порог −9."""
    import numpy as np
    s = seg.set_channels(1).set_frame_rate(16000).set_sample_width(2)
    x = np.array(s.get_array_of_samples(), dtype=float) / 32768
    n = 80
    k = len(x) // n
    if k < 20:
        return []
    e = 20 * np.log10(np.sqrt((x[:k * n].reshape(k, n) ** 2).mean(1)) + 1e-7)
    пик = np.percentile(e, 95)
    тихо = e < пик - 45
    out, i = [], 0
    while i < k:
        if not тихо[i]:
            i += 1
            continue
        j = i
        while j < k and тихо[j]:
            j += 1
        if (j - i) * 5 >= тишина_мс and i > 10 and j < k:
            хвост = float(e[i - 7:i - 3].max() - пик)
            if хвост > -порог:
                out.append((i * 5, round(хвост, 1)))
        i = j
    return out


async def edge(текст, голос):
    import edge_tts
    from pydub import AudioSegment
    for попытка in range(3):
        try:
            c = edge_tts.Communicate(текст, голос, rate=ТЕМП, boundary="WordBoundary")
            audio, слова = b"", []

            async def читать():
                nonlocal audio
                async for ch in c.stream():
                    if ch["type"] == "audio":
                        audio += ch["data"]
                    elif ch["type"] == "WordBoundary":
                        слова.append((ch["text"], ch["offset"] / 1e4,
                                      (ch["offset"] + ch["duration"]) / 1e4))
            await asyncio.wait_for(читать(), timeout=60)
            if audio:
                return AudioSegment.from_file(io.BytesIO(audio), "mp3"), слова
        except Exception:
            pass
        await asyncio.sleep(2 * (попытка + 1))
    return None, []


def gtts_bytes(текст):
    from gtts import gTTS
    for попытка in range(4):
        try:
            buf = io.BytesIO()
            gTTS(текст, lang="zh-CN").write_to_fp(buf)
            if buf.tell():
                return buf.getvalue()
        except Exception:
            time.sleep(5 * (попытка + 1))
    return None


class Проверка:
    def __init__(self, asr_dir: Path):
        sys.path.insert(0, str(asr_dir))
        sys.path.insert(0, str(asr_dir / "pylib"))
        import asr  # noqa: F401
        from pypinyin import lazy_pinyin
        import threading
        self.asr, self.pinyin = asr, lazy_pinyin
        self.замок = threading.Lock()       # распознаватель один на все потоки

    def слоги(self, t):
        return " ".join(self.pinyin([c for c in t if "一" <= c <= "鿿"]))

    def годится(self, файл: Path, текст: str):
        with self.замок:
            try:
                слышно = self.asr.recognize(str(файл))
            except Exception as e:          # редкий сбой распознавателя — вариант не принят
                return False, f"ошибка ASR: {e}"
        return self.слоги(слышно) == self.слоги(текст), слышно


def тексты():
    данные = json.loads(ДАННЫЕ.read_text(encoding="utf-8"))
    return list(dict.fromkeys(п["text"] for н in sorted(данные, key=int)
                              for п in данные[н] if п.get("text")))


async def одно(текст, пров, sem_edge, sem_g, отчёт):
    from pydub import AudioSegment
    слова_edge = None
    for голос, движок in ГОЛОСА:
        f = КОРЕНЬ / путь(голос, текст)
        if f.is_file() and f.stat().st_size > 0:
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        варианты = []
        if движок:
            async with sem_edge:
                seg, слова = await edge(текст, движок)
                ch = куски(слова)
                паузы = await edge(с_запятыми(ch, текст), движок) if len(ch) > 1 else (None, [])
            if seg is None:
                отчёт["сбой"].append((голос, текст, "нет ответа"))
                continue
            слова_edge = слова_edge or ch
            if паузы[0] is not None:
                варианты.append(lambda a=паузы[0]: a)
            варианты.append(lambda: seg)            # без пауз, но медленно
        else:
            ch = слова_edge or [(текст, 0, 0)]
            async with sem_g:
                данные = await asyncio.to_thread(gtts_bytes, с_запятыми(ch, текст))
            if not данные:
                отчёт["сбой"].append((голос, текст, "gTTS отказал"))
                continue
            варианты = [lambda d=данные: AudioSegment.from_file(io.BytesIO(d), "mp3")]
        tmp = f.with_suffix(".tmp.mp3")
        for i, сделать in enumerate(варианты):
            сделать().export(tmp, format="mp3", bitrate="48k")
            ок, слышно = await asyncio.to_thread(пров.годится, tmp, текст) if пров else (True, "")
            # gTTS мы не режем — обрубить там нечему, а у порога детектор на нём
            # изредка ошибается (3% файлов, все — естественные концы).
            if ок and движок and обрыв(AudioSegment.from_file(tmp)):
                ок, слышно = False, f"{слышно} (обрыв слова)"
            if ок:
                tmp.replace(f)
                отчёт["готово"] += 1
                if i:
                    отчёт["запасной"].append((голос, текст, i))
                break
        else:
            tmp.unlink(missing_ok=True)
            отчёт["сбой"].append((голос, текст, f"распознано «{слышно}»"))


async def генерация(список, asr_dir, потоков):
    пров = Проверка(asr_dir) if asr_dir else None
    sem_edge, sem_g = asyncio.Semaphore(потоков), asyncio.Semaphore(1)
    отчёт = {"готово": 0, "запасной": [], "сбой": []}
    начало = time.time()
    очередь = asyncio.Semaphore(потоков * 2)

    async def с_ограничением(i, т):
        async with очередь:
            await одно(т, пров, sem_edge, sem_g, отчёт)
        if (i + 1) % 100 == 0:
            print(f"  {i + 1}/{len(список)}  файлов {отчёт['готово']}  запасных "
                  f"{len(отчёт['запасной'])}  сбоев {len(отчёт['сбой'])}  "
                  f"{(time.time() - начало) / 60:.1f} мин", flush=True)

    await asyncio.gather(*(с_ограничением(i, т) for i, т in enumerate(список)))
    return отчёт


def новый_путь(p: str, есть=lambda путь: (КОРЕНЬ / путь).is_file()) -> str:
    """Путь звука предложения: медленный, если файл есть; иначе — обычный.

    Обычный — и для пути, который уже смотрит на медленный каталог, а файла там
    нет (удалён как негодный): иначе в базе осталась бы ссылка в пустоту."""
    часть = p.split("/")
    if len(часть) <= 3:
        return p
    for медл, прежние in ПРЕЖНИЕ.items():
        if часть[3] == медл or часть[3] in прежние:
            for каталог in (медл, прежние[0]):
                кандидат = "/".join(часть[:3] + [каталог] + часть[4:])
                if есть(кандидат):
                    return кандидат
    return p


def в_базу(apply: bool) -> int:
    """Пути предложений в базе -> новый_путь()."""
    from collections import Counter
    from pymongo import MongoClient, UpdateOne
    db = MongoClient("mongodb://localhost:8527")["language_learning_bot"]
    lang = db.languages.find_one({"name_ru": "Китайский"})
    ops, итог = [], Counter()
    for w in db.words.find({"language_id": lang["_id"], "reading_sentences": {"$exists": True}},
                           {"reading_sentences": 1}):
        rs = w["reading_sentences"]
        менялось = False
        for п in rs:
            новые = [новый_путь(p) for p in п.get("sounds") or []]
            for p in новые:
                итог[p.split("/")[3] if p.count("/") > 3 else "?"] += 1
            if новые != (п.get("sounds") or []):
                п["sounds"], менялось = новые, True
        if менялось:
            ops.append(UpdateOne({"_id": w["_id"]}, {"$set": {"reading_sentences": rs}}))
    print(f"каталоги после замены: {dict(итог)}; слов к записи {len(ops)}")
    if apply and ops:
        db.words.bulk_write(ops)
        print("записано")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--asr-dir", type=Path, default=None)
    ap.add_argument("--report", type=Path, default=None)
    ap.add_argument("--apply-db", action="store_true")
    ap.add_argument("--dry-db", action="store_true")
    a = ap.parse_args()
    if a.apply_db or a.dry_db:
        return в_базу(a.apply_db)
    список = тексты()
    if a.limit:
        список = список[:a.limit]
    print(f"предложений {len(список)}", flush=True)
    отчёт = asyncio.run(генерация(список, a.asr_dir, a.workers))
    print(f"готово файлов {отчёт['готово']}, запасной вариант {len(отчёт['запасной'])}, "
          f"сбоев {len(отчёт['сбой'])}", flush=True)
    if a.report:
        a.report.write_text(json.dumps(отчёт, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if not отчёт["сбой"] else 2


if __name__ == "__main__":
    sys.exit(main())
