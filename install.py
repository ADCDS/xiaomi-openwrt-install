#!/usr/bin/env python3
"""Install a profile-selected OpenWrt image on supported Xiaomi hardware.

The route, and why it is this one
--------------------------------
For the enabled profile, the probe established that stock partitions NAND as a real
A/B pair -- `rootfs` and `rootfs_1`, 30 MiB each, each a complete UBI holding
a `kernel` volume and a `ubi_rootfs` volume -- with a third 57.5 MiB `overlay`
UBI for data.  `bootargs` carries `ubi.mtd=<slot>` and `nvram
flag_last_success` selects which slot the bootloader boots.  Exactly one slot
is attached at runtime; **the other is idle and writable while the system
runs**.

That makes the risky step reversible.  Rather than reformatting the only
bootable system on the device, this writes the OpenWrt RAM initramfs into the
*idle* slot and points `flag_boot_rootfs` at it.  Stock stays byte-for-byte
intact in the slot it booted from, so a pivot that does not come up falls
back to a working stock system instead of leaving a brick.  Only once the RAM
system is up and talking does the sanctioned `sysupgrade` run, and that is
the step that finally overwrites everything.

    stage 1  pre-flight        nothing written
    stage 2  pivot             idle slot + nvram; running slot untouched
    stage 3  flash             sysupgrade from the RAM system; point of no return

Notes that cost something to learn
----------------------------------
* `fw_setenv` does not exist on stock.  `nvram` is the U-Boot environment --
  `0:APPSBLENV` decodes to exactly what `nvram show` prints -- so `nvram set`
  / `nvram commit` is the way to move the boot flags.
* `nvram flash_type` is the NAND part's device ID as the bootloader read it
  (`0x11` = ESMT F50D1G41LB, `0xbe` = Winbond W25N01KWZEIG, per the ID table
  in `0:APPSBL`).  It is the pre-flight NAND check: `dmesg` on a unit that has
  been up a while has already wrapped past the probe messages, and the two
  parts are indistinguishable by geometry.
* **`flag_last_success` selects the slot, not `flag_boot_rootfs`.**  Decoded
  from `miwifi_config_env` in `0:APPSBL`: the chooser (`0x4a922404`) reads
  `flag_last_success` as `os_idx`, overrides it only when that slot's own
  failure counter has passed 5, and the caller writes `flag_boot_rootfs` back
  afterwards to *record* the choice.  `os_idx` 0 gives `ubi.mtd=rootfs`, 1
  gives `ubi.mtd=rootfs_1`.  Setting `flag_boot_rootfs` alone is a no-op.
* The `flag_try_sys{1,2}_failed` counters are the fallback budget, and the
  loader increments the chosen slot's counter *before* each attempt.  Zeroed
  at pivot time, the RAM system gets six tries before the loader returns to
  the slot stock is still in.  (OpenWrt's own `platform.sh` sets both to 8 at
  sysupgrade time, which trips the loader's "both failed" reset every boot and
  is how it pins itself to one system -- correct once OpenWrt is the only
  system, but it would disarm the safety net here.)
* `kexec` is absent from the stock kernel, so there is no zero-write
  rehearsal; the idle slot is the substitute.

Usage:
    python3 install.py
    python3 install.py --dry-run
    python3 install.py --verify-only /path/to/resume.json --verify-interface IFACE

v1.x only: `install.py standard` / `install.py nss` pick the no-NSS/NSS
build. v2.x and later publish a single image and ignore this.
"""

import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time

import chain
import channel
import devices
import dtbread
import hostnet
import macnet
import i18n
import release
import ubiparse
import winssh
from chain import ChainError, log
from i18n import t

IMAGE_FLAVOURS = {"standard": "default", "nss": "nss"}

# Written to /tmp by the operator and run detached: a NAND write must not die
# with the shell channel. The status file is what the driver polls.
FLASH_SCRIPT = """\
#!/bin/sh
if ! mkdir /tmp/rd03v2_flash.lock 2>/dev/null; then
    echo fail:locked > /tmp/rd03v2_flash.status
    exit 1
fi
echo $$ > /tmp/rd03v2_flash.lock/pid
trap 'rm -rf /tmp/rd03v2_flash.lock' EXIT
exec >/tmp/rd03v2_flash.log 2>&1
echo running > /tmp/rd03v2_flash.status
ubiformat /dev/mtd{target} -f {image} -y
rc=$?
sync
if [ $rc = 0 ]; then echo done > /tmp/rd03v2_flash.status
else echo "fail:$rc" > /tmp/rd03v2_flash.status; fi
"""

# How to get the write off the command channel so it cannot die with a socket.
#
# `start-stop-daemon -S` means "start unless a matching process is found", and
# it matches on the -x binary: pointing it at /bin/sh finds our own channel
# shell, prints "/bin/sh is already running" and exits 1 without starting
# anything. Naming the script as the executable is what makes the match
# unique. The fallbacks are there because which of these a vendor BusyBox
# actually implements is not knowable in advance.
DETACH_STRATEGIES = [
    ("start-stop-daemon", "start-stop-daemon -S -b -x /tmp/flash.sh"),
    ("setsid", "setsid /tmp/flash.sh </dev/null >/dev/null 2>&1 &"),
    ("nohup", "nohup /tmp/flash.sh </dev/null >/dev/null 2>&1 &"),
]


class Abort(Exception):
    pass


class RouterNotFound(Abort):
    """The rebooted router never answered where it was looked for. On a
    wired install the usual cause is the cable, so the hint asks about it."""


def confirm(question, assume_yes):
    if assume_yes:
        log(t("[?] {question} -- assumed yes (--yes)", question=question))
        return
    try:
        if input(t("[?] {question} [type YES to continue] ",
                   question=question)).strip() != "YES":
            raise Abort(t("declined"))
    except (EOFError, KeyboardInterrupt):
        raise Abort(t("declined"))


# ---- stage 1: pre-flight ----------------------------------------------------


def parse_mtd(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"mtd(\d+):\s+([0-9a-f]+)\s+([0-9a-f]+)\s+\"([^\"]+)\"", line.strip())
        if m:
            out[m.group(4)] = {"index": int(m.group(1)), "size": int(m.group(2), 16),
                               "erasesize": int(m.group(3), 16)}
    return out


def nvram_get(ch, key):
    rc, out = ch.run(f"nvram get {key}", quiet=True)
    return out.strip() if rc == 0 else ""


ISSUE7 = "https://github.com/ADCDS/xiaomi-openwrt-install/issues/7"
# The opt-in for a unit whose NAND runs 8-bit ECC (issue #7). Kept explicit
# until one such unit has installed a release and booted it.
ECC_OPT_IN = "--allow-untested-8bit-nand"
NAND_GEOMETRY_QUERY = (
    "for f in ecc_strength oobsize writesize; do "
    "printf '%s %s\\n' \"$f\" \"$(cat /sys/class/mtd/mtd0/$f 2>/dev/null)\"; done")


class NandUnreadable(Abort):
    """The release cannot read this unit's NAND; no rerun or flag changes that."""


class NeedsOptIn(Abort):
    """An untested case the operator has to ask for explicitly; the message
    says how, so no generic continuation is printed after it."""


def nand_geometry(run):
    """The boot NAND's ECC strength, OOB size and page size, as the running
    kernel reports them in sysfs. `run(cmd) -> (rc, output)`. A value it does
    not report is left out."""
    _rc, out = run(NAND_GEOMETRY_QUERY)
    values = {}
    for line in out.splitlines():
        parts = line.split()
        if (len(parts) == 2 and parts[0] in ("ecc_strength", "oobsize", "writesize")
                and parts[1].isdigit()):
            values[parts[0]] = int(parts[1])
    return values


def stock_nand_geometry(ch):
    return nand_geometry(lambda cmd: ch.run(cmd, quiet=True))


def nand_needs_8bit(geometry):
    """Whether stock runs this chip with 8-bit ECC, or None when unknown.

    The stock bootloader takes the ECC from its own chip table, and in it the
    8-bit parts are exactly those with a 128-byte spare area (4-bit: 64). So a
    spare area of 80 bytes or more, the least an 8-bit layout needs, means
    8-bit whoever reports it, and a kernel that runs 8-bit says so directly.
    """
    oob, strength = geometry.get("oobsize"), geometry.get("ecc_strength")
    if oob is None and strength is None:
        return None
    return (oob is not None and oob >= 80) or strength == 8


def _nand_8bit_unit(geometry):
    oob = geometry.get("oobsize")
    return (f"this unit's NAND has a {oob}-byte spare area, which stock runs "
            "with 8-bit ECC" if oob else "stock runs this unit's NAND with 8-bit ECC")


def require_installable_nand(geometry, rel, images, allow_8bit, facts):
    """Pre-flight: refuse a unit whose NAND stock runs with 8-bit ECC, unless
    the release reads it and the operator opted in (issue #7).

    Stock writes such a unit's whole flash with 8-bit codewords. A release
    whose device tree forces 4-bit gets an uncorrectable error on every
    written page, and the kernel it installs is in a layout the unit's own
    bootloader cannot read; no flag lets that through. A release that leaves
    the strength to the driver follows the chip, but no 8-bit unit has
    installed one yet, so that takes ECC_OPT_IN. The flash_type checked above
    does not show any of this. When stock reports nothing, the flash stage
    decides from the RAM system's own reading.
    """
    facts["nand_ecc_strength"] = geometry.get("ecc_strength")
    facts["nand_oobsize"] = geometry.get("oobsize")
    need8 = nand_needs_8bit(geometry)
    if need8 is None:
        log("[1] NAND ECC: stock reports neither ECC strength nor spare area; "
            "the flash stage will decide from the RAM system")
        return
    log(f"[1] NAND ECC: stock runs {geometry.get('ecc_strength', '?')}-bit ECC "
        f"(page {geometry.get('writesize', '?')}+{geometry.get('oobsize', '?')} B)")
    if not need8:
        return
    tag = getattr(rel, "tag", "this release")
    try:
        forced = dtbread.release_nand_ecc(images)
    except (dtbread.DtbError, OSError) as exc:
        raise NandUnreadable(
            f"{_nand_8bit_unit(geometry)}, and {tag}'s device tree cannot be "
            f"read to tell whether it does too ({exc}). Refusing. Nothing has "
            f"been written to the firmware slots. See {ISSUE7}")
    facts["release_nand_ecc"] = forced
    if forced is not None and forced != 8:
        raise NandUnreadable(
            f"{_nand_8bit_unit(geometry)}. {tag}'s device tree forces "
            f"{forced}-bit ECC, so it cannot read this unit's flash, and the "
            f"system it installs would not boot. {ECC_OPT_IN} does not change "
            "that: this unit needs a release whose ECC follows the chip "
            f"(v2.1.4 or later). Nothing has been written to the firmware "
            f"slots. See {ISSUE7}")
    if not allow_8bit:
        raise NeedsOptIn(
            f"{_nand_8bit_unit(geometry)}. {tag} follows the chip and should "
            "run it with 8-bit too, but no unit like this has installed a "
            "release yet. If its bootloader cannot read what OpenWrt writes, "
            "the router will not boot, and only Xiaomi's TFTP recovery or a "
            f"UART adapter brings it back. To go ahead anyway, pass "
            f"{ECC_OPT_IN}. Nothing has been written to the firmware slots. "
            f"See {ISSUE7}")
    log(f"[1] NAND ECC: 8-bit unit, and {tag} follows the chip. Going ahead "
        f"because of {ECC_OPT_IN}: no unit like this has installed a release "
        "before.")


def opt_in_continuation(manifest_path, stage="all"):
    """How to continue a run that stopped in pre-flight for want of ECC_OPT_IN.

    The trigger is one-shot and pre-flight runs over the root shell it gave,
    so a new run would need a factory reset first; resuming this one with
    --skip-exploit reuses that shell (the manifest records its callback).
    """
    stage_args = ("--stage", stage) if stage and stage != "all" else ()
    return rerun_command("--resume-manifest", manifest_path, *stage_args,
                         "--skip-exploit", ECC_OPT_IN)


def remember_opt_in(resume, manifest_path, allow_8bit):
    """Keep an opt-in given on a resumed run, so a later stage keeps it too."""
    if resume and allow_8bit and not resume.get("allow_untested_8bit_nand"):
        return update_resume_fields(manifest_path, allow_untested_8bit_nand=True)
    return resume


def require_flashable_nand(geometry, rel, images, allow_8bit, manifest_path=None):
    """Flash stage: the same rule, read from the RAM system, which is the
    release's own kernel, plus the device tree of the image sysupgrade is about
    to write (a separately booted RAM system may come from another release).
    A spare area of 80 bytes or more means an 8-bit unit whatever strength this
    kernel picked. Missing values fail closed, since sysupgrade comes next."""
    tag = getattr(rel, "tag", "this release")
    strength, oob = geometry.get("ecc_strength"), geometry.get("oobsize")
    if strength is None or oob is None:
        raise Abort("could not read the NAND's ECC strength and spare area "
                    f"from the RAM system (/sys/class/mtd/mtd0: {geometry}) -- "
                    "refusing before sysupgrade")
    log(f"[3] NAND ECC: the RAM system runs {strength}-bit ECC "
        f"(page {geometry.get('writesize', '?')}+{oob} B)")
    if not nand_needs_8bit(geometry):
        return
    if strength != 8:
        raise NandUnreadable(
            f"{_nand_8bit_unit(geometry)}, but the RAM system reads it with "
            f"{strength}-bit: {tag} cannot read this unit's flash, and "
            "sysupgrade would write a layout its bootloader cannot read. "
            "Refusing before sysupgrade. Write nothing from this RAM system. "
            "If it was reached from stock, power-cycling it should return the "
            "router to stock after about six boots (never observed on "
            "hardware); then start a new run with a release whose ECC follows "
            f"the chip (v2.1.4 or later). See {ISSUE7}")
    try:
        if "sysupgrade" not in images:
            raise dtbread.DtbError("no sysupgrade image selected")
        forced = dtbread.release_nand_ecc({"sysupgrade": images["sysupgrade"]})
    except (dtbread.DtbError, OSError) as exc:
        raise NandUnreadable(
            f"{_nand_8bit_unit(geometry)}, and the device tree of the image "
            f"sysupgrade would write cannot be read ({exc}). Refusing before "
            f"sysupgrade. See {ISSUE7}")
    if forced is not None and forced != 8:
        raise NandUnreadable(
            f"{_nand_8bit_unit(geometry)}, and the RAM system runs it with "
            f"8-bit, but the image sysupgrade would write ({tag}) forces "
            f"{forced}-bit ECC: its bootloader could not read the kernel it "
            "installs. Refusing before sysupgrade; flash a release whose ECC "
            f"follows the chip (v2.1.4 or later). See {ISSUE7}")
    if not allow_8bit:
        try:
            resumable = (manifest_path and
                         load_resume_manifest(manifest_path).get("phase")
                         == "pivot-complete")
        except Abort:
            resumable = False
        how = (rerun_command("--stage", "flash", "--resume-manifest",
                             manifest_path, ECC_OPT_IN)
               if resumable else f"run the same command again with {ECC_OPT_IN}")
        raise NeedsOptIn(
            f"{_nand_8bit_unit(geometry)}, and the RAM system runs it with "
            "8-bit, as stock does. No unit like this has installed a release "
            "yet: if its bootloader cannot read what sysupgrade writes, the "
            "router will not boot, and only Xiaomi's TFTP recovery or a UART "
            "adapter brings it back. Nothing has been written by this stage. "
            f"To go ahead anyway: {how}")
    log(f"[3] NAND ECC: 8-bit unit, the RAM system runs 8-bit; going ahead "
        f"because of {ECC_OPT_IN}")


