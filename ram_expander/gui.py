"""Modern Omarchy-themed Desktop GUI for managing SSD swap, USB swap, zRAM, VM tuning, boot persistence, and widgets."""

from __future__ import annotations

import datetime
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from . import __app_name__, __version__
from .backend import ActionResult, TUNING_PRESETS, renice_smart, run_privileged_ctl, send_signal_smart
from .ram_manager import RamManagerEngine, WindowInstance
from .system_info import (
    ProcessInfo,
    StorageTarget,
    SystemSnapshot,
    collect_snapshot,
    detect_oss_integrations,
    format_bytes,
    format_duration,
    group_processes_by_program,
    list_processes,
    read_memory_pressure,
    read_runtime_stats,
)

PALETTE = {
    "bg": "#11111b",
    "panel": "#181825",
    "card": "#1e1e2e",
    "surface": "#313244",
    "border": "#45475a",
    "fg": "#cdd6f4",
    "muted": "#a6adc8",
    "accent": "#89b4fa",
    "green": "#a6e3a1",
    "yellow": "#f9e2af",
    "red": "#f38ba8",
    "mauve": "#cba6f7",
}

WAYBAR_SNIPPET = """// In ~/.config/waybar/config.jsonc einfügen:
"custom/ram-expander": {
  "exec": "ram-expander --waybar",
  "return-type": "json",
  "interval": 3,
  "on-click": "ram-expander --gui",
  "on-click-right": "ram-expander --widget"
}"""

HYPRLAND_SNIPPET = """# In ~/.config/hypr/hyprland.conf (oder conf.d/ram-expander.conf):
windowrulev2 = float, class:^(omarchy-ram-expander-widget)$
windowrulev2 = pin, class:^(omarchy-ram-expander-widget)$
windowrulev2 = move 100%-350 48, class:^(omarchy-ram-expander-widget)$
windowrulev2 = noborder, class:^(omarchy-ram-expander-widget)$"""


