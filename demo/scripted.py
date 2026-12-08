"""Scripted demo: drive the MCP server over stdio exactly as an LLM client would,
but with a fixed tool-call sequence (no model needed).

    PAGERDUTY_API_TOKEN=... uv run python demo/scripted.py
"""

import asyncio
import json
import os
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters

STEPS = [
    # Q: "Who's on call for the Widget Pro Beta service right now?"
    ("get_oncall_for_service", {"service": "pro beta"}),
    # Ambiguous name -> the tool returns candidates instead of guessing.
    ("get_oncall_for_service", {"service": "widget pro"}),
    # Q: "Are there any open high-urgency incidents, and has anyone acknowledged them?"
    ("list_open_incidents", {"urgency": "high"}),
    # Q: "Give me context on incident #6."
    ("get_incident_context", {"incident": "6"}),
    # Bad input -> actionable error.
    ("get_incident_context", {"incident": "99999"}),
]


async def main() -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "pagerduty_mcp.server_entry"],
        env={**os.environ},
    )
    async with Client(server) as client:
        tools = await client.list_tools()
        print("Tools:", [t.name for t in tools.tools], "\n")
        for name, args in STEPS:
            print(f"=== {name}({json.dumps(args)})")
            result = await client.call_tool(name, args)
            if result.is_error:
                print("ERROR ->", result.content[0].text, "\n")
            else:
                print(json.dumps(result.structured_content, indent=2)[:3000], "\n")


if __name__ == "__main__":
    asyncio.run(main())
