#!/bin/bash
set -e
cd "$(dirname "$0")"

# Check prerequisites
missing=""

if ! command -v python3 &> /dev/null; then
    missing="$missing python3"
fi

if ! command -v ffmpeg &> /dev/null; then
    missing="$missing ffmpeg"
fi

if [ -n "$missing" ]; then
    echo "Missing required tools:$missing"
    echo ""
    if command -v brew &> /dev/null; then
        echo "Install with:  brew install$missing"
    elif command -v apt &> /dev/null; then
        echo "Install with:  sudo apt install$missing"
    else
        echo "Please install:$missing"
    fi
    exit 1
fi

# Check the interpreter that will actually run the app, including existing venvs.
python=python3
if [ -x venv/bin/python ]; then
    python=venv/bin/python
fi
if ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "ReClip requires Python 3.11 or newer. Recreate venv with a supported Python."
    exit 1
fi

if [ ! -x venv/bin/python ]; then
    echo "Setting up virtual environment..."
    python3 -m venv venv
fi
source venv/bin/activate

# Keep yt-dlp fresh — sites (Instagram, Facebook, etc.) break its extractors
# frequently, and the usual fix is simply updating yt-dlp. Skip with RECLIP_NO_UPDATE=1.
if [ ! -x venv/bin/yt-dlp ] || ! python -c 'import flask' 2>/dev/null; then
    python -m pip install -q -r requirements.txt
elif [ -z "$RECLIP_NO_UPDATE" ]; then
    echo "Updating yt-dlp..."
    python -m pip install -q -U yt-dlp -c requirements.txt || echo "  (couldn't update yt-dlp — continuing with the installed version)"
fi

PORT="${PORT:-8899}"
export PORT

echo ""
echo "  ReClip is running at http://localhost:$PORT"
echo ""
exec python app.py
