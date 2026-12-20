"""SubVoice: читает русские субтитры с экрана (Windows OCR) и озвучивает их по очереди."""
import asyncio
import base64
import ctypes
import difflib
import hashlib
import io
import json
import os
import queue
import re
import tempfile
import threading
import wave
import zlib
import winsound
import time
import tkinter as tk
from tkinter import ttk

import edge_tts
import mss
import numpy as np
import requests
import sounddevice as sd
from PIL import Image, ImageOps
from playsound3 import playsound
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapDecoder
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.media.speechsynthesis import SpeechSynthesizer
from winrt.windows.storage.streams import DataReader, DataWriter, InMemoryRandomAccessStream

try:  # физические пиксели, чтобы область совпадала со скриншотом при масштабе 125%/150%
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
# ("win", имя голоса Windows) — синтез ~10 мс, офлайн; ("edge", id) — красивее, но 1–5 с на фразу и нужен интернет
VOICES = {
    "OpenAI Ash (муж.) — живой": ("openai", "ash"),
    "OpenAI Onyx (муж., низкий) — живой": ("openai", "onyx"),
    "OpenAI Coral (жен.) — живой": ("openai", "coral"),
    "OpenAI Nova (жен.) — живой": ("openai", "nova"),
    "Ирина — быстро, офлайн": ("win", "Microsoft Irina"),
    "Павел — быстро, офлайн": ("win", "Microsoft Pavel"),
    "Светлана — красиво, медленно": ("edge", "ru-RU-SvetlanaNeural"),
    "Дмитрий — красиво, медленно": ("edge", "ru-RU-DmitryNeural"),
}
DEFAULTS = {
    "region": None, "voice": "Авто: голос по имени говорящего (Gemini)",
    "rate": 25, "scan_interval": 0.2, "white_only": True, "max_speedup": 45,
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    for old_key in ("source", "translator", "interval", "max_queue"):
        cfg.pop(old_key, None)
    if cfg["voice"] not in VOICES:
        cfg["voice"] = DEFAULTS["voice"]
    return cfg


def load_env():
    """Читает .env рядом со скриптом (OPENAI_API_KEY=...) без лишних зависимостей."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


load_env()


_http = requests.Session()  # keep-alive: не открываем TLS-соединение на каждую фразу


OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
TTS_INSTRUCTIONS = (
    "Ты актёр русского дубляжа криминального боевика. Говори естественно, разговорно и эмоционально, "
    "передавай интонацию реплики (злость, сарказм, страх), без дикторской манерности. Темп: {pace}."
)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VOICES_PATH = os.path.join(BASE_DIR, "voices.json")  # профили персонажей: голос Gemini + стиль речи
CACHE_DIR = os.path.join(BASE_DIR, "voice_cache")  # озвученные реплики: <голос>/<хэш>.wav + lines.jsonl с текстами
SAMPLE_RATE = 24000
# добавляется к стилю каждого персонажа Gemini: без неё модель играет «кино» — медленно и с паузами
GEMINI_LIVE_STYLE = ("живая разговорная речь, как у настоящего человека в жизни, а не диктор или актёр озвучки; "
                     "бодрый естественный темп, без затянутых пауз и растягивания слов")
MAX_PAUSE = 0.18  # сек.: паузы длиннее этого внутри и по краям фразы ужимаются до него
SPEEDUP_STEP = 15  # % ускорения речи за каждую фразу, ждущую в очереди
CHARS_PER_SEC = 14  # примерная скорость русской речи TTS — чтобы оценить, когда реплика зазвучит
SYNTH_MARGIN = 2.5  # сек. на сам синтез: столько оставляем про запас при ожидании лучшей модели


def load_voices():
    try:
        with open(VOICES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"profiles": {}}


VOICE_PROFILES = load_voices()
AUTO_VOICE = "Авто: голос по имени говорящего (Gemini)"
VOICES = {AUTO_VOICE: ("auto", None), **VOICES}
for _key, _p in VOICE_PROFILES.get("profiles", {}).items():
    VOICES[f"Gemini: {_p['name']}"] = ("gemini", _key)

# «Франклин: текст» / «Сотрудник полиции: текст» → имя + реплика. Имя — до 3 слов, сразу за ним двоеточие.
_NAME_TAIL = r"[\w'’-]*(?:\s+[\w'’-]+){0,2}"  # остаток первого слова + ещё до 2 слов
# в начале строки регистр любой: OCR иногда читает «мэнди:» с маленькой буквы
# OCR портит префикс: «.Кентон;», «,лусия:», «Луси“:», «Маттиа,:», «l<eHT0H:» — берём всё до первого : или ;
# (не дальше 40 символов) и чистим функцией clean_name
SPEAKER_START_RE = re.compile(r"^[\W_]*([^:;：\n]{1,40}?)\s*([:;：])\s*(.*)$", re.S)
# латиница и цифры, похожие на кириллицу (OCR путает): применяем, только если имя не чисто латинское
_LOOKALIKE = [("l<", "к"), ("|<", "к"), ("I<", "к"), ("a", "а"), ("A", "А"), ("B", "В"), ("c", "с"), ("C", "С"),
              ("e", "е"), ("E", "Е"), ("H", "Н"), ("K", "К"), ("k", "к"), ("M", "М"), ("o", "о"), ("O", "О"),
              ("0", "о"), ("p", "р"), ("P", "Р"), ("T", "Т"), ("x", "х"), ("X", "Х"), ("y", "у"), ("Y", "У"),
              ("u", "и"), ("3", "з"), ("6", "б")]
# в середине (OCR склеил хвост прошлой реплики с новой): только после конца предложения и с заглавной
SPEAKER_MID_RE = re.compile(rf"[.!?…»\"]\s+([A-ZА-ЯЁ]{_NAME_TAIL})\s*[:：]\s*")
SPEAKERS_PATH = os.path.join(BASE_DIR, "speakers.json")  # имя → пол; можно править руками
STATS_PATH = os.path.join(BASE_DIR, "speaker_stats.json")
TIMELINE_PATH = os.path.join(BASE_DIR, "timeline.jsonl")  # этапы каждой реплики — для водопада (timeline_report.py)  # сколько реплик у какого имени и каким голосом озвучено
GENDER_MODEL = "gemini-flash-lite-latest"
STICKY_SECONDS = 7  # реплика без имени в течение стольких секунд после предыдущей — тот же говорящий
MALE_NAMES_ON_A = {"никита", "илья", "кузьма", "фома", "лука", "саша", "миша", "гриша", "паша", "дима",
                   "вова", "лёша", "леша", "женя", "коля", "толя", "ваня", "петя", "федя", "сеня", "юра"}


def clean_name(raw):
    """Чистит имя от мусора OCR: «Луси.я» → «Лусия», «l<eHT0H» → «Кентон», «ДЖеЙСOН» → «Джейсон».
    Возвращает None, если после чистки это не похоже на имя (1–3 слова из букв)."""
    s = raw.strip()
    has_cyr = re.search(r"[А-Яа-яЁё]", s)
    has_digit_or_junk = re.search(r"[0-9<|]", s)
    if has_cyr or (has_digit_or_junk and re.search(r"[A-Za-z]", s)):
        for a, b in _LOOKALIKE:
            s = s.replace(a, b)
    s = re.sub(r"[^\w\s'’-]|[\d_]", "", s)  # точки, запятые, кавычки и т.п. внутри имени — мусор OCR
    words = [w.strip("'’-") for w in s.split()]
    words = [w for w in words if w]
    if not 1 <= len(words) <= 3 or len("".join(words)) < 2:
        return None
    fixed = []
    for w in words:
        tail = w[1:]
        # «ДЖеЙСOН», «человеК» → обычный регистр; «УДО», «ДЖЕЙСОН» (всё заглавными) — оставляем
        fixed.append(w if tail.isupper() and len(tail) > 1 else w[:1] + tail.lower())
    name = " ".join(fixed)
    return name[:1].upper() + name[1:]


def split_speaker(text, is_known=None):
    """Возвращает (имя или None, реплика без имени). Если в тексте две реплики — берём последнюю:
    первая — хвост уже озвученной фразы. «Имя;» вместо «Имя:» (OCR) принимаем, только если имя знакомое
    (is_known) — иначе «Ладно; пошли» потеряло бы слово «Ладно»."""
    mid = list(SPEAKER_MID_RE.finditer(text))
    if mid:
        name, rest = clean_name(mid[-1].group(1)), text[mid[-1].end():]
        if name:
            return name, rest.strip()
    m = SPEAKER_START_RE.match(text)
    if not m:
        return None, text
    name, sep, rest = clean_name(m.group(1)), m.group(2), m.group(3)
    if not name or (sep == ";" and not (is_known and is_known(name))):
        return None, text
    return name, rest.strip()


ROLE_WORDS = {  # первое слово безымянной роли — до ответа Gemini угадываем «роль или имя» по нему
    "сотрудник", "сотрудница", "сотрудницы", "полицейский", "полицейская", "коп", "офицер", "охранник", "охранница",
    "незнакомец", "незнакомка", "незнакомки", "незнакомый", "незнакомая", "местный", "местная", "местные",
    "прохожий", "прохожая", "водитель", "продавец", "продавщица", "бармен", "барменша", "официант", "официантка",
    "диспетчер", "репортёр", "репортер", "ведущий", "ведущая", "диджей", "пилот", "бандит", "грабитель",
    "мужчина", "женщина", "парень", "девушка", "клиент", "клиентка", "заложник", "заложница", "агент", "детектив",
    "помощник", "помощница", "голос", "толпа", "все", "фанат", "фанатка", "турист", "туристка", "житель", "жительница",
}


class SpeakerResolver:
    """Подбирает профиль голоса по имени говорящего.
    1) главные персонажи из voices.json → characters (нечёткое сравнение: OCR коверкает имена);
    2) speakers.json: закреплённый за персонажем голос ("profile" — можно поменять руками);
    3) ошибка OCR уже известного имени — голос оригинала;
    4) новый персонаж: с именем — первый свободный голос из запаса pools.named (закрепляется навсегда),
       безымянная роль — один из универсальных pools.generic (по хэшу роли).
    Пол и «имя или роль» определяет Gemini в фоне; до его ответа — угадываем по слову."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending, self._failed = set(), {}
        self.stats, self._stats_saved, self._stats_dirty = self._load_stats(), 0.0, False
        try:
            with open(SPEAKERS_PATH, encoding="utf-8") as f:
                self.known = json.load(f)
        except Exception:
            self.known = {}
        before = {k: e.get("profile") for k, e in self.known.items()}
        for low in list(self.known):  # закрепляем голоса за всеми, у кого их ещё нет (по порядку появления)
            self._assign_profile(low)
        if any(self.known[k].get("profile") != v for k, v in before.items()):
            self._save()

    def _save(self):
        with open(SPEAKERS_PATH, "w", encoding="utf-8") as f:
            json.dump(self.known, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _guess(name):
        first = name.split()[0].lower()
        if first in MALE_NAMES_ON_A:
            return "male"
        return "female" if first[-1:] in ("а", "я", "a") else "male"

    @staticmethod
    def _guess_kind(name):
        words = name.split()
        if words[0].lower() in ROLE_WORDS:
            return "role"
        if len(words) > 1 and words[1][:1].islower():  # «Местная жительница», «Сотрудник полиции»
            return "role"
        return "name"

    @staticmethod
    def _ask_gemini(name):
        """Возвращает (пол, вид): пол male/female/unknown, вид name (собственное имя) или role (безымянная роль)."""
        body = {"contents": [{"parts": [{"text":
                    "Это имя или роль говорящего персонажа из русских субтитров видеоигры (вероятно, GTA). "
                    "Определи пол персонажа, учитывая известных персонажей игры. Если это роль или профессия, а не имя, "
                    "определи пол по грамматическому роду слова (сотрудник — male, сотрудница — female). "
                    "kind: name — у персонажа собственное имя или прозвище (Брайан, Мэнди, Пилот Пит); "
                    "role — безымянная роль или описание (Сотрудник полиции, Незнакомец, Охранник, Местная жительница). "
                    f"Имя: «{name}»"}]}],
                "generationConfig": {"responseMimeType": "application/json", "responseSchema": {
                    "type": "OBJECT", "required": ["gender", "kind"],
                    "properties": {"gender": {"type": "STRING", "enum": ["male", "female", "unknown"]},
                                   "kind": {"type": "STRING", "enum": ["name", "role"]}}}}}
        r = _http.post(f"https://generativelanguage.googleapis.com/v1beta/models/{GENDER_MODEL}:generateContent",
                       json=body, timeout=8, headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")})
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        ans = json.loads(next(p["text"] for p in parts if "text" in p))
        return ans["gender"], ans.get("kind", "name")

    @staticmethod
    def _close(a, b):
        """Похожи ли два имени с точностью до ошибки OCR. Короткие имена (до 4 букв) сравниваем строго:
        та же длина и не больше одной отличающейся буквы — иначе «Кайл» ≈ «Кэл», «Бет» ≈ «Берт»."""
        if min(len(a), len(b)) <= 4:
            return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1 and a != b or a == b
        return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8

    @staticmethod
    def _same_gender_ending(a, b):
        """«Сотрудник» и «Сотрудница» похожи на 90%, но это разные люди: не склеиваем, если у одного
        первое слово кончается на -а/-я/-ы/-и (род, число), а у другого нет."""
        fa, fb = a.split()[0][-1:], b.split()[0][-1:]
        return fa == fb or not ({fa, fb} & {"а", "я", "ы", "и"})  # -ы/-и: «Сотрудницы», «Незнакомки»

    def _similar_known(self, name, before=None):
        """OCR коверкает имена («ЧБрайан», «Кентоњ»): ищем почти совпадающее уже известное имя.
        before — искать только среди записей, встреченных раньше этой (для наследования голоса)."""
        low = name.lower()
        best, score = None, 0.0
        for k, entry in list(self.known.items()):
            if k == before:
                break
            if k == low or not self._same_gender_ending(low, k) or not self._close(low, k):
                continue
            s = difflib.SequenceMatcher(None, low, k).ratio()
            if s > score:
                best, score = entry, s
        return best

    def _known_by_word(self, name):
        """«То воою Кентон», «Сэр- Тодд Банкрофт»: мусор OCR вокруг уже известного имени.
        Ищем персонажа с именем (не роль) по отдельному слову — с конца, точное совпадение, от 4 букв."""
        words = name.lower().split()
        if len(words) < 2:
            return None
        for w in reversed(words):
            entry = self.known.get(w)
            if len(w) >= 4 and entry and entry.get("kind") == "name":
                return entry
        return None

    @staticmethod
    def _pool(kind, gender):
        profiles = VOICE_PROFILES.get("profiles", {})
        pools = VOICE_PROFILES.get("pools", {})
        group = pools.get("named" if kind == "name" else "generic", {})
        pool = [p for p in group.get(gender, []) if p in profiles]
        if not pool and kind == "name":  # запас персонажей не задан — берём универсальные
            pool = [p for p in pools.get("generic", {}).get(gender, []) if p in profiles]
        return pool or ([f"default_{gender}"] if f"default_{gender}" in profiles else ["default_male"])

    def _pick(self, name, gender, kind, exclude_low=None):
        """Голос для нового персонажа. С именем — первый свободный из запаса (уникальный, пока не кончится запас),
        роль — универсальный по хэшу. Хэш стабилен: персонаж звучит одинаково и после перезапуска."""
        pool = self._pool(kind, gender)
        if kind == "name":
            used = {e.get("profile") for k, e in self.known.items() if k != exclude_low}
            free = [p for p in pool if p not in used]
            if free:
                return free[0]
        return pool[zlib.crc32(name.lower().encode("utf-8")) % len(pool)]

    def _assign_profile(self, low):
        """Закрепляет голос за записью speakers.json: вариант имени (ошибка OCR) наследует голос
        раньше встреченного похожего имени, иначе — новый голос из запаса."""
        entry = self.known[low]
        profiles = VOICE_PROFILES.get("profiles", {})
        character = self._character(entry["name"])
        if character:  # важный персонаж — его собственный голос; если раньше ему выдали голос из запаса
            entry["profile"] = character  # (имя не узнали), запись перезаписывается и голос запаса освобождается
            return character
        parent = self._known_by_word(entry["name"])  # «То воою Кентон» — голос Кентона, свой слот освобождается
        if parent and parent["gender"] == entry["gender"] and parent.get("profile") in profiles:
            entry["profile"] = parent["profile"]
            return parent["profile"]
        key = entry.get("profile")
        if key in profiles and profiles[key].get("gender") == entry["gender"]:
            return key
        parent = self._similar_known(entry["name"], before=low)
        if parent and parent["gender"] == entry["gender"] and parent.get("profile") in profiles:
            key = parent["profile"]
        else:
            key = self._pick(entry["name"], entry["gender"], entry.get("kind") or self._guess_kind(entry["name"]), low)
        entry["profile"] = key
        return key

    def _ask_in_background(self, name):
        """Спрашиваем Gemini в отдельном потоке, чтобы очередь озвучки не ждала ответа."""
        low = name.lower()
        with self._lock:
            if low in self._pending or time.time() - self._failed.get(low, 0) < 60:
                return
            self._pending.add(low)

        def work():
            try:
                gender, kind = self._ask_gemini(name)
                if gender in ("male", "female"):
                    with self._lock:
                        self.known[low] = {"name": name, "gender": gender, "kind": kind, "source": "gemini"}
                        self._assign_profile(low)
                        self._save()
                else:
                    self._failed[low] = time.time()
            except Exception:
                self._failed[low] = time.time()  # повторим не раньше чем через минуту
            finally:
                with self._lock:
                    self._pending.discard(low)

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _character(name):
        """Персонажи из voices.json → characters. Сравнение нечёткое: OCR пишет «Дщейсон», «Люсuя» и т.п."""
        profiles = VOICE_PROFILES.get("profiles", {})
        bound = {k.lower(): v for k, v in VOICE_PROFILES.get("characters", {}).items() if v in profiles}
        low = name.lower()
        words = low.split()
        # полное имя, первое слово («Джейсон (по рации)»), затем остальные с конца: OCR приклеивает
        # подсказки интерфейса перед именем («О ПЕРЕДВИНУТЬ Кэл», «Удерживайте или Джейсон»)
        for i, cand in enumerate(dict.fromkeys([low, words[0]] + words[:0:-1])):
            if cand in bound:
                return bound[cand]
            if i >= 2 and len(cand) < 5:  # не первое слово и короткое — только точное совпадение («две» ≠ «Дре»)
                continue
            # OCR съел последнюю букву: «Луси“» → «Луси» от «Лусия»
            cut = [k for k in bound if len(cand) >= 4 and len(k) == len(cand) + 1 and k.startswith(cand)]
            if cut:
                return bound[cut[0]]
            # «Мать Люсии», «Друг Джейсона» — имя в косвенном падеже: это другой человек
            close = [k for k in bound if SpeakerResolver._close(cand, k)
                     and not (i >= 2 and SpeakerResolver._declined(cand, k))]
            if close:
                return bound[max(close, key=lambda k: difflib.SequenceMatcher(None, cand, k).ratio())]
        return None

    @staticmethod
    def _declined(cand, k):
        """cand — имя k в косвенном падеже: «джейсона» от «джейсон», «люсии» от «люсия»."""
        if len(cand) > len(k) and cand.startswith(k[:-1]):
            return True
        return len(cand) == len(k) and cand[:-1] == k[:-1] and k[-1] in "ая" and cand[-1] in "иыуеюо"

    def is_known(self, name):
        """Встречалось ли имя раньше (важный персонаж, speakers.json или его ошибка OCR)."""
        return bool(self._character(name) or name.lower() in self.known or self._similar_known(name))

    # ---------- статистика по именам ----------
    def _load_stats(self):
        try:
            with open(STATS_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def flush_stats(self):
        with self._lock:
            data = json.dumps(self.stats, ensure_ascii=False, indent=2)
            self._stats_dirty = False
        try:
            with open(STATS_PATH + ".tmp", "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(STATS_PATH + ".tmp", STATS_PATH)
        except OSError:
            pass

    def _count(self, raw, canonical, key, source):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            s = self.stats.setdefault((raw or "—").lower(), {"name": raw or "— (без имени)", "lines": 0, "first_seen": now})
            s.update(lines=s["lines"] + 1, last_seen=now, canonical=canonical, profile=key, source=source)
            self._stats_dirty = True
        if time.time() - self._stats_saved > 5:  # пишем на диск не чаще раза в 5 с (и при выходе)
            self._stats_saved = time.time()
            self.flush_stats()

    def resolve(self, name):
        """Возвращает (ключ профиля, пол, источник) и считает реплику в статистике. Никогда не ждёт сети."""
        key, gender, source, canonical = self._resolve(name)
        self._count(name, canonical, key, source)
        return key, gender, source

    def _resolve(self, name):
        profiles = VOICE_PROFILES.get("profiles", {})
        if not name:
            return "default_male", "male", "нет имени", "— (без имени)"
        key = self._character(name)
        if key:
            return key, profiles[key].get("gender", "male"), "персонаж", profiles[key]["name"]
        low = name.lower()
        entry = self.known.get(low)
        source = None
        if not entry:
            entry = self._similar_known(name) or self._known_by_word(name)
            source = f"как {entry['name']}" if entry else None
        if entry:
            key = entry.get("profile")
            if key not in profiles or profiles[key].get("gender") != entry["gender"]:
                with self._lock:
                    key = self._assign_profile(entry["name"].lower()) if entry["name"].lower() in self.known else None
            if key in profiles:
                return key, entry["gender"], source or entry.get("source", ""), entry["name"]
        # новый персонаж: сейчас — угадываем пол и «имя/роль», Gemini спросим в фоне;
        # голос выбираем тем же правилом, каким его потом закрепим, чтобы не менялся после ответа
        self._ask_in_background(name)
        gender, kind = self._guess(name), self._guess_kind(name)
        return self._pick(name, gender, kind), gender, "по окончанию", name


def time_stretch(pcm: bytes, speed: float, sr=SAMPLE_RATE) -> bytes:
    """Ускоряет речь без изменения высоты голоса (WSOLA): режем на перекрывающиеся окна по 40 мс,
    берём их из исходника с шагом ×speed и подстраиваем каждое окно по корреляции, чтобы не было щелчков."""
    if speed <= 1.01 or len(pcm) < 4 * sr // 10:
        return pcm
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    frame = sr // 25                      # 40 мс
    hop_out = frame // 2                  # 50% перекрытия в выходе
    hop_in = hop_out * speed
    tol = frame // 4                      # насколько можно сдвинуть окно в поиске лучшего стыка
    win = np.hanning(frame).astype(np.float32)
    n_frames = int((len(x) - frame - tol) / hop_in)
    if n_frames < 2:
        return pcm
    out = np.zeros(n_frames * hop_out + frame, dtype=np.float32)
    norm = np.zeros_like(out)
    pos = 0
    for k in range(n_frames):
        if k:
            natural = x[pos + hop_out: pos + hop_out + frame]  # как продолжился бы предыдущий фрагмент
            target = int(k * hop_in)
            lo, hi = max(0, target - tol), min(len(x) - frame, target + tol)
            region = x[lo: hi + frame]
            # корреляция на прореженном сигнале (×4) — быстрее и для выбора стыка достаточно точно
            corr = np.correlate(region[::4], natural[::4], "valid")
            pos = lo + int(np.argmax(corr)) * 4
        o = k * hop_out
        out[o: o + frame] += x[pos: pos + frame] * win
        norm[o: o + frame] += win
    out /= np.maximum(norm, 1e-3)
    return np.clip(out, -32768, 32767).astype(np.int16).tobytes()


def shrink_pauses(pcm: bytes, max_pause=MAX_PAUSE, sr=SAMPLE_RATE) -> bytes:
    """Ужимает тишину длиннее max_pause до max_pause — убирает «театральные» паузы между словами."""
    x = np.frombuffer(pcm, dtype=np.int16)
    step = sr // 100  # окна по 10 мс
    n = len(x) // step
    if n < 3:
        return pcm
    rms = np.sqrt((x[:n * step].astype(np.float32).reshape(n, step) ** 2).mean(axis=1))
    quiet = rms < max(300.0, rms.max() * 0.03)
    keep = int(max_pause * 100)
    parts, i = [], 0
    while i < n:
        j = i
        while j < n and quiet[j] == quiet[i]:
            j += 1
        if quiet[i] and j - i > keep:
            half = keep // 2  # оставляем края паузы, середину выкидываем — стыки остаются тихими
            parts += [x[i * step:(i + half) * step], x[(j - keep + half) * step:j * step]]
        else:
            parts.append(x[i * step:j * step])
        i = j
    parts.append(x[n * step:])
    return np.concatenate(parts).tobytes()


def _quiet_cut(buf: bytes, end: int, search=0.4, sr=SAMPLE_RATE) -> int:
    """Байтовая позиция ≤ end в самом тихом месте последних search секунд — там блок можно резать без щелчка."""
    x = np.frombuffer(buf[:end], dtype=np.int16)
    step = sr // 200  # 5 мс
    start = max(0, len(x) - int(search * sr))
    seg = x[start:start + (len(x) - start) // step * step].astype(np.float32)
    if len(seg) < step:
        return end
    e = (seg.reshape(-1, step) ** 2).mean(axis=1)
    return (start + int(np.argmin(e)) * step + step // 2) * 2


class LineCache:
    """Кэш озвучки: одинаковая реплика тем же голосом и стилем повторно не синтезируется."""

    _lock = threading.Lock()

    def __init__(self, voice_key, text, params):
        norm = re.sub(r"\s+", " ", text).strip().lower().replace("ё", "е")
        digest = hashlib.sha1(json.dumps([norm, params], ensure_ascii=False).encode("utf-8")).hexdigest()[:20]
        self.dir = os.path.join(CACHE_DIR, re.sub(r"[^\w.-]", "_", voice_key))
        self.path = os.path.join(self.dir, digest + ".wav")
        self.text, self.params = text, params

    def exists(self):
        return os.path.isfile(self.path)

    def save(self, pcm):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(SAMPLE_RATE); w.writeframes(pcm)
        os.replace(tmp, self.path)
        entry = {"file": os.path.basename(self.path), "text": self.text, "params": self.params,
                 "seconds": round(len(pcm) / 2 / SAMPLE_RATE, 2), "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        with self._lock, open(os.path.join(self.dir, "lines.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


class StreamSpeech:
    """Потоковый синтез: PCM 24 кГц приходит кусками, играть можно до окончания генерации.
    Скачивание всегда доводится до конца и сохраняется в кэш — даже если фразу выкинули из очереди."""

    def __init__(self, cache: LineCache):
        self.t = {"request": time.time()}  # отметки этапов для таймлайна (timeline.jsonl)
        self.audio_sec, self.attempts = 0.0, 0
        self.chunks = queue.Queue()
        self.cancel = threading.Event()
        self.cache = cache
        self.from_cache = cache.exists()
        if self.from_cache:
            with wave.open(cache.path, "rb") as w:
                pcm = w.readframes(w.getnframes())
            for i in range(0, len(pcm), 9600):
                self.chunks.put(pcm[i:i + 9600])
            self.chunks.put(None)
            self.audio_sec = len(pcm) / 2 / SAMPLE_RATE
            self.t["first_audio"] = self.t["synth_done"] = time.time()
        else:
            threading.Thread(target=self._fetch, daemon=True).start()

    def _pcm_stream(self):
        raise NotImplementedError

    RETRIES = 4  # при ошибке API (429 лимит, 5xx, обрыв сети) пробуем ещё, чтобы не терять фразу

    def _fetch(self):
        pcm, rest = bytearray(), b""
        try:
            for attempt in range(self.RETRIES):
                self.attempts = attempt + 1
                try:
                    for chunk in self._pcm_stream():
                        chunk = rest + chunk
                        n = len(chunk) // 2 * 2  # 16-бит сэмплы: не режем посередине
                        rest = chunk[n:]
                        if n:
                            self.t.setdefault("first_audio", time.time())
                            pcm += chunk[:n]
                            if not self.cancel.is_set():
                                self.chunks.put(chunk[:n])
                    break
                except Exception:
                    if pcm or attempt == self.RETRIES - 1:  # звук уже пошёл — повтор дал бы задвоение
                        raise
                    time.sleep(1.5 * 2 ** attempt)
            self.t["synth_done"] = time.time()
            self.audio_sec = len(pcm) / 2 / SAMPLE_RATE
            if pcm:
                self.cache.save(bytes(pcm))
        except Exception as e:
            self.chunks.put(e)
        finally:
            self.chunks.put(None)

    def _next_chunk(self):
        chunk = self.chunks.get(timeout=120)
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    BLOCK = SAMPLE_RATE * 2 * 6 // 5  # ~1.2 с: обрабатываем потоком такими блоками, не дожидаясь конца фразы

    def play(self, speed=1.0):
        """Играет по мере поступления: ужимает длинные паузы и ускоряет блоками, разрезая их в тихих местах."""
        self.proc_sec = 0.0
        with sd.RawOutputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16") as out:
            self.t["stream_open"] = time.time()

            def emit(pcm):
                t = time.time()
                self.t.setdefault("block_ready", t)  # первый блок набран — дальше обработка и звук
                pcm = time_stretch(shrink_pauses(pcm), speed)
                self.proc_sec += time.time() - t
                for i in range(0, len(pcm), 9600):
                    if self.cancel.is_set():
                        return
                    self.t.setdefault("play_start", time.time())
                    out.write(pcm[i:i + 9600])

            try:
                self._play_blocks(emit)
            finally:
                self.t["play_end"] = time.time()

    def _play_blocks(self, emit):
        buf = bytearray()
        while (chunk := self._next_chunk()) is not None:
            if self.cancel.is_set():
                return
            buf += chunk
            while len(buf) >= self.BLOCK:
                cut = _quiet_cut(bytes(buf), self.BLOCK)
                emit(bytes(buf[:cut]))
                del buf[:cut]
        if buf and not self.cancel.is_set():
            emit(bytes(buf))


def openai_request(text, voice, rate_pct):
    """Тело запроса OpenAI TTS и ключ кэша для него."""
    pace = "очень быстрый" if rate_pct >= 40 else "быстрый" if rate_pct >= 10 else "обычный"
    body = {"model": OPENAI_TTS_MODEL, "voice": voice, "input": text, "response_format": "pcm",
            "instructions": TTS_INSTRUCTIONS.format(pace=pace)}
    return body, LineCache(f"openai_{voice}", text, [OPENAI_TTS_MODEL, body["instructions"]])


def openai_stream(body):
    with _http.post("https://api.openai.com/v1/audio/speech", json=body, stream=True, timeout=30,
                    headers={"Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', '')}"}) as r:
        if not r.ok:
            raise RuntimeError(f"OpenAI TTS {r.status_code}: {r.text[:200]}")
        yield from r.iter_content(4800)


class OpenAiSpeech(StreamSpeech):
    def __init__(self, text, voice, rate_pct):
        self.body, cache = openai_request(text, voice, rate_pct)
        super().__init__(cache)

    def _pcm_stream(self):
        yield from openai_stream(self.body)


# Запасной голос OpenAI, когда все маршруты Gemini упёрлись в лимит: подбирается по полу персонажа
OPENAI_FALLBACK_VOICE = {"male": "ash", "female": "coral"}
GEMINI_COOLDOWN_DEFAULT = 60  # сек.; если Google прислал retryDelay — берём его
VERTEX_COOLDOWN_DEFAULT = 10  # сек.; у Vertex 429 — временная перегрузка, а не исчерпанная квота
# Маршруты синтеза по убыванию приоритета. У каждого маршрута свои лимиты, поэтому при нехватке
# идём к следующему. Голоса у Vertex и AI Studio разные (голоса не переносятся между сервисами):
# provider=vertex берёт voice_id из profile["vertex_voice_id"], aistudio — из profile["voice_id"].
# rpm: null — своего лимита в минуту нет (Vertex), число — лимит тарифа AI Studio (Tier 1 = 10).
DEFAULT_GEMINI_ROUTES = [
    {"id": "vertex-flash", "provider": "vertex", "model": "gemini-3.8-flash-tts", "rpm": None},
    {"id": "vertex-lite", "provider": "vertex", "model": "gemini-3.8-flash-lite-tts", "rpm": None},
    {"id": "aistudio-flash", "provider": "aistudio", "model": "gemini-3.8-flash-tts", "rpm": 10},
    {"id": "aistudio-lite", "provider": "aistudio", "model": "gemini-3.8-flash-lite-tts", "rpm": 10},
]
VOICE_FIELD = {"vertex": "vertex_voice_id", "aistudio": "voice_id"}


def gemini_routes():
    return VOICE_PROFILES.get("gemini_routes", DEFAULT_GEMINI_ROUTES)


_vertex_client = None
_vertex_lock = threading.Lock()


def vertex_client():
    """Клиент google-genai для Vertex AI по API-ключу (GOOGLE_API_KEY) — без OAuth во время игры."""
    global _vertex_client
    with _vertex_lock:
        if _vertex_client is None:
            from google import genai
            key = os.environ.get("GOOGLE_API_KEY")
            if not key:
                raise RuntimeError("GOOGLE_API_KEY не задан в .env")
            _vertex_client = genai.Client(vertexai=True, api_key=key)
        return _vertex_client


class GeminiLimited(Exception):
    pass


ERROR_LOG = os.path.join(BASE_DIR, "subvoice_errors.log")  # полный текст ответов API при ошибках


def log_error(msg):
    try:
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


class GeminiQuota:
    """Умная ротация маршрутов: Vertex Flash → Vertex Lite → AI Studio Flash → AI Studio Lite → OpenAI,
    с возвратом на лучший маршрут как можно раньше.
    - свой учёт запросов за минуту по маршрутам с лимитом (не ждём 429, знаем, когда освободится слот);
    - если лучший маршрут освободится раньше, чем реплика должна зазвучать, — ждём его, а не берём худший;
    - после 429 маршрут отдыхает не дольше минуты, затем его проверяет ОДИН пробный запрос:
      прошёл — все реплики возвращаются на него, снова 429 — ещё пауза. Дневной лимит — ждём сброса."""

    MAX_COOLDOWN = 60      # сек.: дольше не ждём, а пробуем снова (кроме дневного лимита)
    _lock = threading.Lock()
    _sent = {}             # маршрут → времена запросов за последнюю минуту
    _cooldown = {}         # маршрут → до какого момента не трогать (после 429)
    _probing = set()       # маршруты, по которым сейчас идёт пробный запрос после паузы

    @classmethod
    def _wait_for(cls, r, now):
        """Через сколько секунд маршрут сможет принять запрос (0 — сейчас, inf — неизвестно)."""
        rid = r["id"]
        if rid in cls._probing:
            return float("inf")  # ждём результата пробного запроса
        sent = cls._sent[rid] = [t for t in cls._sent.get(rid, []) if now - t < 60]
        free_at = cls._cooldown.get(rid, 0)
        rpm = r.get("rpm")
        if rpm and len(sent) >= rpm:
            free_at = max(free_at, sent[len(sent) - rpm] + 60)
        return max(0.0, free_at - now)

    @classmethod
    def acquire(cls, routes, skip=(), max_wait=0.0):
        """Берёт лучший доступный маршрут из routes. Если он освободится в пределах max_wait — ждёт его.
        Возвращает маршрут (запрос уже засчитан) или None — тогда идём в OpenAI."""
        deadline = time.time() + max_wait
        while True:
            now = time.time()
            soonest = None
            with cls._lock:
                for r in routes:
                    rid = r["id"]
                    if rid in skip:
                        continue
                    wait = cls._wait_for(r, now)
                    if wait == 0:
                        if cls._cooldown.get(rid, 0):  # пауза закончилась — этот запрос пробный
                            cls._probing.add(rid)
                        cls._sent[rid].append(now)
                        return r
                    if now + wait <= deadline:
                        soonest = wait  # лучший маршрут успеет освободиться — ждём его, худшие не трогаем
                        break
            if soonest is None:
                return None
            time.sleep(min(soonest, 0.5) + 0.01)

    @classmethod
    def wait_time(cls, routes):
        now = time.time()
        with cls._lock:
            return min((cls._wait_for(r, now) for r in routes), default=float("inf"))

    @classmethod
    def release(cls, rid, ok):
        """Итог запроса: успех снимает паузу, и маршрут снова основной."""
        with cls._lock:
            cls._probing.discard(rid)
            if ok:
                cls._cooldown.pop(rid, None)

    @classmethod
    def status(cls, routes):
        """Почему маршруты недоступны — для журнала."""
        now, out = time.time(), []
        with cls._lock:
            for r in routes:
                rid = r["id"]
                if rid in cls._probing:
                    out.append(f"{rid}: идёт пробный запрос")
                elif cls._cooldown.get(rid, 0) > now:
                    left = cls._cooldown[rid] - now
                    out.append(f"{rid}: " + (f"дневной лимит, ещё {left / 3600:.1f} ч" if left > cls.MAX_COOLDOWN
                                             else f"пауза после 429 ещё {int(left)} с"))
                elif r.get("rpm"):
                    used = sum(now - t < 60 for t in cls._sent.get(rid, []))
                    out.append(f"{rid}: {used}/{r['rpm']} запросов за минуту")
        return "; ".join(out) or "нет доступных маршрутов"

    @classmethod
    def block(cls, rid, seconds, daily=False):
        """Минутный лимит/перегрузка — пауза не больше минуты и проба. Дневной — ждём, сколько сказал Google."""
        with cls._lock:
            cls._probing.discard(rid)
            cls._cooldown[rid] = time.time() + (seconds if daily else min(seconds, cls.MAX_COOLDOWN))


def _retry_delay(text, default):
    m = re.search(r"retryDelay['\"]?:\s*['\"](\d+(?:\.\d+)?)s", text)
    return float(m.group(1)) if m else default


class GeminiSpeech(StreamSpeech):
    """Gemini TTS с голосом из Voice Design и стилем из профиля персонажа.
    Маршруты — см. DEFAULT_GEMINI_ROUTES; последним идёт OpenAI.
    wait_budget — сколько секунд реплика может подождать лучший маршрут (пока перед ней звучат другие)."""

    def __init__(self, text, profile_key, rate_pct=0, on_route=None, wait_budget=0.0):
        profile = VOICE_PROFILES["profiles"][profile_key]
        self.text = text
        self.style = "; ".join(s for s in (profile.get("style", ""), GEMINI_LIVE_STYLE) if s)
        self.on_route = on_route
        self.wait_budget = wait_budget
        self.model_used = None
        # маршруты, для которых у персонажа есть голос; у каждого своя запись кэша
        self.routes = [r for r in gemini_routes() if profile.get(VOICE_FIELD.get(r["provider"], ""))]
        self.voice_ids = {r["id"]: profile[VOICE_FIELD[r["provider"]]] for r in self.routes}
        self.caches = {r["id"]: LineCache(f"gemini_{profile_key}", text,
                                          self._cache_params(r, self.voice_ids[r["id"]]))
                       for r in self.routes}
        self.fb_voice = OPENAI_FALLBACK_VOICE.get(profile.get("gender"), "ash")
        self.fb_body, self.fb_cache = openai_request(text, self.fb_voice, rate_pct)
        cache = next((self.caches[r["id"]] for r in self.routes if self.caches[r["id"]].exists()), None)
        self.used_fallback = False
        if cache is None:
            if (not self.routes or GeminiQuota.wait_time(self.routes) > wait_budget) and self.fb_cache.exists():
                cache, self.used_fallback = self.fb_cache, True  # Gemini не успеет, а запасная озвучка уже есть
            elif self.routes:
                cache = self.caches[self.routes[0]["id"]]
            else:
                cache = self.fb_cache
        super().__init__(cache)

    def route_label(self):
        """Чем озвучена реплика: id маршрута Gemini или openai (запасной путь)."""
        if self.used_fallback:
            return "openai"
        if self.model_used:
            return self.model_used
        return next((rid for rid, c in self.caches.items() if c is self.cache), "?")

    def _cache_params(self, route, voice_id):
        # формат AI Studio оставлен прежним, чтобы старый кэш продолжал находиться
        base = [route["model"], voice_id, self.style]
        return base if route["provider"] == "aistudio" else [route["provider"]] + base

    def _pcm_stream(self):
        tried, why = set(), None
        best = self.routes[0]["id"] if self.routes else None
        while (route := GeminiQuota.acquire(self.routes, skip=tried, max_wait=self.wait_budget)) is not None:
            rid = route["id"]
            tried.add(rid)
            try:
                self.cache, self.model_used = self.caches[rid], rid
                self.t["route"] = time.time()
                if rid != best and self.on_route:
                    self.on_route(rid, why or GeminiQuota.status(self.routes))
                if route["provider"] == "vertex":
                    yield from self._vertex_stream(route)
                else:
                    yield from self._aistudio_stream(route)
                return
            except GeminiLimited as e:
                why = str(e)
        why = why or GeminiQuota.status(self.routes)
        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError(f"Gemini: {why}, а OPENAI_API_KEY не задан")
        self.cache, self.used_fallback, self.model_used = self.fb_cache, True, f"openai {self.fb_voice}"
        self.t["route"] = time.time()
        if self.on_route:
            self.on_route(f"OpenAI {self.fb_voice}", why)
        yield from openai_stream(self.fb_body)

    def _vertex_stream(self, route):
        """Vertex AI через google-genai SDK, потоково."""
        from google.genai import errors, types
        rid, ok = route["id"], False
        part = types.Part(text=self.text)
        if self.style:
            part.speech_metadata = types.SpeechMetadata(style=self.style)
        config = types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(voice=self.voice_ids[rid])))
        try:
            client = vertex_client()
            self.t["sent"] = time.time()
            stream = client.models.generate_content_stream(
                model=route["model"], contents=[types.Content(role="user", parts=[part])], config=config)
            for chunk in stream:
                ok = True
                for cand in chunk.candidates or []:
                    for p in (cand.content.parts if cand.content else None) or []:
                        if p.inline_data and p.inline_data.data:
                            yield p.inline_data.data
        except errors.APIError as e:
            text = str(e)
            if e.code == 429:
                daily = "PerDay" in text or "per_day" in text
                delay = _retry_delay(text, GEMINI_COOLDOWN_DEFAULT if daily else VERTEX_COOLDOWN_DEFAULT)
                GeminiQuota.block(rid, delay, daily)
                log_error(f"{rid} 429 ({'дневной' if daily else 'временный'} лимит, пауза {delay:.0f} с): {text}")
                raise GeminiLimited(f"{rid}: " + (f"дневной лимит, до сброса {delay / 3600:.1f} ч" if daily else "429"))
            log_error(f"{rid} {e.code}: {text}")
            if not ok and e.code >= 500:  # сбой сервиса до начала звука — пусть попробует следующий маршрут
                GeminiQuota.block(rid, VERTEX_COOLDOWN_DEFAULT)
                raise GeminiLimited(f"{rid}: ошибка {e.code}")
            raise RuntimeError(f"Vertex TTS {e.code}: {text[:300]}")
        finally:
            GeminiQuota.release(rid, ok)

    def _aistudio_stream(self, route):
        """Gemini API (AI Studio) по REST, потоково (SSE)."""
        rid, model = route["id"], route["model"]
        part = {"text": self.text}
        if self.style:
            part["speech_metadata"] = {"style": self.style}
        body = {"contents": [{"role": "user", "parts": [part]}],
                "generationConfig": {"responseModalities": ["AUDIO"],
                                     "speechConfig": {"voiceConfig": {"voice": self.voice_ids[rid]}}}}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
        ok = False
        self.t["sent"] = time.time()
        try:
            with _http.post(url, json=body, stream=True, timeout=60,
                            headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")}) as r:
                if r.status_code == 429:
                    daily = "PerDay" in r.text or "per_day" in r.text
                    delay = _retry_delay(r.text, GEMINI_COOLDOWN_DEFAULT)
                    GeminiQuota.block(rid, delay, daily)
                    log_error(f"{rid} 429 ({'дневной' if daily else 'минутный'} лимит, пауза {delay:.0f} с): {r.text}")
                    raise GeminiLimited(f"{rid}: " + (f"дневной лимит, до сброса {delay / 3600:.1f} ч" if daily else "429"))
                if not r.ok:
                    log_error(f"{rid} {r.status_code}: {r.text}")
                    raise RuntimeError(f"Gemini TTS {r.status_code}: {r.text[:300]}")
                ok = True
                for line in r.iter_lines():
                    if not line.startswith(b"data:"):
                        continue
                    for cand in json.loads(line[5:]).get("candidates", []):
                        for p in cand.get("content", {}).get("parts", []):
                            d = p.get("inlineData") or p.get("inline_data")
                            if d and d.get("data"):
                                yield base64.b64decode(d["data"])
        finally:
            GeminiQuota.release(rid, ok)


def similar(a, b):
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def clean(text):
    text = re.sub(r"\s+", " ", text).strip()
    letters = sum(ch.isalpha() for ch in text)
    return text if letters >= 4 and letters / max(len(text), 1) > 0.5 else ""


class Ocr:
    def __init__(self, lang):
        self.engine = OcrEngine.try_create_from_language(Language(lang))
        if self.engine is None:
            raise RuntimeError(f"В Windows не установлен OCR для языка {lang}")

    async def read(self, img: Image.Image) -> str:
        buf = io.BytesIO()
        img.save(buf, format="BMP")
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(buf.getvalue())
        await writer.store_async()
        writer.detach_stream()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await self.engine.recognize_async(bitmap)
        return " ".join(line.text for line in result.lines)


class WinTts:
    """Встроенный синтезатор Windows (OneCore). Возвращает WAV-байты."""

    def __init__(self):
        self.syn = SpeechSynthesizer()

    async def synth(self, text, voice_name, rate_pct):
        voice = next((v for v in SpeechSynthesizer.all_voices if v.display_name == voice_name), None)
        if voice:
            self.syn.voice = voice
        self.syn.options.speaking_rate = max(0.5, min(6.0, 1 + rate_pct / 100))
        stream = await self.syn.synthesize_text_to_stream_async(text)
        reader = DataReader(stream.get_input_stream_at(0))
        n = await reader.load_async(stream.size)
        data = bytearray(n)
        reader.read_bytes(data)
        return bytes(data)


def prepare(img: Image.Image, white_only: bool) -> Image.Image:
    img = img.convert("L")
    if img.height < 300:
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    if white_only:  # субтитры обычно белые: оставляем только яркие пиксели, тёмный текст на белом
        img = img.point(lambda p: 0 if p > 190 else 255)
    else:
        img = ImageOps.autocontrast(img)
    return img


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.running = False
        self.text_q = queue.Queue()
        self.audio_q = queue.Queue()
        self.ahead_chars = 0  # сколько символов ещё не доиграно (в очереди + звучит сейчас)
        self.ahead_lock = threading.Lock()
        root.title("SubVoice — озвучка субтитров")
        root.attributes("-topmost", True)

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="both", expand=True)

        row = ttk.Frame(frm); row.pack(fill="x")
        ttk.Button(row, text="Выбрать область субтитров", command=self.pick_region).pack(side="left")
        ttk.Button(row, text="Отчёт по именам", command=self.open_report).pack(side="right")
        ttk.Button(row, text="Таймлайн", command=self.open_timeline).pack(side="right", padx=(0, 6))
        self.region_lbl = ttk.Label(row, text=self.region_text()); self.region_lbl.pack(side="left", padx=8)

        grid = ttk.Frame(frm); grid.pack(fill="x", pady=8)
        self.voice = tk.StringVar(value=self.cfg["voice"])
        self.rate = tk.IntVar(value=self.cfg["rate"])
        self.white = tk.BooleanVar(value=self.cfg["white_only"])
        self.max_speedup = tk.IntVar(value=self.cfg["max_speedup"])
        ttk.Label(grid, text="Голос").grid(row=0, column=0, sticky="w")
        ttk.Combobox(grid, textvariable=self.voice, values=list(VOICES), state="readonly", width=44).grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="Скорость речи, %").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(grid, from_=-50, to=100, increment=5, textvariable=self.rate, width=6).grid(row=1, column=1, sticky="w")
        ttk.Label(grid, text="Ускорение при очереди, макс. %").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(grid, from_=0, to=80, increment=5, textvariable=self.max_speedup, width=6).grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(grid, text="Только белый текст (лучше для игр)", variable=self.white).grid(row=3, column=0, columnspan=2, sticky="w")

        self.btn = ttk.Button(frm, text="▶ Старт", command=self.toggle)
        self.btn.pack(fill="x")
        self.seen_lbl = ttk.Label(frm, text="OCR: —", foreground="gray", wraplength=420)
        self.seen_lbl.pack(fill="x", pady=(8, 0))
        self.log = tk.Text(frm, height=12, width=60, wrap="word")
        self.log.pack(fill="both", expand=True, pady=(6, 0))

        threading.Thread(target=self.speech_worker, daemon=True).start()
        threading.Thread(target=self.play_worker, daemon=True).start()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- UI ----------
    def region_text(self):
        r = self.cfg["region"]
        return f"{r['width']}×{r['height']} @ {r['left']},{r['top']}" if r else "область не выбрана"

    def write(self, msg):
        self.root.after(0, lambda: (self.log.insert("end", msg + "\n"), self.log.see("end")))

    def save_config(self):
        self.cfg.update(voice=self.voice.get(), rate=self.rate.get(),
                        white_only=self.white.get(), max_speedup=self.max_speedup.get())
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)

    def pick_region(self):
        self.root.withdraw()
        ov = tk.Toplevel()
        ov.attributes("-fullscreen", True, "-alpha", 0.3, "-topmost", True)
        cv = tk.Canvas(ov, cursor="cross", bg="black", highlightthickness=0)
        cv.pack(fill="both", expand=True)
        cv.create_text(ov.winfo_screenwidth() // 2, 60, fill="white", font=("Segoe UI", 20),
                       text="Обведите мышью область, где появляются субтитры (Esc — отмена)")
        st = {}

        def down(e):
            st["x"], st["y"] = e.x_root, e.y_root
            st["r"] = cv.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=3)

        def move(e):
            if "r" in st:
                cv.coords(st["r"], st["x"] - ov.winfo_rootx(), st["y"] - ov.winfo_rooty(), e.x, e.y)

        def up(e):
            x1, x2 = sorted((st["x"], e.x_root)); y1, y2 = sorted((st["y"], e.y_root))
            if x2 - x1 > 20 and y2 - y1 > 10:
                self.cfg["region"] = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
                self.region_lbl.config(text=self.region_text())
                self.save_config()
            close()

        def close(_=None):
            ov.destroy(); self.root.deiconify()

        cv.bind("<ButtonPress-1>", down); cv.bind("<B1-Motion>", move); cv.bind("<ButtonRelease-1>", up)
        ov.bind("<Escape>", close)
        ov.focus_force()

    def toggle(self):
        if self.running:
            self.running = False
            self.btn.config(text="▶ Старт")
            return
        if not self.cfg["region"]:
            self.write("Сначала выберите область субтитров.")
            return
        self.save_config()
        self.running = True
        self.btn.config(text="■ Стоп")
        threading.Thread(target=self.ocr_loop, daemon=True).start()

    def on_close(self):
        self.running = False
        self.save_config()
        if getattr(self, "speakers", None):
            self.speakers.flush_stats()
        self.root.destroy()

    def open_report(self):
        """Сохраняет свежую статистику и открывает отчёт speaker_report.md."""
        if getattr(self, "speakers", None):
            self.speakers.flush_stats()
        try:
            import speaker_report
            path = speaker_report.build()
            os.startfile(path)
            self.write(f"Отчёт: {path}")
        except Exception as e:
            self.write(f"Ошибка отчёта: {e}")

    def open_timeline(self):
        """Открывает водопад этапов озвучки (timeline.html) по данным timeline.jsonl."""
        try:
            import timeline_report
            path = timeline_report.build()
            os.startfile(path)
            self.write(f"Таймлайн: {path}")
        except Exception as e:
            self.write(f"Ошибка таймлайна: {e}")

    # ---------- workers ----------
    def ocr_loop(self):
        asyncio.run(self._ocr_loop())

    async def _ocr_loop(self):
        try:
            ocr = Ocr("ru")
        except Exception as e:
            self.write(f"Ошибка OCR: {e}"); self.running = False; return
        self.write("Слежу за субтитрами…")
        prev, stable, recent = "", 0, []
        seen, last_t0 = {}, 0.0  # seen — тайминги кадра, где текст появился; last_t0 — начало прошлого кадра
        with mss.MSS() as sct:
            while self.running:
                t0 = time.time()
                shot = sct.grab(self.cfg["region"])
                img = Image.frombytes("RGB", shot.size, shot.rgb)
                t_grab = time.time()
                try:
                    pic = prepare(img, self.white.get())
                    t_prep = time.time()
                    text = clean(await ocr.read(pic))
                except Exception as e:
                    self.write(f"Ошибка OCR: {e}"); text = ""; t_prep = time.time()
                t_ocr = time.time()
                frame = {"t0": t0, "grab": t_grab - t0, "prep": t_prep - t_grab, "ocr": t_ocr - t_prep, "end": t_ocr}
                self.root.after(0, lambda t=text: self.seen_lbl.config(text=f"OCR: {t or '—'}"))

                # фраза должна продержаться 2 кадра подряд (не ловим анимацию появления)
                if text and similar(text, prev) > 0.9:
                    stable += 1
                else:
                    stable, prev, seen = 0, text, dict(frame, prev_t0=last_t0)
                last_t0 = t0
                # повтор сравниваем без имени: у «Мэнди: Да.» и «Мэнди: Нет.» общий префикс завышает сходство
                body = split_speaker(prev)[1] if prev else ""
                if body and stable == 1 and all(similar(body, r) < 0.75 for r in recent):
                    recent = (recent + [body])[-6:]
                    # этапы OCR для таймлайна: кадр, где текст появился, и подтверждающий кадр
                    ocr_meta = {"t_prev_frame": seen["prev_t0"], "t_seen": seen["t0"],
                                "ocr1_grab": seen["grab"], "ocr1_prep": seen["prep"], "ocr1_ocr": seen["ocr"],
                                "t_ocr1_end": seen["end"], "t_confirm": t0,
                                "ocr2_grab": frame["grab"], "ocr2_prep": frame["prep"], "ocr2_ocr": frame["ocr"],
                                "t_ocr2_end": frame["end"], "t_queued": time.time()}
                    self.text_q.put((prev, ocr_meta))
                await asyncio.sleep(max(0.02, self.cfg["scan_interval"] - (time.time() - t0)))
        self.write("Остановлено.")

    def speech_worker(self):
        loop = asyncio.new_event_loop()
        win_tts = WinTts()
        speakers = self.speakers = SpeakerResolver()
        last_speaker, last_t = None, 0.0
        while True:
            # имя перед двоеточием не произносим
            raw, ocr_meta = self.text_q.get()
            t_worker = time.time()
            speaker, text = split_speaker(raw, is_known=speakers.is_known)
            # реплика без имени вскоре после реплики с именем — обычно продолжение того же говорящего
            now, continued = time.time(), False
            if speaker:
                last_speaker = speaker
            elif last_speaker and now - last_t < STICKY_SECONDS:
                speaker, continued = last_speaker, True
            else:
                last_speaker = None
            last_t = now
            if not text.strip():  # «Джейсон:» без текста — реплика ещё не появилась целиком
                continue
            try:
                engine, voice = VOICES[self.voice.get()]
                rate = self.rate.get()
                t_resolved = time.time()
                who = f"[{speaker}] " if speaker else ""
                if engine == "auto":
                    engine = "gemini"
                    voice, gender, source = speakers.resolve(speaker)
                    t_resolved = time.time()
                    if continued:
                        source = "продолжение"
                    who = f"[{speaker or '—'} → {VOICE_PROFILES['profiles'][voice]['name']}, {source}] "
                if engine in ("openai", "gemini"):
                    # синтез стартует сразу, параллельно с текущей речью; повторную реплику берём из кэша
                    if engine == "openai":
                        speech = OpenAiSpeech(text, voice, rate)
                    else:
                        # реплика зазвучит только после тех, что уже в очереди, — столько и можем ждать лучшую модель
                        budget = max(0.0, self.ahead_chars / CHARS_PER_SEC - SYNTH_MARGIN)
                        speech = GeminiSpeech(text, voice, rate, wait_budget=budget,
                                              on_route=lambda m, why, t=text: self.write(f"   ⚠ {m} ({why}): {t[:40]}"))
                        if speech.used_fallback:
                            who += "[OpenAI] "
                    speech.meta = dict(ocr_meta, text=text, speaker=speaker, voice=voice, engine=engine,
                                       t_worker=t_worker, t_resolved=t_resolved, ahead_chars=self.ahead_chars)
                    item = ("pcm", speech)
                elif engine == "win":
                    item = ("wav", loop.run_until_complete(win_tts.synth(text, voice, rate)))
                else:
                    path = os.path.join(tempfile.gettempdir(), f"subvoice_{time.time_ns()}.mp3")
                    loop.run_until_complete(edge_tts.Communicate(text, voice, rate=f"{rate:+d}%").save(path))
                    item = ("mp3", path)
                # фразы не выкидываем: если озвучка отстаёт, очередь просто растёт и проигрывается по порядку
                with self.ahead_lock:
                    self.ahead_chars += len(text)
                if item[0] == "pcm":
                    item[1].t["put"] = time.time()
                self.audio_q.put(item + (len(text),))
                lag = f"  (в очереди: {self.audio_q.qsize()})" if self.audio_q.qsize() > 1 else ""
                self.write(f"{'♻' if getattr(item[1], 'from_cache', False) else '→'} {who}{text}{lag}")
            except Exception as e:
                self.write(f"Ошибка озвучки: {e}")

    @staticmethod
    def _discard(item):
        if item[0] == "pcm":
            item[1].cancel.set()
        elif item[0] == "mp3":
            try:
                os.remove(item[1])
            except OSError:
                pass

    @staticmethod
    def _log_timeline(speech, t_dequeued, speed, backlog):
        """Одна строка timeline.jsonl на реплику: все отметки времени её пути от экрана до динамика."""
        meta = getattr(speech, "meta", None)
        if not meta:
            return
        rec = dict(meta, t_dequeued=t_dequeued, speed=round(speed, 2), backlog=backlog,
                   from_cache=speech.from_cache, attempts=speech.attempts, audio_sec=round(speech.audio_sec, 2),
                   cancelled=speech.cancel.is_set(), proc_sec=round(getattr(speech, "proc_sec", 0.0), 4),
                   route=speech.route_label() if isinstance(speech, GeminiSpeech) else "openai",
                   **{f"t_{k}": v for k, v in speech.t.items()})
        try:
            with open(TIMELINE_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def play_worker(self):
        while True:
            item = self.audio_q.get()
            t_dequeued, speed, backlog = time.time(), 1.0, 0
            try:
                if item[0] == "pcm":
                    # каждая фраза в очереди ускоряет речь на SPEEDUP_STEP%, но не больше выставленного максимума
                    backlog = self.audio_q.qsize()
                    # Gemini не умеет темп сам — «Скорость речи» применяем при воспроизведении
                    # (OpenAI получает её в инструкции, повторно не ускоряем)
                    base = max(0, self.rate.get()) if isinstance(item[1], GeminiSpeech) and not item[1].used_fallback else 0
                    extra = min(self.max_speedup.get(), SPEEDUP_STEP * backlog)
                    speed = 1 + min(base + extra, max(base, self.max_speedup.get())) / 100
                    if backlog and speed > 1.01:
                        self.write(f"   ⏩ очередь {backlog} → ускоряю ×{speed:.2f}")
                    item[1].play(speed)
                elif item[0] == "wav":
                    winsound.PlaySound(item[1], winsound.SND_MEMORY)
                else:
                    playsound(item[1], block=True)
            except Exception as e:
                self.write(f"Ошибка воспроизведения: {e}")
            finally:
                if item[0] == "pcm":
                    self._log_timeline(item[1], t_dequeued, speed, backlog)
                self._discard(item)
                with self.ahead_lock:
                    self.ahead_chars = max(0, self.ahead_chars - item[2])


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
