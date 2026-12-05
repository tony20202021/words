#!/usr/bin/env python3
"""Медленная озвучка китайских предложений: слова раздельно, с паузами.

Владелец (05.12.2026): «предложения озвучены слишком быстро, нужно замедлить
каждое слово и паузы между словами». Обычные файлы (gen_reading_sounds.py)
звучат дикторским темпом, и на слух не разобрать, где кончается слово.

КАК. Голоса Edge — темп −30% и границы слов (WordBoundary): фраза синтезируется
целиком, а потом режется по границам слов, и между кусками вставляется тишина.
Тоны поэтому остаются фразовыми — с изменениями в потоке (不 перед 4-м тоном и
т. п.), чего не дала бы озвучка слов по одному. Разрез — в самом тихом месте
около границы: метки Edge неточны, и разрез по ним попадал внутрь слога —
распознаватель слышал «家里里», «不不».

Частицы (了, 的, 吗, …) приклеиваются к слову перед ними, 不/没 — к слову после:
пауза перед 了 или после 不 звучит как оборванная речь.

gTTS границ не отдаёт, поэтому ему слова дают через запятую — паузы ставит сам
синтезатор (одна просьба на фразу, как раньше).

ПРОВЕРКА БЕЗ ЧЕЛОВЕКА (владелец: «найди способ верифицировать звуки без моего
участия»). Каждый файл распознаётся офлайн-моделью (sherpa-onnx Paraformer zh),
и распознанное сравнивается с текстом по пиньиню без тонов. Не совпало — у Edge
пробуется другой разрез, потом — та же медленная фраза без пауз; что не прошло
и так, идёт в отчёт и в базу не попадает.

Каталоги — новые (gtts_slow, xiaoxiao_slow, yunyang_slow): у прежних путей
могли остаться копии в кеше телефона. Пути в базе меняет --apply-db.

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
ГОЛОСА = [("xiaoxiao_slow", "zh-CN-XiaoxiaoNeural"),
          ("yunyang_slow", "zh-CN-YunyangNeural"),
          ("gtts_slow", None)]
ПРЕЖНИЕ = {"xiaoxiao_slow": "xiaoxiao", "yunyang_slow": "yunyang", "gtts_slow": "gtts"}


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


def разрез(seg, b1, a2, w=130):
    """Самое тихое место около границы, с лёгким тяготением к её середине."""
    mid = (b1 + a2) / 2
    lo = max(0, int(min(b1, mid) - w))
    hi = min(len(seg) - 20, int(max(a2, mid) + w))
    best, bt = None, int(mid)
    for t in range(lo, hi, 5):
        e = seg[t:t + 20].rms * (1 + abs(t + 10 - mid) / 600)
        if best is None or e < best:
            best, bt = e, t + 10
    return bt


def задержка(seg, ch) -> float:
    """На сколько звук отстаёт от меток Edge: 100–145 мс (кодер и вступление).

    Без поправки разрез искали слишком рано, и начало следующего куска несло
    хвост предыдущего слова — тот самый «ээээ» перед словом, что владелец
    слышал у частиц. Мерим по первому слову: где начинается речь и где его
    метка."""
    from pydub.silence import detect_leading_silence
    if not ch:
        return 0.0
    начало = detect_leading_silence(seg, silence_threshold=-45)
    return max(0.0, min(250.0, начало - ch[0][1]))


def склеить(seg, ch, w=130):
    from pydub import AudioSegment
    сдвиг = задержка(seg, ch)
    точки = [0] + [разрез(seg, b1 + сдвиг, a2 + сдвиг, w)
                   for (_, _, b1), (_, a2, _) in zip(ch, ch[1:])] + [len(seg)]
    тишина = AudioSegment.silent(ПАУЗА, seg.frame_rate)
    out = AudioSegment.empty()
    for i in range(len(точки) - 1):
        out += (тишина if i else AudioSegment.empty()) + seg[точки[i]:точки[i + 1]].fade_in(5).fade_out(10)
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
            if seg is None:
                отчёт["сбой"].append((голос, текст, "нет ответа"))
                continue
            ch = куски(слова)
            слова_edge = слова_edge or ch
            варианты = [lambda w=w: склеить(seg, ch, w) for w in (80, 130, 40)]
            варианты.append(lambda: seg)            # без пауз, но медленно
        else:
            ch = слова_edge or [(текст, 0, 0)]
            с_запятыми = "，".join(c[0] for c in ch) + "。"
            async with sem_g:
                данные = await asyncio.to_thread(gtts_bytes, с_запятыми)
            if not данные:
                отчёт["сбой"].append((голос, текст, "gTTS отказал"))
                continue
            варианты = [lambda d=данные: AudioSegment.from_file(io.BytesIO(d), "mp3")]
        tmp = f.with_suffix(".tmp.mp3")
        for i, сделать in enumerate(варианты):
            сделать().export(tmp, format="mp3", bitrate="48k")
            ок, слышно = await asyncio.to_thread(пров.годится, tmp, текст) if пров else (True, "")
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


def в_базу(apply: bool) -> int:
    """Пути предложений: прежний голос -> медленный, если медленный файл есть."""
    from pymongo import MongoClient, UpdateOne
    db = MongoClient("mongodb://localhost:8527")["language_learning_bot"]
    lang = db.languages.find_one({"name_ru": "Китайский"})
    ops, заменено, оставлено = [], 0, 0
    for w in db.words.find({"language_id": lang["_id"], "reading_sentences": {"$exists": True}},
                           {"reading_sentences": 1}):
        rs = w["reading_sentences"]
        менялось = False
        for п in rs:
            новые = []
            for p in п.get("sounds") or []:
                часть = p.split("/")
                for медл, прежн in ПРЕЖНИЕ.items():
                    if len(часть) > 3 and часть[3] == прежн:
                        кандидат = "/".join(часть[:3] + [медл] + часть[4:])
                        if (КОРЕНЬ / кандидат).is_file():
                            p, менялось = кандидат, True
                            заменено += 1
                        else:
                            оставлено += 1
                новые.append(p)
            п["sounds"] = новые
        if менялось:
            ops.append(UpdateOne({"_id": w["_id"]}, {"$set": {"reading_sentences": rs}}))
    print(f"путей заменено {заменено}, без медленного файла {оставлено}, слов {len(ops)}")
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
