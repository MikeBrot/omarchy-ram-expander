"""Privileged backend engine (ram-expander-ctl) for SSD swap, USB swap, zRAM, VM tuning, and boot persistence."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .system_info import detect_fstype, read_active_swaps

CONFIG_DIR = Path("/etc/omarchy-ram-expander")
CONFIG_PATH = CONFIG_DIR / "config.json"
SYSCTL_PATH = Path("/etc/sysctl.d/99-omarchy-ram-expander.conf")
SERVICE_NAME = "omarchy-ram-expander.service"
MIN_FREE_HEADROOM_BYTES = 512 * 1024 * 1024  # Leave at least 512 MiB free on target drive
DEFAULT_SWAP_FILENAME = "omarchy-ram-expander.swap"

TUNING_PRESETS: dict[str, dict[str, int | str]] = {
    "balanced": {
        "label": "Ausgewogen (Omarchy Standard)",
        "swappiness": 60,
        "vfs_cache_pressure": 100,
        "page_cluster": 3,
    },
    "zram_turbo": {
        "label": "zRAM Turbo (empfohlen mit zRAM)",
        "swappiness": 150,
        "vfs_cache_pressure": 75,
        "page_cluster": 0,
    },
    "surface_low_ram": {
        "label": "Low-RAM (z. B. 4 GB Surface Pro 4)",
        "swappiness": 120,
        "vfs_cache_pressure": 50,
        "page_cluster": 0,
    },
    "ssd_conservative": {
        "label": "SSD-schonend (spät auslagern)",
        "swappiness": 20,
        "vfs_cache_pressure": 60,
        "page_cluster": 1,
    },
}


@dataclass
class CommandResult:
    """Result of an executed system command."""

    cmd: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class ActionResult:
    """Structured result returned by backend operations."""

    ok: bool
    message: str
    details: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


CommandRunner = Callable[[list[str]], CommandResult]


def default_command_runner(cmd: list[str]) -> CommandResult:
    """Execute a command without shell interpolation."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return CommandResult(cmd=cmd, returncode=proc.returncode, stdout=proc.stdout.strip(), stderr=proc.stderr.strip())
    except FileNotFoundError:
        return CommandResult(cmd=cmd, returncode=127, stdout="", stderr=f"Befehl nicht gefunden: {cmd[0]}")
    except OSError as exc:
        return CommandResult(cmd=cmd, returncode=1, stdout="", stderr=str(exc))


