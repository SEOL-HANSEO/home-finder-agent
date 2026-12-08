"""Record MCP evidence from an empty directory without importing the app."""
import asyncio
from pathlib import Path
import re
import sys
from tempfile import TemporaryFile

ROOT = Path(__file__).resolve().parents[2]
SUMMARY = "get_parking_data_summary"
SEARCH = "search_parking_lots"
LOG_LINE = re.compile(r"\S+ (?:get_parking_data_summary|search_parking_lots) (?:true|false)")
FOUND = {"query": "배방읍 행정복지센터 부설주차장", "limit": 1}
MISSING = {"query": "과천시 지하 99층 궤도정거장 주차장", "limit": 1}


async def verify():
    directory = Path.cwd()
    if any(directory.iterdir()):
        raise SystemExit("비어 있는 폴더에서 실행해 주세요. 기존 파일은 변경하지 않습니다.")
    try:
        from mcp import Client, StdioServerParameters, stdio_client
    except ModuleNotFoundError:
        raise SystemExit("Python MCP SDK가 설치되어 있지 않습니다. requirements.txt를 먼저 설치해 주세요.") from None

    server = StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "tools.free_parking_mcp.server"], cwd=str(ROOT)
    )
    with TemporaryFile(mode="w+", encoding="utf-8") as stderr:
        async with asyncio.timeout(30), Client(stdio_client(server, errlog=stderr)) as client:
            assert client.server_info.name == "free-parking"
            print(f"initialize: {client.protocol_version}", flush=True)
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {SUMMARY, SEARCH}
            assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)
            print(f"tools/list: {SUMMARY}, {SEARCH}", flush=True)

            summary = await client.call_tool(SUMMARY, {})
            assert not summary.is_error and summary.structured_content["total_lots"] > 0
            print(f"tools/call {SUMMARY}: {summary.structured_content['scope']}, "
                  f"{summary.structured_content['total_lots']}건", flush=True)

            present = await client.call_tool(SEARCH, FOUND)
            assert not present.is_error and present.structured_content["count"] == 1
            match = present.structured_content["results"][0]
            assert match["name"] == FOUND["query"]
            print(f"tools/call {SEARCH}(limit=1) · 공개 데이터에 있는 항목: "
                  f"{match['name']}, {match['reference_date']}", flush=True)

            absent = await client.call_tool(SEARCH, MISSING)
            assert not absent.is_error and absent.structured_content["results"] == []
            print(f"tools/call {SEARCH}(limit=1) · 없는 항목: 현재 데이터에 기록 없음", flush=True)

        stderr.seek(0)
        lines = stderr.read().splitlines()
    assert len(lines) == 3 and all(LOG_LINE.fullmatch(line) for line in lines)
    assert [line.split()[1:] for line in lines] == [[SUMMARY, "true"], [SEARCH, "true"], [SEARCH, "true"]]
    with (directory / "mcp_calls.log").open("x", encoding="utf-8") as evidence:
        evidence.write("\n".join(lines) + "\n")
    print("호출 증거 저장: mcp_calls.log")


if __name__ == "__main__":
    asyncio.run(verify())
