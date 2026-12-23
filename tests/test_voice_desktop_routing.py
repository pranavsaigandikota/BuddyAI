import asyncio
from unittest.mock import AsyncMock


def test_desktop_requests_route_with_full_user_instruction():
    from brain import wants_desktop_control, dispatch_desktop_control, desktop_request_question
    goal = "Use your cursor to open the Windows menu, click Settings, and change the aspect ratio to 16:9."
    assert wants_desktop_control(goal)
    assert not desktop_request_question(goal)
    assert wants_desktop_control("Take control of my screen")
    assert desktop_request_question("Take control of my screen")
    assert desktop_request_question("Use your cursor to change the aspect ratio")
    assert not wants_desktop_control("How do I use my cursor?")
    actions = type("Actions", (), {})()
    actions.call = AsyncMock(return_value="Job 3 started in the background")
    asyncio.run(dispatch_desktop_control(actions, goal))
    actions.call.assert_awaited_once_with("computer_task", {"goal": goal, "mode": "desktop"}, user_text=goal)


def test_voice_interrupts_only_in_conversation_or_when_enabled():
    from audio_io import voice_barge_enabled
    assert voice_barge_enabled(False, False)
    assert not voice_barge_enabled(True, False)
    assert voice_barge_enabled(True, True)


def test_desktop_failure_reports_real_cause():
    from computer_use import ComputerAgent
    result = ComputerAgent._stuck(None, "The last action did not work.", [])
    assert result.status == "failed"
    assert result.summary == "The last action did not work."


def test_split_control_request_waits_for_goal_and_preserves_followup():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from brain import Brain
    from core import Status

    actions = SimpleNamespace(call=AsyncMock(return_value="Job 9 started in the background"), pending_video=None)
    speaker = SimpleNamespace(begin_turn=Mock(return_value=1), end_turn=Mock(), say=Mock(), busy=False)
    memory = SimpleNamespace(preempt=Mock())
    brain = Brain(SimpleNamespace(), SimpleNamespace(), memory, actions, speaker)
    fake_state = SimpleNamespace(last_interaction=0, status=Status.IDLE, set_status=Mock())
    async def scenario():
        with patch("brain.state", fake_state), patch("brain.bus.emit"):
            await brain._turn("Take control of my screen", "voice")
            actions.call.assert_not_awaited()
            assert brain._desktop_pending
            await brain._turn("and open YouTube", "voice")
            actions.call.assert_awaited_once_with(
                "computer_task", {"goal": "Take control of my screen. and open YouTube", "mode": "desktop"},
                user_text="Take control of my screen. and open YouTube")
            assert not brain._desktop_pending
    asyncio.run(scenario())
