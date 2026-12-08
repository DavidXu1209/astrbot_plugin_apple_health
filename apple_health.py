"""把 Apple Health 导出的 JSON 收成身体监测插件能用的一行行记录。

手机上的「健康」没有服务器接口。Health Auto Export、Marrow 这类 App
会按下面的形状 POST 过来::

    {"data": {"metrics": [{"name": "step_count", "units": "count",
                           "data": [{"date": "2026-11-09", "qty": 8746}]}]}}

身体监测插件的库是 raw_data，时间字符串要能按日期前缀对上。
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# shortcut: 日期只写年月日时按北京时间中午记账。人在国外、电脑又不是中国时区时要改这里。
TZ = timezone(timedelta(hours=8))

_KINDS = {
    "heart_rate": "hr",
    "resting_heart_rate": "resting",
    "step_count": "steps",
    "steps": "steps",
    "sleep_analysis": "sleep",
    "oxygen_saturation": "spo2",
    "blood_oxygen": "spo2",
    "spo2": "spo2",
    "body_mass": "weight",
    "weight": "weight",
    "body_fat_percentage": "fat",
    "body_fat": "fat",
    "body_mass_index": "bmi",
    "bmi": "bmi",
    "lean_body_mass": "lean",
}

_FIELDS = (
    "timestamp",
    "heart_rate",
    "steps",
    "sleep_duration",
    "sleep_score",
    "spo2",
    "weight",
    "body_fat",
    "bmi",
    "muscle_mass",
)

_INSERT_COLUMNS = (
    "timestamp", "source", "heart_rate", "steps", "sleep_duration", "sleep_score",
    "spo2", "stress", "hrv", "calories", "distance", "weight", "body_fat", "bmi",
    "muscle_mass", "water_rate", "bone_mass", "basal_metabolism", "visceral_fat",
    "raw_json",
)

_OLD_BASELINE_COUNT = """        rows = c.fetchall()
        conn.close()

        if len(rows) < 10:
            return None
"""

_NEW_BASELINE_COUNT = """        rows = c.fetchall()
        conn.close()

        # apple-health-baseline: a daily export has one row per day, so 10 samples never fit in 7 days
        if len(rows) < min(10, self.baseline_days):
            return None
"""

_OLD_BASELINE_READY = """        c.execute("SELECT COUNT(*) FROM raw_data")
        count = c.fetchone()[0]
        conn.close()

        min_records = self.baseline_days * 24 * 2
        return count >= min_records
"""

_NEW_BASELINE_READY = """        c.execute("SELECT COUNT(*) FROM raw_data")
        count = c.fetchone()[0]
        min_records = self.baseline_days * 24 * 2
        if count >= min_records:
            conn.close()
            return True
        # apple-health-baseline: one Apple Health row per day never reaches 7*24*2 samples
        c.execute("SELECT COUNT(DISTINCT substr(timestamp, 1, 10)) FROM raw_data")
        days = c.fetchone()[0] or 0
        conn.close()
        return days >= self.baseline_days and count >= min(10, self.baseline_days)
"""

_OLD_RECORDED_AT = """            elif metric_type in ["bmi"] and value:
                result["bmi"] = float(value)

        return result
"""

_NEW_RECORDED_AT = """            elif metric_type in ["bmi"] and value:
                result["bmi"] = float(value)

        # apple-health-recorded-at: Apple Health rows carry the sample time here
        recorded_at = data.get("recorded_at")
        if isinstance(recorded_at, str) and recorded_at.strip():
            result["timestamp"] = recorded_at.strip()

        return result
