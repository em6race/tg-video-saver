# 🎬 TG Video Saver — Приватний Telegram-бот для завантаження медіа

[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://python.org)
[![Telegram Bot API](https://img.shields.io/badge/Telegram_Bot_API-PTB_v22-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white)](https://python-telegram-bot.org)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](LICENSE)

Автономний приватний Telegram-бот для швидкого завантаження відео, слайдшоу та музики без водяних знаків.

> **Примітка:** Модуль повітряних тривог і NEPTUN-style Mini App винесено в окремий репозиторій `tg-alerts-bot`.

---

## 🌟 Підтримувані платформи

| Платформа | Можливості |
|---|---|
| **TikTok** | Відео без водяних знаків + MP3 або фото-альбом (слайдшоу) |
| **YouTube / Shorts** | Інтерактивний вибір: 🎬 Відео, 🎵 Аудіо або обидва (з автопідбором <= 50 МБ) |
| **Instagram Reels** | Відео у високій якості |
| **Twitter / X** | Відеопости |
| **Spotify** | MP3 з метаданими та обкладинкою |
| **SoundCloud / YT Music** | Високоякісні MP3-треки |

---

## 🚀 Встановлення та запуск

```bash
git clone https://github.com/em6race/tg-video-saver.git
cd tg-video-saver
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python bot.py
```

Системні утиліти для найкращої роботи: `ffmpeg`, `aria2c`, `node` (або `deno`) для `yt-dlp-ejs`.

---

## 📋 Команди

- **Користувацькі:** `/start`, `/help`, `/myid`
- **Адміністратора:** `/invite`, `/invites`, `/clear_invites`, `/users`, `/bugs`, `/restart`

---

## 🧪 Тести

```bash
python -m compileall -q bot.py database.py keyboards.py error_tracker.py auto_heal.py check_errors.py handlers services tests
python -m unittest discover -s tests -v
```

---

## 📄 Ліцензія

MIT — деталі у файлі [LICENSE](LICENSE).
