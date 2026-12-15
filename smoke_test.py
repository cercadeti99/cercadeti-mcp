"""Read-only smoke test for the Cerca de Ti MCP server."""

import asyncio
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = "http://127.0.0.1:8765/mcp"


def show(title: str, text: str, limit: int = 700) -> None:
    print(f"\n=== {title} ===")
    print(text[:limit] + ("..." if len(text) > limit else ""))


async def main() -> None:
    async with streamablehttp_client(URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("TOOLS:", len(tools.tools))
            print(", ".join(tool.name for tool in tools.tools))

            result = await session.call_tool(
                "search_businesses", {"q": "plomero", "limit": 3}
            )
            text = result.content[0].text
            show("search_businesses(q=plomero)", text)
            data = json.loads(text)
            results = data.get("results") or []
            if results:
                slug = results[0]["slug"]
                profile = await session.call_tool("get_business", {"slug": slug})
                show(f"get_business({slug})", profile.content[0].text)

            categories = await session.call_tool("list_categories", {"only_used": True})
            show("list_categories", categories.content[0].text, 400)

            suggest = await session.call_tool("suggest_terms", {"q": "pastel"})
            show("suggest_terms(pastel)", suggest.content[0].text, 400)

            lookup = await session.call_tool(
                "lookup_business_by_phone", {"phone": "+525537278360"}
            )
            show("lookup_business_by_phone (sin token)", lookup.content[0].text)


if __name__ == "__main__":
    asyncio.run(main())