"""


def parse_apple_time(value: str) -> datetime | None:
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        year, month, day = (int(part) for part in text.split("-"))
        return datetime(year, month, day, 12, 0, tzinfo=TZ)
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(?:\s*([+-])(\d{2}):?(\d{2}))?",
        text,
    )
    if not match:
        return None
    date, clock, sign, hour, minute = match.groups()
    if len(clock) == 5:
        clock += ":00"
    if sign is None:
        return datetime.fromisoformat(f"{date}T{clock}").replace(tzinfo=TZ)
    return datetime.fromisoformat(f"{date}T{clock}{sign}{hour}:{minute}")


def stamp(when: datetime) -> str:
    local = when.astimezone(TZ).replace(tzinfo=None)
    return local.isoformat(timespec="seconds")


def record_key(row: dict) -> str:
    parts = [row["timestamp"]]
    for field in _FIELDS[1:]:
        value = row.get(field)
        if value is not None:
            parts.append(f"{field}={_stable(value)}")
    return "|".join(parts)


def build_records(payload: dict) -> list[dict]:
    grouped: dict[str, list[tuple[datetime, dict, str]]] = {}
    for metric in _metric_list(payload):
        if not isinstance(metric, dict):
            continue
        kind = _KINDS.get(_norm_name(str(metric.get("name") or "")))
        if not kind:
            continue
        units = str(metric.get("units") or "")
        points = metric.get("data")
        if not isinstance(points, list):
            continue
        bucket = grouped.setdefault(kind, [])
        for point in points:
            if not isinstance(point, dict):
                continue
            when = _point_time(point)
            if when is None:
                continue
            bucket.append((when, point, units))

    heart = _heart_rows(grouped.get("hr") or [])
    if not heart:
        heart = _heart_rows(grouped.get("resting") or [])
    rows = heart
    rows.extend(_step_rows(grouped.get("steps") or []))
    rows.extend(_sleep_rows(grouped.get("sleep") or []))
    rows.extend(_sample_rows(grouped.get("spo2") or [], "spo2", _percent, 50, 100))
    rows.extend(_last_per_day(grouped.get("weight") or [], "weight", _mass_kg, 20, 400))
    rows.extend(_last_per_day(grouped.get("fat") or [], "body_fat", _percent, 2, 70))
    rows.extend(_last_per_day(grouped.get("bmi") or [], "bmi", lambda value, units: value, 10, 80))
    rows.extend(_last_per_day(grouped.get("lean") or [], "muscle_mass", _mass_kg, 10, 150))
    rows.sort(key=lambda row: row["timestamp"])
    return rows


def to_webhook(row: dict) -> dict:
    """身体监测 /upload 能认的形状。心率带 time，其它指标靠 recorded_at。"""
    body: dict = {"recorded_at": row["timestamp"]}
    when = row["timestamp"]
    if row.get("heart_rate") is not None:
        body["heart_rate"] = [{"bpm": row["heart_rate"], "time": when}]
    if row.get("steps") is not None:
        body["steps"] = [{"count": int(row["steps"]), "time": when}]
    if row.get("sleep_duration") is not None:
        seconds = float(row["sleep_duration"]) * 60
        sleep: dict = {"duration_seconds": seconds, "time": when}
        deep = row.get("deep_minutes")
        if deep:
            sleep["stages"] = [{"stage": "deep", "duration_seconds": float(deep) * 60}]
        body["sleep"] = [sleep]
    if row.get("spo2") is not None:
        body["oxygen_saturation"] = [{"percentage": row["spo2"], "time": when}]
    if row.get("weight") is not None:
        body["weight"] = [{"kilograms": row["weight"], "time": when}]
    if row.get("body_fat") is not None:
        body["body_fat"] = [{"percentage": row["body_fat"], "time": when}]
    if row.get("bmi") is not None:
        body["bmi"] = [{"value": row["bmi"], "time": when}]
    if row.get("muscle_mass") is not None:
        body["lean_body_mass"] = [{"kilograms": row["muscle_mass"], "time": when}]
    return body


def insert_rows(db_path: Path, rows: list[dict]) -> None:
    connection = sqlite3.connect(db_path, timeout=30)
    try:
        cursor = connection.cursor()
        found = cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_data'"
        ).fetchone()
        if not found:
            raise FileNotFoundError(db_path)
        placeholders = ",".join("?" for _ in _INSERT_COLUMNS)
        sql = f"INSERT INTO raw_data ({','.join(_INSERT_COLUMNS)}) VALUES ({placeholders})"
        for row in rows:
            _delete_same_day(cursor, row)
            cursor.execute(sql, _insert_values(row))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def post_rows(url: str, rows: list[dict], timeout: float = 10) -> None:
    for row in rows:
        data = json.dumps(to_webhook(row)).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status >= 300:
                    raise RuntimeError(f"upstream {response.status}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"upstream {exc.code}") from None


def token_ok(expected: str, headers) -> bool:
    secret = (expected or "").strip()
    if not secret:
        return False
    offered = ""
    api_key = headers.get("api-key") or headers.get("x-api-key")
    if api_key:
        offered = api_key.strip()
    else:
        auth = headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            offered = auth[7:].strip()
    if len(offered) != len(secret):
        return False
    mismatch = 0
    for left, right in zip(offered, secret):
        mismatch |= ord(left) ^ ord(right)
    return mismatch == 0


def find_body_db(data_dir: Path) -> Path | None:
    plugin_data = data_dir.parent
    for name in ("astrbot_plugin_body_monitor", "body_monitor"):
        candidate = plugin_data / name / "body_monitor.db"
        if candidate.is_file():
            return candidate
    data_root = plugin_data.parent
    for name in ("astrbot_plugin_body_monitor", "body_monitor"):
        candidate = data_root / "plugins" / name / "body_monitor.db"
        if candidate.is_file():
            return candidate
    return None


def find_body_main(data_dir: Path) -> Path | None:
    plugins = data_dir.parent.parent / "plugins"
    for name in ("astrbot_plugin_body_monitor", "body_monitor"):
        candidate = plugins / name / "main.py"
        if candidate.is_file():
            return candidate
    return None


def patch_source(text: str) -> str:
    if "class BodyMonitorPlugin" not in text:
        return text
    if _OLD_BASELINE_COUNT in text:
        text = text.replace(_OLD_BASELINE_COUNT, _NEW_BASELINE_COUNT, 1)
    if _OLD_BASELINE_READY in text:
        text = text.replace(_OLD_BASELINE_READY, _NEW_BASELINE_READY, 1)
    if "apple-health-recorded-at" not in text and _OLD_RECORDED_AT in text:
        text = text.replace(_OLD_RECORDED_AT, _NEW_RECORDED_AT, 1)
    return text


def patch_body_monitor(data_dir: Path) -> str:
    path = find_body_main(data_dir)
    if path is None:
        return "missing"
    original = path.read_text(encoding="utf-8")
    updated = patch_source(original)
    if updated == original:
        if "apple-health-baseline" in original:
            return "already"
        return "unrecognized"
    backup = path.with_name("main.py.bak-apple-health")
    if not backup.exists():
        backup.write_text(original, encoding="utf-8")
    path.write_text(updated, encoding="utf-8")
    return "patched"


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.connection.execute("CREATE TABLE IF NOT EXISTS sent (key TEXT PRIMARY KEY)")
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def seen(self, key: str) -> bool:
        row = self.connection.execute("SELECT 1 FROM sent WHERE key = ?", (key,)).fetchone()
        return row is not None

    def mark(self, keys: list[str]) -> None:
        self.connection.executemany("INSERT OR IGNORE INTO sent (key) VALUES (?)", ((key,) for key in keys))
        self.connection.commit()


class Ingest:
    def __init__(self, ledger: Ledger, find_db, upstream: str):
        self.ledger = ledger
        self.find_db = find_db
        self.upstream = upstream

    def accept(self, payload: dict) -> dict:
        rows = build_records(payload)
        fresh = [row for row in rows if not self.ledger.seen(record_key(row))]
        skipped = len(rows) - len(fresh)
        if not fresh:
            return {"accepted": len(rows), "stored": 0, "skipped": skipped}
        db_path = self.find_db()
        if db_path is not None:
            insert_rows(db_path, fresh)
        else:
            for row in fresh:
                post_rows(self.upstream, [row])
                self.ledger.mark([record_key(row)])
            return {"accepted": len(rows), "stored": len(fresh), "skipped": skipped}
        self.ledger.mark([record_key(row) for row in fresh])
        return {"accepted": len(rows), "stored": len(fresh), "skipped": skipped}


def _metric_list(payload: dict) -> list:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    metrics = data.get("metrics") if isinstance(data, dict) else None
    return metrics if isinstance(metrics, list) else []


def _norm_name(name: str) -> str:
    chars = []
    for char in name.lower():
        chars.append(char if char.isascii() and char.isalnum() else "_")
    return "".join(chars).strip("_").replace("__", "_")


def _point_time(point: dict) -> datetime | None:
    for key in ("sleepEnd", "date", "time", "startDate", "start"):
        value = point.get(key)
        if isinstance(value, str) and value.strip():
            parsed = parse_apple_time(value)
            if parsed is not None:
                return parsed
    return None


def _num(point: dict, *keys: str) -> float | None:
    for key in keys:
        value = point.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return None


def _blank(when: datetime) -> dict:
    row = {field: None for field in _FIELDS}
    row["timestamp"] = stamp(when)
    return row


def _stable(value) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def _heart_rows(points: list[tuple[datetime, dict, str]]) -> list[dict]:
    rows = []
    instants = []
    averages = []
    for when, point, _units in points:
        instant = _num(point, "qty", "bpm")
        if instant is None and not isinstance(point.get("value"), str):
            instant = _num(point, "value")
        if instant is not None:
            instants.append((when, instant))
        else:
            average = _num(point, "Avg", "avg")
            if average is not None:
                averages.append((when, average))
    # shortcut: 同一批里既有逐条心率又有日均值时，只用逐条，避免一天被记两次。
    chosen = instants or averages
    for when, value in chosen:
        if not 25 <= value <= 230:
            continue
        row = _blank(when)
        row["heart_rate"] = round(value, 1)
        rows.append(row)
    return rows


def _step_rows(points: list[tuple[datetime, dict, str]]) -> list[dict]:
    # shortcut: 一天多条当成时段相加；一天只有一条当成当天总数。两边混在同一次上传里会加错。
    by_day: dict[str, list[float]] = {}
    for when, point, _units in points:
        value = _num(point, "qty", "count")
        if value is None and not isinstance(point.get("value"), str):
            value = _num(point, "value")
        if value is None:
            continue
        day = stamp(when)[:10]
        by_day.setdefault(day, []).append(value)
    rows = []
    for day, values in by_day.items():
        total = values[0] if len(values) == 1 else sum(values)
        total = int(round(total))
        if not 0 <= total <= 200000:
            continue
        row = _blank(_noon(day))
        row["steps"] = total
        rows.append(row)
    return rows


def _sleep_rows(points: list[tuple[datetime, dict, str]]) -> list[dict]:
    # shortcut: 只有睡眠阶段名、没有时长的样本会丢掉。要分段睡眠再升级解析。
    by_day: dict[str, list[tuple[datetime, dict, str]]] = {}
    for item in points:
        day = stamp(item[0])[:10]
        by_day.setdefault(day, []).append(item)
    rows = []
    for day, items in by_day.items():
        totals = []
        deeps = []
        segments = []
        for _moment, point, units in items:
            if "totalSleep" in point or "asleep" in point:
                number = _num(point, "totalSleep", "asleep")
                if number is not None:
                    totals.append(_minutes(number, units))
                deep = _num(point, "deep")
                if deep is not None:
                    deeps.append(_minutes(deep, units))
            elif _stage_name(point):
                continue
            else:
                number = _num(point, "qty", "value")
                if number is not None:
                    segments.append(_minutes(number, units))
        if totals:
            duration = max(totals)
            deep_minutes = max(deeps) if deeps else None
        elif segments:
            duration = sum(segments)
            deep_minutes = None
        else:
            continue
        if not 0 < duration <= 24 * 60:
            continue
        row = _blank(_noon(day))
        row["sleep_duration"] = round(duration, 1)
        if deep_minutes is not None and duration:
            row["deep_minutes"] = round(deep_minutes, 1)
            row["sleep_score"] = min(100, int((deep_minutes / duration) * 200))
        rows.append(row)
    return rows


def _sample_rows(points, field: str, convert, low: float, high: float) -> list[dict]:
    rows = []
    for when, point, units in points:
        value = _num(point, "qty", "Avg", "avg", "percentage", "value")
        if value is None or isinstance(point.get("value"), str):
            continue
        value = convert(value, units)
        if not low <= value <= high:
            continue
        row = _blank(when)
        row[field] = round(value, 1)
        rows.append(row)
    return rows


def _last_per_day(points, field: str, convert, low: float, high: float) -> list[dict]:
    latest: dict[str, tuple[datetime, float]] = {}
    for when, point, units in points:
        value = _num(point, "qty", "Avg", "avg", "value", "percentage")
        if value is None or isinstance(point.get("value"), str):
            continue
        value = convert(value, units)
        if not low <= value <= high:
            continue
        day = stamp(when)[:10]
        current = latest.get(day)
        if current is None or when >= current[0]:
            latest[day] = (when, value)
    rows = []
    for when, value in latest.values():
        row = _blank(when)
        row[field] = round(value, 2 if field in {"weight", "body_fat", "bmi", "muscle_mass"} else 1)
        rows.append(row)
    return rows


def _percent(value: float, units: str) -> float:
    if 0 < value <= 1.5:
        return value * 100
    return value


def _mass_kg(value: float, units: str) -> float:
    text = units.lower()
    if "lb" in text or "pound" in text:
        return value * 0.45359237
    if text.strip() in {"g", "gram", "grams"}:
        return value / 1000
    return value


def _minutes(value: float, units: str) -> float:
    if units.lower().startswith("min"):
        return value
    return value * 60


def _stage_name(point: dict) -> bool:
    for key in ("value", "sleepStage", "stage"):
        if isinstance(point.get(key), str):
            return True
    return False


def _noon(day: str) -> datetime:
    year, month, date = (int(part) for part in day.split("-"))
    return datetime(year, month, date, 12, 0, tzinfo=TZ)


def _delete_same_day(cursor, row: dict) -> None:
    day = row["timestamp"][:10]
    for field in ("steps", "sleep_duration", "weight", "body_fat", "bmi", "muscle_mass"):
        if row.get(field) is None:
            continue
        cursor.execute(
            f"DELETE FROM raw_data WHERE source = 'apple_health' "
            f"AND substr(timestamp, 1, 10) = ? AND {field} IS NOT NULL",
            (day,),
        )
    if row.get("heart_rate") is None:
        return
    if row["timestamp"].endswith("T12:00:00"):
        cursor.execute(
            "DELETE FROM raw_data WHERE source = 'apple_health' "
            "AND substr(timestamp, 1, 10) = ? AND heart_rate IS NOT NULL",
            (day,),
        )
    else:
        cursor.execute(
            "DELETE FROM raw_data WHERE source = 'apple_health' "
            "AND timestamp = ? AND heart_rate IS NOT NULL",
            (f"{day}T12:00:00",),
        )


def _insert_values(row: dict) -> tuple:
    mapped = {
        "timestamp": row["timestamp"],
        "source": "apple_health",
        "heart_rate": row.get("heart_rate"),
        "steps": row.get("steps"),
        "sleep_duration": row.get("sleep_duration"),
        "sleep_score": row.get("sleep_score"),
        "spo2": row.get("spo2"),
        "weight": row.get("weight"),
        "body_fat": row.get("body_fat"),
        "bmi": row.get("bmi"),
        "muscle_mass": row.get("muscle_mass"),
    }
    return tuple(mapped.get(column) for column in _INSERT_COLUMNS)
