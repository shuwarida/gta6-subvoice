**English** | [Русский](README.ru.md)

# SubVoice for GTA VI

Reads the Russian subtitles of GTA VI from the screen and speaks them aloud in Russian, with a different voice for each character.

![The SubVoice window](docs/screenshot.png)

SubVoice takes pictures of the subtitle area, recognizes the text with the OCR built into Windows, and speaks each line with Gemini voices on Google Cloud Vertex AI. It does not touch the game's files or memory, so it also works with a game streamed to the PC.

**It only works with Russian subtitles.** The program's window is in Russian too; the buttons are translated [below](#the-window).

## Features

- Picks a voice by the name before the colon (`Джейсон: …`). 19 story characters have a voice of their own, other named characters get one from a pool of 15, and nameless roles share 6 more.
- Tolerates OCR mistakes in names.
- Starts playing a line before it is fully synthesized, and speeds up when lines pile up.
- Switches to a lighter Gemini model by itself when the main one is overloaded, then goes back.

## Requirements

- Windows 10 or 11
- 64-bit [Python](https://www.python.org/downloads/) 3.12, 3.13 or 3.14 with "Add python.exe to PATH" ticked during installation (tested on 3.14)
- Russian text recognition in Windows. To install it, run PowerShell as administrator:

  ```powershell
  Add-WindowsCapability -Online -Name "Language.OCR~~~ru-RU~0.0.1.0"
  ```

- A [Google Cloud](https://console.cloud.google.com/) project with billing and Vertex AI turned on, and the [gcloud CLI](https://cloud.google.com/sdk/docs/install)
- Russian subtitles with speaker names turned on in the game

## Installation

1. Download the repository (**Code → Download ZIP**) and unpack it.
2. Open a terminal in that folder and run:

   ```
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and write the ID of your Google Cloud project after `GOOGLE_CLOUD_PROJECT=`.
4. Create the voices. This is done once:

   ```
   gcloud auth application-default login
   python create_voices.py
   ```

`voices.json` describes 40 voices in words. Gemini voices belong to the project that made them, so everyone creates their own from these descriptions. If some voices fail, run the script again: it only makes the missing ones. A character without a voice is skipped, with a message in the log.

Google bills you for speech under its own prices, so set a budget alert. Never show your `.env` file to anyone.

## First run

1. Start `start.bat`.
2. Click **Ключ API**, paste the Vertex AI API key from your Google Cloud project and click **Сохранить**. The key is saved to `.env` and never shown again; to replace it, enter a new one.
3. Click **Выбрать область субтитров** and drag a rectangle around the place where subtitles appear.
4. Click **▶ Старт** and go back to the game.

## The window

| In the program | Meaning |
|---|---|
| Выбрать область субтитров | select the subtitle area |
| Ключ API | save the API key |
| Скорость речи, % | speech speed |
| Ускорение при очереди, макс. % | maximum speed-up when lines pile up |
| Только белый текст | look at white text only, best for games |
| ▶ Старт / ■ Стоп | start / stop |

## Changing voices

- **`voices.json`**: `description` is used to create a voice, `style` sets the manner of speaking, `characters` links a name in the subtitles to a voice. To remake a voice, delete its `vertex_voice_id` and run `create_voices.py` again.
- **`speakers.json`** appears after the first run and stores the gender and voice of everyone else. If someone got the wrong voice, fix it there while the program is closed.

## If something goes wrong

- **`В Windows не установлен OCR для языка ru`**: install Russian text recognition, see [Requirements](#requirements).
- **The `OCR:` line stays empty**: select the area again, try the game in borderless window mode, or untick **Только белый текст**.
- **The window does not open**: run `python subvoice.py` in a terminal to see the error.
- **`Голоса ещё не созданы`**: run `create_voices.py`, see [Installation](#installation).
- **`Не задан ключ API`**: click **Ключ API** and paste the key.

## Privacy

SubVoice connects only to Google: `aiplatform.googleapis.com` for speech, and also `oauth2.googleapis.com` for signing in when you create voices. It has no server of its own, no analytics and no update checks.

- **Sent to Google, under your own account**: the recognized text, the names of the speakers, the voice descriptions and your key.
- **Stays on your computer**: screenshots. Text is recognized by Windows, and the pictures are not saved.
- **Saved next to the program**: settings (`config.json`), the voices given to characters (`speakers.json`) and your key (`.env`, as plain text). There are no logs or recordings.

While SubVoice is running, it reads whatever is inside the selected area, not only the game. Click **■ Стоп** before you open a chat or a document there.

`gcloud auth application-default login` keeps your Google sign-in on the computer. It is needed only to create voices; afterwards you can remove it with `gcloud auth application-default revoke`.

## License

[MIT](LICENSE). This is a fan project, not affiliated with Rockstar Games or Take-Two Interactive. It contains no game files and no recordings of the actors.
