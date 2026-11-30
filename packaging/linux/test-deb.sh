#!/bin/bash
# End-to-end test of the .deb in a clean Ubuntu 22.04 container (run as root).
# Used by release.py; by hand: docker run --rm -v "$PWD/dist":/dist:ro -v "$PWD/packaging/linux":/t:ro ubuntu:22.04 bash /t/test-deb.sh
set -u
DEB=${1:-$(ls -t /dist/goproagent_*_amd64.deb | head -1)}  # newest unless given
# Versions come from the package under test, so this script works for every
# release. NEXT sorts after VER in Debian ordering ("2.2.1+test" > "2.2.1").
VER=$(dpkg-deb -f "$DEB" Version)
APPVER=${VER/\~/-}   # Debian "2.3.0~beta.1" is the app's "2.3.0-beta.1"
NEXT="${VER}+test"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq xvfb x11-utils curl desktop-file-utils procps >/dev/null 2>&1
ok() { echo "PASS: $*"; }; bad() { echo "FAIL: $*"; }
check() { if eval "$1"; then ok "$2"; else bad "$2"; fi; }

# --- a user with an OLD per-user install from the 2.1.0 Setup
useradd -m -s /bin/bash u
H=/home/u
mkdir -p $H/.local/share/goproagent $H/.local/share/applications $H/Desktop $H/.local/bin \
         $H/.config/autostart $H/.config/systemd/user/default.target.wants $H/.signlanguage-agent/recordings
echo old > $H/.local/share/goproagent/GoProAgent
printf '[Desktop Entry]\nExec="%s"\n' "$H/.local/share/goproagent/GoProAgent" > $H/.local/share/applications/goproagent.desktop
cp $H/.local/share/applications/goproagent.desktop $H/Desktop/goproagent.desktop
printf '[Desktop Entry]\nExec="%s" --minimized\n' "$H/.local/share/goproagent/GoProAgent" > $H/.config/autostart/goproagent.desktop
ln -s $H/.local/share/goproagent/GoProAgent $H/.local/bin/goproagent
printf '[Service]\nExecStart="%s" --headless\n' "$H/.local/share/goproagent/GoProAgent" > $H/.config/systemd/user/goproagent.service
ln -s ../goproagent.service $H/.config/systemd/user/default.target.wants/goproagent.service
echo video > $H/.signlanguage-agent/recordings/take1.mp4
chown -R u:u $H

echo "=== install $DEB"
apt-get install -y -qq "$DEB" >/dev/null 2>&1 && ok "apt install" || bad "apt install"
check "[ -x /opt/goproagent/GoProAgent ] && [ -x /usr/bin/goproagent ]" "files in /opt and /usr/bin"
check "desktop-file-validate /usr/share/applications/goproagent.desktop" "desktop file valid"
check "[ -f /usr/share/icons/hicolor/scalable/apps/goproagent.svg ]" "icon installed"
check "[ ! -e $H/.local/share/goproagent ]" "old per-user copy removed"
check "[ ! -e $H/.local/share/applications/goproagent.desktop ] && [ ! -e $H/Desktop/goproagent.desktop ]" "old launchers removed"
check "[ ! -e $H/.config/autostart/goproagent.desktop ]" "old always-on login entry removed"
check "[ ! -L $H/.local/bin/goproagent ]" "old ~/.local/bin link removed"
check "[ ! -e $H/.config/systemd/user/goproagent.service ] && [ ! -L $H/.config/systemd/user/default.target.wants/goproagent.service ]" "old systemd service removed"
check "[ -f $H/.signlanguage-agent/recordings/take1.mp4 ]" "recordings kept"
check "/opt/goproagent/GoProAgent --version | grep -qF '$APPVER'" "version $APPVER"

echo "=== open from the menu entry (as user u, virtual display)"
EXEC=$(sed -n 's/^Exec=//p' /usr/share/applications/goproagent.desktop)
su u -c "Xvfb :99 -screen 0 1280x800x24 >/dev/null 2>&1 &"; sleep 2
su u -c "cd ~ && DISPLAY=:99 nohup $EXEC >/dev/null 2>&1 &"; sleep 8
WIN=$(su u -c "DISPLAY=:99 xwininfo -root -tree" | grep '"GoPro Agent"' | head -1)
echo "  $WIN"
check "echo '$WIN' | grep -q '\"Goproagent\"'" "window opens with WM_CLASS Goproagent (matches StartupWMClass)"
check "! curl -s -m 2 http://127.0.0.1:8787/health >/dev/null" "agent NOT started until Start is clicked"
check "! [ -e $H/.config/autostart/goproagent.desktop ]" "no login entry by default"

echo "=== optional autostart"
su u -c "goproagent --enable-autostart"
check "grep -q 'Exec=\"/opt/goproagent/GoProAgent\" --autostart --minimized' $H/.config/autostart/goproagent.desktop" "login entry on"

echo "=== upgrade to a newer version while the app is running"
rm -rf /tmp/x && dpkg-deb -R "$DEB" /tmp/x && sed -i "s/^Version: .*/Version: $NEXT/" /tmp/x/DEBIAN/control
dpkg-deb --root-owner-group --build /tmp/x /tmp/goproagent_next_amd64.deb >/dev/null
check "pgrep -f '^/opt/goproagent/GoProAgent' >/dev/null" "app running before upgrade"
apt-get install -y -qq /tmp/goproagent_next_amd64.deb >/dev/null 2>&1 && ok "apt upgrade" || bad "apt upgrade"
check "dpkg-query -W -f='\${Version}' goproagent | grep -qxF '$NEXT'" "now $NEXT, one package"
check "! pgrep -f '^/opt/goproagent/GoProAgent' >/dev/null" "old running copy was closed"
N=$(find / \( -path /proc -o -path /tmp -o -path /t -o -path /dist \) -prune -o -name '*.desktop' -print 2>/dev/null | xargs grep -l 'GoProAgent' 2>/dev/null | grep -v autostart | wc -l)
check "[ $N -eq 1 ]" "exactly one menu launcher ($N)"
check "[ -f $H/.config/autostart/goproagent.desktop ]" "user's login opt-in survives upgrade"

echo "=== headless from a terminal/SSH"
su u -c "cd ~ && nohup goproagent --headless >/dev/null 2>&1 &"; sleep 6
check "curl -s -m 3 http://127.0.0.1:8787/health >/dev/null" "goproagent --headless serves :8787"
su u -c "goproagent --disable-autostart"
check "[ ! -e $H/.config/autostart/goproagent.desktop ]" "login entry off"
su u -c "goproagent --enable-autostart" >/dev/null

echo "=== uninstall"
apt-get remove -y -qq goproagent >/dev/null 2>&1 && ok "apt remove" || bad "apt remove"
check "[ ! -e /opt/goproagent ] && [ ! -e /usr/share/applications/goproagent.desktop ] && [ ! -e /usr/bin/goproagent ]" "program and launcher gone"
check "[ ! -e $H/.config/autostart/goproagent.desktop ]" "login entry cleaned up"
check "! pgrep -f '^/opt/goproagent/GoProAgent' >/dev/null" "no copy left running"
check "[ -f $H/.signlanguage-agent/recordings/take1.mp4 ]" "recordings kept after uninstall"
