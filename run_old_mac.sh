#!/usr/bin/env bash
set -euo pipefail
cd /Users/zohar.a/tender-bot
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/local/sbin

echo "=== Tender Bot Pipeline ==="
echo "  $(date)"
echo ""

echo "--- Scanner Phase ---"
python3 -u tender_bot.py --once 2>&1 || echo "Scanner finished (non-zero exit)"

echo ""
echo "--- Agent Phase ---"
python3 -u tender_agent.py --no-signup 2>&1 || echo "Agent finished (non-zero exit)"

echo ""
echo "--- LinkedIn Phase ---"
python3 -u tender_agent.py --linkedin 2>&1 || echo "LinkedIn finished (non-zero exit)"

echo ""
echo "=== Pipeline Complete ==="
