import asyncio
from unittest.mock import AsyncMock, patch


def test_resolve_model_skips_models_without_tool_support():
    import httpx
    from ollama_client import OllamaClient

    client = OllamaClient(host="http://127.0.0.1:19997")
    models = [{"name": "qwen2.5vl:3b", "size": 3}, {"name": "qwen3-vl:8b-instruct", "size": 6}]

    async def show(_path, json):
        caps = ["completion", "vision"]
        if json["model"] == "qwen3-vl:8b-instruct":
            caps.append("tools")
        return httpx.Response(200, json={"capabilities": caps})

    async def check():
        with (patch.object(client, "list_models", AsyncMock(return_value=models)),
              patch.object(client._client, "post", side_effect=show),
              patch("pc_tools.chat_model", return_value="qwen2.5vl:3b")):
            assert await client.resolve_model() == "qwen3-vl:8b-instruct"
        await client.close()
    asyncio.run(check())
