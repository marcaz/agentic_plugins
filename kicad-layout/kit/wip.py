#!/usr/bin/env python3
"""Write a zone-refilled work-in-progress copy of a board (+ its .kicad_pro) for viewing in KiCad.
Usage: python3 wip.py BOARD OUT_BOARD"""
import pcbnew, sys, os, shutil
src, dst = sys.argv[1], sys.argv[2]
b = pcbnew.LoadBoard(src); pcbnew.ZONE_FILLER(b).Fill(b.Zones()); pcbnew.SaveBoard(dst, b)
for ext in ('.kicad_pro', '.kicad_dru'):
    s = os.path.splitext(src)[0] + ext
    if os.path.exists(s): shutil.copy(s, os.path.splitext(dst)[0] + ext)
print(dst)