class RamExpanderGUI:
    """Full desktop application for Omarchy Linux RAM expansion."""

    def __init__(self, root: tk.Tk, initial_tab: str = "overview") -> None:
        self.root = root
        self.snapshot: SystemSnapshot | None = None
        self.ram_manager = RamManagerEngine()
        self._ssd_targets: list[StorageTarget] = []
        self._usb_targets: list[StorageTarget] = []
        self._processes: list[ProcessInfo] = []
        self._window_instances: list[WindowInstance] = []
        self._task_sort_by = "ram"
        self._busy = False

        self._configure_window()
        self._configure_styles()
        self._build_layout()
        if initial_tab == "tasks":
            self.notebook.select(self.tab_tasks)
        elif initial_tab == "ram_manager":
            self.notebook.select(self.tab_ram_manager)
        self._log("Omarchy RAM Expander gestartet. Lade Live-Systemtelemetrie, Taskmanager & RAM-Manager...")
        self._refresh_snapshot()
        self.root.after(2500, self._periodic_refresh)

    def _configure_window(self) -> None:
        self.root.title(f"{__app_name__} v{__version__} — SSD · USB · zRAM")
        self.root.geometry("1040x760")
        self.root.minsize(900, 650)
        self.root.configure(bg=PALETTE["bg"])

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=PALETTE["bg"], foreground=PALETTE["fg"], font=("Sans", 10))
        style.configure("TFrame", background=PALETTE["bg"])
        style.configure("Panel.TFrame", background=PALETTE["panel"])
        style.configure("Card.TFrame", background=PALETTE["card"])
        style.configure("TLabel", background=PALETTE["bg"], foreground=PALETTE["fg"])
        style.configure("Panel.TLabel", background=PALETTE["panel"], foreground=PALETTE["fg"])
        style.configure("Card.TLabel", background=PALETTE["card"], foreground=PALETTE["fg"])
        style.configure("Muted.TLabel", background=PALETTE["card"], foreground=PALETTE["muted"], font=("Sans", 9))
        style.configure("CardTitle.TLabel", background=PALETTE["card"], foreground=PALETTE["accent"], font=("Sans", 10, "bold"))
        style.configure("Metric.TLabel", background=PALETTE["card"], foreground=PALETTE["fg"], font=("Sans", 13, "bold"))

        style.configure("TNotebook", background=PALETTE["bg"], borderwidth=0)
        style.configure("TNotebook.Tab", background=PALETTE["card"], foreground=PALETTE["muted"], padding=(14, 8), font=("Sans", 10, "bold"))
        style.map(
            "TNotebook.Tab",
            background=[("selected", PALETTE["surface"])],
            foreground=[("selected", PALETTE["accent"])],
        )

        style.configure("TButton", background=PALETTE["surface"], foreground=PALETTE["fg"], padding=(10, 6), borderwidth=0)
        style.map("TButton", background=[("active", PALETTE["border"])])
        style.configure("Accent.TButton", background=PALETTE["accent"], foreground=PALETTE["bg"], font=("Sans", 10, "bold"), padding=(12, 7))
        style.map("Accent.TButton", background=[("active", "#74c7ec")])
        style.configure("Danger.TButton", background=PALETTE["red"], foreground=PALETTE["bg"], font=("Sans", 10, "bold"), padding=(12, 7))
        style.map("Danger.TButton", background=[("active", "#eba0ac")])
        style.configure("Warn.TButton", background=PALETTE["yellow"], foreground=PALETTE["bg"], font=("Sans", 10, "bold"), padding=(12, 7))

        style.configure("Ram.Horizontal.TProgressbar", troughcolor=PALETTE["surface"], background=PALETTE["accent"], thickness=12)
        style.configure("Swap.Horizontal.TProgressbar", troughcolor=PALETTE["surface"], background=PALETTE["mauve"], thickness=12)

        style.configure(
            "Treeview",
            background=PALETTE["card"],
            foreground=PALETTE["fg"],
            fieldbackground=PALETTE["card"],
            rowheight=28,
            borderwidth=0,
        )
        style.configure("Treeview.Heading", background=PALETTE["surface"], foreground=PALETTE["accent"], font=("Sans", 9, "bold"))
        style.map("Treeview", background=[("selected", PALETTE["surface"])], foreground=[("selected", PALETTE["fg"])])

    def _build_layout(self) -> None:
        # Top Header & Live Telemetry Cards
        top = tk.Frame(self.root, bg=PALETTE["panel"], padx=16, pady=12)
        top.pack(fill="x")

        title_row = tk.Frame(top, bg=PALETTE["panel"])
        title_row.pack(fill="x")
        tk.Label(
            title_row,
            text=f"󰍛  {__app_name__} v{__version__}",
            bg=PALETTE["panel"],
            fg=PALETTE["accent"],
            font=("Sans", 15, "bold"),
        ).pack(side="left")

        self.lbl_os_badge = tk.Label(
            title_row,
            text="Linux",
            bg=PALETTE["surface"],
            fg=PALETTE["green"],
            font=("Sans", 9, "bold"),
            padx=10,
            pady=3,
        )
        self.lbl_os_badge.pack(side="left", padx=(12, 0))

        ttk.Button(title_row, text="Floating Widget", command=self._launch_widget).pack(side="right", padx=(6, 0))
        ttk.Button(title_row, text="↻ Aktualisieren", command=self._refresh_snapshot).pack(side="right")

        # 4 Metric Cards
        cards = tk.Frame(top, bg=PALETTE["panel"])
        cards.pack(fill="x", pady=(12, 8))
        for idx in range(4):
            cards.columnconfigure(idx, weight=1, uniform="cards")

        self.card_ram_val = self._make_metric_card(cards, 0, "Physischer RAM", "--")
        self.card_zram_val = self._make_metric_card(cards, 1, "zRAM (Komprimiert)", "--")
        self.card_disk_val = self._make_metric_card(cards, 2, "SSD + USB Erweiterung", "--")
        self.card_eff_val = self._make_metric_card(cards, 3, "Effektiver Gesamt-RAM", "--", accent=PALETTE["green"])

        # Dual Progress Bars
        bars = tk.Frame(top, bg=PALETTE["panel"])
        bars.pack(fill="x", pady=(4, 0))
        bars.columnconfigure(0, weight=1)
        bars.columnconfigure(1, weight=1)

        left_bar = tk.Frame(bars, bg=PALETTE["panel"])
        left_bar.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.lbl_ram_bar = tk.Label(left_bar, text="Physischer RAM: --", bg=PALETTE["panel"], fg=PALETTE["muted"], font=("Sans", 9), anchor="w")
        self.lbl_ram_bar.pack(fill="x")
        self.bar_ram = ttk.Progressbar(left_bar, style="Ram.Horizontal.TProgressbar", maximum=100)
        self.bar_ram.pack(fill="x", pady=(2, 0))

        right_bar = tk.Frame(bars, bg=PALETTE["panel"])
        right_bar.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self.lbl_swap_bar = tk.Label(right_bar, text="Swap / RAM-Erweiterung: --", bg=PALETTE["panel"], fg=PALETTE["muted"], font=("Sans", 9), anchor="w")
        self.lbl_swap_bar.pack(fill="x")
        self.bar_swap = ttk.Progressbar(right_bar, style="Swap.Horizontal.TProgressbar", maximum=100)
        self.bar_swap.pack(fill="x", pady=(2, 0))

        # Main Notebook
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(10, 6))

        self.tab_overview = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_ram_manager = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_tasks = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_ssd = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_usb = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_zram = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)
        self.tab_tuning = ttk.Frame(self.notebook, style="Panel.TFrame", padding=14)

        self.notebook.add(self.tab_overview, text="  Übersicht & Aktiv  ")
        self.notebook.add(self.tab_ram_manager, text="  RAM-Manager (Container)  ")
        self.notebook.add(self.tab_tasks, text="  Laufzeit & Taskmanager  ")
        self.notebook.add(self.tab_ssd, text="  SSD-Erweiterung  ")
        self.notebook.add(self.tab_usb, text="  USB-Speicher  ")
        self.notebook.add(self.tab_zram, text="  zRAM-Kompression  ")
        self.notebook.add(self.tab_tuning, text="  Tuning, Boot & Widget  ")

        self._build_overview_tab()
        self._build_ram_manager_tab()
        self._build_tasks_tab()
        self._build_ssd_tab()
        self._build_usb_tab()
        self._build_zram_tab()
        self._build_tuning_tab()

        # Bottom Live Activity Log
        log_frame = tk.Frame(self.root, bg=PALETTE["panel"], padx=14, pady=8)
        log_frame.pack(fill="x", padx=14, pady=(0, 12))
        tk.Label(log_frame, text="Aktivitätsprotokoll", bg=PALETTE["panel"], fg=PALETTE["muted"], font=("Sans", 9, "bold"), anchor="w").pack(fill="x")
        self.log_text = tk.Text(
            log_frame,
            height=5,
            bg=PALETTE["bg"],
            fg=PALETTE["fg"],
            insertbackground=PALETTE["fg"],
            font=("Monospace", 9),
            bd=0,
            padx=8,
            pady=6,
            state="disabled",
        )
        self.log_text.pack(fill="x", pady=(4, 0))

    def _make_metric_card(self, parent: tk.Widget, col: int, title: str, value: str, accent: str | None = None) -> tk.Label:
        card = tk.Frame(parent, bg=PALETTE["card"], padx=12, pady=10, highlightbackground=PALETTE["surface"], highlightthickness=1)
        card.grid(row=0, column=col, sticky="ew", padx=5)
        tk.Label(card, text=title, bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 9)).pack(anchor="w")
        val_lbl = tk.Label(card, text=value, bg=PALETTE["card"], fg=accent or PALETTE["fg"], font=("Sans", 13, "bold"))
        val_lbl.pack(anchor="w", pady=(4, 0))
        return val_lbl

    # ------------------------------------------------------------------
    # Tab 1: Overview
    # ------------------------------------------------------------------
    def _build_overview_tab(self) -> None:
        tk.Label(
            self.tab_overview,
            text="Aktive RAM-Erweiterungen (höhere Priorität wird vom Linux-Kernel zuerst genutzt)",
            bg=PALETTE["panel"],
            fg=PALETTE["muted"],
            font=("Sans", 10),
        ).pack(anchor="w", pady=(0, 8))

        cols = ("path", "category", "size", "used", "priority")
        self.swap_tree = ttk.Treeview(self.tab_overview, columns=cols, show="headings", height=9)
        self.swap_tree.heading("path", text="Gerät / Swapfile")
        self.swap_tree.heading("category", text="Typ")
        self.swap_tree.heading("size", text="Größe")
        self.swap_tree.heading("used", text="Genutzt")
        self.swap_tree.heading("priority", text="Priorität")
        self.swap_tree.column("path", width=360)
        self.swap_tree.column("category", width=110, anchor="center")
        self.swap_tree.column("size", width=120, anchor="e")
        self.swap_tree.column("used", width=140, anchor="e")
        self.swap_tree.column("priority", width=90, anchor="center")
        self.swap_tree.pack(fill="both", expand=True)

        actions = tk.Frame(self.tab_overview, bg=PALETTE["panel"])
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="Ausgewählten Swap deaktivieren & entfernen", style="Danger.TButton", command=self._remove_selected_swap).pack(side="left")
        ttk.Button(actions, text="Floating Desktop-Widget starten", style="Accent.TButton", command=self._launch_widget).pack(side="right")

    # ------------------------------------------------------------------
    # Tab 2: RAM-Manager (App-Ruhemodus & Snapshot-Container)
    # ------------------------------------------------------------------
    def _draw_ram_chip(self, canvas: tk.Canvas, state: str = "active") -> None:
        """Draw a crisp DDR RAM-module icon (PCB + 4 IC chips + gold pins + status LED)."""
        canvas.delete("all")
        pcb_color = {
            "active": "#1e66f5",
            "frozen": "#cba6f7",
            "disabled": "#45475a",
        }.get(state, "#1e66f5")
        led_color = {
            "active": "#a6e3a1",
            "frozen": "#f9e2af",
            "disabled": "#6c7086",
        }.get(state, "#a6e3a1")

        # PCB board with side notches
        canvas.create_rectangle(6, 8, 74, 34, fill=pcb_color, outline="#cdd6f4", width=1)
        canvas.create_rectangle(4, 18, 9, 24, fill=PALETTE["card"], outline="")
        canvas.create_rectangle(71, 18, 76, 24, fill=PALETTE["card"], outline="")

        # 4 black IC memory chips
        for x in (13, 27, 43, 57):
            canvas.create_rectangle(x, 13, x + 10, 27, fill="#11111b", outline="#585b70", width=1)

        # Gold edge connector pins + center notch
        for x in range(10, 70, 4):
            if 36 <= x <= 42:
                continue
            canvas.create_rectangle(x, 34, x + 2, 41, fill="#f9e2af", outline="")

        # Status LED indicator
        canvas.create_oval(66, 10, 71, 15, fill=led_color, outline="")

    def _build_ram_manager_tab(self) -> None:
        # Top Control Card with Master Switch & Interactive RAM-Module Icon Button
        top_card = tk.Frame(self.tab_ram_manager, bg=PALETTE["card"], padx=14, pady=10, highlightbackground=PALETTE["surface"], highlightthickness=1)
        top_card.pack(fill="x", pady=(0, 10))

        # Left: Clickable RAM-Baustein-Symbol
        chip_wrap = tk.Frame(top_card, bg=PALETTE["card"])
        chip_wrap.pack(side="left", padx=(0, 14))
        self.ram_chip_canvas = tk.Canvas(chip_wrap, width=80, height=46, bg=PALETTE["card"], highlightthickness=0, cursor="hand2")
        self.ram_chip_canvas.pack()
        self.ram_chip_canvas.bind("<Button-1>", lambda _e: self._toggle_selected_window_ram())
        self._draw_ram_chip(self.ram_chip_canvas, "active" if self.ram_manager.enabled else "disabled")
        tk.Label(chip_wrap, text="Klick: Ruhemodus", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 8)).pack()

        # Center: Title, Master Toggle & Description
        mid = tk.Frame(top_card, bg=PALETTE["card"])
        mid.pack(side="left", fill="x", expand=True)

        hdr = tk.Frame(mid, bg=PALETTE["card"])
        hdr.pack(fill="x")
        tk.Label(
            hdr,
            text="RAM-Manager — Fenster-Ruhemodus & Snapshot-Container",
            bg=PALETTE["card"],
            fg=PALETTE["accent"],
            font=("Sans", 11, "bold"),
        ).pack(side="left")

        self.rm_enabled_var = tk.BooleanVar(value=self.ram_manager.enabled)
        tk.Checkbutton(
            hdr,
            text="RAM-Manager EIN",
            variable=self.rm_enabled_var,
            command=self._on_ram_manager_toggle,
            bg=PALETTE["card"],
            fg=PALETTE["green"],
            selectcolor=PALETTE["surface"],
            activebackground=PALETTE["card"],
            activeforeground=PALETTE["green"],
            font=("Sans", 10, "bold"),
            cursor="hand2",
        ).pack(side="right")

        tk.Label(
            mid,
            text=(
                "Wähle ein offenes Fenster und klicke auf das RAM-Baustein-Symbol (oder Doppelklick): "
                "Die Anwendung wird pausiert, ihr RAM ausgelagert und ein Snapshot-Container (.ramcontainer.tar.gz) gespeichert. "
                "Nochmaliges Drücken lädt sie direkt zurück ins Fenster!"
            ),
            bg=PALETTE["card"],
            fg=PALETTE["muted"],
            wraplength=760,
            justify="left",
            font=("Sans", 9),
        ).pack(anchor="w", pady=(4, 0))

        # Window / Container Table
        table_wrap = tk.Frame(self.tab_ram_manager, bg=PALETTE["panel"])
        table_wrap.pack(fill="both", expand=True)

        cols = ("status", "pid", "title", "workspace", "ram", "swap", "container")
        self.rm_tree = ttk.Treeview(table_wrap, columns=cols, show="headings", height=9)
        self.rm_tree.heading("status", text="Status")
        self.rm_tree.heading("pid", text="PID")
        self.rm_tree.heading("title", text="Fenster / Anwendung")
        self.rm_tree.heading("workspace", text="Workspace")
        self.rm_tree.heading("ram", text="RAM")
        self.rm_tree.heading("swap", text="Swap")
        self.rm_tree.heading("container", text="Snapshot-Container")

        self.rm_tree.column("status", width=115, anchor="center")
        self.rm_tree.column("pid", width=66, anchor="e")
        self.rm_tree.column("title", width=255, anchor="w")
        self.rm_tree.column("workspace", width=85, anchor="center")
        self.rm_tree.column("ram", width=90, anchor="e")
        self.rm_tree.column("swap", width=85, anchor="e")
        self.rm_tree.column("container", width=210, anchor="w")

        rm_scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.rm_tree.yview)
        self.rm_tree.configure(yscrollcommand=rm_scroll.set)
        self.rm_tree.pack(side="left", fill="both", expand=True)
        rm_scroll.pack(side="right", fill="y")

        self.rm_tree.bind("<Double-1>", lambda _e: self._toggle_selected_window_ram())
        self.rm_tree.bind("<<TreeviewSelect>>", lambda _e: self._sync_ram_chip_icon())

        # Bottom Action Row
        act = tk.Frame(self.tab_ram_manager, bg=PALETTE["panel"])
        act.pack(fill="x", pady=(10, 0))

        self.btn_rm_toggle = ttk.Button(
            act,
            text="󰍛  Ruhemodus / Wiederherstellen (RAM-Baustein)",
            style="Accent.TButton",
            command=self._toggle_selected_window_ram,
        )
        self.btn_rm_toggle.pack(side="left")

        ttk.Button(act, text="Alle Container aufwecken", command=self._resume_all_containers).pack(side="left", padx=(8, 0))
        ttk.Button(act, text="↻ Fenster scannen", command=self._refresh_ram_manager).pack(side="right")

    # ------------------------------------------------------------------
    # Tab 3: Runtime & Taskmanager (Laufzeit / Prozesse)
    # ------------------------------------------------------------------
    def _build_tasks_tab(self) -> None:
        # Runtime Summary Strip
        rt_bar = tk.Frame(self.tab_tasks, bg=PALETTE["card"], padx=12, pady=8, highlightbackground=PALETTE["surface"], highlightthickness=1)
        rt_bar.pack(fill="x", pady=(0, 8))

        self.lbl_runtime_info = tk.Label(
            rt_bar,
            text="System-Laufzeit: -- · Load: -- · CPU-Kerne: -- · Prozesse: --",
            bg=PALETTE["card"],
            fg=PALETTE["accent"],
            font=("Sans", 10, "bold"),
            anchor="w",
        )
        self.lbl_runtime_info.pack(side="left", fill="x", expand=True)

        ttk.Button(rt_bar, text="🧹 Linux-Caches leeren", command=self._drop_caches).pack(side="right")
        ttk.Button(rt_bar, text="📊 btop", command=self._launch_btop).pack(side="right", padx=(0, 6))

        # Filter & Sort Controls
        ctrl = tk.Frame(self.tab_tasks, bg=PALETTE["panel"])
        ctrl.pack(fill="x", pady=(0, 6))

        tk.Label(ctrl, text="Filter:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side="left")
        self.task_filter_var = tk.StringVar()
        self.task_filter_var.trace_add("write", lambda *_: self._render_task_rows())
        tk.Entry(
            ctrl,
            textvariable=self.task_filter_var,
            bg=PALETTE["surface"],
            fg=PALETTE["fg"],
            insertbackground=PALETTE["fg"],
            bd=0,
            width=24,
        ).pack(side="left", padx=(6, 12), ipady=4)

        tk.Label(ctrl, text="Sortierung:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side="left")
        self.task_sort_var = tk.StringVar(value="RAM ↓")
        sort_combo = ttk.Combobox(
            ctrl,
            textvariable=self.task_sort_var,
            values=("RAM ↓", "Swap ↓", "CPU % ↓", "Laufzeit ↓", "Name A–Z", "PID ↑"),
            state="readonly",
            width=12,
        )
        sort_combo.pack(side="left", padx=(6, 10))
        sort_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_sort_combo())

        self.task_group_pss_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            ctrl,
            text="Nach Programm gruppieren (PSS / ps_mem)",
            variable=self.task_group_pss_var,
            command=self._render_task_rows,
            bg=PALETTE["panel"],
            fg=PALETTE["green"],
            selectcolor=PALETTE["surface"],
            activebackground=PALETTE["panel"],
            activeforeground=PALETTE["green"],
            cursor="hand2",
        ).pack(side="left", padx=(6, 0))

        ttk.Button(ctrl, text="↻ Prozesse laden", command=self._refresh_tasks).pack(side="right")

        # Process Table
        table_wrap = tk.Frame(self.tab_tasks, bg=PALETTE["panel"])
        table_wrap.pack(fill="both", expand=True)

        cols = ("pid", "name", "user", "cpu", "ram", "swap", "runtime", "nice", "state")
        self.task_tree = ttk.Treeview(table_wrap, columns=cols, show="headings", height=10)
        headings = [
            ("pid", "PID", 66, "e", "pid"),
            ("name", "Prozess / Befehl", 230, "w", "name"),
            ("user", "Benutzer", 95, "w", "name"),
            ("cpu", "CPU %", 68, "e", "cpu"),
            ("ram", "RAM", 95, "e", "ram"),
            ("swap", "Swap (Erw.)", 95, "e", "swap"),
            ("runtime", "Laufzeit", 105, "e", "runtime"),
            ("nice", "Nice", 52, "center", "pid"),
            ("state", "Status", 90, "center", "name"),
        ]
        for col_id, text, width, anchor, sort_key in headings:
            self.task_tree.heading(col_id, text=text, command=lambda sk=sort_key: self._set_task_sort(sk))
            self.task_tree.column(col_id, width=width, anchor=anchor)

        y_scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.task_tree.yview)
        self.task_tree.configure(yscrollcommand=y_scroll.set)
        self.task_tree.pack(side="left", fill="both", expand=True)
        y_scroll.pack(side="right", fill="y")

        # Process Actions
        act = tk.Frame(self.tab_tasks, bg=PALETTE["panel"])
        act.pack(fill="x", pady=(8, 0))

        ttk.Button(act, text="Beenden (TERM)", style="Warn.TButton", command=lambda: self._signal_selected_task("TERM")).pack(side="left")
        ttk.Button(act, text="Sofort beenden (KILL)", style="Danger.TButton", command=lambda: self._signal_selected_task("KILL")).pack(side="left", padx=(6, 0))
        ttk.Button(act, text="⏸ Pausieren", command=lambda: self._signal_selected_task("STOP")).pack(side="left", padx=(10, 0))
        ttk.Button(act, text="▶ Fortsetzen", command=lambda: self._signal_selected_task("CONT")).pack(side="left", padx=(6, 0))

        ttk.Button(act, text="Nice +10 (Niedrig)", command=lambda: self._renice_selected_task(10)).pack(side="right", padx=(6, 0))
        ttk.Button(act, text="Nice 0 (Normal)", command=lambda: self._renice_selected_task(0)).pack(side="right", padx=(6, 0))
        ttk.Button(act, text="Nice -5 (Hoch)", command=lambda: self._renice_selected_task(-5)).pack(side="right")

    # ------------------------------------------------------------------
    # Tab 2: SSD Swapfile
    # ------------------------------------------------------------------
    def _build_ssd_tab(self) -> None:
        card = tk.Frame(self.tab_ssd, bg=PALETTE["card"], padx=16, pady=16)
        card.pack(fill="both", expand=True)

        tk.Label(card, text="SSD-Speicher als erweiterten RAM (Swapfile)", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 12, "bold")).pack(anchor="w")
        tk.Label(
            card,
            text="Auf Omarchy Linux (Btrfs + Snapper) wird automatisch ein Btrfs-sicheres NOCOW-Subvolume (/swap) verwendet, damit Snapshots nicht blockiert werden.",
            bg=PALETTE["card"],
            fg=PALETTE["muted"],
            wraplength=860,
            justify="left",
        ).pack(anchor="w", pady=(4, 14))

        row1 = tk.Frame(card, bg=PALETTE["card"])
        row1.pack(fill="x", pady=6)
        tk.Label(row1, text="SSD-Ziel / Partition:", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.ssd_target_var = tk.StringVar()
        self.ssd_combo = ttk.Combobox(row1, textvariable=self.ssd_target_var, state="readonly", width=55)
        self.ssd_combo.pack(side="left", fill="x", expand=True)
        self.ssd_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_ssd_path_preview())

        row2 = tk.Frame(card, bg=PALETTE["card"])
        row2.pack(fill="x", pady=6)
        tk.Label(row2, text="Zielverzeichnis:", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.ssd_dir_var = tk.StringVar(value="/swap")
        tk.Entry(row2, textvariable=self.ssd_dir_var, bg=PALETTE["surface"], fg=PALETTE["fg"], insertbackground=PALETTE["fg"], bd=0).pack(side="left", fill="x", expand=True, ipady=5)

        row3 = tk.Frame(card, bg=PALETTE["card"])
        row3.pack(fill="x", pady=10)
        tk.Label(row3, text="Erweiterungs-Größe (GiB):", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.ssd_size_gb = tk.DoubleVar(value=4.0)
        self.lbl_ssd_size = tk.Label(row3, text="4.0 GiB (4096 MiB)", bg=PALETTE["card"], fg=PALETTE["green"], font=("Sans", 10, "bold"), width=20, anchor="e")
        self.lbl_ssd_size.pack(side="right")
        tk.Scale(
            row3,
            from_=1,
            to=32,
            resolution=1,
            orient="horizontal",
            variable=self.ssd_size_gb,
            command=lambda v: self.lbl_ssd_size.config(text=f"{float(v):.0f} GiB ({int(float(v) * 1024)} MiB)"),
            bg=PALETTE["card"],
            fg=PALETTE["fg"],
            troughcolor=PALETTE["surface"],
            highlightthickness=0,
            showvalue=False,
        ).pack(side="left", fill="x", expand=True, padx=8)

        row4 = tk.Frame(card, bg=PALETTE["card"])
        row4.pack(fill="x", pady=6)
        tk.Label(row4, text="Priorität (Empfohlen: 50):", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.ssd_prio_var = tk.IntVar(value=50)
        tk.Spinbox(row4, from_=1, to=99, textvariable=self.ssd_prio_var, width=8, bg=PALETTE["surface"], fg=PALETTE["fg"], bd=0).pack(side="left")

        self.ssd_persist_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            row4,
            text="Für Auto-Start beim Booten speichern",
            variable=self.ssd_persist_var,
            bg=PALETTE["card"],
            fg=PALETTE["fg"],
            selectcolor=PALETTE["surface"],
            activebackground=PALETTE["card"],
            activeforeground=PALETTE["fg"],
        ).pack(side="left", padx=(24, 0))

        self.lbl_ssd_fs_badge = tk.Label(card, text="", bg=PALETTE["card"], fg=PALETTE["yellow"], font=("Sans", 9))
        self.lbl_ssd_fs_badge.pack(anchor="w", pady=(8, 12))

        btns = tk.Frame(card, bg=PALETTE["card"])
        btns.pack(fill="x", pady=(8, 0))
        ttk.Button(btns, text="SSD-RAM erstellen & aktivieren", style="Accent.TButton", command=self._create_ssd_swap).pack(side="left")

    # ------------------------------------------------------------------
    # Tab 3: USB Swapfile + Safe Eject
    # ------------------------------------------------------------------
    def _build_usb_tab(self) -> None:
        card = tk.Frame(self.tab_usb, bg=PALETTE["card"], padx=16, pady=16)
        card.pack(fill="both", expand=True)

        tk.Label(card, text="USB-Stick / externe Festplatte als RAM-Erweiterung", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 12, "bold")).pack(anchor="w")
        tk.Label(
            card,
            text="WICHTIG: Ziehe einen als RAM aktiven USB-Stick NIEMALS einfach ab! Nutze immer zuerst den Button 'USB sicher auswerfen', damit alle Daten sauber zurück in den RAM/SSD geschrieben werden.",
            bg=PALETTE["card"],
            fg=PALETTE["yellow"],
            wraplength=860,
            justify="left",
        ).pack(anchor="w", pady=(4, 14))

        row1 = tk.Frame(card, bg=PALETTE["card"])
        row1.pack(fill="x", pady=6)
        tk.Label(row1, text="Erkannter USB-Speicher:", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.usb_target_var = tk.StringVar()
        self.usb_combo = ttk.Combobox(row1, textvariable=self.usb_target_var, state="readonly", width=50)
        self.usb_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(row1, text="↻ USB scannen", command=self._refresh_snapshot).pack(side="left", padx=(8, 0))

        row2 = tk.Frame(card, bg=PALETTE["card"])
        row2.pack(fill="x", pady=10)
        tk.Label(row2, text="USB-RAM Größe (GiB):", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.usb_size_gb = tk.DoubleVar(value=4.0)
        self.lbl_usb_size = tk.Label(row2, text="4 GiB (4096 MiB)", bg=PALETTE["card"], fg=PALETTE["green"], font=("Sans", 10, "bold"), width=20, anchor="e")
        self.lbl_usb_size.pack(side="right")
        tk.Scale(
            row2,
            from_=1,
            to=32,
            resolution=1,
            orient="horizontal",
            variable=self.usb_size_gb,
            command=lambda v: self.lbl_usb_size.config(text=f"{float(v):.0f} GiB ({int(float(v) * 1024)} MiB)"),
            bg=PALETTE["card"],
            fg=PALETTE["fg"],
            troughcolor=PALETTE["surface"],
            highlightthickness=0,
            showvalue=False,
        ).pack(side="left", fill="x", expand=True, padx=8)

        row3 = tk.Frame(card, bg=PALETTE["card"])
        row3.pack(fill="x", pady=6)
        tk.Label(row3, text="Priorität (Empfohlen: 10):", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.usb_prio_var = tk.IntVar(value=10)
        tk.Spinbox(row3, from_=1, to=50, textvariable=self.usb_prio_var, width=8, bg=PALETTE["surface"], fg=PALETTE["fg"], bd=0).pack(side="left")
        tk.Label(row3, text="Niedrigere Priorität als zRAM (100) & SSD (50) — wird nur bei Bedarf genutzt.", bg=PALETTE["card"], fg=PALETTE["muted"]).pack(side="left", padx=(16, 0))

        self.lbl_usb_info = tk.Label(card, text="Kein USB-Laufwerk eingehängt.", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 9))
        self.lbl_usb_info.pack(anchor="w", pady=(10, 14))

        btns = tk.Frame(card, bg=PALETTE["card"])
        btns.pack(fill="x")
        ttk.Button(btns, text="USB-RAM erstellen & aktivieren", style="Accent.TButton", command=self._create_usb_swap).pack(side="left")
        ttk.Button(btns, text="⏏ USB sicher auswerfen (Swapoff + Unmount)", style="Warn.TButton", command=self._eject_selected_usb).pack(side="right")

    # ------------------------------------------------------------------
    # Tab 4: zRAM Compression
    # ------------------------------------------------------------------
    def _build_zram_tab(self) -> None:
        card = tk.Frame(self.tab_zram, bg=PALETTE["card"], padx=16, pady=16)
        card.pack(fill="both", expand=True)

        tk.Label(card, text="zRAM — Komprimierter Hochgeschwindigkeits-RAM", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 12, "bold")).pack(anchor="w")
        tk.Label(
            card,
            text="zRAM komprimiert Daten direkt im Arbeitsspeicher (bis zu 3× mehr Kapazität bei ~100× höherer Geschwindigkeit als SSD/USB). Ideal als Stufe 1 (Priorität 100) vor SSD- und USB-Swap.",
            bg=PALETTE["card"],
            fg=PALETTE["muted"],
            wraplength=860,
            justify="left",
        ).pack(anchor="w", pady=(4, 14))

        self.lbl_zram_live = tk.Label(card, text="Status: zRAM derzeit nicht aktiv.", bg=PALETTE["surface"], fg=PALETTE["fg"], padx=12, pady=8, anchor="w")
        self.lbl_zram_live.pack(fill="x", pady=(0, 14))

        row1 = tk.Frame(card, bg=PALETTE["card"])
        row1.pack(fill="x", pady=8)
        tk.Label(row1, text="zRAM Größe (GiB):", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.zram_size_gb = tk.DoubleVar(value=4.0)
        self.lbl_zram_size = tk.Label(row1, text="4 GiB (4096 MiB)", bg=PALETTE["card"], fg=PALETTE["green"], font=("Sans", 10, "bold"), width=20, anchor="e")
        self.lbl_zram_size.pack(side="right")
        tk.Scale(
            row1,
            from_=1,
            to=16,
            resolution=1,
            orient="horizontal",
            variable=self.zram_size_gb,
            command=lambda v: self.lbl_zram_size.config(text=f"{float(v):.0f} GiB ({int(float(v) * 1024)} MiB)"),
            bg=PALETTE["card"],
            fg=PALETTE["fg"],
            troughcolor=PALETTE["surface"],
            highlightthickness=0,
            showvalue=False,
        ).pack(side="left", fill="x", expand=True, padx=8)

        row2 = tk.Frame(card, bg=PALETTE["card"])
        row2.pack(fill="x", pady=6)
        tk.Label(row2, text="Kompressions-Algorithmus:", bg=PALETTE["card"], fg=PALETTE["fg"], width=22, anchor="w").pack(side="left")
        self.zram_algo_var = tk.StringVar(value="zstd")
        ttk.Combobox(row2, textvariable=self.zram_algo_var, values=("zstd", "lz4", "lzo-rle", "lzo"), state="readonly", width=16).pack(side="left")
        tk.Label(row2, text="Priorität:", bg=PALETTE["card"], fg=PALETTE["fg"]).pack(side="left", padx=(24, 8))
        self.zram_prio_var = tk.IntVar(value=100)
        tk.Spinbox(row2, from_=50, to=200, textvariable=self.zram_prio_var, width=8, bg=PALETTE["surface"], fg=PALETTE["fg"], bd=0).pack(side="left")

        btns = tk.Frame(card, bg=PALETTE["card"])
        btns.pack(fill="x", pady=(18, 0))
        ttk.Button(btns, text="zRAM aktivieren / Größe anpassen", style="Accent.TButton", command=self._enable_zram).pack(side="left")
        ttk.Button(btns, text="zRAM deaktivieren", style="Danger.TButton", command=self._disable_zram).pack(side="left", padx=(10, 0))

    # ------------------------------------------------------------------
    # Tab 5: Tuning, Boot Autostart & Widget Integration
    # ------------------------------------------------------------------
    def _build_tuning_tab(self) -> None:
        container = tk.Frame(self.tab_tuning, bg=PALETTE["panel"])
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.columnconfigure(1, weight=1)

        # Left: VM Tuning + Boot Service
        left = tk.Frame(container, bg=PALETTE["card"], padx=14, pady=14)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        tk.Label(left, text="Kernel VM-Tuning", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 11, "bold")).pack(anchor="w")
        preset_row = tk.Frame(left, bg=PALETTE["card"])
        preset_row.pack(fill="x", pady=(8, 10))
        for key, info in TUNING_PRESETS.items():
            ttk.Button(preset_row, text=str(info["label"]).split("(")[0].strip(), command=lambda k=key: self._apply_preset_values(k)).pack(side="left", padx=(0, 4))

        self.swappiness_var = tk.IntVar(value=60)
        self.vfs_var = tk.IntVar(value=100)
        self.page_cluster_var = tk.IntVar(value=0)

        for label, var, lo, hi in (
            ("vm.swappiness (0–200):", self.swappiness_var, 0, 200),
            ("vm.vfs_cache_pressure (10–200):", self.vfs_var, 10, 200),
            ("vm.page-cluster (0–3, 0 für zRAM):", self.page_cluster_var, 0, 3),
        ):
            r = tk.Frame(left, bg=PALETTE["card"])
            r.pack(fill="x", pady=4)
            tk.Label(r, text=label, bg=PALETTE["card"], fg=PALETTE["fg"], width=30, anchor="w").pack(side="left")
            tk.Spinbox(r, from_=lo, to=hi, textvariable=var, width=8, bg=PALETTE["surface"], fg=PALETTE["fg"], bd=0).pack(side="right")

        ttk.Button(left, text="Tuning anwenden & speichern", style="Accent.TButton", command=self._apply_tuning).pack(anchor="w", pady=(10, 16))

        tk.Label(left, text="Auto-Start beim Booten (systemd)", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 11, "bold")).pack(anchor="w")
        self.lbl_boot_status = tk.Label(left, text="Status: wird geprüft...", bg=PALETTE["card"], fg=PALETTE["muted"])
        self.lbl_boot_status.pack(anchor="w", pady=(4, 8))
        boot_btns = tk.Frame(left, bg=PALETTE["card"])
        boot_btns.pack(fill="x", pady=(0, 14))
        ttk.Button(boot_btns, text="Auto-Start aktivieren", style="Accent.TButton", command=lambda: self._set_boot(True)).pack(side="left")
        ttk.Button(boot_btns, text="Deaktivieren", command=lambda: self._set_boot(False)).pack(side="left", padx=(8, 0))

        tk.Label(left, text="Open-Source Freeze-Schutz (earlyoom & systemd-oomd)", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 11, "bold")).pack(anchor="w")
        self.lbl_oss_status = tk.Label(left, text="Prüfe installierte OSS-Module...", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 9), justify="left")
        self.lbl_oss_status.pack(anchor="w", pady=(4, 8))
        oss_btns = tk.Frame(left, bg=PALETTE["card"])
        oss_btns.pack(fill="x")
        ttk.Button(oss_btns, text="earlyoom EIN", style="Accent.TButton", command=lambda: self._set_earlyoom(True)).pack(side="left")
        ttk.Button(oss_btns, text="earlyoom AUS", command=lambda: self._set_earlyoom(False)).pack(side="left", padx=(6, 0))
        ttk.Button(oss_btns, text="systemd-oomd EIN", command=lambda: self._set_oomd(True)).pack(side="left", padx=(10, 0))
        ttk.Button(oss_btns, text="AUS", command=lambda: self._set_oomd(False)).pack(side="left", padx=(4, 0))

        # Right: Widget & Waybar/Hyprland Integration
        right = tk.Frame(container, bg=PALETTE["card"], padx=14, pady=14)
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        tk.Label(right, text="Omarchy / Waybar / Hyprland Widget", bg=PALETTE["card"], fg=PALETTE["accent"], font=("Sans", 11, "bold")).pack(anchor="w")
        ttk.Button(right, text="Floating Desktop-Widget öffnen", style="Accent.TButton", command=self._launch_widget).pack(anchor="w", pady=(8, 10))

        tk.Label(right, text="Waybar-Modul (~/.config/waybar/config.jsonc):", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 9)).pack(anchor="w")
        txt_wb = tk.Text(right, height=8, bg=PALETTE["bg"], fg=PALETTE["green"], font=("Monospace", 8), bd=0, padx=6, pady=6)
        txt_wb.insert("1.0", WAYBAR_SNIPPET)
        txt_wb.config(state="disabled")
        txt_wb.pack(fill="x", pady=(2, 8))

        tk.Label(right, text="Hyprland Floating-Regel:", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Sans", 9)).pack(anchor="w")
        txt_hy = tk.Text(right, height=5, bg=PALETTE["bg"], fg=PALETTE["mauve"], font=("Monospace", 8), bd=0, padx=6, pady=6)
        txt_hy.insert("1.0", HYPRLAND_SNIPPET)
        txt_hy.config(state="disabled")
        txt_hy.pack(fill="x", pady=(2, 0))

    # ------------------------------------------------------------------
    # Actions & Telemetry Refresh
    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{ts}] {message}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _run_async_ctl(self, args: list[str], label: str) -> None:
        if self._busy:
            messagebox.showinfo("Bitte warten", "Es läuft bereits eine Aktion.")
            return
        self._busy = True
        self._log(f"Starte: {label}...")

        def worker() -> None:
            res: ActionResult = run_privileged_ctl(args)
            self.root.after(0, lambda: self._on_ctl_done(res, label))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ctl_done(self, res: ActionResult, label: str) -> None:
        self._busy = False
        prefix = "OK" if res.ok else "FEHLER"
        self._log(f"[{prefix}] {label}: {res.message}")
        if not res.ok:
            messagebox.showerror(label, res.message)
        self._refresh_snapshot()

    def _refresh_snapshot(self) -> None:
        snap = collect_snapshot()
        self.snapshot = snap
        mem = snap.memory

        self.lbl_os_badge.config(text="Omarchy Linux erkannt" if snap.is_omarchy else "Linux Kompatibel")

        zram_b = sum(s.size_bytes for s in snap.swaps if s.category == "zram")
        disk_b = sum(s.size_bytes for s in snap.swaps if s.category in ("ssd", "usb", "other"))

        self.card_ram_val.config(text=f"{format_bytes(mem.ram_total_bytes)}")
        self.card_zram_val.config(text=f"{format_bytes(zram_b)}")
        self.card_disk_val.config(text=f"{format_bytes(disk_b)}")
        self.card_eff_val.config(text=f"{format_bytes(mem.effective_total_bytes)}")

        self.lbl_ram_bar.config(text=f"Physischer RAM: {format_bytes(mem.ram_used_bytes)} / {format_bytes(mem.ram_total_bytes)} ({mem.ram_percent:.1f}%)")
        self.bar_ram["value"] = mem.ram_percent
        self.lbl_swap_bar.config(text=f"Swap / Erweiterung: {format_bytes(mem.swap_used_bytes)} / {format_bytes(mem.swap_total_bytes)} ({mem.swap_percent:.1f}%)")
        self.bar_swap["value"] = mem.swap_percent

        # Update active swaps tree
        for row in self.swap_tree.get_children():
            self.swap_tree.delete(row)
        for sw in snap.swaps:
            self.swap_tree.insert(
                "",
                "end",
                values=(
                    sw.path,
                    sw.category.upper(),
                    format_bytes(sw.size_bytes),
                    f"{format_bytes(sw.used_bytes)} ({sw.used_percent:.0f}%)",
                    sw.priority,
                ),
            )

        # Update SSD & USB targets
        self._ssd_targets = [t for t in snap.storage_targets if not t.is_usb]
        self._usb_targets = [t for t in snap.storage_targets if t.is_usb]

        ssd_labels = [f"{t.mountpoint}  [{t.fstype}] — Frei: {format_bytes(t.free_bytes)} ({t.model})" for t in self._ssd_targets]
        self.ssd_combo["values"] = ssd_labels
        if ssd_labels and not self.ssd_target_var.get():
            self.ssd_combo.current(0)
            self._update_ssd_path_preview()

        usb_labels = [f"{t.mountpoint}  [{t.fstype}] — Frei: {format_bytes(t.free_bytes)} ({t.label})" for t in self._usb_targets]
        self.usb_combo["values"] = usb_labels
        if usb_labels:
            if not self.usb_target_var.get() or self.usb_target_var.get() not in usb_labels:
                self.usb_combo.current(0)
            self.lbl_usb_info.config(text=f"{len(self._usb_targets)} USB-Laufwerk(e) bereit.", fg=PALETTE["green"])
        else:
            self.usb_target_var.set("")
            self.lbl_usb_info.config(text="Kein eingehängtes USB-Laufwerk erkannt. Stick einstecken und 'USB scannen' klicken.", fg=PALETTE["muted"])

        # Update zRAM status
        if snap.zram_devices:
            z = snap.zram_devices[0]
            self.lbl_zram_live.config(
                text=f"Aktiv: {z.name} | Größe: {format_bytes(z.disksize_bytes)} | Algo: {z.algorithm} | Daten: {format_bytes(z.orig_data_bytes)} → {format_bytes(z.compr_data_bytes)} ({z.compression_ratio:.2f}x)",
                fg=PALETTE["green"],
            )
        else:
            self.lbl_zram_live.config(text="Status: zRAM derzeit nicht aktiv.", fg=PALETTE["muted"])

        # Update Tuning & Boot status
        if not self._busy:
            self.swappiness_var.set(snap.vm_tuning.swappiness)
            self.vfs_var.set(snap.vm_tuning.vfs_cache_pressure)
            self.page_cluster_var.set(snap.vm_tuning.page_cluster)

        boot_txt = "Aktiviert (SSD-Swap, zRAM & Tuning starten automatisch)" if snap.boot_service_enabled else "Deaktiviert (Änderungen gelten bis zum Neustart)"
        self.lbl_boot_status.config(text=f"Status: {boot_txt}", fg=PALETTE["green"] if snap.boot_service_enabled else PALETTE["muted"])

        oss = detect_oss_integrations()
        self.lbl_oss_status.config(
            text=(
                f"earlyoom: {'AKTIV' if oss.earlyoom_active else ('Installiert (AUS)' if oss.earlyoom_installed else 'Nicht inst.')}  ·  "
                f"systemd-oomd: {'AKTIV' if oss.systemd_oomd_active else 'AUS'}\n"
                f"btop: {'✓' if oss.btop_installed else '—'}  ·  CRIU: {'✓' if oss.criu_installed else '—'}  ·  "
                f"zram-generator: {'✓' if oss.zram_generator_installed else '—'}  ·  ananicy-cpp: {'AKTIV' if oss.ananicy_active else '—'}"
            ),
            fg=PALETTE["green"] if (oss.earlyoom_active or oss.systemd_oomd_active) else PALETTE["muted"],
        )

        self._refresh_tasks()
        self._refresh_ram_manager()

    def _periodic_refresh(self) -> None:
        if not self._busy:
            self._refresh_snapshot()
        self.root.after(3000, self._periodic_refresh)

    def _update_ssd_path_preview(self) -> None:
        idx = self.ssd_combo.current()
        if idx < 0 or idx >= len(self._ssd_targets):
            return
        t = self._ssd_targets[idx]
        target_dir = "/swap" if t.mountpoint == "/" else str(Path(t.mountpoint) / "swap")
        self.ssd_dir_var.set(target_dir)
        if t.is_btrfs:
            self.lbl_ssd_fs_badge.config(text="✓ Btrfs erkannt: Automatischer NOCOW-Subvolume-Modus (Snapper-kompatibel).", fg=PALETTE["green"])
        else:
            self.lbl_ssd_fs_badge.config(text=f"Dateisystem: {t.fstype} (Standard-Swapfile).", fg=PALETTE["muted"])

    def _create_ssd_swap(self) -> None:
        target_dir = self.ssd_dir_var.get().strip() or "/swap"
        size_mb = int(self.ssd_size_gb.get() * 1024)
        prio = int(self.ssd_prio_var.get())
        args = ["create-swap", "--target", target_dir, "--size-mb", str(size_mb), "--priority", str(prio), "--kind", "ssd"]
        if not self.ssd_persist_var.get():
            args.append("--no-persist")
        self._run_async_ctl(args, f"SSD-RAM ({size_mb} MiB in {target_dir})")

    def _create_usb_swap(self) -> None:
        idx = self.usb_combo.current()
        if idx < 0 or idx >= len(self._usb_targets):
            messagebox.showwarning("Kein USB-Laufwerk", "Bitte zuerst ein eingehängtes USB-Laufwerk auswählen.")
            return
        target = self._usb_targets[idx]
        size_mb = int(self.usb_size_gb.get() * 1024)
        prio = int(self.usb_prio_var.get())
        args = ["create-swap", "--target", target.mountpoint, "--size-mb", str(size_mb), "--priority", str(prio), "--kind", "usb", "--no-persist"]
        self._run_async_ctl(args, f"USB-RAM ({size_mb} MiB auf {target.mountpoint})")

    def _eject_selected_usb(self) -> None:
        idx = self.usb_combo.current()
        if idx < 0 or idx >= len(self._usb_targets):
            messagebox.showwarning("Kein USB-Laufwerk", "Bitte ein USB-Laufwerk auswählen.")
            return
        mp = self._usb_targets[idx].mountpoint
        if not messagebox.askyesno("USB sicher auswerfen", f"Alle Swapfiles auf {mp} deaktivieren, löschen und Laufwerk aushängen?"):
            return
        self._run_async_ctl(["eject-usb", "--mountpoint", mp], f"USB sicher auswerfen ({mp})")

    def _remove_selected_swap(self) -> None:
        sel = self.swap_tree.selection()
        if not sel:
            messagebox.showinfo("Auswahl fehlt", "Bitte wähle zuerst einen Eintrag in der Tabelle aus.")
            return
        values = self.swap_tree.item(sel[0], "values")
        swap_path = str(values[0])
        cat = str(values[1]).lower()
        if not messagebox.askyesno("Swap deaktivieren", f"{swap_path} wirklich deaktivieren?"):
            return
        if cat == "zram":
            self._run_async_ctl(["zram-disable", "--device", swap_path], f"zRAM deaktivieren ({swap_path})")
        else:
            self._run_async_ctl(["remove-swap", "--path", swap_path], f"Swap entfernen ({swap_path})")

    def _enable_zram(self) -> None:
        size_mb = int(self.zram_size_gb.get() * 1024)
        algo = self.zram_algo_var.get()
        prio = int(self.zram_prio_var.get())
        self._run_async_ctl(
            ["zram-enable", "--size-mb", str(size_mb), "--algorithm", algo, "--priority", str(prio)],
            f"zRAM aktivieren ({size_mb} MiB, {algo})",
        )

    def _disable_zram(self) -> None:
        self._run_async_ctl(["zram-disable"], "zRAM deaktivieren")

    def _apply_preset_values(self, key: str) -> None:
        p = TUNING_PRESETS[key]
        self.swappiness_var.set(int(p["swappiness"]))
        self.vfs_var.set(int(p["vfs_cache_pressure"]))
        self.page_cluster_var.set(int(p["page_cluster"]))
        self._log(f"Preset geladen: {p['label']} (Klicke 'Tuning anwenden' zum Aktivieren).")

    def _apply_tuning(self) -> None:
        self._run_async_ctl(
            [
                "apply-tuning",
                "--swappiness",
                str(self.swappiness_var.get()),
                "--vfs-cache-pressure",
                str(self.vfs_var.get()),
                "--page-cluster",
                str(self.page_cluster_var.get()),
            ],
            "Kernel VM-Tuning anwenden",
        )

    def _set_boot(self, enabled: bool) -> None:
        state = "enable" if enabled else "disable"
        self._run_async_ctl(["set-boot", "--state", state], f"Boot-Auto-Start ({state})")

    # ------------------------------------------------------------------
    # Taskmanager & Runtime Actions
    # ------------------------------------------------------------------
    def _on_sort_combo(self) -> None:
        mapping = {
            "RAM ↓": "ram",
            "Swap ↓": "swap",
            "CPU % ↓": "cpu",
            "Laufzeit ↓": "runtime",
            "Name A–Z": "name",
            "PID ↑": "pid",
        }
        self._set_task_sort(mapping.get(self.task_sort_var.get(), "ram"))

    def _set_task_sort(self, sort_key: str) -> None:
        self._task_sort_by = sort_key
        self._refresh_tasks()

    def _refresh_tasks(self) -> None:
        rt = read_runtime_stats()
        psi = read_memory_pressure()
        self.lbl_runtime_info.config(
            text=(
                f"Laufzeit: {format_duration(int(rt.uptime_seconds))}  ·  "
                f"Load: {rt.load_1m:.2f}/{rt.load_5m:.2f}/{rt.load_15m:.2f}  ·  "
                f"PSI-Mem: {psi.some_avg10:.1f}%  ·  "
                f"Tasks: {rt.running_tasks}/{rt.total_tasks}"
            )
        )
        self._processes = list_processes(limit=150, sort_by=self._task_sort_by)
        self._render_task_rows()

    def _render_task_rows(self) -> None:
        selected_pid = self._selected_task_pid(silent=True)
        query = self.task_filter_var.get().strip().lower()

        for row in self.task_tree.get_children():
            self.task_tree.delete(row)

        if self.task_group_pss_var.get():
            groups = group_processes_by_program(self._processes)
            for g in groups:
                if query and query not in g.name.lower():
                    continue
                self.task_tree.insert(
                    "",
                    "end",
                    values=(
                        g.pids[0] if g.pids else 0,
                        f"{g.name} ({g.process_count}×)",
                        "Gruppiert",
                        f"{g.cpu_percent:.1f}%",
                        f"{format_bytes(g.pss_bytes)} (PSS)",
                        format_bytes(g.swap_bytes) if g.swap_bytes > 0 else "0 B",
                        "—",
                        "—",
                        f"{g.process_count} Inst.",
                    ),
                )
            return

        reselect_id = None
        for p in self._processes:
            if query and query not in p.name.lower() and query not in str(p.pid) and query not in p.user.lower() and query not in p.command.lower():
                continue
            item_id = self.task_tree.insert(
                "",
                "end",
                values=(
                    p.pid,
                    p.name,
                    p.user,
                    f"{p.cpu_percent:.1f}%",
                    format_bytes(p.rss_bytes),
                    format_bytes(p.swap_bytes) if p.swap_bytes > 0 else "0 B",
                    p.elapsed_formatted,
                    p.nice,
                    p.state_label,
                ),
            )
            if selected_pid is not None and p.pid == selected_pid:
                reselect_id = item_id

        if reselect_id:
            self.task_tree.selection_set(reselect_id)

    def _set_earlyoom(self, enabled: bool) -> None:
        state = "enable" if enabled else "disable"
        self._run_async_ctl(["earlyoom-set", "--state", state, "--mem-percent", "10", "--swap-percent", "15"], f"earlyoom ({state})")

    def _set_oomd(self, enabled: bool) -> None:
        state = "enable" if enabled else "disable"
        self._run_async_ctl(["oomd-set", "--state", state], f"systemd-oomd ({state})")

    def _launch_btop(self) -> None:
        if not shutil.which("btop"):
            messagebox.showinfo("btop nicht installiert", "Installiere btop auf Omarchy/Arch mit:\nsudo pacman -S --needed btop")
            return
        for term in ("xdg-terminal-exec", "kitty", "alacritty", "foot", "ghostty", "wezterm", "xterm"):
            if shutil.which(term):
                try:
                    cmd = [term, "btop"] if term == "xdg-terminal-exec" else [term, "-e", "btop"]
                    subprocess.Popen(cmd)
                    self._log(f"btop gestartet via {term}.")
                    return
                except OSError:
                    continue
        messagebox.showinfo("Kein Terminal gefunden", "Starte 'btop' direkt in deinem Omarchy-Terminal.")

    def _selected_task_pid(self, silent: bool = False) -> int | None:
        sel = self.task_tree.selection()
        if not sel:
            if not silent:
                messagebox.showinfo("Kein Prozess gewählt", "Bitte wähle zuerst einen Prozess im Taskmanager aus.")
            return None
        try:
            return int(self.task_tree.item(sel[0], "values")[0])
        except (ValueError, IndexError):
            return None

    def _signal_selected_task(self, sig_name: str) -> None:
        pid = self._selected_task_pid()
        if pid is None:
            return
        if sig_name in ("TERM", "KILL"):
            if not messagebox.askyesno("Prozess steuern", f"Signal SIG{sig_name} wirklich an Prozess PID {pid} senden?"):
                return

        def worker() -> None:
            res = send_signal_smart(pid, sig_name)
            self.root.after(0, lambda: self._on_ctl_done(res, f"Prozess PID {pid} (SIG{sig_name})"))

        self._busy = True
        self._log(f"Sende SIG{sig_name} an PID {pid}...")
        threading.Thread(target=worker, daemon=True).start()

    def _renice_selected_task(self, nice_val: int) -> None:
        pid = self._selected_task_pid()
        if pid is None:
            return

        def worker() -> None:
            res = renice_smart(pid, nice_val)
            self.root.after(0, lambda: self._on_ctl_done(res, f"Priorität PID {pid} -> Nice {nice_val}"))

        self._busy = True
        self._log(f"Setze Priorität von PID {pid} auf Nice {nice_val}...")
        threading.Thread(target=worker, daemon=True).start()

    def _drop_caches(self) -> None:
        if not messagebox.askyesno("Linux-Caches leeren", "Dateisystem-Puffer synchronisieren und Page-/Inode-Caches freigeben?"):
            return
        self._run_async_ctl(["drop-caches"], "Linux-Caches leeren")

    # ------------------------------------------------------------------
    # RAM-Manager (Ruhemodus & Snapshot-Container) Actions
    # ------------------------------------------------------------------
    def _on_ram_manager_toggle(self) -> None:
        enabled = bool(self.rm_enabled_var.get())
        if not enabled and self.ram_manager.list_frozen_instances():
            if messagebox.askyesno(
                "RAM-Manager ausschalten",
                "Es gibt noch pausierte Anwendungen in Snapshot-Containern.\nSollen diese jetzt wieder aufgeweckt werden?",
            ):
                res_all = self.ram_manager.resume_all()
                self._log(res_all.message)
        res = self.ram_manager.set_enabled(enabled)
        self._log(res.message)
        self._sync_ram_chip_icon()
        self._refresh_ram_manager()

    def _refresh_ram_manager(self) -> None:
        selected_pid = None
        sel = self.rm_tree.selection()
        if sel:
            try:
                selected_pid = int(self.rm_tree.item(sel[0], "values")[1])
            except (ValueError, IndexError):
                pass

        self._window_instances = self.ram_manager.list_all_instances()
        for row in self.rm_tree.get_children():
            self.rm_tree.delete(row)

        reselect_id = None
        for inst in self._window_instances:
            status_txt = "⏸ Container" if inst.is_frozen else "● Aktiv"
            container_name = Path(inst.container_path).name if inst.container_path else "—"
            item_id = self.rm_tree.insert(
                "",
                "end",
                values=(
                    status_txt,
                    inst.pid,
                    inst.title[:48],
                    inst.workspace_name,
                    format_bytes(inst.rss_bytes),
                    format_bytes(inst.swap_bytes) if inst.swap_bytes > 0 else "0 B",
                    container_name,
                ),
            )
            if selected_pid is not None and inst.pid == selected_pid:
                reselect_id = item_id

        if reselect_id:
            self.rm_tree.selection_set(reselect_id)
        self._sync_ram_chip_icon()

    def _selected_window_instance(self) -> WindowInstance | None:
        sel = self.rm_tree.selection()
        if not sel:
            return None
        try:
            pid = int(self.rm_tree.item(sel[0], "values")[1])
        except (ValueError, IndexError):
            return None
        for inst in self._window_instances:
            if inst.pid == pid:
                return inst
        return None

    def _sync_ram_chip_icon(self) -> None:
        if not self.ram_manager.enabled:
            self._draw_ram_chip(self.ram_chip_canvas, "disabled")
            self.btn_rm_toggle.config(text="󰍛  RAM-Manager ist AUS")
            return
        inst = self._selected_window_instance()
        if inst and inst.is_frozen:
            self._draw_ram_chip(self.ram_chip_canvas, "frozen")
            self.btn_rm_toggle.config(text=f"󰍛  Aus Container laden: {inst.app_class}")
        elif inst:
            self._draw_ram_chip(self.ram_chip_canvas, "active")
            self.btn_rm_toggle.config(text=f"󰍛  In Ruhemodus setzen: {inst.app_class}")
        else:
            self._draw_ram_chip(self.ram_chip_canvas, "active")
            self.btn_rm_toggle.config(text="󰍛  Ruhemodus / Wiederherstellen (RAM-Baustein)")

    def _toggle_selected_window_ram(self) -> None:
        if not self.ram_manager.enabled:
            messagebox.showinfo("RAM-Manager ausgeschaltet", "Aktiviere zuerst oben rechts 'RAM-Manager EIN'.")
            return
        inst = self._selected_window_instance()
        if inst is None:
            messagebox.showinfo("Kein Fenster gewählt", "Bitte wähle zuerst ein Fenster oder einen pausierten Container in der Liste aus.")
            return
        res = self.ram_manager.toggle_instance(inst)
        prefix = "OK" if res.ok else "FEHLER"
        self._log(f"[{prefix}] RAM-Manager: {res.message}")
        if not res.ok:
            messagebox.showerror("RAM-Manager", res.message)
        self._refresh_ram_manager()

    def _resume_all_containers(self) -> None:
        res = self.ram_manager.resume_all()
        self._log(f"[OK] RAM-Manager: {res.message}")
        self._refresh_ram_manager()

    def _launch_widget(self) -> None:
        try:
            subprocess.Popen([sys.executable, "-m", "ram_expander.cli", "--widget"])
            self._log("Floating Desktop-Widget gestartet.")
        except OSError as exc:
            messagebox.showerror("Widget-Fehler", str(exc))


def run_gui(initial_tab: str = "overview") -> int:
    """Launch the Omarchy RAM Expander desktop GUI."""
    root = tk.Tk(className="omarchy-ram-expander")
    RamExpanderGUI(root, initial_tab=initial_tab)
    root.mainloop()
    return 0
