"""Создаёт на Vertex AI голоса (Voice Design) для профилей из voices.json, у которых их ещё нет.

Нужны GOOGLE_CLOUD_PROJECT в .env и разовый вход Google: gcloud auth application-default login
(API-ключ для создания голосов не принимается). Пробные записи кладутся в voice_samples/<профиль>.wav.

Запуск: python create_voices.py [профиль ...]   (без профилей — все, у кого нет голоса)
"""
import base64
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
VOICES_PATH = os.path.join(BASE, "voices.json")
SAMPLES = os.path.join(BASE, "voice_samples")


def load_env():
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


def save_sample(name, data):
    os.makedirs(SAMPLES, exist_ok=True)
    with open(os.path.join(SAMPLES, name), "wb") as f:
        f.write(data if isinstance(data, bytes) else base64.b64decode(data))


def create_voice(key, p):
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
        save_sample(f"{key}.wav", sa["data"])
    return d["id"]


def main():
    load_env()
    if not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        sys.exit("Не задан GOOGLE_CLOUD_PROJECT в файле .env.")
    with open(VOICES_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in sys.argv[1:] or list(cfg["profiles"]):
        p = cfg["profiles"][key]
        if p.get("vertex_voice_id"):
            continue
        try:
            p["vertex_voice_id"] = create_voice(key, p)
            print(f"{key}: {p['vertex_voice_id']}")
        except Exception as e:
            print(f"{key}: ОШИБКА — {str(e)[:300]}")
            continue
        with open(VOICES_PATH, "w", encoding="utf-8") as f:  # сохраняем после каждого голоса
            json.dump(cfg, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
