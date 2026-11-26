#!/usr/bin/env bash

# /home/vulpes is a persistent volume. A new named volume is pre-filled by
# Docker, a bind mount starts empty: copy whatever default file is missing,
# never overwrite one that exists.
sudo chown vulpes:vulpes "$HOME" "$HOME/.local" "$HOME/.local/share" 2>/dev/null
(cd /opt/vulpes-home-skel && find . -mindepth 1 | while IFS= read -r p; do
  [ -e "$HOME/$p" ] || [ -L "$HOME/$p" ] || cp -a "$p" "$HOME/$p"
done)

# Session D-Bus for every app started from here (webx11, terminals). apps.py
# owns org.freedesktop.Notifications on it and forwards notifications to the UI.
mkdir -p /tmp/vulpes-dbus
dbus-daemon --session --address=unix:path=/tmp/vulpes-dbus/bus --fork --nopidfile >/tmp/dbus.log 2>&1
export DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/vulpes-dbus/bus

bash /opt/postup.sh
sudo /usr/sbin/sshd
sudo nginx

# Start background services installed by vulpkg packages (e.g. code-server).
# Each package drops a start script here; see vulpkg/vscode.vulpkg.
for svc in /var/lib/vulpkg/startup/*.sh; do
  [ -r "$svc" ] && (bash "$svc" >/tmp/"$(basename "$svc" .sh)".log 2>&1 &)
done

cd /opt/webos && source /opt/vulpes-env/bin/activate && webx11 &

# Built-in file browser (stdlib Python service on 127.0.0.1:8090, shown as "Files")
python3 /opt/webos/filebrowser/server.py >/tmp/filebrowser.log 2>&1 &

# Built-in web browser (static musl service on 127.0.0.1:8899, shown as "Browser").
# Baked into the base image, so no `vulpkg install vulpes-browser` is needed.
chmod +x /opt/webos/bin/vulpes-browser 2>/dev/null
/opt/webos/bin/vulpes-browser >/tmp/vulpes-browser.log 2>&1 &

cd /opt/webos && source /opt/vulpes-env/bin/activate && python3 apps.py
tail -f /dev/null
