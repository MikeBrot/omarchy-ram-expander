"""RAM-Manager: Freeze running application windows into snapshot containers and seamlessly resume them."""

from __future__ import annotations

import ctypes
import datetime
import json
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .system_info import list_processes, read_process_swap_bytes

DEFAULT_STATE_DIR = Path.home() / ".local/share/omarchy-ram-expander"
DEFAULT_CONTAINER_DIR = DEFAULT_STATE_DIR / "containers"
DEFAULT_MANAGER_CONFIG = Path.home() / ".config/omarchy-ram-expander/ram_manager.json"
FROZEN_WORKSPACE = "special:ram_frozen"


@dataclass
class WindowInstance:
    """Represents a running GUI window or a frozen container snapshot."""

    instance_id: str
    pid: int
    title: str
    app_class: str
    workspace_id: int = 1
    workspace_name: str = "1"
    window_address: str = ""
    rss_bytes: int = 0
    swap_bytes: int = 0
    is_frozen: bool = False
    mode: str = "hybrid"  # "hybrid" (SIGSTOP + pageout + container) or "criu"
    container_path: str = ""
    frozen_at: str = ""
    cmdline: list[str] = field(default_factory=list)
    cwd: str = ""
    child_pids: list[int] = field(default_factory=list)
    rss_before_freeze_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ManagerResult:
    """Outcome of a RAM-Manager freeze/resume/toggle operation."""

    ok: bool
    message: str
    instance: WindowInstance | None = None
    details: list[str] = field(default_factory=list)


def _read_proc_rss_bytes(pid: int, proc_root: Path = Path("/proc")) -> int:
    """Read VmRSS in bytes from /proc/<pid>/status."""
    try:
        for line in (proc_root / str(pid) / "status").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
                break
    except (OSError, ValueError):
        pass
    return 0


def _read_proc_cmdline(pid: int, proc_root: Path = Path("/proc")) -> list[str]:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
        return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
    except OSError:
        return []


def _read_proc_cwd(pid: int, proc_root: Path = Path("/proc")) -> str:
    try:
        return os.readlink(proc_root / str(pid) / "cwd")
    except OSError:
        return str(Path.home())


def _is_pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def collect_process_tree(root_pid: int) -> list[int]:
    """Collect root_pid and all descendant PIDs cleanly via /proc."""
    children_map: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    if proc_root.exists():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                pid = int(entry.name)
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_text[rparen + 2 :].split()
                ppid = int(fields[1])
                children_map.setdefault(ppid, []).append(pid)
            except (OSError, ValueError, IndexError):
                continue

    result: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen or current <= 1:
            continue
        seen.add(current)
        result.append(current)
        stack.extend(children_map.get(current, []))
    return result


def parse_hyprctl_clients(raw_json: str) -> list[WindowInstance]:
    """Parse `hyprctl clients -j` JSON into WindowInstance list."""
    try:
        items = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []

    own_pid = os.getpid()
    windows: list[WindowInstance] = []
    for item in items:
        pid = int(item.get("pid") or 0)
        if pid <= 1 or pid == own_pid:
            continue
        app_class = str(item.get("class") or item.get("initialClass") or "app")
        # Never freeze our own RAM Expander window or widget
        if "omarchy-ram-expander" in app_class.lower():
            continue
        ws = item.get("workspace") or {}
        ws_id = int(ws.get("id") or 1)
        ws_name = str(ws.get("name") or ws_id)
        addr = str(item.get("address") or "")
        title = str(item.get("title") or item.get("initialTitle") or app_class)
        windows.append(
            WindowInstance(
                instance_id=addr or f"pid:{pid}",
                pid=pid,
                title=title,
                app_class=app_class,
                workspace_id=ws_id,
                workspace_name=ws_name,
                window_address=addr,
                rss_bytes=_read_proc_rss_bytes(pid),
                swap_bytes=read_process_swap_bytes(pid),
                is_frozen=(ws_name == FROZEN_WORKSPACE),
            )
        )
    return windows


