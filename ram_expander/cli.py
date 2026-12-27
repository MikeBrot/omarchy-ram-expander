"""Unified CLI entrypoint for Omarchy RAM Expander (GUI, Floating Widget, Waybar JSON, Status, Check)."""

from __future__ import annotations

import argparse
import json

from . import __app_name__, __version__
from .system_info import collect_snapshot, list_processes, read_runtime_stats
from .widget import print_waybar_json


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ram-expander",
        description=f"{__app_name__} v{__version__} — SSD, USB, zRAM & Taskmanager für Omarchy/Arch Linux",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--gui", action="store_true", help="Desktop-Manager öffnen (Standard)")
    mode.add_argument("--ram-manager", action="store_true", help="Direkt im Tab 'RAM-Manager (Container)' öffnen")
    mode.add_argument("--toggle-active-window", action="store_true", help="Aktives Hyprland-Fenster in Ruhemodus-Container einfrieren oder letztes wiederherstellen")
    mode.add_argument("--tasks", action="store_true", help="Desktop-Manager direkt im Tab 'Laufzeit & Taskmanager' öffnen")
    mode.add_argument("--tasks-json", action="store_true", help="Laufzeit & Top-Prozesse als JSON ausgeben")
    mode.add_argument("--widget", action="store_true", help="Kompaktes Floating Desktop-Widget öffnen")
    mode.add_argument("--waybar", action="store_true", help="Waybar/Quickshell Status-JSON ausgeben")
    mode.add_argument("--status", action="store_true", help="Vollständige Systemtelemetrie als JSON ausgeben")
    mode.add_argument("--check", action="store_true", help="Nicht-interaktiver Selbsttest")
    args = parser.parse_args(argv)

    if args.toggle_active_window:
        from .ram_manager import RamManagerEngine

        res = RamManagerEngine().toggle_active_hyprland_window()
        print(json.dumps({"ok": res.ok, "message": res.message, "details": res.details}, ensure_ascii=False))
        return 0 if res.ok else 1

    if args.waybar:
        return print_waybar_json()

    if args.tasks_json:
        payload = {
            "runtime": read_runtime_stats().to_dict(),
            "processes": [p.to_dict() for p in list_processes(limit=50, sort_by="ram")],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.status:
        data = collect_snapshot().to_dict()
        data["runtime"] = read_runtime_stats().to_dict()
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    if args.check:
        snap = collect_snapshot()
        rt = read_runtime_stats()
        print(
            json.dumps(
                {
                    "ok": True,
                    "app": __app_name__,
                    "version": __version__,
                    "ram_total_bytes": snap.memory.ram_total_bytes,
                    "swap_total_bytes": snap.memory.swap_total_bytes,
                    "storage_targets": len(snap.storage_targets),
                    "uptime_seconds": int(rt.uptime_seconds),
                    "total_tasks": rt.total_tasks,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.widget:
        from .widget import run_floating_widget

        return run_floating_widget()

    from .gui import run_gui

    if args.ram_manager:
        return run_gui(initial_tab="ram_manager")
    return run_gui(initial_tab="tasks" if args.tasks else "overview")


if __name__ == "__main__":
    raise SystemExit(main())