def preflight(ch, rel, images, assume_yes, profile, destdir=None,
              allow_8bit_nand=False):
    """Everything that must be true before a single byte is written."""
    facts = {}
    log(t("\n=== stage 1: pre-flight (nothing is written) ==="))

    if rel.profile.slug != profile.slug:
        raise Abort(f"release profile {rel.profile.slug!r} does not match "
                    f"selected device {profile.slug!r}")

    model = nvram_get(ch, "model")
    facts["model"] = model
    log(f"[1] nvram model = {model!r}")
    if model != profile.nvram_model:
        raise Abort(f"model {model!r} is not {profile.nvram_model} -- refusing")

    # NAND. The bootloader already identified the part and left the answer in
    # the environment, which beats dmesg: the ring buffer wraps, and ESMT and
    # Winbond are identical in geometry.
    raw_ft = nvram_get(ch, "flash_type")
    if not raw_ft.strip():
        raise Abort(
            "nvram has no flash_type. The bootloader writes it after probing "
            "the chip, so an empty one means this is not a layout this "
            "installer understands -- refusing rather than flashing blind.")
    ft = release.normalise_flash_type(raw_ft)
    part = profile.flash_types.get(ft)
    facts["flash_type"] = ft
    facts["nand"] = part
    log(f"[1] nvram flash_type = 0x{ft} -> {part or 'UNKNOWN PART'}")
    # The release's own nand-support.txt is keyed on this same byte and is
    # generated from the kernel that was actually built, so it -- not the table
    # here -- is the authority when the release ships one. The local table only
    # has to put a name to the byte for the log.
    ok, why = release.check_nand(rel, part, destdir, flash_type=ft)
    log(f"[1] NAND gate: {'PASS' if ok else 'REFUSE'} -- {why}")
    if not ok:
        raise Abort(why)
    require_installable_nand(stock_nand_geometry(ch), rel, images,
                             allow_8bit_nand, facts)

    # Partition map and which slot we are running from.
    rc, mtdtext = ch.run("cat /proc/mtd", quiet=True)
    mtd = parse_mtd(mtdtext)
    facts["mtd"] = mtd
    missing = [p for p in profile.required_stock_partitions if p not in mtd]
    if missing:
        raise Abort(f"stock partition map is missing {missing} -- not a layout "
                    "this installer understands")
    slots = tuple(profile.stock_slots)
    if len(slots) != 2:
        raise Abort(f"profile {profile.slug!r} does not define exactly two slots")
    for slot in slots:
        log(f"[1] {slot}: mtd{mtd[slot]['index']} {mtd[slot]['size']} B")
    if mtd[slots[0]]["size"] != mtd[slots[1]]["size"]:
        raise Abort("the two system slots are different sizes -- unexpected layout")

    _rc, cmdline = ch.run("cat /proc/cmdline", quiet=True)
    m = re.search(r"ubi\.mtd=(\S+)", cmdline)
    if not m or m.group(1) not in profile.stock_slots:
        raise Abort(f"cannot tell which slot is running from cmdline: {cmdline!r}")
    running = m.group(1)
    flag = nvram_get(ch, "flag_boot_rootfs")
    last = nvram_get(ch, "flag_last_success")
    facts["running_slot"] = running
    facts["flag_boot_rootfs"] = flag
    facts["flag_last_success"] = last
    log(f"[1] running slot = {running} (cmdline), flag_boot_rootfs = {flag}, "
        f"flag_last_success = {last}")
    # Both must agree with what actually booted: flag_last_success is the
    # chooser's input and flag_boot_rootfs is what it recorded on the way out.
    # If either disagrees, the model of this bootloader is wrong and the pivot
    # would be aiming at a slot on a guess.
    if (str(profile.stock_slots[running]) != flag
            or str(profile.stock_slots[running]) != last):
        raise Abort(
            f"cmdline booted {running} (os_idx {profile.stock_slots[running]}) but nvram has "
            f"flag_boot_rootfs={flag!r} flag_last_success={last!r}. Refusing to "
            "guess which slot is live.")

    target = slots[1] if running == slots[0] else slots[0]
    facts["target_slot"] = target
    tidx = mtd[target]["index"]

    # Hard interlock: never write the partition the running UBI sits on.
    _rc, attached = ch.run(
        "for u in /sys/class/ubi/ubi[0-9]; do "
        "printf '%s %s\\n' \"${u##*/}\" \"$(cat $u/mtd_num 2>/dev/null)\"; done",
        quiet=True)
    live = {int(x.split()[1]) for x in attached.splitlines()
            if len(x.split()) == 2 and x.split()[1].isdigit()}
    facts["attached_mtds"] = sorted(live)
    log(f"[1] UBI attached on mtd{sorted(live)}; target is mtd{tidx} ({target})")
    if not live:
        # Fail closed. Reading no attached UBI would make the interlock below
        # pass for any target, which is the opposite of what it is for.
        raise Abort("could not read which MTDs the running UBIs sit on "
                    "(/sys/class/ubi/*/mtd_num) -- refusing to pick a target")
    if tidx in live:
        raise Abort(f"mtd{tidx} is attached at runtime -- that is not the idle slot")
    if mtd[running]["index"] not in live:
        raise Abort(f"the running slot {running} (mtd{mtd[running]['index']}) is not "
                    f"among the attached UBIs {sorted(live)} -- layout not understood")

    img = images["initramfs_ubi"]
    size = os.path.getsize(img["path"])
    if size > mtd[target]["size"]:
        raise Abort(f"{img['name']} is {size} B, {target} holds {mtd[target]['size']} B")
    log(f"[1] image {size} B fits {target} ({mtd[target]['size']} B)")

    # Count fields from the right: BusyBox df wraps a long device name onto its
    # own line, and "Available Use% Mounted" are the last three either way.
    _rc, dfout = ch.run("df -k /tmp | tail -1", quiet=True)
    fields = dfout.split()
    avail_kb = int(fields[-3]) if len(fields) >= 3 and fields[-3].isdigit() else 0
    log(f"[1] /tmp has {avail_kb} KiB free, image needs {size // 1024} KiB")
    if avail_kb * 1024 < size + 2 * 1024 * 1024:
        raise Abort("not enough tmpfs to stage the image")

    for tool in ("ubiformat", "ubiattach", "ubidetach", "ubinfo", "nvram",
                 "md5sum", "wget", "start-stop-daemon"):
        rc, _ = ch.run(f"command -v {tool} >/dev/null", quiet=True)
        if rc != 0:
            raise Abort(f"stock has no {tool}; this installer needs it")
    log("[1] every tool the pivot needs is present on stock")
    return facts


def backup(ch, sink, outdir, mtd, attacker, file_port, profile, token):
    """Pull the partitions that are not reproducible if they are ever lost."""
    log(t("\n=== backup ==="))
    got = {}
    for label, part in profile.backup_partitions:
        idx, size = mtd[part]["index"], mtd[part]["size"]
        cmd = (f'({{ echo "AUTH {token}"; echo "FILE {label}.bin {size}"; '
               f'dd if=/dev/mtd{idx} bs=65536 conv=noerror,sync 2>/dev/null; }} '
               f'| nc {attacker} {file_port}) >/dev/null 2>&1 &')
        ch.run(cmd, retries=0, quiet=True)
        name, path, n, want = sink.wait(timeout=300)
        expected_name = f"{label}.bin"
        if name != expected_name or path is None or n != want or want != size:
            raise Abort(f"backup of {part} failed ({n}/{want}) -- not proceeding")
        log(f"[b] {part} -> {label}.bin ({n} B)")
        got[label] = path
    rc, env = ch.run("nvram show", quiet=True)
    with open(f"{outdir}/nvram-before.txt", "w", encoding="utf-8") as fh:
        fh.write(env + "\n")
    log(f"[b] u-boot environment -> {outdir}/nvram-before.txt")
    return got


# ---- stage 2: pivot ---------------------------------------------------------


def expected_volume(ubi_path, itb_path):
    """What a correct read-back of the written `kernel` volume looks like.

    `ubinize-kernel` makes a *dynamic* volume, so UBI stores no used length
    and the volume reads back LEB-aligned: the FIT followed by 0xff padding.
    Comparing an md5 of the whole volume against the .itb can never match --
    the real v1.6 pair is 13,904,532 B of image in a 13,967,360 B volume.
    """
    img = ubiparse.UbiImage(open(ubi_path, "rb").read())
    kern = [v for v in img.volumes.values() if v.name == "kernel"]
    if not kern:
        raise Abort(f"{ubi_path} has no volume named 'kernel'")
    blob = img.extract(kern[0].vol_id)
    itb = open(itb_path, "rb").read()
    ok, why = ubiparse.matches_image(blob, itb)
    if not ok:
        raise Abort(f"the release's own .ubi does not wrap its .itb: {why}")
    return blob, hashlib.md5(blob).hexdigest()


def prepare_flash_job(ch, recover_stale_lock=False):
    """Inspect a prior writer before touching either of its input files."""
    rc, state = ch.run(
        "s=$(cat /tmp/rd03v2_flash.status 2>/dev/null); "
        "p=$(cat /tmp/rd03v2_flash.lock/pid 2>/dev/null); "
        "a=0; [ -n \"$p\" ] && kill -0 \"$p\" 2>/dev/null && a=1; "
        "printf 'status=%s pid=%s active=%s lock=%s' \"$s\" \"$p\" \"$a\" "
        "\"$([ -d /tmp/rd03v2_flash.lock ] && echo 1 || echo 0)\"",
        retries=0, quiet=True)
    if "active=1" in state:
        log(f"[2] existing ubiformat is active; waiting without touching inputs ({state})")
        deadline = time.time() + 600
        while time.time() < deadline:
            time.sleep(5)
            _rc, status = ch.run(
                "cat /tmp/rd03v2_flash.status 2>/dev/null", quiet=True)
            if status.startswith("done"):
                return True
            if status.startswith("fail"):
                raise Abort(f"existing ubiformat failed: {status}")
        raise Abort("existing ubiformat did not finish within 600 seconds")
    if "status=done" in state:
        return True
    if "lock=1" in state or "status=fail" in state or "status=running" in state:
        if not recover_stale_lock:
            raise Abort(
                f"stale/failed flash job state requires --recover-stale-lock "
                f"after inspection ({state}); nothing was deleted or relaunched")
        ch.run("rm -rf /tmp/rd03v2_flash.lock; "
               "rm -f /tmp/rd03v2_flash.status", retries=0, quiet=True)
        log(f"[2] explicitly cleared inactive stale flash state: {state}")
    ch.run("rm -f /tmp/rd03v2_flash.status", retries=0, quiet=True)
    return False


def perform_pivot_write(ch, http, ubi_path, outdir, attacker, serve_port,
                        target, tidx, assume_yes, recover_stale_lock):
    confirm(t("write {image} to {target} (mtd{index}) and boot it?",
              image=os.path.basename(ubi_path), target=target, index=tidx),
            assume_yes)
    for key, value in (("boot_wait", "on"), ("uart_en", "1")):
        rc, out = ch.run(f"nvram set {key}={value}", retries=0, quiet=True)
        if rc != 0:
            raise Abort(f"nvram set {key} failed: {out}")
    rc, out = ch.run("nvram commit", retries=0, quiet=True)
    if rc != 0:
        raise Abort(f"nvram commit failed: {out}")
    rescue = {key: nvram_get(ch, key) for key in ("boot_wait", "uart_en")}
    if rescue != {"boot_wait": "on", "uart_en": "1"}:
        raise Abort(f"UART rescue flags did not read back exactly: {rescue}")
    log("[2] boot_wait=on uart_en=1 (UART rescue armed)")

    initramfs_path = http.add("/initramfs.ubi", ubi_path)
    local_md5 = hashlib.md5(open(ubi_path, "rb").read()).hexdigest()
    ch.run(f"rm -f /tmp/ini.ubi; wget -q -O /tmp/ini.ubi "
           f"http://{attacker}:{serve_port}{initramfs_path}", timeout=300,
           retries=1)
    rc, out = ch.run("md5sum /tmp/ini.ubi", quiet=True)
    if local_md5 not in out:
        raise Abort(f"staged image md5 mismatch: {out!r} != {local_md5}")
    log(f"[2] image staged in /tmp, md5 {local_md5} verified on the device")

    flash_path = http.add(
        "/flash.sh", write_tmp(
            outdir, "flash.sh",
            FLASH_SCRIPT.format(target=tidx, image="/tmp/ini.ubi")))
    ch.run(f"wget -q -O /tmp/flash.sh http://{attacker}:{serve_port}{flash_path}",
           retries=1, quiet=True)
    rc, _ = ch.run("test -s /tmp/flash.sh && chmod +x /tmp/flash.sh",
                   retries=0, quiet=True)
    if rc != 0:
        raise Abort("the flash script did not arrive on the device")
    launch_detached(ch, tidx, recover_stale_lock)

    deadline = time.time() + 600
    status = ""
    while time.time() < deadline:
        time.sleep(5)
        _rc, status = ch.run("cat /tmp/rd03v2_flash.status 2>/dev/null", quiet=True)
        if status.startswith(("done", "fail")):
            break
        log(f"    ... {status or 'starting'}")
    if not status.startswith("done"):
        _rc, tail = ch.run("tail -20 /tmp/rd03v2_flash.log", quiet=True)
        raise Abort(f"ubiformat did not finish cleanly ({status!r}):\n{tail}")
    log("[2] ubiformat reported done")


def pivot(ch, http, facts, images, outdir, attacker, serve_port, assume_yes,
          profile, wifi=False, recover_stale_lock=False):
    log(t("\n=== stage 2: pivot (writes the idle slot and the boot flags) ==="))
    target = facts["target_slot"]
    tidx = facts["mtd"][target]["index"]
    ubi_path = images["initramfs_ubi"]["path"]
    itb_path = images["initramfs_itb"]["path"]

    blob, want_md5 = expected_volume(ubi_path, itb_path)
    log(f"[2] a correct write reads back {len(blob)} B, md5 {want_md5}")
    reuse_write = prepare_flash_job(ch, recover_stale_lock)
    if reuse_write:
        log("[2] prior detached write completed; proceeding directly to readback")
    else:
        perform_pivot_write(
            ch, http, ubi_path, outdir, attacker, serve_port, target, tidx,
            assume_yes, recover_stale_lock)

    # 4. read it back before trusting it
    verify_written(ch, tidx, want_md5, len(blob))

    # 5. Only now move the boot pointer.
    #
    # It is flag_last_success that selects the slot, not flag_boot_rootfs.
    # miwifi_config_env's chooser (0x4a922404 in 0:APPSBL) reads
    # flag_last_success as os_idx and only overrides it when that slot's own
    # failure counter has passed 5; flag_boot_rootfs is written back on the way
    # out to record what was chosen. Setting flag_boot_rootfs alone is a no-op
    # the loader overwrites -- the box would boot straight back into stock.
    #
    # The counters are zeroed rather than left alone: they are the fallback
    # budget. The caller increments this slot's counter before every attempt,
    # so from zero the RAM system gets six tries before the loader gives up and
    # returns to the slot stock is still sitting in.
    idx = profile.stock_slots[target]
    wanted = {
        "flag_try_sys1_failed": "0",
        "flag_try_sys2_failed": "0",
        "flag_last_success": str(idx),
        "flag_boot_rootfs": str(idx),
        "flag_ota_reboot": "0",
    }
    for key, value in wanted.items():
        rc, out = ch.run(f"nvram set {key}={value}", retries=0, quiet=True)
        if rc != 0:
            raise Abort(f"nvram set {key} failed: {out}")
    rc, out = ch.run("nvram commit", retries=0, quiet=True)
    if rc != 0:
        raise Abort(f"nvram commit failed: {out}")

    got = {key: nvram_get(ch, key) for key in wanted}
    mismatched = {key: (value, got[key]) for key, value in wanted.items()
                  if got[key] != value}
    if mismatched:
        raise Abort(f"boot flags did not read back exactly: {mismatched}")
    log(f"[2] flag_last_success={got['flag_last_success']} ({target}), "
        f"counters {got['flag_try_sys1_failed']}/{got['flag_try_sys2_failed']} "
        "-- six attempts before the loader falls back to "
        f"{facts['running_slot']}")

    confirm(t("reboot into the RAM initramfs now?"), assume_yes)
    if wifi:
        log(t("[2] Wi-Fi-only: when the stock network disappears, join "
              "{ssid!r} with key {key!r}",
              ssid=profile.installer_wifi_ssid, key=profile.installer_wifi_key))
    ch.run("start-stop-daemon -S -b -x /sbin/reboot", retries=0, quiet=True)
    log(t("[2] rebooting -- stock is still intact in {slot}; if the pivot does "
          "not come up, the bootloader falls back to it",
          slot=facts["running_slot"]))


