# 무료주차장 개발 도구

Flask 앱은 `parking_provider.py`에서 공공데이터포털 API에 요청해 `parkingchrgeInfo`가 `무료`인 결과를 남긴다. 도로명 주소와 지번 주소를 검색하며, 위도·경도를 검사하고 지도에 표시한다. 기존 행에는 데이터 기준일과 평일 운영 시작·종료 시각이 전달된다. 앱은 주차장 원본을 로컬에 보관하지 않는다. SQLite에는 앱 세션과 관련 로컬 상태가 저장되고, Supabase는 사용자 설정·즐겨찾기 등에 쓰인다.

MCP는 같은 공개 데이터의 JSON 사본만 읽는다. Python MCP SDK 2.3.0은 별도 환경에 설치한다. 서버에는 키를 전달할 필요가 없다. 호출 로그는 UTC 시각, 도구 이름, 성공 여부만 stderr에 남긴다.

## 실행

프로젝트 루트에서 실행한다. 지정된 가상환경은 프로젝트 Codex 설정과 일치한다.

```sh
python3 -m venv ../.free-parking-mcp-venv
../.free-parking-mcp-venv/bin/python -m pip install -r tools/free_parking_mcp/requirements.txt
```

다음 중 하나를 실행해 `instance/free-parking-mcp/parking.json`을 만든다. 성공한 내보내기가 현재 사본을 교체한다.

```sh
# 앱과 동일한 API에서 전체 공개 행 조회. 기존 PARKING_API_KEY 설정 사용.
python3 -B -m tools.free_parking_mcp.export --api

# 공공데이터포털에서 내려받은 표준데이터 CSV 사용. 필요하면 --encoding cp949 추가.
python3 -B -m tools.free_parking_mcp.export --csv '/path/to/parking.csv'

# 인터넷 없이 확인할 수 있는 실제 공개 행 4건. 전국 통계가 아님.
python3 -B -m tools.free_parking_mcp.export --portal-excerpt
```

`--api`는 기존 앱과 달리 무료 여부 필터 없이 전체 페이지를 요청한다. 전체 건수 또는 관리번호를 검증할 수 없으면 이전 사본을 유지한다. CSV와 공개 행 발췌의 `nationwide_total`은 확인되지 않은 값(`null`)이다. 서버 도구로 JSON 생성이나 수정은 할 수 없다.

```sh
../.free-parking-mcp-venv/bin/python -B -m tools.free_parking_mcp.verify
codex mcp list
codex
```

검증 명령은 MCP 클라이언트에서 새 서버를 시작한 뒤 초기화, 도구 목록, 요약과 검색, 빈 검색, 잘못된 limit, 파일 부재와 stderr 형식을 점검한다. 프로젝트 루트에서 새 Codex 세션을 열면 프로젝트 설정이 로드된다. `/mcp`로 연결을 확인하고 `$free-parking`으로 Skill을 지정할 수 있다. 프로젝트나 가상환경 경로가 바뀌면 로컬 프로젝트 설정(`.codex/config.toml`)의 `command`와 `cwd`를 해당 경로로 맞춘다.

## 과제 검증과 호출 증거

공개 행 4건을 내보낸 상태에서 아래 명령을 실행한다. 빈 폴더의 검증 클라이언트는 앱 코드를 불러오지 않고, stdio를 통해 서버를 시작해 도구 2개를 찾고 실제 호출한다. 공개 행에 있는 배방읍 주차장과 없는 항목을 각각 `limit=1`로 확인한다. 두 도구의 응답과 일치하는 서버 로그가 확인되면 그 빈 폴더에 `mcp_calls.log`를 생성한다. 로그에는 시간, 도구 이름, 성공 여부만 기록된다.

```sh
parking_project="$(pwd)"
parking_python="$(cd .. && pwd)/.free-parking-mcp-venv/bin/python"
"$parking_python" -m pip install -r "$parking_project/tools/free_parking_mcp/requirements.txt"
parking_evidence_dir=$(mktemp -d)
cd "$parking_evidence_dir"
"$parking_python" -IB "$parking_project/tools/free_parking_mcp/verify_course.py"
```

Codex에서 같은 질문을 시연하려면 빈 폴더에서 다음처럼 이 세션에만 MCP 설정을 줘서 실행한다. `/mcp`에서 `free_parking`을 확인하고, [분석 메모](../../memo.md)에 있는 질문 두 개를 MCP로 검색하도록 요청한다. 제출할 때는 CLI의 도구 호출과 위 검증 명령의 로그를 각 실행에서 나온 증거로 구분한다.

```sh
codex -c "mcp_servers.free_parking.command=\"$parking_python\"" \
  -c 'mcp_servers.free_parking.args=["-B","-m","tools.free_parking_mcp.server"]' \
  -c "mcp_servers.free_parking.cwd=\"$parking_project\""
```

## 도구와 데이터 범위

- `get_parking_data_summary()`는 파일 내 전체 건수, 4가지 무료 분류와 유료 건수, 기관별 건수, 기준일 범위와 데이터 품질을 반환한다. 확인된 전국 API 수집에만 전국 건수를 표시한다.
- `search_parking_lots(query, limit)`는 주차장명과 두 주소를 검색한다. `limit`은 1~50이며, 값이 없는 공개 필드는 `null` 등으로 표시한다.
- 상시 무료는 원본 요금이 무료이고 확인된 예외나 요금 충돌이 없는 경우다. 실제 이용은 운영시간에 따른다. 원문에 명확한 무료 요일·시간이나 최초 무료 시간이 명시된 경우에만 조건을 추출한다. 유료 징수시간의 여집합을 무료로 추정하지 않는다. 전화번호, 자유 형식 특기사항 원문, 사용자 데이터는 내보내지 않는다.

공개 행 발췌에는 공공데이터포털의 [전국 표준데이터](https://www.data.go.kr/data/15012896/standard.do)에 공개된 죽바위 2-3, 죽전2구마을 주차장, 찬우물1과 [아산 지역 조회](https://www.data.go.kr/data/15012896/standard.do?colCondition=RDNMADR&searchKeyword1=%EC%B6%A9%EC%B2%AD%EB%82%A8%EB%8F%84+%EC%95%84%EC%82%B0%EC%8B%9C)의 배방읍 행정복지센터 부설주차장이 들어 있다. 기준일 범위는 2026-10-19~2026-11-04이다.

## 화면 반영

「무료로 등록」과 평일 운영시간(`평일 {시작}–{종료}`) 구분 표기는 실제 앱 템플릿(`templates/parking_demo.html`)에 반영되어 있으며, 로컬에서 Flask 앱(`python -B app.py`)을 실행하거나 `unittest`로 확인할 수 있다. *(초기 설계 시 사용한 `preview/`는 로컬 검토 전용으로 Git 저장소에는 포함하지 않았다.)*
