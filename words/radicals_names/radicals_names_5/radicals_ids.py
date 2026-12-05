"""Разбор иероглифов на ключи по базе IDS (cjkvi-ids), а не по hanzipy.

Владелец (05.12.2026, 将): «разбор на ключи-радикалы неправильный … правая
половина — вообще не то … перепроверь по другим словам». hanzipy давал для 将
丬 + 𪨃 → 小 + 捽 (рука, …), хотя справа 夕 над 寸. Он же терял повторы (多 —
один 夕: дети хранились словарём) и целые части (回 без внутреннего 口, 爱 без
爫 и 冖).

Источник — ids.txt из https://github.com/cjkvi/cjkvi-ids (берётся вариант для
КНР [G]). Скачать: curl -LO https://raw.githubusercontent.com/cjkvi/cjkvi-ids/master/ids.txt
Имена — своя система владельца (data/radicals_chat_gpt.json): узел с именем
дальше не разбирается. ⺈ — «крыло» (добавлено 05.12.2026 по подсказке владельца).

Замена в базе 05.12.2026 шла не сплошь: старый разбор менялся, только если он
неполон или содержит части, которых в иероглифе нет, — и новый не добавляет
безымянных кусков. Наглядные старые (果 = 田+木, 成 = 万 «каратист» + 戈, 主,
西, 元) оставлены. У 将 верх правой части в базе — ⺈ «крыло» + 丶, а не
夕 «вечер»: так его видит владелец («тут скорее всего будут крыло, дюйм»). Копия прежних значений — backend/data/radicals_backup_*.json.

Запуск: python radicals_ids.py ids.txt 将多回
"""
import re, json, sys
IDS_FILE = sys.argv[1] if len(sys.argv) > 1 else "ids.txt"
IDC2 = set("⿰⿱⿴⿵⿶⿷⿸⿹⿺⿻"); IDC3 = set("⿲⿳")
PLACE = set("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳")
ids = {}
for line in open(IDS_FILE, encoding="utf-8"):
    if line.startswith("#"): continue
    p = line.rstrip("\n").split("\t")
    if len(p) < 3: continue
    best = None
    for v in p[2:]:
        m = re.match(r"^(.*?)(?:\[([A-Z]+)\])?$", v)
        seq, tags = m.group(1), m.group(2) or ""
        if "G" in tags: best = seq; break
        if best is None and not tags: best = seq
    ids[p[1]] = best if best is not None else re.sub(r"\[.*\]$", "", p[2])
NAMES_FILE = "/home/tony/repos/words/words/radicals_names/radicals_names_5/data/radicals_chat_gpt.json"
names = {}
for e in json.load(open(NAMES_FILE, encoding="utf-8")):
    for c in e["char"] + e["radical"]:
        names.setdefault(c, []).append(e)
names.setdefault("⺈", [{"char": ["⺈"], "radical": ["𠂊"], "name_ru": ["крыло"]}])
# формы, которые IDS пишет иначе, чем словарь имён
VARIANT = {"𧾷": "⻊", "𦍌": "羊", "𠤎": "匕", "㐅": "乂", "𠂒": "⺧", "乛": "㇖", "𠂊": "⺈"}
def name_of(c):
    c2 = VARIANT.get(c, c)
    if c2 in names:
        return c2, ",".join(",".join(e["name_ru"]) for e in names[c2])
    return c2, None
class Unknown(Exception): pass
def parse(seq):
    it = iter(seq)
    def node():
        c = next(it)
        if c in IDC2 or c in IDC3:
            kids = []
            for _ in range(3 if c in IDC3 else 2):
                k = node()
                kids.extend(k if isinstance(k, list) else [k])  # безымянное — в родителя
            return kids
        if c in PLACE: raise Unknown(c)
        return c
    r = node()
    return r if isinstance(r, list) else [r]
def tree(c, depth=0, seen=()):
    shown, nm = name_of(c)
    if nm and depth > 0:
        return {"c": shown, "name": nm, "kids": []}
    seq = ids.get(c, c)
    if seq == c or c in seen or len(seen) > 6:
        return {"c": shown, "name": nm, "kids": []}
    kids = [tree(k, depth + 1, seen + (c,)) for k in parse(seq)]
    return {"c": shown, "name": nm if depth == 0 else None, "kids": kids}
def render(t):
    if t["name"]:
        return f"{t['c']} '{t['name']}'"
    out = [t["c"]]
    def walk(n, indent):
        for i, k in enumerate(n["kids"]):
            last = i == len(n["kids"]) - 1
            out.append(f"{indent}{'└── ' if last else '├── '}{k['c']}" + (f" '{k['name']}'" if k["name"] else ""))
            if not k["name"]:
                walk(k, indent + ("    " if last else "│   "))
    walk(t, "")
    return "\n".join(out)
if __name__ == "__main__":
    import sys
    for ch in sys.argv[2]:
        try: print(render(tree(ch)))
        except Unknown as e: print(ch, "— неизвестный компонент", e)
