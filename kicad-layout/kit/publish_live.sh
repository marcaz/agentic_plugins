#!/usr/bin/env bash
# Rebuild the monitor page + data.json with live router progress. Usage: publish_live.sh ROUTE.log MON_DIR CONFIG OUT_HTML
K=$(dirname "$0"); python3 "$K/live_progress.py" "$1" > "$2/data/live.json" && python3 "$K/build_page.py" "$2" --config "$3" --out "$4" --live "$2/data/live.json"
