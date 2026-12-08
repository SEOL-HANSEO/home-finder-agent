"""Verify the two MCP tools on a subprocess, using documented public records."""
import asyncio
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory

from mcp import Client, StdioServerParameters, stdio_client

from .catalog import ROOT, SNAPSHOT
from .export import EXCERPT, csv_rows, save_snapshot
from .server import SEARCH, SUMMARY

LOG = re.compile(r"^\S+ (?:get_parking_data_summary|search_parking_lots) (?:true|false)$")


async def verify_at(project, has_data, log_path):
    server = StdioServerParameters(
        command=sys.executable, args=["-B", "-m", "tools.free_parking_mcp.server"], cwd=str(project)
    )
    with log_path.open("w", encoding="utf-8") as stderr:
        async with Client(stdio_client(server, errlog=stderr)) as client:
            assert client.server_info.name == "free-parking"
            print(f"initialize: {client.protocol_version}")
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {SUMMARY, SEARCH}
            assert all(tool.annotations.read_only_hint for tool in tools)
            print("tools/list: 2 read-only tools")
            outcome = await client.call_tool(SUMMARY, {})
            if not has_data:
                assert outcome.is_error and "데이터 파일이 없습니다" in outcome.content[0].text
                missing = await client.call_tool(SEARCH, {"query": "과천", "limit": 1})
                assert missing.is_error and "데이터 파일이 없습니다" in missing.content[0].text
                print("tools/call: missing data reported by both tools")
                return
            data = outcome.structured_content
            assert not outcome.is_error and data["total_lots"] == 4 and data["nationwide_total"] is None
            assert data["counts_by_fee_classification"] == {
                "상시 무료": 2, "조건부 무료": 0, "특정 시간 무료": 0, "확인 필요": 1, "유료": 1
            }
            print("tools/call summary: 4 public records (partial)")
            outcome = await client.call_tool(SEARCH, {"query": "배방읍", "limit": 1})
            data = outcome.structured_content
            assert not outcome.is_error and data["count"] == 1
            record = data["results"][0]
            assert record["free_classification"] == "확인 필요"
            assert record["charged_hours"][0]["start"] == "08:00"
            print("tools/call search: 1 real match")
            outcome = await client.call_tool(SEARCH, {"query": "확인존재하지않는주차장", "limit": 1})
            assert not outcome.is_error and outcome.structured_content["results"] == []
            print("tools/call search: no matches")
            for invalid in (0, 51, True, "5"):
                outcome = await client.call_tool(SEARCH, {"query": "과천", "limit": invalid})
                assert outcome.is_error and "limit" in outcome.content[0].text
            print("tools/call search: 4 invalid limits rejected")


async def main():
    with TemporaryDirectory(prefix="free-parking-mcp-verify-") as directory:
        project = Path(directory)
        module = project / "tools" / "free_parking_mcp"
        module.mkdir(parents=True)
        for filename in ("server.py", "catalog.py"):
            shutil.copyfile(Path(__file__).with_name(filename), module / filename)
        log_path = project / "stderr.log"
        async with asyncio.timeout(30):
            await verify_at(project, False, log_path)
            missing_logs = log_path.read_text(encoding="utf-8").splitlines()
            assert len(missing_logs) == 2
            assert all(LOG.fullmatch(line) and line.endswith(" false") for line in missing_logs)
            # Only the disposable project receives this export.
            save_snapshot(csv_rows(EXCERPT, "utf-8-sig"), "portal_excerpt", project / SNAPSHOT.relative_to(ROOT))
            await verify_at(project, True, log_path)
            logs = log_path.read_text(encoding="utf-8").splitlines()
            assert len(logs) == 7 and all(LOG.fullmatch(line) for line in logs)
            assert sum(line.endswith(" false") for line in logs) == 4
        print("stderr: tool name, time, success only")


if __name__ == "__main__":
    asyncio.run(main())
