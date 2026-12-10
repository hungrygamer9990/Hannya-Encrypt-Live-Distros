#!/usr/bin/env python3
"""
Hannya privileged backend.

Runs as root (started by the GUI through pkexec, or directly when the GUI
already runs as root). It reads ONE JSON request line on stdin and streams
JSON event lines on stdout. It never opens a network connection.

Request:
  {"action": "encrypt" | "resume" | "probe",
   "device": "/dev/sdXN",
   "password": "...",            # encrypt / resume only
   "settings": {...}}

Events (one JSON object per line):
  {"t": "log",      "s": text, "c": colour}   normal output line
  {"t": "cmd",      "s": text}                 a command being run
  {"t": "progress", "s": text, "p": 0..100}    overwrite-in-place line
  {"t": "step",     "n": i, "of": n, "s": text}
  {"t": "done",     "ok": bool, "s": text}
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

MiB = 1024 * 1024

DEFAULTS = {
    "reduce_mib": 32,        # space handed to the LUKS2 header (data shift)
    "pbkdf": "argon2id",
    "hash": "sha512",
    "fsck": True,            # btrfs check --readonly before encrypting
    "remount": True,         # unlock + mount again afterwards
    "header_backup": "",     # directory for a LUKS header backup ("" = off)
    "dry_run": False,
    "discard": False,        # allow TRIM through dm-crypt (system mode)
}

SYSTEM_MOUNTS = {"/", "/usr", "/var", "/etc", "/boot", "/home", "/nix", "/opt"}


# --------------------------------------------------------------------------
# event output
# --------------------------------------------------------------------------
def emit(**ev):
    try:
        sys.stdout.write(json.dumps(ev) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        # GUI went away: keep working, an interrupted reencrypt is worse
        pass


def log(s, c=None):
    emit(t="log", s=s, c=c)


def step(n, of, s):
    emit(t="step", n=n, of=of, s=s)


class Fail(Exception):
    pass


class _SkipShrink(Exception):
    pass


# --------------------------------------------------------------------------
# command helpers
# --------------------------------------------------------------------------
PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def run(argv, stdin_data=None, check=True, quiet=False, dry=False, mutating=True):
    """Run a command, stream its output into the terminal pane, return output."""
    emit(t="cmd", s="$ " + " ".join(argv))
    if dry and mutating:
        log("  (dry run: not executed)", "dim")
        return 0, ""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
    )
    if stdin_data is not None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except BrokenPipeError:
            pass
    out = []
    buf = b""
    while True:
        chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
        if not chunk:
            break
        buf += chunk
        while True:
            m = re.search(rb"[\r\n]", buf)
            if not m:
                break
            line = buf[: m.start()].decode("utf-8", "replace")
            sep = buf[m.start():m.start() + 1]
            buf = buf[m.end():]
            if not line.strip():
                continue
            out.append(line)
            pct = PCT.search(line)
            if sep == b"\r" or (pct and line.lstrip().lower().startswith("progress")):
                emit(t="progress", s=line.strip(), p=float(pct.group(1)) if pct else None)
            elif not quiet:
                log("  " + line)
    if buf.strip():
        line = buf.decode("utf-8", "replace")
        out.append(line)
        if not quiet:
            log("  " + line)
    rc = proc.wait()
    text = "\n".join(out)
    if check and rc != 0:
        if quiet and text:
            log(text, "red")
        raise Fail(f"{argv[0]} exited with status {rc}")
    return rc, text


def capture(argv):
    """Quiet read-only command, returns stdout (stderr discarded)."""
    r = subprocess.run(argv, capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})
    if r.returncode != 0:
        raise Fail(f"{' '.join(argv)} failed: {r.stderr.strip()}")
    return r.stdout


def need(*tools):
    missing = [t for t in tools if not shutil.which(t)]
    if missing:
        raise Fail("missing required tools: " + ", ".join(missing))


# --------------------------------------------------------------------------
# inspection
# --------------------------------------------------------------------------
def lsblk_info(dev):
    data = json.loads(capture(["lsblk", "-J", "-b", "-o",
                               "NAME,PATH,TYPE,FSTYPE,SIZE,UUID,LABEL,MOUNTPOINTS", dev]))
    node = data["blockdevices"][0]
    node["mountpoints"] = [m for m in (node.get("mountpoints") or []) if m]
    return node


def dev_size(dev):
    return int(capture(["blockdev", "--getsize64", dev]).strip())


def btrfs_devices(mnt):
    """[(devid, size_bytes, path)] for the filesystem mounted at mnt."""
    out = capture(["btrfs", "filesystem", "show", "--raw", mnt])
    devs = []
    for m in re.finditer(r"devid\s+(\d+)\s+size\s+(\d+)\s+used\s+\d+\s+path\s+(\S+)", out):
        devs.append((int(m.group(1)), int(m.group(2)), m.group(3)))
    return devs


def unallocated(mnt, devid):
    out = capture(["btrfs", "device", "usage", "-b", mnt])
    block = None
    for chunk in re.split(r"\n(?=\S)", out):
        if re.search(rf"ID:\s*{devid}\b", chunk):
            block = chunk
    if block:
        m = re.search(r"Unallocated:\s+(\d+)", block)
        if m:
            return int(m.group(1))
    return None


def same_device(a, b):
    try:
        return os.stat(a).st_rdev == os.stat(b).st_rdev
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


# --------------------------------------------------------------------------
# actions
# --------------------------------------------------------------------------
def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def do_probe(dev, st):
    need("lsblk", "blockdev", "btrfs")
    info = lsblk_info(dev)
    log(f"device     {info['path']}  ({info['type']})")
    log(f"fstype     {info.get('fstype')}")
    log(f"size       {human(int(info['size']))}")
    log(f"mounted at {', '.join(info['mountpoints']) or '(not mounted)'}")
    emit(t="done", ok=True, s="probe complete")


def do_encrypt(dev, password, st):
    dry = bool(st["dry_run"])
    reduce = int(st["reduce_mib"]) * MiB
    total = 7
    need("lsblk", "blockdev", "btrfs", "cryptsetup", "mount", "umount", "wipefs")

    if dry:
        log("DRY RUN: nothing will be written to disk.", "yellow")

    # 1 ── preflight ---------------------------------------------------------
    step(1, total, "Preflight checks")
    if os.geteuid() != 0 and not dry:
        raise Fail("the backend must run as root")
    if not os.path.exists(dev):
        raise Fail(f"{dev} does not exist")
    info = lsblk_info(dev)
    if info.get("fstype") != "btrfs":
        raise Fail(f"{dev} is '{info.get('fstype')}', not btrfs")
    if info["type"] not in ("part", "disk", "loop", "lvm", "raid0", "raid1", "md"):
        raise Fail(f"refusing device type '{info['type']}'")
    mounts = info["mountpoints"]
    system = any(m in SYSTEM_MOUNTS for m in mounts)
    if system and dry:
        log(f"{dev} holds the running system ({', '.join(mounts)}). Showing the plan only; "
            "the real run must be done from a live USB.", "yellow")
    elif system:
        raise Fail(f"{dev} is mounted as a system path ({', '.join(mounts)}). "
                   "It cannot be unmounted while the system runs from it. "
                   "Boot a live USB and run Hannya from there.")
    if len(password) < 8 and not dry:
        raise Fail("passphrase is shorter than 8 characters")
    try:
        part = dev_size(dev)
    except Fail:
        if not dry:
            raise
        part = int(info["size"])
    log(f"partition size  {human(part)} ({part} bytes)")
    log(f"LUKS2 space     {human(reduce)} (data shift)")
    log(f"cipher          aes-xts-plain64, 512-bit key (AES-256), {st['pbkdf']}, {st['hash']}")

    # 2 ── mount (if needed) and shrink -------------------------------------
    step(2, total, "Shrinking btrfs to make room for the LUKS2 header")
    tmpdir = None
    mnt = mounts[0] if mounts else None
    try:
        if dry and os.geteuid() != 0:
            log(f"(dry run as normal user: would shrink the filesystem to "
                f"{human((part - reduce) // 4096 * 4096)})", "dim")
            run(["btrfs", "filesystem", "resize", f"1:{(part - reduce) // 4096 * 4096}",
                 mnt or "<tmp-mount>"], dry=True)
            raise _SkipShrink()
        if not mnt:
            tmpdir = tempfile.mkdtemp(prefix="hannya-", dir="/run" if os.path.isdir("/run") else None)
            mnt = tmpdir
            run(["mount", "-t", "btrfs", dev, mnt], mutating=False)
        devs = btrfs_devices(mnt)
        if len(devs) != 1:
            raise Fail(f"this btrfs spans {len(devs)} devices; only single-device "
                       "filesystems are supported")
        devid, fs_size, _ = devs[0]
        target = (part - reduce) // 4096 * 4096
        log(f"filesystem size {human(fs_size)}; must be <= {human(target)}")
        if fs_size <= target:
            log("already small enough, no shrink needed", "green")
        else:
            delta = fs_size - target
            free = unallocated(mnt, devid)
            if free is not None:
                log(f"unallocated on device: {human(free)}; shrinking by {human(delta)}")
            run(["btrfs", "filesystem", "resize", f"{devid}:{target}", mnt], dry=dry)
            if not dry:
                new = btrfs_devices(mnt)[0][1]
                if new > target:
                    raise Fail(f"resize did not take effect (size {new} > {target})")
                log(f"filesystem is now {human(new)}", "green")
        run(["sync"], dry=dry)
    except _SkipShrink:
        pass
    finally:
        if tmpdir:
            subprocess.run(["umount", tmpdir], capture_output=True)
            os.rmdir(tmpdir)

    # 3 ── unmount ----------------------------------------------------------
    step(3, total, "Unmounting")
    restore = []   # (mountpoint, subvolume path, options)
    for m in mounts:
        try:
            fm = json.loads(capture(["findmnt", "-J", "-n", "-o", "TARGET,FSROOT,OPTIONS",
                                     "--mountpoint", m]))["filesystems"][0]
            opts = [o for o in fm["options"].split(",")
                    if not o.startswith(("subvol=", "subvolid="))]
            restore.append((m, fm.get("fsroot") or "/", ",".join(opts)))
        except Exception:  # noqa: BLE001
            restore.append((m, "/", "defaults"))
    if mounts:
        for m in sorted(mounts, key=len, reverse=True):
            rc, _ = run(["umount", m], check=False, dry=dry)
            if rc != 0:
                raise Fail(f"could not unmount {m} (busy?). The filesystem was only "
                           "shrunk, no data was changed. Close programs using it and retry.")
    else:
        log("not mounted, nothing to do")

    # 4 ── fsck -------------------------------------------------------------
    step(4, total, "Checking filesystem (read-only)")
    if st["fsck"]:
        run(["btrfs", "check", "--readonly", "--progress", dev], dry=dry)
    else:
        log("skipped (disabled in settings)", "dim")

    # 5 ── encrypt ----------------------------------------------------------
    step(5, total, "Encrypting in place (LUKS2, AES-256-XTS)")
    log("Do NOT power off or unplug until this finishes. If it is interrupted,", "yellow")
    log(f"it can be resumed with:  cryptsetup reencrypt --resume-only {dev}", "yellow")
    args = ["cryptsetup", "reencrypt", "--encrypt", "--type", "luks2",
            "--cipher", "aes-xts-plain64", "--key-size", "512",
            "--hash", st["hash"], "--pbkdf", st["pbkdf"],
            "--reduce-device-size", f"{int(st['reduce_mib'])}M",
            "--key-file", "-", "--batch-mode", "--progress-frequency", "1", dev]
    run(args, stdin_data=password.encode(), dry=dry)

    # 6 ── verify -----------------------------------------------------------
    step(6, total, "Verifying passphrase and header")
    run(["cryptsetup", "open", "--test-passphrase", "--key-file", "-", dev],
        stdin_data=password.encode(), dry=dry)
    uuid = "<uuid>" if dry else capture(["cryptsetup", "luksUUID", dev]).strip()
    log(f"LUKS UUID: {uuid}", "green")
    if st.get("header_backup"):
        d = st["header_backup"]
        if not dry:
            os.makedirs(d, exist_ok=True)
        f = os.path.join(d, f"luks-header-{os.path.basename(dev)}-{time.strftime('%Y%m%d-%H%M%S')}.img")
        run(["cryptsetup", "luksHeaderBackup", dev, "--header-backup-file", f], dry=dry)
        if not dry:
            uid = int(os.environ.get("PKEXEC_UID", os.environ.get("SUDO_UID", "0")))
            if uid:
                os.chown(f, uid, -1)
            os.chmod(f, 0o600)
        log(f"header backup: {f}  (keep it somewhere safe and offline)", "green")

    # 7 ── reopen -----------------------------------------------------------
    step(7, total, "Unlocking and remounting")
    name = "hannya_" + os.path.basename(dev)
    if st["remount"]:
        run(["cryptsetup", "open", "--key-file", "-", dev, name],
            stdin_data=password.encode(), dry=dry)
        for m, sub, opts in sorted(restore, key=lambda r: len(r[0])):
            o = ",".join(x for x in (opts, f"subvol={sub}") if x)
            run(["mount", "-t", "btrfs", "-o", o, f"/dev/mapper/{name}", m], check=False, dry=dry)
        log(f"unlocked as /dev/mapper/{name}" + (f", mounted at {mounts[0]}" if mounts else ""), "green")
    else:
        log("left locked (disabled in settings)", "dim")

    log("")
    log("To unlock at boot, add to /etc/crypttab:", "cyan")
    log(f"  {name}  UUID={uuid}  none  luks,discard")
    log("and point /etc/fstab at the mapper device:", "cyan")
    log(f"  /dev/mapper/{name}  <mountpoint>  btrfs  defaults  0 0")
    emit(t="done", ok=True, s="dry run complete" if dry else "encryption complete")


def do_resume(dev, password, st):
    need("cryptsetup")
    dry = bool(st["dry_run"])
    step(1, 1, "Resuming interrupted encryption")
    rc, dump = run(["cryptsetup", "luksDump", dev], quiet=True, check=False, mutating=False)
    if rc != 0:
        raise Fail(f"{dev} has no LUKS header")
    if "online-reencrypt" not in dump and "reencrypt" not in dump.lower():
        log("no interrupted reencryption found on this device", "green")
        emit(t="done", ok=True, s="nothing to resume")
        return
    run(["cryptsetup", "reencrypt", "--resume-only", "--key-file", "-",
         "--batch-mode", "--progress-frequency", "1", dev],
        stdin_data=password.encode(), dry=dry)
    emit(t="done", ok=True, s="resume complete")


def main():
    # keep running if the GUI closes the pipe
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    os.umask(0o077)
    try:
        req = json.loads(sys.stdin.readline())
        dev = req.get("device", "")
        if not re.fullmatch(r"/dev/[A-Za-z0-9._/-]+", dev) or ".." in dev:
            raise Fail("invalid device path")
        st = {**DEFAULTS, **(req.get("settings") or {})}
        if st["pbkdf"] not in ("argon2id", "argon2i", "pbkdf2"):
            raise Fail("invalid pbkdf")
        if st["hash"] not in ("sha256", "sha512"):
            raise Fail("invalid hash")
        if int(st["reduce_mib"]) not in (32, 64):
            raise Fail("invalid header size")
        action = req.get("action")
        pw = req.get("password", "")
        if action in ("schedule", "cancel", "finish"):
            # -I removes the script folder from sys.path; add it back explicitly
            sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
            sys.modules.setdefault("hannya_helper", sys.modules[__name__])
            import hannya_system
            {"schedule": hannya_system.schedule, "cancel": hannya_system.cancel,
             "finish": hannya_system.finish}[action](dev, st)
        elif action == "encrypt":
            do_encrypt(dev, pw, st)
        elif action == "resume":
            do_resume(dev, pw, st)
        elif action == "probe":
            do_probe(dev, st)
        else:
            raise Fail("unknown action")
    except Fail as e:
        log("ERROR: " + str(e), "red")
        emit(t="done", ok=False, s=str(e))
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        log(f"UNEXPECTED ERROR: {type(e).__name__}: {e}", "red")
        emit(t="done", ok=False, s=str(e))
        sys.exit(2)


if __name__ == "__main__":
    main()
