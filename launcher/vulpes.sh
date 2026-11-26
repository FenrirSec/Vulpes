#!/bin/sh
# Vulpes launcher: opens a Vulpes instance in its own app window (no tabs, no
# address bar), using a browser that is already installed. Needs nothing but
# POSIX sh and one of: Chromium, Chrome, Brave, Edge, Vivaldi (native or
# Flatpak) or Firefox. Works the same on NixOS, Debian, Fedora, Arch...
#
#   vulpes.sh [URL]              open URL (remembered as the default)
#   vulpes.sh --install [URL]    add "Vulpes" to your applications menu
#   vulpes.sh --uninstall        remove it again
#
#   VULPES_BROWSER=/path/to/browser   force a browser
#   VULPES_URL=http://...             default URL (else the last one used,
#                                     else http://127.0.0.2:8002)
set -eu

NAME=Vulpes
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/vulpes"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/vulpes"
URL_FILE="$CONFIG_DIR/url"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ICON_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/128x128/apps"

die() { echo "vulpes: $*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

default_url() {
    if [ -n "${VULPES_URL:-}" ]; then echo "$VULPES_URL"
    elif [ -s "$URL_FILE" ]; then head -n 1 "$URL_FILE"
    else echo "http://127.0.0.2:8002"
    fi
}

normalize_url() {
    case "$1" in
        http://*|https://*) echo "$1" ;;
        *) echo "http://$1" ;;
    esac
}

remember_url() {
    mkdir -p "$CONFIG_DIR"
    echo "$1" > "$URL_FILE"
}

# --------------------------------------------------------------- browsers
# Prints "kind command..." for the first usable browser.
find_browser() {
    if [ -n "${VULPES_BROWSER:-}" ]; then
        case "$(basename "$VULPES_BROWSER")" in
            *firefox*|*librewolf*|*waterfox*) echo "firefox $VULPES_BROWSER" ;;
            *) echo "chromium $VULPES_BROWSER" ;;
        esac
        return
    fi
    for b in chromium chromium-browser google-chrome-stable google-chrome google-chrome-beta \
             brave brave-browser brave-browser-stable microsoft-edge microsoft-edge-stable \
             vivaldi vivaldi-stable ungoogled-chromium thorium-browser; do
        if have "$b"; then echo "chromium $(command -v "$b")"; return; fi
    done
    if have flatpak; then
        for id in org.chromium.Chromium com.google.Chrome com.brave.Browser \
                  com.microsoft.Edge io.github.ungoogled_software.ungoogled_chromium; do
            if flatpak info "$id" >/dev/null 2>&1; then echo "flatpak $id"; return; fi
        done
    fi
    for b in firefox firefox-esr librewolf; do
        if have "$b"; then echo "firefox $(command -v "$b")"; return; fi
    done
    echo "none"
}

launch() {
    # detach from the terminal; the window outlives this script
    if have setsid; then setsid "$@" >/dev/null 2>&1 &
    else nohup "$@" >/dev/null 2>&1 &
    fi
}

open_chromium() {   # $1 = browser, $2 = url
    profile="$DATA_DIR/chromium"
    mkdir -p "$profile"
    launch "$1" --app="$2" --class="$NAME" --name="$NAME" --user-data-dir="$profile" \
        --no-first-run --no-default-browser-check
}

open_flatpak() {    # $1 = flatpak id, $2 = url
    # a flatpak only sees its own data dir
    profile="$HOME/.var/app/$1/data/vulpes-profile"
    mkdir -p "$profile"
    launch flatpak run "$1" --app="$2" --class="$NAME" --user-data-dir="$profile" \
        --no-first-run --no-default-browser-check
}

open_firefox() {    # $1 = browser, $2 = url
    # Firefox has no app mode: a dedicated profile whose userChrome.css hides
    # the tab strip and toolbars gives the same single-purpose window.
    profile="$DATA_DIR/firefox"
    mkdir -p "$profile/chrome"
    cat > "$profile/user.js" <<'EOF'
user_pref("toolkit.legacyUserProfileCustomizations.stylesheets", true);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.warnOnQuit", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("datareporting.healthreport.uploadEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("browser.tabs.inTitlebar", 0);
EOF
    cat > "$profile/chrome/userChrome.css" <<'EOF'
#TabsToolbar, #nav-bar, #PersonalToolbar, #titlebar, #sidebar-box,
#sidebar-main, #sidebar-splitter { visibility: collapse !important; }
EOF
    launch "$1" --new-instance --profile "$profile" --class "$NAME" --name "$NAME" "$2"
}

open_url() {
    url="$1"
    # shellcheck disable=SC2046  # intended: "kind path" -> two words
    set -- $(find_browser)
    kind="$1"; shift || true
    case "$kind" in
        chromium) open_chromium "$*" "$url" ;;
        flatpak)  open_flatpak "$1" "$url" ;;
        firefox)  open_firefox "$*" "$url" ;;
        *)
            if have xdg-open; then
                echo "vulpes: no Chromium-based browser or Firefox found, opening a normal browser tab" >&2
                launch xdg-open "$url"
            else
                die "no browser found (install Chromium or Firefox, or set VULPES_BROWSER)"
            fi ;;
    esac
}

# ---------------------------------------------------------- menu entry
install_entry() {
    url="$1"
    mkdir -p "$BIN_DIR" "$APPS_DIR" "$ICON_DIR"
    self="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
    [ "$self" = "$BIN_DIR/vulpes" ] || cp "$self" "$BIN_DIR/vulpes"
    chmod +x "$BIN_DIR/vulpes"
    write_icon "$ICON_DIR/vulpes.png"
    cat > "$APPS_DIR/vulpes.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=$NAME
Comment=Open Vulpes ($url) in its own window
Exec="$BIN_DIR/vulpes" "$url"
Icon=$ICON_DIR/vulpes.png
Terminal=false
Categories=Network;Development;
StartupWMClass=$NAME
EOF
    chmod +x "$APPS_DIR/vulpes.desktop"
    have update-desktop-database && update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
    remember_url "$url"
    echo "Installed: $APPS_DIR/vulpes.desktop -> $url"
    echo "Also available as: $BIN_DIR/vulpes [URL]"
}

uninstall_entry() {
    rm -f "$APPS_DIR/vulpes.desktop" "$ICON_DIR/vulpes.png" "$BIN_DIR/vulpes"
    echo "Removed the Vulpes menu entry (profiles kept in $DATA_DIR)"
}

write_icon() {
    if have base64; then
        icon_data | base64 -d > "$1" 2>/dev/null || rm -f "$1"
    fi
}

# 128px Vulpes logo (PNG, base64)
icon_data() {
    cat <<'ICON'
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
ICON
}

# ------------------------------------------------------------------ main
case "${1:-}" in
    -h|--help)
        sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
        ;;
    --install)
        install_entry "$(normalize_url "${2:-$(default_url)}")"
        ;;
    --uninstall)
        uninstall_entry
        ;;
    *)
        url="$(normalize_url "${1:-$(default_url)}")"
        [ -n "${1:-}" ] && remember_url "$url"
        open_url "$url"
        ;;
esac
exit 0
