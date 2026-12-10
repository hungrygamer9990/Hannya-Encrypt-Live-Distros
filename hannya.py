#!/usr/bin/env python3
"""
Hannya - encrypt an existing btrfs partition in place with LUKS2 (AES-256).

GUI process: runs as the normal user, lists block devices, collects settings
and the passphrase, then starts hannya_helper.py as root (pkexec) and shows
its output in the built-in terminal pane.

Fully offline: no network access, no telemetry, no update checks.
"""

import glob
import json
import os
import re
import subprocess
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

APP_ID = "local.hannya.Encryptor"
HERE = os.path.dirname(os.path.realpath(__file__))
HELPER = os.path.join(HERE, "hannya_helper.py")
SYSTEM_MOUNTS = {"/", "/usr", "/var", "/etc", "/boot", "/home", "/nix", "/opt"}

HANNYA = r"""
       ,                                         ,
      /(                                         )\
     / (                                         ) \
    (   \.          _..--------.._           ./   )
     \    `\.   .-'`              `'-.    ./'    /
      `\.   `\./    .---.    .---.    \./'   ./'
         `\.  /   .' /\ \    / /\ `.   \  ./'
           | |   /  /  \ \  / /  \  \   | |
           | |  |  ( () )|  |( () )  |  | |
           | |   \  \__/ /  \ \__/  /   | |
           |  \   `.   .'    `.   .'   /  |
           |   `-._`--'  /\   `--'_.-'    |
            \      `    (  )    '        /
             \    ._____/__\_____.      /
              \   |\  /\  /\  /\ /|    /
               \  | \/  \/  \/  \/ |   /
                \ | /\  /\  /\  /\ |  /
                 \|/  \/  \/  \/  \| /
                  `-.____________.-'
                       `------'
"""

BANNER = "      H  A  N  N  Y  A      般 若      btrfs  ->  LUKS2 / AES-256"

CSS = """
/* ---- COSMIC-inspired dark palette ---- */
:root {
  --accent-color: #63d0df;
  --accent-bg-color: #63d0df;
  --accent-fg-color: #0d2a2e;
  --destructive-color: #ff8f8f;
  --destructive-bg-color: #e05d5d;
  --destructive-fg-color: #ffffff;
  --window-bg-color: #1b1b1b;
  --window-fg-color: #e4e4e4;
  --view-bg-color: #232323;
  --view-fg-color: #e4e4e4;
  --headerbar-bg-color: #1b1b1b;
  --headerbar-fg-color: #e4e4e4;
  --headerbar-shade-color: transparent;
  --card-bg-color: #272727;
  --card-fg-color: #e4e4e4;
  --popover-bg-color: #2e2e2e;
  --dialog-bg-color: #272727;
}
window, .background { font-family: "Open Sans", "Fira Sans", "Inter", "Noto Sans", sans-serif; }
headerbar { box-shadow: none; border-bottom: none; min-height: 48px; }
.app-title { font-weight: 700; font-size: 15px; letter-spacing: 0.06em; }
.app-subtitle { font-size: 11px; color: alpha(#e4e4e4, 0.55); }

.panel {
  background-color: #232323;
  border-radius: 16px;
  padding: 14px;
}
.panel-title { font-weight: 700; font-size: 13px; color: alpha(#e4e4e4, 0.85); }
.dim { color: alpha(#e4e4e4, 0.55); }
list.boxed-list, .boxed-list { background-color: #2b2b2b; border-radius: 12px; box-shadow: none; }
list.boxed-list > row { border-bottom: 1px solid alpha(#ffffff, 0.04); }
row.activatable:hover { background-color: alpha(#63d0df, 0.06); }
row.part-selected { background-color: alpha(#63d0df, 0.14); }

.pill-status {
  border-radius: 999px; padding: 2px 10px; font-size: 11px; font-weight: 700;
}
.st-ready   { background-color: alpha(#63d0df, 0.18); color: #63d0df; }
.st-active  { background-color: alpha(#94e08c, 0.18); color: #94e08c; }
.st-system  { background-color: alpha(#ff8f8f, 0.16); color: #ff8f8f; }
.st-luks    { background-color: alpha(#d7b4ff, 0.18); color: #d7b4ff; }
.st-locked  { background-color: alpha(#ffffff, 0.08); color: alpha(#e4e4e4, 0.6); }

button.cosmic-go {
  border-radius: 999px; min-height: 40px; font-weight: 700; font-size: 14px;
}
button.pill-small { border-radius: 999px; }

/* ---- terminal pane ---- */
.term-frame {
  background-color: #0e0f10;
  border-radius: 16px;
  border: 1px solid alpha(#63d0df, 0.12);
}
.term-bar { padding: 8px 14px; border-bottom: 1px solid alpha(#ffffff, 0.05); }
.term-dot { min-width: 10px; min-height: 10px; border-radius: 999px; }
.dot-r { background-color: #ff6b6b; } .dot-y { background-color: #f6c35b; } .dot-g { background-color: #63d0df; }
.term-title { font-family: "Noto Sans Mono", "Hack", monospace; font-size: 12px; color: alpha(#e4e4e4, 0.6); }
textview.term, textview.term text {
  background-color: transparent; color: #d8dee2;
  font-family: "Noto Sans Mono", "Hack", "JetBrains Mono", monospace; font-size: 12px;
}
progressbar.term-progress trough { min-height: 4px; border-radius: 999px; background-color: alpha(#ffffff, 0.06); }
progressbar.term-progress progress { min-height: 4px; border-radius: 999px; background-color: #63d0df; }
levelbar.strength block.filled.low { background-color: #ff8f8f; }
levelbar.strength block.filled.high { background-color: #f6c35b; }
levelbar.strength block.filled.full { background-color: #63d0df; }
levelbar.strength trough { border-radius: 999px; }
"""


