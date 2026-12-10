# Hannya
Forget to install luks into your install again? Use Hannya to encrypt a live operating system with no usb and no loss of files. 
Encrypts an existing **btrfs** partition **in place** with **LUKS2, AES-256-XTS**,
without reformatting. It shrinks the filesystem by only what the LUKS2 header needs
(32 MiB by default), then runs `cryptsetup reencrypt --encrypt`.

Everything runs locally. There is no network code, telemetry or update check.
![Hannya encrypting a partition](Screenshot_20261210_170238.png)

## Files

| file | what it does |
|---|---|
| `hannya` | launcher, checks dependencies |
| `hannya.py` | GTK4 / libadwaita GUI (runs as you) |
| `hannya_helper.py` | root backend, started through `pkexec` when you press Encrypt |
| `hannya_system.py` | sets up encryption of the running system at next boot |
| `boot/` | the one-time initramfs hook and clean-up service |
| `install.sh` | adds Hannya + its mask icon to your app menu |
| `test-on-loopback.sh` | end-to-end test on a throwaway image file |

## Dependencies (Arch package names)

`python-gobject gtk4 libadwaita btrfs-progs cryptsetup util-linux polkit`

## Run

```bash
./hannya
```

## What happens when you press Encrypt

1. **Preflight**: checks that it is btrfs, single-device, and not the running system.
2. **Shrink**: resizes btrfs to `partition size − 32 MiB` (online if it's mounted; otherwise it mounts it briefly).
3. **Unmount**, then (optional) `btrfs check --readonly`.
4. **Encrypt**: `cryptsetup reencrypt --encrypt --type luks2 --cipher aes-xts-plain64 --key-size 512 --reduce-device-size 32M`.
5. **Verify** the passphrase. Optionally back up the LUKS header.
6. **Unlock and remount**, including btrfs subvolume mounts. It then prints the `crypttab`/`fstab` lines to add. It never edits those files itself.

The passphrase goes to the backend through a pipe, never on a command line.

## Encrypting the system you are running on

The partition your OS runs from can't be unmounted while you use it. So Hannya splits the job:

**Now, while you're running:**
1. Shrinks btrfs online by 32 MiB.
2. Installs a one-time mkinitcpio hook (`hannya`) plus the stock `encrypt` hook.
3. Points the kernel command line at `/dev/mapper/root` and adds `cryptdevice=PARTUUID=…:root`. It handles a UKI (`/etc/kernel/cmdline`), systemd-boot entries, or GRUB.
4. Rebuilds the boot image and checks that the hook, `cryptsetup` and `dm-crypt` are inside.

Every edited file is backed up to `/etc/hannya/backup`. **Cancel scheduled encryption** in the app restores all of it.

**On the next boot, before `/` is mounted:**
1. The Hannya mask appears.
2. Press Enter, then type your new passphrase twice.
3. The partition is encrypted in place, with progress shown.
4. It unlocks and boots normally.

The boot screen has a menu:
- **Enter** starts the encryption.
- **s** skips this time and asks again next boot.
- **c** cancels for good. The system boots normally and Hannya restores every changed file automatically.

While it encrypts, the screen shows a progress bar with speed and time left. When it finishes, it shows **ENCRYPTION COMPLETE** and then continues booting. It is safe to power off during encryption: the next boot offers to resume or power off.

Once the drive is fully encrypted, the hook does nothing on later boots.

**Afterwards:** `hannya-finish.service` removes the one-time hook on the first boot after encryption, and from then on you just get the normal passphrase prompt. If that ever didn't happen, select the partition in the app (marked **Clean-up needed**) and press **Finish clean-up**.

The passphrase is typed on the boot screen, not in the app, because saving it on the unencrypted boot partition would defeat the encryption.

Supported setup:
- mkinitcpio with busybox/udev hooks. The systemd/`sd-encrypt` style is not supported yet.
- A separate unencrypted `/boot` or EFI partition.
- Single-device btrfs.

## Limits

- Multi-device btrfs is not supported.
- For a data partition, an interrupted run can be resumed: select the partition (now marked **LUKS**) and press *Resume*, or run `cryptsetup reencrypt --resume-only /dev/XXX`.
- Back up first. Losing the passphrase means losing the data.

## Testing safely

```bash
sudo ./test-on-loopback.sh
```

This builds a 512 MiB btrfs image and writes 50 MiB of random data to it. It encrypts the image with the backend, then checks that the data's SHA-256 is unchanged.
