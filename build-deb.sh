#!/usr/bin/env bash
# Builds the Ubuntu/Debian package:  dist/goproagent_<version>_amd64.deb
#
# Users double-click the .deb; Ubuntu's Software app installs it (admin
# password) and "GoPro Agent" appears in the Applications menu. Installing a
# newer .deb replaces the old version; uninstall from the Software app.
#
# Runs inside Debian 11 (glibc 2.31) via Docker, so the package works on
# Ubuntu 20.04/22.04/24.04+, Debian 11+, Mint 20+ (amd64).
#
# Usage:  ./build-deb.sh            (Linux, macOS, or Windows Git Bash; needs Docker)
# Env:    DEB_MAINTAINER  e.g. "Your Name <you@example.com>"
#         DEB_HOMEPAGE    e.g. "https://example.com/goproagent"
#
# Layout of the package:
#   /opt/goproagent/                      the PyInstaller app folder (GoProAgent + _internal + ffmpeg)
#   /usr/bin/goproagent                   wrapper for terminal use (goproagent --headless)
#   /usr/share/applications/goproagent.desktop        the ONE menu entry
#   /usr/share/icons/hicolor/scalable/apps/goproagent.svg
#   DEBIAN/{control,postinst,prerm,postrm,md5sums}
set -euo pipefail
cd "$(dirname "$0")"

IMAGE="${BUILD_IMAGE:-python:3.12-bullseye}"
HOST_UID="$(id -u 2>/dev/null || echo 1000)"
HOST_GID="$(id -g 2>/dev/null || echo 1000)"
MAINTAINER="${DEB_MAINTAINER:-GoPro Agent <support@example.com>}"
HOMEPAGE="${DEB_HOMEPAGE:-https://example.com/goproagent}"
export MSYS_NO_PATHCONV=1  # Git Bash on Windows: don't rewrite /src paths

docker run --rm --platform linux/amd64 \
  -v "$(pwd)":/src -w /src \
  -e BUILD_VENV=/tmp/venv-build \
  -e MAINTAINER="$MAINTAINER" -e HOMEPAGE="$HOMEPAGE" \
  "$IMAGE" bash -c '
    set -euo pipefail
    apt-get update -qq && apt-get install -y -qq --no-install-recommends tk >/dev/null

    # 1. The app folder dist/GoProAgent/ (sed: tolerate a CRLF checkout).
    sed "s/\r\$//" build.sh | bash -s -- --app-only

    VERSION=$(python3 -c "import version; print(version.__version__)")
    # Debian version: "2.3.0-beta.1" -> "2.3.0~beta.1" so a beta sorts BEFORE
    # its final release (with "-", dpkg would read "beta.1" as a revision
    # and treat the beta as newer than 2.3.0). The file name keeps "-".
    DEB_VERSION=${VERSION/-/\~}
    PKG=goproagent_${VERSION}_amd64
    STAGE=/tmp/deb/$PKG
    rm -rf "$STAGE"
    mkdir -p "$STAGE/DEBIAN" "$STAGE/opt" "$STAGE/usr/bin" \
             "$STAGE/usr/share/applications" "$STAGE/usr/share/icons/hicolor/scalable/apps"

    # 2. Files, with normal permissions (the Windows mount makes everything 0777).
    cp -a dist/GoProAgent "$STAGE/opt/goproagent"
    find "$STAGE/opt" -type d -exec chmod 755 {} +
    find "$STAGE/opt" -type f -exec chmod 644 {} +
    for x in GoProAgent ffmpeg ffprobe; do
      [ -f "$STAGE/opt/goproagent/$x" ] && chmod 755 "$STAGE/opt/goproagent/$x"
    done
    P=packaging/linux
    sed "s/\r\$//" $P/goproagent.sh      > "$STAGE/usr/bin/goproagent";                     chmod 755 "$STAGE/usr/bin/goproagent"
    sed "s/\r\$//" $P/goproagent.desktop > "$STAGE/usr/share/applications/goproagent.desktop"
    sed "s/\r\$//" $P/goproagent.svg     > "$STAGE/usr/share/icons/hicolor/scalable/apps/goproagent.svg"
    chmod 644 "$STAGE/usr/share/applications/goproagent.desktop" \
              "$STAGE/usr/share/icons/hicolor/scalable/apps/goproagent.svg"

    # 3. Control file + maintainer scripts.
    SIZE=$(du -sk --exclude=DEBIAN "$STAGE" | cut -f1)
    sed -e "s/\r\$//" -e "s/@VERSION@/$DEB_VERSION/" -e "s/@INSTALLED_SIZE@/$SIZE/" \
        -e "s|@MAINTAINER@|$MAINTAINER|" -e "s|@HOMEPAGE@|$HOMEPAGE|" \
        $P/control.in > "$STAGE/DEBIAN/control"
    for s in postinst prerm postrm; do
      sed "s/\r\$//" $P/$s > "$STAGE/DEBIAN/$s"; chmod 755 "$STAGE/DEBIAN/$s"
    done
    (cd "$STAGE" && find opt usr -type f -exec md5sum {} + | sort -k2) > "$STAGE/DEBIAN/md5sums"
    chmod 644 "$STAGE/DEBIAN/control" "$STAGE/DEBIAN/md5sums"

    # 4. Build. --root-owner-group: files owned by root without needing fakeroot.
    dpkg-deb --root-owner-group -Zxz --build "$STAGE" "dist/$PKG.deb"
    dpkg-deb --info "dist/$PKG.deb" | sed -n "/Package:/,/Description:/p"
    chown -R '"$HOST_UID:$HOST_GID"' dist build 2>/dev/null || true
    echo
    echo "Built dist/$PKG.deb"
  '
