"""Give every test run its own data folder, so tests never read or change the user's chats, settings or logs."""
import os
import tempfile

_data = tempfile.TemporaryDirectory(prefix="buddy-tests-", ignore_cleanup_errors=True)
os.environ["JARVIS_DATA_DIR"] = _data.name
