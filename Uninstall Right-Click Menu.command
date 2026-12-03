#!/bin/bash
# Double-click to take "Send to Phone" back out of Finder's right-click menu.
set -euo pipefail
WF="$HOME/Library/Services/Send to Phone.workflow"

if [ -d "$WF" ]; then
    rm -rf "$WF"
    /System/Library/CoreServices/pbs -update 2>/dev/null || true
    /System/Library/CoreServices/pbs -flush 2>/dev/null || true
    echo "Removed 'Send to Phone' from the right-click menu."
else
    echo "Nothing to remove (the right-click menu item isn't installed)."
fi
osascript -e 'display notification "Right-click menu removed" with title "Drawbridge"' >/dev/null 2>&1 || true

read -r -t 6 -p "(this window closes in 6s, or press Return) " _ || true
