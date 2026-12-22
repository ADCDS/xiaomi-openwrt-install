# `xiaomi-openwrt-install` technical reference

This document preserves the implementation details, recovery commands, flash
layout, and advanced controls. Start with the concise [README](../README.md)
for the supported installation command.

Install OpenWrt over Ethernet or Wi-Fi on supported Xiaomi routers — no serial
adapter or soldering — and put pristine stock back the same way.

## Supported devices

| profile | hardware | implementation status |
|---|---|---|
| `rd03v2` | Xiaomi AX3000T RD03v2 (Qualcomm IPQ5018) | V1 → V2 root, RAM pivot, NAND install, and restore; see [hardware validation](#hardware-validation) and the [approved images](#getting-the-images) |

Only `rd03v2` is enabled. The mesh vulnerabilities exist in firmware shared by
other Xiaomi models, but that does not establish their flash layout, boot
flags, OpenWrt image, or restoration procedure. Every additional model needs
its own reviewed and hardware-tested profile before this tool will accept it.

The port's older manual route needs a USB↔UART adapter on the board's pads plus
a TFTP server over Ethernet, because the bootloader is locked. This tool drives
the same result without either, through a pre-auth root RCE in the stock
firmware's mesh daemon: it pivots into the OpenWrt RAM initramfs and runs the
sanctioned `sysupgrade` from there.

`chain.py` implements the exploit documented in
[`xiaomi-ax3000t-cabmeshd-disclosure`](https://github.com/ADCDS/xiaomi-ax3000t-cabmeshd-disclosure).
The advisory contains the PoC and disclosure timeline. Read
[`NOTICE`](../NOTICE) before running anything, and understand the recovery path
in [Going back to stock](#going-back-to-stock).

The install path has been run end to end on hardware on 2026-11-07: factory
state → OpenWrt on NAND, from the stock AP on this host's USB Ethernet adapter,
with `resume.json` reaching `phase: flash-complete` and the installed revision
matching the release. The return path was run on earlier code; the pivot it now
uses was rewritten several times afterwards, so treat `revert.py` as
unit-tested but not re-verified on hardware in its current form.

## Hardware validation

The Windows port is by [alexsys87](https://github.com/alexsys87/xiaomi-openwrt-install).

| Scenario | Result |
|---|---|
| Windows 10 over Wi-Fi, stock 2.0.28 to v1.14 standard | Installed on 2026-10-11 (alexsys87), on older code. |
| Windows 11 25H2 VM over Ethernet, stock 2.0.28 to v2.1.2 with a root password | Installed on 2026-11-07, including continuing an interrupted run. |
| In-place update from Linux over Wi-Fi, keeping settings, with `--host` | On 2026-11-12, v2.1.3 → v2.1.2 → v2.1.3. The second update used the updater's automatic `-F`. Both booted and were verified on the target revision. In-place Ethernet updates, `--no-keep-settings`, `--config-backup`, and discovery without `--host` still need hardware testing. |
| Update through the RAM installer from Linux over Ethernet, restoring a saved configuration | Updated to v2.1.2 with `--config-backup` on 2026-11-07. Every write stage completed. The restored configuration disables password login, so the final login was verified with an SSH key. |
| Updates from Windows, or RAM-installer updates that retain password login | Automated tests only. |
| Wi-Fi installation and return to stock with the current code | Automated tests only. The older Wi-Fi installation is listed above. |
| Install from stock 2.0.31 | Three user reports ([issue #11](https://github.com/ADCDS/xiaomi-openwrt-install/issues/11)), one with a full log; not run on our bench. |

Keep a Linux machine or a UART adapter within reach, and please report how it went.

## Prerequisites

A Linux laptop, Python **3.9+**, and:

```sh
sudo apt install sshpass openssl        # or your distro's equivalent
```

`sshpass` is not optional. `install.py`, `updater.py` and `revert.py` check for
it, with `ssh`, `scp` and `ip`, before a real run contacts the router, and refuse
with the missing name rather than a confusing failure later. Two exceptions:
`revert.py --dry-run` skips the check yet still logs in to read the router's
state, and the lower-level `restore.py` was never given the check, so it degrades
to a bare `ssh` call. `openssl` is needed only to hash a root password. `ping`
with IPv6 support (`ping6`, or `ping -6`) is required for link-local discovery:
without it the discovery step aborts rather than guessing.

**The laptop needs an address on the router's stock setup network.** Stock
serves DHCP there; the OpenWrt RAM system is reached by IPv6 link-local, so its
IPv4 subnet does not matter. Either:

```sh
# over Wi-Fi: join the router's open factory SSID
FACTORY_SSID='YOUR_FACTORY_SSID'
nmcli dev wifi connect "$FACTORY_SSID"

# or over a cable, into any LAN port
nmcli device status
IFACE=YOUR_ROUTER_INTERFACE
nmcli con add type ethernet ifname "$IFACE" con-name xiaomi-router \
    ipv4.method auto ipv6.method link-local autoconnect no
nmcli con up xiaomi-router
```

Over Wi-Fi the laptop's address gets baked into the exploit payload, so it
must not change mid-run. A cable is steadier; neither needs serial.

> Do **not** put the router on a network that already has a `192.168.1.1` —
> once OpenWrt is installed that is its LAN address, and it will serve DHCP.
> The scripts refuse to talk to your own default gateway, but a second DHCP
> server on your LAN is your problem, not theirs. On a cable they also rely on
> this rule: OpenWrt's own DHCP makes `192.168.1.1` your gateway through that
> cable, so a gateway there, and only there, is taken to be the router.

## Getting the images

The OpenWrt images are downloaded and sha256-verified automatically by
`install.py`. The **stock image is not** — you supply it, and you only need it
to revert:

| version | download | SHA-256 |
|---|---|---|
| 2.0.28 (hardware-tested) | [`miwifi_rd03v2_firmware_31bf9_2.0.28.bin`](https://cdn.cnbj1.fds.api.mi-img.com/xiaoqiang/rom/rd03v2/miwifi_rd03v2_firmware_31bf9_2.0.28.bin) | `3138342e564c7d7482fde4a90e1778830180f0eac15e1de5f3ad269f9ba9940f` |
| 2.0.12 (hardware-tested) | [`miwifi_rd03v2_firmware_69eec_2.0.12.bin`](https://cdn.cnbj1.fds.api.mi-img.com/xiaoqiang/rom/rd03v2/miwifi_rd03v2_firmware_69eec_2.0.12.bin) | `be7af0e551d440a96757fe885dd775580fd8362addefb594b114f218ccc786c3` |

2.0.31 is accepted for install but has no published image: Xiaomi's OTA index
returns 2.0.28 as the current release and the download page still serves 2.0.12.
Three users installed from 2.0.31 ([issue
#11](https://github.com/ADCDS/xiaomi-openwrt-install/issues/11)), one with a
full log, and one returned to 2.0.28 with MIWIFIRepairTool afterwards. Until
Xiaomi publishes it, restoration from a 2.0.31 unit uses 2.0.28.

These are Xiaomi-signed images served from Xiaomi's CDN. In normal use,
`restore.py` and `revert.py` refuse any image whose full hash is not approved
by the selected device profile; `--yes` only skips confirmation prompts. The
development-only `--expected-image-sha256` override proves that the supplied
file matches an operator-provided digest. It does not establish vendor
provenance, device compatibility, or hardware validation.

```sh
sha256sum miwifi_rd03v2_firmware_31bf9_2.0.28.bin
```

Choose the newest profile-approved stock image that is not older than the
version the unit last ran. The bootloader's anti-rollback rejects older images.

### Verifying OpenWrt releases

Run a dry run to download and fully verify the release images without
contacting a router.

```sh
python3 install.py --dry-run
python3 install.py --release TAG --transport wifi --dry-run
```

`--release latest` selects the default, the newest published release without
drafts or prereleases. The resume manifest records the resolved tag and image
hashes so an interrupted run can keep using the same release. An explicit tag
can use its verified cache if GitHub is unavailable. The `latest` selection
requires GitHub access. Ethernet and Wi-Fi use different image sets in the cache.

## Two commands

```sh
nmcli device status
IFACE=YOUR_ROUTER_INTERFACE

# stock -> OpenWrt on NAND, with optional first-boot configuration
python3 install.py --interface "$IFACE" --configure

# OpenWrt -> a profile-approved stock image
python3 revert.py --device rd03v2 /path/to/approved-stock-image.bin \
    --interface "$IFACE" \
    --root-password 'YOUR_OPENWRT_PASSWORD'
```

`revert.py` rechecks its state and can be rerun after interruption. Once the
install exploit fires, its V2 trigger is spent until factory reset; continue an
interrupted install with the exact command and private `resume.json` printed by
`install.py`. Add `--yes` to skip prompts at irreversible points, or `--dry-run`
to validate images and show the revert plan without writing.

`$IFACE` is the interface facing the router — a USB Ethernet adapter, or your
Wi-Fi interface joined to the installer SSID. Discovery finds the box by its
IPv6 link-local, which sidesteps the fact that OpenWrt's `192.168.1.1` is also
a very common gateway address.

The beaconing RAM image uses fixed public Wi-Fi credentials and has a
passwordless root account. Keep that link isolated. During a Wi-Fi install or
revert, the driver prints the temporary SSID and key before the pivot and waits
while the operator reconnects. An install over Wi-Fi also requires permanent
Wi-Fi settings before the exploit runs when final verification uses Wi-Fi.
Before `sysupgrade`, the driver prints the permanent SSID without its
passphrase; after the RAM network disappears, join that SSID so final
verification can rediscover the installed system. To leave permanent Wi-Fi
disabled, pass a wired `--verify-interface` and connect that link when asked.

## What is here

| file | role |
|---|---|
| `devices.py` | device-profile registry and each device's identity, release, NAND, partition and restore safety boundary |
| `install.py` | the installer: pre-flight → pivot into the idle A/B slot → `sysupgrade` from the RAM system, with optional first-boot config |
| `revert.py` | one command back to stock: pivot into RAM if needed, then restore |
| `restore.py` | the restore itself, from Xiaomi's own signed image. Runs only from RAM |
| `chain.py` | supported stock firmware → root: wizard completion, V1 admin takeover, the `encryption` plant, the `cap_init` trigger |
| `channel.py` | operator side: stager delivery over HTTP, a durable root command channel, a bulk file sink |
| `release.py` | fetch + sha256-verify a release, and refuse one whose kernel cannot drive this unit's NAND |
| `ubiparse.py` | offline UBI parser — turns a raw MTD dump into a volume table |
| `probe.py` | fact-finding run used to establish the layout below; avoids raw firmware-partition writes but changes stock configuration and mesh state |
| `attach.py` | re-attach to a stager still dialling in, after a driver crash — the trigger is one-shot, so this saves a factory reset |
| `updater.py` | OpenWrt → newer OpenWrt over SSH, keeping or replacing the configuration: an in-place `sysupgrade` between v2 releases (with `-F` once when v2.0.0-v2.1.2 refuse it), the same RAM pivot from v1.x or with `--via-ram-installer` |
| `hostnet.py` | host networking: adapters, routes, neighbours, and the Windows PowerShell equivalents |
| `winssh.py` | password SSH and legacy SCP for Windows, including Dropbear without an SFTP subsystem |
| `i18n.py` | message catalogues for `ru`, `zh-CN` and `pt-BR` (English is the key set and the fallback) and `--lang` selection |
| `gui/` | the local web wizard: an HTTP server, an argv builder, prerequisite checks and a single-page UI |
| `install.cmd` | Windows entry point that re-invokes `install.py` under the Windows interpreter |
| `requirements-windows.txt` | `paramiko` and `passlib`, the Windows equivalents of `sshpass` and `openssl` |
| `selftest.py` | checks that run without a router, with additional coverage when matching release artifacts are available |
| `installer-wifi.rc.local.patch` | the port change that makes the RAM initramfs beacon (shipped in v1.7 and later) |
| `LICENSE` | GPL-2.0-only |
| `NOTICE` | authorised-use, one-way-install and no-warranty terms — **read first** |

`chain.py` re-implements the exploit rather than importing the disclosure
package, so this tree stands on its own; the two repositories are independent
implementations of the same chain, which is also what makes one a useful check
on the other.

```sh
python3 selftest.py                          # no hardware or network

# Resolve the profile default once, then check that concrete release's artifacts:
RELEASE_TAG=$(python3 -c \
    'import release; print(release.resolve().tag)')
python3 release.py --device rd03v2 --tag "$RELEASE_TAG" \
    --download --wifi --dest images
RD03V2_IMAGES="images/$RELEASE_TAG" python3 selftest.py

# Optionally add stock-image carving and layout checks:
XIAOMI_STOCK_IMAGE=/path/to/approved-stock-image.bin python3 selftest.py
```

### Diagnostics and tests

| Command | Purpose |
|---|---|
| `python3 release.py --device rd03v2` | Inspect the latest release and its required assets. |
| `python3 ubiparse.py /path/to/ubi-dump.bin` | Inspect a raw UBI dump offline. |
| `python3 updater.py --dry-run` | Download and verify an update's images without contacting a router. |
| `python3 -m unittest test_hostnet test_windows test_i18n` | Run the Windows and language checks. Install dependencies from `requirements-windows.txt`. |

`probe.py` has not been tested on Windows. Its automatic Wi-Fi reconnect
requires Linux.

## Interrupted runs

Each real (non-dry) `install.py` or `updater.py` run writes a `resume.json` in
its output directory; a dry run returns before writing anything, mode `0600` in a mode-`0700` directory on POSIX and inheriting the
folder's ACLs on Windows. `revert.py`, `restore.py` and `probe.py` write none.
It records the device profile, release, flavor, transport, exact image hashes,
configuration archive, callback address, permanent SSID and callback token. Once
the root channel is up it also attempts to record `root_shell_up: true`, so a
failure before pre-flight finishes can print a continuation that reuses the shell
(`--skip-exploit`) instead of spending the one-shot trigger again. The JSON never
stores the Wi-Fi passphrase; the archive it names does contain it.

### Manual stages

`install.py` can be run one stage at a time, which is what its continuation
command does:

```sh
python3 install.py --resume-manifest OUTDIR/resume.json --stage preflight
python3 install.py --resume-manifest OUTDIR/resume.json --stage pivot
python3 install.py --resume-manifest OUTDIR/resume.json --stage flash
```

`--stage flash` requires a manifest; `--standalone-flash` is the exception, for
a RAM system booted and validated separately. When a manifest is given it is the
authority: `--config-tar`, `--images` and `--flavour` are re-read from it, so
passing them yourself does not override what the run recorded. `--openwrt-host`
points straight at the RAM system, or at the installed one for `--verify-only`,
when discovery would pick the wrong peer — except that `--verify-only` prefers a
`verify_interface` recorded in the manifest, which overrides it. `--skip-exploit`
reuses a root channel that is already up and requires the recorded callback
address; while the phase is still `prepared`, the failure hint prints that form
once `resume.json` records `root_shell_up`. `--outdir` relocates the output
directory. The flash stage also refuses selection drift. `attach.py` likewise
requires the bind address and token from the manifest.

New installations and stock-revert RAM images default to the firmware
repository's latest published full release. `release.resolve` selects its
concrete tag once per run; all images come from that release's tag-scoped cache.
Resumed installations select the tag and validate the image hashes recorded in
their manifest. Offline operation requires a concrete `--release TAG` (or
`--tag TAG` in `release.py`), unless the install's resume manifest supplies it.
An API failure can fall back to a verified cache only for a concrete tag;
`latest` is never inferred from local cache directories.

### Verify after a disconnect

As soon as the RAM system reports that the detached sysupgrade launcher has
started, the host atomically records `flash-started` before allowing the write
to proceed. A disconnect after that point must never launch sysupgrade again.
Reconnect to the permanent network and run the read-only verifier instead:

```sh
python3 install.py --verify-only /path/to/resume.json \
    --verify-interface INTERFACE_NAME
```

`--verify-interface` may name a different interface from the original install,
such as an Ethernet adapter after a Wi-Fi interruption. Verification performs
no write: it rediscovers the router and requires the profile's exact board,
`rootfs_type=overlay`, and permanent partition sizes before recording
`flash-complete`. It also accepts an older `pivot-complete` manifest so a run
whose sysupgrade launch was not recorded can be inspected without risking a
second flash.

Detached NAND writers use atomic directory locks. A live writer is never
restarted. An inactive stale lock is preserved for inspection unless the
operator deliberately passes `--recover-stale-lock`.

## How the device is laid out

Established by `probe.py` against a live unit, and by reversing
`miwifi_config_env` out of a dump of `0:APPSBL`.

```
stock    rootfs   0x0a80000..0x2880000  30M   slot 0: kernel + ubi_rootfs
         rootfs_1 0x2880000..0x4680000  30M   slot 1: the idle one
         overlay  0x4680000..0x8000000  57M   cfg / user / plugin
OpenWrt  ubi_kernel 0x0a80000..0x2e80000 36M
         rootfs     0x2e80000..0x8000000 81M
```

Stock keeps a real A/B pair and **exactly one slot is attached at runtime**, so
the other is writable while the system runs. That is what makes the risky step
reversible: the installer writes the RAM initramfs into the *idle* slot, leaving
stock byte-for-byte intact in the slot it booted from. Only the final
`sysupgrade` is irreversible.

Four things that cost real time to learn, all of which the code depends on:

- **`flag_last_success` selects the slot, not `flag_boot_rootfs`.** The chooser
  at `0x4a922404` reads `flag_last_success` as `os_idx`, overrides it only when
  that slot's own failure counter has passed 5, and the caller writes
  `flag_boot_rootfs` back afterwards to *record* what it chose. Setting
  `flag_boot_rootfs` alone is a no-op the loader overwrites.
- **The `flag_try_sys{1,2}_failed` counters are the fallback budget**, and the
  loader increments the chosen slot's counter *before* each attempt. The pivot
  zeroes them, so the RAM system gets six tries before the loader returns to
  the slot stock is still in. (OpenWrt's `platform.sh` sets both to 8 at
  `sysupgrade` time — correct once OpenWrt is the only system, but it would
  disarm the safety net here.)
- **`fw_setenv` does not exist on stock**; `nvram` *is* the U-Boot environment
  (`0:APPSBLENV` decodes to exactly what `nvram show` prints).
- **`nvram flash_type` is the NAND device ID the bootloader measured** — `0x11`
  ESMT F50D1G41LB, `0xbe` Winbond W25N01KW, per the ID table in `0:APPSBL`.
  That is the NAND pre-flight: `dmesg` on a unit that has been up a while has
  already wrapped past the probe lines, and the two parts are identical in
  geometry.

`kexec` is absent from the stock kernel, so there is no zero-write rehearsal.
The idle slot is the substitute.

## The NAND gate

The flash is second-sourced, and a build without the right spinand entry does
not merely run slower — `spi-nand` fails to probe, `/proc/mtd` is empty, UBI
cannot attach, and ath11k gets no caldata. On a Wi-Fi-only install that is a
device you cannot talk to any more.

v1.7 ships `nand-support.txt`, generated from the kernel that was actually
built and keyed on the same `flash_type` byte the installer reads off the
device (`<flash_type>  <mfr:dev>  <part>`). `release.py` prefers it over its own
version table, so the gate is answered by the release rather than a hardcoded
assumption. It fails closed on anything it cannot identify.

```sh
python3 release.py --device rd03v2                                # latest release
python3 release.py --device rd03v2 --flash-type be --tag v1.6     # REFUSE
python3 release.py --device rd03v2 --flash-type be --tag v1.7     # PASS
python3 release.py --device rd03v2 --download --wifi --dest images
```

## First-boot configuration

The Wi-Fi and password arguments build a `sysupgrade -f` config tarball
containing one `uci-defaults` script that runs on the installed system's first
boot and then deletes itself.

It ships a script rather than a ready-made `/etc/config/wireless` because the
generated wireless config carries a `path` per radio describing where the phy
actually sits; a hand-written file that gets it wrong leaves the radios down
with no way in. The script edits whatever the board generated for itself, and
waits for the radios to register rather than assuming they already have.

Without these arguments an Ethernet install comes up as OpenWrt normally does:
radios off, no root password, reachable over Ethernet only. An install whose
final verification interface is Wi-Fi refuses to begin until it has a valid
permanent SSID, WPA2 passphrase, and country code; noninteractive callers must
supply all three explicitly. Selecting a wired final verification interface
keeps those settings optional.

Use `--root-password PASS` to set the installed system's root password without
the interactive configuration prompts. `RD03V2_ROOT_PASSWORD` and
`RD03V2_WIFI_KEY` let scripts supply these values without putting them in the
process argument list. The tool consumes a variable on startup when the
corresponding flag is absent. The flag takes precedence if both are set, and
the variable stays in the environment. The web wizard uses these variables.

## Reaching the installed system

**The installed system's LAN address is `192.168.1.1`, and so is a great many
people's own gateway.** If yours is one of them, that address is ambiguous on
your machine and the existing route may win on metric, causing commands to
reach the wrong device.

The scripts avoid the question by addressing the box on its IPv6 link-local,
and refuse to talk to this host's default gateway. The one exception is a
gateway reached only through the router's own cable on a wired install, which
OpenWrt's DHCP puts there. The RAM system is then offered nothing but its
empty password, and the installed system gets the root password only if it
answers from the MAC the RAM stage recorded. Do the same by hand:

```sh
# find it -- this returns only a neighbour that answers as dropbear
export IFACE=YOUR_ROUTER_INTERFACE
HOST=$(python3 -c \
    'import install, os; print(install.discover_linklocal(os.environ["IFACE"]))')

ssh "root@$HOST"                              # password: what you set
```

Sanity-check what answered before believing anything it tells you:

```sh
. /lib/functions.sh; board_name          # xiaomi,mi-router-ax3000t-v2
. /lib/upgrade/common.sh; rootfs_type    # overlay = NAND, tmpfs = RAM initramfs
```

Over Wi-Fi you can also just join the SSID you configured; the same ambiguity
applies to `192.168.1.1` from there, so prefer the link-local either way.

## Going back to stock

Each approved official stock image contains a 756-byte `HDR1` header, a
**complete raw UBI image**, and a 272-byte RSA signature. For the image marked
hardware-tested above, its two boot volumes were verified byte-for-byte against
a live unit's stock slot, so **the official signed download is the backup** for
that validated restore path.

The signature is only checked by U-Boot's TFTP recovery path; there is no secure
boot on the kernel, which is why writing the payload straight in works and needs
no cable.

Stock reads its own layout from MIBIB, which OpenWrt never touches, so once it
boots it sees the original three partitions again. The restore writes the stock
UBI at the start of `ubi_kernel` (exactly stock's slot 0) and **erases**
everything above it — erased flash is the state a factory unit's spare slot and
data area are in before first boot, which stock formats for itself.

It must run from the RAM initramfs: it erases `rootfs`, which on an installed
OpenWrt is the partition the running system is mounted from. `restore.py`
refuses unless `rootfs_type` is `tmpfs`; `revert.py` does the pivot for you.

## Safety properties

- **No firmware-slot write happens until every gate passes.** Model,
  `flash_type` against the release's own declaration, partition map, which slot
  is live cross-checked between `/proc/cmdline` and two nvram flags, and a hard
  interlock that refuses to target a partition with a UBI attached to it.
  Earlier stages do write: `chain.initialise` completes the setup wizard,
  `chain.plant` writes the `encryption` fields, and `chain.trigger` fires the
  one-shot `cap_init`, which changes NVRAM and the stock UCI overlay — both on
  NAND. Those are configuration and mesh-state writes that leave the firmware
  slots untouched, and the pre-flight gates are checked after them.
- **Every pivot and restore write is verified by read-back.** The kernel volume
  is compared against the image — an MD5 over a prefix plus `0xff` padding,
  because the volume is dynamic and reads back LEB-aligned — and the stock
  restore md5s every volume it wrote back through `ubiformat`. The final `sysupgrade` is launched
  detached and is **not** read back: it is proven by the installed system
  booting, matching the profile's partition sizes, and reporting the release's
  own revision from `/etc/openwrt_version`.
- **No `sysupgrade` on a unit whose U-Boot environment OpenWrt cannot read.**
  The flash stage reads `flash_type` again through `fw_printenv`, and checks
  that it matches what stock reported in pre-flight. That read is also the
  only proof that `/etc/fw_env.config` fits this unit. The installed system
  writes its boot flags through that file, and on a bad CRC `fw_setenv` does
  not fail: it writes the tool's defaults back over the stock environment. A
  bad CRC therefore stops the flash, and `revert.py` refuses on the same read
  ([issue #7](https://github.com/ADCDS/xiaomi-openwrt-install/issues/7)).
- **A NAND that stock runs with 8-bit ECC needs a release that follows the
  chip.** Stock's bootloader runs 8-bit ECC on the parts with a
  128-byte spare area and writes the whole flash that way (issue #7).
  - Pre-flight reads stock's `/sys/class/mtd/mtd0/ecc_strength` and `oobsize`,
    and reads the release's own device trees: the RAM installer `.itb` and the
    kernel FIT inside the sysupgrade image (`dtbread.py`).
  - A release that forces `nand-ecc-strength` (4-bit, v2.1.3 and earlier) is
    refused on such a unit.
  - A release that leaves the strength to the driver follows the chip (v2.1.4
    on). 8-bit units have installed and booted v2.1.4 (issues #7 and #13).
  - The flash stage applies the same rule to the RAM system's own reading,
    and on an 8-bit unit also checks the device tree of the image sysupgrade is
    about to write, since a separately booted RAM system may come from another
    release. It fails closed if it cannot read either.
  - `updater.py` and `revert.py` apply it too when given an older tag, from the
    installed system's reading and before anything is written: an 8-bit unit
    that went back to such a release would not boot
    ([firmware issue #66](https://github.com/ADCDS/openwrt-xiaomi-ax3000t-rd03v2/issues/66)).
- **Every detached command proves it started.** `start-stop-daemon -S` refuses
  to launch when it matches a running process, and it matches on the `-x`
  binary — pointing it at `/bin/sh` finds the command channel's own shell and
  exits 1 while looking like success.
- **The trigger is one-shot.** `cap_init` persists `NETMODE=whc_cap`, gating the
  sink until a factory reset. A reset re-arms it and leaves nothing else behind.
  Once the shell is up, `resume.json` attempts to record it and, on a clean
  failure before pre-flight finishes, the hint offers the same reuse. `attach.py`
  remains the fallback for a failure before that point, or when no hint was
  printed (a hard crash, Ctrl-C, or a marker that could not be written).
- **Discovery identifies before it authenticates.** A reply to a multicast ping
  only proves something is on the link; candidates must answer as dropbear, and
  the host's own default gateway is refused. On a wired install, a gateway
  reached only through the router's cable is the exception. There the RAM
  system is offered only its empty password, and the root password goes only
  to the MAC the RAM stage recorded.

Run only against a device you own.

## License

GPL-2.0-only. See [`LICENSE`](../LICENSE).
