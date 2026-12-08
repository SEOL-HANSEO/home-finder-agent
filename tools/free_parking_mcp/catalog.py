"""Public parking snapshot and read-only queries shared by the exporter and MCP."""
from collections import Counter
from datetime import date
import json
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "instance" / "free-parking-mcp" / "parking.json"
DATASET = "전국주차장정보표준데이터"
SOURCE = "https://www.data.go.kr/data/15012896/standard.do"
SCOPES = ("nationwide_api", "portal_excerpt", "portal_csv")
CATEGORIES = ("상시 무료", "조건부 무료", "특정 시간 무료", "확인 필요", "유료")
MAX_LIMIT = 50
MAX_QUERY = 120
RESULT_FIELDS = (
    "name", "addresses", "coordinates", "fee_type", "free_classification", "free_conditions",
    "charged_hours", "operating_days", "operating_hours", "source", "reference_date",
)
HOUR_FIELDS = {
    "평일": ("weekdayOperOpenHhmm", "weekdayOperColseHhmm"),
    "토요일": ("satOperOperOpenHhmm", "satOperCloseHhmm"),
    "공휴일": ("holidayOperOpenHhmm", "holidayCloseOpenHhmm"),
}
CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00"
DAYS = r"평일|토요일|일요일|주말|공휴일|야간"
TIMED_FREE = re.compile(rf"(?P<day>{DAYS})(?:\s+(?P<start>{CLOCK})\s*[~～–-]\s*(?P<end>{CLOCK}))?\s*(?:주차\s*)?무료")
MINUTES_FREE = re.compile(r"(?:최초|입차\s*후)\s*(?P<amount>[0-9]{1,3})\s*분\s*(?:간\s*)?(?:주차\s*)?무료")
CHARGE_HOURS = re.compile(rf"요금\s*징수\s*(?P<day>{DAYS})\s*(?P<start>{CLOCK})\s*[~～–-]\s*(?P<end>{CLOCK})")
CLAUSE_BREAK = r"[\n;,/]+"


class DataError(Exception):
    """A safe explanation intended for the tool user."""


def clean(value):
    if isinstance(value, str) and value.strip() not in ("", "-", "NULL", "null"):
        return value.strip()
    return None


def iso_date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def parse_coordinate(value, low, high):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def charges_apply(value):
    return bool(re.fullmatch(r"[0-9]+", str(value or "")) and int(value) > 0)


def fee_details(raw, fee):
    """Keep only specific, structured facts from the provider's free-form notes."""
    note = clean(raw.get("spcmnt"))
    conditions = []
    charge_windows = []
    clauses = [part.strip() for part in re.split(CLAUSE_BREAK, note or "") if part.strip()]
    for clause in clauses + ([fee] if fee else []):
        timed = TIMED_FREE.fullmatch(clause)
        minutes = MINUTES_FREE.fullmatch(clause)
        charge_hours = CHARGE_HOURS.fullmatch(clause)
        if timed:
            conditions.append({"type": "period", **timed.groupdict()})
        if minutes and int(minutes["amount"]) > 0:
            conditions.append({"type": "initial_minutes", "minutes": int(minutes["amount"])})
        if charge_hours:
            charge_windows.append(charge_hours.groupdict())

    paid_rates = any(charges_apply(raw.get(field)) for field in (
        "basicCharge", "addUnitCharge", "dayCmmtkt", "monthCmmtkt"
    ))
    if not fee:
        category = "확인 필요"
    elif any(condition["type"] == "period" for condition in conditions):
        category = "특정 시간 무료"
    elif conditions:
        category = "조건부 무료"
    elif fee in ("무료", "상시 무료") and not note and not paid_rates:
        category = "상시 무료"
    elif fee == "유료" and not note:
        category = "유료"
    else:
        category = "확인 필요"
    return category, conditions, charge_windows


