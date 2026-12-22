#!/bin/bash
# One-click macOS installer for Buddy AI.
# Double-click this file in Finder to install Ollama, Python 3.11, Buddy's dependencies,
# create /Applications/Buddy.app, and launch Buddy.
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

echo ""
echo "  Buddy AI — One-Click macOS Setup"
echo "  ================================="
echo ""

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "==> Checking Ollama..."
if ! command -v ollama >/dev/null 2>&1; then
    echo "Installing Ollama..."
    if command -v brew >/dev/null 2>&1; then
        brew install --cask ollama
    else
        curl -fsSL "https://ollama.com/download/Ollama-darwin.zip" -o /tmp/Ollama-darwin.zip
        unzip -q -o /tmp/Ollama-darwin.zip -d /Applications
        rm -f /tmp/Ollama-darwin.zip
    fi
fi

# Start Ollama if not running
if ! curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    open -a Ollama 2>/dev/null || (ollama serve >/dev/null 2>&1 &)
    sleep 4
fi

echo "==> Checking Python environment manager (uv)..."
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

echo "==> Setting up Python 3.11 and Buddy dependencies..."
if [ ! -x "$ROOT/.venv/bin/python" ]; then
    uv venv "$ROOT/.venv" --python 3.11
fi
uv pip install -r "$ROOT/requirements-mac.txt" --python "$ROOT/.venv/bin/python"

echo "==> Installing local memory embeddings (nomic-embed-text)..."
ollama pull nomic-embed-text || true

echo "==> Creating /Applications/Buddy.app..."
APP="/Applications/Buddy.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cat > "$APP/Contents/Info.plist" << 'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Buddy</string>
  <key>CFBundleDisplayName</key><string>Buddy AI</string>
  <key>CFBundleIdentifier</key><string>ai.buddy.desktop</string>
  <key>CFBundleVersion</key><string>1.0.0</string>
  <key>CFBundleExecutable</key><string>Buddy</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

cat > "$APP/Contents/MacOS/Buddy" << LAUNCHER
#!/bin/bash
export PATH="\$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
if ! curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    open -a Ollama 2>/dev/null || (ollama serve >/dev/null 2>&1 &)
    sleep 2
fi
cd "$ROOT"
exec "$ROOT/.venv/bin/python" "$ROOT/workspace_ui.py"
LAUNCHER
chmod +x "$APP/Contents/MacOS/Buddy"

echo "==> Launching Buddy..."
open "$APP"
echo ""
echo "Done! Buddy is now in your Applications folder and launching."
echo "Pick your recommended model in the popup and click OK."