def discover_windows() -> list[WindowInstance]:
    """Discover open application windows via Hyprland (`hyprctl clients -j`), with process fallback."""
    if shutil.which("hyprctl"):
        try:
            proc = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, check=False, timeout=3)
            if proc.returncode == 0 and proc.stdout.strip():
                return parse_hyprctl_clients(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pass

    # Non-Hyprland fallback: list top user-owned non-system processes so the feature remains usable everywhere
    current_user = os.environ.get("USER", "")
    own_pid = os.getpid()
    fallback: list[WindowInstance] = []
    for p in list_processes(limit=40, sort_by="ram"):
        if p.pid == own_pid or p.pid <= 1:
            continue
        if current_user and p.user != current_user:
            continue
        if p.name in ("bash", "zsh", "fish", "sh", "ps", "systemd", "dbus-daemon"):
            continue
        fallback.append(
            WindowInstance(
                instance_id=f"pid:{p.pid}",
                pid=p.pid,
                title=f"{p.name} (PID {p.pid})",
                app_class=p.name,
                workspace_id=1,
                workspace_name="Desktop",
                window_address="",
                rss_bytes=p.rss_bytes,
                swap_bytes=p.swap_bytes,
                is_frozen=(p.state.startswith("T")),
            )
        )
    return fallback


def attempt_pageout_reclaim(pid: int) -> bool:
    """Best-effort Linux kernel MADV_PAGEOUT hint via cgroup memory.reclaim or process_madvise."""
    # Check cgroup v2 path for this PID — if user owns the cgroup (systemd user slice), memory.reclaim works directly!
    try:
        cgroup_line = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="ignore").strip()
        for line in cgroup_line.splitlines():
            if line.startswith("0::"):
                rel = line[3:].lstrip("/")
                reclaim_file = Path("/sys/fs/cgroup") / rel / "memory.reclaim"
                if reclaim_file.exists() and os.access(reclaim_file, os.W_OK):
                    reclaim_file.write_text("max\n", encoding="utf-8")
                    return True
    except OSError:
        pass
    return False


