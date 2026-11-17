#!/usr/bin/env python3
"""
⚡ TG-Alerts / TG-Media Bot - Autonomous Self-Healing System (Auto-Heal)
Autonomously diagnoses, repairs, validates, commits, and deploys fixes
for runtime errors captured by error_tracker.py.
"""

import os
import sys
import json
import time
import shutil
import logging
import argparse
import py_compile
import subprocess
import urllib.request
from datetime import datetime
from typing import Dict, List

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("AutoHeal")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ERROR_DIR = os.path.join(BASE_DIR, "logs", "errors")
ENV_FILE = os.path.join(BASE_DIR, ".env")


def load_env() -> Dict[str, str]:
    """Loads key-value pairs from .env file."""
    env = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("'\"")
    return env


ENV_VARS = load_env()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or ENV_VARS.get("GEMINI_API_KEY", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN") or ENV_VARS.get("BOT_TOKEN", "")
ADMIN_ID = os.environ.get("ADMIN_ID") or ENV_VARS.get("ADMIN_ID", "")

# Oracle SSH Config for remote sync from Windows dev machine
SSH_HOST = "ubuntu@130.61.116.233"
SSH_KEY = r"C:\Users\diorr\.ssh\id_ed25519"
REMOTE_ERROR_DIR = "/home/ubuntu/tg-alerts-bot/logs/errors/"


def sync_remote_errors():
    """Syncs error JSON files from Oracle VM into local logs/errors/."""
    os.makedirs(ERROR_DIR, exist_ok=True)
    if os.name != "nt" or not os.path.exists(SSH_KEY):
        return
    logger.info("🔄 Синхронізація помилок з Oracle VM (%s)...", SSH_HOST)
    try:
        cmd = ["scp", "-i", SSH_KEY, f"{SSH_HOST}:{REMOTE_ERROR_DIR}*.json", f"{ERROR_DIR}/"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            logger.info("✅ Синхронізація помилок з Oracle успішна.")
    except Exception as e:
        logger.warning("Не вдалося синхронізувати помилки через SCP: %s", e)


def push_resolution_to_remote(error_id: str):
    """Pushes resolved error JSON file back to Oracle VM when invoked locally."""
    if os.name != "nt" or not os.path.exists(SSH_KEY):
        return
    target_file = os.path.join(ERROR_DIR, f"{error_id}.json")
    if os.path.exists(target_file):
        try:
            cmd = ["scp", "-i", SSH_KEY, target_file, f"{SSH_HOST}:{REMOTE_ERROR_DIR}"]
            subprocess.run(cmd, check=True, capture_output=True, timeout=15)
            logger.info("✅ Статус вирішення відправлено на Oracle VM для %s.", error_id)
        except Exception as e:
            logger.warning("Не вдалося оновити статус на Oracle VM: %s", e)


def send_telegram_alert(text: str):
    """Sends a Telegram alert to ADMIN_ID."""
    if not BOT_TOKEN or not ADMIN_ID:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": ADMIN_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        logger.warning("Не вдалося надіслати Telegram-сповіщення: %s", e)


def call_gemini_api(prompt: str) -> str:
    """Calls Gemini REST API with automated fallback across Flash models."""
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY не знайдено у .env файлі!")

    candidate_models = [
        "gemini-2.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash",
        "gemini-flash-latest",
        "gemini-3.8-flash",
    ]

    last_err = None
    for model in candidate_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                candidates = result.get("candidates", [])
                if candidates and "content" in candidates[0]:
                    parts = candidates[0]["content"].get("parts", [])
                    if parts:
                        logger.info("⚡ Отримано відповідь від моделі %s", model)
                        return parts[0].get("text", "")
        except Exception as e:
            logger.warning("Модель %s тимчасово недоступна (%s), пробую наступну...", model, e)
            last_err = e
            continue

    raise RuntimeError(f"Всі моделі Gemini повернули помилку: {last_err}")


def get_unresolved_error_files() -> List[str]:
    """Finds all unresolved error JSON files."""
    if not os.path.exists(ERROR_DIR):
        return []
    unresolved = []
    for fname in sorted(os.listdir(ERROR_DIR)):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(ERROR_DIR, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("status") == "unresolved":
                unresolved.append(fpath)
        except Exception:
            continue
    return unresolved


def mark_resolved_in_file(fpath: str, note: str):
    """Updates error JSON to resolved state."""
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["status"] = "resolved"
        data["resolution"] = {
            "resolved": True,
            "resolved_at": datetime.now().isoformat(),
            "note": note,
        }
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error("Помилка запису резолюції у %s: %s", fpath, e)


def restart_systemd_service() -> bool:
    """Restarts the active systemd service on Linux production host."""
    if os.name == "nt":
        return False

    current_dir = os.path.abspath(BASE_DIR)
    service_name = os.environ.get("SERVICE_NAME") or ENV_VARS.get("SERVICE_NAME")
    if not service_name:
        if "tg-alerts-bot" in current_dir:
            service_name = "tg-alerts-bot"
        elif "tg-video-saver" in current_dir:
            service_name = "tg-media-bot"

    if not service_name:
        return False

    logger.info("🔄 Перезапуск systemd сервісу %s...", service_name)
    try:
        res = subprocess.run(
            ["sudo", "systemctl", "restart", service_name],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            logger.info("✅ Сервіс %s успішно перезапущено.", service_name)
            return True
        logger.warning("⚠️ Не вдалося перезапустити сервіс %s: %s", service_name, res.stderr)
    except Exception as e:
        logger.warning("⚠️ Помилка виконання systemctl restart: %s", e)
    return False


def heal_error(error_fpath: str, auto_commit: bool = True, dry_run: bool = False) -> bool:
    """Diagnoses and repairs an individual error file."""
    with open(error_fpath, "r", encoding="utf-8") as f:
        err = json.load(f)

    err_id = err.get("id", os.path.basename(error_fpath).replace(".json", ""))
    err_type = err.get("error_type", "UnknownError")
    err_msg = err.get("error_message", "")
    location = err.get("location", {})
    target_rel_file = location.get("file", "")
    target_line = location.get("line", 0)
    target_func = location.get("function", "")
    tb = err.get("traceback", "")
    context = err.get("context", {})

    logger.info("🔍 Діагностика помилки: [%s] %s: %s", err_id, err_type, err_msg)
    logger.info("📍 Локація: %s:%s у функції `%s`", target_rel_file, target_line, target_func)

    if not target_rel_file or target_rel_file == "unknown":
        logger.error("❌ Неможливо визначити цільовий файл для виправлення.")
        return False

    abs_target_path = os.path.normpath(os.path.join(BASE_DIR, target_rel_file))
    if not os.path.exists(abs_target_path):
        logger.error("❌ Цільовий файл не знайдено на диску: %s", abs_target_path)
        return False

    with open(abs_target_path, "r", encoding="utf-8") as f:
        original_code = f.read()

    prompt = f"""You are an elite Python developer specializing in Telegram bots (python-telegram-bot v20+, asyncio, SQLite).
A runtime error occurred in production:
ERROR TYPE: {err_type}
ERROR MESSAGE: {err_msg}
LOCATION: File "{target_rel_file}", Line {target_line}, in {target_func}
RUNTIME CONTEXT: {json.dumps(context, ensure_ascii=False)}

FULL TRACEBACK:
{tb}

FILE TO FIX ("{target_rel_file}"):
```python
{original_code}
```

TASK:
1. Identify the exact root cause of the error.
2. Fix the error in `{target_rel_file}` cleanly, safely, and defensively.
3. Preserve all existing functionality, styles, handlers, and comments.
4. Ensure async/await, imports, types, and edge cases are completely solid.
5. Return a strict JSON object with two fields:
{{
  "explanation": "A concise 1-2 sentence Ukrainian explanation of what caused the bug and how it was fixed.",
  "fixed_file_content": "The COMPLETE, FULL Python file source code including the fix, ready to overwrite the file."
}}
"""

    logger.info("🤖 Надсилаю запит до Gemini Flash для генерації рішення...")
    try:
        response_json_str = call_gemini_api(prompt)
        response_data = json.loads(response_json_str)
        explanation = response_data.get("explanation", "Автоматичне виправлення помилки")
        new_code = response_data.get("fixed_file_content", "")
    except Exception as e:
        logger.error("❌ Збій при зверненні до Gemini API: %s", e)
        return False

    if not new_code or len(new_code.strip()) < 50:
        logger.error("❌ Gemini повернув порожній або некоректний код.")
        return False

    if new_code.strip() == original_code.strip():
        logger.info("ℹ️ Запропонований код ідентичний оригінальному. Змін не потрібно.")
        return False

    logger.info("💡 Рішення від AI: %s", explanation)

    if dry_run:
        logger.info("🧪 [Dry-Run] Виправлення згенеровано успішно, але не застосовано (режим перегляду).")
        return True

    # SAFETY GUARD: Backup original file
    backup_path = abs_target_path + ".autoheal_bak"
    shutil.copy2(abs_target_path, backup_path)

    try:
        with open(abs_target_path, "w", encoding="utf-8") as f:
            f.write(new_code)

        logger.info("🛡️ Перевірка валідності синтаксису (Python compile check)...")
        py_compile.compile(abs_target_path, doraise=True)

        res = subprocess.run([sys.executable, "-m", "compileall", "-q", BASE_DIR], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"compileall failed: {res.stderr}")

        logger.info("✅ Синтаксична валідація пройшла успішно!")
        if os.path.exists(backup_path):
            os.remove(backup_path)

    except Exception as validation_err:
        logger.error("🚨 КРИТИЧНО: Валідація не пройшла! Робимо відкат (Rollback): %s", validation_err)
        if os.path.exists(backup_path):
            shutil.copy2(backup_path, abs_target_path)
            os.remove(backup_path)
        send_telegram_alert(
            f"⚠️ <b>Auto-Heal не зміг безпечно виправити баг</b>\n\n"
            f"<b>ID:</b> <code>{err_id}</code>\n"
            f"<b>Файл:</b> <code>{target_rel_file}:{target_line}</code>\n"
            f"<i>Зміни відкочено через помилку валідації.</i>"
        )
        return False

    mark_resolved_in_file(error_fpath, f"Auto-healed by Gemini AI: {explanation}")
    push_resolution_to_remote(err_id)

    if auto_commit:
        logger.info("🚀 Виконую git commit та push у репозиторій...")
        try:
            subprocess.run(["git", "add", target_rel_file], cwd=BASE_DIR, check=True)
            commit_msg = f"fix(auto-heal): resolve {err_id} ({err_type})\n\n{explanation}"
            subprocess.run(["git", "commit", "-m", commit_msg], cwd=BASE_DIR, check=True)
            subprocess.run(["git", "pull", "--rebase", "origin", "main"], cwd=BASE_DIR, capture_output=True, text=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=BASE_DIR, check=True)
            logger.info("🎉 Зміни успішно закомічено та завантажено в GitHub!")
        except Exception as git_err:
            logger.warning("⚠️ Не вдалося зробити git commit/push: %s", git_err)

    restarted = restart_systemd_service()
    restart_note = " та сервіс перезапущено" if restarted else ""

    tg_text = (
        f"🩺 <b>Auto-Heal: Помилку успішно виправлено!</b>\n\n"
        f"<b>ID:</b> <code>{err_id}</code>\n"
        f"<b>Тип:</b> <code>{err_type}</code>\n"
        f"<b>Файл:</b> <code>{target_rel_file}:{target_line}</code>\n"
        f"<b>Причина & Фікс:</b> {explanation}\n\n"
        f"✅ <i>Синтаксис верифіковано, зміни закомічено{restart_note}.</i>"
    )
    send_telegram_alert(tg_text)
    return True


def watch_loop(interval: int = 60, auto_commit: bool = True):
    """Watches logs/errors/ continuously and heals newly arriving errors."""
    logger.info("👀 Запуск демона Auto-Heal (інтервал перевірки %d сек)...", interval)
    while True:
        try:
            sync_remote_errors()
            unresolved = get_unresolved_error_files()
            if unresolved:
                logger.info("⚡ Знайдено %d невирішених помилок. Починаю лікування...", len(unresolved))
                for fpath in unresolved:
                    heal_error(fpath, auto_commit=auto_commit)
        except Exception as e:
            logger.error("Помилка у циклі Auto-Heal: %s", e)
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Autonomous Self-Healing System for TG Bots")
    parser.add_argument("--sync", action="store_true", help="Sync errors from Oracle VM before running")
    parser.add_argument("--id", type=str, help="Heal a specific error ID")
    parser.add_argument("--dry-run", action="store_true", help="Diagnose and show proposed fix without committing")
    parser.add_argument("--no-commit", action="store_true", help="Apply fix to file without git commit")
    parser.add_argument("--watch", action="store_true", help="Run in background daemon mode")
    parser.add_argument("--interval", type=int, default=60, help="Check interval in seconds for --watch")
    args = parser.parse_args()

    if args.sync or args.watch:
        sync_remote_errors()

    if args.watch:
        watch_loop(interval=args.interval, auto_commit=not args.no_commit)
        return

    unresolved = get_unresolved_error_files()

    if args.id:
        target = [f for f in unresolved if args.id in f]
        if not target:
            fpath = os.path.join(ERROR_DIR, f"{args.id}.json")
            if os.path.exists(fpath):
                target = [fpath]
            else:
                logger.error("❌ Помилку з ID '%s' не знайдено.", args.id)
                sys.exit(1)
        unresolved = target

    if not unresolved:
        logger.info("✅ Усі системи стабільні. Невирішених помилок не виявлено!")
        return

    logger.info("🛠️ Знайдено помилок для виправлення: %d", len(unresolved))
    for fpath in unresolved:
        heal_error(fpath, auto_commit=not args.no_commit, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
