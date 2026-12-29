#!/usr/bin/env python3
import os
import sys
import json
import argparse
import subprocess
from error_tracker import (
    ERROR_DIR,
    find_error_file,
    get_unresolved_errors,
    mark_error_resolved,
    format_error_summary,
)

SSH_HOST = os.environ.get("AUTO_HEAL_SSH_HOST", "ubuntu@130.61.116.233")
SSH_KEY = os.environ.get("AUTO_HEAL_SSH_KEY", os.path.expanduser(r"~/.ssh/id_ed25519"))
REMOTE_ERROR_DIR = os.environ.get("AUTO_HEAL_REMOTE_ERROR_DIR", "/home/ubuntu/tg-video-saver/logs/errors/")


def sync_remote_errors():
    """Syncs error JSON files from configured Oracle VM directory into local logs/errors/."""
    print("🔄 Синхронізую помилки з Oracle VM...")
    os.makedirs(ERROR_DIR, exist_ok=True)
    if not SSH_KEY or not os.path.exists(SSH_KEY):
        print("⚠️ SSH-ключ не знайдено, синхронізацію пропущено.")
        return

    try:
        cmd = ["scp", "-i", SSH_KEY, f"{SSH_HOST}:{REMOTE_ERROR_DIR}*.json", f"{ERROR_DIR}/"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            print("✅ Синхронізація успішна.")
        elif "No such file" in res.stderr or "not found" in res.stderr:
            print("ℹ️ На сервері ще немає зареєстрованих файлів помилок.")
        else:
            print(f"⚠️ Попередження SCP: {res.stderr.strip()}")
    except Exception as e:
        print(f"⚠️ Помилка SCP з {REMOTE_ERROR_DIR}: {e}")


def push_resolution_to_remote(error_id: str) -> bool:
    """Pushes resolved error JSON file back to its originating remote error dir."""
    if not SSH_KEY or not os.path.exists(SSH_KEY):
        print("⚠️ SSH-ключ не знайдено, статус оновлено лише локально.")
        return False
    target_file = find_error_file(error_id)
    if not target_file:
        print(f"❌ Файл для {error_id} не знайдено.")
        return False
    try:
        cmd = ["scp", "-i", SSH_KEY, target_file, f"{SSH_HOST}:{REMOTE_ERROR_DIR}"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            print(f"✅ Статус вирішення відправлено на Oracle VM для {error_id}.")
            return True
        print(f"⚠️ Не вдалося оновити статус на сервері: {res.stderr.strip()}")
        return False
    except Exception as e:
        print(f"⚠️ Помилка відправки статусу на Oracle VM: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="TG Bot Error Tracker & Inspector")
    parser.add_argument("--sync", action="store_true", help="Sync latest error logs from Oracle VM")
    parser.add_argument("--resolve", type=str, help="Mark an exact error ID as resolved")
    parser.add_argument("--note", type=str, default="", help="Resolution explanation note")
    parser.add_argument("--details", type=str, help="Show full traceback and context for an error ID")
    parser.add_argument("--heal", nargs="?", const="all", type=str, help="Diagnose & prepare fix using Gemini AI")
    parser.add_argument("--commit", action="store_true", help="Commit verified fix locally")
    parser.add_argument("--dry-run", action="store_true", help="Diagnose without modifying files")
    args = parser.parse_args()

    if args.heal:
        from auto_heal import heal_error, get_unresolved_error_files
        sync_remote_errors()
        if args.heal == "all":
            unresolved = get_unresolved_error_files()
        else:
            fpath = find_error_file(args.heal)
            if not fpath:
                print(f"❌ Помилку з ID '{args.heal}' не знайдено або ID неоднозначний.")
                sys.exit(1)
            unresolved = [fpath]
        if not unresolved:
            print("✅ Немає помилок для авто-виправлення!")
            return
        print(f"🩺 Запуск Auto-Heal для {len(unresolved)} помилок...")
        for fpath in unresolved:
            heal_error(fpath, auto_commit=args.commit, dry_run=args.dry_run)
        return

    if args.sync or (not args.resolve and not args.details):
        sync_remote_errors()

    if args.resolve:
        success = mark_error_resolved(args.resolve, args.note or "Resolved by developer/AI agent")
        if success:
            print(f"✅ Помилку {args.resolve} позначено як ВИРІШЕНУ!")
            push_resolution_to_remote(args.resolve)
        else:
            print(f"❌ Помилку з ID {args.resolve} не знайдено або ID неоднозначний.")
            sys.exit(1)
        return

    if args.details:
        fpath = find_error_file(args.details)
        if not fpath:
            print(f"❌ Помилку з ID {args.details} не знайдено або ID неоднозначний.")
            sys.exit(1)
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    errors = get_unresolved_errors()
    if not errors:
        print("✅ Невирішених багів немає! Бот працює відмінно.")
        return

    print(format_error_summary())


if __name__ == "__main__":
    main()