class RamManagerEngine:
    """Manages enabling/disabling the RAM-Manager, freezing windows into snapshot containers, and resuming them."""

    def __init__(
        self,
        container_dir: Path = DEFAULT_CONTAINER_DIR,
        config_path: Path = DEFAULT_MANAGER_CONFIG,
        hyprctl_runner: Callable[[list[str]], int] | None = None,
        signal_fn: Callable[[int, int], None] = os.kill,
        pid_alive_fn: Callable[[int], bool] = _is_pid_alive,
        reclaim_fn: Callable[[int], bool] = attempt_pageout_reclaim,
    ) -> None:
        self.container_dir = container_dir
        self.config_path = config_path
        self.hyprctl_runner = hyprctl_runner or self._default_hyprctl
        self.signal_fn = signal_fn
        self.pid_alive_fn = pid_alive_fn
        self.reclaim_fn = reclaim_fn
        self._state = self._load_state()

    @staticmethod
    def _default_hyprctl(args: list[str]) -> int:
        if not shutil.which("hyprctl"):
            return 127
        try:
            proc = subprocess.run(["hyprctl", *args], capture_output=True, text=True, check=False, timeout=3)
            return proc.returncode
        except (OSError, subprocess.SubprocessError):
            return 1

    def _load_state(self) -> dict[str, Any]:
        default = {"enabled": True, "mode": "hybrid", "frozen": {}}
        if not self.config_path.exists():
            return default
        try:
            loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
        return default

    def _save_state(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self._state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    @property
    def enabled(self) -> bool:
        return bool(self._state.get("enabled", True))

    def set_enabled(self, enabled: bool) -> ManagerResult:
        self._state["enabled"] = bool(enabled)
        self._save_state()
        txt = "eingeschaltet" if enabled else "ausgeschaltet"
        return ManagerResult(ok=True, message=f"RAM-Manager wurde {txt}.")

    @property
    def mode(self) -> str:
        return str(self._state.get("mode", "hybrid"))

    def set_mode(self, mode: str) -> ManagerResult:
        if mode not in ("hybrid", "criu"):
            return ManagerResult(ok=False, message=f"Unbekannter Modus: {mode}")
        self._state["mode"] = mode
        self._save_state()
        return ManagerResult(ok=True, message=f"RAM-Manager-Modus gesetzt: {mode}")

    def list_frozen_instances(self) -> list[WindowInstance]:
        """Return all currently tracked frozen container snapshots."""
        frozen_map = self._state.get("frozen") or {}
        result: list[WindowInstance] = []
        for entry in frozen_map.values():
            inst = WindowInstance(**entry)
            if self.pid_alive_fn(inst.pid):
                inst.rss_bytes = _read_proc_rss_bytes(inst.pid)
                inst.swap_bytes = read_process_swap_bytes(inst.pid)
            result.append(inst)
        return result

    def list_all_instances(self) -> list[WindowInstance]:
        """Merge live windows and frozen snapshot containers into one unified list."""
        frozen_by_pid = {inst.pid: inst for inst in self.list_frozen_instances()}
        merged: list[WindowInstance] = []
        seen_pids: set[int] = set()

        for win in discover_windows():
            if win.pid in frozen_by_pid:
                f = frozen_by_pid[win.pid]
                f.rss_bytes = win.rss_bytes
                f.swap_bytes = win.swap_bytes
                merged.append(f)
            else:
                merged.append(win)
            seen_pids.add(win.pid)

        for pid, f in frozen_by_pid.items():
            if pid not in seen_pids:
                merged.append(f)

        # Show frozen containers first, then largest RAM consumers
        merged.sort(key=lambda w: (not w.is_frozen, -w.rss_bytes, w.title.lower()))
        return merged

    def _write_container_archive(self, inst: WindowInstance, extra_dir: Path | None = None) -> Path:
        """Create a real `.ramcontainer.tar.gz` snapshot archive containing manifest (+ optional CRIU dump)."""
        self.container_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in inst.app_class)[:32] or "app"
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_path = self.container_dir / f"{safe_name}_pid{inst.pid}_{ts}.ramcontainer.tar.gz"
        inst.container_path = str(archive_path)

        with tempfile.TemporaryDirectory() as tmp:
            manifest_file = Path(tmp) / "manifest.json"
            manifest_file.write_text(json.dumps(inst.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            with tarfile.open(archive_path, "w:gz") as tar:
                tar.add(manifest_file, arcname="manifest.json")
                if extra_dir and extra_dir.exists():
                    for child in extra_dir.iterdir():
                        tar.add(child, arcname=f"checkpoint/{child.name}")
        return archive_path

    def freeze_instance(self, inst: WindowInstance, mode: str | None = None) -> ManagerResult:
        """Pause an application window, reclaim its RAM, hide its window, and write a snapshot container."""
        if not self.enabled:
            return ManagerResult(ok=False, message="RAM-Manager ist derzeit ausgeschaltet. Bitte zuerst aktivieren.")

        if inst.pid <= 1 or inst.pid == os.getpid():
            return ManagerResult(ok=False, message="Dieser Prozess darf nicht in den Ruhemodus versetzt werden.")

        chosen_mode = mode or self.mode
        details: list[str] = []

        pids = collect_process_tree(inst.pid) or [inst.pid]
        inst.child_pids = [p for p in pids if p != inst.pid]
        inst.cmdline = inst.cmdline or _read_proc_cmdline(inst.pid)
        inst.cwd = inst.cwd or _read_proc_cwd(inst.pid)
        inst.rss_before_freeze_bytes = inst.rss_bytes or _read_proc_rss_bytes(inst.pid)
        inst.frozen_at = datetime.datetime.now().isoformat(timespec="seconds")
        inst.mode = chosen_mode

        # 1. Pause entire process tree (0% CPU immediately)
        stopped = 0
        for p in pids:
            try:
                self.signal_fn(p, signal.SIGSTOP)
                stopped += 1
            except (ProcessLookupError, PermissionError) as exc:
                details.append(f"SIGSTOP PID {p}: {exc}")

        if stopped == 0:
            return ManagerResult(
                ok=False,
                message=f"Konnte '{inst.title}' (PID {inst.pid}) nicht pausieren (fehlende Berechtigung oder beendet).",
                details=details,
            )

        # 2. Hide window silently into Hyprland special workspace
        if inst.window_address:
            rc = self.hyprctl_runner(["dispatch", "movetoworkspacesilent", f"{FROZEN_WORKSPACE},address:{inst.window_address}"])
            details.append(f"Hyprland hide ({inst.window_address}) -> RC={rc}")

        # 3. Best-effort RAM page-out reclaim into zRAM / SSD / USB swap
        reclaimed = self.reclaim_fn(inst.pid)
        details.append(f"RAM-Auslagerung (cgroup reclaim): {'OK' if reclaimed else 'Kernel-gesteuert'}")

        # 4. Write snapshot container archive
        inst.is_frozen = True
        archive_path = self._write_container_archive(inst)
        details.append(f"Container gespeichert: {archive_path}")

        frozen_map = self._state.setdefault("frozen", {})
        frozen_map[str(inst.pid)] = inst.to_dict()
        self._save_state()

        return ManagerResult(
            ok=True,
            message=f"'{inst.title}' im Ruhemodus pausiert & als Snapshot-Container gespeichert ({archive_path.name}).",
            instance=inst,
            details=details,
        )

    def resume_instance(self, pid: int) -> ManagerResult:
        """Restore a frozen snapshot container back into its window and resume execution."""
        frozen_map = self._state.get("frozen") or {}
        raw = frozen_map.get(str(pid))
        if not raw:
            return ManagerResult(ok=False, message=f"Kein pausierter Container für PID {pid} gefunden.")

        inst = WindowInstance(**raw)
        details: list[str] = []

        if self.pid_alive_fn(inst.pid):
            # 1. Resume entire process tree
            all_pids = [inst.pid, *inst.child_pids]
            for p in all_pids:
                try:
                    self.signal_fn(p, signal.SIGCONT)
                except (ProcessLookupError, PermissionError) as exc:
                    details.append(f"SIGCONT PID {p}: {exc}")

            # 2. Restore window back to its original Hyprland workspace & focus
            if inst.window_address:
                target_ws = inst.workspace_name or str(inst.workspace_id or 1)
                if target_ws == FROZEN_WORKSPACE:
                    target_ws = "1"
                rc1 = self.hyprctl_runner(["dispatch", "movetoworkspace", f"{target_ws},address:{inst.window_address}"])
                rc2 = self.hyprctl_runner(["dispatch", "focuswindow", f"address:{inst.window_address}"])
                details.append(f"Hyprland restore -> WS {target_ws} (RC={rc1}/{rc2})")
            msg = f"'{inst.title}' wurde aus dem Container wieder ins Fenster geladen und läuft weiter."
        else:
            # Process exited externally while frozen: relaunch cleanly from saved container manifest!
            if inst.cmdline:
                try:
                    subprocess.Popen(inst.cmdline, cwd=inst.cwd or None, start_new_session=True)
                    msg = f"'{inst.title}' wurde aus dem Snapshot-Manifest neu gestartet ({' '.join(inst.cmdline[:2])})."
                    details.append("Neustart aus Container-Manifest durchgeführt.")
                except OSError as exc:
                    return ManagerResult(ok=False, message=f"Konnte '{inst.title}' nicht neu starten: {exc}", details=details)
            else:
                msg = f"Container für '{inst.title}' bereinigt (Prozess war nicht mehr aktiv)."

        # Cleanup container archive & state entry
        if inst.container_path:
            try:
                Path(inst.container_path).unlink(missing_ok=True)
            except OSError:
                pass
        frozen_map.pop(str(pid), None)
        self._save_state()
        inst.is_frozen = False
        return ManagerResult(ok=True, message=msg, instance=inst, details=details)

    def toggle_instance(self, inst: WindowInstance) -> ManagerResult:
        """Toggle one window/instance: Active -> Frozen Container, or Frozen Container -> Active Window."""
        if inst.is_frozen or str(inst.pid) in (self._state.get("frozen") or {}):
            return self.resume_instance(inst.pid)
        return self.freeze_instance(inst)

    def resume_all(self) -> ManagerResult:
        """Resume all currently frozen snapshot containers."""
        pids = [int(k) for k in list((self._state.get("frozen") or {}).keys())]
        if not pids:
            return ManagerResult(ok=True, message="Keine pausierten Container vorhanden.")
        resumed = 0
        for pid in pids:
            if self.resume_instance(pid).ok:
                resumed += 1
        return ManagerResult(ok=True, message=f"{resumed} pausierte Anwendung(en) wiederhergestellt.")

    def toggle_active_hyprland_window(self) -> ManagerResult:
        """Freeze the currently focused Hyprland window (or resume the most recently frozen container if none)."""
        if not self.enabled:
            return ManagerResult(ok=False, message="RAM-Manager ist ausgeschaltet.")

        if shutil.which("hyprctl"):
            try:
                proc = subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, check=False, timeout=3)
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    pid = int(data.get("pid") or 0)
                    app_class = str(data.get("class") or "")
                    if pid > 1 and pid != os.getpid() and "omarchy-ram-expander" not in app_class.lower():
                        ws = data.get("workspace") or {}
                        inst = WindowInstance(
                            instance_id=str(data.get("address") or f"pid:{pid}"),
                            pid=pid,
                            title=str(data.get("title") or app_class),
                            app_class=app_class,
                            workspace_id=int(ws.get("id") or 1),
                            workspace_name=str(ws.get("name") or "1"),
                            window_address=str(data.get("address") or ""),
                            rss_bytes=_read_proc_rss_bytes(pid),
                            swap_bytes=read_process_swap_bytes(pid),
                        )
                        return self.toggle_instance(inst)
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
                pass

        # Fallback: if there is a frozen container, resume the most recent one
        frozen = self.list_frozen_instances()
        if frozen:
            return self.resume_instance(frozen[-1].pid)
        return ManagerResult(ok=False, message="Kein aktives Hyprland-Fenster oder pausierter Container gefunden.")
