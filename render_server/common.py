# -*- coding: utf-8 -*-
"""সব স্ক্রিপ্টের সাধারণ সাহায্যকারী।"""
from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path


def blender_command(exe: str) -> str:
    """orchestrate.py-র --blender আর্গুমেন্ট। GitHub Runner-এ GUI নেই, তাই সম্ভব হলে xvfb (ভার্চুয়াল ডিসপ্লে) দিয়ে চালানো
    হয় যাতে Eevee-র OpenGL সফটওয়্যার-মোডে চেষ্টা করা যায়। Cycles CPU-র জন্য এটা ক্ষতিকর নয়।"""
    exe = str(exe)
    if os.getenv("NO_XVFB") != "1" and shutil.which("xvfb-run"):
        return "xvfb-run -a -s " + shlex.quote("-screen 0 1280x1024x24") + " " + shlex.quote(exe)
    return shlex.quote(exe)


def import_orchestrate(package: Path):
    """প্যাকেজের ভেতরের runtime/orchestrate.py import (Private repo থেকে আসা একই রেন্ডার লজিক; Test ও Main দুটোতেই এক)।"""
    runtime = str(Path(package) / "runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import orchestrate  # type: ignore
    return orchestrate
