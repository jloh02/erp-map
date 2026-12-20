#!/bin/bash
set -eu

: "${VNC_PASSWORD:?VNC_PASSWORD must be set}"

mkdir -p /config/profile
chown -R erp:erp /config
chmod 700 /config /config/profile
if [ ! -f /config/vncpasswd ]; then
    x11vnc -storepasswd "$VNC_PASSWORD" /config/vncpasswd
fi
chmod 600 /config/vncpasswd
unset VNC_PASSWORD

Xvfb :99 -screen 0 1600x1000x24 &
x11vnc -display :99 -forever -shared -rfbauth /config/vncpasswd &
websockify --web=/usr/share/novnc 6080 localhost:5900 &

CDP_ADDR=$(hostname -i 2>/dev/null | awk '{print $1}')
if [ -z "$CDP_ADDR" ]; then
    CDP_ADDR=$(getent hosts "$(hostname)" 2>/dev/null | awk '{print $1}')
fi
: "${CDP_ADDR:?could not determine container IP for the CDP listener}"

su erp -s /bin/bash -c "chromium --remote-debugging-port=9222 --remote-debugging-address=${CDP_ADDR} --user-data-dir=/config/profile --no-first-run --no-default-browser-check --disable-session-crashed-bubble --window-size=1600,1000 about:blank" &

wait -n
