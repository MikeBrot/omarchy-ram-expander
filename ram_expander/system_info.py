"""System telemetry for physical RAM, swap devices, zRAM, SSD/USB storage, and kernel VM tuning."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class MemoryStats:
    """Physical RAM and total swap statistics in bytes."""

    ram_total_bytes: int = 0
    ram_available_bytes: int = 0
    ram_used_bytes: int = 0
    swap_total_bytes: int = 0
    swap_free_bytes: int = 0
    swap_used_bytes: int = 0

    @property
    def ram_percent(self) -> float:
        if self.ram_total_bytes <= 0:
            return 0.0
        return round((self.ram_used_bytes / self.ram_total_bytes) * 100.0, 1)

    @property
    def swap_percent(self) -> float:
        if self.swap_total_bytes <= 0:
            return 0.0
        return round((self.swap_used_bytes / self.swap_total_bytes) * 100.0, 1)

    @property
    def effective_total_bytes(self) -> int:
        return self.ram_total_bytes + self.swap_total_bytes

    @property
    def effective_used_bytes(self) -> int:
        return self.ram_used_bytes + self.swap_used_bytes

    @property
    def effective_percent(self) -> float:
        total = self.effective_total_bytes
        if total <= 0:
            return 0.0
        return round((self.effective_used_bytes / total) * 100.0, 1)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.update(
            {
                "ram_percent": self.ram_percent,
                "swap_percent": self.swap_percent,
                "effective_total_bytes": self.effective_total_bytes,
                "effective_used_bytes": self.effective_used_bytes,
                "effective_percent": self.effective_percent,
            }
        )
        return data


@dataclass
class ActiveSwapDevice:
    """Represents one active swap entry from /proc/swaps."""

    path: str
    swap_type: str  # "file" or "partition"
    size_bytes: int
    used_bytes: int
    priority: int
    category: str = "other"  # "zram", "ssd", "usb", "other"
    mountpoint: str = ""

    @property
    def used_percent(self) -> float:
        if self.size_bytes <= 0:
            return 0.0
        return round((self.used_bytes / self.size_bytes) * 100.0, 1)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["used_percent"] = self.used_percent
        return data


@dataclass
class StorageTarget:
    """A mounted SSD or USB storage location usable for a swapfile."""

    device: str
    mountpoint: str
    fstype: str
    label: str
    model: str
    transport: str  # "nvme", "sata", "usb", "mmc", etc.
    is_usb: bool
    is_removable: bool
    is_btrfs: bool
    total_bytes: int
    free_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ZramDeviceInfo:
    """Status of an active zRAM block device."""

    name: str
    algorithm: str
    disksize_bytes: int
    orig_data_bytes: int
    compr_data_bytes: int
    mem_used_bytes: int

    @property
    def compression_ratio(self) -> float:
        if self.compr_data_bytes <= 0:
            return 0.0
        return round(self.orig_data_bytes / self.compr_data_bytes, 2)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["compression_ratio"] = self.compression_ratio
        return data


@dataclass
class VmTuning:
    """Relevant Linux VM sysctl parameters."""

    swappiness: int = 60
    vfs_cache_pressure: int = 100
    page_cluster: int = 3

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SystemSnapshot:
    """Complete live snapshot of RAM expansion state."""

    memory: MemoryStats
    swaps: list[ActiveSwapDevice] = field(default_factory=list)
    storage_targets: list[StorageTarget] = field(default_factory=list)
    zram_devices: list[ZramDeviceInfo] = field(default_factory=list)
    vm_tuning: VmTuning = field(default_factory=VmTuning)
    boot_service_enabled: bool = False
    is_omarchy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory": self.memory.to_dict(),
            "swaps": [s.to_dict() for s in self.swaps],
            "storage_targets": [t.to_dict() for t in self.storage_targets],
            "zram_devices": [z.to_dict() for z in self.zram_devices],
            "vm_tuning": self.vm_tuning.to_dict(),
            "boot_service_enabled": self.boot_service_enabled,
            "is_omarchy": self.is_omarchy,
        }


def format_bytes(num_bytes: int) -> str:
    """Format bytes into human-readable GiB/MiB string."""
    if num_bytes < 0:
        num_bytes = 0
    gib = 1024 ** 3
    mib = 1024 ** 2
    if num_bytes >= gib:
        return f"{num_bytes / gib:.2f} GiB"
    if num_bytes >= mib:
        return f"{num_bytes / mib:.0f} MiB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KiB"
    return f"{num_bytes} B"


def parse_meminfo(content: str) -> MemoryStats:
    """Parse /proc/meminfo text into MemoryStats."""
    values_kb: dict[str, int] = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            values_kb[key.strip()] = int(parts[0])
        except ValueError:
            continue

    ram_total = values_kb.get("MemTotal", 0) * 1024
    ram_avail = values_kb.get("MemAvailable", values_kb.get("MemFree", 0)) * 1024
    ram_used = max(0, ram_total - ram_avail)
    swap_total = values_kb.get("SwapTotal", 0) * 1024
    swap_free = values_kb.get("SwapFree", 0) * 1024
    swap_used = max(0, swap_total - swap_free)

    return MemoryStats(
        ram_total_bytes=ram_total,
        ram_available_bytes=ram_avail,
        ram_used_bytes=ram_used,
        swap_total_bytes=swap_total,
        swap_free_bytes=swap_free,
        swap_used_bytes=swap_used,
    )


def read_memory_stats(meminfo_path: Path = Path("/proc/meminfo")) -> MemoryStats:
    """Read live physical RAM and swap stats."""
    try:
        return parse_meminfo(meminfo_path.read_text(encoding="utf-8"))
    except OSError:
        return MemoryStats()


def parse_proc_swaps(
    content: str,
    storage_targets: list[StorageTarget] | None = None,
) -> list[ActiveSwapDevice]:
    """Parse /proc/swaps text into a list of ActiveSwapDevice."""
    targets = sorted(
        storage_targets or [],
        key=lambda t: len(t.mountpoint),
        reverse=True,
    )
    swaps: list[ActiveSwapDevice] = []
    for idx, line in enumerate(content.splitlines()):
        if idx == 0 or not line.strip():
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        path = parts[0]
        swap_type = parts[1]
        try:
            size_bytes = int(parts[2]) * 1024
            used_bytes = int(parts[3]) * 1024
            priority = int(parts[4])
        except ValueError:
            continue

        category = "other"
        mountpoint = ""
        if "/dev/zram" in path:
            category = "zram"
        else:
            for target in targets:
                mp = target.mountpoint
                if mp == "/" or path == mp or path.startswith(mp.rstrip("/") + "/"):
                    mountpoint = mp
                    category = "usb" if target.is_usb else "ssd"
                    break
            if category == "other":
                if path.startswith("/run/media/") or path.startswith("/media/") or path.startswith("/mnt/usb"):
                    category = "usb"
                elif swap_type == "file" or path.startswith("/dev/nvme") or path.startswith("/dev/sd"):
                    category = "ssd"

        swaps.append(
            ActiveSwapDevice(
                path=path,
                swap_type=swap_type,
                size_bytes=size_bytes,
                used_bytes=used_bytes,
                priority=priority,
                category=category,
                mountpoint=mountpoint,
            )
        )
    return swaps


def read_active_swaps(
    storage_targets: list[StorageTarget] | None = None,
    swaps_path: Path = Path("/proc/swaps"),
) -> list[ActiveSwapDevice]:
    """Read active swaps from /proc/swaps."""
    try:
        return parse_proc_swaps(swaps_path.read_text(encoding="utf-8"), storage_targets)
    except OSError:
        return []


def parse_lsblk_json(raw_json: str, disk_usage_fn=shutil.disk_usage) -> list[StorageTarget]:
    """Parse lsblk --json output into mounted SSD/USB StorageTarget entries."""
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return []

    targets: list[StorageTarget] = []
    seen_mounts: set[str] = set()

    def walk(node: dict[str, Any], parent_tran: str = "", parent_rm: bool = False, parent_model: str = "") -> None:
        tran = (node.get("tran") or parent_tran or "").lower()
        rm = bool(node.get("rm")) or parent_rm
        model = (node.get("model") or parent_model or "").strip()
        fstype = (node.get("fstype") or "").lower()
        label = (node.get("label") or "").strip()
        dev_name = node.get("path") or (f"/dev/{node['name']}" if node.get("name") else "")

        mountpoints: list[str] = []
        if node.get("mountpoints"):
            mountpoints.extend(mp for mp in node["mountpoints"] if mp)
        elif node.get("mountpoint"):
            mountpoints.append(node["mountpoint"])

        for mp in mountpoints:
            if not mp or mp in seen_mounts:
                continue
            # Ignore virtual / boot / swap pseudo-mounts
            if mp in ("[SWAP]", "/boot", "/boot/efi", "/efi") or mp.startswith("/boot/"):
                continue
            if fstype in ("swap", "squashfs", "iso9660", "tmpfs", "devtmpfs", ""):
                continue

            try:
                usage = disk_usage_fn(mp)
                total_bytes = int(usage.total)
                free_bytes = int(usage.free)
            except OSError:
                total_bytes = int(node.get("size") or 0)
                free_bytes = 0

            is_usb = tran == "usb" or (rm and tran in ("", "usb")) or mp.startswith(("/run/media/", "/media/"))
            seen_mounts.add(mp)
            targets.append(
                StorageTarget(
                    device=dev_name,
                    mountpoint=mp,
                    fstype=fstype,
                    label=label or Path(mp).name or "Root-SSD",
                    model=model or ("USB-Speicher" if is_usb else "System-SSD"),
                    transport=tran or ("usb" if is_usb else "disk"),
                    is_usb=is_usb,
                    is_removable=rm or is_usb,
                    is_btrfs=(fstype == "btrfs"),
                    total_bytes=total_bytes,
                    free_bytes=free_bytes,
                )
            )

        for child in node.get("children") or []:
            walk(child, tran, rm, model)

    for dev in payload.get("blockdevices") or []:
        walk(dev)

    # Sort: root/internal SSDs first, then USB drives
    targets.sort(key=lambda t: (t.is_usb, t.mountpoint != "/", t.mountpoint))
    return targets


def discover_storage_targets() -> list[StorageTarget]:
    """Discover mounted SSD and USB storage devices via lsblk."""
    cmd = [
        "lsblk",
        "-J",
        "-b",
        "-o",
        "NAME,PATH,TRAN,RM,MODEL,FSTYPE,LABEL,SIZE,MOUNTPOINT,MOUNTPOINTS",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=5)
        if proc.returncode == 0 and proc.stdout.strip():
            return parse_lsblk_json(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        pass

    # Fallback if lsblk fails (e.g. minimal container)
    try:
        usage = shutil.disk_usage("/")
        return [
            StorageTarget(
                device="/dev/root",
                mountpoint="/",
                fstype=detect_fstype("/"),
                label="Root",
                model="System-Datenträger",
                transport="disk",
                is_usb=False,
                is_removable=False,
                is_btrfs=(detect_fstype("/") == "btrfs"),
                total_bytes=usage.total,
                free_bytes=usage.free,
            )
        ]
    except OSError:
        return []


def detect_fstype(path: str | Path) -> str:
    """Detect filesystem type for a path via findmnt or /proc/mounts."""
    target = str(Path(path))
    try:
        proc = subprocess.run(
            ["findmnt", "-n", "-o", "FSTYPE", "--target", target],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().lower()
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        resolved = os.path.realpath(target)
        best_mp = ""
        best_fs = ""
        for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mp, fs = parts[1], parts[2]
            if resolved == mp or resolved.startswith(mp.rstrip("/") + "/") or mp == "/":
                if len(mp) >= len(best_mp):
                    best_mp = mp
                    best_fs = fs.lower()
        return best_fs or "unknown"
    except OSError:
        return "unknown"


def read_zram_devices() -> list[ZramDeviceInfo]:
    """Read active zRAM devices from zramctl or /sys/block/zram*."""
    try:
        proc = subprocess.run(
            ["zramctl", "--bytes", "--json", "--output", "NAME,ALGORITHM,DISKSIZE,DATA,COMPR,TOTAL"],
            capture_output=True,
            text=True,
            check=False,
            timeout=4,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            payload = json.loads(proc.stdout)
            devices: list[ZramDeviceInfo] = []
            for item in payload.get("zramdevices") or []:
                devices.append(
                    ZramDeviceInfo(
                        name=str(item.get("name", "")),
                        algorithm=str(item.get("algorithm", "zstd")),
                        disksize_bytes=int(item.get("disksize") or 0),
                        orig_data_bytes=int(item.get("data") or 0),
                        compr_data_bytes=int(item.get("compr") or 0),
                        mem_used_bytes=int(item.get("total") or 0),
                    )
                )
            return devices
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        pass

    # Fallback: read /sys/block/zram* directly
    devices = []
    sys_block = Path("/sys/block")
    if sys_block.exists():
        for zdir in sorted(sys_block.glob("zram*")):
            try:
                disksize = int((zdir / "disksize").read_text(encoding="utf-8").strip())
                if disksize <= 0:
                    continue
                algo_raw = (zdir / "comp_algorithm").read_text(encoding="utf-8").strip()
                algo = "zstd"
                for token in algo_raw.split():
                    if token.startswith("[") and token.endswith("]"):
                        algo = token[1:-1]
                        break
                mm_stat = (zdir / "mm_stat").read_text(encoding="utf-8").strip().split()
                orig = int(mm_stat[0]) if len(mm_stat) > 0 else 0
                compr = int(mm_stat[1]) if len(mm_stat) > 1 else 0
                mem_used = int(mm_stat[2]) if len(mm_stat) > 2 else 0
                devices.append(
                    ZramDeviceInfo(
                        name=f"/dev/{zdir.name}",
                        algorithm=algo,
                        disksize_bytes=disksize,
                        orig_data_bytes=orig,
                        compr_data_bytes=compr,
                        mem_used_bytes=mem_used,
                    )
                )
            except (OSError, ValueError):
                continue
    return devices


def read_vm_tuning() -> VmTuning:
    """Read current kernel VM sysctl parameters."""
    def read_int(path: str, default: int) -> int:
        try:
            return int(Path(path).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return default

    return VmTuning(
        swappiness=read_int("/proc/sys/vm/swappiness", 60),
        vfs_cache_pressure=read_int("/proc/sys/vm/vfs_cache_pressure", 100),
        page_cluster=read_int("/proc/sys/vm/page-cluster", 3),
    )


def is_boot_service_enabled(service_name: str = "omarchy-ram-expander.service") -> bool:
    """Check whether the systemd boot persistence service is enabled."""
    try:
        proc = subprocess.run(
            ["systemctl", "is-enabled", service_name],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "enabled"
    except (OSError, subprocess.SubprocessError):
        return False


def detect_omarchy() -> bool:
    """Return True if running on Omarchy Linux (or Arch Linux with Omarchy directory)."""
    if (Path.home() / ".local/share/omarchy").exists():
        return True
    try:
        os_release = Path("/etc/os-release").read_text(encoding="utf-8")
        if "omarchy" in os_release.lower():
            return True
    except OSError:
        pass
    return shutil.which("omarchy") is not None


@dataclass
class RuntimeStats:
    """System uptime, load average, CPU cores, and process counts."""

    uptime_seconds: float = 0.0
    load_1m: float = 0.0
    load_5m: float = 0.0
    load_15m: float = 0.0
    cpu_count: int = 1
    running_tasks: int = 0
    total_tasks: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["uptime_formatted"] = format_duration(int(self.uptime_seconds))
        return data


@dataclass
class ProcessInfo:
    """One running Linux process with CPU, RAM (RSS), Swap (VmSwap), runtime, and state."""

    pid: int
    user: str
    name: str
    command: str
    state: str
    cpu_percent: float
    rss_bytes: int
    swap_bytes: int
    elapsed_seconds: int
    nice: int = 0

    @property
    def total_mem_bytes(self) -> int:
        return self.rss_bytes + self.swap_bytes

    @property
    def elapsed_formatted(self) -> str:
        return format_duration(self.elapsed_seconds)

    @property
    def state_label(self) -> str:
        code = self.state[:1].upper() if self.state else "?"
        return {
            "R": "Aktiv",
            "S": "Schlafend",
            "D": "I/O-Wartend",
            "T": "Pausiert",
            "Z": "Zombie",
            "I": "Idle",
        }.get(code, code)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["total_mem_bytes"] = self.total_mem_bytes
        data["elapsed_formatted"] = self.elapsed_formatted
        data["state_label"] = self.state_label
        return data


def format_duration(seconds: int) -> str:
    """Format seconds into compact German runtime format (e.g. 2d 04:15:09 or 01:23:45)."""
    if seconds < 0:
        seconds = 0
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def read_runtime_stats(
    uptime_path: Path = Path("/proc/uptime"),
    loadavg_path: Path = Path("/proc/loadavg"),
) -> RuntimeStats:
    """Read system uptime, load averages, and running/total kernel tasks."""
    uptime_s = 0.0
    try:
        uptime_s = float(uptime_path.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        pass

    l1 = l5 = l15 = 0.0
    running = total = 0
    try:
        parts = loadavg_path.read_text(encoding="utf-8").split()
        if len(parts) >= 4:
            l1, l5, l15 = float(parts[0]), float(parts[1]), float(parts[2])
            if "/" in parts[3]:
                r_str, t_str = parts[3].split("/", 1)
                running, total = int(r_str), int(t_str)
    except (OSError, ValueError, IndexError):
        pass

    return RuntimeStats(
        uptime_seconds=uptime_s,
        load_1m=l1,
        load_5m=l5,
        load_15m=l15,
        cpu_count=os.cpu_count() or 1,
        running_tasks=running,
        total_tasks=total,
    )


def read_process_swap_bytes(pid: int, proc_root: Path = Path("/proc")) -> int:
    """Read VmSwap in bytes from /proc/<pid>/status (0 if inaccessible or none)."""
    status_file = proc_root / str(pid) / "status"
    try:
        for line in status_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmSwap:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
                break
    except (OSError, ValueError):
        pass
    return 0


def parse_ps_output(
    ps_output: str,
    swap_lookup_fn=read_process_swap_bytes,
) -> list[ProcessInfo]:
    """Parse `ps -eo pid=,user=,pcpu=,rss=,etimes=,ni=,stat=,comm=,args=` output into ProcessInfo items."""
    processes: list[ProcessInfo] = []
    for line in ps_output.splitlines():
        raw = line.strip()
        if not raw:
            continue
        parts = raw.split(None, 8)
        if len(parts) < 8:
            continue
        try:
            pid = int(parts[0])
            user = parts[1]
            cpu_pct = float(parts[2].replace(",", "."))
            rss_bytes = int(parts[3]) * 1024
            elapsed_s = int(parts[4])
            nice_val = int(parts[5]) if parts[5] != "-" else 0
            state = parts[6]
            name = parts[7]
            command = parts[8] if len(parts) > 8 else name
        except ValueError:
            continue

        swap_b = swap_lookup_fn(pid) if swap_lookup_fn is not None else 0
        processes.append(
            ProcessInfo(
                pid=pid,
                user=user,
                name=name,
                command=command,
                state=state,
                cpu_percent=cpu_pct,
                rss_bytes=rss_bytes,
                swap_bytes=swap_b,
                elapsed_seconds=elapsed_s,
                nice=nice_val,
            )
        )
    return processes


def list_processes(limit: int = 120, sort_by: str = "ram") -> list[ProcessInfo]:
    """List running processes with CPU, RAM (RSS), Swap (VmSwap), and runtime."""
    cmd = [
        "ps",
        "-eo",
        "pid=,user=,pcpu=,rss=,etimes=,ni=,stat=,comm=,args=",
        "--sort=-rss",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=5)
        if proc.returncode != 0:
            return []
        items = parse_ps_output(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return []

    sort_key_map = {
        "ram": lambda p: (p.rss_bytes, p.swap_bytes),
        "swap": lambda p: (p.swap_bytes, p.rss_bytes),
        "cpu": lambda p: (p.cpu_percent, p.rss_bytes),
        "runtime": lambda p: (p.elapsed_seconds, p.rss_bytes),
        "pid": lambda p: (p.pid, 0),
        "name": lambda p: (p.name.lower(), p.pid),
    }
    key_fn = sort_key_map.get(sort_by, sort_key_map["ram"])
    reverse = sort_by not in ("pid", "name")
    items.sort(key=key_fn, reverse=reverse)
    return items[:limit]


@dataclass
class MemoryPressure:
    """Linux PSI (Pressure Stall Information) from /proc/pressure/memory."""

    some_avg10: float = 0.0
    some_avg60: float = 0.0
    full_avg10: float = 0.0
    full_avg60: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProgramMemoryGroup:
    """Aggregated real memory consumption per program (inspired by ps_mem using PSS + Swap)."""

    name: str
    process_count: int
    pids: list[int]
    pss_bytes: int
    rss_bytes: int
    swap_bytes: int
    cpu_percent: float

    @property
    def total_bytes(self) -> int:
        return (self.pss_bytes or self.rss_bytes) + self.swap_bytes

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["total_bytes"] = self.total_bytes
        return data


@dataclass
class OssIntegrationsStatus:
    """Availability and active status of integrated open-source Linux tools."""

    earlyoom_installed: bool = False
    earlyoom_active: bool = False
    systemd_oomd_active: bool = False
    criu_installed: bool = False
    btop_installed: bool = False
    zram_generator_installed: bool = False
    ananicy_active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_memory_pressure(psi_path: Path = Path("/proc/pressure/memory")) -> MemoryPressure:
    """Read Linux PSI memory pressure averages."""
    mp = MemoryPressure()
    try:
        for line in psi_path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            kv = {}
            for token in parts[1:]:
                if "=" in token:
                    k, v = token.split("=", 1)
                    try:
                        kv[k] = float(v)
                    except ValueError:
                        pass
            if kind == "some":
                mp.some_avg10 = kv.get("avg10", 0.0)
                mp.some_avg60 = kv.get("avg60", 0.0)
            elif kind == "full":
                mp.full_avg10 = kv.get("avg10", 0.0)
                mp.full_avg60 = kv.get("avg60", 0.0)
    except OSError:
        pass
    return mp


def read_process_pss_bytes(pid: int, proc_root: Path = Path("/proc")) -> int:
    """Read Proportional Set Size (Pss) in bytes from /proc/<pid>/smaps_rollup (0 if inaccessible)."""
    rollup = proc_root / str(pid) / "smaps_rollup"
    try:
        for line in rollup.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Pss:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
                break
    except (OSError, ValueError):
        pass
    return 0


def group_processes_by_program(
    processes: list[ProcessInfo],
    pss_lookup_fn=read_process_pss_bytes,
) -> list[ProgramMemoryGroup]:
    """Group processes by program name and sum real PSS (fallback RSS) + Swap + CPU (ps_mem style)."""
    buckets: dict[str, dict[str, Any]] = {}
    for p in processes:
        entry = buckets.setdefault(
            p.name,
            {"pids": [], "pss": 0, "rss": 0, "swap": 0, "cpu": 0.0},
        )
        pss = pss_lookup_fn(p.pid) if pss_lookup_fn is not None else 0
        entry["pids"].append(p.pid)
        entry["pss"] += pss if pss > 0 else p.rss_bytes
        entry["rss"] += p.rss_bytes
        entry["swap"] += p.swap_bytes
        entry["cpu"] += p.cpu_percent

    groups = [
        ProgramMemoryGroup(
            name=name,
            process_count=len(data["pids"]),
            pids=data["pids"],
            pss_bytes=data["pss"],
            rss_bytes=data["rss"],
            swap_bytes=data["swap"],
            cpu_percent=round(data["cpu"], 1),
        )
        for name, data in buckets.items()
    ]
    groups.sort(key=lambda g: (g.total_bytes, g.pss_bytes), reverse=True)
    return groups


def _is_systemd_active(unit: str) -> bool:
    try:
        proc = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, check=False, timeout=2)
        return proc.returncode == 0 and proc.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def detect_oss_integrations() -> OssIntegrationsStatus:
    """Detect installed and active open-source memory/monitoring integrations."""
    return OssIntegrationsStatus(
        earlyoom_installed=shutil.which("earlyoom") is not None,
        earlyoom_active=_is_systemd_active("earlyoom.service"),
        systemd_oomd_active=_is_systemd_active("systemd-oomd.service"),
        criu_installed=shutil.which("criu") is not None,
        btop_installed=shutil.which("btop") is not None,
        zram_generator_installed=Path("/usr/lib/systemd/system-generators/zram-generator").exists(),
        ananicy_active=_is_systemd_active("ananicy-cpp.service"),
    )


def collect_snapshot() -> SystemSnapshot:
    """Collect a complete live SystemSnapshot."""
    targets = discover_storage_targets()
    swaps = read_active_swaps(targets)
    return SystemSnapshot(
        memory=read_memory_stats(),
        swaps=swaps,
        storage_targets=targets,
        zram_devices=read_zram_devices(),
        vm_tuning=read_vm_tuning(),
        boot_service_enabled=is_boot_service_enabled(),
        is_omarchy=detect_omarchy(),
    )