def launch_detached(ch, tidx, recover_stale_lock=False):
    """Start the flash script off the command channel, and prove it started.

    The proving is the point. The script writes its status file as its first
    action, so if that file has not appeared a few seconds later, nothing is
    running -- and silently polling an empty status for ten minutes, which is
    what the first version of this did, is indistinguishable from a slow write.
    """
    rc, state = ch.run(
        "s=$(cat /tmp/rd03v2_flash.status 2>/dev/null); "
        "p=$(cat /tmp/rd03v2_flash.lock/pid 2>/dev/null); "
        "a=0; [ -n \"$p\" ] && kill -0 \"$p\" 2>/dev/null && a=1; "
        "printf 'status=%s pid=%s active=%s lock=%s' \"$s\" \"$p\" \"$a\" "
        "\"$([ -d /tmp/rd03v2_flash.lock ] && echo 1 || echo 0)\"",
        retries=0, quiet=True)
    if "status=done" in state:
        log("[2] prior detached write reports done; reusing it for readback")
        return "existing-complete"
    if "active=1" in state:
        raise Abort(f"a detached ubiformat is still running ({state})")
    if "lock=1" in state or "status=fail" in state or "status=running" in state:
        if not recover_stale_lock:
            raise Abort(
                f"stale/failed flash job state requires --recover-stale-lock "
                f"after inspection ({state}); nothing was deleted or relaunched")
        ch.run("rm -rf /tmp/rd03v2_flash.lock; "
               "rm -f /tmp/rd03v2_flash.status", retries=0, quiet=True)
        log(f"[2] explicitly cleared inactive stale flash state: {state}")
    ch.run("rm -f /tmp/rd03v2_flash.status", retries=0, quiet=True)
    for name, cmd in DETACH_STRATEGIES:
        rc, out = ch.run(f"{cmd}; echo rc=$?", retries=0, quiet=True)
        started = "rc=0" in out
        log(f"[2] detach via {name}: {out.strip() or 'no output'}")
        for _ in range(6):
            time.sleep(2)
            _rc, st = ch.run("cat /tmp/rd03v2_flash.status 2>/dev/null",
                             retries=0, quiet=True)
            if st.strip():
                log(f"[2] ubiformat running detached on mtd{tidx} (via {name})")
                return name
        log(f"[2] {name} did not start it{'' if started else ' (and reported failure)'}")
        if started:
            raise Abort(
                f"{name} reported success but no status appeared; refusing to "
                "try another launcher while the first may still start")
    raise Abort(
        "could not start the flash script detached by any available means "
        f"({', '.join(n for n, _ in DETACH_STRATEGIES)}). Nothing has been "
        "written; the device still boots stock.")


def require_own_ubi9(ch, tidx):
    """Device 9 is this toolchain's scratch device; never detach one we lack.

    Every read-back in this toolchain attaches at device 9, so a live device 9
    on a different MTD would be detached by the read-back below -- a state
    change outside the reservation the hardcoded number relies on.
    """
    rc, attached = ch.run(
        "for u in /sys/class/ubi/ubi*; do [ -d \"$u\" ] || continue; "
        "n=${u##*/}; case \"$n\" in *\"_\"*) continue ;; esac; "
        "printf '%s %s\\n' \"$n\" \"$(cat $u/mtd_num 2>/dev/null)\"; done",
        quiet=True)
    by_mtd = {}
    if rc == 0:
        for line in attached.splitlines():
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) == 1 and "_" in fields[0]:
                # A UBI volume directory (ubi0_0, ubi0_127), not a device. The
                # shell loop filters them, but a glob that misses one must not
                # make the map look unreadable and refuse a healthy box.
                continue
            if (len(fields) != 2 or not fields[0].startswith("ubi")
                    or not fields[1].isdigit()):
                # A partial map can hide a device 9, so fail closed on it.
                by_mtd = {}
                break
            by_mtd.setdefault(fields[1], set()).add(fields[0])
    if not by_mtd:
        raise Abort(
            "could not read which MTDs the running UBIs sit on "
            f"({attached.strip() or 'no output'}) -- refusing to detach a device "
            "this tool cannot account for")
    for mtd, devices in by_mtd.items():
        if "ubi9" in devices and mtd != str(tidx):
            raise Abort(
                f"device 9 is attached to mtd{mtd}, not to mtd{tidx} that is "
                "being verified; refusing to detach a device this tool does not "
                "own")
    live_target = by_mtd.get(str(tidx), set()) - {"ubi9"}
    if live_target:
        raise Abort(
            f"mtd{tidx} already has {', '.join(sorted(live_target))} attached; "
            "refusing to verify a partition that is live. If that is unexpected, "
            "inspect it on the device and detach it before re-running.")


def verify_written(ch, tidx, want_md5, want_len):
    """Attach the freshly written slot, md5 the kernel volume, detach."""
    require_own_ubi9(ch, tidx)
    ch.run("ubidetach -d 9 2>/dev/null; true", retries=0, quiet=True)
    rc, out = ch.run(f"ubiattach -m {tidx} -d 9", timeout=120, retries=0)
    if rc != 0:
        raise Abort(f"the written UBI will not attach: {out!r}")
    rc, vols = ch.run("ubinfo -a -d 9", quiet=True)
    m = re.search(r"Volume ID:\s+(\d+).*?Name:\s+kernel", vols, re.S)
    if not m:
        ch.run("ubidetach -d 9", retries=0, quiet=True)
        raise Abort(f"no 'kernel' volume in the written UBI:\n{vols}")
    dev = f"/dev/ubi9_{m.group(1)}"
    rc, out = ch.run(f"md5sum {dev}; wc -c < {dev}", timeout=300, quiet=True)
    ch.run("ubidetach -d 9", retries=0, quiet=True)
    got_md5 = out.split()[0] if out else ""
    log(f"[2] read-back {dev}: {out.splitlines()[-1] if out else '?'} B, md5 {got_md5}")
    if got_md5 != want_md5:
        raise Abort(
            f"read-back md5 {got_md5} != expected {want_md5} ({want_len} B). "
            "The slot is NOT what we meant to write -- do not reboot. Stock is "
            "still in the other slot; restore flag_boot_rootfs and re-run.")
    log("[2] read-back matches the image byte for byte")


def write_tmp(outdir, name, text):
    path = os.path.join(outdir, name)
    # Served to the router's /bin/sh: LF even when this host is Windows.
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.chmod(path, 0o600)
    return path


# ---- stage 3: flash ---------------------------------------------------------


# Runs once, on the installed system's first boot, then deletes itself.
#
# Shipped as a uci-defaults script rather than as a ready-made
# /etc/config/wireless: the generated wireless config carries a `path` per
# radio describing where the phy actually sits, and a hand-written file that
# gets it wrong leaves the radios down with no way in. Editing whatever the
# board generated for itself is the robust move.
#
# It also cannot assume the radios exist yet -- the wireless config is created
# by a hotplug when the phy registers, which can lose the race against
# uci-defaults -- so it waits, and generates the config itself if nothing has.
FIRSTBOOT = """\
#!/bin/sh
{wireless}{rootpw}exit 0
"""

FIRSTBOOT_WIRELESS = """\
[ -s /etc/config/wireless ] || /sbin/wifi config >/dev/null 2>&1
i=0
while [ $i -lt 20 ]; do
    uci -q get wireless.@wifi-device[0] >/dev/null 2>&1 && break
    i=$((i+1)); sleep 1
    [ -s /etc/config/wireless ] || /sbin/wifi config >/dev/null 2>&1
done

for dev in $(uci -q show wireless | sed -n \
        's/^wireless\\.\\([^.]*\\)=wifi-device$/\\1/p'); do
    uci -q set wireless.$dev.disabled='0'
{country}done
for vif in $(uci -q show wireless | sed -n \
        's/^wireless\\.\\([^.]*\\)=wifi-iface$/\\1/p'); do
    uci -q set wireless.$vif.disabled='0'
    uci -q set wireless.$vif.ssid={ssid}
    uci -q set wireless.$vif.encryption='psk2'
    uci -q set wireless.$vif.key={key}
done
uci -q commit wireless
"""


def _sq(v):
    """Single-quote for /bin/sh. An SSID or passphrase is user input and can
    legitimately contain a quote; unescaped it would break out of the uci set
    line in the generated script."""
    return "'" + str(v).replace("'", "'\\''") + "'"


def build_config_tar(path, ssid, key, profile, country=None, pwhash=None):
    """A sysupgrade -f tarball carrying first-boot configuration.

    sysupgrade treats -f as the config archive and forces SAVE_CONFIG=1, so
    this is restored over the freshly written rootfs before its first boot.
    """
    import io
    import tarfile
    wireless = ""
    if ssid:
        cy = (f"    uci -q set wireless.$dev.country={_sq(country)}\n"
              if country else "")
        wireless = FIRSTBOOT_WIRELESS.format(
            ssid=_sq(ssid), key=_sq(key), country=cy)
    pw = ""
    if pwhash:
        # sed rather than shipping /etc/shadow: replacing the whole file would
        # drop every other account the image defines.
        pw = (f"sed -i 's|^root:[^:]*:|root:{pwhash}:|' /etc/shadow\n")
    body = FIRSTBOOT.format(wireless=wireless, rootpw=pw).encode()

    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(f"etc/uci-defaults/{profile.firstboot_script}")
        info.size = len(body)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(body))
    os.chmod(path, 0o600)
    return path


def password_hash(plain):
    """SHA-512 crypt, via openssl -- python's crypt module is gone in 3.13."""
    if hostnet.is_windows():
        try:
            from passlib.hash import sha512_crypt
        except ImportError as exc:
            raise Abort("run: py -3 -m pip install -r "
                        "requirements-windows.txt") from exc
        return sha512_crypt.using(rounds=100000).hash(plain)
    r = subprocess.run(["openssl", "passwd", "-6", "-stdin"],
                       input=plain + "\n", capture_output=True, text=True,
                       timeout=30)
    if r.returncode != 0 or not r.stdout.strip().startswith("$6$"):
        raise Abort(f"could not hash the root password: {r.stderr.strip()}")
    return r.stdout.strip()


