#!/usr/bin/env python3
import os
import json
import argparse
import subprocess
from error_tracker import (
    ERROR_DIR,
    get_unresolved_errors,
    mark_error_resolved,
    format_error_summary,
)

SSH_HOST = "ubuntu@130.61.116.233"
SSH_KEY = r"C:\Users\diorr\.ssh\id_ed25519"
REMOTE_ERROR_DIRS = [
    "/home/ubuntu/tg-alerts-bot/logs/errors/",
    "/home/ubuntu/tg-video-saver/logs/errors/",
]


def sync_remote_errors():
    """Syncs error JSON files from Oracle VM into local logs/errors/."""
    print("🔄 Синхронізую помилки з Oracle VM...")
    os.makedirs(ERROR_DIR, exist_ok=True)
    if not os.path.exists(SSH_KEY):
        print("⚠️ SSH-ключ не знайдено, синхронізацію пропущено.")
        return

    any_synced = False
    for remote_dir in REMOTE_ERROR_DIRS:
        try:
            cmd = [
                "scp",
                "-i", SSH_KEY,
                f"{SSH_HOST}:{remote_dir}*.json",
                f"{ERROR_DIR}/",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode == 0:
                any_synced = True
        except Exception as e:
            print(f"⚠️ Помилка SCP з {remote_dir}: {e}")

    if any_synced:
        print("✅ Синхронізація успішна.")
    else:
        print("ℹ️ На сервері ще немає нових зареєстрованих файлів помилок.")


def push_resolution_to_remote(error_id: str):
    """Pushes resolved error JSON file back to Oracle VM."""
    if not os.path.exists(SSH_KEY):
        return
    target_file = None
    for fname in os.listdir(ERROR_DIR):
        if fname.endswith(".json") and (fname == f"{error_id}.json" or error_id in fname):
            target_file = os.path.join(ERROR_DIR, fname)
            break
    if target_file and os.path.exists(target_file):
        for remote_dir in REMOTE_ERROR_DIRS:
            try:
                cmd = ["scp", "-i", SSH_KEY, target_file, f"{SSH_HOST}:{remote_dir}"]
                subprocess.run(cmd, check=True, capture_output=True, timeout=15)
            except Exception:
                pass
        print(f"✅ Статус вирішення відправлено на Oracle VM для {error_id}.")


def main():
    parser = argparse.ArgumentParser(description="TG Bot Error Tracker & Inspector")
    parser.add_argument("--sync", action="store_true", help="Sync latest error logs from Oracle VM")
    parser.add_argument("--resolve", type=str, help="Mark an error ID as resolved")
    parser.add_argument("--note", type=str, default="", help="Resolution explanation note")
    parser.add_argument("--details", type=str, help="Show full traceback and context for an error ID")
    parser.add_argument("--heal", nargs="?", const="all", type=str, help="Auto-diagnose, repair, validate & commit using Gemini AI")
    parser.add_argument("--dry-run", action="store_true", help="Diagnose and propose fix without committing (used with --heal)")
    args = parser.parse_args()

    if args.heal:
        from auto_heal import heal_error, get_unresolved_error_files
        sync_remote_errors()
        target_id = args.heal
        unresolved = get_unresolved_error_files()
        if target_id != "all":
            unresolved = [f for f in unresolved if target_id in f]
            if not unresolved:
                fpath = os.path.join(ERROR_DIR, f"{target_id}.json")
                if os.path.exists(fpath):
                    unresolved = [fpath]
        if not unresolved:
            print("✅ Немає помилок для авто-виправлення!")
            return
        print(f"🩺 Запуск Auto-Heal для {len(unresolved)} помилок...")
        for fpath in unresolved:
            heal_error(fpath, auto_commit=True, dry_run=args.dry_run)
        return

    if args.sync or (not args.resolve and not args.details):
        sync_remote_errors()

    if args.resolve:
        success = mark_error_resolved(args.resolve, args.note or "Resolved by developer/AI agent")
        if success:
            print(f"✅ Помилку {args.resolve} позначено як ВИРІШЕНУ!")
            push_resolution_to_remote(args.resolve)
        else:
            print(f"❌ Помилку з ID {args.resolve} не знайдено.")
        return

    if args.details:
        found = False
        for fname in os.listdir(ERROR_DIR):
            if fname.endswith(".json") and (fname == f"{args.details}.json" or args.details in fname):
                fpath = os.path.join(ERROR_DIR, fname)
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                print(json.dumps(data, ensure_ascii=False, indent=2))
                found = True
                break
        if not found:
            print(f"❌ Помилку з ID {args.details} не знайдено.")
        return

    errors = get_unresolved_errors()
    if not errors:
        print("✅ Невирішених багів немає! Бот працює відмінно.")
        return

    print(format_error_summary())


if __name__ == "__main__":
    main()
