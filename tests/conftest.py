"""Give every test run its own data folder, so tests never read or change the user's chats, settings or logs."""
import os
import tempfile

_data = tempfile.TemporaryDirectory(prefix="buddy-tests-", ignore_cleanup_errors=True)
os.environ["JARVIS_DATA_DIR"] = _data.name
# The welcome popup opens by itself shortly after the window. On a slow machine that was in the middle of a test, which
# then waited forever for a click. Tests that want the popup open it themselves.
os.environ["BUDDY_NO_SETUP_POPUP"] = "1"