def ssh_banner(host, timeout=10):
    """Read port 22's greeting without offering any credentials.

    The RAM system's common private address may also belong to the operator's
    own gateway. Logging in to the wrong device as root is not something to
    discover afterwards. A banner is passive: it identifies the far end before
    anything is offered to it.

    Handles a scoped IPv6 literal (`fe80::1%wlan0`), which is the reliable way
    to reach the box when its subnet collides with the operator's own.
    """
    host = host.strip()
    scope = None
    if host.startswith("[") and "]" in host:
        host = host[1:host.index("]")]
    if "%" in host:
        host, scope = host.split("%", 1)
    try:
        infos = socket.getaddrinfo(host + (f"%{scope}" if scope else ""), 22,
                                   type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        return None, f"cannot resolve {host!r}: {e}"
    for family, stype, proto, _canon, addr in infos:
        try:
            with socket.socket(family, stype, proto) as s:
                s.settimeout(timeout)
                s.connect(addr)
                line = b""
                while not line.endswith(b"\n") and len(line) < 255:
                    chunk = s.recv(1)
                    if not chunk:
                        break
                    line += chunk
                banner = line.rstrip(b"\r\n").decode("ascii", "replace")
                if not banner.startswith("SSH-"):
                    return None, f"invalid SSH identification from {host!r}"
                return banner, None
        except OSError as e:
            last = e
    return None, f"nothing answering ssh on {host}: {last}"


def default_routes():
    """[(gateway address, egress device)] for this host's IPv4 default routes."""
    if hostnet.is_windows():
        # Fails closed, unlike the `ip` path below: an unreadable route table
        # must not read as "that address is not your gateway".
        try:
            return hostnet.default_routes()
        except hostnet.NetworkError as exc:
            raise Abort(str(exc)) from exc
    try:
        result = subprocess.run(["ip", "-4", "route", "show", "default"],
                                capture_output=True, text=True, timeout=5)
    except Exception as exc:                                     # noqa: BLE001
        # Fail closed, like the Windows branch: an unreadable route table must
        # not read as "that address is not your gateway". A table that is
        # genuinely empty still yields [], because `ip` says so successfully.
        raise Abort(f"cannot read this host's default routes ({exc})") from exc
    if result.returncode != 0:
        raise Abort("cannot read this host's default routes: "
                    f"{result.stderr.strip() or result.returncode}")
    return re.findall(r"default via (\S+) dev (\S+)", result.stdout)


def default_gateways():
    """{gateway address: egress device} for this host's IPv4 default routes."""
    return dict(default_routes())


def gateway_devices(addr):
    """Every interface on which `addr` is one of this host's default gateways.

    A dict keyed by gateway keeps only one of them, and two default routes via
    the same address -- a home router on Wi-Fi, ours on the cable -- is exactly
    the case where losing one matters."""
    return {dev for gw, dev in default_routes() if gw == addr}


def gateway_conflict(addr, router_iface=None):
    """Why `addr` may be this host's own router rather than ours, or None.

    Both OpenWrt systems serve DHCP and name themselves the default gateway, so
    on a wired install our router *is* a gateway: through the router-facing
    interface, and nowhere else. Callers pass router_iface only where that
    holds -- a cable cannot roam, but Wi-Fi can rejoin a home network on the
    same interface -- and without it any gateway is refused (issue #4)."""
    devs = gateway_devices(addr)
    if not devs:
        return None
    others = devs - {router_iface} if router_iface else devs
    if others:
        return (f"it is this host's default gateway "
                f"(via {', '.join(sorted(others))})")
    via = chain.local_interface(addr)
    if via != router_iface:
        return (f"it is a default gateway on {router_iface}, but this host "
                f"reaches it via {via}")
    return None


def neighbour_mac(host, iface=None):
    """The MAC this machine has on record for `host`, or None.

    Read just after talking to it, so the entry is fresh. A scoped link-local
    names its own interface."""
    bare, _, scope = host.strip().strip("[]").partition("%")
    dev = scope or iface or chain.local_interface(bare)
    if not dev:
        return None
    if sys.platform == "darwin" and not hostnet.is_windows():
        try:
            return macnet.neighbor_mac(bare, dev)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return None
    if hostnet.is_windows():
        try:
            return hostnet.neighbor_mac(bare, dev)
        except hostnet.NetworkError:
            return None
    family = "-6" if ":" in bare else "-4"
    try:
        out = subprocess.run(["ip", family, "neigh", "show", bare, "dev", dev],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:                                            # noqa: BLE001
        return None
    m = re.search(r"\blladdr ([0-9a-fA-F:]{17})\b", out)
    return m.group(1).lower() if m else None


def discover_linklocal(iface, timeout=15):
    """Find the box's IPv6 link-local by pinging all-nodes on one interface.

    This is the reliable way to address it: the RAM system serves 192.168.1.1,
    which collides with an extremely common gateway address, and a link-local
    with a scope can only mean the device on that link.
    """
    if hostnet.is_windows():
        # Each PowerShell query takes a second or more to start, so the budget
        # that suits `ping` on Linux would time out before the neighbour read.
        try:
            found = hostnet.discover_candidates(iface, max(timeout, 30))
        except hostnet.NetworkError as exc:
            raise Abort(str(exc)) from exc
        good = [candidate for candidate in found
                if (ssh_banner(candidate, timeout=5)[0] or "").lower()
                .startswith("ssh-2.0-dropbear")]
        if not good:
            raise Abort(f"{len(found)} neighbour(s) on {iface} but none answered "
                        "ssh as dropbear -- the box is not up yet, IPv6 is off on "
                        "this adapter, or these are not it")
        if len(good) > 1:
            raise Abort(f"more than one dropbear on {iface}: {good}. Pass the "
                        "right one explicitly as --openwrt-host fe80::...%INDEX")
        return good[0]

    def our_addrs():
        try:
            r = subprocess.run(["ip", "-o", "-6", "addr", "show", "dev", iface,
                                "scope", "link"], capture_output=True,
                               text=True, timeout=5)
            return {ln.split()[3].split("/")[0] for ln in r.stdout.splitlines()}
        except Exception:                                        # noqa: BLE001
            return set()

    # Sampled before *and* after the probe: NetworkManager regenerates a
    # stable-privacy link-local when a connection is reconfigured, and the
    # deprecated one keeps answering multicast for a while. Reading our own
    # addresses once let a stale address of ours look like a stranger.
    ours = our_addrs()
    # iputils merged ping6 into ping; some distributions (Arch) no longer ship
    # the ping6 name at all (issue #4).
    ping = ["ping6"] if shutil.which("ping6") else ["ping", "-6"]
    try:
        r = subprocess.run(ping + ["-c", "4", "-I", iface, "ff02::1"],
                           capture_output=True, text=True, timeout=timeout)
    except Exception as e:                                       # noqa: BLE001
        raise Abort(f"cannot probe {iface}: {e}")
    ours |= our_addrs()
    found = []
    for m in re.finditer(r"from (fe80::[0-9a-f:]+)%", r.stdout):
        if m.group(1) not in ours and m.group(1) not in found:
            found.append(m.group(1))
    if not found:
        raise Abort(f"no neighbours answered on {iface}; is the link up?")

    # A ping reply only proves something is on the link. Ask each candidate
    # for its ssh banner and keep the ones that answer as dropbear -- that is
    # what makes this "find the router" rather than "find an address".
    good = [c for c in found
            if (ssh_banner(f"{c}%{iface}", timeout=5)[0] or "").lower()
            .startswith("ssh-2.0-dropbear")]
    if not good:
        raise Abort(f"{len(found)} neighbour(s) on {iface} ({found}) but none "
                    "answered ssh as dropbear -- the box is not up yet, or "
                    "these are not it")
    if len(good) > 1:
        raise Abort(f"more than one dropbear on {iface}: {good}. Pass the "
                    "right one explicitly as --openwrt-host <addr>%" + iface)
    return f"{good[0]}%{iface}"


def check_is_openwrt_ram(host, router_iface=None, router_mac=None):
    """Refuse to touch anything that is not plainly the RAM initramfs.

    The banner alone does not settle it: the OpenWrt initramfs and many consumer
    gateways both run dropbear on the same common private address. The real
    guard is the collision itself: if the target is this host's own default
    gateway, it is not the router, and we must not offer it a password.

    Except that our router's DHCP makes it a gateway too, on the cable it is
    on. With router_iface (wired only) a gateway reached through that interface
    alone is accepted -- see gateway_conflict. What that may cost is the
    caller's to bound: offered only the RAM system's empty password, a wrong
    device learns nothing; a configured root password needs router_mac, and is
    offered only to the MAC the RAM stage identified.
    """
    bare = host.split("%", 1)[0].strip("[]")
    why = gateway_conflict(bare, router_iface)
    if why:
        raise Abort(
            f"{bare}: {why}. The RAM system uses that address too, so this "
            "could log in to the wrong device as root. Address the box "
            "unambiguously by its IPv6 link-local instead -- `--openwrt-host "
            "fe80::...%wlan0`, or `--discover wlan0` to find it.")

    banner, err = ssh_banner(host)
    if err:
        raise Abort(err)
    log(f"[3] {host} ssh banner: {banner}")
    if "dropbear" not in banner.lower():
        raise Abort(
            f"{host} answers ssh with {banner!r}, not the dropbear the OpenWrt "
            "initramfs runs -- this is not the router.")
    # Checked whenever a MAC is on record for this IPv4 address, not only
    # while it is currently a default gateway: a moment of DHCP churn can
    # put it outside that window, and the point is to bind the password to
    # the device, not to the gateway collision alone. A link-local candidate
    # (":" in bare) needs no such binding -- it already identifies the one
    # device on the link, see discover_linklocal.
    if router_mac and ":" not in bare:
        mac = neighbour_mac(host, router_iface)
        if mac != router_mac:
            raise Abort(
                f"{bare} answers from MAC {mac or 'unknown'}, not the "
                f"router's {router_mac}; it is not offered the root password")
    return banner


# The RAM initramfs has no root password; the installed system has whatever
# --root-password set. Post-flash verification therefore cannot assume the
# empty one -- and getting that wrong makes a *successful* install look like a
# device that never came back, because setting the password is what locked us
# out. main() appends the configured password here.
SSH_PASSWORDS = [""]
# The --verify-ssh-key value (a key path or "agent"), set only by main() for
# --verify-only. Kept as its own switch for that option; key_auth() turns it
# into the same KeyAuth that updater.py --ssh-key-auth sets in KEY_AUTH.
VERIFY_SSH_KEY = None
KEY_AUTH = None

# What the RAM system is offered, and all it is offered: it has no password,
# so whatever refuses this is not it, and a configured root password never
# goes to a device the RAM stage only presumed was the router.
RAM_PASSWORDS = ("",)

# What OpenSSH prints when the far end's host key is not the one known_hosts
# holds for it, or there is none and strict checking is on.
HOST_KEY_FAILURES = ("Host key verification failed",
                     "REMOTE HOST IDENTIFICATION HAS CHANGED")


class KeyAuth:
    """Log in to the *installed* system through the operator's own OpenSSH.

    Nothing secret goes over the wire: the client proves it holds a key, and
    the server proves who it is against known_hosts. ~/.ssh/config is honoured
    -- no -i unless asked, no throwaway known_hosts, pubkey auth left on --
    except for what keeps the login non-interactive, key-only, checked
    against known_hosts by this very client, and its output clean.

    Only for the installed system. The RAM installer has no copy of the public
    key, and every call that addresses it passes passwords=RAM_PASSWORDS,
    which keeps it on the empty-password path.

    alias: a Host from ~/.ssh/config that ssh and scp connect to in place of
    `alias_for`, the numeric address every network check still uses.
    """

    def __init__(self, identity=None, alias=None, alias_for=None):
        self.identity = identity
        self.alias = alias
        self.alias_for = alias_for

    def options(self):
        opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "PasswordAuthentication=no",
                "-o", "KbdInteractiveAuthentication=no",
                "-o", "PreferredAuthentications=publickey",
                # Accepting the router as this host's gateway rests on its host
                # key being checked, so a looser ~/.ssh/config setting (no,
                # accept-new) is overridden here. A shared master connection
                # would skip this client's check: it was verified however the
                # master was opened.
                "-o", "StrictHostKeyChecking=yes",
                "-o", "ControlMaster=no", "-o", "ControlPath=none",
                # The output is parsed (package lists, markers), so only the
                # remote command may write to it: no client warnings, no pty,
                # no LocalCommand, no RemoteCommand in its place. Nothing of
                # this host's goes to the router: no agent, X11 or forwarding.
                "-o", "LogLevel=ERROR", "-o", "RequestTTY=no",
                "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none",
                "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
                "-o", "ClearAllForwardings=yes"]
        if self.identity:
            opts += ["-o", "IdentitiesOnly=yes", "-i", self.identity]
        return opts

    def _aliased(self, host):
        return bool(self.alias) and host == self.alias_for

    def ssh_target(self, host):
        # An alias logs in as the User its config names; main() checked that
        # this is root. A bare address names root itself.
        return self.alias if self._aliased(host) else f"root@{host}"

    def scp_target(self, host, path):
        if self._aliased(host):
            return f"{self.alias}:{path}"
        return f"root@[{host}]:{path}" if ":" in host else f"root@{host}:{path}"


def key_auth():
    """The KeyAuth in force for the installed system, or None."""
    if KEY_AUTH is not None:
        return KEY_AUTH
    if VERIFY_SSH_KEY is not None:
        return KeyAuth(None if VERIFY_SSH_KEY == "agent" else VERIFY_SSH_KEY)
    return None


def key_failure(rc, output):
    """What an OpenSSH exit status says about a key login, or None.

    Only 255 is OpenSSH's own failure. Any other status is the remote
    command's, and says nothing about the key (PR #8 review).
    Returns "host-key", "auth" or "connection" for a 255.

    The remote command's stderr arrives mixed with the client's, so a command
    that itself exits 255 and prints "Permission denied" reads as "auth".
    Nothing here runs such a command; it cannot be told apart in any case."""
    if rc != 255:
        return None
    if any(marker in output for marker in HOST_KEY_FAILURES):
        return "host-key"
    if "Permission denied" in output or "Too many authentication failures" in output:
        return "auth"
    return "connection"


def _run_key(argv, timeout, host):
    """Run an OpenSSH client; a host key that does not match always stops here.

    That is never retried or tolerated, whatever check= the caller passed: the
    device answering is not the one known_hosts describes."""
    try:
        # No command reads its stdin, and ssh would otherwise take what is
        # typed ahead at the terminal for the next prompt.
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                stdin=subprocess.DEVNULL)
        rc, output = result.returncode, (result.stdout + result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc, output = 255, str(exc)
    if key_failure(rc, output) == "host-key":
        # An interrupted update or install leaves the router in the RAM
        # installer, whose host key is its own: adding that one to known_hosts
        # would be exactly the wrong fix.
        raise Abort(t("the SSH host key of {host} is not the one known_hosts holds "
                      "for it, or it has none there. Nothing was sent to it. If an "
                      "update or install was interrupted, the router may be in the "
                      "RAM installer, which has a host key of its own: do not add "
                      "that key, run this again without SSH key login. Otherwise, "
                      "check the router's key yourself and update "
                      "~/.ssh/known_hosts only then; this tool does not relax the "
                      "check.\n{output}",
                      host=host, output=output))
    return rc, output


def key_scp(host, local, remote, upload=True, timeout=900):
    """scp to or from the installed system with KEY_AUTH; no password fallback."""
    auth = key_auth()
    far = auth.scp_target(host, remote)
    argv = ["scp", *hostnet.scp_legacy_flag(), *auth.options(),
            *((local, far) if upload else (far, local))]
    rc, output = _run_key(argv, timeout, host)
    if rc:
        raise Abort(t("scp with the SSH key to {host} failed: {output}",
                      host=host, output=output))


def ssh(host, cmd, timeout=120, check=True, passwords=None):
    """Root over dropbear, trying each password we might have set.

    With key_auth() in force, a call that does not name its passwords goes to
    the installed system by key only; see KeyAuth."""
    auth = key_auth()
    if auth is not None and passwords is None:
        rc, output = _run_key(["ssh", *auth.options(), auth.ssh_target(host), cmd],
                              timeout, host)
        if check and rc:
            if rc == 255:
                raise Abort(t("SSH key login to {host} failed: {output}",
                              host=host, output=output))
            raise Abort(f"ssh {cmd!r} failed (exit {rc}): {output}")
        return rc, output
    if hostnet.is_windows():
        try:
            result = winssh.run(host, cmd,
                                SSH_PASSWORDS if passwords is None else passwords,
                                timeout)
        except winssh.SSHError as exc:
            if not check:
                return 1, str(exc)
            raise Abort(str(exc)) from exc
        if check and result[0] != 0:
            raise Abort(f"ssh {cmd!r} failed: {result[1]}")
        return result
    last = (1, "")
    for pw in SSH_PASSWORDS if passwords is None else passwords:
        base = ["ssh", "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=10",
                "-o", "PubkeyAuthentication=no", "-o", "LogLevel=ERROR",
                "-o", "NumberOfPasswordPrompts=1",
                f"root@{host}", cmd]
        env = None
        if shutil.which("sshpass"):
            base = ["sshpass", "-e"] + base
            env = password_env(pw)
        r = subprocess.run(base, capture_output=True, text=True,
                           timeout=timeout, env=env, stdin=subprocess.DEVNULL)
        last = (r.returncode, (r.stdout + r.stderr).strip())
        if r.returncode == 0:
            return last
        if "Permission denied" not in last[1]:
            break          # a real failure, not the wrong credential
    if check and last[0] != 0:
        raise Abort(f"ssh {cmd!r} failed: {last[1]}")
    return last


def scp_to(host, local, remote, passwords=None):
    """scp needs an IPv6 literal bracketed, or its colons read as host:path."""
    if key_auth() is not None and passwords is None:
        return key_scp(host, local, remote, upload=True)
    if hostnet.is_windows():
        try:
            return winssh.upload(host, local, remote,
                                 SSH_PASSWORDS if passwords is None else passwords)
        except winssh.SSHError as exc:
            raise Abort(str(exc)) from exc
    dest = f"root@[{host}]:{remote}" if ":" in host else f"root@{host}:{remote}"
    last = None
    for pw in SSH_PASSWORDS if passwords is None else passwords:
        argv = ["scp", *hostnet.scp_legacy_flag(), "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
                "-o", "NumberOfPasswordPrompts=1", local, dest]
        env = None
        if shutil.which("sshpass"):
            argv = ["sshpass", "-e"] + argv
            env = password_env(pw)
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=900, env=env)
        if r.returncode == 0:
            return
        last = r.stderr.strip()
    raise Abort(f"scp to {remote} failed: {last}")


def wait_and_discover(iface, deadline_s=420, fallback=None,
                      router_gateway_ok=False, router_mac=None):
    """Find the box again after a reboot. Discovery has to happen *after* the
    pivot, not before it: run early it would answer with whatever is on the
    link at the time, which is the stock system.

    Failed attempts are expected while the box boots, so none is fatal on its
    own -- but each path's latest reason is logged when it changes and kept
    for the final error. Discarding them made a box that had been up the
    whole time look like one that never came back (issue #4).

    `fallback` is the router's IPv4 address, passed on wired installs only.
    With router_gateway_ok it is tried even when the router's own DHCP has
    made it this host's gateway on `iface` (see gateway_conflict); with
    router_mac as well, only while it answers from that MAC -- the caller's
    condition for offering it a configured root password."""
    log(f"[*] waiting for an OpenWrt system to appear on {iface}")
    end = time.time() + deadline_s
    fallback_note = linklocal_note = None
    while time.time() < end:
        if fallback:
            try:
                why = gateway_conflict(fallback,
                                       iface if router_gateway_ok else None)
            except Abort as exc:     # a query failed; it may not fail next time
                why = str(exc)
            if why is None and chain.local_interface(fallback) != iface:
                why = f"not routed via {iface}"
            if why:
                note = f"{fallback} skipped: {why}"
            else:
                banner, error = ssh_banner(fallback, timeout=3)
                if not (banner and "dropbear" in banner.lower()):
                    why = error or f"ssh banner {banner!r} is not dropbear"
                elif router_mac:
                    # Same widening as check_is_openwrt_ram: don't wait for
                    # this to still read as a default gateway.
                    mac = neighbour_mac(fallback, iface)
                    if mac != router_mac:
                        why = (f"answers from MAC {mac or 'unknown'}, not the "
                               f"router's {router_mac}")
                if not why:
                    log(f"[*] wired OpenWrt system found at {fallback}")
                    return fallback
                note = f"{fallback}: {why}"
            if note != fallback_note:
                log(f"[*] {note}")
                fallback_note = note
        try:
            host = discover_linklocal(iface, timeout=10)
            log(f"[*] discovered {host}")
            return host
        except Abort as e:
            note = f"link-local: {e}"
            if note != linklocal_note:
                log(f"[*] {note}")
                linklocal_note = note
            time.sleep(5)
    reasons = "; ".join(n for n in (fallback_note, linklocal_note) if n)
    raise RouterNotFound(f"nothing appeared on {iface} within {deadline_s}s"
                         + (f" -- last: {reasons}" if reasons else ""))


def flash_stage_host(args, profile, explicit_host):
    """The RAM system to flash on a `--stage flash` run.

    A resume manifest records the install interface, which used to force
    rediscovery and silently replace an explicit --openwrt-host. That left no
    way past a discovery that keeps failing, even with the box's address in
    hand. An address the operator typed wins; it is still identified by
    wait_for_openwrt before anything is offered to it."""
    if explicit_host:
        log(f"[*] using --openwrt-host {explicit_host}; skipping discovery")
        return explicit_host
    if args.discover:
        fallback = profile.openwrt_host if args.transport == "wired" else None
        # flash() offers the RAM system only RAM_PASSWORDS.
        return wait_and_discover(args.discover, fallback=fallback,
                                 router_gateway_ok=True)
    return args.openwrt_host


def wait_for_openwrt(host, deadline_s=420, router_iface=None, passwords=None):
    log(f"[3] waiting up to {deadline_s}s for the RAM system on {host}")
    end = time.time() + deadline_s
    while time.time() < end:
        banner, err = ssh_banner(host, timeout=5)
        if banner:
            # Identify before authenticating -- see check_is_openwrt_ram.
            check_is_openwrt_ram(host, router_iface=router_iface)
            rc, out = ssh(host, "echo up", timeout=30, check=False,
                          passwords=passwords)
            if rc == 0 and "up" in out:
                log("[3] ssh is answering")
                return True
            if (passwords is not None and not any(passwords)
                    and "Permission denied" in out):
                raise Abort(
                    f"{host} refused the empty root password. The RAM system "
                    "has none, so either this is not the router or a password "
                    "was set on it (in LuCI, for example); that lasts only "
                    "until the RAM system reboots.")
        time.sleep(5)
    return False


class BootEnvUnreadable(Abort):
    """OpenWrt cannot validate this unit's U-Boot environment (issue #7).

    Retrying cannot change that, so no continuation is offered for it.
    """


# One call, so that a lost link (no fw_rc line) is told apart from
# fw_printenv's own answer, and its stderr, where "Bad CRC" goes, is kept.
FLASH_TYPE_QUERY = 'fw_printenv flash_type 2>&1; echo "fw_rc=$?"'