# ==========================================================================
# terminal pane
# ==========================================================================
class Terminal(Gtk.Box):
    COLORS = {
        "red": "#ff6b6b", "green": "#94e08c", "yellow": "#f6c35b", "cyan": "#63d0df",
        "magenta": "#d7b4ff", "dim": "#6f7a80", "white": "#ffffff",
        "mask1": "#ff5c5c", "mask2": "#e04848", "mask3": "#b83a3a", "accent": "#63d0df",
    }

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("term-frame")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_overflow(Gtk.Overflow.HIDDEN)

        bar = Gtk.Box(spacing=8)
        bar.add_css_class("term-bar")
        for c in ("dot-r", "dot-y", "dot-g"):
            d = Gtk.Box()
            d.add_css_class("term-dot")
            d.add_css_class(c)
            d.set_valign(Gtk.Align.CENTER)
            bar.append(d)
        self.title = Gtk.Label(label="hannya — output", xalign=0)
        self.title.add_css_class("term-title")
        self.title.set_margin_start(8)
        self.title.set_hexpand(True)
        bar.append(self.title)
        clear = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Clear output")
        clear.add_css_class("flat")
        clear.connect("clicked", lambda *_: self.clear())
        bar.append(clear)
        self.append(bar)

        self.progress = Gtk.ProgressBar()
        self.progress.add_css_class("term-progress")
        self.progress.set_margin_start(14)
        self.progress.set_margin_end(14)
        self.progress.set_visible(False)
        self.append(self.progress)

        self.view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.view.add_css_class("term")
        for side in ("top", "bottom", "left", "right"):
            getattr(self.view, f"set_{side}_margin")(14)
        self.buf = self.view.get_buffer()
        for name, col in self.COLORS.items():
            if name.startswith("mask"):
                # never wrap the ASCII art: a wrapped mask is a broken mask
                self.buf.create_tag(name, foreground=col, wrap_mode=Gtk.WrapMode.NONE)
            else:
                self.buf.create_tag(name, foreground=col)
        self.buf.create_tag("bold", weight=Pango.Weight.BOLD)
        self.buf.create_tag("cmd", foreground="#63d0df", weight=Pango.Weight.BOLD)
        self.end_mark = self.buf.create_mark("end", self.buf.get_end_iter(), False)
        self.progress_mark = None

        self.scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.scroller.set_child(self.view)
        self.append(self.scroller)

    # -- writing -----------------------------------------------------------
    def _insert(self, text, *tags):
        it = self.buf.get_end_iter()
        tags = [t for t in tags if t]
        if tags:
            self.buf.insert_with_tags_by_name(it, text, *tags)
        else:
            self.buf.insert(it, text)
        self.view.scroll_to_mark(self.end_mark, 0.0, False, 0, 1)

    def write(self, text, *tags):
        self.progress_mark = None
        self._insert(text + "\n", *tags)

    def progress_line(self, text, pct=None):
        if self.progress_mark is not None:
            start = self.buf.get_iter_at_mark(self.progress_mark)
            self.buf.delete(start, self.buf.get_end_iter())
        else:
            self.progress_mark = self.buf.create_mark(None, self.buf.get_end_iter(), True)
        self._insert("  " + text + "\n", "accent")
        if pct is not None:
            self.progress.set_visible(True)
            self.progress.set_fraction(max(0.0, min(1.0, pct / 100.0)))

    def clear(self):
        self.buf.set_text("")
        self.progress_mark = None

    def typeout(self, lines, delay=28, done=None):
        """Print (text, tag) lines one by one for the boot animation."""
        lines = list(lines)

        def tick():
            if not lines:
                if done:
                    done()
                return False
            text, tag = lines.pop(0)
            self.write(text, tag)
            return True

        GLib.timeout_add(delay, tick)


