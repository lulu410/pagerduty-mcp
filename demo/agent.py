"""Minimal LLM agent: Claude + this MCP server over stdio, with a visible tool loop.

    export PAGERDUTY_API_TOKEN=...  ANTHROPIC_API_KEY=...
    uv run python demo/agent.py "Who's on call for Widget Pro Beta right now?"
    uv run python demo/agent.py            # interactive, multi-turn

The loop is written out by hand (instead of the SDK's tool runner) so every tool
call and result is printed — useful for demos and for debugging tool design.
"""

import asyncio
import json
import os
import sys

import anthropic
from mcp import Client
from mcp.client.stdio import StdioServerParameters

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
MAX_TURNS = 10  # hard cap on tool-use round trips per question
SYSTEM = (
    "You are an on-call assistant with read-only access to a PagerDuty account via tools. "
    "Answer from tool results only; if data is missing say so. Be concise: lead with the answer, "
    "then supporting detail (names, contact methods, incident numbers, links)."
)

DIM, CYAN, RESET = "\033[2m", "\033[36m", "\033[0m"


def to_anthropic_tool(t) -> dict:
    return {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}


async def run_tool(mcp: Client, block) -> dict:
    print(f"{CYAN}→ {block.name}({json.dumps(block.input)}){RESET}")
    result = await mcp.call_tool(block.name, block.input)
    text = "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")
    preview = text if len(text) < 400 else text[:400] + " …"
    print(f"{DIM}{'ERROR ' if result.is_error else ''}{preview}{RESET}")
    return {"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": bool(result.is_error)}


async def ask(llm: anthropic.AsyncAnthropic, mcp: Client, tools: list[dict], messages: list, question: str) -> str:
    messages.append({"role": "user", "content": question})
    for _ in range(MAX_TURNS):
        response = await llm.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=tools,
            messages=messages,
            output_config={"effort": "medium"},
            # On a safety-classifier refusal, the API retries on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "refusal":
            return "[model declined to answer]"
        tool_calls = [b for b in response.content if b.type == "tool_use"]
        if response.stop_reason != "tool_use" or not tool_calls:
            return "".join(b.text for b in response.content if b.type == "text")

        # Run parallel tool calls concurrently; return all results in one user turn.
        results = await asyncio.gather(*(run_tool(mcp, b) for b in tool_calls))
        messages.append({"role": "user", "content": list(results)})
    return "[stopped: too many tool calls for one question]"


async def main() -> None:
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "pagerduty_mcp.server_entry"], env={**os.environ}
    )
    llm = anthropic.AsyncAnthropic()
    async with Client(server) as mcp:
        tools = [to_anthropic_tool(t) for t in (await mcp.list_tools()).tools]
        messages: list = []
        if len(sys.argv) > 1:
            print(await ask(llm, mcp, tools, messages, " ".join(sys.argv[1:])))
            return
        print(f"Connected. Tools: {', '.join(t['name'] for t in tools)}. Ctrl-D to quit.")
        while True:
            try:
                question = input("\nyou> ").strip()
            except EOFError:
                break
            if question:
                print("\n" + await ask(llm, mcp, tools, messages, question))


if __name__ == "__main__":
    asyncio.run(main())
