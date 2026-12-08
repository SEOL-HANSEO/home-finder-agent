"""Compare saved free parking lots with the latest public fee data."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from math import isfinite
from threading import Lock
from time import monotonic
from unicodedata import normalize

from parking_provider import ParkingProviderError, parking_rows

CHECK_INTERVAL = 6 * 60 * 60
RETRY_INTERVAL = 5 * 60
COORDINATE_TOLERANCE = 0.00001
DRIFT_COORDINATE_TOLERANCE = 0.001

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parking-fees")
_lock = Lock()
_refresh = None
_snapshot = None
_expires = 0


def text_key(value):
    return "".join(normalize("NFKC", str(value or "")).split()).casefold()


def coordinates(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (ValueError, TypeError):
        return None
    if not (isfinite(lat) and isfinite(lon) and 33 <= lat <= 39 and 124 <= lon <= 132):
        return None
    return lat, lon


def build_fee_index():
    index = defaultdict(list)
    # An unfiltered snapshot can also reveal a conflicting or unknown fee record.
    for row in parking_rows():
        name = text_key(row.get("prkplceNm"))
        point = coordinates(row.get("latitude"), row.get("longitude"))
        if not name or point is None:
            continue
        try:
            reference_date = date.fromisoformat(str(row.get("referenceDate") or "").strip()).isoformat()
        except ValueError:
            reference_date = ""
        entry = (point, str(row.get("parkingchrgeInfo") or "").strip(), reference_date)
        addresses = {text_key(row.get("rdnmadr")), text_key(row.get("lnmadr"))}
        for address in addresses - {""}:
            index[name, address].append(entry)
    return index


def fee_snapshot():
    """Coalesce refreshes across users. Never report from an incomplete scan."""
    global _refresh, _snapshot, _expires
    with _lock:
        now = monotonic()
        if _refresh is not None and _refresh.done():
            try:
                _snapshot = _refresh.result()
            except ParkingProviderError:
                _snapshot = None
            _expires = now + (CHECK_INTERVAL if _snapshot is not None else RETRY_INTERVAL)
            _refresh = None
        if now < _expires:
            return ("ready", _snapshot) if _snapshot is not None else ("unavailable", None)
        if _refresh is None:
            _refresh = _executor.submit(build_fee_index)
        return "checking", None


def favorite_fee_status(favorite, index):
    saved_point = coordinates(favorite.get("lat"), favorite.get("lon"))
    candidates = index.get((text_key(favorite.get("name")), text_key(favorite.get("area"))), ())
    matches = [
        (fee, date) for point, fee, date in candidates
        if saved_point and all(abs(saved - current) <= COORDINATE_TOLERANCE
                               for saved, current in zip(saved_point, point))
    ]
    if not matches and saved_point:
        # Allow minor upstream coordinate corrections (~110m) only when the (name, address) match is unambiguous.
        drifted = [
            (fee, date) for point, fee, date in candidates
            if all(abs(saved - current) <= DRIFT_COORDINATE_TOLERANCE
                   for saved, current in zip(saved_point, point))
        ]
        if len(drifted) == 1:
            matches = drifted
    fees = {fee for fee, _ in matches}
    if fees == {"유료"}:
        return "paid", max(date for _, date in matches)
    if fees == {"무료"}:
        return "free", ""
    return "unknown", ""


def matching_fee_alerts(favorites, index):
    alerts = []
    unknown = 0
    for favorite in favorites:
        state, reference_date = favorite_fee_status(favorite, index)
        if state == "paid":
            alerts.append({"place_key": favorite["place_key"], "reference_date": reference_date})
        elif state == "unknown":
            unknown += 1
    return alerts, unknown
