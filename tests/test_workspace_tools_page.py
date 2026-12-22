import sys
from unittest.mock import patch

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Workspace UI")
def test_tools_and_mcp_page_opens_and_refreshes():
    from PyQt6.QtWidgets import QApplication, QCheckBox
    import phone_chat
    import workspace_ui as workspace

    app = QApplication.instance() or QApplication([])
    with (
        patch.object(workspace, "list_chat_models", return_value=[]),
        patch.object(workspace.WorkspaceWindow, "_check_ollama"),
        patch.object(workspace.resource_monitor.monitor, "subscribe"),
        patch.object(workspace.resource_monitor.monitor, "start"),
        patch.object(workspace.instant, "warm"),
        patch.object(phone_chat, "detect_tailscale_ip", return_value=None),
        patch.object(phone_chat, "phone_chat_token", return_value=""),
    ):
        window = workspace.WorkspaceWindow()
        try:
            for _ in range(2):
                window.show_page("tools")
                assert window.pages.currentWidget() is window.tools_page
                labels = [box.text() for box in window.tools_page.findChildren(QCheckBox)]
                assert any("Hide BuddyAI" in text for text in labels)
                assert any("Enable global keyboard shortcuts" in text for text in labels)
                app.processEvents()
        finally:
            window.close()