def openwrt_flash_type(run):
    """`flash_type` as a running OpenWrt reads it through /etc/fw_env.config.

    `run(cmd) -> (rc, output)` runs a command on that system.

    This is also the only check that OpenWrt can read this unit's U-Boot
    environment at all, which matters more than the value. Everything after it
    sets the boot flags through the same fw_env.config: sysupgrade's
    platform.sh, the installed system's bootcount on every boot, restore.py.
    On a bad CRC fw_setenv does not fail. It starts from the tool's built-in
    defaults and writes those back, and the stock environment is gone.
    """
    _rc, out = run(FLASH_TYPE_QUERY)
    status = re.search(r"^fw_rc=(\d+)[ \t\r]*$", out, re.M)
    if not status:
        raise Abort(f"could not read flash_type from OpenWrt: {out.strip()!r}")
    if "Bad CRC" in out:
        _rc, config = run("cat /etc/fw_env.config 2>&1")
        raise BootEnvUnreadable(
            "OpenWrt cannot read this unit's U-Boot environment: fw_printenv "
            f"reports a bad CRC with /etc/fw_env.config {config.strip()!r}. "
            "OpenWrt writes its boot flags through that file, and on a bad CRC "
            "fw_setenv replaces the whole environment with defaults, so nothing "
            "that sets them can run on this unit yet. Nothing has been written "
            "by this stage, and retrying stops here again. Please report it at "
            "https://github.com/ADCDS/xiaomi-openwrt-install/issues/7")
    value = re.search(r"^flash_type=(\S+?)[ \t\r]*$", out, re.M)
    if status.group(1) != "0" or not value:
        raise Abort("OpenWrt's U-Boot environment has no flash_type "
                    f"({out.strip()!r}); refusing rather than guessing one")
    return value.group(1)


def require_permanent_nand_support(raw_flash_type, rel, profile, image_cache):
    ft = release.normalise_flash_type(raw_flash_type)
    part = profile.flash_types.get(ft)
    ok, why = release.check_nand(rel, part, image_cache, flash_type=ft)
    if not ok:
        raise Abort(why)
    return ft, part, why


def permanent_system_matches(profile, board, rootfs_type, mtd_text):
    mtd = parse_mtd(mtd_text)
    partitions_ok = all(
        name in mtd and mtd[name]["size"] == size
        for name, (_start, size) in profile.openwrt_partitions.items())
    return (board.strip() == profile.openwrt_board
            and rootfs_type.strip() == "overlay" and partitions_ok)


def installed_revision(host):
    """The build revision the running system reports, or ""."""
    _rc, out = ssh(host, "cat /etc/openwrt_version 2>/dev/null", check=False)
    return out.strip()


def require_expected_revision(host, expected):
    """Refuse to call a flash done when a different build came up.

    The release publishes `version.buildinfo`, the same revision string a built
    system carries in `/etc/openwrt_version`, so this compares what was
    requested with what actually booted. An unknown expected revision is logged,
    not failed: a release that does not publish the asset gives us nothing to
    compare.
    """
    got = installed_revision(host)
    if not expected:
        log(f"[3] installed revision: {got or 'unknown'}")
        return got
    if got != expected:
        raise Abort(
            f"the router came up on revision {(got or 'unknown')!r}, not the "
            f"{expected!r} this run wrote. Do not report this as a completed "
            "update: check /etc/openwrt_version on the device first.")
    log(f"[3] installed revision matches the release: {got}")
    return got


def verify_permanent_system(profile, interface=None, fallback=None, host=None,
                            deadline_s=600, router_mac=None,
                            expected_revision="", host_iface=None):
    """Rediscover and prove the permanent system without writing anything.

    These checks log in with the configured root password. The router's DHCP
    makes `fallback` this host's gateway on the cable, and that is accepted
    only where it cannot leak the password: none is configured, or the address
    still answers from the MAC the RAM stage recorded (router_mac).

    host_iface: a pinned `host` that is reached on the cable the router serves
    DHCP on (an in-place update keeps the router's address). It is accepted as
    this host's gateway on the same terms as `fallback`."""
    if not interface and not host:
        raise Abort("permanent verification needs --verify-interface or an "
                    "explicit OpenWrt host")
    where = interface or host
    log(t("[3] waiting up to {seconds}s for permanent OpenWrt on {where}",
          seconds=deadline_s, where=where))
    # A key login sends nothing secret, so it is treated like the empty
    # password for the gateway rule; the host key check in KeyAuth identifies
    # the device. A MAC on record is still bound under key auth: two routers
    # restored from one backup share a host key (/etc/dropbear is kept), and
    # what follows the check (the package reinstall) acts on the device.
    secret = any(SSH_PASSWORDS) and key_auth() is None
    gateway_ok = bool(fallback) and (bool(router_mac) or not secret)
    mac = router_mac if secret or key_auth() is not None else None
    router_iface = interface if gateway_ok else None
    if host and not interface and host_iface and (router_mac or not secret):
        router_iface = host_iface
    if fallback and not gateway_ok:
        log(f"[3] no RAM-stage MAC recorded: {fallback} is not offered the "
            "root password while it is this host's gateway")
    end = time.time() + deadline_s
    last = "no OpenWrt peer discovered"
    while time.time() < end:
        candidate = host
        if interface:
            try:
                candidate = wait_and_discover(
                    interface, deadline_s=min(30, max(1, int(end - time.time()))),
                    fallback=fallback, router_gateway_ok=gateway_ok,
                    router_mac=mac)
            except Abort as exc:
                last = str(exc)
                continue
        try:
            check_is_openwrt_ram(candidate, router_iface=router_iface,
                                 router_mac=mac)
        except Abort as exc:
            last = str(exc)
            time.sleep(5)
            continue
        rc1, board = ssh(
            candidate, ". /lib/functions.sh 2>/dev/null; board_name",
            check=False)
        rc2, rtype = ssh(
            candidate, ". /lib/upgrade/common.sh 2>/dev/null; rootfs_type",
            check=False)
        rc3, mtd_text = ssh(candidate, "cat /proc/mtd", check=False)
        if rc1 == rc2 == rc3 == 0 and permanent_system_matches(
                profile, board, rtype, mtd_text):
            log(f"[3] installed board={board.strip()} rootfs_type=overlay")
            require_expected_revision(candidate, expected_revision)
            log(t("[+] OpenWrt is installed on NAND."))
            return candidate
        failures = [(name, rc, output) for name, rc, output in
                    (("board_name", rc1, board), ("rootfs_type", rc2, rtype),
                     ("partition table", rc3, mtd_text)) if rc]
        if failures:
            last = "; ".join(f"{name}: exit {rc}: {output.strip()}"
                             for name, rc, output in failures)
            log(t("[3] verification commands failed on {host}: {error}",
                  host=candidate, error=last))
            # Only exit 255 is SSH itself failing. A refused key will not be
            # accepted on the next try, so that stops here; a dropped
            # connection, or a command that failed on a box still booting, is
            # retried until the deadline like any other not-yet.
            if key_auth() is not None and any(
                    key_failure(rc, output) == "auth" for _n, rc, output in failures):
                raise Abort(t("Key verification failed: {error}. Check the key/ssh-agent "
                              "and trust this exact address with a manual SSH login first.", error=last))
            time.sleep(10)
            continue
        last = (f"board={board.strip()!r} rootfs={rtype.strip()!r}; expected "
                f"board={profile.openwrt_board!r}, rootfs='overlay', and the "
                "profile partition sizes")
        log(f"[3] system is reachable but not the permanent target yet: {last}")
        time.sleep(10)
    raise Abort(f"permanent OpenWrt was not verified on {where}: {last}")


def require_new_boot(host, boot_id_before):
    """Abort unless `host` booted again since boot_id_before was read."""
    if not boot_id_before:
        return
    rc, now = ssh(host, "cat /proc/sys/kernel/random/boot_id", check=False)
    if rc != 0 or not now.strip():
        raise Abort(f"cannot read {host}'s boot id to prove it rebooted: {now!r}")
    if now.strip() == boot_id_before.strip():
        raise Abort(f"{host} has the same boot id as before sysupgrade was "
                    "launched: it has not rebooted, so the new release is not "
                    "running")
    log("[3] the router rebooted since sysupgrade was launched")


def rerun_command(*arguments):
    """This script's command line, as the operator's own shell would need it."""
    if hostnet.is_windows():
        return subprocess.list2cmdline(
            ["py", "-3", os.path.realpath(__file__), *arguments])
    return shlex.join(["python3", os.path.realpath(__file__), *arguments])


# The manifest of the run in progress, for the hint printed if it fails.
_ACTIVE_MANIFEST = None


def continuation_hint(manifest_path=None, error=None):
    """How to carry on after a failure, once there is a way to.

    Before pre-flight the one-shot trigger may or may not be spent, so nothing
    general can be said, and once sysupgrade has started flash() prints the
    read-only continuation itself. A failure that a rerun would only meet again
    (`error`, when given) gets no hint either.
    """
    if isinstance(error, (BootEnvUnreadable, NandUnreadable, NeedsOptIn)):
        return None
    path = manifest_path or _ACTIVE_MANIFEST
    if not path:
        return None
    try:
        manifest = load_resume_manifest(path)
    except Abort:
        return None
    phase = manifest.get("phase")
    if phase == "preflight-complete":
        return t("[!] to continue this install, run: {command}\n"
                 "    The router reconnects by itself; after a lost link that can "
                 "take up to 30 minutes.",
                 command=rerun_command("--resume-manifest", path))
    if phase == "pivot-complete":
        hint = t("[!] the router is in the RAM installer; to continue, run: {command}",
                 command=rerun_command("--stage", "flash", "--resume-manifest", path))
        port = wan_port_hint(manifest, error)
        return f"{hint}\n{port}" if port else hint
    return None


def wan_port_hint(manifest, error):
    """Ask about the cable when a wired install lost the RAM system.

    Stock firmware auto-detects which port is WAN, and if none are connected to
    a WAN uplink, it seems to respond to DHCP on any port. However, OpenWrt
    claims a fixed port (the profile's wan_port) as the WAN port - it does not
    answer DHCP on this port, and the firewall rejects SSH connections.

    This causes the script to fail while waiting for the RAM installer."""
    if not isinstance(error, RouterNotFound):
        return None
    if manifest.get("transport") != "wired":
        return None
    try:
        port = devices.get_profile(manifest.get("profile")).wan_port
    except ValueError:              # none recorded, or not one we know
        return None
    if not port:
        return None
    return t("[!] wired install: is the cable in the port OpenWrt uses as WAN "
             "({port})? Move the cable to another port, then run the command "
             "above.",
             port=port)


def verification_command(manifest_path, interface=None, host=None):
    """The verification-only continuation. Under key auth, with the router's
    address known, it verifies by key too: a password would not be accepted."""
    command = ["--verify-only", os.path.abspath(manifest_path)]
    if interface:
        command.extend(("--verify-interface", interface))
    auth = key_auth()
    if auth is not None and host:
        command.extend(("--verify-host", host,
                        "--verify-ssh-key", auth.identity or "agent"))
        if auth._aliased(host):
            command.extend(("--verify-ssh-alias", auth.alias))
    return rerun_command(*command)