class RamExpanderBackend:
    """Executes RAM expansion operations with Btrfs safety, USB guards, zRAM, and boot persistence."""

    def __init__(
        self,
        runner: CommandRunner = default_command_runner,
        config_path: Path = CONFIG_PATH,
        sysctl_path: Path = SYSCTL_PATH,
        fstype_detector: Callable[[str | Path], str] = detect_fstype,
        disk_usage_fn=shutil.disk_usage,
        which_fn=shutil.which,
    ) -> None:
        self.runner = runner
        self.config_path = config_path
        self.sysctl_path = sysctl_path
        self.fstype_detector = fstype_detector
        self.disk_usage_fn = disk_usage_fn
        self.which_fn = which_fn

    def _run(self, cmd: list[str], details: list[str]) -> CommandResult:
        res = self.runner(cmd)
        details.append(f"$ {' '.join(cmd)} -> RC={res.returncode}")
        if res.stdout:
            details.append(res.stdout)
        if res.stderr:
            details.append(res.stderr)
        return res

    def load_config(self) -> dict:
        if not self.config_path.exists():
            return {"ssd_swaps": [], "zram": None, "tuning": None}
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"ssd_swaps": [], "zram": None, "tuning": None}

    def save_config(self, config: dict) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------
    # SSD / USB Swapfile Management
    # ------------------------------------------------------------------
    def _validate_target_space(self, target_dir: Path, size_mb: int) -> tuple[bool, str]:
        if size_mb < 128 or size_mb > 131072:
            return False, "Größe muss zwischen 128 MiB und 128 GiB liegen."
        check_path = target_dir if target_dir.exists() else target_dir.parent
        while not check_path.exists() and check_path != check_path.parent:
            check_path = check_path.parent
        try:
            usage = self.disk_usage_fn(check_path)
        except OSError as exc:
            return False, f"Konnte freien Speicherplatz auf {check_path} nicht prüfen: {exc}"

        needed = size_mb * 1024 * 1024
        if usage.free < needed + MIN_FREE_HEADROOM_BYTES:
            avail_mb = max(0, (usage.free - MIN_FREE_HEADROOM_BYTES) // (1024 * 1024))
            return (
                False,
                f"Nicht genug freier Speicher auf {check_path}. Maximal sicher verfügbar: {avail_mb} MiB (512 MiB Reserve).",
            )
        return True, ""

    def _create_swapfile_on_fs(self, swapfile: Path, size_mb: int, fstype: str, details: list[str]) -> tuple[bool, str]:
        parent = swapfile.parent
        if fstype == "btrfs":
            # On Btrfs (Omarchy default), use a dedicated subvolume if parent is /swap and doesn't exist yet,
            # so Snapper snapshots do not fail or pin the swapfile.
            if not parent.exists():
                if self.which_fn("btrfs"):
                    sub_res = self._run(["btrfs", "subvolume", "create", str(parent)], details)
                    if sub_res.returncode != 0:
                        parent.mkdir(parents=True, exist_ok=True)
                else:
                    parent.mkdir(parents=True, exist_ok=True)

            # Preferred on modern Arch/Omarchy btrfs-progs >= 6.1: btrfs filesystem mkswapfile
            if self.which_fn("btrfs"):
                res = self._run(
                    ["btrfs", "filesystem", "mkswapfile", "--size", f"{size_mb}m", "--uuid", "clear", str(swapfile)],
                    details,
                )
                if res.returncode == 0:
                    return True, "Btrfs-sicheres Swapfile (NOCOW) via btrfs filesystem mkswapfile erstellt."

            # Fallback Btrfs manual NOCOW sequence
            r1 = self._run(["truncate", "-s", "0", str(swapfile)], details)
            if r1.returncode != 0:
                return False, f"truncate fehlgeschlagen: {r1.stderr}"
            r2 = self._run(["chattr", "+C", str(swapfile)], details)
            if r2.returncode != 0:
                return False, f"chattr +C (NOCOW) auf Btrfs fehlgeschlagen: {r2.stderr}"
            r3 = self._run(["fallocate", "-l", f"{size_mb}M", str(swapfile)], details)
            if r3.returncode != 0:
                r3 = self._run(
                    ["dd", "if=/dev/zero", f"of={swapfile}", "bs=1M", f"count={size_mb}", "status=none"],
                    details,
                )
                if r3.returncode != 0:
                    return False, f"Allokation fehlgeschlagen: {r3.stderr}"
            self._run(["chmod", "600", str(swapfile)], details)
            r4 = self._run(["mkswap", str(swapfile)], details)
            if r4.returncode != 0:
                return False, f"mkswap fehlgeschlagen: {r4.stderr}"
            return True, "Btrfs-Swapfile (NOCOW-Fallback) erstellt."

        # Standard filesystems (ext4, xfs, f2fs, vfat, exfat, ntfs3, ...)
        parent.mkdir(parents=True, exist_ok=True)
        # Note: fallocate can produce holes on some filesystems (vfat/exfat/xfs), dd is universally safe there.
        use_dd = fstype in ("vfat", "exfat", "fat32", "ntfs", "ntfs3", "xfs")
        if not use_dd:
            alloc = self._run(["fallocate", "-l", f"{size_mb}M", str(swapfile)], details)
            if alloc.returncode != 0:
                use_dd = True

        if use_dd:
            dd_res = self._run(
                ["dd", "if=/dev/zero", f"of={swapfile}", "bs=1M", f"count={size_mb}", "status=none"],
                details,
            )
            if dd_res.returncode != 0:
                return False, f"Konnte Swapfile nicht schreiben (dd): {dd_res.stderr}"

        self._run(["chmod", "600", str(swapfile)], details)
        mk = self._run(["mkswap", str(swapfile)], details)
        if mk.returncode != 0:
            return False, f"mkswap fehlgeschlagen: {mk.stderr}"
        return True, f"Swapfile auf {fstype} erstellt."

    def create_swap(
        self,
        target_dir: str,
        size_mb: int,
        priority: int = 50,
        kind: str = "ssd",
        filename: str = DEFAULT_SWAP_FILENAME,
        persist: bool = True,
    ) -> ActionResult:
        """Create and activate a swapfile on an SSD or USB mountpoint."""
        details: list[str] = []
        base = Path(target_dir)
        swapfile = base / filename if base.is_dir() or not str(base).endswith(".swap") else base

        ok_space, space_err = self._validate_target_space(swapfile.parent, size_mb)
        if not ok_space:
            return ActionResult(ok=False, message=space_err, details=details)

        # If swapfile already exists, safely deactivate and remove first
        if swapfile.exists():
            self._run(["swapoff", str(swapfile)], details)
            try:
                swapfile.unlink()
                details.append(f"Vorhandenes Swapfile entfernt: {swapfile}")
            except OSError as exc:
                return ActionResult(ok=False, message=f"Konnte bestehendes Swapfile nicht ersetzen: {exc}", details=details)

        probe_path = swapfile.parent if swapfile.parent.exists() else swapfile.parent.parent
        while not probe_path.exists() and probe_path != probe_path.parent:
            probe_path = probe_path.parent
        fstype = self.fstype_detector(probe_path)
        details.append(f"Erkanntes Dateisystem für {probe_path}: {fstype}")

        created, msg = self._create_swapfile_on_fs(swapfile, size_mb, fstype, details)
        if not created:
            return ActionResult(ok=False, message=msg, details=details)

        on_res = self._run(["swapon", "-p", str(priority), str(swapfile)], details)
        if on_res.returncode != 0:
            return ActionResult(
                ok=False,
                message=f"swapon fehlgeschlagen ({fstype}): {on_res.stderr or 'Unbekannter Fehler'}",
                details=details,
            )

        # Persist SSD swaps in config for boot service; USB swaps are intentionally NOT auto-booted
        if persist and kind == "ssd":
            cfg = self.load_config()
            ssd_list = [item for item in cfg.get("ssd_swaps", []) if item.get("path") != str(swapfile)]
            ssd_list.append({"path": str(swapfile), "size_mb": size_mb, "priority": priority})
            cfg["ssd_swaps"] = ssd_list
            try:
                self.save_config(cfg)
            except OSError as exc:
                details.append(f"Warnung: Boot-Konfiguration konnte nicht gespeichert werden: {exc}")

        return ActionResult(
            ok=True,
            message=f"{kind.upper()}-RAM-Erweiterung aktiv: {swapfile} ({size_mb} MiB, Priorität {priority}, FS: {fstype}).",
            details=details,
            data={"path": str(swapfile), "size_mb": size_mb, "priority": priority, "fstype": fstype, "kind": kind},
        )

    def remove_swap(self, swap_path: str, delete_file: bool = True) -> ActionResult:
        """Deactivate a swapfile/partition and optionally delete the swapfile."""
        details: list[str] = []
        target = Path(swap_path)

        off_res = self._run(["swapoff", str(target)], details)
        if off_res.returncode != 0 and target.exists():
            # It might already be inactive, check stderr
            if "not active" not in off_res.stderr.lower() and "invalid argument" not in off_res.stderr.lower():
                return ActionResult(
                    ok=False,
                    message=f"swapoff fehlgeschlagen (möglicherweise nicht genug freier RAM zum Zurücklagern): {off_res.stderr}",
                    details=details,
                )

        if delete_file and not str(target).startswith("/dev/") and target.exists():
            try:
                target.unlink()
                details.append(f"Swapfile gelöscht: {target}")
            except OSError as exc:
                return ActionResult(ok=False, message=f"Swap deaktiviert, aber Datei konnte nicht gelöscht werden: {exc}", details=details)

        # Remove from boot config if present
        cfg = self.load_config()
        old_swaps = cfg.get("ssd_swaps", [])
        new_swaps = [item for item in old_swaps if item.get("path") != str(target)]
        if len(new_swaps) != len(old_swaps):
            cfg["ssd_swaps"] = new_swaps
            try:
                self.save_config(cfg)
            except OSError:
                pass

        return ActionResult(ok=True, message=f"Swap sicher deaktiviert: {target}", details=details)

    def safe_eject_usb(self, mountpoint: str, delete_file: bool = True, unmount: bool = True) -> ActionResult:
        """Safely swapoff all active swapfiles on a USB mountpoint, sync, delete, and optionally unmount."""
        details: list[str] = []
        mp = str(Path(mountpoint).resolve()) if Path(mountpoint).exists() else mountpoint

        active_swaps = read_active_swaps()
        usb_swaps = [
            s.path
            for s in active_swaps
            if s.path == mp or s.path.startswith(mp.rstrip("/") + "/")
        ]

        default_candidate = Path(mp) / DEFAULT_SWAP_FILENAME
        if default_candidate.exists() and str(default_candidate) not in usb_swaps:
            usb_swaps.append(str(default_candidate))

        for sp in usb_swaps:
            rem = self.remove_swap(sp, delete_file=delete_file)
            details.extend(rem.details)
            if not rem.ok:
                return ActionResult(
                    ok=False,
                    message=f"USB-Auswerfen abgebrochen: {rem.message}",
                    details=details,
                )

        self._run(["sync"], details)

        if unmount:
            umount_res = self._run(["umount", mp], details)
            if umount_res.returncode != 0:
                return ActionResult(
                    ok=False,
                    message=f"USB-Swap deaktiviert, aber Aushängen von {mp} fehlgeschlagen (noch geöffnet?): {umount_res.stderr}",
                    details=details,
                )
            return ActionResult(
                ok=True,
                message=f"USB-Speicher {mp} wurde sicher deaktiviert & ausgehängt. Du kannst den Stick jetzt abziehen.",
                details=details,
            )

        return ActionResult(
            ok=True,
            message=f"USB-Swap auf {mp} wurde sicher deaktiviert und synchronisiert.",
            details=details,
        )

    # ------------------------------------------------------------------
    # zRAM Management
    # ------------------------------------------------------------------
    def enable_zram(
        self,
        size_mb: int,
        algorithm: str = "zstd",
        priority: int = 100,
        device: str = "/dev/zram0",
        persist: bool = True,
    ) -> ActionResult:
        """Create or reconfigure a compressed zRAM swap device."""
        details: list[str] = []
        if size_mb < 128 or size_mb > 65536:
            return ActionResult(ok=False, message="zRAM-Größe muss zwischen 128 MiB und 64 GiB liegen.", details=details)
        if algorithm not in ("zstd", "lz4", "lzo-rle", "lzo"):
            return ActionResult(ok=False, message=f"Nicht unterstützter Algorithmus: {algorithm}", details=details)

        mod = self._run(["modprobe", "zram"], details)
        if mod.returncode != 0:
            return ActionResult(ok=False, message=f"Kernel-Modul 'zram' konnte nicht geladen werden: {mod.stderr}", details=details)

        # Reset existing zram device cleanly if already active
        self._run(["swapoff", device], details)
        self._run(["zramctl", "--reset", device], details)

        setup = self._run(["zramctl", device, "--algorithm", algorithm, "--size", f"{size_mb}M"], details)
        if setup.returncode != 0:
            # Fallback: let zramctl pick a free device
            setup = self._run(["zramctl", "--find", "--algorithm", algorithm, "--size", f"{size_mb}M"], details)
            if setup.returncode != 0:
                return ActionResult(ok=False, message=f"zramctl fehlgeschlagen: {setup.stderr}", details=details)
            if setup.stdout.strip().startswith("/dev/zram"):
                device = setup.stdout.strip().splitlines()[-1].strip()

        mk = self._run(["mkswap", "--label", "omarchy-zram", device], details)
        if mk.returncode != 0:
            return ActionResult(ok=False, message=f"mkswap auf {device} fehlgeschlagen: {mk.stderr}", details=details)

        on = self._run(["swapon", "-p", str(priority), device], details)
        if on.returncode != 0:
            return ActionResult(ok=False, message=f"swapon auf {device} fehlgeschlagen: {on.stderr}", details=details)

        if persist:
            cfg = self.load_config()
            cfg["zram"] = {
                "enabled": True,
                "device": device,
                "size_mb": size_mb,
                "algorithm": algorithm,
                "priority": priority,
            }
            try:
                self.save_config(cfg)
            except OSError as exc:
                details.append(f"Warnung: Boot-Konfiguration konnte nicht gespeichert werden: {exc}")

        return ActionResult(
            ok=True,
            message=f"zRAM aktiv auf {device}: {size_mb} MiB ({algorithm}, Priorität {priority}).",
            details=details,
            data={"device": device, "size_mb": size_mb, "algorithm": algorithm, "priority": priority},
        )

    def disable_zram(self, device: str = "/dev/zram0", persist: bool = True) -> ActionResult:
        """Disable and reset a zRAM swap device."""
        details: list[str] = []
        off = self._run(["swapoff", device], details)
        if off.returncode != 0 and "not active" not in off.stderr.lower() and "no such" not in off.stderr.lower():
            return ActionResult(ok=False, message=f"zRAM swapoff fehlgeschlagen: {off.stderr}", details=details)

        self._run(["zramctl", "--reset", device], details)

        if persist:
            cfg = self.load_config()
            cfg["zram"] = {"enabled": False, "device": device}
            try:
                self.save_config(cfg)
            except OSError:
                pass

        return ActionResult(ok=True, message=f"zRAM ({device}) deaktiviert und zurückgesetzt.", details=details)

    # ------------------------------------------------------------------
    # Kernel VM Tuning & Boot Persistence
    # ------------------------------------------------------------------
    def apply_tuning(
        self,
        swappiness: int,
        vfs_cache_pressure: int,
        page_cluster: int = 0,
        persist: bool = True,
    ) -> ActionResult:
        """Apply Linux VM sysctl parameters live and optionally persist to /etc/sysctl.d/."""
        details: list[str] = []
        if not (0 <= swappiness <= 200):
            return ActionResult(ok=False, message="vm.swappiness muss zwischen 0 und 200 liegen.")
        if not (10 <= vfs_cache_pressure <= 500):
            return ActionResult(ok=False, message="vm.vfs_cache_pressure muss zwischen 10 und 500 liegen.")
        if not (0 <= page_cluster <= 4):
            return ActionResult(ok=False, message="vm.page-cluster muss zwischen 0 und 4 liegen.")

        params = [
            ("vm.swappiness", swappiness),
            ("vm.vfs_cache_pressure", vfs_cache_pressure),
            ("vm.page-cluster", page_cluster),
        ]
        for key, value in params:
            res = self._run(["sysctl", "-w", f"{key}={value}"], details)
            if res.returncode != 0:
                return ActionResult(ok=False, message=f"sysctl {key}={value} fehlgeschlagen: {res.stderr}", details=details)

        if persist:
            try:
                self.sysctl_path.parent.mkdir(parents=True, exist_ok=True)
                content = (
                    "# Managed by Omarchy RAM Expander\n"
                    f"vm.swappiness = {swappiness}\n"
                    f"vm.vfs_cache_pressure = {vfs_cache_pressure}\n"
                    f"vm.page-cluster = {page_cluster}\n"
                )
                self.sysctl_path.write_text(content, encoding="utf-8")
                details.append(f"Persistiert in {self.sysctl_path}")
            except OSError as exc:
                details.append(f"Warnung: {self.sysctl_path} nicht schreibbar: {exc}")

            cfg = self.load_config()
            cfg["tuning"] = {
                "swappiness": swappiness,
                "vfs_cache_pressure": vfs_cache_pressure,
                "page_cluster": page_cluster,
            }
            try:
                self.save_config(cfg)
            except OSError:
                pass

        return ActionResult(
            ok=True,
            message=f"VM-Tuning aktiv (swappiness={swappiness}, vfs_cache_pressure={vfs_cache_pressure}, page-cluster={page_cluster}).",
            details=details,
        )

    def set_boot_autostart(self, enabled: bool) -> ActionResult:
        """Enable or disable the systemd boot persistence service."""
        details: list[str] = []
        action = "enable" if enabled else "disable"
        res = self._run(["systemctl", action, SERVICE_NAME], details)
        if res.returncode != 0:
            return ActionResult(
                ok=False,
                message=f"systemctl {action} {SERVICE_NAME} fehlgeschlagen: {res.stderr}",
                details=details,
            )
        state_txt = "aktiviert" if enabled else "deaktiviert"
        return ActionResult(
            ok=True,
            message=f"Auto-Start beim Booten ({SERVICE_NAME}) wurde {state_txt}.",
            details=details,
        )

    def apply_boot_config(self) -> ActionResult:
        """Re-apply saved SSD swapfiles, zRAM, and VM tuning on system startup."""
        details: list[str] = []
        cfg = self.load_config()
        errors: list[str] = []

        tuning = cfg.get("tuning")
        if isinstance(tuning, dict):
            res = self.apply_tuning(
                swappiness=int(tuning.get("swappiness", 60)),
                vfs_cache_pressure=int(tuning.get("vfs_cache_pressure", 100)),
                page_cluster=int(tuning.get("page_cluster", 0)),
                persist=False,
            )
            details.extend(res.details)
            if not res.ok:
                errors.append(res.message)

        zram = cfg.get("zram")
        if isinstance(zram, dict) and zram.get("enabled"):
            res = self.enable_zram(
                size_mb=int(zram.get("size_mb", 2048)),
                algorithm=str(zram.get("algorithm", "zstd")),
                priority=int(zram.get("priority", 100)),
                device=str(zram.get("device", "/dev/zram0")),
                persist=False,
            )
            details.extend(res.details)
            if not res.ok:
                errors.append(res.message)

        for item in cfg.get("ssd_swaps") or []:
            sp = Path(item.get("path", ""))
            prio = int(item.get("priority", 50))
            if sp.exists():
                on = self._run(["swapon", "-p", str(prio), str(sp)], details)
                if on.returncode != 0 and "busy" not in on.stderr.lower():
                    errors.append(f"swapon {sp}: {on.stderr}")
            else:
                details.append(f"Übersprungen (Datei nicht vorhanden): {sp}")

        if errors:
            return ActionResult(ok=False, message="Boot-Profil mit Warnungen angewendet: " + "; ".join(errors), details=details)
        return ActionResult(ok=True, message="Boot-Profil erfolgreich wiederhergestellt.", details=details)

    # ------------------------------------------------------------------
    # Taskmanager: Process Control & Cache Cleanup
    # ------------------------------------------------------------------
    def signal_process(self, pid: int, sig_name: str = "TERM") -> ActionResult:
        """Send TERM, KILL, STOP, or CONT to a process by PID."""
        details: list[str] = []
        allowed = {"TERM", "KILL", "STOP", "CONT"}
        sig_upper = sig_name.upper().removeprefix("SIG")
        if pid <= 1:
            return ActionResult(ok=False, message="System-Init (PID <= 1) darf nicht beendet werden.")
        if sig_upper not in allowed:
            return ActionResult(ok=False, message=f"Nicht unterstütztes Signal: {sig_name}")

        res = self._run(["kill", f"-{sig_upper}", str(pid)], details)
        if res.returncode != 0:
            return ActionResult(
                ok=False,
                message=f"Signal SIG{sig_upper} an PID {pid} fehlgeschlagen: {res.stderr or 'Keine Berechtigung / Prozess beendet'}",
                details=details,
            )
        return ActionResult(ok=True, message=f"Signal SIG{sig_upper} an PID {pid} gesendet.", details=details)

    def renice_process(self, pid: int, nice_value: int) -> ActionResult:
        """Change process CPU scheduling priority (-20 to +19)."""
        details: list[str] = []
        if pid <= 1:
            return ActionResult(ok=False, message="Priorität von PID <= 1 darf nicht geändert werden.")
        if not (-20 <= nice_value <= 19):
            return ActionResult(ok=False, message="Nice-Wert muss zwischen -20 (hoch) und +19 (niedrig) liegen.")

        res = self._run(["renice", "-n", str(nice_value), "-p", str(pid)], details)
        if res.returncode != 0:
            return ActionResult(
                ok=False,
                message=f"Priorität für PID {pid} konnte nicht auf {nice_value} gesetzt werden: {res.stderr}",
                details=details,
            )
        return ActionResult(ok=True, message=f"Priorität von PID {pid} auf Nice {nice_value} gesetzt.", details=details)

    def drop_caches(self, drop_caches_path: Path = Path("/proc/sys/vm/drop_caches")) -> ActionResult:
        """Flush filesystem buffers and drop Linux page/dentry/inode caches to free RAM."""
        details: list[str] = []
        self._run(["sync"], details)
        try:
            drop_caches_path.write_text("3\n", encoding="utf-8")
            details.append(f"3 -> {drop_caches_path}")
        except OSError as exc:
            return ActionResult(ok=False, message=f"Caches konnten nicht geleert werden: {exc}", details=details)
        return ActionResult(ok=True, message="Linux Page-/Dentry-/Inode-Caches erfolgreich geleert.", details=details)

    def reclaim_process(self, pid: int, proc_root: Path = Path("/proc"), cgroup_root: Path = Path("/sys/fs/cgroup")) -> ActionResult:
        """Trigger cgroup v2 memory.reclaim for a frozen process so resident pages move to swap/zRAM."""
        details: list[str] = []
        if pid <= 1:
            return ActionResult(ok=False, message="PID <= 1 ungültig.")
        cgroup_file = proc_root / str(pid) / "cgroup"
        try:
            text = cgroup_file.read_text(encoding="utf-8", errors="ignore")
            rel = ""
            for line in text.splitlines():
                if line.startswith("0::"):
                    rel = line[3:].lstrip("/")
                    break
            if not rel:
                return ActionResult(ok=False, message=f"Kein cgroup-v2-Pfad für PID {pid} gefunden.")
            reclaim_file = cgroup_root / rel / "memory.reclaim"
            reclaim_file.write_text("max\n", encoding="utf-8")
            details.append(f"max -> {reclaim_file}")
            return ActionResult(ok=True, message=f"RAM-Seiten von PID {pid} erfolgreich ausgelagert.", details=details)
        except OSError as exc:
            return ActionResult(ok=False, message=f"memory.reclaim für PID {pid} fehlgeschlagen: {exc}", details=details)

    # ------------------------------------------------------------------
    # Open-Source Integrations: earlyoom, systemd-oomd, CRIU
    # ------------------------------------------------------------------
    def configure_earlyoom(
        self,
        enabled: bool,
        mem_percent: int = 10,
        swap_percent: int = 15,
        default_file: Path = Path("/etc/default/earlyoom"),
    ) -> ActionResult:
        """Configure and enable/disable earlyoom freeze-protection daemon."""
        details: list[str] = []
        if not (2 <= mem_percent <= 50 and 2 <= swap_percent <= 80):
            return ActionResult(ok=False, message="Schwellenwerte müssen im gültigen Bereich liegen (RAM 2–50%, Swap 2–80%).")

        if enabled:
            if not self.which_fn("earlyoom"):
                return ActionResult(
                    ok=False,
                    message="earlyoom ist nicht installiert. Auf Omarchy/Arch installieren: sudo pacman -S --needed earlyoom",
                )
            try:
                default_file.parent.mkdir(parents=True, exist_ok=True)
                args_str = f'-m {mem_percent} -s {swap_percent} -r 60 --avoid "(^|/)(Hyprland|systemd|Xwayland|pipewire)$"'
                default_file.write_text(f'# Managed by Omarchy RAM Expander\nEARLYOOM_ARGS="{args_str}"\n', encoding="utf-8")
                details.append(f"Konfiguration geschrieben: {default_file}")
            except OSError as exc:
                return ActionResult(ok=False, message=f"Konnte {default_file} nicht schreiben: {exc}", details=details)
            res = self._run(["systemctl", "enable", "--now", "earlyoom.service"], details)
            if res.returncode != 0:
                return ActionResult(ok=False, message=f"earlyoom konnte nicht gestartet werden: {res.stderr}", details=details)
            return ActionResult(ok=True, message=f"earlyoom Freeze-Schutz aktiv (RAM < {mem_percent}%, Swap < {swap_percent}%).", details=details)

        res = self._run(["systemctl", "disable", "--now", "earlyoom.service"], details)
        if res.returncode != 0 and "not loaded" not in res.stderr.lower():
            return ActionResult(ok=False, message=f"earlyoom konnte nicht deaktiviert werden: {res.stderr}", details=details)
        return ActionResult(ok=True, message="earlyoom Freeze-Schutz deaktiviert.", details=details)

    def set_systemd_oomd(self, enabled: bool) -> ActionResult:
        """Enable or disable built-in systemd-oomd PSI memory-pressure protection."""
        details: list[str] = []
        action = "enable" if enabled else "disable"
        res = self._run(["systemctl", action, "--now", "systemd-oomd.service"], details)
        if res.returncode != 0:
            return ActionResult(ok=False, message=f"systemd-oomd {action} fehlgeschlagen: {res.stderr}", details=details)
        state = "aktiviert" if enabled else "deaktiviert"
        return ActionResult(ok=True, message=f"systemd-oomd (PSI-Speicherschutz) wurde {state}.", details=details)

    def criu_dump_process(self, pid: int, dump_dir: str) -> ActionResult:
        """Checkpoint a process to disk via CRIU (Checkpoint/Restore In Userspace)."""
        details: list[str] = []
        if pid <= 1:
            return ActionResult(ok=False, message="PID <= 1 darf nicht gedumpt werden.")
        if not self.which_fn("criu"):
            return ActionResult(ok=False, message="CRIU ist nicht installiert (Arch/Omarchy: sudo pacman -S --needed criu).")
        out = Path(dump_dir)
        out.mkdir(parents=True, exist_ok=True)
        res = self._run(["criu", "dump", "-t", str(pid), "-D", str(out), "--shell-job", "--leave-stopped"], details)
        if res.returncode != 0:
            return ActionResult(ok=False, message=f"CRIU-Dump für PID {pid} fehlgeschlagen (GUI/Wayland-Apps nutzen besser Hybrid-Modus): {res.stderr}", details=details)
        return ActionResult(ok=True, message=f"CRIU-Checkpoint für PID {pid} gespeichert in {out}.", details=details)

    def criu_restore_process(self, dump_dir: str) -> ActionResult:
        """Restore a previously CRIU-checkpointed process from disk."""
        details: list[str] = []
        if not self.which_fn("criu"):
            return ActionResult(ok=False, message="CRIU ist nicht installiert.")
        res = self._run(["criu", "restore", "-D", dump_dir, "--shell-job", "-d"], details)
        if res.returncode != 0:
            return ActionResult(ok=False, message=f"CRIU-Restore fehlgeschlagen: {res.stderr}", details=details)
        return ActionResult(ok=True, message=f"CRIU-Container aus {dump_dir} wiederhergestellt.", details=details)


def send_signal_smart(pid: int, sig_name: str = "TERM") -> ActionResult:
    """Try sending a signal directly as current user; fall back to pkexec/ram-expander-ctl on PermissionError."""
    sig_upper = sig_name.upper().removeprefix("SIG")
    sig_map = {
        "TERM": signal.SIGTERM,
        "KILL": signal.SIGKILL,
        "STOP": signal.SIGSTOP,
        "CONT": signal.SIGCONT,
    }
    if pid <= 1:
        return ActionResult(ok=False, message="System-Init (PID <= 1) darf nicht beeinflusst werden.")
    if sig_upper not in sig_map:
        return ActionResult(ok=False, message=f"Unbekanntes Signal: {sig_name}")

    try:
        os.kill(pid, sig_map[sig_upper])
        return ActionResult(ok=True, message=f"Signal SIG{sig_upper} direkt an PID {pid} gesendet.")
    except ProcessLookupError:
        return ActionResult(ok=False, message=f"Prozess PID {pid} existiert nicht mehr.")
    except PermissionError:
        return run_privileged_ctl(["signal-proc", "--pid", str(pid), "--signal", sig_upper])


def renice_smart(pid: int, nice_value: int) -> ActionResult:
    """Try changing nice priority directly; fall back to pkexec/ram-expander-ctl if privileges are required."""
    if pid <= 1:
        return ActionResult(ok=False, message="Priorität von PID <= 1 darf nicht geändert werden.")
    try:
        os.setpriority(os.PRIO_PROCESS, pid, nice_value)
        return ActionResult(ok=True, message=f"Priorität von PID {pid} direkt auf Nice {nice_value} gesetzt.")
    except ProcessLookupError:
        return ActionResult(ok=False, message=f"Prozess PID {pid} existiert nicht mehr.")
    except PermissionError:
        return run_privileged_ctl(["renice-proc", "--pid", str(pid), "--nice", str(nice_value)])


def run_privileged_ctl(args: list[str]) -> ActionResult:
    """Invoke ram-expander-ctl with root privileges (direct if root, else pkexec, else sudo -n)."""
    ctl_bin = shutil.which("ram-expander-ctl")
    if ctl_bin:
        base_cmd = [ctl_bin, *args]
    else:
        base_cmd = [sys.executable, "-m", "ram_expander.backend", *args]

    if os.geteuid() == 0:
        cmd = base_cmd
    elif shutil.which("pkexec"):
        cmd = ["pkexec", *base_cmd]
    elif shutil.which("sudo"):
        cmd = ["sudo", *base_cmd]
    else:
        return ActionResult(
            ok=False,
            message="Weder Root-Rechte noch pkexec/sudo verfügbar. Bitte install.sh ausführen oder als Root starten.",
        )

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    stdout = proc.stdout.strip()
    if stdout:
        # Parse last JSON line emitted by backend CLI
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    return ActionResult(
                        ok=bool(data.get("ok", proc.returncode == 0)),
                        message=str(data.get("message", "")),
                        details=list(data.get("details", [])),
                        data=dict(data.get("data", {})),
                    )
                except json.JSONDecodeError:
                    pass

    if proc.returncode == 126 or proc.returncode == 127:
        return ActionResult(ok=False, message="Authentifizierung abgebrochen oder Polkit-Dialog geschlossen.", details=[proc.stderr.strip()])

    return ActionResult(
        ok=(proc.returncode == 0),
        message=proc.stderr.strip() or stdout or f"Backend beendet mit Code {proc.returncode}.",
        details=[stdout, proc.stderr.strip()],
    )


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ram-expander-ctl", description="Privileged backend for Omarchy RAM Expander")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ssd = sub.add_parser("create-swap", help="Create and enable an SSD or USB swapfile")
    p_ssd.add_argument("--target", required=True, help="Target directory or mountpoint")
    p_ssd.add_argument("--size-mb", type=int, required=True, help="Swap size in MiB")
    p_ssd.add_argument("--priority", type=int, default=50, help="Swap priority (higher = preferred)")
    p_ssd.add_argument("--kind", choices=("ssd", "usb"), default="ssd")
    p_ssd.add_argument("--filename", default=DEFAULT_SWAP_FILENAME)
    p_ssd.add_argument("--no-persist", action="store_true")

    p_rem = sub.add_parser("remove-swap", help="Disable and optionally delete a swapfile")
    p_rem.add_argument("--path", required=True)
    p_rem.add_argument("--keep-file", action="store_true")

    p_eject = sub.add_parser("eject-usb", help="Safely swapoff, sync, delete swapfile, and unmount USB drive")
    p_eject.add_argument("--mountpoint", required=True)
    p_eject.add_argument("--keep-file", action="store_true")
    p_eject.add_argument("--no-unmount", action="store_true")

    p_zram_on = sub.add_parser("zram-enable", help="Enable or resize zRAM swap")
    p_zram_on.add_argument("--size-mb", type=int, required=True)
    p_zram_on.add_argument("--algorithm", choices=("zstd", "lz4", "lzo-rle", "lzo"), default="zstd")
    p_zram_on.add_argument("--priority", type=int, default=100)
    p_zram_on.add_argument("--device", default="/dev/zram0")
    p_zram_on.add_argument("--no-persist", action="store_true")

    p_zram_off = sub.add_parser("zram-disable", help="Disable and reset zRAM swap")
    p_zram_off.add_argument("--device", default="/dev/zram0")
    p_zram_off.add_argument("--no-persist", action="store_true")

    p_tune = sub.add_parser("apply-tuning", help="Apply VM sysctl parameters")
    p_tune.add_argument("--swappiness", type=int, required=True)
    p_tune.add_argument("--vfs-cache-pressure", type=int, required=True)
    p_tune.add_argument("--page-cluster", type=int, default=0)
    p_tune.add_argument("--no-persist", action="store_true")

    p_boot = sub.add_parser("set-boot", help="Enable or disable systemd boot service")
    p_boot.add_argument("--state", choices=("enable", "disable"), required=True)

    sub.add_parser("apply-boot", help="Apply persisted SSD/zRAM/tuning profile at boot")

    p_sig = sub.add_parser("signal-proc", help="Send TERM/KILL/STOP/CONT signal to a process")
    p_sig.add_argument("--pid", type=int, required=True)
    p_sig.add_argument("--signal", choices=("TERM", "KILL", "STOP", "CONT"), default="TERM")

    p_renice = sub.add_parser("renice-proc", help="Change process nice priority (-20..19)")
    p_renice.add_argument("--pid", type=int, required=True)
    p_renice.add_argument("--nice", type=int, required=True)

    sub.add_parser("drop-caches", help="Flush buffers and clear Linux page/dentry/inode caches")

    p_reclaim = sub.add_parser("reclaim-proc", help="Reclaim cold RAM pages of a frozen process via cgroup v2")
    p_reclaim.add_argument("--pid", type=int, required=True)

    p_early = sub.add_parser("earlyoom-set", help="Enable/configure or disable earlyoom freeze protection")
    p_early.add_argument("--state", choices=("enable", "disable"), required=True)
    p_early.add_argument("--mem-percent", type=int, default=10)
    p_early.add_argument("--swap-percent", type=int, default=15)

    p_oomd = sub.add_parser("oomd-set", help="Enable or disable systemd-oomd")
    p_oomd.add_argument("--state", choices=("enable", "disable"), required=True)

    p_cdump = sub.add_parser("criu-dump", help="Dump process checkpoint via CRIU")
    p_cdump.add_argument("--pid", type=int, required=True)
    p_cdump.add_argument("--dump-dir", required=True)

    p_crest = sub.add_parser("criu-restore", help="Restore process checkpoint via CRIU")
    p_crest.add_argument("--dump-dir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    backend = RamExpanderBackend()

    if args.command == "create-swap":
        result = backend.create_swap(
            target_dir=args.target,
            size_mb=args.size_mb,
            priority=args.priority,
            kind=args.kind,
            filename=args.filename,
            persist=not args.no_persist,
        )
    elif args.command == "remove-swap":
        result = backend.remove_swap(swap_path=args.path, delete_file=not args.keep_file)
    elif args.command == "eject-usb":
        result = backend.safe_eject_usb(
            mountpoint=args.mountpoint,
            delete_file=not args.keep_file,
            unmount=not args.no_unmount,
        )
    elif args.command == "zram-enable":
        result = backend.enable_zram(
            size_mb=args.size_mb,
            algorithm=args.algorithm,
            priority=args.priority,
            device=args.device,
            persist=not args.no_persist,
        )
    elif args.command == "zram-disable":
        result = backend.disable_zram(device=args.device, persist=not args.no_persist)
    elif args.command == "apply-tuning":
        result = backend.apply_tuning(
            swappiness=args.swappiness,
            vfs_cache_pressure=args.vfs_cache_pressure,
            page_cluster=args.page_cluster,
            persist=not args.no_persist,
        )
    elif args.command == "set-boot":
        result = backend.set_boot_autostart(enabled=(args.state == "enable"))
    elif args.command == "apply-boot":
        result = backend.apply_boot_config()
    elif args.command == "signal-proc":
        result = backend.signal_process(pid=args.pid, sig_name=args.signal)
    elif args.command == "renice-proc":
        result = backend.renice_process(pid=args.pid, nice_value=args.nice)
    elif args.command == "drop-caches":
        result = backend.drop_caches()
    elif args.command == "reclaim-proc":
        result = backend.reclaim_process(pid=args.pid)
    elif args.command == "earlyoom-set":
        result = backend.configure_earlyoom(
            enabled=(args.state == "enable"),
            mem_percent=args.mem_percent,
            swap_percent=args.swap_percent,
        )
    elif args.command == "oomd-set":
        result = backend.set_systemd_oomd(enabled=(args.state == "enable"))
    elif args.command == "criu-dump":
        result = backend.criu_dump_process(pid=args.pid, dump_dir=args.dump_dir)
    elif args.command == "criu-restore":
        result = backend.criu_restore_process(dump_dir=args.dump_dir)
    else:
        result = ActionResult(ok=False, message=f"Unbekannter Befehl: {args.command}")

    print(result.to_json())
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
