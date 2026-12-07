#!/usr/bin/env python3
"""Print the encoder and quality a title should encode with, for the driver.

    smeltr encoder "Warfare (2025)"   ->   vt_h265_10bit 60 2160p
    smeltr encoder "Timecop (1994)"   ->   x265_10bit 16 2160p
    smeltr encoder "Heat (1995)" 1080p ->  vt_h265_10bit 65 1080p

The tier is the title's own (core.tier_of_title) unless one is given. It
changes the no-override default, and it is the third token: the resolution
tag the driver puts in the output name ("<folder> 1080p HEVC.mkv").

One line on stdout, always exactly three tokens, always exit 0 on a readable
title. The driver captures this with $(...) inside start_encode(); a crash or
a chatty stdout here becomes HandBrake flags, so this stays as small as it
looks. Every failure path inside core.encoder_for() already answers the x265
default -- this wrapper adds nothing but the print.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline import core


def main() -> int:
    if len(sys.argv) not in (2, 3):
        print("usage: smeltr encoder <folder> [4k|1080p]", file=sys.stderr)
        return 2
    title = sys.argv[1]
    tier = sys.argv[2] if len(sys.argv) == 3 else core.tier_of_title(title)
    enc, q = core.encoder_for(title, tier)
    print(f"{enc} {q} {core.OUTPUT_TAGS[tier]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
