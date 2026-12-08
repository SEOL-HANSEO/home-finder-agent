"""Offline import or an explicit one-way export from the app's public API."""
import argparse
import csv
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from parking_provider import API_URL, MAX_PAGES, PAGE_SIZE

from .catalog import DataError, ROOT, SNAPSHOT, clean, public_record

EXCERPT = Path(__file__).with_name("portal_excerpt.csv")
CSV_COLUMNS = {
    "주차장관리번호": "prkplceNo",
    "주차장명": "prkplceNm",
    "소재지도로명주소": "rdnmadr",
    "소재지지번주소": "lnmadr",
    "운영요일": "operDay",
    "평일운영시작시각": "weekdayOperOpenHhmm",
    "평일운영종료시각": "weekdayOperColseHhmm",
    "토요일운영시작시각": "satOperOperOpenHhmm",
    "토요일운영종료시각": "satOperCloseHhmm",
    "공휴일운영시작시각": "holidayOperOpenHhmm",
    "공휴일운영종료시각": "holidayCloseOpenHhmm",
    "요금정보": "parkingchrgeInfo",
    "주차기본요금": "basicCharge",
    "추가단위요금": "addUnitCharge",
    "1일주차권요금": "dayCmmtkt",
    "월정기권요금": "monthCmmtkt",
    "특기사항": "spcmnt",
    "관리기관명": "institutionNm",
    "위도": "latitude",
    "경도": "longitude",
    "데이터기준일자": "referenceDate",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_key():
    value = os.environ.get("PARKING_API_KEY", "").strip()
    config = ROOT / ".env"
    if not value and config.is_file():
        for line in config.read_text(encoding="utf-8").splitlines():
            if line.startswith("PARKING_API_KEY="):
                value = line.partition("=")[2].strip()
                break
    if not value:
        raise DataError("공공데이터 API 인증키가 설정되지 않았습니다.")
    return unquote(value)


def csv_rows(path, encoding):
    with path.open(encoding=encoding, newline="") as file:
        reader = csv.DictReader(file)
        if not {"주차장관리번호", "주차장명", "요금정보"}.issubset(reader.fieldnames or []):
            raise DataError("전국주차장정보표준데이터 CSV 열을 확인해 주세요.")
        for row in reader:
            yield {target: row.get(source) for source, target in CSV_COLUMNS.items()}


def api_rows():
    key = api_key()
    opener = build_opener(NoRedirect)
    initial_total = None
    received = 0
    for page in range(1, MAX_PAGES + 1):
        params = urlencode({"serviceKey": key, "type": "json", "pageNo": page, "numOfRows": PAGE_SIZE})
        try:
            request = Request(f"{API_URL}?{params}", headers={"Accept": "application/json"})
            with opener.open(request, timeout=15) as response:
                payload = json.load(response)
            result = payload.get("response", payload)
            if str(result.get("header", {}).get("resultCode")) not in ("0", "00"):
                raise DataError("공공데이터 API가 요청을 거절했습니다. 활용 신청과 인증키를 확인해 주세요.")
            body = result["body"]
            total = int(body["totalCount"])
            rows = body.get("items") or []
            if isinstance(rows, dict):
                rows = rows.get("item") or []
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise DataError("공공데이터의 주차장 목록 형식을 확인할 수 없습니다.")
        except OSError as exc:
            if isinstance(getattr(exc, "reason", exc), socket.gaierror):
                raise DataError("공공데이터 API 호스트를 확인할 수 없습니다(DNS).") from None
            raise DataError("공공데이터 API에 연결할 수 없습니다.") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise DataError("공공데이터 API의 응답 형식을 확인할 수 없습니다.") from None
        if initial_total is None:
            initial_total = total
        if total != initial_total or not rows or received + len(rows) > total:
            raise DataError("공공데이터의 전체 건수나 페이지가 일치하지 않습니다. 기존 파일은 유지합니다.")
        yield from rows
        received += len(rows)
        if received == total:
            return
    raise DataError("페이지 한도 안에 전체 데이터를 받지 못했습니다. 기존 파일은 유지합니다.")


def save_snapshot(rows, scope, destination=SNAPSHOT):
    records = []
    identifiers = set()
    for row in rows:
        identifier = clean(row.get("prkplceNo"))
        if identifier in identifiers or (identifier is None and scope == "nationwide_api"):
            raise DataError("누락되거나 중복된 주차장 관리번호가 있습니다. 기존 파일은 유지합니다.")
        if identifier:
            identifiers.add(identifier)
        records.append(public_record(row))
    if not records:
        raise DataError("내보낼 데이터가 없습니다. 기존 파일은 유지합니다.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
            temp_path = Path(file.name)
            json.dump({"version": 1, "scope": scope, "records": records}, file, ensure_ascii=False)
        temp_path.replace(destination)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
    return len(records)


def main():
    parser = argparse.ArgumentParser(description="공개 주차장 필드만 개발용 JSON으로 내보냅니다.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--api", action="store_true", help="기존 앱 공공 API의 전국 자료")
    mode.add_argument("--csv", type=Path, help="공공데이터포털에서 내려받은 CSV")
    mode.add_argument("--portal-excerpt", action="store_true", help="동봉한 실제 공개 행 일부")
    parser.add_argument("--encoding", default="utf-8-sig", choices=("utf-8-sig", "cp949"))
    args = parser.parse_args()
    try:
        if args.api:
            count = save_snapshot(api_rows(), "nationwide_api")
        elif args.csv:
            count = save_snapshot(csv_rows(args.csv, args.encoding), "portal_csv")
        else:
            count = save_snapshot(csv_rows(EXCERPT, "utf-8-sig"), "portal_excerpt")
    except DataError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, csv.Error):
        parser.exit(1, "공개 데이터 파일을 읽거나 저장할 수 없습니다.\n")
    print(f"{count}건 내보내기 완료", file=sys.stderr)


if __name__ == "__main__":
    main()
