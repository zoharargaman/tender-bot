#!/usr/bin/env bash
set -euo pipefail
cd /bin
export PATH=/usr/local/bin:/usr/bin:/bin:/Users/zolotel/.opencode/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/System/Cryptexes/App/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin:/var/run/com.apple.security.cryptexd/codex.system/bootstrap/usr/local/bin:/var/run/com.apple.security.cryptexd/codex.system/bootstrap/usr/bin:/var/run/com.apple.security.cryptexd/codex.system/bootstrap/usr/appleinternal/bin:/opt/X11/bin://Applications/Topaz Gigapixel AI.app/Contents/Resources/bin://Applications/Topaz Photo AI.app/Contents/Resources/bin:/Users/zolotel/.cargo/bin:/Users/zolotel/.lmstudio/bin
exec python3 -u tender_bot.py --once
