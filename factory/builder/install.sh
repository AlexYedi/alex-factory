#!/bin/bash
# One-time (and re-runnable) install of the M3 builder on the mini. Alex runs it:
#
#   cd <alex-factory checkout at the merged commit>
#   sudo bash factory/builder/install.sh
#
# What it does, and nothing else:
#   1. /usr/local/factory/{bin,etc,libexec}, root-owned: the wrapper, its settings,
#      the repo build notes and a pinned copy of Alex's current claude, its whole app bundle when it
#      ships as one (re-run to update it). The pinned claude must start.
#   2. ~claugemdex becomes root:staff 750. runs/ is Alex's (exports, readable by
#      the builder); work/ is the builder's own scratch (700).
#   3. /etc/sudoers.d/factory-builder, the one line, checked with visudo first.
#   4. A smoke test through sudo as Alex: an empty request must be refused by the
#      wrapper, and any argument must be refused by sudo.
set -euo pipefail

BUILDER=claugemdex
DISPATCHER=sameoldexpressions
ROOT=/usr/local/factory
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # the factory/ folder

die() { echo "install: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run with sudo"
[ "${SUDO_USER:-}" = "$DISPATCHER" ] || die "run with sudo from $DISPATCHER's account"
id "$BUILDER" >/dev/null 2>&1 || die "user $BUILDER does not exist"
if dseditgroup -o checkmember -m "$BUILDER" admin >/dev/null 2>&1; then
  die "$BUILDER is an admin; it must be a standard user"
fi
CLAUDE_REAL="$(readlink -f "/Users/$DISPATCHER/.local/bin/claude")"
[ -f "$CLAUDE_REAL" ] || die "no claude binary at /Users/$DISPATCHER/.local/bin/claude"
git -C "$SRC/.." diff --quiet HEAD -- factory || die "uncommitted changes under factory/; install only reviewed code"

echo "install: from $SRC at $(git -C "$SRC/.." rev-parse --short HEAD)"
install -d -o root -g wheel -m 755 "$ROOT" "$ROOT/bin" "$ROOT/etc" "$ROOT/libexec"
install -o root -g wheel -m 755 "$SRC/factory_build.py" "$ROOT/bin/factory-build"
install -o root -g wheel -m 644 "$SRC/builder/builder-settings.json" "$ROOT/etc/builder-settings.json"
# Build notes (design §6): one file per repo, at most 4 KB, added to the builder's prompt. Replaced as a set.
rm -rf "$ROOT/etc/build-notes.new"
install -d -o root -g wheel -m 755 "$ROOT/etc/build-notes.new"
for f in "$SRC"/build-notes/*.md; do
  [ -e "$f" ] || continue
  [ "$(wc -c <"$f")" -le 4096 ] || die "$(basename "$f") is over 4 KB"
  install -o root -g wheel -m 644 "$f" "$ROOT/etc/build-notes.new/$(basename "$f")"
done
# Swap in by rename: a build starting now sees the old set or the new one, except in the moment between two renames.
rm -rf "$ROOT/etc/build-notes.old"
[ -d "$ROOT/etc/build-notes" ] && mv "$ROOT/etc/build-notes" "$ROOT/etc/build-notes.old"
mv "$ROOT/etc/build-notes.new" "$ROOT/etc/build-notes"
rm -rf "$ROOT/etc/build-notes.old"
# claude 2.1.35x ships as a signed app bundle whose signature covers its
# Info.plist: a bare copy of the binary is killed at launch. Copy the whole
# bundle and point a root-owned link at its executable. Older flat binaries are
# copied as they are.
case "$CLAUDE_REAL" in
  *.app/Contents/MacOS/claude)
    APP="${CLAUDE_REAL%/Contents/MacOS/claude}"
    rm -rf "$ROOT/libexec/claude.app.new"
    ditto "$APP" "$ROOT/libexec/claude.app.new"
    chown -R root:wheel "$ROOT/libexec/claude.app.new"
    chmod -R go-w "$ROOT/libexec/claude.app.new"
    codesign -v "$ROOT/libexec/claude.app.new" || die "copied claude bundle fails its signature check"
    rm -rf "$ROOT/libexec/claude.app"
    mv "$ROOT/libexec/claude.app.new" "$ROOT/libexec/claude.app"
    rm -f "$ROOT/libexec/claude"
    ln -s claude.app/Contents/MacOS/claude "$ROOT/libexec/claude"
    chown -h root:wheel "$ROOT/libexec/claude"
    ;;
  *)
    rm -rf "$ROOT/libexec/claude.app"
    rm -f "$ROOT/libexec/claude"
    install -o root -g wheel -m 755 "$CLAUDE_REAL" "$ROOT/libexec/claude"
    ;;
esac
CLAUDE_VERSION="$("$ROOT/libexec/claude" --version 2>/dev/null | head -1 || true)"
[ -n "$CLAUDE_VERSION" ] || die "the pinned claude does not run"
echo "install: claude $CLAUDE_VERSION pinned at $ROOT/libexec/claude"

HOME_DIR="/Users/$BUILDER"
chown root:staff "$HOME_DIR"
chmod 750 "$HOME_DIR"
install -d -o "$DISPATCHER" -g staff -m 755 "$HOME_DIR/runs"
install -d -o "$BUILDER" -g staff -m 700 "$HOME_DIR/work"

TMP_SUDOERS="$(mktemp)"
trap 'rm -f "$TMP_SUDOERS"' EXIT
cp "$SRC/builder/sudoers" "$TMP_SUDOERS"
visudo -cf "$TMP_SUDOERS" >/dev/null || die "sudoers file failed visudo"
install -o root -g wheel -m 440 "$TMP_SUDOERS" /etc/sudoers.d/factory-builder
visudo -c >/dev/null || { rm -f /etc/sudoers.d/factory-builder; die "full sudoers check failed; rule removed"; }

echo "install: smoke test"
OUT="$(sudo -u "$DISPATCHER" sudo -H -n -u "$BUILDER" "$ROOT/bin/factory-build" </dev/null || true)"
echo "$OUT" | grep -q '"request is not JSON"' || die "wrapper did not answer as expected: $OUT"
if sudo -u "$DISPATCHER" sudo -H -n -u "$BUILDER" "$ROOT/bin/factory-build" --x </dev/null >/dev/null 2>&1; then
  die "sudo accepted an argument; the sudoers rule is too wide"
fi
echo "install: done. The wrapper runs as $BUILDER through sudo, and arguments are refused."