def ssh_config_value(alias, key):
    """What `ssh -G` resolves `key` to for `alias`, from ~/.ssh/config."""
    try:
        result = subprocess.run(["ssh", "-G", alias], capture_output=True,
                                text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Abort(f"cannot read the OpenSSH configuration for {alias!r}: {exc}") from exc
    if result.returncode:
        raise Abort(f"cannot read the OpenSSH configuration for {alias!r}: "
                    f"{result.stderr.strip()}")
    for line in result.stdout.splitlines():
        name, _, value = line.partition(" ")
        if name.lower() == key.lower():
            return value.strip()
    return ""


# An interface name or a Windows interface index, as a link-local scope id.
SCOPE_ID = re.compile(r"[A-Za-z0-9_.-]+")


def numeric_address(text):
    """ipaddress.ip_address of an operator-given address, scope id included.

    ipaddress takes anything after "%" as the scope ("fe80::1%;reboot"); only
    an interface name or index is let through here. Raises ValueError."""
    address, sep, scope = text.partition("%")
    ip = ipaddress.ip_address(address)
    if sep and (ip.version != 6 or not SCOPE_ID.fullmatch(scope)):
        raise ValueError(f"not an interface as the scope of {text!r}")
    return ip


def require_alias_matches(alias, host):
    """An --ssh-alias must log in as root to the very address that is checked.

    Every network check (gateway, banner, MAC) is made against the numeric
    `host`; an alias that resolved elsewhere would log in to a device none of
    them looked at."""
    resolved = ssh_config_value(alias, "hostname")
    try:
        same = (ipaddress.ip_address(resolved.split("%", 1)[0])
                == ipaddress.ip_address(host.split("%", 1)[0]))
    except ValueError:
        same = False
    if not same:
        raise Abort(t("the SSH alias {alias} connects to {resolved}, not {host}; "
                      "nothing was contacted", alias=alias, resolved=resolved or "?",
                      host=host))
    user = ssh_config_value(alias, "user")
    if user != "root":
        raise Abort(t("the SSH alias {alias} logs in as {user}, not root; set "
                      "\"User root\" for it in ~/.ssh/config", alias=alias,
                      user=user or "?"))


def build_sysupgrade_launcher(opts):
    return ("#!/bin/sh\n"
            "echo started > /tmp/xiaomi-sysupgrade.status\n"
            "i=0\n"
            "while [ ! -e /tmp/xiaomi-sysupgrade.ack ] && [ $i -lt 120 ]; do\n"
            "  i=$((i+1)); sleep 1\n"
            "done\n"
            "[ -e /tmp/xiaomi-sysupgrade.ack ] || { "
            "echo fail:no-ack > /tmp/xiaomi-sysupgrade.status; exit 1; }\n"
            "echo acknowledged > /tmp/xiaomi-sysupgrade.status\n"
            f"exec /sbin/sysupgrade {opts or '-n '}/tmp/fw.bin\n")


def launch_sysupgrade(host, opts, manifest_path, verify_interface, run_ssh,
                      run_scp, where="the router"):
    """Start sysupgrade on `host`, detached, and prove that it started.

    Detached, deliberately: a dropped session must not be able to tear the NAND
    write. The launcher waits for an acknowledgement before it execs sysupgrade,
    and the acknowledgement is only sent once the manifest records
    "flash-started", so a run that dies in between leaves a launcher that times
    out without writing. `opts` is passed to sysupgrade as is; an empty one
    means -n (see build_sysupgrade_launcher).
    """
    import tempfile
    script_body = build_sysupgrade_launcher(opts)
    with tempfile.TemporaryDirectory() as tmp:
        launcher = os.path.join(tmp, "run-sysupgrade.sh")
        with open(launcher, "w", encoding="utf-8", newline="\n") as output:
            output.write(script_body)
        run_scp(host, launcher, "/tmp/run-sysupgrade.sh")
    # The probe has to tell "nothing is running" from "I cannot tell". A bare
    # `pgrep ... | head -1` takes head's status, so a BusyBox without pgrep
    # prints "not found" to stderr, leaves the output empty, and reads as idle.
    _rc, probe = run_ssh(
        host,
        "if command -v pgrep >/dev/null 2>&1; then "
        "p=$(pgrep -f '[s]ysupgrade' | head -1); echo \"probe=pgrep busy=${p:-none}\"; "
        "elif command -v ps >/dev/null 2>&1; then "
        "p=$(ps w 2>/dev/null | grep '[s]ysupgrade' | grep -v grep | head -1); "
        "echo \"probe=ps busy=${p:-none}\"; "
        "else echo \"probe=none busy=unknown\"; fi",
        check=False)
    if "busy=" not in probe or "busy=unknown" in probe:
        raise Abort(f"cannot tell whether sysupgrade is already running on {where} "
                    f"({probe!r}); refusing to start a second writer")
    if "busy=none" not in probe:
        raise Abort(f"sysupgrade is already running ({probe.strip()})")
    run_ssh(host, "chmod 700 /tmp/run-sysupgrade.sh; "
                  "rm -f /tmp/xiaomi-sysupgrade.status /tmp/xiaomi-sysupgrade.ack",
            check=True)
    rc, out = run_ssh(
        host,
        "start-stop-daemon -S -b -x /tmp/run-sysupgrade.sh; rc=$?; "
        "i=0; while [ $i -lt 10 ]; do "
        "s=$(cat /tmp/xiaomi-sysupgrade.status 2>/dev/null); "
        "[ -n \"$s\" ] && break; i=$((i+1)); sleep 1; done; "
        "printf 'rc=%s status=%s\\n' \"$rc\" \"$s\"",
        timeout=30, check=False)
    log(f"[3] launch: {out.strip() or 'no output'}")
    if "rc=0" not in out or "status=started" not in out:
        raise Abort(
            "sysupgrade start marker was not observed. Do not power-cycle; "
            f"inspect {where} before retrying.")
    log("[3] durable sysupgrade start marker observed")
    if not manifest_path:
        raise Abort("no resume manifest is available to record that sysupgrade "
                    "was launched; the device has not been acknowledged and "
                    "will time out without writing")
    update_resume_phase(manifest_path, "flash-started")
    log(f"[3] resume phase -> flash-started ({manifest_path})")
    rc, ack = run_ssh(host, "touch /tmp/xiaomi-sysupgrade.ack && echo ack-sent",
                      timeout=10, check=False)
    if rc != 0 or "ack-sent" not in ack:
        raise Abort("could not acknowledge sysupgrade start. Its outcome is "
                    "uncertain; do not launch sysupgrade again. Use the "
                    "verification-only continuation after the router settles: "
                    f"{verification_command(manifest_path, verify_interface)}")


def flash(host, rel, images, assume_yes, profile, image_cache, cfg_tar=None,
          manifest_path=None, transport="wired", verify_interface=None,
          permanent_wifi_ssid=None, verify_fallback=None,
          verify_transport=None, router_iface=None, expected_revision="",
          allow_8bit_nand=False, verify_host=None, verify_host_iface=None):
    """router_iface: the router-facing interface on a wired install, where the
    RAM system's own DHCP makes it this host's gateway (gateway_conflict).
    allow_8bit_nand: the operator's ECC_OPT_IN (see require_flashable_nand).
    verify_host: verify the permanent system at this address instead of
    rediscovering it (updater.py under key auth: known_hosts vouches for that
    address, not for whatever link-local discovery finds), reached through
    verify_host_iface. Returns the address the permanent system was verified at."""
    log(t("\n=== stage 3: flash (sysupgrade from the RAM system) ==="))

    # Everything up to the sysupgrade launch talks to the RAM system, which is
    # offered only its own empty password -- see RAM_PASSWORDS.
    def ram_ssh(*a, **kw):
        return ssh(*a, passwords=RAM_PASSWORDS, **kw)

    def ram_scp(*a, **kw):
        return scp_to(*a, passwords=RAM_PASSWORDS, **kw)

    if verify_transport == "wifi" and not permanent_wifi_ssid:
        raise Abort("Wi-Fi final verification needs a configured permanent "
                    "SSID; refusing to launch sysupgrade because the installed "
                    "system would be unreachable")
    if not verify_interface:
        raise Abort("final verification needs --verify-interface before "
                    "sysupgrade can be launched")
    if not wait_for_openwrt(host, router_iface=router_iface,
                            passwords=RAM_PASSWORDS):
        raise RouterNotFound(
            f"nothing answering ssh on {host}. If the release initramfs does "
            "not bring the radios up, this needs a LAN cable -- see the note "
            "in the README about the installer Wi-Fi build.")

    _rc, board = ram_ssh(host, ". /lib/functions.sh 2>/dev/null; board_name")
    _rc, rtype = ram_ssh(host, ". /lib/upgrade/common.sh 2>/dev/null; rootfs_type")
    _rc, mtdtext = ram_ssh(host, "cat /proc/mtd")
    log(f"[3] board_name={board!r} rootfs_type={rtype!r}")
    if board.strip() != profile.openwrt_board:
        raise Abort(f"board_name is {board!r}, expected {profile.openwrt_board}")
    if rtype.strip() != "tmpfs":
        raise Abort(f"rootfs_type is {rtype!r}, not tmpfs -- this is not the RAM "
                    "system this stage writes from")
    mtd = parse_mtd(mtdtext)
    if not mtd:
        raise Abort("/proc/mtd is empty on the RAM system: the kernel did not "
                    "probe the NAND. This is the second-source flash problem -- "
                    "power-cycle to fall back to stock and use a build that "
                    "carries this part's spinand entry.")
    log(f"[3] OpenWrt sees {len(mtd)} partitions incl. "
        f"{[p for p in mtd if p in ('ubi_kernel', 'rootfs')]}")
    log("[3] the NAND probed under OpenWrt -- the flash chip is supported")

    # The box is now identified (empty-password login, board, tmpfs). Its MAC
    # is what lets verification offer the installed system the configured
    # root password at an address that is also this host's gateway.
    router_mac = neighbour_mac(host, router_iface)
    if router_mac:
        log(f"[3] RAM system MAC: {router_mac}")
        if manifest_path:
            update_resume_fields(manifest_path, router_mac=router_mac)
    else:
        log(f"[3] could not read {host}'s MAC from the neighbour table")

    require_flashable_nand(
        nand_geometry(lambda cmd: ram_ssh(host, cmd, check=False)),
        rel, images, allow_8bit_nand, manifest_path)
    raw_ft = openwrt_flash_type(lambda cmd: ram_ssh(host, cmd, check=False))
    # A manifest from before this was recorded, or from updater.py, which has
    # no stock pre-flight, has none to compare with.
    recorded = (load_resume_manifest(manifest_path).get("flash_type")
                if manifest_path and os.path.exists(manifest_path) else None)
    if recorded and recorded != release.normalise_flash_type(raw_ft):
        raise Abort(
            f"OpenWrt reads flash_type 0x{release.normalise_flash_type(raw_ft)}"
            f", but stock reported 0x{recorded} in pre-flight. Either this is "
            "not the router that pre-flight checked, or the two read different "
            "copies of the boot environment. Refusing to flash.")
    ft, part, why = require_permanent_nand_support(
        raw_ft, rel, profile, image_cache)
    log(f"[3] permanent-image NAND gate: PASS -- {why}")

    if verify_transport == "wifi":
        log(t("[3] after the RAM installer network disappears, join permanent "
              "SSID {ssid!r}; final verification will wait on {iface} (the "
              "password is not printed)",
              ssid=permanent_wifi_ssid, iface=verify_interface))
    elif transport == "wifi":
        log(t("[3] after the RAM installer network disappears, connect the "
              "router to {iface}; final verification requires that wired "
              "interface", iface=verify_interface))

    img = images["sysupgrade"]
    confirm(t("write {image} to NAND? This is the point of no return.",
              image=img["name"]),
            assume_yes)

    ram_scp(host, img["path"], "/tmp/fw.bin")
    _rc, out = ram_ssh(host, "sha256sum /tmp/fw.bin", timeout=300)
    if img["sha256"] not in out:
        raise Abort(f"uploaded image sha256 mismatch: {out!r}")
    log(f"[3] uploaded and verified: {img['sha256'][:16]}...")

    ram_ssh(host, "sysupgrade -T /tmp/fw.bin", timeout=300)
    log("[3] sysupgrade -T accepted the image")

    opts = ""
    if cfg_tar:
        ram_scp(host, cfg_tar, "/tmp/cfg.tar.gz")
        rc, out = ram_ssh(host,
                          "gzip -t /tmp/cfg.tar.gz && tar tzf /tmp/cfg.tar.gz",
                          timeout=60, check=False)
        if rc != 0:
            raise Abort(f"the config tarball did not survive the upload: {out}")
        log(f"[3] first-boot config uploaded: {out.strip()}")
        opts = "-f /tmp/cfg.tar.gz "

    # -f wins over -n in sysupgrade (it forces SAVE_CONFIG=1 and uses the given
    # archive), so the two are not combined.
    launch_sysupgrade(host, opts, manifest_path, verify_interface,
                      ram_ssh, ram_scp, where="the RAM system")
    log(t("[3] do not touch the power"))
    log(t("[3] it reformats both UBIs, writes kernel+rootfs, sets the boot flags "
          "and reboots"))

    time.sleep(60)
    try:
        if verify_host:
            found = verify_permanent_system(
                profile, host=verify_host, host_iface=verify_host_iface,
                expected_revision=expected_revision)
        else:
            found = verify_permanent_system(
                profile, interface=verify_interface, fallback=verify_fallback,
                host=host if not verify_interface else None,
                router_mac=router_mac, expected_revision=expected_revision)
    except Abort as exc:
        log(t("[!] sysupgrade was launched; do not run the flash stage again"))
        log(t("[!] verification-only continuation:"))
        log("    " + verification_command(manifest_path, verify_interface,
                                         host=verify_host))
        raise
    update_resume_phase(manifest_path, "flash-complete")
    return found


# ---- driver -----------------------------------------------------------------


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="Install a selected OpenWrt image on a supported Xiaomi router.")
    ap.add_argument(
        "--release", "--tag", dest="tag", default=None,
        help="OpenWrt release tag or 'latest' (default: latest published release)")
    ap.add_argument(
        "--interface", "--discover", dest="discover", metavar="IFACE",
        help="router-facing network interface (normally detected automatically)")
    ap.add_argument(
        "--transport", choices=("auto", "wired", "wifi"), default="auto",
        help="installation transport (default: detect from the interface)")
    ap.add_argument("--host", default=None,
                    help="stock router address (default: profile address)")
    ap.add_argument("--attacker", default=None,
                    help="callback IPv4 address on the router-facing interface "
                         "(normally route-derived)")
    ap.add_argument("--wifi-ssid", default=None,
                    help="configure this SSID on the installed system")
    ap.add_argument("--wifi-key", default=None,
                    help="installed WPA2 passphrase, 8-63 characters")
    ap.add_argument("--wifi-country", default=None,
                    help="two-letter regulatory domain, for example BR")
    ap.add_argument("--root-password", default=None,
                    help="set the installed system's root password")
    ap.add_argument("--configure", action="store_true",
                    help="prompt for installed Wi-Fi and root credentials")
    ap.add_argument(
        "--verify-only", metavar="RESUME_JSON",
        help="verify an already-started install without launching sysupgrade")
    ap.add_argument(
        "--verify-interface", metavar="IFACE",
        help="interface for permanent-system verification (default: install interface)")
    ap.add_argument("--dry-run", action="store_true",
                    help="download and verify the selected release; do not contact the router")
    ap.add_argument("--yes", action="store_true",
                    help="skip write and reboot confirmation prompts")
    ap.add_argument("--list-interfaces", action="store_true",
                    help="list Windows adapter names, indices and IPv4 addresses, "
                         "then exit")
    ap.add_argument("--lang", choices=i18n.LANGUAGES, default="auto",
                    help="language for prompts and instructions (default: system)")

    # Recovery and development controls. They remain accepted for interrupted
    # runs, but the normal installation path does not need to expose them.
    hidden = argparse.SUPPRESS
    ap.add_argument("--device", default="rd03v2", choices=tuple(devices.PROFILES),
                    help=hidden)
    ap.add_argument("--verify-ssh-key", metavar="PATH_OR_agent",
                    help="with --verify-only: log in with this OpenSSH key file, or "
                         "'agent' for ssh-agent and your default OpenSSH identities; "
                         "requires a trusted host key")
    ap.add_argument("--verify-host", metavar="ADDRESS",
                    help="with --verify-only and --verify-ssh-key: verify this address without discovery")
    ap.add_argument("--verify-ssh-alias", metavar="NAME",
                    help="with --verify-host: connect ssh to this ~/.ssh/config Host, "
                         "which must resolve to --verify-host and log in as root")
    ap.add_argument("--openwrt-host", default=None, help=hidden)
    ap.add_argument("--stage", default="all",
                    choices=("preflight", "pivot", "flash", "verify", "all"),
                    help=hidden)
    # v1.x only: the last v1.x release predates five releases of v2.x, which
    # publishes a single image regardless of either of these (see
    # IMAGE_FLAVOURS and release.py's Release.name_for). Still accepted for
    # that line, just no longer advertised -- there is nothing current to
    # point it at.
    ap.add_argument(
        "image", nargs="?", choices=tuple(IMAGE_FLAVOURS), help=hidden)
    ap.add_argument("--flavour", choices=("default", "nss"), default=None,
                    help=hidden)
    ap.add_argument("--no-wifi-initramfs", action="store_true", help=hidden)
    ap.add_argument("--offline", action="store_true", help=hidden)
    ap.add_argument("--images", default="images", help=hidden)
    ap.add_argument("--outdir", default=None, help=hidden)
    ap.add_argument("--serve-port", type=int, default=8000, help=hidden)
    ap.add_argument("--shell-port", type=int, default=4444, help=hidden)
    ap.add_argument("--file-port", type=int, default=4445, help=hidden)
    ap.add_argument("--id", default="ota0001", help=hidden)
    ap.add_argument("--skip-init", action="store_true", help=hidden)
    ap.add_argument("--skip-exploit", action="store_true", help=hidden)
    ap.add_argument("--settle", type=int, default=90, help=hidden)
    ap.add_argument("--session-token", default=None, help=hidden)
    ap.add_argument("--resume-manifest", default=None, help=hidden)
    ap.add_argument("--standalone-flash", action="store_true", help=hidden)
    ap.add_argument("--recover-stale-lock", action="store_true", help=hidden)
    ap.add_argument(
        ECC_OPT_IN, dest="allow_untested_8bit_nand", action="store_true",
        help="go ahead on a unit whose NAND stock runs with 8-bit ECC (a "
             "128-byte spare area). No such unit has installed a release yet: "
             "if its bootloader cannot read what OpenWrt writes, it will not "
             "boot and needs TFTP or UART recovery (issue #7)")
    ap.add_argument("--config-tar", default=None, help=hidden)
    args = ap.parse_args(argv)

    if args.verify_only:
        if args.resume_manifest:
            ap.error("--verify-only conflicts with --resume-manifest")
        if args.stage != "all":
            ap.error("--verify-only conflicts with --stage")
        if args.dry_run:
            ap.error("--verify-only contacts the router and conflicts with --dry-run")
        args.resume_manifest = args.verify_only
        args.stage = "verify"

    legacy_image = {"default": "standard", "nss": "nss"}.get(args.flavour)
    if args.image and legacy_image and args.image != legacy_image:
        ap.error(f"image {args.image!r} conflicts with --flavour {args.flavour!r}")
    args.image = args.image or legacy_image or "standard"
    args.flavour = IMAGE_FLAVOURS[args.image]
    args.tag = args.tag or devices.get_profile(args.device).default_release
    if args.no_wifi_initramfs:
        if args.transport == "wifi":
            ap.error("--transport wifi conflicts with --no-wifi-initramfs")
        args.transport = "wired"
    return args


def detect_transport(interface, sysfs_root="/sys/class/net"):
    """Classify a network interface without sending network traffic."""
    if not interface:
        raise Abort("cannot detect transport without a network interface")
    if hostnet.is_windows():
        try:
            return "wifi" if hostnet.adapter(interface)["wireless"] else "wired"
        except hostnet.NetworkError as exc:
            raise Abort(str(exc)) from exc
    if sys.platform == "darwin" and sysfs_root == "/sys/class/net":
        try:
            return macnet.transport(interface)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            raise Abort(str(exc)) from exc
    device = os.path.join(sysfs_root, interface)
    if not os.path.isdir(device):
        raise Abort(f"network interface {interface!r} does not exist")
    wireless = os.path.join(sysfs_root, interface, "wireless")
    return "wifi" if os.path.isdir(wireless) else "wired"


def interface_ipv4_networks(interface):
    """Return IPv4 interface objects assigned to one operator-side link."""
    if hostnet.is_windows():
        try:
            return [ipaddress.ip_interface(address)
                    for address in hostnet.adapter(interface)["ipv4"]]
        except (hostnet.NetworkError, ValueError) as exc:
            raise Abort(str(exc)) from exc
    try:
        result = subprocess.run(
            ["ip", "-o", "-4", "addr", "show", "dev", interface],
            capture_output=True, text=True, timeout=5)
    except Exception as exc:                                    # noqa: BLE001
        raise Abort(f"cannot inspect IPv4 addresses on {interface}: {exc}")
    if result.returncode != 0:
        raise Abort(f"cannot inspect IPv4 addresses on {interface}: "
                    f"{result.stderr.strip() or 'ip failed'}")
    networks = []
    for line in result.stdout.splitlines():
        match = re.search(r"\binet\s+(\S+)", line)
        if match:
            try:
                networks.append(ipaddress.ip_interface(match.group(1)))
            except ValueError:
                continue
    return networks


def canonical_interface(interface):
    """The name routes and neighbours report for an operator-chosen interface.

    Windows accepts an alias or a numeric index, but every later comparison
    (route, gateway, callback) is against the alias.
    """
    if not (interface and hostnet.is_windows()):
        return interface
    try:
        return hostnet.adapter(interface)["name"]
    except hostnet.NetworkError as exc:
        raise Abort(str(exc)) from exc


