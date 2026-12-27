import json
import os
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def call_mcp_tool(tool_name: str, arguments: dict | None = None) -> dict:
    """Invoke a tool on the Postgres MCP server over stdio with structured error handling."""
    server_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "mcp_server.py"))
    server_params = StdioServerParameters(
        command=sys.executable,
        args=[server_path],
        env=os.environ.copy(),
    )
    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=arguments or {})
                if not result.content:
                    return {"error": f"Empty response from MCP tool '{tool_name}'."}
                text = result.content[0].text
                if getattr(result, "isError", False):
                    return {"error": text}
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return {"raw": text}
    except Exception as exc:
        return {"error": f"MCP invocation failed ({tool_name}): {exc}"}
