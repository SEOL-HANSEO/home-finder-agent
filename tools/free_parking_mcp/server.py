"""Two read-only MCP tools over stdin/stdout. No network or credential access."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import sys

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from .catalog import DataError, MAX_LIMIT, MAX_QUERY, load_snapshot, search, summary, validate_search

SUMMARY = "get_parking_data_summary"
SEARCH = "search_parking_lots"
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
TOOLS = [
    Tool(
        name=SUMMARY,
        description="로컬 공개 주차장 데이터의 범위, 건수, 요금 분류, 기준일과 누락 통계를 반환합니다.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=READ_ONLY,
    ),
    Tool(
        name=SEARCH,
        description="로컬 공개 주차장 데이터를 이름 또는 도로명·지번 주소로 검색합니다.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            },
            "required": ["query", "limit"],
            "additionalProperties": False,
        },
        annotations=READ_ONLY,
    ),
]


async def list_tools(_context, _params):
    return ListToolsResult(tools=TOOLS)


async def call_tool(_context, params):
    name = params.name
    args = params.arguments or {}
    success = False
    try:
        if name == SUMMARY:
            if args:
                raise DataError("이 도구는 인수를 받지 않습니다.")
            data = summary(load_snapshot())
        elif name == SEARCH:
            if args.keys() - {"query", "limit"}:
                raise DataError("query와 limit만 사용할 수 있습니다.")
            query, limit = args.get("query"), args.get("limit")
            validate_search(query, limit)
            data = search(load_snapshot(), query, limit)
        else:
            raise DataError("등록된 도구가 아닙니다.")
        text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        result = CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)
        success = True
        return result
    except DataError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
    except (KeyError, OSError, TypeError, ValueError, AttributeError):
        return CallToolResult(content=[TextContent(
            type="text", text="주차장 데이터 파일 형식을 확인해 주세요."
        )], is_error=True)
    finally:
        # Unknown tool names and tool arguments are caller input; never log them.
        safe_name = name if name in (SUMMARY, SEARCH) else "unknown_tool"
        print(f"{datetime.now(timezone.utc).isoformat()} {safe_name} {str(success).lower()}",
              file=sys.stderr, flush=True)


async def main():
    logging.disable(logging.CRITICAL)
    server = Server("free-parking", version="1.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (receive, send):
        await server.run(receive, send, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
