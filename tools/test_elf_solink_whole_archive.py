#!/usr/bin/env python3
"""Tests for the ELF sealed-shared target's monolith inclusion (M161 regression).

Chromium build.git cb0623285d stopped wrapping solink {{inputs}} in --whole-archive.
With that toolchain the V8 monolith is linked like an ordinary static lib, nothing
references V8, and libv8.so ends up with zero exports ("AUDIT FAIL - no exported
symbols"). build-v8.py now detects the toolchain behaviour and, only when the wrap is
gone, force-includes the monolith itself. Doubling up on a wrapping toolchain would
duplicate every member (CI run 26961155381), so both directions are pinned here.

Runs two ways, no third-party deps required:
    python3 -m pytest tools/test_elf_solink_whole_archive.py
    python3 tools/test_elf_solink_whole_archive.py
"""
import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Verbatim solink rule lines from build.git 0e7665318a (V8 15.1 / M160, wraps) and
# 6a49cd05aa (V8 M161, does not wrap).
OLD_TOOLCHAIN = '''
      rspfile_content = "-Wl,--whole-archive {{inputs}} {{solibs}} -Wl,--no-whole-archive {{libs}}"
      whole_archive_flag = "-Wl,--whole-archive"
      rspfile_content = "$whole_archive_flag {{inputs}} {{solibs}} $no_whole_archive_flag {{libs}} {{rlibs}}"
'''
NEW_TOOLCHAIN = '''
      rspfile_content =
          "$start_group_flag {{inputs}} $end_group_flag {{solibs}} {{libs}}"
      # -soname flag is not available on aix ld
'''
EXPLICIT = '"-Wl,--whole-archive"'


def _mod():
    spec = importlib.util.spec_from_file_location("build_v8", REPO_ROOT / "build-v8.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_detects_wrapping_toolchain():
    assert _mod().solink_wraps_whole_archive(OLD_TOOLCHAIN)


def test_detects_non_wrapping_toolchain():
    assert not _mod().solink_wraps_whole_archive(NEW_TOOLCHAIN)


def test_wrapping_toolchain_gets_no_explicit_whole_archive():
    gn = _mod().seal_target_gn(True)
    assert EXPLICIT not in gn
    assert "@ELF_MONOLITH_LDFLAGS@" not in gn
    assert '"-Wl,-soname,libv8.so"' in gn


def test_non_wrapping_toolchain_force_includes_monolith():
    gn = _mod().seal_target_gn(False)
    assert "@ELF_MONOLITH_LDFLAGS@" not in gn
    i = gn.index(EXPLICIT)
    j = gn.index('"-Wl,--no-whole-archive"')
    assert i < gn.index("libv8_monolith.a", i) < j
    # lives in the ELF branch only: the Mach-O/PE branches keep their own mechanisms
    assert gn.index("-force_load") < gn.index("/WHOLEARCHIVE") < i
    assert gn.count(EXPLICIT) == 1


def _run_standalone():
    failures = 0
    for k, t in sorted(globals().items()):
        if not k.startswith("test_"):
            continue
        try:
            t()
            print(f"  PASS {k}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {k}: {e}")
    if failures:
        sys.exit(1)
    print("RESULT: all ELF solink whole-archive tests passed")


if __name__ == "__main__":
    _run_standalone()
