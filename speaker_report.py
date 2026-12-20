"""Отчёт по говорящим: кто сколько говорит, каким голосом, и где распределение голосов стоит поправить.

Источники: speaker_stats.json (счётчики реплик, пишет SubVoice), speakers.json (пол, «имя/роль», закреплённый голос),
voices.json (профили, важные персонажи, запас голосов). Результат — speaker_report.md рядом со скриптом.

Запуск: python speaker_report.py   (или кнопка «Отчёт по именам» в SubVoice)
"""
import difflib
import json
import os
import time
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
PROMOTE_AT = 15  # столько реплик у второстепенного персонажа — повод дать ему собственный голос
HINT_AT = 0.65   # сходство с именем важного персонажа, при котором подсказываем «похоже на…»


def _load(name, default):
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _ratio(a, b):
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def build(path=None):
    stats = _load("speaker_stats.json", {})
    speakers = _load("speakers.json", {})
    voices = _load("voices.json", {"profiles": {}})
    profiles = voices.get("profiles", {})
    characters = voices.get("characters", {})
    char_keys = set(characters.values())
    pools = voices.get("pools", {})
    named_pool = {g: pools.get("named", {}).get(g, []) for g in ("male", "female")}
    generic_pool = {g: pools.get("generic", {}).get(g, []) for g in ("male", "female")}
    pname = lambda k: profiles.get(k, {}).get("name", k or "—")

    total = sum(s["lines"] for s in stats.values())
    out = [f"# Отчёт по говорящим", "",
           f"Сформирован {time.strftime('%Y-%m-%d %H:%M')}. Всего реплик с учётом: **{total}**, "
           f"разных написаний имён: **{len(stats)}**.", ""]
    if not stats:
        out += ["Статистики пока нет: она собирается в режиме «Авто: голос по имени говорящего» во время игры."]

    # группировка написаний по персонажу (canonical) — ошибки OCR сливаются с оригиналом
    groups = defaultdict(lambda: {"lines": 0, "spellings": [], "profile": None, "last": ""})
    for low, s in stats.items():
        g = groups[s.get("canonical") or s["name"]]
        g["lines"] += s["lines"]
        g["spellings"].append((s["name"], s["lines"]))
        g["profile"] = s.get("profile")
        g["last"] = max(g["last"], s.get("last_seen", ""))
    kind_of = {e["name"]: e.get("kind") for e in speakers.values()}
    generic_keys = {k for g in generic_pool.values() for k in g}
    for c, g in groups.items():  # вид неизвестен (Gemini ещё не ответил) — роль, если озвучено голосом массовки
        if not kind_of.get(c) and g["profile"] in generic_keys and not c.startswith("—"):
            kind_of[c] = "role"
    # ошибки OCR второстепенных («М-энди», «Кентоњ») сливаем с оригиналом: тот же голос и похожее имя
    names = sorted((c for c in groups if groups[c]["profile"] not in char_keys), key=lambda c: -groups[c]["lines"])
    for i, main in enumerate(names):
        if main not in groups:
            continue
        for other in names[i + 1:]:
            if other in groups and groups[other]["profile"] == groups[main]["profile"] and _ratio(main, other) >= 0.75:
                g, o = groups[main], groups.pop(other)
                g["lines"] += o["lines"]
                g["spellings"] += o["spellings"]
                kind_of.setdefault(main, kind_of.get(other))

    # 1. важные персонажи
    by_char = defaultdict(lambda: {"lines": 0, "spellings": []})
    for canon, g in groups.items():
        if g["profile"] in char_keys:
            by_char[g["profile"]]["lines"] += g["lines"]
            by_char[g["profile"]]["spellings"] += g["spellings"]
    out += ["## 1. Важные персонажи (собственный голос)", "",
            "| Персонаж | Реплик | Как написан в субтитрах |", "|---|---:|---|"]
    for key in sorted(char_keys, key=lambda k: -by_char[k]["lines"]):
        c = by_char[key]
        sp = ", ".join(f"{n} ×{k}" for n, k in sorted(c["spellings"], key=lambda x: -x[1])) or "ещё не встречался"
        out.append(f"| {pname(key)} | {c['lines']} | {sp} |")
    out.append("")

    # 2. второстепенные с именем — главный раздел для поиска неузнанных важных персонажей
    shared = defaultdict(list)
    for canon, g in groups.items():
        if g["profile"] not in char_keys:
            shared[g["profile"]].append(canon)
    rows = []
    for canon, g in groups.items():
        if g["profile"] in char_keys or canon.startswith("—") or kind_of.get(canon) == "role":
            continue
        # на кого из важных персонажей похоже — ловит неугаданное написание («Дрекван» ≈ «Дре'Куан»)
        best = max(characters, key=lambda a: _ratio(canon, a), default=None)
        hint = ""
        if best and _ratio(canon, best) >= HINT_AT:
            hint = f"похоже на «{best}» → {pname(characters[best])} ({_ratio(canon, best):.0%})"
        mark = " ⚠ общий" if len(shared[g["profile"]]) > 1 else ""
        rows.append((g["lines"], canon, pname(g["profile"]) + mark, hint))
    out += ["## 2. Второстепенные персонажи с именем", "",
            "Если здесь оказался важный персонаж (подсказка «похоже на…»), его написание не узнано — добавьте его в "
            "`characters` в voices.json, например `\"Дрекван\": \"drequan\"`. Голос из запаса при этом освободится.",
            f"Персонажам с {PROMOTE_AT}+ репликами стоит дать собственный голос.", "",
            "| Персонаж | Реплик | Голос | Подсказка |", "|---|---:|---|---|"]
    for lines, canon, voice, hint in sorted(rows, reverse=True):
        flag = " 🔺" if lines >= PROMOTE_AT else ""
        out.append(f"| {canon}{flag} | {lines} | {voice} | {hint} |")
    if not rows:
        out.append("| — | | | |")
    out.append("")

    # 3. безымянные роли
    out += ["## 3. Безымянные роли (универсальные голоса)", "", "| Роль | Реплик | Голос |", "|---|---:|---|"]
    roles = [(g["lines"], c, pname(g["profile"])) for c, g in groups.items() if kind_of.get(c) == "role"]
    for lines, canon, voice in sorted(roles, reverse=True):
        out.append(f"| {canon} | {lines} | {voice} |")
    no_name = groups.get("— (без имени)", {}).get("lines", 0)
    out += ["", f"Реплик **без имени** (озвучены «{pname('default_male')}»): **{no_name}**"
            + (f" — {no_name / total:.0%} от всех. Если много, проверьте, не отрезает ли имя галочка «Только белый текст»."
               if total and no_name / total > 0.2 else "."), ""]

    # 4. запас голосов
    owners = defaultdict(list)
    for e in speakers.values():
        if e.get("profile") and not any(_ratio(e["name"], o) >= 0.8 for o in owners[e["profile"]]):
            owners[e["profile"]].append(e["name"])
    out += ["## 4. Запас голосов", ""]
    for title, pool in (("Персонажи с именем", named_pool), ("Массовка", generic_pool)):
        for g, label in (("male", "мужские"), ("female", "женские")):
            keys = pool[g]
            busy = [k for k in keys if owners.get(k)]
            out.append(f"**{title}, {label}:** занято {len(busy)} из {len(keys)}")
            for k in keys:
                who = ", ".join(owners.get(k, [])) or "свободен"
                out.append(f"- {pname(k)}: {who}")
            out.append("")

    # 5. варианты написания (ошибки OCR), слитые с оригиналом
    variants = [(c, g["spellings"]) for c, g in groups.items() if len(g["spellings"]) > 1]
    if variants:
        out += ["## 5. Варианты написания (ошибки OCR)", "",
                "Проверьте, что здесь не склеены разные персонажи (например, «Джексон» с «Джейсоном»).", ""]
        for canon, sp in sorted(variants, key=lambda x: -sum(n for _, n in x[1])):
            out.append(f"- **{canon}** ← " + ", ".join(f"{n} ×{k}" for n, k in sorted(sp, key=lambda x: -x[1])))
        out.append("")

    path = path or os.path.join(BASE, "speaker_report.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return path


if __name__ == "__main__":
    print(build())
