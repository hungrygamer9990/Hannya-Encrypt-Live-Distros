"""
Hannya: encrypt the partition the running system lives on.

The root filesystem cannot be unmounted while the system runs from it, so the
encryption itself happens on the next boot, inside the initramfs, before the
root filesystem is mounted. This module, run as root on the live system:

  1. checks the boot setup (mkinitcpio + systemd-boot / UKI / GRUB),
  2. shrinks btrfs online by just the LUKS2 header size,
  3. installs a one-time mkinitcpio hook ("hannya") plus the stock "encrypt" hook,
  4. points the kernel command line at the future /dev/mapper/root,
  5. rebuilds and verifies the initramfs,
  6. installs hannya-finish.service, which removes the hook after it has run.

Every edited file is backed up first, and "cancel" restores all of them.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile

from hannya_helper import (Fail, MiB, btrfs_devices, capture, emit, human, log,
                                lsblk_info, need, run, step)

HERE = os.path.dirname(os.path.realpath(__file__))
BOOT = os.path.join(HERE, "boot")
ETC = "/etc/hannya"
CONF = f"{ETC}/hannya.conf"
BACKUP = f"{ETC}/backup"
MANIFEST = f"{BACKUP}/manifest.json"
HOOK_RT = "/etc/initcpio/hooks/hannya"
HOOK_BUILD = "/etc/initcpio/install/hannya"
FINISH_SH = "/usr/local/lib/hannya/hannya-finish.sh"
FINISH_UNIT = "/etc/systemd/system/hannya-finish.service"
MAPPER = "root"


# --------------------------------------------------------------------------
# file helpers with backup / dry run
# --------------------------------------------------------------------------
class Changes:
    """Tracks every file we touch so the whole thing can be rolled back."""

    def __init__(self, dry):
        self.dry = dry
        self.backups = []   # [orig, backup]
        self.created = []   # paths that did not exist before
        self.grub = False

    def _backup(self, path):
        if any(b[0] == path for b in self.backups) or path in self.created:
            return
        if os.path.exists(path):
            dst = os.path.join(BACKUP, path.strip("/").replace("/", "__"))
            if not self.dry:
                os.makedirs(BACKUP, exist_ok=True)
                shutil.copy2(path, dst)
            self.backups.append([path, dst])
            log(f"  backup  {path} -> {dst}", "dim")
        else:
            self.created.append(path)

    def write(self, path, text, mode=0o644):
        self._backup(path)
        log(f"  write   {path}", "dim")
        if self.dry:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, mode)

    def save(self):
        if self.dry:
            return
        os.makedirs(BACKUP, exist_ok=True)
        with open(MANIFEST, "w") as f:
            json.dump({"backups": self.backups, "created": self.created, "grub": self.grub}, f)
        # plain-text copies for boot/hannya-finish.sh (bash, no JSON parser)
        with open(os.path.join(BACKUP, "restore.list"), "w") as f:
            f.writelines(f"{o}|{b}\n" for o, b in self.backups)
        with open(os.path.join(BACKUP, "created.list"), "w") as f:
            f.writelines(f"{c}\n" for c in self.created)
        if self.grub:
            open(os.path.join(BACKUP, "grub"), "w").close()


def restore(manifest):
    for orig, bak in manifest.get("backups", []):
        if os.path.exists(bak):
            shutil.copy2(bak, orig)
            log(f"  restored {orig}", "green")
    for path in manifest.get("created", []):
        if os.path.exists(path):
            os.remove(path)
            log(f"  removed  {path}", "green")


# --------------------------------------------------------------------------
# boot setup detection
# --------------------------------------------------------------------------
def hooks_file():
    files = ["/etc/mkinitcpio.conf"] + sorted(glob.glob("/etc/mkinitcpio.conf.d/*.conf"))
    last = None
    for f in files:
        if os.path.isfile(f) and re.search(r"^\s*HOOKS=\(", open(f).read(), re.M):
            last = f
    if not last:
        raise Fail("could not find a HOOKS=(...) line for mkinitcpio")
    return last


HOOKS_RE = re.compile(r"^(\s*HOOKS=\()([^)]*)(\))", re.M)


def new_hooks(hooks):
    if "systemd" in hooks:
        raise Fail("your initramfs uses the systemd hook (sd-encrypt). Hannya supports the "
                   "classic busybox hooks for now ('udev' + 'encrypt').")
    h = [x for x in hooks if x != "hannya"]
    if "encrypt" in h:
        h.insert(h.index("encrypt"), "hannya")
    else:
        if "block" in h:
            i = h.index("block") + 1
        elif "filesystems" in h:
            i = h.index("filesystems")
        else:
            raise Fail("HOOKS has neither 'block' nor 'filesystems'; refusing to guess")
        h[i:i] = ["hannya", "encrypt"]
    if "keyboard" not in h[:h.index("hannya")]:
        h.insert(h.index("hannya"), "keyboard")
    if "udev" not in h:
        raise Fail("HOOKS has no 'udev' hook; Hannya needs it to find the partition")
    return h


def presets():
    """[(kind, path)] for initramfs images / UKIs mkinitcpio will build."""
    out = []
    for p in glob.glob("/etc/mkinitcpio.d/*.preset"):
        txt = open(p).read()
        m = re.search(r"^\s*PRESETS=\(([^)]*)\)", txt, re.M)
        names = re.findall(r"[\w-]+", m.group(1)) if m else ["default"]
        for n in names:
            uki = re.search(rf"^\s*{n}_uki=['\"]?([^'\"\n]+)", txt, re.M)
            img = re.search(rf"^\s*{n}_image=['\"]?([^'\"\n]+)", txt, re.M)
            if uki:
                out.append(("uki", uki.group(1)))
            if img:
                out.append(("image", img.group(1)))
    return out


def detect_boot():
    info = {"loader": "unknown", "cmdline_files": [], "grub": False}
    try:
        if subprocess.run(["bootctl", "is-installed"], capture_output=True).returncode == 0:
            info["loader"] = "systemd-boot"
    except FileNotFoundError:
        pass
    if os.path.isfile("/boot/grub/grub.cfg") and os.path.isfile("/etc/default/grub") \
            and shutil.which("grub-mkconfig"):
        info["grub"] = True
        if info["loader"] == "unknown":
            info["loader"] = "GRUB"
    info["uki"] = any(k == "uki" for k, _ in presets())
    return info


def edit_cmdline(text, refs, partuuid, discard, require_root=True):
    toks = text.split()
    out, seen_root = [], False
    for t in toks:
        if t.startswith("cryptdevice="):
            continue
        if t.startswith("root="):
            val = t[5:]
            if val.lower() not in refs and val != f"/dev/mapper/{MAPPER}":
                raise Fail(f"kernel command line has root={val}, which is not the selected partition")
            t = f"root=/dev/mapper/{MAPPER}"
            seen_root = True
        out.append(t)
    if require_root and not seen_root:
        raise Fail("kernel command line has no root= parameter")
    out.append(f"cryptdevice=PARTUUID={partuuid}:{MAPPER}" + (":allow-discards" if discard else ""))
    return " ".join(out)


def verify_images(partuuid):
    """Make sure each rebuilt image contains the hook, cryptsetup and dm-crypt."""
    imgs = presets()
    if not imgs:
        imgs = [("image", p) for p in glob.glob("/boot/initramfs-*.img") if "fallback" not in p]
    if not imgs:
        log("  could not locate built images to verify", "yellow")
        return
    for kind, path in imgs:
        if not os.path.exists(path):
            continue
        tmpd = tempfile.mkdtemp()
        try:
            target = path
            if kind == "uki":
                target = os.path.join(tmpd, "initrd")
                subprocess.run(["objcopy", "--dump-section", f".initrd={target}",
                                "--dump-section", f".cmdline={tmpd}/cmdline",
                                path, os.path.join(tmpd, "junk.efi")],
                               check=True, capture_output=True)
                cmd = open(f"{tmpd}/cmdline", errors="replace").read()
                if f"cryptdevice=PARTUUID={partuuid}" not in cmd:
                    raise Fail(f"{path}: kernel command line was not updated")
            listing = capture(["lsinitcpio", target])
            builtin = ""
            for f in glob.glob("/lib/modules/*/modules.builtin"):
                builtin += open(f).read()
            for want in ("hooks/hannya", "cryptsetup", "dm-crypt", "etc/hannya.conf", "hooks/encrypt"):
                if want == "dm-crypt" and "dm-crypt.ko" in builtin:
                    continue
                if want not in listing:
                    raise Fail(f"{path}: initramfs is missing '{want}'")
            log(f"  verified {path}", "green")
        except subprocess.CalledProcessError as e:
            raise Fail(f"could not inspect {path}: {e}")
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)


def on_ac_power():
    ac = [p for p in glob.glob("/sys/class/power_supply/*")
          if open(os.path.join(p, "type")).read().strip() == "Mains"]
    if not ac:
        return True
    return any(open(os.path.join(p, "online")).read().strip() == "1" for p in ac)


# --------------------------------------------------------------------------
# schedule
# --------------------------------------------------------------------------
def schedule(dev, st):
    dry = bool(st["dry_run"])
    reduce = int(st["reduce_mib"]) * MiB
    total = 7
    need("lsblk", "btrfs", "cryptsetup", "mkinitcpio", "lsinitcpio", "findmnt", "blkid")
    if dry:
        log("DRY RUN: the plan is shown, nothing is changed.", "yellow")

    step(1, total, "Checking this system")
    if os.geteuid() != 0:
        raise Fail("must run as root")
    if os.path.exists(CONF):
        raise Fail("encryption is already scheduled for the next boot (cancel it first)")
    info = lsblk_info(dev)
    if info.get("fstype") != "btrfs":
        raise Fail(f"{dev} is not btrfs")
    if "/" not in info["mountpoints"]:
        raise Fail(f"{dev} is not the running root filesystem")
    partuuid = (capture(["lsblk", "-n", "-o", "PARTUUID", dev]).strip() or "").lower()
    fsuuid = (info.get("uuid") or "").lower()
    if not partuuid:
        raise Fail(f"{dev} has no PARTUUID (not a GPT/MBR partition); not supported")
    boot_src = capture(["findmnt", "-n", "-o", "SOURCE", "/boot"]).strip() \
        if subprocess.run(["findmnt", "/boot"], capture_output=True).returncode == 0 else ""
    if not boot_src or boot_src.split("[")[0] == dev:
        raise Fail("/boot is on the partition being encrypted. Hannya needs a separate, "
                   "unencrypted /boot (the EFI partition) so the kernel can load.")
    boot = detect_boot()
    mkconf = hooks_file()
    txt = open(mkconf).read()
    m = HOOKS_RE.search(txt)
    old_hooks = m.group(2).split()
    hooks = new_hooks(old_hooks)
    log(f"  partition     {dev}  PARTUUID={partuuid}")
    log(f"  /boot         {boot_src} (stays unencrypted)")
    log(f"  bootloader    {boot['loader']}" + ("  ·  unified kernel image" if boot["uki"] else ""))
    log(f"  initramfs     mkinitcpio, {mkconf}")
    log(f"  HOOKS now     {' '.join(old_hooks)}", "dim")
    log(f"  HOOKS after   {' '.join(hooks)}", "cyan")
    if not on_ac_power():
        log("  WARNING: running on battery. Plug in before rebooting.", "yellow")
    size = int(info["size"])
    mins = max(1, size // (220 * MiB) // 60)
    eta = f"{mins}-{mins * 2} minutes"
    log(f"  boot-time encryption estimate: {eta} for {human(size)}")

    ch = Changes(dry)
    try:
        # 2 -- shrink ----------------------------------------------------
        step(2, total, "Shrinking btrfs online to make room for the LUKS2 header")
        devs = btrfs_devices("/")
        if len(devs) != 1:
            raise Fail("multi-device btrfs root is not supported")
        devid, fs_size, _ = devs[0]
        part = int(capture(["blockdev", "--getsize64", dev]).strip())
        target = (part - reduce) // 4096 * 4096
        if fs_size <= target:
            log("  already small enough", "green")
        else:
            run(["btrfs", "filesystem", "resize", f"{devid}:{target}", "/"], dry=dry)
            if not dry and btrfs_devices("/")[0][1] > target:
                raise Fail("btrfs resize did not take effect")
            log(f"  btrfs is now {human(target)}  (partition {human(part)})", "green")
        run(["sync"], dry=dry)

        # 3 -- hook files -------------------------------------------------
        step(3, total, "Installing the one-time boot hook")
        if not dry:
            os.makedirs(ETC, exist_ok=True)
            os.chmod(ETC, 0o755)
        root_orig = f"PARTUUID={partuuid}"
        conf = (f"HANNYA_PARTUUID={partuuid}\n"
                f"HANNYA_NAME={MAPPER}\n"
                f"HANNYA_REDUCE={int(st['reduce_mib'])}\n"
                f"HANNYA_PBKDF={st['pbkdf']}\n"
                f"HANNYA_HASH={st['hash']}\n"
                f"HANNYA_DISCARD={1 if st.get('discard') else 0}\n"
                f"HANNYA_ROOT_ORIG='{root_orig}'\n"
                f"HANNYA_ETA='{eta}'\n"
                f"HANNYA_MKCONF='{mkconf}'\n"
                f"HANNYA_DEVICE='{dev}'\n")
        ch.write(CONF, conf, 0o644)
        ch.write(HOOK_RT, open(os.path.join(BOOT, "hannya.hook")).read(), 0o644)
        ch.write(HOOK_BUILD, open(os.path.join(BOOT, "hannya.install")).read(), 0o644)
        ch.write(FINISH_SH, open(os.path.join(BOOT, "hannya-finish.sh")).read(), 0o755)
        ch.write(FINISH_UNIT, open(os.path.join(BOOT, "hannya-finish.service")).read(), 0o644)

        # 4 -- HOOKS + kernel command line ------------------------------
        step(4, total, "Updating initramfs hooks and kernel command line")
        ch.write(mkconf, HOOKS_RE.sub(lambda mm: mm.group(1) + " ".join(hooks) + mm.group(3),
                                      txt, count=1), 0o644)
        refs = {f"partuuid={partuuid}", f"uuid={fsuuid}", dev.lower(),
                f"/dev/disk/by-partuuid/{partuuid}", f"/dev/disk/by-uuid/{fsuuid}"}
        edited = 0
        discard = bool(st.get("discard"))
        if boot["uki"]:
            path = "/etc/kernel/cmdline"
            if os.path.exists(path):
                cur = open(path).read().strip()
            else:
                cur = " ".join(t for t in open("/proc/cmdline").read().split()
                               if not t.startswith(("BOOT_IMAGE=", "initrd=")))
            new = edit_cmdline(cur, refs, partuuid, discard)
            log(f"  {path}:", "dim")
            log(f"    - {cur}", "red")
            log(f"    + {new}", "green")
            ch.write(path, new + "\n", 0o644)
            edited += 1
        for entry in sorted(glob.glob("/boot/loader/entries/*.conf") +
                            glob.glob("/efi/loader/entries/*.conf")):
            etxt = open(entry).read()
            om = re.search(r"^options\s+(.*)$", etxt, re.M)
            if not om or "root=" not in om.group(1):
                continue
            rootval = re.search(r"root=(\S+)", om.group(1)).group(1).lower()
            if rootval not in refs:
                log(f"  {entry}: root={rootval} is another system, leaving it alone", "dim")
                continue
            new = edit_cmdline(om.group(1), refs, partuuid, discard)
            log(f"  {entry}:  + cryptdevice=…  root=/dev/mapper/{MAPPER}", "green")
            ch.write(entry, etxt[:om.start(1)] + new + etxt[om.end(1):], 0o644)
            edited += 1
        if boot["grub"]:
            gpath = "/etc/default/grub"
            gtxt = open(gpath).read()
            gm = re.search(r'^GRUB_CMDLINE_LINUX="([^"]*)"', gtxt, re.M)
            if gm:
                new = edit_cmdline(gm.group(1), refs, partuuid, discard, require_root=False)
                ch.write(gpath, gtxt[:gm.start(1)] + new + gtxt[gm.end(1):], 0o644)
                ch.grub = True
                edited += 1
                log(f"  {gpath}: GRUB_CMDLINE_LINUX += cryptdevice=…", "green")
        if not edited:
            raise Fail("could not find where your kernel command line is set "
                       "(no UKI, systemd-boot entry or GRUB config matched)")
        ch.save()

        # 5 -- rebuild -----------------------------------------------------
        step(5, total, "Rebuilding the initramfs")
        run(["mkinitcpio", "-P"], dry=dry)
        if ch.grub:
            run(["grub-mkconfig", "-o", "/boot/grub/grub.cfg"], dry=dry)

        # 6 -- verify ------------------------------------------------------
        step(6, total, "Verifying the new boot image")
        if dry:
            log("  (dry run: would check every image for the hook, cryptsetup and dm-crypt)", "dim")
        else:
            verify_images(partuuid)

        # 7 -- finish service ----------------------------------------------
        step(7, total, "Enabling the clean-up service")
        run(["systemctl", "daemon-reload"], dry=dry)
        run(["systemctl", "enable", "hannya-finish.service"], dry=dry)
    except Exception:
        if not dry:
            log("Something failed: undoing every change...", "yellow")
            try:
                ch.save()
                _undo({"backups": ch.backups, "created": ch.created, "grub": ch.grub},
                      grow=True)
            except Exception as e2:  # noqa: BLE001
                log(f"rollback problem: {e2}. Backups are in {BACKUP}", "red")
        raise

    log("")
    log("Everything is ready. On the next boot you will see the Hannya mask,", "cyan")
    log("set your passphrase twice, and the encryption runs before your", "cyan")
    log("desktop starts. Keep the machine plugged in.", "cyan")
    emit(t="done", ok=True, s="dry run complete" if dry else "scheduled: reboot to encrypt",
         reboot=not dry)


def _undo(manifest, grow):
    restore(manifest)
    subprocess.run(["systemctl", "disable", "hannya-finish.service"], capture_output=True)
    for p in (CONF, HOOK_RT, HOOK_BUILD, FINISH_SH, FINISH_UNIT):
        if os.path.exists(p):
            os.remove(p)
    run(["systemctl", "daemon-reload"], check=False)
    run(["mkinitcpio", "-P"], check=False)
    if manifest.get("grub"):
        run(["grub-mkconfig", "-o", "/boot/grub/grub.cfg"], check=False)
    if grow:
        run(["btrfs", "filesystem", "resize", "max", "/"], check=False)
    if os.path.isdir(BACKUP):
        shutil.rmtree(BACKUP, ignore_errors=True)


def cancel(dev, st):
    step(1, 1, "Cancelling the scheduled encryption")
    if not os.path.exists(CONF) and not os.path.exists(MANIFEST):
        log("nothing is scheduled", "green")
        emit(t="done", ok=True, s="nothing to cancel")
        return
    if subprocess.run(["cryptsetup", "isLuks", dev]).returncode == 0:
        raise Fail(f"{dev} is already LUKS; encryption has happened and cannot be cancelled")
    manifest = json.load(open(MANIFEST)) if os.path.exists(MANIFEST) else {}
    if st.get("dry_run"):
        log(f"  would restore {len(manifest.get('backups', []))} files and rebuild the initramfs")
        emit(t="done", ok=True, s="dry run complete")
        return
    _undo(manifest, grow=True)
    emit(t="done", ok=True, s="cancelled: your system boots exactly as before")


def finish(dev, st):
    """Run the (current) clean-up script now instead of waiting for a reboot."""
    step(1, 1, "Finishing: removing the one-time boot step")
    if not os.path.exists(CONF):
        log("nothing left to clean up", "green")
        emit(t="done", ok=True, s="already clean")
        return
    script = os.path.join(BOOT, "hannya-finish.sh")
    if st.get("dry_run"):
        run(["bash", script], dry=True)
        emit(t="done", ok=True, s="dry run complete")
        return
    run(["bash", script])
    if os.path.exists(CONF):
        raise Fail("the boot step is still installed (see the messages above)")
    emit(t="done", ok=True, s="clean-up complete: your PC now boots like any encrypted install",
         finished=True)