def password_env(password):
    """Environment for `sshpass -e`, so the secret never reaches argv.

    `sshpass -p <password>` puts it in /proc/<pid>/cmdline, readable by any
    local user for the life of the process, and in the transcript's argv line.
    """
    env = dict(os.environ)
    env["SSHPASS"] = password or ""
    return env


def absorb_secret_env(args):
    """Fill a secret from the environment when no flag carried it.

    The wizard launches these tools, and an argument is visible to every local
    user; passing it in the environment keeps it out of argv. The variable is
    consumed so that nothing this process spawns inherits it either.
    """
    args.root_password = (getattr(args, "root_password", None)
                          or os.environ.pop("RD03V2_ROOT_PASSWORD", None))
    if hasattr(args, "wifi_key"):
        args.wifi_key = (args.wifi_key
                         or os.environ.pop("RD03V2_WIFI_KEY", None))
    return args


def require_host_tools(password=False, key=False):
    """Fail before touching the router if this host cannot talk to it.

    On Linux every one of these is used by the first contact with the router,
    so a missing tool belongs here rather than in a failure after the pivot.
    `sshpass` is required because every Linux SSH call disables pubkey auth and
    offers a password. `openssl` is only needed to hash a root password.
    With key=True (KeyAuth) the system OpenSSH is used and no password is
    offered, so neither sshpass nor openssl is needed, on Windows either.
    """
    if key:
        needed = ["ssh", "scp"] + ([] if hostnet.is_windows() else ["ip"])
        missing = [tool for tool in needed if shutil.which(tool) is None]
        if missing:
            raise Abort("this host is missing " + ", ".join(missing)
                        + "; install them before the router is touched")
        return
    if hostnet.is_windows():
        try:
            winssh.dependencies()
        except winssh.SSHError as exc:
            raise Abort(str(exc)) from exc
        return
    needed = ["ssh", "scp", "sshpass", "ip"]
    if password:
        needed.append("openssl")
    missing = [tool for tool in needed if shutil.which(tool) is None]
    if password and sys.platform == "darwin" and not macnet.openssl_ready():
        raise Abort('macOS needs OpenSSL 3 ahead of Apple\'s LibreSSL in PATH, which '
                    'lacks `openssl passwd -6`. Apple Silicon: brew install openssl@3; '
                    'export PATH="$(brew --prefix openssl@3)/bin:$PATH". Intel: '
                    'sudo port install openssl3, with /opt/local/bin first in PATH.')
    if missing:
        raise Abort("this host is missing " + ", ".join(missing)
                    + "; install them before the router is touched")


def callback_address(host, interface, override=None):
    """Choose a callback only when the selected link owns the stock route.

    Control requests and the one-shot callback must traverse the same
    router-facing interface. On a multihomed host, silently choosing another
    route can consume the trigger with an unreachable address in the stager.
    """
    routed_interface = chain.local_interface(host)
    if not routed_interface:
        raise Abort(f"cannot determine the route to {host}; configure the "
                    "router-facing link before running the exploit")
    if interface and routed_interface != interface:
        raise Abort(t(
            "--interface {interface} does not match the kernel route to {host} "
            "via {routed}. Disconnect the competing link or correct the route "
            "before consuming the one-shot trigger.",
            interface=interface, host=host, routed=routed_interface))
    selected_interface = interface or routed_interface
    raw_address = override or chain.local_ip(host)
    if not raw_address:
        raise Abort("cannot determine this host's callback address; pass "
                    "--attacker ADDRESS after verifying the selected route")
    try:
        address = ipaddress.ip_address(raw_address)
    except ValueError:
        raise Abort(f"callback address {raw_address!r} is not numeric IPv4")
    if address.version != 4:
        raise Abort(f"callback address {raw_address!r} is not IPv4")
    if address.is_unspecified or address.is_loopback or address.is_multicast:
        raise Abort(f"callback address {address} is not a usable unicast address")

    assigned = interface_ipv4_networks(selected_interface)
    own = next((item for item in assigned if item.ip == address), None)
    if own is None:
        shown = ", ".join(str(item.ip) for item in assigned) or "none"
        raise Abort(f"callback address {address} is not assigned to "
                    f"{selected_interface} (assigned: {shown})")
    if (own.network.prefixlen <= 30
            and address in (own.network.network_address,
                            own.network.broadcast_address)):
        raise Abort(f"callback address {address} is not a host address on "
                    f"{own.network}")
    return str(address)


def prompt_firstboot(args):
    """Collect optional installed-system settings without a long command line."""
    if not sys.stdin.isatty():
        raise Abort("--configure needs an interactive terminal")
    print(t("\nInstalled-system configuration (root password and SSID may be blank)"))
    if args.root_password is None:
        args.root_password = getpass.getpass(t("OpenWrt root password: ")) or None
    if args.wifi_ssid is None:
        args.wifi_ssid = input(t("OpenWrt Wi-Fi SSID: ")).strip() or None
    if args.wifi_ssid:
        if args.wifi_key is None:
            args.wifi_key = getpass.getpass(t("OpenWrt Wi-Fi password: "))
        if args.wifi_country is None:
            args.wifi_country = input(t(
                "Wi-Fi country code (required when SSID is set, for example BR): "
            )).strip().upper()
    return args


def ssid_from_config_archive(path, profile):
    """The SSID an installer-generated config archive enables, or ""."""
    import tarfile
    member_name = f"etc/uci-defaults/{profile.firstboot_script}"
    try:
        with tarfile.open(path, "r:gz") as archive:
            source = archive.extractfile(member_name)
            body = source.read().decode("utf-8") if source else ""
    except (OSError, KeyError, tarfile.TarError, UnicodeDecodeError):
        return ""
    match = re.search(r"uci -q set wireless\.\$vif\.ssid=(.+)$", body, re.M)
    if not match:
        return ""
    text = match.group(1).strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        text = text[1:-1].replace("'\\''", "'")
    return text


def validate_wifi_config_archive(path, profile, ssid):
    """Prove that an existing installer archive enables the declared SSID."""
    import tarfile
    member_name = f"etc/uci-defaults/{profile.firstboot_script}"
    try:
        with tarfile.open(path, "r:gz") as archive:
            member = archive.getmember(member_name)
            source = archive.extractfile(member)
            body = source.read().decode("utf-8") if source else ""
    except (OSError, KeyError, tarfile.TarError, UnicodeDecodeError) as exc:
        raise Abort(f"cannot validate Wi-Fi config archive {path}: {exc}")
    required = (
        "uci -q set wireless.$dev.disabled='0'",
        "uci -q set wireless.$vif.disabled='0'",
        f"uci -q set wireless.$vif.ssid={_sq(ssid)}",
        "uci -q set wireless.$vif.encryption='psk2'",
        "uci -q set wireless.$vif.key=",
        "uci -q commit wireless",
    )
    if any(marker not in body for marker in required):
        raise Abort(f"{path} does not contain the installer-generated Wi-Fi "
                    f"configuration for SSID {ssid!r}")


def require_wifi_firstboot(args, profile, cfg_tar=None):
    """Ensure a Wi-Fi install leaves a reachable permanent system.

    A custom config archive may already contain the credentials, in which case
    only the SSID is needed so the operator knows which network to join.  For a
    normal run, collect the complete first-boot configuration before the
    exploit or any flash write.
    """
    if cfg_tar:
        if not args.wifi_ssid:
            if not sys.stdin.isatty():
                raise Abort(
                    "Wi-Fi installation needs the permanent SSID for reconnect "
                    "and verification; pass --wifi-ssid with --config-tar")
            args.wifi_ssid = input(t(
                "Permanent OpenWrt SSID contained in the config archive: "
            )).strip() or None
        if not args.wifi_ssid:
            raise Abort("a permanent OpenWrt SSID is required for Wi-Fi installation")
        validate_wifi_ssid(args.wifi_ssid)
        validate_wifi_config_archive(cfg_tar, profile, args.wifi_ssid)
        return

    missing = not args.wifi_ssid or args.wifi_key is None or not args.wifi_country
    if missing and not sys.stdin.isatty():
        raise Abort(
            "Wi-Fi installation must configure reachable permanent Wi-Fi before "
            "the exploit runs; use --configure, or pass --wifi-ssid, --wifi-key "
            "and --wifi-country")
    if not args.wifi_ssid:
        print(t("\nWi-Fi installation requires permanent OpenWrt Wi-Fi for final verification."))
        args.wifi_ssid = input(t("OpenWrt Wi-Fi SSID: ")).strip() or None
    if args.wifi_ssid and args.wifi_key is None:
        args.wifi_key = getpass.getpass(t("OpenWrt Wi-Fi password: "))
    if args.wifi_ssid and not args.wifi_country:
        args.wifi_country = input(t(
            "Wi-Fi country code (for example BR): ")).strip().upper()
    validate_firstboot_config(args.wifi_ssid, args.wifi_key, args.wifi_country)


def validate_wifi_ssid(ssid):
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in ssid):
        raise Abort("Wi-Fi SSID must not contain control characters")
    if not 1 <= len(ssid.encode("utf-8")) <= 32:
        raise Abort(t("Wi-Fi SSID must be 1-32 UTF-8 bytes"))


def validate_firstboot_config(ssid, key, country):
    """Validate values against hostapd/WPA limits before any device change."""
    if not ssid:
        if key or country:
            raise Abort("--wifi-key/--wifi-country require --wifi-ssid")
        return
    validate_wifi_ssid(ssid)
    try:
        key_bytes = (key or "").encode("ascii")
    except UnicodeEncodeError:
        raise Abort(t("WPA2 passphrase must contain printable ASCII characters"))
    if not 8 <= len(key_bytes) <= 63 or any(b < 32 or b > 126 for b in key_bytes):
        raise Abort(t("WPA2 passphrase must be 8-63 printable ASCII characters"))
    if not country or not re.fullmatch(r"[A-Z]{2}", country):
        raise Abort(t("Wi-Fi country must be a two-letter uppercase code"))


