import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def test_visuals_only_capture_when_needed_and_supported():
    from brain import Brain

    brain = SimpleNamespace(perception=SimpleNamespace(screen_b64=Mock(return_value="screen-image"), camera_b64=Mock()))
    async def check():
        with patch("brain.settings.screen_enabled", True), patch("brain.settings.camera_enabled", False), patch("phone_share.take_pending_images", return_value=[]):
            assert await Brain._visuals(brain, "Hello", capabilities=["completion", "vision"]) == ([], "")
            assert await Brain._visuals(brain, "Look at my screen", capabilities=["completion"]) == ([], "")
            assert not brain.perception.screen_b64.called
            images, note = await Brain._visuals(brain, "Look at my screen", capabilities=["completion", "vision"])
            assert images == ["screen-image"]
            assert "active window" in note
    asyncio.run(check())


def test_prime_omits_tools_for_text_only_model():
    from brain import Brain
    client = SimpleNamespace(model="text:8b", model_capabilities=AsyncMock(return_value=["completion"]), chat=AsyncMock())
    brain = SimpleNamespace(client=client, SYSTEM={"role": "system", "content": "test"}, actions=SimpleNamespace(schemas=[{"tool": "example"}]))
    asyncio.run(Brain.prime(brain))
    assert client.chat.await_args.kwargs["tools"] is None
