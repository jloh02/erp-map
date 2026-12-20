#!/bin/sh
set -eu

: "${VNC_PASSWORD:?VNC_PASSWORD must be set}"

mkdir -p /config/profile
if [ ! -f /config/vncpasswd ]; then
    x11vnc -storepasswd "$VNC_PASSWORD" /config/vncpasswd
fi

Xvfb :99 -screen 0 1600x1000x24 &
x11vnc -display :99 -forever -shared -rfbauth /config/vncpasswd &
websockify --web=/usr/share/novnc 6080 localhost:5900 &

chromium \
    --remote-debugging-port=9222 \
    --user-data-dir=/config/profile \
    --no-first-run \
    --no-default-browser-check \
    --disable-session-crashed-bubble \
    --window-size=1600,1000 \
    about:blank &

wait -n
