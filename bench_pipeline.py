"""Замер конвейера SubVoice без игры: настоящие OCR, выбор голоса, Gemini TTS и аудиоустройство.

Вместо экрана в область субтитров «показываются» нарисованные субтитры (снимок экрана при этом
всё равно делается — чтобы его время было честным), вместо звука в устройство пишется тишина.
Статистика имён, speakers.json и кэш озвучки не трогаются: кэш и результат — во временной папке.

Запуск: python bench_pipeline.py <папка для результата>
Результат: <папка>/timeline.jsonl и <папка>/timeline.html
"""
import os
import sys
import threading
import time
import tkinter as tk

from PIL import Image, ImageDraw, ImageFont

import subvoice as sv
import timeline_report

OUT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "bench_out")
os.makedirs(OUT, exist_ok=True)

# реплики как в обычном диалоге; последние две повторяются — проверка пути «из кэша»
LINES = [
    ("Джейсон", "Слушай, я тут подумал. Может, сначала заедем к Брайану?"),
    ("Лусия", "Сейчас? Уже поздно, он наверняка спит."),
    ("Джейсон", "Он никогда не спит. Особенно когда дело касается денег."),
    ("Лусия", "Ладно. Но если он опять начнёт про свою лодку, я ухожу."),
    ("Кэл", "Ребята, я слышу полицейскую частоту. Они в двух кварталах."),
    ("Джейсон", "Понял. Уходим через переулок."),
    ("Лусия", "Держись ближе ко мне."),
    ("Брайан", "О, гости! Заходите, только обувь не снимайте."),
    ("Джейсон", "Понял. Уходим через переулок."),
    ("Лусия", "Держись ближе ко мне."),
]
GAP = 0.35  # с между субтитрами (пустой экран)

sv.TIMELINE_PATH = os.path.join(OUT, "timeline.jsonl")
sv.CACHE_DIR = os.path.join(OUT, "cache")
if os.path.exists(sv.TIMELINE_PATH):
    os.remove(sv.TIMELINE_PATH)
sv.SpeakerResolver._save = lambda self: None
sv.SpeakerResolver._count = lambda self, *a, **k: None
sv.SpeakerResolver.flush_stats = lambda self: None

# ---- звук: настоящее устройство, но тишина ----
_RealOut = sv.sd.RawOutputStream


class SilentOut:
    def __init__(self, **kw):
        self.s = _RealOut(**kw)

    def __enter__(self):
        self.s.__enter__()
        return self

    def __exit__(self, *a):
        return self.s.__exit__(*a)

    def write(self, b):
        self.s.write(b"\x00" * len(b))


sv.sd.RawOutputStream = SilentOut

# ---- «экран»: расписание субтитров ----
cfg = sv.load_config()
W, H = cfg["region"]["width"], cfg["region"]["height"]
try:
    FONT = ImageFont.truetype("C:/Windows/Fonts/segoeui.ttf", 30)
except OSError:
    FONT = ImageFont.load_default()


def render(text):
    img = Image.new("RGB", (W, H), (28, 30, 34))
    if text:
        dr = ImageDraw.Draw(img)
        words, rows, cur = text.split(), [], ""
        for w in words:  # перенос строк по ширине
            t = (cur + " " + w).strip()
            if dr.textlength(t, font=FONT) > W - 60:
                rows.append(cur); cur = w
            else:
                cur = t
        rows.append(cur)
        y = (H - 40 * len(rows)) // 2
        for r in rows:
            x = (W - dr.textlength(r, font=FONT)) // 2
            dr.text((x, y), r, font=FONT, fill=(245, 245, 245))
            y += 40
    return img


schedule, t = [], 1.0  # (начало, конец, картинка); время от старта
for who, text in LINES:
    dur = max(2.0, len(text) / 14 + 0.8)  # как держится субтитр в игре
    schedule.append((t, t + dur, render(f"{who}: {text}")))
    t += dur + GAP
END = t
BLANK = render("")
T0 = None


class Shot:
    def __init__(self, img):
        self.size, self.rgb = img.size, img.tobytes()


class FakeMSS:
    def __init__(self):
        self.real = _RealMSS()

    def __enter__(self):
        self.real.__enter__()
        return self

    def __exit__(self, *a):
        return self.real.__exit__(*a)

    def grab(self, region):
        self.real.grab(region)  # настоящий снимок — ради честного времени
        now = time.time() - T0
        img = next((im for a, b, im in schedule if a <= now < b), BLANK)
        return Shot(img)


_RealMSS = sv.mss.MSS
sv.mss.MSS = FakeMSS


def main():
    global T0
    root = tk.Tk()
    root.withdraw()
    app = sv.App(root)
    app.voice.set(sv.AUTO_VOICE)

    def drive():
        global T0
        T0 = time.time()
        app.running = True
        threading.Thread(target=app.ocr_loop, daemon=True).start()
        time.sleep(END + 0.5)
        app.running = False
        # ждём, пока всё доиграет
        deadline = time.time() + 90
        while time.time() < deadline and (app.audio_q.qsize() or app.ahead_chars):
            time.sleep(0.2)
        time.sleep(0.5)
        root.after(0, root.quit)

    threading.Thread(target=drive, daemon=True).start()
    root.mainloop()
    log = app.log.get("1.0", "end").strip()
    print(log)
    timeline_report.SRC = sv.TIMELINE_PATH
    print("HTML:", timeline_report.build(os.path.join(OUT, "timeline.html")))


if __name__ == "__main__":
    main()
