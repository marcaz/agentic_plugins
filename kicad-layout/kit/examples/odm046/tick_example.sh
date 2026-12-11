#!/usr/bin/env bash
# One monitor tick for the running 6L pass: pack the live journal, rebuild page+data, stage files.
K=/home/claude/kit/kicad_layout_kit; P=/home/claude/proj; SP=/tmp/claude-0/-home-claude/ca39b68b-56c3-5719-8078-8b73bde5c0a4/scratchpad/monitor
cd $P
python3 $K/journal_pack.py six/s2.jsonl mon2 --id route6 --label "6L route pass" --board six/s1t.kicad_pcb --backdrop-step p2_fanout6 --note "Full-board routing on 6 layers, recorded live" 2>/dev/null | grep '^{'
$K/publish_live.sh six/s2.log mon2 mon2/config.json $SP/odm046_layers.html >/dev/null
mkdir -p $SP/replay/route6; cp mon2/replay/route6/* $SP/replay/route6/
cat mon2/data/live.json; echo
cd $SP; (ls replay/route6 | sed 's#^#replay/route6/#'; echo data.json) | python3 -c "import sys,json;print('FILES',json.dumps([{'path':l.strip()} for l in sys.stdin]))"
pgrep -f "py_router/route.py" >/dev/null && echo RUNNING || echo FINISHED