def public_record(raw):
    fee = clean(raw.get("parkingchrgeInfo"))
    category, conditions, charge_windows = fee_details(raw, fee)
    latitude = parse_coordinate(raw.get("latitude"), 33, 39)
    longitude = parse_coordinate(raw.get("longitude"), 124, 132)
    hours = {}
    for day, fields in HOUR_FIELDS.items():
        values = [clean(raw.get(field)) for field in fields]
        start, end = (value if value and re.fullmatch(CLOCK, value) else None for value in values)
        if start or end:
            hours[day] = {"start": start, "end": end}

    return {
        "name": clean(raw.get("prkplceNm")),
        "addresses": list(dict.fromkeys(filter(None, (
            clean(raw.get("rdnmadr")), clean(raw.get("lnmadr"))
        )))),
        "coordinates": {"latitude": latitude, "longitude": longitude}
            if latitude is not None and longitude is not None else None,
        "fee_type": fee if fee in ("무료", "유료", "혼합", "상시 무료", "조건부 무료", "특정 시간 무료") else None,
        "fee_missing": fee is None,
        "free_classification": category,
        "free_conditions": conditions or None,
        "charged_hours": charge_windows or None,
        "operating_days": clean(raw.get("operDay")),
        "operating_hours": hours or None,
        "source": clean(raw.get("institutionNm")) or clean(raw.get("instt_nm")),
        "reference_date": iso_date(clean(raw.get("referenceDate"))),
    }


def load_snapshot():
    try:
        with SNAPSHOT.open(encoding="utf-8") as file:
            snapshot = json.load(file)
    except FileNotFoundError:
        raise DataError("주차장 데이터 파일이 없습니다. 개발 도구의 export 명령으로 생성해 주세요.") from None
    except (OSError, ValueError):
        raise DataError("주차장 데이터 파일을 읽을 수 없습니다. 다시 내보내 주세요.") from None
    if (not isinstance(snapshot, dict) or snapshot.get("version") != 1
            or snapshot.get("scope") not in SCOPES or not isinstance(snapshot.get("records"), list)):
        raise DataError("주차장 데이터 파일 형식이 올바르지 않습니다. 다시 내보내 주세요.")
    return snapshot


def incomplete_hours(record):
    hours = record["operating_hours"] or {}
    days = record["operating_days"]
    if not days:
        return True
    expected = [day for day in HOUR_FIELDS if day in days]
    return not expected or any(not hours.get(day, {}).get("start") or not hours.get(day, {}).get("end")
                               for day in expected)


def summary(snapshot):
    records = snapshot["records"]
    dates = [record["reference_date"] for record in records if record["reference_date"]]
    counts = Counter(record["free_classification"] for record in records)
    return {
        "dataset": DATASET,
        "dataset_url": SOURCE,
        "scope": snapshot["scope"],
        "total_lots": len(records),
        "nationwide_total": len(records) if snapshot["scope"] == "nationwide_api" else None,
        "counts_by_fee_classification": {category: counts[category] for category in CATEGORIES},
        "sources": dict(sorted(Counter(record["source"] for record in records if record["source"]).items())),
        "reference_dates": {"oldest": min(dates, default=None), "newest": max(dates, default=None)},
        "quality": {
            "missing_coordinates": sum(record["coordinates"] is None for record in records),
            "missing_fee": sum(record["fee_missing"] for record in records),
            "unrecognized_fee": sum(not record["fee_missing"] and record["fee_type"] is None for record in records),
            "incomplete_operating_hours": sum(incomplete_hours(record) for record in records),
            "missing_address": sum(not record["addresses"] for record in records),
            "missing_source": sum(record["source"] is None for record in records),
            "missing_reference_date": len(records) - len(dates),
        },
    }


def searchable(value):
    return "".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def validate_search(query, limit):
    if not isinstance(query, str) or len(query) > MAX_QUERY or not searchable(query):
        raise DataError(f"query는 비어 있지 않은 {MAX_QUERY}자 이하의 문자열이어야 합니다.")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise DataError(f"limit은 1~{MAX_LIMIT} 사이의 정수여야 합니다.")


def search(snapshot, query, limit):
    term = searchable(query)
    results = []
    for record in snapshot["records"]:
        if any(term in searchable(value) for value in (record["name"], *record["addresses"])):
            results.append({field: record[field] for field in RESULT_FIELDS})
            if len(results) == limit:
                break
    return {"dataset_url": SOURCE, "scope": snapshot["scope"], "count": len(results), "results": results}
