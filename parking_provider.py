"""공공데이터포털 전국주차장정보표준데이터 조회."""
import json
from contextvars import ContextVar
import math
import os
from pathlib import Path
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen

API_URL = "https://api.data.go.kr/openapi/tn_pubr_prkplce_info_api"
PAGE_SIZE = 1000
MAX_PAGES = 100
DEFAULT_CACHE_TTL = 1800
STALE_GRACE_SECONDS = 21600
provider_calls = ContextVar("provider_calls", default=0)

_cache_lock = threading.Lock()
_free_cache = None
_free_cache_expires = 0.0
_free_cache_stale_until = 0.0
_free_cache_refreshing = False
_cache_generation = 0


class ParkingProviderError(Exception):
    pass


def clear_cache():
    global _free_cache, _free_cache_expires, _free_cache_stale_until, _free_cache_refreshing, _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _free_cache = None
        _free_cache_expires = 0.0
        _free_cache_stale_until = 0.0
        _free_cache_refreshing = False


def _cache_ttl():
    raw = os.environ.get("PARKING_CACHE_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_CACHE_TTL
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL


def parking_rows(*, fee=None):
    key = os.environ.get("PARKING_API_KEY", "").strip()
    config_path = Path(__file__).with_name(".env")
    if not key and config_path.exists():
        for line in config_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("PARKING_API_KEY="):
                key = line.partition("=")[2].strip()
                break
    if not key:
        raise ParkingProviderError("공공데이터 API 인증키가 설정되지 않았습니다.")
    page = 1
    received = 0
    while page <= MAX_PAGES:
        params = {
            "serviceKey": unquote(key), "type": "json",
            "pageNo": page, "numOfRows": PAGE_SIZE,
        }
        if fee is not None:
            params["parkingchrgeInfo"] = fee
        try:
            req = Request(f"{API_URL}?{urlencode(params)}", headers={"Accept": "application/json"})
            provider_calls.set(provider_calls.get() + 1)
            with urlopen(req, timeout=20) as response:
                payload = json.load(response)
            root = payload.get("response", payload)
            header = root.get("header", {})
            code = str(header.get("resultCode", "00"))
            if code not in ("00", "0"):
                raise ParkingProviderError("공공데이터 API가 요청을 처리하지 못했습니다. 인증키와 활용신청 상태를 확인해 주세요.")
            body = root["body"]
            items = body.get("items", [])
            if isinstance(items, dict):
                items = items.get("item", [])
            if isinstance(items, dict):
                items = [items]
            if items is None:
                items = []
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ValueError("Unexpected item list")
            if fee is None and "totalCount" not in body:
                raise ValueError("Missing total count for fee snapshot")
            total = int(body.get("totalCount", len(items)))
        except ParkingProviderError:
            raise
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ParkingProviderError("공공데이터를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.") from None

        received += len(items)
        if total < 0 or (len(items) < PAGE_SIZE and received < total):
            raise ParkingProviderError("공공데이터의 일부를 불러오지 못했습니다. 다시 시도해 주세요.")
        yield from items
        if received >= total:
            return
        page += 1
    raise ParkingProviderError("검색 가능한 데이터 양을 초과했습니다. 잠시 후 다시 시도해 주세요.")


def _normalize_free_item(item):
    if str(item.get("parkingchrgeInfo", "")).strip() != "무료":
        return None
    kind = str(item.get("prkplceType", "")).strip()
    address = str(item.get("rdnmadr") or item.get("lnmadr") or "").strip()
    searchable = "".join(
        " ".join(str(item.get(field) or "") for field in ("rdnmadr", "lnmadr", "prkplceNm")).split()
    ).casefold()
    try:
        lat, lon = float(item.get("latitude")), float(item.get("longitude"))
        if not (math.isfinite(lat) and math.isfinite(lon) and 33 <= lat <= 39 and 124 <= lon <= 132):
            lat = lon = None
    except (TypeError, ValueError):
        lat = lon = None
    place = {
        "name": str(item.get("prkplceNm") or "이름 없는 주차장"),
        "area": address or "주소 정보 없음",
        "place_type": "off_street" if kind == "노외" else "on_street" if kind == "노상" else "other",
        "lat": lat, "lon": lon,
        "reference_date": str(item.get("referenceDate") or ""),
        "provider": str(item.get("instt_nm") or ""),
        "spaces": str(item.get("prkcmprt") or ""),
        "weekday_start": str(item.get("weekdayOperOpenHhmm") or ""),
        "weekday_end": str(item.get("weekdayOperColseHhmm") or ""),
    }
    return kind, searchable, place


def _refresh_free_cache_background(ttl, generation):
    global _free_cache, _free_cache_expires, _free_cache_stale_until, _free_cache_refreshing
    try:
        entries = tuple(
            entry for item in parking_rows(fee="무료")
            if (entry := _normalize_free_item(item)) is not None
        )
        now = time.monotonic()
        with _cache_lock:
            if _cache_generation == generation:
                _free_cache = entries
                _free_cache_expires = now + ttl
                _free_cache_stale_until = now + ttl + STALE_GRACE_SECONDS
    except Exception:
        pass
    finally:
        with _cache_lock:
            if _cache_generation == generation:
                _free_cache_refreshing = False


def _free_parking_entries():
    global _free_cache, _free_cache_expires, _free_cache_stale_until, _free_cache_refreshing, _cache_generation
    ttl = _cache_ttl()
    if ttl <= 0:
        return tuple(
            entry for item in parking_rows(fee="무료")
            if (entry := _normalize_free_item(item)) is not None
        )
    now = time.monotonic()
    with _cache_lock:
        if _free_cache is not None and now < _free_cache_expires:
            return _free_cache
        if _free_cache is not None and now < _free_cache_stale_until:
            if not _free_cache_refreshing:
                _free_cache_refreshing = True
                gen = _cache_generation
                threading.Thread(
                    target=_refresh_free_cache_background,
                    args=(ttl, gen),
                    daemon=True,
                ).start()
            return _free_cache
        entries = tuple(
            entry for item in parking_rows(fee="무료")
            if (entry := _normalize_free_item(item)) is not None
        )
        now_done = time.monotonic()
        _cache_generation += 1
        _free_cache = entries
        _free_cache_expires = now_done + ttl
        _free_cache_stale_until = now_done + ttl + STALE_GRACE_SECONDS
        _free_cache_refreshing = False
        return entries


def search_parking(location, place_type, limit=None):
    query = "".join(location.split()).casefold()
    target_kind = None if place_type == "all" else {"off_street": "노외", "on_street": "노상"}[place_type]
    matches = []
    for kind, searchable, place in _free_parking_entries():
        if target_kind is not None and kind != target_kind:
            continue
        if query and query not in searchable:
            continue
        matches.append(dict(place))
        if limit is not None and len(matches) >= limit:
            return matches[:limit]
    return matches
