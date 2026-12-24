#!/bin/bash
# Double-click to start MixCrate and open it in the browser. Close this window to stop it.
cd "$(dirname "$0")" || exit 1
for py in .venv "$HOME/.venvs/$(basename "$PWD")"; do
  [ -x "$py/bin/mixcrate" ] && exec "$py/bin/mixcrate" web --open
done
exec mixcrate web --open
