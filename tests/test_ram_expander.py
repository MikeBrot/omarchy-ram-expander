"""Automated unit tests for Omarchy RAM Expander."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

import pytest

from ram_expander.backend import CommandResult, RamExpanderBackend
from ram_expander.system_info import (
    ActiveSwapDevice,
    MemoryStats,
    StorageTarget,
    SystemSnapshot,
    VmTuning,
    format_bytes,
    parse_lsblk_json,
    parse_meminfo,
    parse_proc_swaps,
)
from ram_expander.widget import build_waybar_payload

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def test_parse_meminfo_and_effective_totals() -> None:
    sample = """
MemTotal:        4096000 kB
MemFree:          512000 kB
MemAvailable:    1024000 kB
SwapTotal:       8192000 kB
SwapFree:        6144000 kB
"""
    stats = parse_meminfo(sample)
    assert stats.ram_total_bytes == 4096000 * 1024
    assert stats.ram_used_bytes == 3072000 * 1024
    assert stats.ram_percent == 75.0
    assert stats.swap_total_bytes == 8192000 * 1024
    assert stats.swap_used_bytes == 2048000 * 1024
    assert stats.swap_percent == 25.0
    assert stats.effective_total_bytes == (4096000 + 8192000) * 1024


def test_parse_lsblk_and_proc_swaps_categorization() -> None:
    lsblk_sample = json.dumps(
        {
            "blockdevices": [
                {
                    "name": "nvme0n1",
                    "path": "/dev/nvme0n1",
                    "tran": "nvme",
                    "rm": False,
                    "model": "Samsung NVMe",
                    "children": [
                        {
                            "name": "nvme0n1p2",
                            "path": "/dev/nvme0n1p2",
                            "fstype": "btrfs",
                            "label": "omarchy",
                            "mountpoints": ["/"],
                        }
                    ],
                },
                {
                    "name": "sda",
                    "path": "/dev/sda",
                    "tran": "usb",
                    "rm": True,
                    "model": "SanDisk Extreme USB",
                    "children": [
                        {
                            "name": "sda1",
                            "path": "/dev/sda1",
                            "fstype": "ext4",
                            "label": "USB-RAM",
                            "mountpoints": ["/run/media/mike/USB-RAM"],
                        }
                    ],
                },
            ]
        }
    )

    targets = parse_lsblk_json(
        lsblk_sample,
        disk_usage_fn=lambda _mp: DiskUsage(total=64 * 1024**3, used=16 * 1024**3, free=48 * 1024**3),
    )
    assert len(targets) == 2
    assert targets[0].mountpoint == "/"
    assert targets[0].is_btrfs is True
    assert targets[0].is_usb is False
    assert targets[1].mountpoint == "/run/media/mike/USB-RAM"
    assert targets[1].is_usb is True

    swaps_text = (
        "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
        "/dev/zram0                              partition\t4194300\t\t524288\t\t100\n"
        "/swap/omarchy-ram-expander.swap         file\t\t4194300\t\t0\t\t50\n"
        "/run/media/mike/USB-RAM/omarchy-ram-expander.swap file\t4194300\t\t0\t\t10\n"
    )
    swaps = parse_proc_swaps(swaps_text, targets)
    assert [s.category for s in swaps] == ["zram", "ssd", "usb"]
    assert swaps[2].mountpoint == "/run/media/mike/USB-RAM"


def test_backend_btrfs_ssd_swap_creation_and_persistence(tmp_path: Path) -> None:
    executed: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandResult:
        executed.append(cmd)
        if cmd[:3] == ["btrfs", "subvolume", "create"]:
            Path(cmd[3]).mkdir(parents=True, exist_ok=True)
        return CommandResult(cmd=cmd, returncode=0)

    cfg_path = tmp_path / "config.json"
    backend = RamExpanderBackend(
        runner=fake_runner,
        config_path=cfg_path,
        sysctl_path=tmp_path / "99-ram.conf",
        fstype_detector=lambda _p: "btrfs",
        disk_usage_fn=lambda _p: DiskUsage(total=100 * 1024**3, used=10 * 1024**3, free=90 * 1024**3),
        which_fn=lambda name: f"/usr/bin/{name}",
    )

    swap_dir = tmp_path / "swap"
    res = backend.create_swap(target_dir=str(swap_dir), size_mb=4096, priority=50, kind="ssd", persist=True)
    assert res.ok is True
    assert any(cmd[:3] == ["btrfs", "subvolume", "create"] for cmd in executed)
    assert any(cmd[:3] == ["btrfs", "filesystem", "mkswapfile"] for cmd in executed)
    assert any(cmd[:3] == ["swapon", "-p", "50"] for cmd in executed)

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert len(saved["ssd_swaps"]) == 1
    assert saved["ssd_swaps"][0]["size_mb"] == 4096


def test_backend_usb_space_guard_and_safe_eject(tmp_path: Path) -> None:
    executed: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandResult:
        executed.append(cmd)
        return CommandResult(cmd=cmd, returncode=0)

    # Not enough free space should be rejected cleanly
    small_backend = RamExpanderBackend(
        runner=fake_runner,
        config_path=tmp_path / "config.json",
        fstype_detector=lambda _p: "ext4",
        disk_usage_fn=lambda _p: DiskUsage(total=2 * 1024**3, used=1 * 1024**3, free=1 * 1024**3),
    )
    fail_res = small_backend.create_swap(target_dir=str(tmp_path), size_mb=2048, priority=10, kind="usb", persist=False)
    assert fail_res.ok is False
    assert "Nicht genug freier Speicher" in fail_res.message

    # Safe eject sequence on USB mountpoint
    usb_dir = tmp_path / "usb_stick"
    usb_dir.mkdir()
    swap_file = usb_dir / "omarchy-ram-expander.swap"
    swap_file.write_bytes(b"0")

    eject_res = small_backend.safe_eject_usb(mountpoint=str(usb_dir), delete_file=True, unmount=True)
    assert eject_res.ok is True
    assert not swap_file.exists()
    assert ["sync"] in executed
    assert any(cmd[0] == "umount" for cmd in executed)


def test_backend_zram_and_tuning_and_boot_apply(tmp_path: Path) -> None:
    executed: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandResult:
        executed.append(cmd)
        return CommandResult(cmd=cmd, returncode=0)

    cfg_path = tmp_path / "config.json"
    sysctl_path = tmp_path / "99-omarchy-ram-expander.conf"
    backend = RamExpanderBackend(runner=fake_runner, config_path=cfg_path, sysctl_path=sysctl_path)

    zres = backend.enable_zram(size_mb=4096, algorithm="zstd", priority=100)
    assert zres.ok is True
    assert ["modprobe", "zram"] in executed
    assert any(cmd[0] == "zramctl" and "--algorithm" in cmd for cmd in executed)
    assert any(cmd[:3] == ["swapon", "-p", "100"] for cmd in executed)

    tres = backend.apply_tuning(swappiness=150, vfs_cache_pressure=75, page_cluster=0)
    assert tres.ok is True
    assert "vm.swappiness = 150" in sysctl_path.read_text(encoding="utf-8")

    bres = backend.apply_boot_config()
    assert bres.ok is True


def test_waybar_payload_and_cli_smoke() -> None:
    snap = SystemSnapshot(
        memory=MemoryStats(
            ram_total_bytes=4 * 1024**3,
            ram_available_bytes=1 * 1024**3,
            ram_used_bytes=3 * 1024**3,
            swap_total_bytes=6 * 1024**3,
            swap_free_bytes=5 * 1024**3,
            swap_used_bytes=1 * 1024**3,
        ),
        swaps=[
            ActiveSwapDevice("/dev/zram0", "partition", 2 * 1024**3, 512 * 1024**2, 100, "zram"),
            ActiveSwapDevice("/swap/file", "file", 4 * 1024**3, 512 * 1024**2, 50, "ssd"),
        ],
        vm_tuning=VmTuning(swappiness=120, vfs_cache_pressure=50, page_cluster=0),
    )
    payload = build_waybar_payload(snap)
    assert "(+6.0G)" in payload["text"]
    assert payload["class"] in ("expanded", "warning")
    assert "zRAM:" in payload["tooltip"]
    assert "SSD-Swap:" in payload["tooltip"]

    # Real CLI --check, --waybar, and --tasks-json smoke test
    root_dir = Path(__file__).resolve().parent.parent
    check_proc = subprocess.run([sys.executable, str(root_dir / "main.py"), "--check"], capture_output=True, text=True, check=True)
    check_data = json.loads(check_proc.stdout)
    assert check_data["ok"] is True
    assert "uptime_seconds" in check_data

    wb_proc = subprocess.run([sys.executable, str(root_dir / "main.py"), "--waybar"], capture_output=True, text=True, check=True)
    wb_data = json.loads(wb_proc.stdout)
    assert "text" in wb_data and "tooltip" in wb_data

    tasks_proc = subprocess.run([sys.executable, str(root_dir / "main.py"), "--tasks-json"], capture_output=True, text=True, check=True)
    tasks_data = json.loads(tasks_proc.stdout)
    assert "runtime" in tasks_data and "processes" in tasks_data
    assert len(tasks_data["processes"]) >= 1
    assert format_bytes(2048 * 1024 * 1024) == "2.00 GiB"


def test_runtime_and_taskmanager_parsing_and_controls(tmp_path: Path) -> None:
    from ram_expander.system_info import format_duration, parse_ps_output, read_runtime_stats

    uptime_file = tmp_path / "uptime"
    uptime_file.write_text("90061.42 12345.00\n", encoding="utf-8")
    loadavg_file = tmp_path / "loadavg"
    loadavg_file.write_text("0.42 0.85 1.10 2/314 9876\n", encoding="utf-8")

    rt = read_runtime_stats(uptime_path=uptime_file, loadavg_path=loadavg_file)
    assert format_duration(int(rt.uptime_seconds)) == "1d 01:01:01"
    assert rt.load_1m == 0.42
    assert rt.running_tasks == 2
    assert rt.total_tasks == 314

    ps_sample = (
        "  4210 mike   12.5 524288  3665  0 Rl  firefox /usr/lib/firefox/firefox\n"
        "  5100 root    0.3  16384    90 10 T   backup  /usr/bin/backup --run\n"
    )
    procs = parse_ps_output(ps_sample, swap_lookup_fn=lambda pid: 128 * 1024 * 1024 if pid == 4210 else 0)
    assert len(procs) == 2
    assert procs[0].pid == 4210
    assert procs[0].swap_bytes == 128 * 1024 * 1024
    assert procs[0].elapsed_formatted == "01:01:05"
    assert procs[0].state_label == "Aktiv"
    assert procs[1].state_label == "Pausiert"

    executed: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandResult:
        executed.append(cmd)
        return CommandResult(cmd=cmd, returncode=0)

    backend = RamExpanderBackend(runner=fake_runner, config_path=tmp_path / "cfg.json")
    assert backend.signal_process(1, "TERM").ok is False
    assert backend.signal_process(4210, "STOP").ok is True
    assert ["kill", "-STOP", "4210"] in executed

    assert backend.renice_process(4210, 10).ok is True
    assert ["renice", "-n", "10", "-p", "4210"] in executed

    drop_file = tmp_path / "drop_caches"
    assert backend.drop_caches(drop_caches_path=drop_file).ok is True
    assert drop_file.read_text(encoding="utf-8").strip() == "3"

    # Test cgroup v2 memory.reclaim hook
    fake_proc = tmp_path / "proc" / "4210"
    fake_proc.mkdir(parents=True)
    (fake_proc / "cgroup").write_text("0::/user.slice/app.scope\n", encoding="utf-8")
    fake_cg = tmp_path / "cgroup" / "user.slice" / "app.scope"
    fake_cg.mkdir(parents=True)
    reclaim_file = fake_cg / "memory.reclaim"
    reclaim_file.write_text("", encoding="utf-8")
    rec_res = backend.reclaim_process(4210, proc_root=tmp_path / "proc", cgroup_root=tmp_path / "cgroup")
    assert rec_res.ok is True
    assert reclaim_file.read_text(encoding="utf-8").strip() == "max"


def test_ram_manager_freeze_container_and_resume(tmp_path: Path) -> None:
    import signal
    import tarfile

    from ram_expander.ram_manager import RamManagerEngine, WindowInstance, parse_hyprctl_clients

    hypr_json = json.dumps(
        [
            {
                "address": "0x55a1",
                "pid": 8888,
                "class": "firefox",
                "title": "YouTube — Mozilla Firefox",
                "workspace": {"id": 2, "name": "2"},
            }
        ]
    )
    windows = parse_hyprctl_clients(hypr_json)
    assert len(windows) == 1
    assert windows[0].app_class == "firefox"
    assert windows[0].workspace_name == "2"

    sent_signals: list[tuple[int, int]] = []
    hypr_calls: list[list[str]] = []

    engine = RamManagerEngine(
        container_dir=tmp_path / "containers",
        config_path=tmp_path / "ram_manager.json",
        hyprctl_runner=lambda args: (hypr_calls.append(args), 0)[1],
        signal_fn=lambda pid, sig: sent_signals.append((pid, sig)),
        pid_alive_fn=lambda pid: pid == 8888,
        reclaim_fn=lambda _pid: True,
    )

    # Disabled manager must refuse freezing
    engine.set_enabled(False)
    blocked = engine.freeze_instance(windows[0])
    assert blocked.ok is False

    # Re-enable and freeze into real .ramcontainer.tar.gz archive
    engine.set_enabled(True)
    frozen_res = engine.toggle_instance(windows[0])
    assert frozen_res.ok is True
    assert frozen_res.instance is not None
    archive = Path(frozen_res.instance.container_path)
    assert archive.exists()
    assert (8888, signal.SIGSTOP) in sent_signals
    assert any("special:ram_frozen,address:0x55a1" in " ".join(c) for c in hypr_calls)

    # Verify manifest inside container archive
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
        assert "manifest.json" in names
        manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
        assert manifest["pid"] == 8888
        assert manifest["workspace_name"] == "2"

    # Toggle again -> resume into original window & clean up container
    resumed_res = engine.toggle_instance(frozen_res.instance)
    assert resumed_res.ok is True
    assert (8888, signal.SIGCONT) in sent_signals
    assert any("movetoworkspace 2,address:0x55a1" in " ".join(c) for c in hypr_calls)
    assert not archive.exists()
    assert engine.list_frozen_instances() == []


def test_oss_integrations_psi_pss_earlyoom_and_criu(tmp_path: Path) -> None:
    from ram_expander.system_info import ProcessInfo, group_processes_by_program, read_memory_pressure

    psi_file = tmp_path / "memory"
    psi_file.write_text(
        "some avg10=12.50 avg60=4.20 avg300=1.00 total=1000\n"
        "full avg10=2.10 avg60=0.80 avg300=0.20 total=200\n",
        encoding="utf-8",
    )
    psi = read_memory_pressure(psi_path=psi_file)
    assert psi.some_avg10 == 12.5
    assert psi.full_avg10 == 2.1

    procs = [
        ProcessInfo(101, "mike", "firefox", "firefox", "S", 3.0, 200 * 1024**2, 20 * 1024**2, 100),
        ProcessInfo(102, "mike", "firefox", "firefox", "S", 2.5, 150 * 1024**2, 10 * 1024**2, 95),
        ProcessInfo(201, "mike", "code", "code", "S", 1.0, 100 * 1024**2, 0, 50),
    ]
    groups = group_processes_by_program(procs, pss_lookup_fn=lambda pid: 120 * 1024**2 if pid in (101, 102) else 90 * 1024**2)
    assert groups[0].name == "firefox"
    assert groups[0].process_count == 2
    assert groups[0].pss_bytes == 240 * 1024**2
    assert groups[0].swap_bytes == 30 * 1024**2

    executed: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandResult:
        executed.append(cmd)
        return CommandResult(cmd=cmd, returncode=0)

    backend = RamExpanderBackend(
        runner=fake_runner,
        config_path=tmp_path / "cfg.json",
        which_fn=lambda name: f"/usr/bin/{name}",
    )
    early_cfg = tmp_path / "earlyoom"
    assert backend.configure_earlyoom(True, mem_percent=10, swap_percent=15, default_file=early_cfg).ok is True
    assert "-m 10 -s 15" in early_cfg.read_text(encoding="utf-8")
    assert ["systemctl", "enable", "--now", "earlyoom.service"] in executed

    assert backend.set_systemd_oomd(True).ok is True
    assert ["systemctl", "enable", "--now", "systemd-oomd.service"] in executed

    dump_dir = tmp_path / "criu_dump"
    assert backend.criu_dump_process(4210, str(dump_dir)).ok is True
    assert any(cmd[:2] == ["criu", "dump"] for cmd in executed)
    assert backend.criu_restore_process(str(dump_dir)).ok is True
    assert any(cmd[:2] == ["criu", "restore"] for cmd in executed)
