# -*- coding: utf-8 -*-
"""Lightweight schedule timing / daily idempotency gate for Stock Alarm.

No external dependencies. Used before pip/apt install and rechecked in stock_alarm.py.
Only automatic (GitHub cron or trusted external workflow_dispatch) runs are guarded.
"""
import csv
import datetime as dt
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
DELIVERIES = Path("history/scheduled_deliveries.csv")
COLUMNS = ("local_date", "mode", "base_date", "finished_at", "source")

# Automatic execution windows (KST).
# Morning primary 11:30 / backup 11:47.
# Evening primary 18:40 / backup 19:00.
# Inclusive start, exclusive end.
WINDOWS = {
    "intraday": (dt.time(11, 20), dt.time(12, 20)),
    "main": (dt.time(18, 30), dt.time(20, 0)),
}


def _read_rows():
    if not DELIVERIES.exists():
        return []
    try:
        with DELIVERIES.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or not set(COLUMNS).issubset(reader.fieldnames):
                raise ValueError("완료 이력 CSV 열 구성이 잘못됨")
            return list(reader)
    except Exception as e:
        raise RuntimeError(
            f"자동실행 완료 이력 읽기 실패(중복 전송 방지): "
            f"{type(e).__name__}: {e}"
        ) from e


def completed(mode, local_date):
    date = local_date.isoformat() if isinstance(local_date, dt.date) else str(local_date)
    return any(
        r.get("local_date") == date and r.get("mode") == mode
        for r in _read_rows()
    )


def allowed(mode, now=None, automatic=None):
    now = now or dt.datetime.now(KST)
    automatic = (
        os.environ.get("AUTO_TRIGGER", "false").lower() == "true"
        if automatic is None else bool(automatic)
    )

    if not automatic:
        return True, "수동 실행: 자동 예약 시간 제한/중복 건너뜀 미적용"

    if mode not in WINDOWS:
        return False, f"지원하지 않는 자동 실행 모드: {mode}"

    if now.weekday() >= 5:
        return False, "휴일(주말) 자동 실행 차단"

    start, end = WINDOWS[mode]
    local_t = now.timetz().replace(tzinfo=None)

    if not (start <= local_t < end):
        return False, (
            f"예약 지연 감지: {mode} 실행 "
            f"{now.strftime('%Y-%m-%d %H:%M:%S %Z')}; "
            f"허용 구간 {start.strftime('%H:%M')}~"
            f"{end.strftime('%H:%M')} (한국시간). "
            "지난 예약이 늦게 시작되어 전송하지 않습니다"
        )

    if completed(mode, now.date()):
        return False, f"중복 자동 실행 생략: {now.date()} / {mode} 이미 성공"

    return True, (
        f"자동 실행 허용: {mode} / "
        f"{now.strftime('%Y-%m-%d %H:%M:%S %Z')}"
    )


def mark_success(mode, base_date="", now=None):
    """Mark only after successful output."""
    now = now or dt.datetime.now(KST)

    if mode not in WINDOWS:
        raise ValueError(f"잘못된 자동 실행 모드: {mode}")

    rows = _read_rows()
    key = (now.date().isoformat(), mode)

    if any((r["local_date"], r["mode"]) == key for r in rows):
        print(f"[예약보호] 완료 기록 이미 존재: {key}")
        return

    rows.append({
        "local_date": key[0],
        "mode": mode,
        "base_date": str(base_date),
        "finished_at": now.isoformat(timespec="seconds"),
        "source": os.environ.get("TRIGGER_SOURCE", "unknown"),
    })

    DELIVERIES.parent.mkdir(parents=True, exist_ok=True)
    temp = DELIVERIES.with_suffix(".csv.tmp")

    try:
        with temp.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp, DELIVERIES)
    finally:
        if temp.exists():
            temp.unlink()

    print(
        f"[예약보호] {mode} 완료 기록 저장: "
        f"{key[0]} / 기준일 {base_date}"
    )


def main():
    mode = os.environ.get("MODE", "main").lower().strip()
    ok, reason = allowed(mode)
    print("[예약보호]", reason)

    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"proceed={'true' if ok else 'false'}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
