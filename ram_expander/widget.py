"""Waybar/Quickshell statusbar JSON provider and compact floating desktop widget for Omarchy Linux."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

from . import __app_name__, __version__
from .backend import run_privileged_ctl
from .system_info import SystemSnapshot, collect_snapshot, format_bytes

PALETTE = {
    "bg": "#11111b",
    "panel": "#1e1e2e",
    "surface": "#313244",
    "fg": "#cdd6f4",
    "muted": "#a6adc8",
    "accent": "#89b4fa",
    "green": "#a6e3a1",
    "yellow": "#f9e2af",
    "red": "#f38ba8",
    "mauve": "#cba6f7",
}


def build_waybar_payload(snapshot: SystemSnapshot) -> dict[str, Any]:
    """Build a Waybar/Quickshell-compatible JSON object from a live SystemSnapshot."""
    mem = snapshot.memory
    ram_used_g = mem.ram_used_bytes / (1024 ** 3)
    ram_total_g = mem.ram_total_bytes / (1024 ** 3)
    swap_total_g = mem.swap_total_bytes / (1024 ** 3)
    eff_total_g = mem.effective_total_bytes / (1024 ** 3)
    eff_used_g = mem.effective_used_bytes / (1024 ** 3)

    zram_bytes = sum(s.size_bytes for s in snapshot.swaps if s.category == "zram")
    ssd_bytes = sum(s.size_bytes for s in snapshot.swaps if s.category == "ssd")
    usb_bytes = sum(s.size_bytes for s in snapshot.swaps if s.category == "usb")

    plus_part = f" (+{swap_total_g:.1f}G)" if swap_total_g >= 0.1 else ""
    text = f"󰍛 {eff_used_g:.1f}/{eff_total_g:.1f}G{plus_part}"

    pct = int(round(mem.effective_percent))
    if mem.ram_percent >= 90.0 or mem.effective_percent >= 88.0:
        css_class = "critical"
    elif mem.ram_percent >= 75.0 or mem.effective_percent >= 75.0:
        css_class = "warning"
    elif swap_total_g >= 0.1:
        css_class = "expanded"
    else:
        css_class = "normal"

    lines = [
        f"{__app_name__} v{__version__}",
        f"Physischer RAM: {ram_used_g:.2f} / {ram_total_g:.2f} GiB ({mem.ram_percent:.1f}%)",
        f"Effektiver RAM: {eff_used_g:.2f} / {eff_total_g:.2f} GiB ({mem.effective_percent:.1f}%)",
        "────────────────────────",
        f"zRAM:      {format_bytes(zram_bytes)}",
        f"SSD-Swap:  {format_bytes(ssd_bytes)}",
        f"USB-Swap:  {format_bytes(usb_bytes)}",
        f"Swappiness: {snapshot.vm_tuning.swappiness}",
        "────────────────────────",
        "Klick: RAM-Expander öffnen",
    ]
    return {
        "text": text,
        "alt": css_class,
        "tooltip": "\n".join(lines),
        "class": css_class,
        "percentage": pct,
    }


def print_waybar_json() -> int:
    """Print single-line Waybar JSON to stdout."""
    payload = build_waybar_payload(collect_snapshot())
    print(json.dumps(payload, ensure_ascii=False))
    return 0


class FloatingRamWidget:
    """Compact always-on-top floating desktop widget for Hyprland/Omarchy."""

    def __init__(self, root: Any) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self._tk = tk
        self._ttk = ttk
        self._messagebox = messagebox
        self.root = root
        self._drag_x = 0
        self._drag_y = 0
        self._usb_mountpoints: list[str] = []

        self.root.title("Omarchy RAM Widget")
        self.root.geometry("330x215+40+60")
        self.root.resizable(False, False)
        self.root.configure(bg=PALETTE["bg"])
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.94)
        except tk.TclError:
            pass

        self._configure_styles()
        self._build_ui()
        self._refresh()

    def _configure_styles(self) -> None:
        tk = self._tk
        ttk = self._ttk
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Widget.Horizontal.TProgressbar", troughcolor=PALETTE["surface"], background=PALETTE["accent"], thickness=10)
        style.configure("Swap.Horizontal.TProgressbar", troughcolor=PALETTE["surface"], background=PALETTE["mauve"], thickness=10)

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk
        outer = tk.Frame(self.root, bg=PALETTE["panel"], highlightbackground=PALETTE["surface"], highlightthickness=1)
        outer.pack(fill="both", expand=True, padx=4, pady=4)

        # Header bar (draggable)
        header = tk.Frame(outer, bg=PALETTE["bg"], height=30)
        header.pack(fill="x")
        header.bind("<ButtonPress-1>", self._start_drag)
        header.bind("<B1-Motion>", self._on_drag)

        title = tk.Label(
            header,
            text="  󰍛 RAM Expander",
            bg=PALETTE["bg"],
            fg=PALETTE["accent"],
            font=("Sans", 10, "bold"),
        )
        title.pack(side="left", pady=4)
        title.bind("<ButtonPress-1>", self._start_drag)
        title.bind("<B1-Motion>", self._on_drag)

        close_btn = tk.Button(
            header,
            text="✕",
            command=self.root.destroy,
            bg=PALETTE["bg"],
            fg=PALETTE["muted"],
            activebackground=PALETTE["red"],
            activeforeground=PALETTE["bg"],
            bd=0,
            padx=8,
            cursor="hand2",
        )
        close_btn.pack(side="right")

        body = tk.Frame(outer, bg=PALETTE["panel"], padx=12, pady=8)
        body.pack(fill="both", expand=True)

        self.lbl_effective = tk.Label(
            body,
            text="Effektiv: -- / -- GiB",
            bg=PALETTE["panel"],
            fg=PALETTE["fg"],
            font=("Sans", 11, "bold"),
            anchor="w",
        )
        self.lbl_effective.pack(fill="x")

        self.lbl_ram = tk.Label(body, text="RAM: --", bg=PALETTE["panel"], fg=PALETTE["muted"], font=("Sans", 9), anchor="w")
        self.lbl_ram.pack(fill="x", pady=(6, 2))
        self.bar_ram = ttk.Progressbar(body, style="Widget.Horizontal.TProgressbar", maximum=100)
        self.bar_ram.pack(fill="x")

        self.lbl_swap = tk.Label(body, text="Erweiterung: --", bg=PALETTE["panel"], fg=PALETTE["muted"], font=("Sans", 9), anchor="w")
        self.lbl_swap.pack(fill="x", pady=(6, 2))
        self.bar_swap = ttk.Progressbar(body, style="Swap.Horizontal.TProgressbar", maximum=100)
        self.bar_swap.pack(fill="x")

        self.lbl_badges = tk.Label(
            body,
            text="zRAM: 0 B · SSD: 0 B · USB: 0 B",
            bg=PALETTE["panel"],
            fg=PALETTE["green"],
            font=("Sans", 8),
            anchor="w",
        )
        self.lbl_badges.pack(fill="x", pady=(7, 6))

        btn_row = tk.Frame(body, bg=PALETTE["panel"])
        btn_row.pack(fill="x", side="bottom")

        tk.Button(
            btn_row,
            text="⚙ RAM",
            command=self._open_manager,
            bg=PALETTE["accent"],
            fg=PALETTE["bg"],
            activebackground="#74c7ec",
            bd=0,
            padx=7,
            pady=4,
            font=("Sans", 9, "bold"),
            cursor="hand2",
        ).pack(side="left")

        tk.Button(
            btn_row,
            text="󰍛 Container",
            command=self._open_ram_manager,
            bg=PALETTE["mauve"],
            fg=PALETTE["bg"],
            activebackground="#b4befe",
            bd=0,
            padx=7,
            pady=4,
            font=("Sans", 9, "bold"),
            cursor="hand2",
        ).pack(side="left", padx=(5, 0))

        tk.Button(
            btn_row,
            text="⏱ Tasks",
            command=self._open_tasks,
            bg=PALETTE["surface"],
            fg=PALETTE["fg"],
            activebackground=PALETTE["accent"],
            activeforeground=PALETTE["bg"],
            bd=0,
            padx=7,
            pady=4,
            font=("Sans", 9),
            cursor="hand2",
        ).pack(side="left", padx=(5, 0))

        self.btn_eject = tk.Button(
            btn_row,
            text="⏏ USB",
            command=self._quick_eject_usb,
            bg=PALETTE["surface"],
            fg=PALETTE["yellow"],
            activebackground=PALETTE["yellow"],
            activeforeground=PALETTE["bg"],
            bd=0,
            padx=7,
            pady=4,
            font=("Sans", 9),
            cursor="hand2",
            state="disabled",
        )
        self.btn_eject.pack(side="right")

    def _start_drag(self, event: Any) -> None:
        self._drag_x = event.x
        self._drag_y = event.y

    def _on_drag(self, event: Any) -> None:
        x = self.root.winfo_x() + event.x - self._drag_x
        y = self.root.winfo_y() + event.y - self._drag_y
        self.root.geometry(f"+{x}+{y}")

    def _open_manager(self) -> None:
        try:
            subprocess.Popen([sys.executable, "-m", "ram_expander.cli", "--gui"])
        except OSError as exc:
            self._messagebox.showerror("Fehler", f"Konnte Manager nicht starten: {exc}")

    def _open_ram_manager(self) -> None:
        try:
            subprocess.Popen([sys.executable, "-m", "ram_expander.cli", "--ram-manager"])
        except OSError as exc:
            self._messagebox.showerror("Fehler", f"Konnte RAM-Manager nicht starten: {exc}")

    def _open_tasks(self) -> None:
        try:
            subprocess.Popen([sys.executable, "-m", "ram_expander.cli", "--tasks"])
        except OSError as exc:
            self._messagebox.showerror("Fehler", f"Konnte Taskmanager nicht starten: {exc}")

    def _quick_eject_usb(self) -> None:
        if not self._usb_mountpoints:
            return
        mp = self._usb_mountpoints[0]
        if not self._messagebox.askyesno("USB sicher auswerfen", f"USB-RAM auf {mp} sicher deaktivieren und aushängen?"):
            return

        def worker() -> None:
            res = run_privileged_ctl(["eject-usb", "--mountpoint", mp])
            self.root.after(
                0,
                lambda: self._messagebox.showinfo("USB-Auswurf", res.message)
                if res.ok
                else self._messagebox.showerror("Fehler", res.message),
            )

        threading.Thread(target=worker, daemon=True).start()

    def _refresh(self) -> None:
        snap = collect_snapshot()
        mem = snap.memory

        self.lbl_effective.config(
            text=f"Effektiv: {format_bytes(mem.effective_used_bytes)} / {format_bytes(mem.effective_total_bytes)} ({mem.effective_percent:.0f}%)"
        )
        self.lbl_ram.config(
            text=f"Physischer RAM: {format_bytes(mem.ram_used_bytes)} / {format_bytes(mem.ram_total_bytes)} ({mem.ram_percent:.0f}%)"
        )
        self.bar_ram["value"] = mem.ram_percent

        self.lbl_swap.config(
            text=f"RAM-Erweiterung: {format_bytes(mem.swap_used_bytes)} / {format_bytes(mem.swap_total_bytes)} ({mem.swap_percent:.0f}%)"
        )
        self.bar_swap["value"] = mem.swap_percent

        zram_b = sum(s.size_bytes for s in snap.swaps if s.category == "zram")
        ssd_b = sum(s.size_bytes for s in snap.swaps if s.category == "ssd")
        usb_b = sum(s.size_bytes for s in snap.swaps if s.category == "usb")
        self.lbl_badges.config(text=f"zRAM: {format_bytes(zram_b)} · SSD: {format_bytes(ssd_b)} · USB: {format_bytes(usb_b)}")

        self._usb_mountpoints = [s.mountpoint for s in snap.swaps if s.category == "usb" and s.mountpoint]
        self.btn_eject.config(state="normal" if self._usb_mountpoints else "disabled")

        self.root.after(2000, self._refresh)


def run_floating_widget() -> int:
    """Launch the compact floating desktop widget."""
    import tkinter as tk

    root = tk.Tk(className="omarchy-ram-expander-widget")
    FloatingRamWidget(root)
    root.mainloop()
    return 0
