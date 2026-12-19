from datetime import datetime
import json
import threading
from pathlib import Path

log_path = Path(__file__).resolve().parent / "logs" / "reminders.json"
the_file = Path(log_path)
_file_lock = threading.Lock()


def parse_datetime(date_str, time_str):
    if not isinstance(date_str, str) or not isinstance(time_str, str):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(f"{date_str.strip()} {time_str.strip()}", fmt)
        except ValueError:
            continue
    return None


def load_reminders():
    if not the_file.exists() or the_file.stat().st_size == 0:
        return []
    try:
        return json.loads(the_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def write_reminders(reminders):
    the_file.parent.mkdir(parents=True, exist_ok=True)
    the_file.write_text(json.dumps(reminders, indent=4), encoding="utf-8")


def save_reminder(text, date, time, next_launch=False):
    today = datetime.now().strftime("%Y-%m-%d")
    if not date or date == "today":
        date = today

    with _file_lock:
        reminders = load_reminders()
        used_ids = {item.get("id") for item in reminders}

        new_id = 1
        while new_id in used_ids:
            new_id += 1

        new_item = {
            "id": new_id,
            "text": text,
            "date": date,
            "time": time,
            "next_launch": bool(next_launch),
        }

        new_fields = {k: v for k, v in new_item.items() if k != "id"}
        for item in reminders:
            if {k: v for k, v in item.items() if k != "id"} == new_fields:
                return item["id"]

        reminders.append(new_item)
        write_reminders(reminders)
        return new_id


def delete_reminder(reminder_ids):
    if isinstance(reminder_ids, (list, tuple, set)):
        targets = set(reminder_ids)
    else:
        targets = {reminder_ids}

    with _file_lock:
        reminders = load_reminders()
        removed = [item for item in reminders if item.get("id") in targets]
        kept = [item for item in reminders if item.get("id") not in targets]
        write_reminders(kept)
        return f"Removed IDs {sorted(targets)}: {removed}"


def clear_expired_reminders():
    now = datetime.now()
    with _file_lock:
        reminders = load_reminders()
        kept = []
        for item in reminders:
            if item.get("next_launch"):
                kept.append(item)
                continue

            due_at = parse_datetime(item.get("date"), item.get("time"))
            if due_at is not None and now > due_at:
                print(f"Removed expired reminder ID {item.get('id')}: {item.get('text')}")
                continue

            kept.append(item)

        if len(kept) != len(reminders):
            write_reminders(kept)


def get_due_reminders():
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    with _file_lock:
        reminders = load_reminders()

    due_list = []
    for item in reminders:
        due_at = parse_datetime(item.get("date"), item.get("time"))
        if item.get("date") == today:
            if due_at is None or now <= due_at or item.get("next_launch"):
                due_list.append(item)
        elif item.get("next_launch") and due_at is not None and now > due_at:
            due_list.append(item)

    return due_list