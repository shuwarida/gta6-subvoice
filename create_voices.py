"""Создаёт голоса (Voice Design) для профилей из voices.json, у которых их ещё нет.

Vertex AI: нужен разовый вход Google (gcloud auth application-default login) — API-ключ для создания голосов не принимается.
AI Studio: по GEMINI_API_KEY. Голоса между сервисами не переносятся, поэтому создаются в обоих.
Пробные записи кладутся в voice_samples/<профиль>_<сервис>.wav.

Запуск: python create_voices.py [--vertex-only] [профиль ...]   (без профилей — все, у кого нет голоса)
--vertex-only — только Vertex (основной маршрут); голос AI Studio нужен лишь для запасного пути.
"""
import base64
import json
import os
import sys

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
VOICES_PATH = os.path.join(BASE, "voices.json")
SAMPLES = os.path.join(BASE, "voice_samples")


def load_env():
    with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def save_sample(name, data):
    os.makedirs(SAMPLES, exist_ok=True)
    with open(os.path.join(SAMPLES, name), "wb") as f:
        f.write(data if isinstance(data, bytes) else base64.b64decode(data))


def create_vertex(key, p):
    from google import genai
    env_keys = {k: os.environ.pop(k) for k in ("GOOGLE_API_KEY", "GEMINI_API_KEY") if k in os.environ}
    try:  # без ключей в окружении SDK возьмёт OAuth-учётку (ADC)
        client = genai.Client(vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"], location="global")
        v = client.voices.create(store=True, voice={
            "type": "prompted", "display_name": p["name"], "gender": p["gender"],
            "language_code": "ru-RU", "prompted": {"input": p["description"]}})
    finally:
        os.environ.update(env_keys)
    d = v.model_dump()
    sa = d.get("sample_audio") or {}
    if sa.get("data"):
        save_sample(f"{key}_vertex.wav", sa["data"])
    return d["id"]


def create_aistudio(key, p):
    r = requests.post("https://generativelanguage.googleapis.com/v1beta/voices", timeout=180,
                      headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                      json={"store": True, "voice": {
                          "model": "gemini-3.8-flash-tts", "type": "prompted", "display_name": p["name"],
                          "gender": p["gender"], "language_code": "ru-RU", "prompted": {"input": p["description"]}}})
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    j = r.json()
    sa = j.get("sample_audio") or {}
    if isinstance(sa, dict) and sa.get("data"):
        save_sample(f"{key}_aistudio.wav", sa["data"])
    return j["id"]


def main():
    load_env()
    with open(VOICES_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    args = sys.argv[1:]
    vertex_only = "--vertex-only" in args
    wanted = [a for a in args if not a.startswith("--")] or list(cfg["profiles"])
    for key in wanted:
        p = cfg["profiles"][key]
        for field, create, label in (("vertex_voice_id", create_vertex, "Vertex"),
                                     ("voice_id", create_aistudio, "AI Studio")):
            if p.get(field) or (vertex_only and field != "vertex_voice_id"):
                continue
            try:
                p[field] = create(key, p)
                print(f"{key}: {label} → {p[field]}")
            except Exception as e:
                print(f"{key}: {label} ОШИБКА — {str(e)[:300]}")
            with open(VOICES_PATH, "w", encoding="utf-8") as f:  # сохраняем после каждого голоса
                json.dump(cfg, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
