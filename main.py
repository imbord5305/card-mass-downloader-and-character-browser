import os
import re
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
from urllib.parse import parse_qs, urlparse

try:
    import customtkinter as ctk
    HAS_CTK = True
except ImportError:
    HAS_CTK = False

from auth_manager import SessionAuthManager
from browser_panel import CardBrowserPanel
from card_utils import parse_resume_txt_file, parse_search_txt_file
from config import (
    ALIAS_LOOKUP,
    TAG_LEGEND,
    find_chrome_executable,
    format_bytes,
    format_duration,
    is_single_character_url,
)
from scraper_engine import ScraperEngine


class DownloaderApp:
    def __init__(self):
        if HAS_CTK:
            ctk.set_appearance_mode("dark")
            ctk.set_default_color_theme("dark-blue")
            self.root = ctk.CTk()
        else:
            self.root = tk.Tk()
            self.root.configure(bg="#14141f")

        self.root.title("Card Mass Downloader & Browser (JannyAI / Chub.ai / Local)")
        self.root.geometry("1000x920")
        self.root.minsize(800, 760)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.auth = SessionAuthManager(self)
        self.engine = ScraperEngine(self, self.auth)
        self.platform = "janny"
        self.parsed_file = None
        self.resume_queue = None
        self.resume_search_jobs = []
        self.resume_title = ""
        self.toggle_vars = {}
        self._syncing_auth_ui = False

        self._build_ui()
        self.sync_auth_fields_from_manager()
        self.refresh_auth_ui()
        self.refresh_summary_ui()
        self.log(
            "ok",
            f"GUI initialized (Modular Multi-Threaded Pipeline + Login/CF Session Manager | History: {len(self.engine.history_ids)} IDs).",
        )

    def _build_ui(self):
        outer = tk.Frame(self.root, bg="#14141f", padx=10, pady=8)
        outer.pack(fill="both", expand=True)

        # Header
        hdr = tk.Frame(outer, bg="#25134d", padx=12, pady=8)
        hdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            hdr,
            text="Card Mass Downloader & Character Browser (JannyAI • Chub.ai • Local)",
            bg="#25134d",
            fg="#f8fafc",
            font=("Segoe UI", 11, "bold"),
        ).pack(side="left")
        self.lbl_badge = tk.Label(
            hdr,
            text="IDLE",
            bg="#334155",
            fg="#e2e8f0",
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=2,
        )
        self.lbl_badge.pack(side="right")

        # Top-Level Notebook Tabs
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background="#14141f", borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background="#1e293b",
            foreground="#cbd5e1",
            padding=[12, 5],
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#7c3aed")],
            foreground=[("selected", "#ffffff")],
        )

        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)

        main = tk.Frame(self.notebook, bg="#14141f", padx=8, pady=8)
        self.notebook.add(main, text="Mass Downloader")

        # Platform & History Bar
        plat_bar = tk.Frame(
            main,
            bg="#0f172a",
            padx=10,
            pady=7,
            highlightbackground="#2e2e48",
            highlightthickness=1,
        )
        plat_bar.pack(fill="x", pady=(0, 8))

        tk.Label(
            plat_bar,
            text="Target:",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        self.btn_janny = tk.Button(
            plat_bar,
            text="JannyAI",
            bg="#7c3aed",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            command=lambda: self.set_platform("janny"),
        )
        self.btn_janny.pack(side="left", padx=(6, 3))
        self.btn_chub = tk.Button(
            plat_bar,
            text="Character Hub (Chub.ai)",
            bg="#1e293b",
            fg="#94a3b8",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            command=lambda: self.set_platform("chub"),
        )
        self.btn_chub.pack(side="left", padx=(0, 10))

        self.lbl_history = tk.Label(
            plat_bar,
            text=f"History: {len(self.engine.history_ids)}",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 9),
        )
        self.lbl_history.pack(side="right")

        # Output Folder Row
        dir_bar = tk.Frame(
            main,
            bg="#0f172a",
            padx=10,
            pady=6,
            highlightbackground="#2e2e48",
            highlightthickness=1,
        )
        dir_bar.pack(fill="x", pady=(0, 8))
        tk.Label(
            dir_bar,
            text="Save Folder:",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        self.var_outdir = tk.StringVar(value=os.path.abspath("downloaded_cards"))
        tk.Entry(
            dir_bar,
            textvariable=self.var_outdir,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 9),
        ).pack(side="left", fill="x", expand=True, padx=8)
        tk.Button(
            dir_bar,
            text="Browse...",
            bg="#334155",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9),
            padx=8,
            command=self.browse_output_dir,
        ).pack(side="right")

        # Login Cookies & Cloudflare Session Box
        cf_bar = tk.LabelFrame(
            main,
            text=" Website Login Cookies & Cloudflare Clearance (JannyAI & Chub.ai) ",
            bg="#0f172a",
            fg="#fbbf24",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=5,
        )
        cf_bar.pack(fill="x", pady=(0, 8))

        self.var_cf_cookie = tk.StringVar()
        self.var_custom_ua = tk.StringVar()
        self.var_chub_token = tk.StringVar()
        self.var_cdp_url = tk.StringVar(value="http://localhost:9222")
        self.var_auto_cdp = tk.BooleanVar(value=True)
        self.var_grab_scope = tk.StringVar(value="Both Sites")

        r_cdp = tk.Frame(cf_bar, bg="#0f172a")
        r_cdp.pack(fill="x", pady=(0, 4))
        tk.Checkbutton(
            r_cdp,
            text="Auto-Refresh via CDP on 401/403",
            variable=self.var_auto_cdp,
            bg="#0f172a",
            fg="#e2e8f0",
            selectcolor="#1e293b",
            activebackground="#0f172a",
            activeforeground="white",
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left")
        tk.Entry(
            r_cdp,
            textvariable=self.var_cdp_url,
            bg="#1e293b",
            fg="#94a3b8",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 8),
            width=19,
        ).pack(side="left", padx=5)

        ttk.Combobox(
            r_cdp,
            textvariable=self.var_grab_scope,
            values=["Both Sites", "JannyAI Only", "Chub.ai Only"],
            state="readonly",
            width=12,
        ).pack(side="left", padx=(0, 5))

        tk.Button(
            r_cdp,
            text="Clear Session",
            bg="#7f1d1d",
            fg="white",
            relief="flat",
            font=("Segoe UI", 8),
            padx=6,
            command=self.clear_auth_session,
        ).pack(side="right", padx=(3, 0))
        tk.Button(
            r_cdp,
            text="Paste Cookies...",
            bg="#4338ca",
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=7,
            command=self.open_paste_cookies_dialog,
        ).pack(side="right", padx=(3, 0))
        tk.Button(
            r_cdp,
            text="Grab Login & CF Cookies",
            bg="#0d9488",
            fg="white",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=7,
            command=self.manual_grab_cdp,
        ).pack(side="right", padx=(3, 0))
        tk.Button(
            r_cdp,
            text="Launch Chrome (Login)",
            bg="#334155",
            fg="white",
            relief="flat",
            font=("Segoe UI", 8),
            padx=7,
            command=self.launch_debug_chrome,
        ).pack(side="right")

        # Live Account / Cookie Status Row
        r_status = tk.Frame(cf_bar, bg="#101624", padx=6, pady=3)
        r_status.pack(fill="x", pady=(0, 4))
        self.lbl_auth_janny = tk.Label(
            r_status,
            text="JannyAI: Guest (0 cookies)",
            bg="#101624",
            fg="#94a3b8",
            font=("Segoe UI", 8, "bold"),
        )
        self.lbl_auth_janny.pack(side="left", padx=(0, 14))
        self.lbl_auth_chub = tk.Label(
            r_status,
            text="Chub.ai: Guest (0 cookies)",
            bg="#101624",
            fg="#94a3b8",
            font=("Segoe UI", 8, "bold"),
        )
        self.lbl_auth_chub.pack(side="left", padx=(0, 14))
        self.lbl_auth_cf = tk.Label(
            r_status,
            text="CF Clearance: None",
            bg="#101624",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        )
        self.lbl_auth_cf.pack(side="right")

        r_cf1 = tk.Frame(cf_bar, bg="#0f172a")
        r_cf1.pack(fill="x", pady=1)
        tk.Label(
            r_cf1,
            text="cf_clearance:",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
            width=13,
            anchor="w",
        ).pack(side="left")
        ent_cf = tk.Entry(
            r_cf1,
            textvariable=self.var_cf_cookie,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 8),
        )
        ent_cf.pack(side="left", fill="x", expand=True)
        ent_cf.bind("<FocusOut>", lambda _: self.commit_manual_auth_fields(save=True))

        r_cf2 = tk.Frame(cf_bar, bg="#0f172a")
        r_cf2.pack(fill="x", pady=1)
        tk.Label(
            r_cf2,
            text="Chub Auth Token:",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
            width=13,
            anchor="w",
        ).pack(side="left")
        ent_tok = tk.Entry(
            r_cf2,
            textvariable=self.var_chub_token,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 8),
        )
        ent_tok.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ent_tok.bind("<FocusOut>", lambda _: self.commit_manual_auth_fields(save=True))

        tk.Label(
            r_cf2,
            text="User-Agent:",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 4))
        ent_ua = tk.Entry(
            r_cf2,
            textvariable=self.var_custom_ua,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 8),
            width=32,
        )
        ent_ua.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ent_ua.bind("<FocusOut>", lambda _: self.commit_manual_auth_fields(save=True))

        tk.Button(
            r_cf2,
            text="Save Auth",
            bg="#1e293b",
            fg="#e2e8f0",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=7,
            command=lambda: self.commit_manual_auth_fields(save=True, notify=True),
        ).pack(side="right")

        # Search / Resume / Exclude File Box
        file_box = tk.Frame(
            main,
            bg="#0f172a",
            padx=10,
            pady=8,
            highlightbackground="#2e2e48",
            highlightthickness=1,
        )
        file_box.pack(fill="x", pady=(0, 8))

        btn_row = tk.Frame(file_box, bg="#0f172a")
        btn_row.pack(fill="x")
        tk.Button(
            btn_row,
            text="Load Search .txt",
            bg="#2563eb",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=3,
            command=self.load_search_txt,
        ).pack(side="left", padx=(0, 5))
        tk.Button(
            btn_row,
            text="Load Resume .txt",
            bg="#0d9488",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=3,
            command=self.load_resume_txt,
        ).pack(side="left", padx=(0, 5))
        tk.Button(
            btn_row,
            text="+ Exclude List",
            bg="#4f46e5",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=3,
            command=self.load_exclude_txt,
        ).pack(side="left", padx=(0, 5))
        tk.Button(
            btn_row,
            text="Clear",
            bg="#334155",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9),
            padx=8,
            pady=3,
            command=self.clear_loaded_files,
        ).pack(side="left")

        self.lbl_mode = tk.Label(
            btn_row,
            text="Mode: Default Browse",
            bg="#0f172a",
            fg="#a5b4fc",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_mode.pack(side="right")

        # Quick Search Row
        q_row = tk.Frame(file_box, bg="#0f172a")
        q_row.pack(fill="x", pady=(7, 4))
        tk.Label(
            q_row,
            text="Quick URL / Term:",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 9),
        ).pack(side="left")
        self.var_quick_query = tk.StringVar()
        self.var_quick_query.trace_add("write", lambda *_: self.refresh_summary_ui())
        ent_quick = tk.Entry(
            q_row,
            textvariable=self.var_quick_query,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 9),
        )
        ent_quick.pack(side="left", fill="x", expand=True, padx=6)
        ent_quick.bind("<Return>", lambda _: self.start_run())

        self.var_quick_tag = tk.StringVar(value="-- Any Tag --")
        tag_choices = ["-- Any Tag --"] + [f"{t['aliases'][0]} | {t['label']}" for t in TAG_LEGEND]
        self.cmb_quick_tag = ttk.Combobox(
            q_row,
            textvariable=self.var_quick_tag,
            values=tag_choices,
            state="readonly",
            width=20,
        )
        self.cmb_quick_tag.pack(side="right")
        self.cmb_quick_tag.bind("<<ComboboxSelected>>", lambda _: self.refresh_summary_ui())

        self.lbl_meta = tk.Label(
            file_box,
            text="",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
            wraplength=920,
        )
        self.lbl_meta.pack(fill="x", pady=(4, 0))

        self.toggles_frame = tk.Frame(file_box, bg="#101624", padx=6, pady=4)

        # Progress Bar Section
        prog_box = tk.Frame(
            main,
            bg="#0f172a",
            padx=10,
            pady=8,
            highlightbackground="#1e293b",
            highlightthickness=1,
        )
        prog_box.pack(fill="x", pady=(0, 8))

        prog_top = tk.Frame(prog_box, bg="#0f172a")
        prog_top.pack(fill="x")
        self.lbl_prog = tk.Label(
            prog_top,
            text="Ready to start",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_prog.pack(side="left")
        self.lbl_pct = tk.Label(
            prog_top,
            text="0.0%",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_pct.pack(side="right")

        self.prog_bar = ttk.Progressbar(prog_box, orient="horizontal", mode="determinate", maximum=100)
        self.prog_bar.pack(fill="x", pady=5)

        prog_sub = tk.Frame(prog_box, bg="#0f172a")
        prog_sub.pack(fill="x")
        self.lbl_phase = tk.Label(
            prog_sub,
            text="Phase: Idle | Queue: 0 left",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        )
        self.lbl_phase.pack(side="left")
        self.lbl_eta = tk.Label(
            prog_sub,
            text="Speed: -- | ETA: --",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        )
        self.lbl_eta.pack(side="right")

        # 4 Stat Cards
        stats_frame = tk.Frame(main, bg="#14141f")
        stats_frame.pack(fill="x", pady=(0, 8))
        self.stat_labels = {}
        for idx, (key, title) in enumerate(
            [("found", "BOTS FOUND"), ("png", "CARDS SAVED"), ("left", "REMAINING"), ("size", "DATA SAVED")]
        ):
            card = tk.Frame(
                stats_frame,
                bg="#1e1e2e",
                padx=8,
                pady=6,
                highlightbackground="#2e2e42",
                highlightthickness=1,
            )
            card.grid(row=0, column=idx, sticky="ew", padx=(0 if idx == 0 else 4, 0))
            stats_frame.columnconfigure(idx, weight=1)
            val_lbl = tk.Label(
                card,
                text="0 B" if key == "size" else "0",
                bg="#1e1e2e",
                fg="#f8fafc",
                font=("Segoe UI", 11, "bold"),
            )
            val_lbl.pack()
            tk.Label(
                card,
                text=title,
                bg="#1e1e2e",
                fg="#94a3b8",
                font=("Segoe UI", 7, "bold"),
            ).pack()
            self.stat_labels[key] = val_lbl

        # Settings Grid
        cfg_box = tk.LabelFrame(
            main,
            text=" Filters, Naming, History & Scraper Settings ",
            bg="#0f172a",
            fg="#e2e8f0",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=8,
        )
        cfg_box.pack(fill="x", pady=(0, 8))

        self.var_maxpages = tk.StringVar(value="0")
        self.var_concurrency = tk.StringVar(value="4")
        self.var_pagedelay = tk.StringVar(value="250")
        self.var_chardelay = tk.StringVar(value="250")
        self.var_mintokens = tk.StringVar(value="0")
        self.var_maxtokens = tk.StringVar(value="0")
        self.var_sort = tk.StringVar(value="")
        self.var_fnfmt = tk.StringVar(value="title_id")
        self.var_blacklist = tk.StringVar(value="")
        self.var_autosave = tk.StringVar(value="100")

        fields = [
            ("Max Pages / Term (0=All):", self.var_maxpages, 0, 0),
            ("Threads / Pool (1-16):", self.var_concurrency, 0, 1),
            ("Thread Page Delay (ms):", self.var_pagedelay, 1, 0),
            ("Thread Char Delay (ms):", self.var_chardelay, 1, 1),
            ("Min Tokens (0=None):", self.var_mintokens, 2, 0),
            ("Max Tokens (0=None):", self.var_maxtokens, 2, 1),
            ("Blacklist Tags/Words:", self.var_blacklist, 3, 0),
            ("Auto-Save Index Every:", self.var_autosave, 3, 1),
        ]
        for label_txt, var, r, c in fields:
            cell = tk.Frame(cfg_box, bg="#0f172a")
            cell.grid(row=r, column=c, sticky="ew", padx=4, pady=2)
            cfg_box.columnconfigure(c, weight=1)
            tk.Label(
                cell,
                text=label_txt,
                bg="#0f172a",
                fg="#94a3b8",
                font=("Segoe UI", 8),
                width=20,
                anchor="w",
            ).pack(side="left")
            tk.Entry(
                cell,
                textvariable=var,
                bg="#1e293b",
                fg="#f8fafc",
                insertbackground="white",
                relief="flat",
                font=("Segoe UI", 9),
                width=14,
            ).pack(side="right", fill="x", expand=True)

        dd_row = tk.Frame(cfg_box, bg="#0f172a")
        dd_row.grid(row=4, column=0, columnspan=2, sticky="ew", padx=4, pady=4)
        tk.Label(dd_row, text="Sort:", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)).pack(side="left")
        ttk.Combobox(
            dd_row,
            textvariable=self.var_sort,
            values=["", "popular", "newest", "trending", "tokens"],
            state="readonly",
            width=12,
        ).pack(side="left", padx=(4, 12))
        tk.Label(dd_row, text="Filename:", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)).pack(side="left")
        ttk.Combobox(
            dd_row,
            textvariable=self.var_fnfmt,
            values=["title_id", "creator_title", "query_title_id"],
            state="readonly",
            width=16,
        ).pack(side="left", padx=(4, 12))
        tk.Button(
            dd_row,
            text="Clear History",
            bg="#334155",
            fg="white",
            relief="flat",
            font=("Segoe UI", 8),
            padx=8,
            command=self.clear_history,
        ).pack(side="right")

        chk_frame = tk.Frame(cfg_box, bg="#0f172a")
        chk_frame.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.var_hidebot = tk.BooleanVar(value=True)
        self.var_skiphist = tk.BooleanVar(value=True)
        self.var_dlpng = tk.BooleanVar(value=True)
        self.var_dlcardjson = tk.BooleanVar(value=False)
        self.var_saveurls = tk.BooleanVar(value=True)
        self.var_autoresume = tk.BooleanVar(value=True)
        self.var_masterjson = tk.BooleanVar(value=True)

        checks = [
            ("Hide Low Quality", self.var_hidebot),
            ("Only Keep Left/New Bots", self.var_skiphist),
            ("Download PNG Cards", self.var_dlpng),
            ("Also Save V2 .json", self.var_dlcardjson),
            ("Auto-Save URLs .txt", self.var_saveurls),
            ("Auto-Save Resume on Stop", self.var_autoresume),
            ("Export Master JSON", self.var_masterjson),
        ]
        for idx, (txt, bvar) in enumerate(checks):
            cb = tk.Checkbutton(
                chk_frame,
                text=txt,
                variable=bvar,
                bg="#0f172a",
                fg="#cbd5e1",
                selectcolor="#1e293b",
                activebackground="#0f172a",
                activeforeground="white",
                font=("Segoe UI", 8),
            )
            cb.grid(row=idx // 3, column=idx % 3, sticky="w", padx=4)

        # Primary Control Buttons
        ctrl_row = tk.Frame(main, bg="#14141f")
        ctrl_row.pack(fill="x", pady=(0, 6))
        self.btn_start = tk.Button(
            ctrl_row,
            text="Start Download",
            bg="#7c3aed",
            fg="white",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=6,
            command=self.start_run,
        )
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_pause = tk.Button(
            ctrl_row,
            text="Pause",
            bg="#d97706",
            fg="white",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=6,
            state="disabled",
            command=self.toggle_pause,
        )
        self.btn_pause.pack(side="left", fill="x", expand=True, padx=4)
        self.btn_stop = tk.Button(
            ctrl_row,
            text="Stop & Save",
            bg="#dc2626",
            fg="white",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            pady=6,
            state="disabled",
            command=self.stop_run,
        )
        self.btn_stop.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Secondary Export Buttons
        sec_row = tk.Frame(main, bg="#14141f")
        sec_row.pack(fill="x", pady=(0, 8))
        tk.Button(
            sec_row,
            text="Save URLs (.txt)",
            bg="#1e293b",
            fg="#e2e8f0",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            pady=4,
            command=self.manual_export_urls,
        ).pack(side="left", fill="x", expand=True, padx=(0, 3))
        tk.Button(
            sec_row,
            text="Save Resume (.txt)",
            bg="#1e293b",
            fg="#e2e8f0",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            pady=4,
            command=self.manual_export_resume,
        ).pack(side="left", fill="x", expand=True, padx=3)
        tk.Button(
            sec_row,
            text="Save Failed (.txt)",
            bg="#1e293b",
            fg="#e2e8f0",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            pady=4,
            command=self.manual_export_failed,
        ).pack(side="left", fill="x", expand=True, padx=(3, 0))

        # Log Console
        log_frame = tk.Frame(
            main,
            bg="#090d16",
            highlightbackground="#1e293b",
            highlightthickness=1,
        )
        log_frame.pack(fill="both", expand=True)
        self.txt_log = tk.Text(
            log_frame,
            bg="#090d16",
            fg="#cbd5e1",
            font=("Consolas", 9),
            relief="flat",
            wrap="word",
            state="disabled",
        )
        self.txt_log.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        sb = tk.Scrollbar(log_frame, command=self.txt_log.yview)
        sb.pack(side="right", fill="y")
        self.txt_log.configure(yscrollcommand=sb.set)

        self.txt_log.tag_config("ts", foreground="#64748b")
        self.txt_log.tag_config("info", foreground="#93c5fd")
        self.txt_log.tag_config("png", foreground="#f472b6")
        self.txt_log.tag_config("ok", foreground="#4ade80")
        self.txt_log.tag_config("warn", foreground="#fbbf24")
        self.txt_log.tag_config("err", foreground="#f87171")

        # Tab 2: Card Browser
        self.browser_panel = CardBrowserPanel(self.notebook, self)
        self.notebook.add(self.browser_panel.frame, text="Card Browser (Local / Janny / Chub)")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _on_tab_changed(self, _event):
        if (
            self.notebook.index("current") == 1
            and self.browser_panel.source == "local"
            and not self.browser_panel.all_local_cards
        ):
            self.browser_panel.scan_local_cards()

    def log(self, level: str, msg: str):
        def _append():
            ts = datetime.now().strftime("%H:%M:%S")
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", f"[{ts}] ", "ts")
            self.txt_log.insert("end", f"{msg}\n", level)
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")

        self.root.after(0, _append)

    def commit_manual_auth_fields(self, save: bool = False, notify: bool = False):
        if self._syncing_auth_ui:
            return
        self.auth.sync_manual_fields(
            self.var_cf_cookie.get(),
            self.var_custom_ua.get(),
            self.var_chub_token.get(),
        )
        if save:
            self.auth.save_to_disk()
        self.refresh_auth_ui()
        if notify:
            self.log("ok", "Saved manual Cloudflare clearance, Chub token, and User-Agent to session store.")

    def sync_auth_fields_from_manager(self):
        def _apply():
            self._syncing_auth_ui = True
            try:
                with self.auth.lock:
                    self.var_cf_cookie.set(self.auth.cf_clearance)
                    self.var_custom_ua.set(self.auth.user_agent)
                    self.var_chub_token.set(self.auth.auth_tokens.get("chub", ""))
            finally:
                self._syncing_auth_ui = False

        self.root.after(0, _apply)

    def refresh_auth_ui(self):
        def _update():
            summary = self.auth.get_site_auth_summary()
            if summary["janny_login"]:
                self.lbl_auth_janny.configure(
                    text=f"JannyAI: Logged In ({summary['janny_total']} cookies)",
                    fg="#4ade80",
                )
            else:
                self.lbl_auth_janny.configure(
                    text=f"JannyAI: Guest ({summary['janny_total']} cookies)",
                    fg="#94a3b8",
                )

            if summary["chub_login"]:
                tok_badge = " + Token" if summary["chub_has_token"] else ""
                self.lbl_auth_chub.configure(
                    text=f"Chub.ai: Logged In ({summary['chub_total']} cookies{tok_badge})",
                    fg="#4ade80",
                )
            else:
                self.lbl_auth_chub.configure(
                    text=f"Chub.ai: Guest ({summary['chub_total']} cookies)",
                    fg="#94a3b8",
                )

            if summary["has_cf"]:
                ts_note = f" ({summary['last_updated']})" if summary["last_updated"] else ""
                self.lbl_auth_cf.configure(text=f"CF Clearance: Active{ts_note}", fg="#4ade80")
            else:
                self.lbl_auth_cf.configure(text="CF Clearance: None", fg="#fbbf24")

        self.root.after(0, _update)

    def launch_debug_chrome(self):
        chrome_path = find_chrome_executable()
        if not chrome_path:
            messagebox.showerror(
                "Chrome Not Found",
                "Could not locate Chrome or Edge automatically. Start Chrome manually with:\n"
                "--remote-debugging-port=9222 --user-data-dir=C:\\temp\\chrome_debug",
            )
            return
        cdp_url = self.var_cdp_url.get().strip() or "http://localhost:9222"
        port = urlparse(cdp_url).port or 9222
        profile_dir = os.path.abspath("chrome_cdp_profile")
        os.makedirs(profile_dir, exist_ok=True)

        scope = self.var_grab_scope.get()
        if scope == "JannyAI Only":
            urls = ["https://jannyai.com"]
        elif scope == "Chub.ai Only":
            urls = ["https://chub.ai"]
        else:
            urls = ["https://jannyai.com", "https://chub.ai"]

        try:
            subprocess.Popen(
                [
                    chrome_path,
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile_dir}",
                    *urls,
                ]
            )
            self.log(
                "ok",
                f"Launched Chrome on port {port} ({', '.join(urls)}). Log into your account(s) in that browser, then click 'Grab Login & CF Cookies'.",
            )
        except Exception as exc:
            self.log("err", f"Failed to launch Chrome: {exc}")

    def manual_grab_cdp(self):
        cdp_url = self.var_cdp_url.get().strip() or "http://localhost:9222"
        scope = self.var_grab_scope.get()
        if scope == "JannyAI Only":
            sites = ["https://jannyai.com/"]
        elif scope == "Chub.ai Only":
            sites = ["https://chub.ai/"]
        else:
            sites = ["https://jannyai.com/", "https://chub.ai/"]

        def _worker():
            try:
                self.auth.grab_from_cdp(cdp_url, target_sites=sites, force=True)
            except Exception as exc:
                self.log("err", f"Login / CDP Cookie Grab failed: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def open_paste_cookies_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("Import Login Cookies (Cookie-Editor JSON or Cookie Header)")
        dlg.geometry("560x360")
        dlg.configure(bg="#0f172a")
        dlg.transient(self.root)
        dlg.grab_set()

        tk.Label(
            dlg,
            text="Paste either a Cookie-Editor JSON array or a raw 'Cookie: name=val; ...' header:",
            bg="#0f172a",
            fg="#e2e8f0",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))

        dom_row = tk.Frame(dlg, bg="#0f172a")
        dom_row.pack(fill="x", padx=12, pady=(0, 6))
        tk.Label(
            dom_row,
            text="Default Domain (for raw header strings):",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        ).pack(side="left")
        var_dom = tk.StringVar(value=".chub.ai" if self.platform == "chub" else ".jannyai.com")
        ttk.Combobox(
            dom_row,
            textvariable=var_dom,
            values=[".jannyai.com", ".chub.ai"],
            state="readonly",
            width=18,
        ).pack(side="left", padx=8)

        txt = tk.Text(
            dlg,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="white",
            font=("Consolas", 9),
            relief="flat",
            wrap="word",
        )
        txt.pack(fill="both", expand=True, padx=12, pady=4)

        btn_bar = tk.Frame(dlg, bg="#0f172a")
        btn_bar.pack(fill="x", padx=12, pady=10)

        def _do_import():
            try:
                count = self.auth.import_cookie_input(
                    txt.get("1.0", "end"),
                    default_domain=var_dom.get(),
                )
                self.log("ok", f"Imported {count} login/session cookie(s) and saved to session store.")
                dlg.destroy()
            except Exception as exc:
                messagebox.showerror("Import Error", str(exc), parent=dlg)

        tk.Button(
            btn_bar,
            text="Import & Save Cookies",
            bg="#0d9488",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=4,
            command=_do_import,
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            btn_bar,
            text="Cancel",
            bg="#334155",
            fg="white",
            relief="flat",
            font=("Segoe UI", 9),
            padx=10,
            pady=4,
            command=dlg.destroy,
        ).pack(side="right")

    def clear_auth_session(self):
        self.auth.clear_all()
        self._syncing_auth_ui = True
        try:
            self.var_cf_cookie.set("")
            self.var_custom_ua.set("")
            self.var_chub_token.set("")
        finally:
            self._syncing_auth_ui = False
        self.log("warn", "Cleared all stored login cookies, auth tokens, and Cloudflare clearance.")

    def set_status(self, status: str):
        def _update():
            colors = {
                "IDLE": ("#334155", "#cbd5e1"),
                "DISCOVERING": ("#0284c7", "#e0f2fe"),
                "DOWNLOADING": ("#15803d", "#dcfce7"),
                "PAUSED": ("#b45309", "#fef3c7"),
                "DONE": ("#1d4ed8", "#dbeafe"),
            }
            bg, fg = colors.get(status, ("#334155", "#cbd5e1"))
            self.lbl_badge.configure(text=status, bg=bg, fg=fg)
            locked = status in ("DISCOVERING", "DOWNLOADING", "PAUSED")
            self.btn_start.configure(state="disabled" if locked else "normal")
            self.btn_pause.configure(
                state="normal" if locked else "disabled",
                text="Resume" if status == "PAUSED" else "Pause",
            )
            self.btn_stop.configure(state="normal" if locked else "disabled")
            self.lbl_history.configure(text=f"History: {len(self.engine.history_ids)}")

        self.root.after(0, _update)

    def update_progress(
        self,
        status_text: str,
        q_idx: int = 0,
        total_q: int = 1,
        cur_page: int = 0,
        tot_pages: int = 1,
    ):
        def _update():
            with self.engine.lock:
                total_disc = len(self.engine.discovered_queue)
                completed = len(self.engine.completed_ids)
                png_dl = self.engine.png_downloaded
                png_bytes = self.engine.total_png_bytes
                pg_fetched = self.engine.pages_fetched
                pg_planned = max(1, self.engine.total_planned_pages)
                scanning = self.engine.scanning_active

            remaining = max(0, total_disc - completed)

            self.stat_labels["found"].configure(text=str(total_disc))
            self.stat_labels["png"].configure(text=str(png_dl))
            self.stat_labels["left"].configure(text=str(remaining))
            self.stat_labels["size"].configure(text=format_bytes(png_bytes))
            self.lbl_prog.configure(text=status_text)

            elapsed = time.time() - self.engine.start_time if self.engine.start_time else 0.0
            if self.engine.status == "DONE":
                pct = 100.0
                self.lbl_phase.configure(text=f"Done: {completed}/{total_disc} downloaded")
                self.lbl_eta.configure(text=f"Total Elapsed: {format_duration(elapsed)}")
            elif scanning:
                scan_frac = min(1.0, pg_fetched / pg_planned)
                dl_frac = (completed / total_disc) if total_disc > 0 else 0.0
                pct = min(95.0, (scan_frac * 25.0) + (dl_frac * 70.0))
                pps = f"{(pg_fetched / elapsed):.1f}" if elapsed > 0 else "0.0"
                bpm = int((completed / elapsed) * 60) if elapsed > 1 else 0
                self.lbl_phase.configure(
                    text=f"Scan: {pg_fetched}/{pg_planned} pg | DL: {completed}/{total_disc} ({remaining} left)"
                )
                self.lbl_eta.configure(text=f"{pps} pg/s | {bpm} bots/m | {format_duration(elapsed)}")
            else:
                base_offset = (
                    0.0
                    if (self.resume_queue is not None and not self.resume_search_jobs)
                    else 25.0
                )
                dl_frac = (completed / total_disc) if total_disc > 0 else 0.0
                pct = min(99.9, base_offset + dl_frac * (100.0 - base_offset))
                bpm = int((completed / elapsed) * 60) if elapsed > 1 else 0
                avg = (elapsed / completed) if completed > 0 else 0
                eta = remaining * avg if completed > 0 else -1
                self.lbl_phase.configure(
                    text=f"Downloading: {completed}/{total_disc} done ({remaining} left)"
                )
                self.lbl_eta.configure(text=f"{bpm} bots/m | ETA: {format_duration(eta)}")

            self.prog_bar["value"] = pct
            self.lbl_pct.configure(text=f"{pct:.1f}%")

        self.root.after(0, _update)

    def set_platform(self, plat: str):
        self.platform = plat
        if plat == "janny":
            self.btn_janny.configure(bg="#7c3aed", fg="white")
            self.btn_chub.configure(bg="#1e293b", fg="#94a3b8")
        else:
            self.btn_chub.configure(bg="#0284c7", fg="white")
            self.btn_janny.configure(bg="#1e293b", fg="#94a3b8")
        self.refresh_summary_ui()
        self.log("info", f"Switched search target to {plat.upper()}.")

    def browse_output_dir(self):
        chosen = filedialog.askdirectory(initialdir=self.var_outdir.get())
        if chosen:
            self.var_outdir.set(chosen)
            self.browser_panel.var_local_dir.set(chosen)

    def clear_history(self):
        with self.engine.lock:
            self.engine.history_ids.clear()
            self.engine.reference_excluded_ids.clear()
        self.engine.save_history()
        self.lbl_history.configure(text="History: 0")
        self.refresh_summary_ui()
        self.log("warn", "Cleared persistent download history & exclude list.")

    def compute_active_jobs_and_direct_cards(self) -> tuple[list, list]:
        jobs = [dict(j) for j in self.resume_search_jobs]
        direct_cards = list(self.resume_queue) if self.resume_queue else []

        q_raw = self.var_quick_query.get().strip()
        q_tag_raw = self.var_quick_tag.get().strip()

        is_single, single_plat, single_id = is_single_character_url(q_raw)
        if is_single:
            slug_title = re.sub(r"[-_]+", " ", single_id.split("/")[-1]).strip() or "(Direct URL)"
            card_obj = {
                "id": f"{single_plat}:{single_id}",
                "platform": single_plat,
                "url": q_raw,
                "title": slug_title,
                "avatar": "",
                "tokens": "Unknown",
                "snippet": "",
                "tags": [],
                "matchedQuery": "Direct URL",
            }
            if single_plat == "chub":
                card_obj["fullPath"] = single_id
                card_obj["creator"] = single_id.split("/")[0] if "/" in single_id else "ChubAI"
            direct_cards.append(card_obj)
            return jobs, direct_cards

        if re.match(r"^https?://", q_raw, re.IGNORECASE):
            parsed = urlparse(q_raw)
            qs = parse_qs(parsed.query)
            is_chub = "chub.ai" in parsed.netloc.lower()
            detected_plat = "chub" if is_chub else "janny"
            start_page = 1
            if qs.get("page") and qs["page"][0].isdigit():
                start_page = max(1, int(qs["page"][0]))
            q_param = (qs.get("query") or qs.get("search") or [""])[0]

            jobs.append(
                {
                    "label": f"[Quick URL] {q_param or parsed.path or parsed.netloc} (p.{start_page})",
                    "query": q_param,
                    "tags": [],
                    "sourceUrl": q_raw,
                    "platform": detected_plat,
                    "startPage": start_page,
                }
            )
            return jobs, direct_cards

        if q_raw or (q_tag_raw and q_tag_raw != "-- Any Tag --"):
            alias = q_tag_raw.split("|")[0].strip().lower() if q_tag_raw != "-- Any Tag --" else ""
            tag_obj = ALIAS_LOOKUP.get(alias)
            tag_suffix = f" ({tag_obj['full']})" if tag_obj else ""
            jobs.append(
                {
                    "label": f"[Quick] {q_raw or '(All)'}{tag_suffix}".strip(),
                    "query": q_raw,
                    "tags": [tag_obj] if tag_obj else [],
                    "startPage": 1,
                }
            )
            return jobs, direct_cards

        if self.parsed_file:
            pf = self.parsed_file
            for term in pf["globalTerms"]:
                jobs.append(
                    {
                        "label": f'[Global] "{term}"',
                        "query": term,
                        "tags": list(pf["globalTags"]),
                        "startPage": 1,
                    }
                )
            for tog in pf["toggles"]:
                var = self.toggle_vars.get(tog["id"])
                if var and not var.get():
                    continue
                merged_tags = list(pf["globalTags"])
                for t in tog["tags"]:
                    if not any(x["label"] == t["label"] for x in merged_tags):
                        merged_tags.append(t)
                for term in tog["terms"]:
                    jobs.append(
                        {
                            "label": f'[{tog["name"]}] "{term}"',
                            "query": term,
                            "tags": merged_tags,
                            "startPage": 1,
                        }
                    )
            return jobs, direct_cards

        if self.resume_queue is not None:
            return jobs, direct_cards

        return [
            {
                "label": f"[{self.platform.upper()}] Default Browse",
                "query": "",
                "tags": [],
                "startPage": 1,
            }
        ], direct_cards

    def refresh_summary_ui(self):
        plat_label = "Chub.ai" if self.platform == "chub" else "JannyAI"
        excl_str = (
            f" | Excluding {len(self.engine.reference_excluded_ids)} loaded bot IDs"
            if self.engine.reference_excluded_ids
            else ""
        )

        for widget in self.toggles_frame.winfo_children():
            widget.destroy()
        self.toggles_frame.pack_forget()

        q_raw = self.var_quick_query.get().strip()
        is_single, single_plat, single_id = is_single_character_url(q_raw)
        if is_single:
            self.lbl_mode.configure(text=f"Direct Card ({single_plat.upper()})")
            self.lbl_meta.configure(text=f"Single Character URL Mode: {single_id}{excl_str}")
            return

        if re.match(r"^https?://", q_raw, re.IGNORECASE):
            jobs, _ = self.compute_active_jobs_and_direct_cards()
            job = jobs[-1]
            self.lbl_mode.configure(text=f"Quick URL ({job['platform'].upper()} p.{job['startPage']})")
            self.lbl_meta.configure(text=f"Full Search URL Mode: {q_raw}{excl_str}")
            return

        if self.resume_queue is not None and not self.parsed_file:
            s_cnt = len(self.resume_search_jobs)
            b_cnt = len(self.resume_queue)
            self.lbl_mode.configure(text=f"Resume: {s_cnt} Search(es) + {b_cnt} Bot(s)")
            self.lbl_meta.configure(
                text=f"Resume File: {self.resume_title or 'Saved Queue'}{excl_str}\n"
                f"Remaining Work: {s_cnt} unscanned search URL(s) + {b_cnt} queued bot URL(s)."
            )
            return

        jobs, _ = self.compute_active_jobs_and_direct_cards()
        if not self.parsed_file:
            self.lbl_mode.configure(text=f"{plat_label}: {jobs[0]['label'] if jobs else 'Default'}")
            self.lbl_meta.configure(
                text=f"Target: {plat_label}{excl_str}. Paste a search or character URL, type a search term, or load a Search/Resume .txt."
            )
            return

        pf = self.parsed_file
        self.lbl_mode.configure(text=f"{plat_label}: {len(jobs)} Search Term(s)")
        g_tags = ", ".join(t["label"] for t in pf["globalTags"]) or "None"
        self.lbl_meta.configure(
            text=f"Search .txt: {pf['title'] or '(Untitled)'}{excl_str} | Global Tags: {g_tags} | Global Terms: {len(pf['globalTerms'])}"
        )

        if pf["toggles"]:
            self.toggles_frame.pack(fill="x", pady=(6, 0))
            for idx, tog in enumerate(pf["toggles"]):
                if tog["id"] not in self.toggle_vars:
                    self.toggle_vars[tog["id"]] = tk.BooleanVar(value=True)
                cb = tk.Checkbutton(
                    self.toggles_frame,
                    text=f"{tog['name']} ({len(tog['terms'])} terms)",
                    variable=self.toggle_vars[tog["id"]],
                    bg="#101624",
                    fg="#e2e8f0",
                    selectcolor="#1e293b",
                    activebackground="#101624",
                    activeforeground="white",
                    font=("Segoe UI", 8, "bold"),
                    command=self.refresh_summary_ui,
                )
                cb.grid(row=idx // 2, column=idx % 2, sticky="w", padx=6, pady=1)

    def load_search_txt(self):
        path = filedialog.askopenfilename(filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")])
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            parsed = parse_search_txt_file(f.read())
        self.resume_queue = None
        self.resume_search_jobs = []
        self.resume_title = ""
        self.toggle_vars.clear()
        self.parsed_file = parsed
        self.var_quick_query.set("")
        self.var_quick_tag.set("-- Any Tag --")
        self.refresh_summary_ui()
        self.log(
            "ok",
            f'Loaded Search .txt "{os.path.basename(path)}": {len(parsed["globalTerms"])} global term(s), {len(parsed["toggles"])} toggle(s).',
        )
        for w in parsed["warnings"]:
            self.log("warn", f"[Parser] {w}")

    def load_resume_txt(self):
        path = filedialog.askopenfilename(filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")])
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            cards, search_jobs, meta = parse_resume_txt_file(f.read())
        if not cards and not search_jobs:
            self.log(
                "err",
                f'No valid character URLs or @search_url entries found in "{os.path.basename(path)}".',
            )
            return
        self.parsed_file = None
        self.resume_queue = cards
        self.resume_search_jobs = search_jobs
        self.resume_title = meta["title"] or os.path.basename(path)
        if meta["platform"] in ("janny", "chub"):
            self.set_platform(meta["platform"])
        if meta["hideBot"] is not None:
            self.var_hidebot.set(meta["hideBot"])
        if meta["sort"]:
            self.var_sort.set(meta["sort"])
        self.refresh_summary_ui()
        self.log(
            "ok",
            f'Loaded Resume .txt "{os.path.basename(path)}": {len(search_jobs)} search URL(s) + {len(cards)} bot URL(s).',
        )

    def load_exclude_txt(self):
        path = filedialog.askopenfilename(filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")])
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            cards, _, _ = parse_resume_txt_file(f.read())
        added = 0
        with self.engine.lock:
            for c in cards:
                if c["id"] not in self.engine.reference_excluded_ids:
                    self.engine.reference_excluded_ids.add(c["id"])
                    added += 1
        self.refresh_summary_ui()
        self.log("ok", f'Loaded "{os.path.basename(path)}" into Exclude List (+{added} bot IDs).')

    def clear_loaded_files(self):
        self.parsed_file = None
        self.resume_queue = None
        self.resume_search_jobs = []
        self.resume_title = ""
        self.toggle_vars.clear()
        with self.engine.lock:
            self.engine.reference_excluded_ids.clear()
        self.var_quick_query.set("")
        self.var_quick_tag.set("-- Any Tag --")
        self.refresh_summary_ui()
        self.log("info", "Cleared loaded files, exclude list, and quick search.")

    def collect_config(self) -> dict:
        def safe_int(val, default):
            try:
                return max(0, int(val))
            except Exception:
                return default

        self.commit_manual_auth_fields(save=False)

        raw_bl = self.var_blacklist.get()
        bl_terms = [x.strip().lower() for x in raw_bl.split(",") if x.strip()]

        q_raw = self.var_quick_query.get().strip()
        base_label = "quick_url" if re.match(r"^https?://", q_raw, re.I) else (q_raw or "cards")

        return {
            "platform": self.platform,
            "output_dir": self.var_outdir.get().strip() or os.path.abspath("downloaded_cards"),
            "base_name": (self.parsed_file or {}).get("title") or self.resume_title or base_label,
            "max_pages": safe_int(self.var_maxpages.get(), 0),
            "concurrency": max(1, min(16, safe_int(self.var_concurrency.get(), 4))),
            "page_delay_ms": safe_int(self.var_pagedelay.get(), 250),
            "char_delay_ms": safe_int(self.var_chardelay.get(), 250),
            "min_tokens": safe_int(self.var_mintokens.get(), 0),
            "max_tokens": safe_int(self.var_maxtokens.get(), 0),
            "sort_order": self.var_sort.get().strip(),
            "filename_format": self.var_fnfmt.get().strip() or "title_id",
            "blacklist_terms": bl_terms,
            "auto_save_every": safe_int(self.var_autosave.get(), 100),
            "hide_low_quality": self.var_hidebot.get(),
            "skip_history": self.var_skiphist.get(),
            "download_png": self.var_dlpng.get(),
            "download_card_json": self.var_dlcardjson.get(),
            "auto_save_urls": self.var_saveurls.get(),
            "auto_save_resume": self.var_autoresume.get(),
            "export_master_json": self.var_masterjson.get(),
            "cf_clearance": self.var_cf_cookie.get().strip(),
            "custom_ua": self.var_custom_ua.get().strip(),
            "chub_token": self.var_chub_token.get().strip(),
            "cdp_url": self.var_cdp_url.get().strip() or "http://localhost:9222",
            "auto_cdp": self.var_auto_cdp.get(),
        }

    def start_run(self):
        cfg = self.collect_config()
        jobs, preloaded = self.compute_active_jobs_and_direct_cards()
        if not jobs and not preloaded:
            messagebox.showwarning("Nothing to Run", "Enable at least one search term or load a Resume .txt file.")
            return
        threading.Thread(target=self.engine.run, args=(jobs, preloaded, cfg), daemon=True).start()

    def toggle_pause(self):
        if self.engine.status in ("DISCOVERING", "DOWNLOADING"):
            self._prev_status = self.engine.status
            self.engine.status = "PAUSED"
            self.engine.pause_event.clear()
            self.set_status("PAUSED")
            self.log("warn", "Execution paused across all worker threads.")
        elif self.engine.status == "PAUSED":
            self.engine.status = getattr(self, "_prev_status", "DOWNLOADING")
            self.engine.pause_event.set()
            self.set_status(self.engine.status)
            self.log("info", "Execution resumed across all worker threads.")

    def stop_run(self):
        self.engine.stop_requested = True
        self.engine.pause_event.set()
        self.log("warn", "Stop requested — stopping independent threads and saving Resume .txt...")

    def manual_export_urls(self):
        self.engine.export_discovered_urls_txt(self.collect_config())

    def manual_export_resume(self):
        self.engine.export_resume_txt(self.collect_config(), "Manual Checkpoint")

    def manual_export_failed(self):
        self.engine.export_failed_txt(self.collect_config())

    def on_close(self):
        if self.engine.status in ("DISCOVERING", "DOWNLOADING", "PAUSED"):
            if not messagebox.askyesno(
                "Active Download",
                "A download run is still active. Stop workers, save progress, and exit?",
            ):
                return
            self.engine.stop_requested = True
            self.engine.pause_event.set()
        self.commit_manual_auth_fields(save=True)
        self.engine.save_history()
        self.root.destroy()

    def run_mainloop(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = DownloaderApp()
    app.run_mainloop()