def load_resume_manifest(path):
    try:
        with open(path) as source:
            data = json.load(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise Abort(f"cannot read resume manifest {path}: {exc}")
    if data.get("version") != 1:
        raise Abort(f"unsupported resume manifest version in {path}")
    return data


def write_resume_manifest(path, args, profile, rel, images, token, cfg_tar):
    data = {
        "version": 1,
        "phase": "prepared",
        "profile": profile.slug,
        "release": rel.tag,
        "image": args.image,
        "flavour": args.flavour,
        "transport": args.transport,
        "interface": args.discover,
        "verify_interface": args.verify_interface,
        "images_dir": os.path.abspath(args.images),
        "offline": args.offline,
        "images": {kind: {"name": item["name"], "sha256": item["sha256"]}
                   for kind, item in images.items()},
        "session_token": token,
        "callback_address": getattr(args, "attacker", None),
        "config_tar": os.path.abspath(cfg_tar) if cfg_tar else None,
        # The SSID is not secret and is needed to explain the post-sysupgrade
        # reconnect.  The passphrase stays only in the mode-0600 config archive.
        "wifi_ssid": args.wifi_ssid,
        "root_password_set": bool(args.root_password),
        "allow_untested_8bit_nand": bool(getattr(args, "allow_untested_8bit_nand", False)),
    }
    _write_resume_data(path, data)
    return data


def _write_resume_data(path, data):
    """Atomically persist resume state, including the containing directory."""
    tmp = path + ".tmp"
    descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as output:
        if not hostnet.is_windows():
            os.fchmod(output.fileno(), 0o600)
        json.dump(data, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(tmp, path)
    # Windows has neither fchmod nor directory descriptors: the file is flushed
    # above and replaced atomically, and folder privacy comes from NTFS ACLs.
    if hostnet.is_windows():
        return
    directory = os.path.dirname(os.path.abspath(path))
    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def update_resume(path, **changes):
    data = load_resume_manifest(path)
    data.update(changes)
    _write_resume_data(path, data)
    return data


def update_resume_phase(path, phase):
    return update_resume(path, phase=phase)


def update_resume_fields(path, **fields):
    return update_resume(path, **fields)


def verify_resume_selection(resume, args, profile, rel, images):
    expected = {
        "profile": profile.slug,
        "release": rel.tag,
        "image": args.image,
        "flavour": args.flavour,
        "transport": args.transport,
    }
    mismatched = {key: (resume.get(key), value) for key, value in expected.items()
                  if resume.get(key) != value}
    for kind, item in images.items():
        recorded = (resume.get("images") or {}).get(kind) or {}
        if recorded.get("name") != item["name"] or recorded.get("sha256") != item["sha256"]:
            mismatched[f"images.{kind}"] = (recorded, {
                "name": item["name"], "sha256": item["sha256"]})
    if mismatched:
        raise Abort(f"resume manifest does not match selected install: {mismatched}")


def main(argv=None):
    os.umask(0o077)
    global VERIFY_SSH_KEY, KEY_AUTH
    VERIFY_SSH_KEY = KEY_AUTH = None
    args = absorb_secret_env(parse_args(argv))
    i18n.set_language(args.lang)
    if args.verify_ssh_key or args.verify_host or args.verify_ssh_alias:
        if not args.verify_only:
            raise Abort(t("--verify-ssh-key and --verify-host require --verify-only"))
        if args.verify_host and not args.verify_ssh_key:
            raise Abort(t("--verify-host requires --verify-ssh-key"))
        if args.verify_ssh_alias and not args.verify_host:
            raise Abort(t("--verify-ssh-alias requires --verify-host"))
        if shutil.which("ssh") is None:
            raise Abort(t("Key verification requires OpenSSH (ssh)"))
        key = args.verify_ssh_key
        if key != "agent":
            key = os.path.abspath(os.path.expanduser(key))
            if not os.path.isfile(key):
                raise Abort(t("SSH private key file does not exist"))
        if args.verify_host:
            try:
                numeric_address(args.verify_host)
            except ValueError as exc:
                raise Abort(t("--verify-host must be a numeric IP address")) from exc
        if args.verify_ssh_alias:
            require_alias_matches(args.verify_ssh_alias, args.verify_host)
        VERIFY_SSH_KEY = key
        KEY_AUTH = KeyAuth(None if key == "agent" else key,
                           alias=args.verify_ssh_alias, alias_for=args.verify_host)
    i18n.tolerate_console_encoding()
    if args.list_interfaces:
        if sys.platform == "darwin" and not hostnet.is_windows():
            try:
                for name, transport in macnet.interfaces().items():
                    # One unreadable port must not hide the others.
                    try:
                        addresses = ", ".join(map(str, interface_ipv4_networks(name)))
                    except Abort:
                        addresses = "IPv4 unreadable"
                    log(f"{name}  {transport}  {addresses or 'no IPv4'}")
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise Abort(str(exc)) from exc
            return 0
        if not hostnet.is_windows():
            raise Abort("--list-interfaces is for Windows; "
                        "use `ip -br addr` on Linux")
        try:
            for adapter in hostnet.adapters():
                if adapter.get("hidden"):    # Teredo, 6to4 and the like
                    continue
                log(f"{adapter['index']:>4}  {adapter['name']}  "
                    f"{'wifi' if adapter['wireless'] else 'wired'}  "
                    f"{', '.join(adapter['ipv4']) or 'no IPv4'}")
        except hostnet.NetworkError as exc:
            raise Abort(str(exc)) from exc
        return 0
    requested_attacker = args.attacker
    # Captured before the profile default fills it in, so flash_stage_host can
    # tell an address the operator typed from the fallback.
    explicit_openwrt_host = args.openwrt_host
    # An interface typed on this run overrides a host an in-place update pinned.
    explicit_verify_interface = args.verify_interface
    if args.resume_manifest:
        args.resume_manifest = os.path.abspath(args.resume_manifest)
    resume = load_resume_manifest(args.resume_manifest) if args.resume_manifest else None
    if resume:
        args.device = resume["profile"]
        args.tag = resume["release"]
        args.image = resume["image"]
        args.flavour = resume["flavour"]
        args.transport = resume["transport"]
        args.discover = resume.get("interface")
        args.images = resume["images_dir"]
        # offline if the interrupted install was, or this resume asks for it
        args.offline = args.offline or bool(resume.get("offline"))
        args.session_token = resume["session_token"]
        args.config_tar = resume.get("config_tar")
        recorded_attacker = resume.get("callback_address")
        if (requested_attacker and recorded_attacker
                and requested_attacker != recorded_attacker):
            raise Abort("--attacker does not match the callback address recorded "
                        "in resume.json")
        args.attacker = recorded_attacker or requested_attacker
        args.verify_interface = (args.verify_interface
                                 or resume.get("verify_interface"))
        args.wifi_ssid = resume.get("wifi_ssid") or args.wifi_ssid
        args.allow_untested_8bit_nand = (args.allow_untested_8bit_nand
                                         or bool(resume.get("allow_untested_8bit_nand")))
        args.configure = False
    profile = devices.get_profile(args.device)
    args.host = args.host or profile.stock_host
    args.openwrt_host = args.openwrt_host or profile.openwrt_host

    cfg_tar = args.config_tar
    outdir = os.path.abspath(
        args.outdir or (os.path.dirname(os.path.abspath(args.resume_manifest))
                        if args.resume_manifest else None)
        or f"install-{time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(outdir, mode=0o700, exist_ok=True)
    os.chmod(outdir, 0o700)
    chain.set_log_sink(open(f"{outdir}/transcript.log", "a" if resume else "w",
                            encoding="utf-8"))
    log(f"[*] output -> {outdir}/")

    args.discover = canonical_interface(args.discover)
    args.verify_interface = canonical_interface(args.verify_interface)
    if not args.dry_run:
        require_host_tools(password=bool(args.root_password) and key_auth() is None,
                           key=key_auth() is not None)

    if not args.discover and (args.stage == "all" or args.transport == "auto"):
        args.discover = chain.local_interface(args.host)
        if args.discover:
            log(f"[*] router-facing interface: {args.discover} (auto-detected)")
    if args.transport == "auto":
        if args.discover:
            args.transport = detect_transport(args.discover)
        elif args.dry_run:
            args.transport = "wired"
            log("[*] no router route found during dry-run; verifying wired images")
        else:
            raise Abort("cannot determine the router-facing interface; pass "
                        "--interface IFACE or --transport wired|wifi")
    if args.stage == "all" and not args.dry_run and not args.discover:
        raise Abort(t("cannot determine the router-facing interface; pass "
                      "--interface IFACE"))
    args.verify_interface = args.verify_interface or args.discover
    via = f" via {args.discover}" if args.discover else ""
    log(f"[*] transport: {args.transport}{via}")

    if (resume and resume.get("root_password_set")
            and args.stage in ("flash", "verify", "all")
            and not args.root_password and key_auth() is None):
        if not sys.stdin.isatty():
            raise Abort("post-install verification needs the configured root "
                        "password; rerun in a terminal")
        args.root_password = getpass.getpass(t(
            "OpenWrt root password used by the original run: "))
    if args.root_password:
        SSH_PASSWORDS.append(args.root_password)

    if args.stage == "verify":
        if not resume:
            raise Abort("--verify-only requires the resume.json from the "
                        "original install")
        phase = resume.get("phase")
        if phase not in ("pivot-complete", "flash-started", "flash-complete"):
            raise Abort(f"resume phase {phase!r} has not reached the RAM pivot")
        if args.verify_host:
            found = verify_permanent_system(
                profile, host=args.verify_host, host_iface=args.verify_interface,
                expected_revision=resume.get("expected_revision", ""))
            require_new_boot(found, resume.get("boot_id"))
            update_resume_phase(args.resume_manifest, "flash-complete")
            return 0
        pinned = resume.get("verify_host")
        if pinned and not explicit_verify_interface:
            # An in-place update kept the router's address: go back to that
            # host, never rediscover a different router on the interface.
            found = verify_permanent_system(
                profile, host=pinned, host_iface=resume.get("verify_host_iface"),
                router_mac=resume.get("router_mac"),
                expected_revision=resume.get("expected_revision", ""))
            require_new_boot(found, resume.get("boot_id"))
            update_resume_phase(args.resume_manifest, "flash-complete")
            return 0
        if args.verify_interface != resume.get("verify_interface"):
            resume = update_resume_fields(
                args.resume_manifest, verify_interface=args.verify_interface)
        verify_transport = (detect_transport(args.verify_interface)
                            if args.verify_interface else None)
        if verify_transport == "wifi" and args.wifi_ssid:
            log(t("[*] join permanent SSID {ssid!r} on {iface}; verification "
                  "will wait without printing its password",
                  ssid=args.wifi_ssid, iface=args.verify_interface))
        if phase == "pivot-complete":
            log("[!] this older/incomplete manifest does not prove sysupgrade "
                "was launched; verification-only will inspect the router and "
                "will not start a write")
        fallback = (profile.openwrt_host
                    if verify_transport == "wired" else None)
        found = verify_permanent_system(
            profile, interface=args.verify_interface, fallback=fallback,
            host=args.openwrt_host if not args.verify_interface else None,
            router_mac=resume.get("router_mac"),
            expected_revision=resume.get("expected_revision", ""))
        require_new_boot(found, resume.get("boot_id"))
        update_resume_phase(args.resume_manifest, "flash-complete")
        return 0

    if resume and resume.get("phase") == "flash-started":
        raise Abort(t(
            "sysupgrade was already launched; do not run the flash stage again. "
            "Use the read-only continuation: {command}",
            command=verification_command(args.resume_manifest,
                                         args.verify_interface)))
    if resume and resume.get("phase") == "flash-complete":
        raise Abort(
            "this install is already recorded as complete. To verify it again, "
            f"run: {verification_command(args.resume_manifest, args.verify_interface)}")

    if args.configure and not args.dry_run:
        prompt_firstboot(args)
    verification_uses_wifi = (not args.dry_run
                              and args.verify_interface is not None
                              and detect_transport(args.verify_interface) == "wifi")
    if verification_uses_wifi and not args.dry_run:
        require_wifi_firstboot(args, profile, cfg_tar)
    elif cfg_tar and args.wifi_ssid:
        validate_wifi_ssid(args.wifi_ssid)
    else:
        validate_firstboot_config(args.wifi_ssid, args.wifi_key,
                                  args.wifi_country)
    if not cfg_tar and (args.wifi_ssid or args.root_password):
        cfg_tar = build_config_tar(
            f"{outdir}/firstboot.tar.gz", args.wifi_ssid or "", args.wifi_key or "",
            profile,
            args.wifi_country,
            password_hash(args.root_password) if args.root_password else None)
        log(f"[*] first-boot config: ssid={args.wifi_ssid!r} "
            f"country={args.wifi_country or 'unset'} "
            f"root password={'set' if args.root_password else 'unset'} "
            f"-> {cfg_tar}")
    if resume:
        resume = update_resume_fields(
            args.resume_manifest,
            verify_interface=args.verify_interface,
            config_tar=os.path.abspath(cfg_tar) if cfg_tar else None,
            wifi_ssid=args.wifi_ssid,
            root_password_set=(resume.get("root_password_set")
                               or bool(args.root_password)))

    # Resolve and verify one release before contacting the router. Resumed
    # installs use the concrete tag restored from their manifest above.
    rel = release.resolve(args.tag, profile, args.images,
                          offline=args.offline, log=log)
    log(f"[*] selected {args.image} image from release {rel.tag} ({rel.published})")
    kinds = ("initramfs_ubi", "initramfs_itb", "sysupgrade")
    # A Wi-Fi transport requires a beaconing initramfs; a radio-silent fallback
    # would strand the run immediately after the pivot.
    wifi = args.transport == "wifi"
    if wifi and "-wifi" not in " ".join(rel.assets):
        raise Abort(f"{rel.tag} ships no Wi-Fi initramfs; use a release with a "
                    "beaconing RAM image or restart over Ethernet")
    log(f"[*] initramfs: {'beaconing (-wifi)' if wifi else 'radio-silent'}")
    images = release.get_images(rel, args.images, args.flavour, kinds, wifi=wifi)

    token = args.session_token or secrets.token_hex(16)
    if args.skip_exploit and not (args.session_token or resume):
        raise Abort("--skip-exploit requires --resume-manifest or the original "
                    "--session-token")
    if args.skip_exploit and args.stage != "flash" and not args.attacker:
        raise Abort("--skip-exploit reuses an existing stager; pass its original "
                    "callback address with --attacker ADDRESS")
    if resume:
        verify_resume_selection(resume, args, profile, rel, images)
        if cfg_tar and not os.path.isfile(cfg_tar):
            raise Abort(f"resume config archive is missing: {cfg_tar}")
        phase = resume.get("phase")
        allowed = {
            "preflight": ("prepared", "preflight-complete"),
            "pivot": ("prepared", "preflight-complete"),
            "flash": ("pivot-complete",),
            "all": ("prepared", "preflight-complete"),
        }[args.stage]
        if phase not in allowed:
            raise Abort(f"resume phase {phase!r} is not valid for stage {args.stage!r}")
        reusing_stager = (args.skip_exploit
                          or (phase == "preflight-complete"
                              and args.stage in ("preflight", "pivot", "all")))
        if (reusing_stager and not resume.get("callback_address")
                and not requested_attacker):
            raise Abort(
                "this legacy resume.json predates callback recording. Pass "
                "the original stager address with --attacker ADDRESS; deriving "
                "a new address could consume the existing callback.")
        if phase == "preflight-complete" and args.stage in (
                "preflight", "pivot", "all"):
            args.skip_exploit = True
    elif args.stage == "flash" and not args.standalone_flash:
        raise Abort("direct --stage flash requires --resume-manifest; use "
                    "--standalone-flash only for a separately validated RAM boot")
    manifest_path = os.path.abspath(
        args.resume_manifest or os.path.join(outdir, "resume.json"))
    global _ACTIVE_MANIFEST
    _ACTIVE_MANIFEST = manifest_path
    if not args.dry_run:
        resume = remember_opt_in(resume, manifest_path, args.allow_untested_8bit_nand)
    attacker = None
    if not args.dry_run and args.stage != "flash":
        attacker = callback_address(args.host, args.discover, args.attacker)
        args.attacker = attacker
        if resume and not resume.get("callback_address"):
            resume = update_resume(manifest_path, callback_address=attacker)
    if not resume and not args.dry_run:
        resume = write_resume_manifest(
            manifest_path, args, profile, rel, images, token, cfg_tar)

    if args.dry_run:
        blob, want_md5 = expected_volume(
            images["initramfs_ubi"]["path"], images["initramfs_itb"]["path"])
        log(t("[+] selected release downloaded and verified"))
        for kind in kinds:
            log(f"    {kind}: {images[kind]['name']}")
        log(f"    initramfs kernel volume: {len(blob)} B, md5 {want_md5}")
        log(t("[dry-run] router was not contacted"))
        return 0

    if args.stage == "all" and wifi:
        log(t("[*] after the RAM pivot, a Wi-Fi-only laptop must join {ssid} "
              "(key: {key}); this process waits for the router on the selected "
              "interface",
              ssid=profile.installer_wifi_ssid, key=profile.installer_wifi_key))

    if args.stage == "flash":
        args.openwrt_host = flash_stage_host(args, profile,
                                             explicit_openwrt_host)
        verify_transport = (detect_transport(args.verify_interface)
                            if args.verify_interface else None)
        verify_fallback = (profile.openwrt_host
                           if verify_transport == "wired" else None)
        flash(args.openwrt_host, rel, images, args.yes, profile, args.images,
              cfg_tar, manifest_path, args.transport, args.verify_interface,
              args.wifi_ssid, verify_fallback, verify_transport,
              router_iface=(args.discover if args.transport == "wired"
                            else None),
              allow_8bit_nand=args.allow_untested_8bit_nand)
        return 0

    if not attacker:
        raise Abort("this stage needs the recorded exploit callback address")

    if not args.skip_exploit:
        info = chain.init_info(args.host)
        log(f"[0] hardware={info.get('hardware')} rom={info.get('romversion')} "
            f"inited={info.get('inited')}")
        identity_error = devices.stock_identity_error(profile, info)
        if identity_error:
            raise Abort(identity_error)
        if not chain.port_open(args.host, chain.MESH_PORT):
            if args.skip_init:
                raise Abort("19553 closed and --skip-init given")
            chain.initialise(args.host)
        stok, _cfg = chain.admin_session(args.host, args.id.encode())
        chain.require_cap_sink_ready(args.host, stok)
        restore = chain.read_wifi(args.host, stok)
    else:
        stok, restore = None, []

    http = channel.StagerServer(
        attacker, args.serve_port,
        channel.build_stager(attacker, args.serve_port, args.shell_port,
                             restore, token),
        token, args.host)
    ch = channel.ShellChannel(attacker, args.shell_port, token, args.host)

    if not args.skip_exploit:
        chain.plant(args.host, stok, attacker, args.serve_port, restore,
                    http.stager_path)
        for band, ssid, sec in channel.expected_wifi(restore):
            log(f"    after the trigger: {band} ssid={ssid!r} {sec}")
        chain.trigger(args.host, args.id.encode())
        http.callback.wait(timeout=45)

    if not ch.wait(timeout=300):
        raise Abort(t(
            "no root shell; the AP may not have come back. If it did, Windows "
            "Firewall may be blocking the router's connection back to this "
            "computer: allow python.exe inbound on TCP 8000, 4444 and 4445 from "
            "the router, or see the Windows section of the README."
        ) if hostnet.is_windows() else t(
            "no root shell; the AP may not have come back"))
    rc, out = ch.run("id", quiet=True)
    if "uid=0" not in out:
        raise Abort(f"channel is not root: {out!r}")
    log(f"[*] root channel up: {out}")
    if args.settle:
        log(f"[*] letting the AP settle for {args.settle}s")
        time.sleep(args.settle)
        ch.run("echo settled", quiet=True)

    try:
        facts = preflight(ch, rel, images, args.yes, profile, args.images,
                          allow_8bit_nand=args.allow_untested_8bit_nand)
    except NeedsOptIn as exc:
        raise NeedsOptIn(
            f"{exc}\n    Continue this run, which reuses its root shell (a new "
            "run would need a factory reset first):\n    "
            + opt_in_continuation(manifest_path, args.stage)) from exc
    with open(f"{outdir}/preflight.json", "w") as fh:
        json.dump(facts, fh, indent=2, default=str)
    # flash_type goes into the manifest so that the flash stage, perhaps in a
    # later run, can check that OpenWrt reads the same value stock did.
    resume = update_resume(manifest_path, phase="preflight-complete",
                           flash_type=facts["flash_type"],
                           nand_ecc_strength=facts.get("nand_ecc_strength"))

    if args.stage == "preflight":
        log(t("\n[+] pre-flight passed. Nothing was written."))
        log("    " + rerun_command(args.image, "--stage", "pivot", "--skip-exploit",
                                   "--resume-manifest", manifest_path))
        return 0

    expected_files = {
        f"{label}.bin": facts["mtd"][part]["size"]
        for label, part in profile.backup_partitions
    }
    sink = channel.FileSink(attacker, args.file_port, outdir, token, args.host,
                            expected_files)
    backup(ch, sink, outdir, facts["mtd"], attacker, args.file_port, profile,
           token)
    pivot(ch, http, facts, images, outdir, attacker, args.serve_port, args.yes,
          profile, wifi, args.recover_stale_lock)
    resume = update_resume_phase(manifest_path, "pivot-complete")

    if args.stage == "all":
        # The pivot has just rebooted the box into RAM; find it again there.
        fallback = profile.openwrt_host if args.transport == "wired" else None
        # flash() offers the RAM system only RAM_PASSWORDS.
        host = wait_and_discover(args.discover, fallback=fallback,
                                 router_gateway_ok=True) \
            if args.discover else args.openwrt_host
        verify_transport = (detect_transport(args.verify_interface)
                            if args.verify_interface else None)
        verify_fallback = (profile.openwrt_host
                           if verify_transport == "wired" else None)
        flash(host, rel, images, args.yes, profile, args.images, cfg_tar,
              manifest_path, args.transport, args.verify_interface,
              args.wifi_ssid, verify_fallback, verify_transport,
              router_iface=(args.discover if args.transport == "wired"
                            else None),
              expected_revision=release.revision(rel, args.images),
              allow_8bit_nand=args.allow_untested_8bit_nand)
    else:
        log(t("\n[+] pivot done. When the RAM system is reachable, run:"))
        log("    " + rerun_command(args.image, "--stage", "flash",
                                   "--resume-manifest", manifest_path))
    return 0


# What a run reports as a plain failure rather than a traceback.
CLEAN_ERRORS = (Abort, ChainError, channel.ChannelError, release.ReleaseError)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CLEAN_ERRORS as e:
        log(f"[-] {e}")
        hint = continuation_hint(error=e)
        if hint:
            log(hint)
        sys.exit(1)
    except KeyboardInterrupt:
        log("\n[*] interrupted")
        sys.exit(130)
