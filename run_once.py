"""Разовый запуск сверки и отправка отчёта в Telegram (для GitHub Actions / планировщика).

Примеры:
  python run_once.py                      # «авто»: дневной отчёт; 1-го — ещё и месяц; в понедельник — выборка
  python run_once.py --kind daily --day 23.10.2026
  python run_once.py --kind month --month 10.2026
  python run_once.py --kind period --start 01.10.2026 --end 31.10.2026
  python run_once.py --kind spot --n 10
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from billz_client import token_expiry
from config import get_settings
from reconcile import slice_result
from report import Reporter, split_message
from service import Service, month_bounds

settings = get_settings()
TZ = ZoneInfo(settings.timezone)


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%d.%m.%Y").date()


def _plain(html_text: str) -> str:
    """HTML → обычный текст: запасной вариант, если Telegram не принял разметку."""
    import html
    import re

    return html.unescape(re.sub(r"<[^>]+>", "", html_text))


def send_chunk(url: str, chat_id: int, text: str) -> bool:
    """Отправка одного сообщения с повторами. Возвращает True, если доставлено."""
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    for attempt in range(5):
        try:
            r = requests.post(url, json=payload, timeout=30)
        except requests.RequestException as e:
            print(f"Telegram {chat_id}: нет связи ({e})", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
            continue
        if r.ok:
            return True
        if r.status_code == 429:  # слишком часто — ждём, сколько просит Telegram
            wait = (r.json().get("parameters") or {}).get("retry_after", 5) if r.headers.get(
                "content-type", "").startswith("application/json") else 5
            time.sleep(min(int(wait) + 1, 60))
            continue
        if r.status_code == 400 and "parse" in r.text.lower() and "parse_mode" in payload:
            # битая HTML-разметка — отправляем тем же текстом без разметки
            payload = {"chat_id": chat_id, "text": _plain(text), "disable_web_page_preview": True}
            continue
        if r.status_code >= 500:
            time.sleep(5 * (attempt + 1))
            continue
        print(f"Telegram {chat_id}: {r.status_code} {r.text[:200]}", file=sys.stderr)
        return False
    return False


def send(parts: list[str]) -> None:
    if not settings.telegram_token or not settings.allowed_chat_ids:
        print("\n\n".join(parts))
        raise SystemExit("Не заданы TELEGRAM_BOT_TOKEN / ALLOWED_CHAT_IDS — отчёт выведен в консоль.")
    url = f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage"
    failed = 0
    for cid in settings.allowed_chat_ids:
        for part in parts:
            for chunk in split_message(part):
                if not send_chunk(url, cid, chunk):
                    failed += 1
    if failed:
        raise SystemExit(f"Не доставлено сообщений: {failed}")


def is_permanent(ex: Exception) -> bool:
    """Ошибки настройки — повтор не поможет (нет листа, неверный пароль и т.п.)."""
    if isinstance(ex, (LookupError, ValueError, KeyError)):
        return True
    text = str(ex)
    return any(s in text for s in ("Автовход", "не принял вход", "Нет токена", "отклонил токен", "истёк"))


def with_retries(fn, attempts: int = 3, delays=(30, 90)):
    """Временные сбои (Billz/Google/сеть) повторяем: через 30 с, потом через 90 с."""
    for i in range(attempts):
        try:
            return fn()
        except Exception as ex:  # noqa: BLE001
            if is_permanent(ex) or i == attempts - 1:
                raise
            print(f"Попытка {i + 1} не удалась: {type(ex).__name__}: {ex}. Повтор…", file=sys.stderr)
            time.sleep(delays[min(i, len(delays) - 1)])


def next_month_sheet_warning(service: "Service", today: date) -> str:
    """С 25-го числа проверяем, что лист следующего месяца уже создан."""
    if today.day < 25:
        return ""
    y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    try:
        service.resolve_tab(y, m)
        return ""
    except LookupError as e:
        return f"📄 Заранее: {e}"
    except Exception:  # noqa: BLE001 — проверка не должна мешать отчёту
        return ""


def token_warning() -> str:
    # при ключе API или автовходе по паролю напоминать про токен не нужно
    if settings.billz_secret_token or (settings.billz_phone and settings.billz_password):
        return ""
    token = settings.billz_access_token
    if not token:
        return "🔑 Нет токена Billz: добавьте секрет BILLZ_ACCESS_TOKEN в GitHub (Settings → Secrets → Actions)."
    exp = token_expiry(token)
    if not exp:
        return ""
    days = (exp.astimezone(TZ).date() - datetime.now(TZ).date()).days
    if days <= 3:
        return (f"🔑 Токен Billz действует до {exp.astimezone(TZ):%d.%m.%Y} (осталось {max(days, 0)} дн.). "
                "Обновите секрет BILLZ_ACCESS_TOKEN в GitHub: Settings → Secrets and variables → Actions.")
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="auto", choices=["auto", "daily", "month", "period", "spot"])
    ap.add_argument("--day", help="ДД.ММ.ГГГГ для daily (по умолчанию сегодня)")
    ap.add_argument("--month", help="ММ.ГГГГ для month (по умолчанию прошлый месяц)")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--n", type=int, default=5)
    a = ap.parse_args()

    now = datetime.now(TZ)
    today = now.date()
    service = Service(settings)
    rep = Reporter(settings.spreadsheet_id, settings.billz_subdomain or "app")
    jobs: list[tuple[str, date, date]] = []

    if a.kind == "auto":
        # запуск после полуночи (например, расписание GitHub опоздало) — сверяем прошедший день, а не новый пустой
        day = today - timedelta(days=1) if now.hour < 12 else today
        jobs.append(("daily", day, day))
        if day.day == 1:
            prev = day - timedelta(days=1)
            jobs.append(("month", prev.replace(day=1), prev))
        if day.weekday() == 0:
            jobs.append(("spot", day - timedelta(days=7), day - timedelta(days=1)))
    elif a.kind == "daily":
        d = parse_date(a.day) if a.day else today
        jobs.append(("daily", d, d))
    elif a.kind == "month":
        if a.month:
            mm, yy = a.month.split(".")
            s, e = month_bounds(int(yy), int(mm))
        else:
            prev = today.replace(day=1) - timedelta(days=1)
            s, e = month_bounds(prev.year, prev.month)
        jobs.append(("month", s, min(e, today)))
    elif a.kind == "period":
        jobs.append(("period", parse_date(a.start), parse_date(a.end)))
    else:  # spot: по умолчанию с начала месяца, или заданный период (выборка за неделю по понедельникам)
        s = parse_date(a.start) if a.start else today.replace(day=1)
        e = parse_date(a.end) if a.end else today
        jobs.append(("spot", s, e))

    parts: list[str] = []
    warn = token_warning()
    if warn:
        parts.append(warn)
    errors = 0
    for kind, s, e in jobs:
        try:
            if kind == "daily":
                mtd = with_retries(lambda: service.run(s.replace(day=1), s))
                parts += rep.daily(slice_result(mtd, s, s), mtd)
            else:
                res = with_retries(lambda: service.run(s, e))
                parts += {"month": rep.monthly, "period": rep.period}.get(kind, lambda r: rep.spot(r, a.n))(res)
        except Exception as ex:  # молчание = «всё хорошо», поэтому об ошибке сообщаем
            errors += 1
            parts.append(f"⚠️ Не удалось сделать сверку ({s:%d.%m}–{e:%d.%m}): {type(ex).__name__}: {ex}")
    if any(k == "daily" for k, _, _ in jobs):
        warn_sheet = next_month_sheet_warning(service, jobs[0][1])
        if warn_sheet:
            parts.append(warn_sheet)
    send(parts)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as ex:  # непредвиденный сбой до отправки отчёта — всё равно сообщаем
        try:
            send([f"⚠️ Сверка упала с непредвиденной ошибкой: {type(ex).__name__}: {ex}"])
        finally:
            raise
