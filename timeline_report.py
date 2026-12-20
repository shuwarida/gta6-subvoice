"""Водопад этапов озвучки: от появления субтитра на экране до конца звучания, по каждой реплике.

Источник — timeline.jsonl (пишет SubVoice при воспроизведении каждой реплики). Учитываются только реплики
основной модели, в том числе взятые из её кэша; реплики запасной модели отбрасываются. Результат — timeline.html рядом со скриптом.

Запуск: python timeline_report.py   (или кнопка «Таймлайн» в SubVoice)
"""
import json
import os
import time

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "timeline.jsonl")
OUT = os.path.join(BASE, "timeline.html")
PRIMARY = "vertex-flash"  # id основной модели, первый в ROUTES (subvoice.py)


def load():
    rows = []
    try:
        with open(SRC, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return rows


def build(path=OUT):
    primary = PRIMARY
    rows = load()
    kept = [r for r in rows if r.get("route") == primary and r.get("t_seen")]
    data = {"primary": primary, "total": len(rows), "excluded": len(rows) - len(kept),
            "built": time.strftime("%Y-%m-%d %H:%M"), "rows": kept}
    with open(os.path.join(BASE, "timeline_template.html"), encoding="utf-8") as f:
        html = f.read()
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html.replace("/*__DATA__*/null", payload))
    return path


if __name__ == "__main__":
    p = build()
    print(p)
    os.startfile(p)
