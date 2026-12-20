**English** | [Русский](README.ru.md)

# SubVoice for GTA VI

Reads the Russian subtitles of GTA VI from the screen and speaks them aloud in Russian, with a different voice for each character.

![The SubVoice window](docs/screenshot.png)

SubVoice takes pictures of the subtitle area, recognizes the text with the OCR built into Windows, and sends each line to a speech synthesizer. It does not touch the game's files or memory, so it also works with a game streamed to the PC.

**It only works with Russian subtitles.** The program's window is in Russian too; the buttons are translated [below](#the-window).

## Features

- Picks a voice by the name before the colon (`Джейсон: …`). 19 story characters have a voice of their own, other named characters get one from a pool of 15, and nameless roles share 6 more.
- Tolerates OCR mistakes in names.
- Starts playing a line before it is fully synthesized, and speeds up when lines pile up.
- Keeps spoken lines on disk, so a repeated line plays at once and is not paid for again.
- Switches to another model, then to OpenAI, when Gemini hits a limit.
- Works without any keys using Windows or Microsoft Edge voices, with one voice for everyone.

## Requirements

- Windows 10 or 11
- [Python](https://www.python.org/downloads/) 3 with "Add python.exe to PATH" ticked during installation (tested on 3.14)
- Russian text recognition in Windows. To install it, run PowerShell as administrator:

  ```powershell
  Add-WindowsCapability -Online -Name "Language.OCR~~~ru-RU~0.0.1.0"
  ```

- Russian subtitles with speaker names turned on in the game

## Installation

1. Download the repository (**Code → Download ZIP**) and unpack it.
2. Open a terminal in that folder and run:

   ```
   python -m pip install -r requirements.txt
   ```

3. Start `start.bat`.

## First run

1. Click **Выбрать область субтитров** and drag a rectangle around the place where subtitles appear.
2. Choose a voice. To try the program without keys, take **Светлана** or **Дмитрий** (online), or **Ирина** or **Павел** (offline, need the Russian speech package in Windows).
3. Click **▶ Старт** and go back to the game.

## Voices

| Voice in the list | What it needs | Different voices for characters |
|---|---|---|
| Ирина, Павел | nothing, works offline | no |
| Светлана, Дмитрий | internet | no |
| OpenAI … | OpenAI key | no |
| Авто (Gemini) with only an OpenAI key | OpenAI key | one male and one female voice |
| Авто (Gemini) | Gemini key and [created voices](#character-voices) | yes |

### Keys

Copy `.env.example` to `.env` and fill in the keys you have:

- `OPENAI_API_KEY`: from [OpenAI](https://platform.openai.com/api-keys)
- `GEMINI_API_KEY`: from [Google AI Studio](https://aistudio.google.com/apikey)
- `GOOGLE_API_KEY` and `GOOGLE_CLOUD_PROJECT`: Vertex AI in Google Cloud, optional

OpenAI and Google bill you for speech under their own prices, so set a spending limit. Never show your `.env` file to anyone.

### Character voices

`voices.json` describes 40 voices in words. Gemini voices belong to the account that made them, so you create your own from these descriptions, once:

```
python create_voices.py
```

You can start with a few: `python create_voices.py default_male default_female jason lucia`. Characters whose voice you have not created are spoken by OpenAI if its key is set; without it their lines are skipped with an error in the log.

- **With a Gemini key only**, the script prints a Vertex error (`ОШИБКА`) for every voice. That is expected; the AI Studio voices are still created.
- **With Vertex AI**, sign in first with `gcloud auth application-default login`. Add `--vertex-only` to skip AI Studio.

AI Studio has strict limits. On my Tier 1 account it was 100 requests a day per model, which does not last long in a game with this much talking. Vertex AI had no daily limit for me.

Restart SubVoice after creating voices. Samples are saved to `voice_samples`.

## The window

| In the program | Meaning |
|---|---|
| Выбрать область субтитров | select the subtitle area |
| Таймлайн | chart of the delays for each line (main Gemini model only) |
| Отчёт по именам | report on who spoke and with which voice |
| Голос | voice |
| Скорость речи, % | speech speed |
| Ускорение при очереди, макс. % | maximum speed-up when lines pile up |
| Только белый текст | look at white text only, best for games |
| ▶ Старт / ■ Стоп | start / stop |

## Changing voices

- **`voices.json`**: `description` is used to create a voice, `style` sets the manner of speaking, `characters` links a name in the subtitles to a voice. To remake a voice, delete its `voice_id` and `vertex_voice_id` and run `create_voices.py` again.
- **`speakers.json`** appears after the first run and stores the gender and voice of everyone else. If someone got the wrong voice, fix it there while the program is closed.

## If something goes wrong

- **`В Windows не установлен OCR для языка ru`**: install Russian text recognition, see [Requirements](#requirements).
- **The `OCR:` line stays empty**: select the area again, try the game in borderless window mode, or untick **Только белый текст**.
- **The window does not open**: run `python subvoice.py` in a terminal to see the error.
- **Gemini errors**: the full replies are in `subvoice_errors.log`.

## Privacy

Screenshots never leave your computer. The text of the subtitles goes to the service whose voice you chose: Google, OpenAI or Microsoft. Windows voices work entirely offline.

## For developers

`python bench_pipeline.py <folder>` measures the whole path from subtitle to sound without the game. It needs a selected subtitle area, created voices and keys, and it makes paid requests.

## License

[MIT](LICENSE). This is a fan project, not affiliated with Rockstar Games or Take-Two Interactive. It contains no game files and no recordings of the actors.