# ==========================================================================
# partition discovery (unprivileged)
# ==========================================================================
def human(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if n < 1024 or unit == "PiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def scan_devices():
    out = subprocess.run(
        ["lsblk", "-J", "-b", "-o",
         "NAME,PATH,TYPE,FSTYPE,SIZE,FSSIZE,FSUSED,LABEL,UUID,MOUNTPOINTS,MODEL"],
        capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "lsblk failed")
    flat = []

    def walk(nodes, parent_model=""):
        for n in nodes:
            n["model"] = n.get("model") or parent_model
            n["mountpoints"] = [m for m in (n.get("mountpoints") or []) if m]
            flat.append(n)
            walk(n.get("children") or [], n["model"])

    walk(json.loads(out.stdout).get("blockdevices", []))
    uuid_count = {}
    for n in flat:
        if n.get("fstype") == "btrfs" and n.get("uuid"):
            uuid_count[n["uuid"]] = uuid_count.get(n["uuid"], 0) + 1

    sched = scheduled()
    devs = []
    for n in flat:
        fs = n.get("fstype")
        if fs not in ("btrfs", "crypto_LUKS") or n.get("type") in ("rom", "zram"):
            continue
        mounts = n["mountpoints"]
        if sched and sched.get("HANNYA_DEVICE") == n["path"] and fs == "crypto_LUKS":
            status, cls, ok = "Clean-up needed", "st-active", True
            why = ("Encryption is done, but the one-time boot step is still installed. "
                   "Finish clean-up removes it so your PC boots like any encrypted install.")
        elif n.get("type") == "crypt":
            status, cls, ok = "Encrypted", "st-luks", False
            why = "This is an unlocked LUKS volume: it is already encrypted."
        elif fs == "crypto_LUKS" and n.get("children"):
            status, cls, ok = "Encrypted", "st-luks", False
            why = "Already encrypted and unlocked."
        elif sched and sched.get("HANNYA_DEVICE") == n["path"]:
            status, cls, ok = "Scheduled", "st-active", True
            why = ("Encryption is set up to run on the next boot. Reboot to encrypt, "
                   "or cancel it to put everything back the way it was.")
        elif fs == "crypto_LUKS":
            status, cls, ok = "LUKS", "st-luks", True
            why = "Already LUKS. Select to resume an interrupted encryption."
        elif uuid_count.get(n.get("uuid"), 0) > 1:
            status, cls, ok = "Multi-device", "st-locked", False
            why = "btrfs spanning several devices is not supported."
        elif any(m in SYSTEM_MOUNTS for m in mounts):
            status, cls, ok = "System", "st-system", True
            why = ("Your running system lives here. It can't be unmounted while you use it, so "
                   "Hannya prepares everything now and encrypts it on the next boot, before "
                   "the system starts. You set the passphrase on that boot screen.")
        elif mounts:
            status, cls, ok = "Active", "st-active", True
            why = "Mounted. It will be shrunk online, then unmounted for encryption."
        else:
            status, cls, ok = "Ready", "st-ready", True
            why = "Not mounted. It will be mounted briefly to shrink it."
        n.update(status=status, status_cls=cls, ok=ok, why=why, pickable=ok,
                 system=status in ("System", "Scheduled") and "/" in mounts,
                 scheduled=status == "Scheduled", cleanup=status == "Clean-up needed")
        devs.append(n)
    # active (mounted) btrfs first, then ready ones, then the rest
    order = {"Clean-up needed": -1, "Scheduled": 0, "System": 1, "Active": 2, "Ready": 3, "LUKS": 4,
             "Encrypted": 5, "Multi-device": 6}
    devs.sort(key=lambda d: (order.get(d["status"], 9), d["path"]))
    return devs


def scheduled():
    """Contents of /etc/hannya/hannya.conf if a boot-time encryption is pending."""
    try:
        txt = open("/etc/hannya/hannya.conf").read()
    except OSError:
        return None
    return {k: v.strip("'\"") for k, v in re.findall(r"^(\w+)=(.*)$", txt, re.M)}


def boot_summary():
    """Unprivileged look at the boot setup, for display only."""
    out = []
    try:
        efi = subprocess.run(["efibootmgr"], capture_output=True, text=True).stdout
        cur = re.search(r"BootCurrent:\s*(\w+)", efi)
        loader = "unknown"
        if "systemd-boot" in efi.lower() or "Linux Boot Manager" in efi:
            loader = "systemd-boot"
        elif "grub" in efi.lower():
            loader = "GRUB"
        out.append(("boot manager", loader))
    except FileNotFoundError:
        pass
    uki = any(re.search(r"^\s*\w+_uki=", open(p).read(), re.M)
              for p in glob.glob("/etc/mkinitcpio.d/*.preset"))
    if uki:
        out.append(("kernel image", "unified kernel image (cmdline in /etc/kernel/cmdline)"))
    try:
        m = re.search(r"^\s*HOOKS=\(([^)]*)\)", open("/etc/mkinitcpio.conf").read(), re.M)
        hooks = m.group(1).split() if m else []
        style = "systemd (sd-encrypt: not supported yet)" if "systemd" in hooks else "busybox + udev"
        out.append(("initramfs", f"mkinitcpio, {style}"))
    except OSError:
        out.append(("initramfs", "no mkinitcpio found (not supported yet)"))
    return out


def strength(pw):
    if not pw:
        return 0.0, ""
    pool = 0
    pool += 26 if re.search(r"[a-z]", pw) else 0
    pool += 26 if re.search(r"[A-Z]", pw) else 0
    pool += 10 if re.search(r"\d", pw) else 0
    pool += 33 if re.search(r"[^A-Za-z0-9]", pw) else 0
    import math
    bits = len(pw) * math.log2(max(pool, 2))
    if len(set(pw)) <= 2:
        bits = min(bits, 10)
    label = ("very weak" if bits < 40 else "weak" if bits < 60 else
             "good" if bits < 80 else "strong")
    return min(bits / 100.0, 1.0), f"~{bits:.0f} bits · {label}"


# ==========================================================================
# main window
# ==========================================================================
class HannyaWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Hannya", icon_name=APP_ID)
        self.set_default_size(1240, 780)
        self.devices = []
        self.selected = None
        self.rows = []
        self.proc = None
        self.running = False

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        outer = Gtk.Box(spacing=10)
        mask = Gtk.Image(icon_name=APP_ID, pixel_size=30)
        outer.append(mask)
        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        outer.append(tbox)
        t = Gtk.Label(label="HANNYA", xalign=0)
        t.add_css_class("app-title")
        s = Gtk.Label(label="btrfs  →  LUKS2  ·  AES-256-XTS  ·  offline", xalign=0)
        s.add_css_class("app-subtitle")
        tbox.append(t)
        tbox.append(s)
        header.set_title_widget(outer)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan partitions")
        refresh.connect("clicked", lambda *_: self.refresh(verbose=True))
        header.pack_start(refresh)
        quit_btn = Gtk.Button(icon_name="application-exit-symbolic", tooltip_text="Quit (Ctrl+Q)")
        quit_btn.connect("clicked", lambda *_: self.close())
        header.pack_end(quit_btn)
        toolbar.add_top_bar(header)

        self.toast = Adw.ToastOverlay()
        root = Gtk.Box(spacing=12)
        root.set_margin_start(12)
        root.set_margin_end(12)
        root.set_margin_bottom(12)
        self.toast.set_child(root)
        toolbar.set_content(self.toast)
        self.set_content(toolbar)

        # ---- left column ---------------------------------------------------
        left_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        left_scroll.set_size_request(430, -1)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        left_scroll.set_child(left)
        root.append(left_scroll)

        # partitions
        p_panel = self._panel(left, "Partitions")
        self.part_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.part_list.add_css_class("boxed-list")
        p_panel.append(self.part_list)
        self.part_hint = Gtk.Label(xalign=0, wrap=True)
        self.part_hint.add_css_class("dim")
        self.part_hint.add_css_class("caption")
        p_panel.append(self.part_hint)

        # settings
        s_panel = self._panel(left, "Settings")
        sg = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        sg.add_css_class("boxed-list")
        s_panel.append(sg)
        cipher = Adw.ActionRow(title="Cipher", subtitle="aes-xts-plain64 · 512-bit key = AES-256")
        lock = Gtk.Image(icon_name="channel-secure-symbolic")
        cipher.add_suffix(lock)
        sg.append(cipher)
        self.reduce_row = Adw.ComboRow(title="Header space",
                                       subtitle="How much btrfs is shrunk by",
                                       model=Gtk.StringList.new(["32 MiB (minimum)", "64 MiB"]))
        sg.append(self.reduce_row)
        self.pbkdf_row = Adw.ComboRow(title="Key derivation",
                                      model=Gtk.StringList.new(["argon2id", "pbkdf2"]))
        self.pbkdf_row.set_subtitle("pbkdf2 if your bootloader is GRUB")
        sg.append(self.pbkdf_row)
        self.hash_row = Adw.ComboRow(title="Hash", model=Gtk.StringList.new(["sha512", "sha256"]))
        sg.append(self.hash_row)
        self.fsck_row = Adw.SwitchRow(title="Check filesystem first",
                                      subtitle="btrfs check --readonly before encrypting",
                                      active=True)
        sg.append(self.fsck_row)
        self.remount_row = Adw.SwitchRow(title="Unlock &amp; remount after", active=True)
        sg.append(self.remount_row)
        self.discard_row = Adw.SwitchRow(title="Allow TRIM on SSD",
                                         subtitle="Faster SSD, but reveals which blocks are free",
                                         active=False)
        sg.append(self.discard_row)
        self.backup_row = Adw.EntryRow(title="LUKS header backup folder (optional)")
        sg.append(self.backup_row)
        self.dry_row = Adw.SwitchRow(title="Dry run",
                                     subtitle="Show the commands, change nothing",
                                     active=False)
        self.dry_row.connect("notify::active", lambda *_: self._validate())
        sg.append(self.dry_row)

        # passphrase
        k_panel = self._panel(left, "Passphrase")
        kg = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        kg.add_css_class("boxed-list")
        k_panel.append(kg)
        self.pw1 = Adw.PasswordEntryRow(title="Passphrase")
        self.pw2 = Adw.PasswordEntryRow(title="Retype passphrase")
        self.pw1.connect("changed", lambda *_: self._validate())
        self.pw2.connect("changed", lambda *_: self._validate())
        self.pw2.connect("entry-activated", lambda *_: self.on_go())
        kg.append(self.pw1)
        kg.append(self.pw2)
        self.level = Gtk.LevelBar(min_value=0, max_value=1, mode=Gtk.LevelBarMode.CONTINUOUS)
        self.level.add_css_class("strength")
        self.level.add_offset_value("low", 0.4)
        self.level.add_offset_value("high", 0.6)
        self.level.add_offset_value("full", 1.0)
        k_panel.append(self.level)
        self.boot_note = Gtk.Label(xalign=0, wrap=True, visible=False, label=(
            "For your running system the passphrase is set on the boot screen (typed twice) "
            "right before encryption starts. It is never written to the unencrypted boot "
            "partition, which would make the encryption pointless."))
        self.boot_note.add_css_class("caption")
        k_panel.append(self.boot_note)
        self.pw_hint = Gtk.Label(xalign=0)
        self.pw_hint.add_css_class("dim")
        self.pw_hint.add_css_class("caption")
        k_panel.append(self.pw_hint)

        self.go = Gtk.Button(label="Encrypt partition")
        self.go.add_css_class("cosmic-go")
        self.go.add_css_class("destructive-action")
        self.go.set_sensitive(False)
        self.go.connect("clicked", lambda *_: self.on_go())
        left.append(self.go)
        self.close_btn = Gtk.Button(label="Done: close Hannya", visible=False)
        self.close_btn.add_css_class("cosmic-go")
        self.close_btn.add_css_class("suggested-action")
        self.close_btn.connect("clicked", lambda *_: self.close())
        left.append(self.close_btn)

        # ---- right: terminal ----------------------------------------------
        self.term = Terminal()
        root.append(self.term)

        self.connect("close-request", self.on_close)
        self.boot()

    # ---------------------------------------------------------------- utils
    def _panel(self, parent, title):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("panel")
        lab = Gtk.Label(label=title, xalign=0)
        lab.add_css_class("panel-title")
        box.append(lab)
        parent.append(box)
        return box

    def notify(self, text):
        self.toast.add_toast(Adw.Toast(title=text, timeout=3))

    def settings(self):
        return {
            "reduce_mib": [32, 64][self.reduce_row.get_selected()],
            "pbkdf": ["argon2id", "pbkdf2"][self.pbkdf_row.get_selected()],
            "hash": ["sha512", "sha256"][self.hash_row.get_selected()],
            "fsck": self.fsck_row.get_active(),
            "remount": self.remount_row.get_active(),
            "header_backup": os.path.expanduser(self.backup_row.get_text().strip()),
            "dry_run": self.dry_row.get_active(),
            "discard": self.discard_row.get_active(),
        }

    # ----------------------------------------------------------------- boot
    def boot(self):
        art = HANNYA.strip("\n").split("\n")
        tags = ["mask1"] * 4 + ["mask2"] * 8 + ["mask3"] * 20
        lines = [(l, tags[i]) for i, l in enumerate(art)]
        lines += [("", None), (BANNER, "bold"),
                  ("      in-place encryption · no network · nothing phones home", "dim"),
                  ("", None)]
        self.term.typeout(lines, delay=30, done=lambda: self.refresh(verbose=True))

    # ------------------------------------------------------------ partitions
    def refresh(self, verbose=False):
        try:
            self.devices = scan_devices()
        except Exception as e:  # noqa: BLE001
            self.term.write(f"lsblk failed: {e}", "red")
            return
        while (row := self.part_list.get_row_at_index(0)) is not None:
            self.part_list.remove(row)
        self.rows = []
        group = None
        if verbose:
            self.term.write("$ lsblk  (scanning for btrfs)", "cmd")
        if not self.devices:
            empty = Adw.ActionRow(title="No btrfs partitions found")
            self.part_list.append(empty)
            self.term.write("  no btrfs or LUKS partitions found", "yellow")
        for d in self.devices:
            row = Adw.ActionRow(title=f"{d['path']}   {human(d['size'])}")
            sub = [d.get("label") or "", d.get("model") or ""]
            if d.get("fsused") and d.get("fssize"):
                sub.append(f"{human(d['fsused'])} used of {human(d['fssize'])}")
            if d["mountpoints"]:
                mp = d["mountpoints"]
                sub.append("on " + ", ".join(mp[:3]) + (" …" if len(mp) > 3 else ""))
            row.set_subtitle("  ·  ".join(x for x in sub if x) or d["fstype"])
            row.set_tooltip_text(d["why"])
            radio = Gtk.CheckButton()
            if group:
                radio.set_group(group)
            else:
                group = radio
            radio.set_sensitive(d["pickable"])
            radio.connect("toggled", self.on_pick, d, row)
            row.add_prefix(radio)
            row.set_activatable_widget(radio)
            pill = Gtk.Label(label=d["status"])
            pill.add_css_class("pill-status")
            pill.add_css_class(d["status_cls"])
            pill.set_valign(Gtk.Align.CENTER)
            row.add_suffix(pill)
            self.part_list.append(row)
            self.rows.append((d, row, radio))
            if verbose:
                tag = {"Active": "green", "Ready": "cyan", "LUKS": "magenta"}.get(d["status"], "dim")
                self.term.write(f"  {d['path']:<18} {d['fstype']:<12}{human(d['size']):>11}   "
                                f"[{d['status']}] {', '.join(d['mountpoints'][:2])}", tag)
        pick = (next((r for r in self.rows if r[0]["ok"] and r[0]["fstype"] == "btrfs"), None)
                or next((r for r in self.rows if r[0]["pickable"]), None))
        if pick:
            pick[2].set_active(True)
        else:
            self.selected = None
            self._validate()
        if verbose and any(d["status"] == "System" for d in self.devices):
            self.term.write("  note: [System] holds the running OS. It is prepared now and "
                            "encrypted on the next boot.", "yellow")

    def on_pick(self, radio, d, row):
        if not radio.get_active():
            row.remove_css_class("part-selected")
            return
        row.add_css_class("part-selected")
        self.selected = d
        self.part_hint.set_label(d["why"])
        system = d.get("system") or d.get("cleanup")
        self.pw1.set_visible(not system)
        self.pw2.set_visible(not system and d["fstype"] != "crypto_LUKS")
        self.level.set_visible(not system)
        self.boot_note.set_visible(bool(system))
        self.fsck_row.set_visible(not system)
        self.remount_row.set_visible(not system)
        self.backup_row.set_visible(not system)
        self.discard_row.set_visible(bool(system))
        if d.get("cleanup"):
            self.term.write("")
            self.term.write(f"▸ {d['path']} is encrypted ✔", "green")
            self.term.write("  the one-time boot step is still installed; press "
                            "'Finish clean-up' to remove it", "yellow")
        elif d.get("scheduled"):
            sc = scheduled() or {}
            self.term.write("")
            self.term.write(f"▸ {d['path']}: encryption is scheduled for the next boot", "green")
            self.term.write(f"  estimated time at boot: {sc.get('HANNYA_ETA', '?')}", "dim")
        elif d["fstype"] == "btrfs":
            st = self.settings()
            size = int(d["size"])
            self.term.write("")
            self.term.write(f"▸ selected {d['path']}", "cyan")
            self.term.write(f"  partition {human(size)}  →  btrfs shrinks by "
                            f"{st['reduce_mib']} MiB, LUKS2 header takes that space", "dim")
            if d.get("fsused"):
                free = int(d["fssize"]) - int(d["fsused"])
                self.term.write(f"  free in filesystem: {human(free)}", "dim")
            if system:
                self.term.write("  this is your running system: it will be encrypted during the "
                                "next boot, before it starts", "yellow")
                for k, v in boot_summary():
                    self.term.write(f"  {k:<13} {v}", "dim")
        self._validate()

    # ----------------------------------------------------------- validation
    def _validate(self):
        p1, p2 = self.pw1.get_text(), self.pw2.get_text()
        frac, label = strength(p1)
        self.level.set_value(frac)
        d = self.selected
        resume = bool(d and d["fstype"] == "crypto_LUKS")
        dry = self.dry_row.get_active()
        system = bool(d and d.get("system"))
        sched = bool(d and d.get("scheduled"))
        ok = bool(d and d["ok"]) and not self.running
        cleanup = bool(d and d.get("cleanup"))
        if not self.running:
            if cleanup:
                self.go.set_label("Finish clean-up (remove boot step)")
            elif sched:
                self.go.set_label("Cancel scheduled encryption")
            elif system:
                self.go.set_label("Dry run (plan only)" if dry else "Encrypt at next boot")
            elif resume:
                self.go.set_label("Resume interrupted encryption")
            else:
                self.go.set_label("Dry run" if dry else "Encrypt partition")
        if cleanup:
            msg = "no passphrase needed"
        elif system or sched:
            msg = "passphrase is set on the boot screen"
        elif dry:
            msg = label or "dry run: passphrase not required"
        elif not p1:
            msg, ok = "enter a passphrase (8+ characters)", False
        elif len(p1) < 8:
            msg, ok = f"{label} · too short (8+ characters)", False
        elif not resume and p1 != p2:
            msg, ok = f"{label} · passphrases do not match", False
        else:
            msg = f"{label} · " + ("ready" if resume else "passphrases match")
        self.pw_hint.set_label(msg)
        self.go.set_sensitive(ok)

    # ------------------------------------------------------------- running
    def on_go(self):
        if not self.go.get_sensitive() or not self.selected:
            return
        d = self.selected
        if d.get("cleanup"):
            self.start(d, "finish")
            return
        if d.get("scheduled"):
            self.start(d, "cancel")
            return
        if d.get("system"):
            self.confirm_system(d)
            return
        resume = d["fstype"] == "crypto_LUKS"
        if self.dry_row.get_active():
            self.start(d, "resume" if resume else "encrypt")
            return
        name = os.path.basename(d["path"])
        dlg = Adw.AlertDialog(
            heading=("Resume encryption of " if resume else "Encrypt ") + d["path"] + "?",
            body=("Hannya will shrink this btrfs filesystem by "
                  f"{self.settings()['reduce_mib']} MiB and encrypt it in place with "
                  "LUKS2 / AES-256. This takes a while and must not be interrupted.\n\n"
                  "Back up anything important first. If you forget the passphrase, "
                  f"the data is gone for good.\n\nType {name} to confirm."))
        entry = Gtk.Entry(placeholder_text=name)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("go", "Resume" if resume else "Encrypt")
        dlg.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_response_enabled("go", False)
        dlg.set_default_response("cancel")
        entry.connect("changed", lambda e: dlg.set_response_enabled("go", e.get_text() == name))
        entry.connect("activate", lambda e: (e.get_text() == name) and (dlg.close(), self.start(
            d, "resume" if resume else "encrypt")))
        dlg.connect("response", lambda _d, r: r == "go" and self.start(
            d, "resume" if resume else "encrypt"))
        dlg.present(self)

    def confirm_system(self, d):
        if self.dry_row.get_active():
            self.start(d, "schedule")
            return
        name = os.path.basename(d["path"])
        dlg = Adw.AlertDialog(
            heading=f"Encrypt your running system ({d['path']}) at next boot?",
            body=("Now: btrfs is shrunk by "
                  f"{self.settings()['reduce_mib']} MiB and a one-time boot step is installed "
                  "(every changed file is backed up; you can cancel until you reboot).\n\n"
                  "Next boot: the Hannya screen asks for your new passphrase twice, then "
                  f"encrypts {human(d['size'])} before the system starts. Keep it plugged in. "
                  "If power is lost it resumes on the following boot.\n\n"
                  "Back up anything important first. If you forget the passphrase, the data "
                  f"is gone for good.\n\nType {name} to confirm."))
        entry = Gtk.Entry(placeholder_text=name)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("go", "Set it up")
        dlg.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_response_enabled("go", False)
        dlg.set_default_response("cancel")
        entry.connect("changed", lambda e: dlg.set_response_enabled("go", e.get_text() == name))
        dlg.connect("response", lambda _d, r: r == "go" and self.start(d, "schedule"))
        dlg.present(self)

    def ask_reboot(self):
        dlg = Adw.AlertDialog(
            heading="Reboot now to encrypt?",
            body=("On the next boot you'll see the Hannya mask. Press Enter, type your new "
                  "passphrase twice, and let it finish. Don't power off while it runs."))
        dlg.add_response("later", "Later")
        dlg.add_response("reboot", "Reboot now")
        dlg.set_response_appearance("reboot", Adw.ResponseAppearance.SUGGESTED)
        dlg.connect("response", lambda _d, r: r == "reboot" and subprocess.Popen(
            ["systemctl", "reboot"]))
        dlg.present(self)

    def start(self, d, action):
        if self.running:
            return
        req = {"action": action, "device": d["path"], "password": self.pw1.get_text(),
               "settings": self.settings()}
        if os.geteuid() == 0:
            argv = [sys.executable, "-I", HELPER]
        else:
            if not GLib.find_program_in_path("pkexec"):
                self.term.write("pkexec not found: run Hannya as root (sudo -E) instead.", "red")
                return
            argv = ["pkexec", sys.executable, "-I", HELPER]
            if req["settings"]["dry_run"] and action in ("encrypt", "resume"):
                # dry run of a data partition needs no privileges
                argv = [sys.executable, "-I", HELPER]
        self.used_pkexec = argv[0] == "pkexec"
        self.term.write("")
        self.term.write(f"━━ {action} {d['path']} ━━", "bold")
        if argv[0] == "pkexec":
            self.term.write("  asking for administrator rights (polkit)…", "dim")
        try:
            self.proc = Gio.Subprocess.new(
                argv, Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE
                | Gio.SubprocessFlags.STDERR_MERGE)
        except GLib.Error as e:
            self.term.write(f"could not start backend: {e.message}", "red")
            return
        self.set_running(True)
        stdin = self.proc.get_stdin_pipe()
        stdin.write_all(json.dumps(req).encode() + b"\n", None)
        stdin.close(None)
        req["password"] = None
        if not req["settings"]["dry_run"]:
            self.pw1.set_text("")
            self.pw2.set_text("")
        self.stream = Gio.DataInputStream.new(self.proc.get_stdout_pipe())
        self.stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self.on_line)
        self.proc.wait_async(None, self.on_exit)

    def on_line(self, stream, res):
        try:
            line, _ = stream.read_line_finish_utf8(res)
        except GLib.Error:
            line = None
        if line is None:
            return
        self.handle(line)
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self.on_line)

    def handle(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            if line.strip():
                self.term.write("  " + line, "dim")
            return
        t = ev.get("t")
        if t == "log":
            self.term.write(ev.get("s", ""), ev.get("c"))
        elif t == "cmd":
            self.term.write(ev.get("s", ""), "cmd")
        elif t == "progress":
            self.term.progress_line(ev.get("s", ""), ev.get("p"))
        elif t == "step":
            self.term.write("")
            self.term.write(f"[{ev['n']}/{ev['of']}] {ev['s']}", "white", "bold")
            self.term.title.set_label(f"hannya — step {ev['n']}/{ev['of']}: {ev['s']}")
        elif t == "done":
            ok = ev.get("ok")
            self.term.write("")
            self.term.write(("✔ " if ok else "✘ ") + ev.get("s", ""), "green" if ok else "red", "bold")
            if ok:
                self.term.progress.set_fraction(1.0)
            if ok and not self.settings()["dry_run"]:
                self.close_btn.set_visible(True)
            if ok and ev.get("reboot"):
                GLib.idle_add(lambda: (self.ask_reboot(), False)[1])

    def on_exit(self, proc, res):
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        status = proc.get_exit_status() if proc.get_if_exited() else -1
        if status in (126, 127) and self.used_pkexec:
            self.term.write("  authorization was cancelled or denied", "yellow")
        self.term.title.set_label("hannya — output")
        self.set_running(False)
        self.refresh(verbose=False)

    def set_running(self, on):
        self.running = on
        for w in (self.part_list, self.reduce_row, self.pbkdf_row, self.hash_row,
                  self.fsck_row, self.remount_row, self.backup_row, self.dry_row,
                  self.discard_row,
                  self.pw1, self.pw2):
            w.set_sensitive(not on)
        if on:
            self.term.progress.set_fraction(0)
            self.go.set_label("Working…")
        self._validate()

    def on_close(self, *_):
        if self.running:
            self.notify("Encryption is running: wait for it to finish before closing")
            return True
        return False


class HannyaApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        theme.add_search_path(os.path.join(HERE, "icons"))
        Gtk.Window.set_default_icon_name(APP_ID)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = HannyaWindow(self)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: win.close())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        win.present()


if __name__ == "__main__":
    # no portals, no accessibility bus chatter, no network: keep it local
    os.environ.setdefault("GTK_USE_PORTAL", "0")
    sys.exit(HannyaApp().run(sys.argv))
