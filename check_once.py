#!/usr/bin/env python3
"""Одноразовая проверка отключений света для запуска без ПК (GitHub Actions / cron).
ДТЭК Киевские региональные электросети (Киевская область), очередь GPV2.1.
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

KYIV_TZ = ZoneInfo("Europe/Kyiv")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
GROUP_ID = os.getenv("GROUP_ID", "GPV2.1").strip().upper()
if not GROUP_ID.startswith("GPV"):
    GROUP_ID = f"GPV{GROUP_ID}"

REGION_JSON_URL = os.getenv(
    "REGION_JSON_URL",
    "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json",
).strip()
WARN_MINUTES = int(os.getenv("WARN_MINUTES", "20"))
SEND_SCHEDULE_IMAGE = os.getenv("SEND_SCHEDULE_IMAGE", "true").lower() in ("1", "true", "yes")
NOTIFY_MAYBE = os.getenv("NOTIFY_MAYBE", "false").lower() in ("1", "true", "yes")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("check_once")


def group_image_url(group_id: str) -> str:
    num = group_id.upper().replace("GPV", "").replace(".", "-")
    return f"https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/images/kyiv-region/gpv-{num}.png"


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Не удалось прочитать %s: %s", STATE_FILE, e)
    return {
        "group_id": GROUP_ID,
        "schedules": {},
        "last_update_str": None,
        "last_attention": None,
        "sent_alerts": [],
    }


def save_state(state: dict) -> None:
    if len(state.get("sent_alerts", [])) > 500:
        state["sent_alerts"] = state["sent_alerts"][-300:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def send_message(text: str) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        data = r.json()
        if not data.get("ok"):
            log.error("Telegram API error: %s", data.get("description"))
            return False
        return True
    except Exception as e:
        log.error("Ошибка отправки в Telegram: %s", e)
        return False


def send_photo(photo_url: str, caption: str = "") -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    try:
        requests.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "photo": f"{photo_url}?t={int(time.time())}",
                "caption": caption,
                "parse_mode": "HTML",
            },
            timeout=20,
        )
    except Exception as e:
        log.warning("Не удалось отправить картинку: %s", e)


def _clean_text(text: Optional[str]) -> Optional[str]:
        if not isinstance(text, str):
        return None
    t = re.sub(r"\s+", " ", text).strip()
    return t or None


def hour_value_to_slots(val: str) -> Tuple[str, str]:
    v = (val or "yes").strip().lower()
    if v == "no":
        return ("off", "off")
    if v == "first":
        return ("off", "on")
    if v == "second":
        return ("on", "off")
    if v == "maybe":
        return ("maybe", "maybe")
    if v == "mfirst":
        return ("maybe", "on")
    if v == "msecond":
        return ("on", "maybe")
    return ("on", "on")


def extract_intervals(hour_map: Dict[str, str]) -> List[List]:
    slots: List[str] = []
    for h in range(1, 25):
        s1, s2 = hour_value_to_slots(hour_map.get(str(h), "yes"))
        slots.append(s1)
        slots.append(s2)

    if not NOTIFY_MAYBE:
        slots = ["on" if s == "maybe" else s for s in slots]

    intervals: List[List] = []
    cur_kind: Optional[str] = None
    cur_start = 0
    for idx, kind in enumerate(slots):
        if kind == "on":
            if cur_kind is not None:
                intervals.append([cur_start * 30, idx * 30, cur_kind])
                cur_kind = None
        else:
            if cur_kind is None:
                cur_kind = kind
                cur_start = idx
            elif cur_kind != kind:
                intervals.append([cur_start * 30, idx * 30, cur_kind])
                cur_kind = kind
                cur_start = idx
    if cur_kind is not None:
        intervals.append([cur_start * 30, 48 * 30, cur_kind])
    return intervals


def fmt_min(m: int) -> str:
    return "24:00" if m >= 1440 else f"{m // 60:02d}:{m % 60:02d}"


def fmt_date_ru(date_key: str) -> str:
    now = datetime.now(KYIV_TZ)
    today = now.strftime("%Y-%m-%d")
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    d_disp = datetime.strptime(date_key, "%Y-%m-%d").strftime("%d.%m")
    if date_key == today:
        return f"сегодня ({d_disp})"
    if date_key == tomorrow:
        return f"завтра ({d_disp})"
    return d_disp


def fmt_intervals(intervals: List[List]) -> str:
    if not intervals:
        return "🟢 Отключений не запланировано"
    lines = []
    for start_m, end_m, kind in intervals:
        icon = "🔴" if kind == "off" else "⚪"
        label = "" if kind == "off" else " (возмож.)"
        dur_h, dur_rem = divmod(end_m - start_m, 60)
        dur_str = f"{dur_h} ч {dur_rem} мин" if dur_rem else f"{dur_h} ч"
        lines.append(f"{icon} <b>{fmt_min(start_m)} — {fmt_min(end_m)}</b> ({dur_str}){label}")
    return "\n".join(lines)


def main() -> None:
    if not BOT_TOKEN or not CHAT_ID:
        log.error("Не заданы BOT_TOKEN или CHAT_ID в GitHub Secrets / окружении.")
        sys.exit(1)

    r = requests.get(
        REGION_JSON_URL,
        timeout=25,
        headers={"Cache-Control": "no-cache", "User-Agent": "light-outage-gh-bot/1.0"},
    )
    r.raise_for_status()
    raw = r.json()

    fact = raw.get("fact") or {}
    fact_data = fact.get("data") or {}
    update_str = fact.get("update")
    attention = _clean_text(raw.get("attention") or fact.get("attention"))

    new_schedules: Dict[str, List[List]] = {}
    for ts_str, day_groups in fact_data.items():
        if not isinstance(day_groups, dict) or GROUP_ID not in day_groups:
            continue
        dt = datetime.fromtimestamp(int(ts_str), tz=KYIV_TZ)
        new_schedules[dt.strftime("%Y-%m-%d")] = extract_intervals(day_groups[GROUP_ID])

    now = datetime.now(KYIV_TZ)
    today = now.strftime("%Y-%m-%d")
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    relevant = [d for d in (today, tomorrow) if d in new_schedules]

    if not relevant:
        log.warning("В данных нет расписания для %s", GROUP_ID)
        return

    state = load_state()
    old_schedules = state.get("schedules") or {}
    old_attention = state.get("last_attention")

    # Первый запуск: отправляем текущий график, чтобы подтвердить, что бот работает
    if not old_schedules:
        parts = [f"✅ <b>Бот подключён! Киевская обл., очередь {GROUP_ID}</b>"]
        if attention:
            parts.append(f"\n⚠️ <b>Сообщение ДТЭК:</b> {attention}")
        for d in relevant:
            parts.append(f"\nНа {fmt_date_ru(d)}:\n{fmt_intervals(new_schedules[d])}")
        if update_str:
            parts.append(f"\n<i>Обновлено ДТЭК: {update_str}</i>")
        send_message("\n".join(parts))
        if SEND_SCHEDULE_IMAGE:
            send_photo(group_image_url(GROUP_ID), caption=f"График {GROUP_ID}")
    else:
        msgs = []
        schedule_changed = False
        for d in relevant:
            if d not in old_schedules:
                schedule_changed = True
                msgs.append(f"🆕 Появился график на <b>{fmt_date_ru(d)}</b> ({GROUP_ID}):\n{fmt_intervals(new_schedules[d])}")
            elif old_schedules[d] != new_schedules[d]:
                schedule_changed = True
                msgs.append(
                    f"🔄 <b>График на {fmt_date_ru(d)} изменился ({GROUP_ID})!</b>\n\n"
                    f"Было:\n{fmt_intervals(old_schedules[d])}\n\n"
                    f"Стало:\n{fmt_intervals(new_schedules[d])}"
                )

        if attention and attention != old_attention:
            msgs.append(f"⚠️ <b>Новое сообщение от ДТЭК:</b>\n{attention}")

        if msgs:
            footer = f"\n\n<i>Обновлено ДТЭК: {update_str}</i>" if update_str else ""
            send_message("\n\n".join(msgs) + footer)
            if schedule_changed and SEND_SCHEDULE_IMAGE:
                send_photo(group_image_url(GROUP_ID), caption=f"Актуальный график {GROUP_ID}")

    # Проверка предупреждений до отключения/включения
    now_min = now.hour * 60 + now.minute
    sent = set(state.get("sent_alerts") or [])
    for start_m, end_m, kind in new_schedules.get(today, []):
        if kind != "off":
            continue
        diff_off = start_m - now_min
        key_off = f"{today}|off|{start_m}"
        if 0 < diff_off <= WARN_MINUTES and key_off not in sent:
            send_message(
                f"⚠️ <b>Через {diff_off} мин отключение света!</b>\n"
                f"Киевская обл., {GROUP_ID}: <b>{fmt_min(start_m)} — {fmt_min(end_m)}</b>"
            )
            sent.add(key_off)
        if end_m < 1440:
            diff_on = end_m - now_min
            key_on = f"{today}|on|{end_m}"
            if 0 < diff_on <= WARN_MINUTES and key_on not in sent:
                send_message(
                    f"💡 <b>Через {diff_on} мин по графику включат свет!</b>\n"
                    f"Киевская обл., {GROUP_ID} ({fmt_min(end_m)})"
                )
                sent.add(key_on)

    state["group_id"] = GROUP_ID
    state["schedules"] = {d: new_schedules[d] for d in relevant}
    state["last_update_str"] = update_str
    state["last_attention"] = attention
    state["sent_alerts"] = list(sent)
    save_state(state)
    log.info("Проверка завершена успешно (%s).", GROUP_ID)


if __name__ == "__main__":
    main()
