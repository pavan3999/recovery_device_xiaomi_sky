#!/usr/bin/env python3
"""
Pull the Qualcomm audio HAL closure out of a stock ROM dump into a recovery tree.

Usage:
    python3 tools/fetch_audio_blobs.py <stock_dump> <recovery_root>

  <stock_dump>     directory that contains the stock "vendor" (and optionally
                   "vendor_dlkm") tree of the *same* firmware build as the
                   device, e.g. the output of unpacking the stock ROM / a
                   /vendor pull via adb.
  <recovery_root>  recovery/root of this device tree.

What it copies:
  * vendor/bin/hw/*audio*                    (HIDL 7.0 audio HAL + effect HAL)
  * vendor/etc/init/*audio*.rc
  * vendor/etc/audio/**                      (audio_policy_configuration.xml + friends)
  * vendor/etc/audio_effects*.xml
  * vendor/etc/mixer_paths*.xml
  * vendor/etc/acdbdata/**                   (ADIE/ACDB calibration - needed for real volume)
  * every shared library those binaries need, resolved through DT_NEEDED, from
    vendor/lib64 and vendor/lib64/hw.

It prints a size report at the end so you can see whether it still fits in
BOARD_RECOVERYIMAGE_PARTITION_SIZE.
"""

import os
import shutil
import struct
import sys

COPY_GLOBS = [
    ("vendor/bin/hw", ("audio",)),
    ("vendor/etc/init", ("audio",)),
    # substring match: mixer_paths_wcd937x.xml, audio_effects_sec.xml, ...
    ("vendor/etc", ("audio_effects", "mixer_paths", "audio_policy",
                    "audio_route", "acdb")),
]
COPY_TREES = [
    "vendor/etc/audio",
    "vendor/etc/acdbdata",
]

LIB_DIRS = ("vendor/lib64", "vendor/lib64/hw")


def elf_needed(path):
    """Return the DT_NEEDED sonames of an ELF file, or [] if it is not an ELF."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    if data[:4] != b"\x7fELF":
        return []
    is64 = data[4] == 2
    endian = "<" if data[5] == 1 else ">"
    try:
        if is64:
            e_shoff, = struct.unpack_from(endian + "Q", data, 0x28)
            e_shentsize, e_shnum = struct.unpack_from(endian + "HH", data, 0x3A)
            sh = []
            for i in range(e_shnum):
                off = e_shoff + i * e_shentsize
                sh.append(struct.unpack_from(endian + "IIQQQQIIQQ", data, off))
            for s in sh:
                if s[1] != 6:  # SHT_DYNAMIC
                    continue
                strtab = sh[s[6]]
                stroff = strtab[4]
                for j in range(s[5] // 16):
                    tag, val = struct.unpack_from(endian + "qQ", data, s[4] + j * 16)
                    if tag == 1:  # DT_NEEDED
                        end = data.index(b"\0", stroff + val)
                        yield data[stroff + val:end].decode()
        else:
            e_shoff, = struct.unpack_from(endian + "I", data, 0x20)
            e_shentsize, e_shnum = struct.unpack_from(endian + "HH", data, 0x2E)
            sh = []
            for i in range(e_shnum):
                off = e_shoff + i * e_shentsize
                sh.append(struct.unpack_from(endian + "IIIIIIIIII", data, off))
            for s in sh:
                if s[1] != 6:
                    continue
                strtab = sh[s[6]]
                stroff = strtab[4]
                for j in range(s[5] // 8):
                    tag, val = struct.unpack_from(endian + "iI", data, s[4] + j * 8)
                    if tag == 1:
                        end = data.index(b"\0", stroff + val)
                        yield data[stroff + val:end].decode()
    except (struct.error, IndexError, ValueError):
        return


def copy_file(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst):
        os.remove(dst)
    if os.path.islink(src):
        os.symlink(os.readlink(src), dst)
    else:
        shutil.copy2(src, dst)
    return os.path.getsize(src) if os.path.exists(src) else 0


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    stock, root = sys.argv[1], sys.argv[2]
    if not os.path.isdir(os.path.join(stock, "vendor")):
        print("error: %s has no vendor/ directory" % stock)
        return 1

    copied, missing, total = [], set(), 0

    def take(rel):
        nonlocal total
        src = os.path.join(stock, rel)
        if not os.path.exists(src):
            return False
        total += copy_file(src, os.path.join(root, rel))
        copied.append(rel)
        return True

    # 1. binaries and configs
    for rel_dir, needles in COPY_GLOBS:
        d = os.path.join(stock, rel_dir)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            src = os.path.join(stock, rel_dir, name)
            if not (os.path.isfile(src) or os.path.islink(src)):
                continue        # e.g. the acdbdata/ directory itself
            if any(n in name for n in needles):
                take(os.path.join(rel_dir, name))

    for tree in COPY_TREES:
        d = os.path.join(stock, tree)
        if not os.path.isdir(d):
            continue
        for dirpath, _, files in os.walk(d):
            for name in files:
                rel = os.path.relpath(os.path.join(dirpath, name), stock)
                take(rel)

    # 2. ELF dependency closure over the vendor library directories
    queue = [r for r in copied if "/bin/" in r or r.endswith(".so")]
    seen = set(queue)
    while queue:
        rel = queue.pop()
        for soname in elf_needed(os.path.join(root, rel)):
            if soname in seen:
                continue
            seen.add(soname)
            for libdir in LIB_DIRS:
                cand = os.path.join(libdir, soname)
                if os.path.exists(os.path.join(stock, cand)):
                    take(cand)
                    queue.append(cand)
                    break
            else:
                missing.add(soname)

    # 3. the audio related build.prop lines the HAL expects
    props = []
    for rel in ("vendor/build.prop", "vendor/odm/etc/build.prop",
                "vendor/odm/build.prop"):
        p = os.path.join(stock, rel)
        if not os.path.isfile(p):
            continue
        try:
            f = open(p, errors="replace")
        except OSError as e:
            # e.g. /vendor/odm pulled without root: not fatal, vendor/build.prop
            # already carries the interesting lines
            print("  ! skipped %s (%s)" % (rel, e.strerror or e))
            continue
        with f:
            for line in f:
                low = line.lower()
                if line.startswith("#") or "=" not in line:
                    continue
                if any(k in low for k in ("audio", "sound", "acdb", "spkr")):
                    props.append(line.rstrip())

    # 4. report
    for rel in sorted(copied):
        print("  + %s" % rel)
    if props:
        print("\nprops the stock HAL reads - paste the ones you are missing "
              "into vendor.prop:")
        for line in sorted(set(props)):
            print("  %s" % line)
    print("\n%d files, %.1f MiB" % (len(copied), total / (1024 * 1024)))
    if missing:
        print("\nnot in the stock vendor tree (assumed to come from the system "
              "image, check that recovery ships them):")
        for soname in sorted(missing):
            print("  ? %s" % soname)
    print("\nNow check the budget: BOARD_RECOVERYIMAGE_PARTITION_SIZE is 100 MiB "
          "for sky, and the recovery ramdisk is compressed - keep an eye on "
          "`du -sh recovery/root`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
