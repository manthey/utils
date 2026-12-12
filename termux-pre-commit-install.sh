#!/data/data/com.termux/files/usr/bin/bash
#
# termux-pre-commit-install.sh
#
# Prepare a fresh Termux environment so this repo's pre-commit setup works.
#
# Why this exists: some hooks install prebuilt binaries from PyPI wheels
# (ruff, hadolint). PyPI publishes no wheels compatible with Termux's Python
# (Android/bionic), so pre-commit cannot build those hook environments on
# Termux. Instead of working around that, this script makes pre-commit skip
# those hooks on Termux by persisting SKIP in the shell rc files. pre-commit
# does not install environments for skipped hooks. Other machines are
# unaffected and still run every hook.
#
# What it does (idempotent, safe to re-run):
#   1. pkg-install python, python-pip, git (only what is missing)
#   2. pip-install pre-commit
#   3. persist SKIP=<hooks> in $PREFIX/etc/bash.bashrc (Termux's bash reads
#      it at login, not ~/.bashrc) and ~/.zshrc if it exists, appending to
#      any SKIP value already set
#   4. run "pre-commit install" when the cwd is a git repo with pre-commit
#      config
#
# Usage:
#   ./termux-pre-commit-install.sh [options]
# Options:
#   --config PATH          pre-commit config used to decide whether to run
#                          "pre-commit install" (default: .pre-commit-config.yaml)
#   --no-hook-install      do not run "pre-commit install"
#   --skip-update          do not run "pkg update" first
#
# Note: the first "pre-commit run" afterwards still clones hook repositories
# and builds their environments (one-time, cached in ~/.cache/pre-commit).

set -euo pipefail

SKIP_HOOKS="ruff,hadolint"
CONFIG=".pre-commit-config.yaml"
HOOK_INSTALL=1
PKG_UPDATE=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG="${2:?missing value}"; shift 2 ;;
    --no-hook-install) HOOK_INSTALL=0; shift ;;
    --skip-update) PKG_UPDATE=0; shift ;;
    -h|--help) grep '^#' "$0" | tail -n +2 | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

if [[ "${PREFIX:-}" != *com.termux* ]]; then
  echo "error: this script must run inside Termux (PREFIX=${PREFIX:-unset})" >&2
  exit 1
fi

echo "==> installing pkg dependencies (missing only)"
if [[ $PKG_UPDATE -eq 1 ]]; then
  pkg update -y >/dev/null 2>&1 || echo "    pkg update failed, continuing" >&2
fi
for p in python python-pip git; do
  if ! dpkg -s "$p" >/dev/null 2>&1; then
    echo "    pkg install $p"
    pkg install -y "$p"
  fi
done

echo "==> pip-installing pre-commit"
python -m pip install -q pre-commit
echo "    $(pre-commit --version)"

echo "==> persisting SKIP=$SKIP_HOOKS"
marker='# termux: skip pre-commit hooks without Android wheels'
line="export SKIP=\"\${SKIP:+\$SKIP,}$SKIP_HOOKS\""
[[ -f $PREFIX/etc/bash.bashrc ]] || : > "$PREFIX/etc/bash.bashrc"
for rc in "$PREFIX/etc/bash.bashrc" "$HOME/.zshrc"; do
  [[ -f $rc ]] || continue
  if grep -qF "$marker" "$rc"; then
    echo "    already present in $rc"
  else
    printf '\n%s\n%s\n' "$marker" "$line" >> "$rc"
    echo "    added to $rc"
  fi
done
export SKIP="${SKIP:+$SKIP,}$SKIP_HOOKS"

if [[ $HOOK_INSTALL -eq 1 && -f $CONFIG && -d .git ]]; then
  echo "==> running pre-commit install"
  pre-commit install
fi

echo "==> done. pre-commit will skip: $SKIP"
echo "    open a new shell (or run: export SKIP=\"$SKIP\") so commits"
echo "    pick it up, then run 'pre-commit run -a' (first run clones hook"
echo "    repos and may take a few minutes)."
