#!/usr/bin/env bash
set -euo pipefail
cd /Users/zolotel/tender-bot
export PATH=/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin:$PATH

echo "=== Tender Bot Pipeline ==="
echo "  $(date)"
echo ""

# Step 1: Run scanner (tender_bot.py)
echo "--- Scanner Phase ---"
python3 -u tender_bot.py --once 2>&1 || echo "Scanner finished (non-zero exit)"

# Step 2: Run agent (email + forms + portal signup)
echo ""
echo "--- Agent Phase ---"
python3 -u tender_agent.py 2>&1 || echo "Agent finished (non-zero exit)"

# Step 3: Run LinkedIn discovery + outreach
echo ""
echo "--- LinkedIn Phase ---"
# Use --no-send for first run to review, remove once ready to send
python3 -u tender_agent.py --linkedin 2>&1 || echo "LinkedIn finished (non-zero exit)"

echo ""
echo "=== Pipeline Complete ==="
