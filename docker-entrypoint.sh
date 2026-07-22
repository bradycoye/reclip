#!/bin/sh
# Keep yt-dlp fresh on container start — sites (Instagram, Facebook, etc.) break
# its extractors frequently, and the usual fix is simply updating yt-dlp.
# Installs into the reclip user's ~/.local (first on PATH). Skip with RECLIP_NO_UPDATE=1.
if [ "${RECLIP_REQUIRE_EGRESS_GUARD:-}" = "1" ]; then
    expected_subnet="${RECLIP_DOCKER_SUBNET:-172.30.89.0/24}"
    guarded_subnet="$(cat /run/reclip-egress-guard/ready 2>/dev/null || true)"
    if [ "$guarded_subnet" != "$expected_subnet" ]; then
        echo "ReClip egress guard is not ready; refusing to start" >&2
        exit 1
    fi
fi

if [ -z "$RECLIP_NO_UPDATE" ]; then
    echo "Updating yt-dlp..."
    pip install --user --no-cache-dir -q -U yt-dlp || \
        echo "  (couldn't update yt-dlp — continuing with the installed version)"
fi

exec "$@"
