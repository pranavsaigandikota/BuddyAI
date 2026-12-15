"""Show JARVIS's ghost cursor gliding around the primary screen for a few seconds (visual check)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import main  # noqa: E402
from main import GhostCursor  # noqa: E402

if "--snap" in sys.argv:  # make the overlay capturable and save a frame to logs/ghost_cursor.png
    main.exclude_from_capture = lambda _w: None

    def snap():
        import mss
        from PIL import Image

        with mss.mss() as s:
            g = s.grab(s.monitors[1])
        img = Image.frombytes("RGB", g.size, g.rgb)
        img.crop((g.size[0] // 4 - 150, g.size[1] // 3 - 100, g.size[0] // 4 + 350, g.size[1] // 3 + 150)).save("logs/ghost_cursor.png")

app = QApplication(sys.argv)
if "--snap" in sys.argv:
    QTimer.singleShot(1500, snap)
ghost = GhostCursor()
geo = app.primaryScreen().geometry()
dpr = app.primaryScreen().devicePixelRatio()
w, h = int(geo.width() * dpr), int(geo.height() * dpr)
points = [(w // 2, h // 2, "looking"), (w // 4, h // 3, "search box"), (3 * w // 4, h // 3, "Play button"), (w // 2, 2 * h // 3, "first result")]
ghost.begin()
for i, (x, y, label) in enumerate(points):
    QTimer.singleShot(900 * i, lambda x=x, y=y, label=label: ghost.move_to(x, y, label))
    QTimer.singleShot(900 * i + 400, ghost.click)
QTimer.singleShot(900 * len(points), ghost.finish)
QTimer.singleShot(900 * len(points) + 1200, lambda: (print("visible at end:", ghost.isVisible()), app.quit()))
app.exec()
print("ok")
