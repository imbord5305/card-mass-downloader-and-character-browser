import json
import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from io import BytesIO
from tkinter import filedialog, ttk

from bs4 import BeautifulSoup
from PIL import Image, ImageTk

from card_utils import extract_chara_metadata_from_png, normalize_to_v2_card
from config import ALIAS_LOOKUP, TAG_LEGEND, estimate_card_tokens, sanitize_filename


class CardBrowserPanel:
    def __init__(self, parent, app):
        self.app = app
        self.engine = app.engine
        self.root = app.root

        self.source = "local"  # "local" | "janny" | "chub"
        self.current_page = 1
        self.total_pages = 1
        self.all_local_cards = []
        self.displayed_cards = []
        self.selected_card = None
        self.selected_v2 = None
        self.selected_png_bytes = None
        self.preview_photo = None

        self.frame = tk.Frame(parent, bg="#14141f", padx=12, pady=10)
        self._build_ui()

    def _build_ui(self):
        top_bar = tk.Frame(self.frame, bg="#0f172a", padx=10, pady=8, highlightbackground="#2e2e48", highlightthickness=1)
        top_bar.pack(fill="x", pady=(0, 8))

        tk.Label(top_bar, text="Source:", bg="#0f172a", fg="#cbd5e1", font=("Segoe UI", 9, "bold")).pack(side="left")
        self.btn_src_local = tk.Button(top_bar, text="Local Folder", bg="#7c3aed", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, command=lambda: self.set_source("local"))
        self.btn_src_local.pack(side="left", padx=(6, 3))
        self.btn_src_janny = tk.Button(top_bar, text="JannyAI", bg="#1e293b", fg="#94a3b8", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, command=lambda: self.set_source("janny"))
        self.btn_src_janny.pack(side="left", padx=3)
        self.btn_src_chub = tk.Button(top_bar, text="Chub.ai", bg="#1e293b", fg="#94a3b8", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, command=lambda: self.set_source("chub"))
        self.btn_src_chub.pack(side="left", padx=(3, 10))

        self.var_local_dir = tk.StringVar(value=self.app.var_outdir.get())
        self.var_recursive = tk.BooleanVar(value=True)
        self.local_ctrl_frame = tk.Frame(top_bar, bg="#0f172a")
        self.local_ctrl_frame.pack(side="left", fill="x", expand=True)
        tk.Entry(self.local_ctrl_frame, textvariable=self.var_local_dir, bg="#1e293b", fg="#f8fafc", insertbackground="white", relief="flat", font=("Segoe UI", 8)).pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(self.local_ctrl_frame, text="Folder...", bg="#334155", fg="white", relief="flat", font=("Segoe UI", 8), padx=6, command=self.choose_local_folder).pack(side="left", padx=2)
        tk.Checkbutton(self.local_ctrl_frame, text="Subfolders", variable=self.var_recursive, bg="#0f172a", fg="#94a3b8", selectcolor="#1e293b", activebackground="#0f172a", font=("Segoe UI", 8), command=self.refresh_browser).pack(side="left", padx=4)

        nav_bar = tk.Frame(self.frame, bg="#0f172a", padx=10, pady=7, highlightbackground="#2e2e48", highlightthickness=1)
        nav_bar.pack(fill="x", pady=(0, 8))

        tk.Label(nav_bar, text="Search:", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 9)).pack(side="left")
        self.var_search = tk.StringVar()
        ent_search = tk.Entry(nav_bar, textvariable=self.var_search, bg="#1e293b", fg="#f8fafc", insertbackground="white", relief="flat", font=("Segoe UI", 9), width=24)
        ent_search.pack(side="left", padx=(4, 8))
        ent_search.bind("<Return>", lambda _: self.on_search_trigger())

        self.var_tag = tk.StringVar(value="-- Any Tag --")
        tag_choices = ["-- Any Tag --"] + [f"{t['aliases'][0]} | {t['label']}" for t in TAG_LEGEND]
        self.cmb_tag = ttk.Combobox(nav_bar, textvariable=self.var_tag, values=tag_choices, state="readonly", width=18)
        self.cmb_tag.pack(side="left", padx=(0, 6))
        self.cmb_tag.bind("<<ComboboxSelected>>", lambda _: self.on_search_trigger())

        self.var_sort = tk.StringVar(value="popular")
        self.cmb_sort = ttk.Combobox(nav_bar, textvariable=self.var_sort, values=["popular", "newest", "trending", "tokens", "name"], state="readonly", width=10)
        self.cmb_sort.pack(side="left", padx=(0, 6))
        self.cmb_sort.bind("<<ComboboxSelected>>", lambda _: self.on_search_trigger())

        tk.Button(nav_bar, text="Refresh / Search", bg="#2563eb", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=9, pady=2, command=self.on_search_trigger).pack(side="left", padx=(0, 8))

        self.btn_next = tk.Button(nav_bar, text="Next >", bg="#334155", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, command=self.next_page)
        self.btn_next.pack(side="right")
        self.lbl_page = tk.Label(nav_bar, text="Page 1 / 1", bg="#0f172a", fg="#cbd5e1", font=("Segoe UI", 8, "bold"), padx=8)
        self.lbl_page.pack(side="right")
        self.btn_prev = tk.Button(nav_bar, text="< Prev", bg="#334155", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, command=self.prev_page)
        self.btn_prev.pack(side="right")

        paned = tk.PanedWindow(self.frame, orient="horizontal", bg="#14141f", sashwidth=6, sashrelief="flat")
        paned.pack(fill="both", expand=True)

        left_wrap = tk.Frame(paned, bg="#0f172a", highlightbackground="#2e2e48", highlightthickness=1)
        paned.add(left_wrap, minsize=340, width=430)

        self.lbl_list_status = tk.Label(left_wrap, text="0 cards loaded", bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 8, "bold"), anchor="w", padx=8, pady=4)
        self.lbl_list_status.pack(fill="x")

        list_body = tk.Frame(left_wrap, bg="#0f172a")
        list_body.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(list_body, bg="#0f172a", highlightthickness=0)
        self.scrollbar = tk.Scrollbar(list_body, orient="vertical", command=self.canvas.yview)
        self.cards_container = tk.Frame(self.canvas, bg="#0f172a")

        self.cards_container.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas_window = self.canvas.create_window((0, 0), window=self.cards_container, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfig(self.canvas_window, width=e.width))
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        right_wrap = tk.Frame(paned, bg="#0f172a", highlightbackground="#2e2e48", highlightthickness=1, padx=10, pady=8)
        paned.add(right_wrap, minsize=360)

        top_insp = tk.Frame(right_wrap, bg="#0f172a")
        top_insp.pack(fill="x", pady=(0, 8))

        self.lbl_avatar = tk.Label(top_insp, text="No Card\nSelected", bg="#1e293b", fg="#64748b", width=16, height=8, font=("Segoe UI", 8))
        self.lbl_avatar.pack(side="left", padx=(0, 10))

        meta_col = tk.Frame(top_insp, bg="#0f172a")
        meta_col.pack(side="left", fill="both", expand=True)

        self.lbl_insp_title = tk.Label(meta_col, text="Select a character card", bg="#0f172a", fg="#f8fafc", font=("Segoe UI", 12, "bold"), anchor="w", wraplength=340, justify="left")
        self.lbl_insp_title.pack(fill="x")

        self.lbl_insp_sub = tk.Label(meta_col, text="Creator: -- | Tokens: -- | Source: --", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8), anchor="w")
        self.lbl_insp_sub.pack(fill="x", pady=(2, 4))

        self.lbl_insp_tags = tk.Label(meta_col, text="Tags: --", bg="#0f172a", fg="#a5b4fc", font=("Segoe UI", 8), anchor="w", wraplength=340, justify="left")
        self.lbl_insp_tags.pack(fill="x", pady=(0, 6))

        act_row = tk.Frame(meta_col, bg="#0f172a")
        act_row.pack(fill="x")
        self.btn_dl_card = tk.Button(act_row, text="Download Card (PNG + JSON)", bg="#7c3aed", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=9, pady=4, state="disabled", command=self.download_selected_card)
        self.btn_dl_card.pack(side="left", padx=(0, 5))
        self.btn_export_v2 = tk.Button(act_row, text="Export V2 .json", bg="#0d9488", fg="white", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=4, state="disabled", command=self.export_selected_json)
        self.btn_export_v2.pack(side="left", padx=(0, 5))
        self.btn_open_ext = tk.Button(act_row, text="Open URL / Folder", bg="#334155", fg="white", relief="flat", font=("Segoe UI", 8), padx=8, pady=4, state="disabled", command=self.open_selected_location)
        self.btn_open_ext.pack(side="left")

        self.insp_nb = ttk.Notebook(right_wrap)
        self.insp_nb.pack(fill="both", expand=True)

        self.insp_texts = {}
        for tab_key, tab_title in [
            ("description", "Description"),
            ("personality", "Personality"),
            ("scenario", "Scenario"),
            ("first_mes", "First Message"),
            ("mes_example", "Examples"),
            ("raw_json", "V2 JSON"),
        ]:
            t_frame = tk.Frame(self.insp_nb, bg="#090d16")
            self.insp_nb.add(t_frame, text=tab_title)
            txt = tk.Text(t_frame, bg="#090d16", fg="#e2e8f0", font=("Consolas", 9), relief="flat", wrap="word", padx=8, pady=8, state="disabled")
            txt.pack(side="left", fill="both", expand=True)
            sb = tk.Scrollbar(t_frame, command=txt.yview)
            sb.pack(side="right", fill="y")
            txt.configure(yscrollcommand=sb.set)
            self.insp_texts[tab_key] = txt

    def _on_mousewheel(self, event):
        if self.frame.winfo_ismapped():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def set_source(self, src: str):
        self.source = src
        self.current_page = 1
        self.btn_src_local.configure(bg="#7c3aed" if src == "local" else "#1e293b", fg="white" if src == "local" else "#94a3b8")
        self.btn_src_janny.configure(bg="#7c3aed" if src == "janny" else "#1e293b", fg="white" if src == "janny" else "#94a3b8")
        self.btn_src_chub.configure(bg="#0284c7" if src == "chub" else "#1e293b", fg="white" if src == "chub" else "#94a3b8")
        self.refresh_browser()

    def choose_local_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.var_local_dir.get())
        if chosen:
            self.var_local_dir.set(chosen)
            if self.source == "local":
                self.refresh_browser()

    def on_search_trigger(self):
        self.current_page = 1
        self.refresh_browser()

    def prev_page(self):
        if self.current_page > 1:
            self.current_page -= 1
            if self.source == "local":
                self.render_local_page()
            else:
                self.refresh_browser()

    def next_page(self):
        if self.current_page < self.total_pages:
            self.current_page += 1
            if self.source == "local":
                self.render_local_page()
            else:
                self.refresh_browser()

    def refresh_browser(self):
        if self.source == "local":
            self.scan_local_cards()
        else:
            self.fetch_remote_cards()

    def scan_local_cards(self):
        folder = self.var_local_dir.get().strip() or self.app.var_outdir.get().strip()
        if not os.path.isdir(folder):
            self.all_local_cards = []
            self.render_card_list([])
            self.lbl_list_status.configure(text=f"Folder not found: {folder}")
            return

        self.lbl_list_status.configure(text="Scanning local character cards...")

        def _worker():
            found = []
            seen_stems = set()
            walker = os.walk(folder) if self.var_recursive.get() else [(folder, [], os.listdir(folder))]

            for root_dir, _, files in walker:
                sorted_files = sorted(files, key=lambda fn: (0 if fn.lower().endswith(".png") else 1, fn.lower()))
                for fn in sorted_files:
                    low = fn.lower()
                    if not (low.endswith(".png") or low.endswith(".json")):
                        continue
                    full_path = os.path.join(root_dir, fn)
                    stem_key = os.path.join(root_dir, os.path.splitext(fn)[0]).lower()
                    if stem_key in seen_stems:
                        continue

                    v2_obj = None
                    try:
                        if low.endswith(".png"):
                            with open(full_path, "rb") as f:
                                raw_bytes = f.read()
                            meta = extract_chara_metadata_from_png(raw_bytes)
                            if not meta:
                                continue
                            v2_obj = normalize_to_v2_card(meta, fallback_name=os.path.splitext(fn)[0], fallback_source=full_path)
                        else:
                            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                                raw_json = json.load(f)
                            if not isinstance(raw_json, dict) or not any(
                                k in raw_json or (isinstance(raw_json.get("data"), dict) and k in raw_json["data"])
                                for k in ("name", "description", "first_mes")
                            ):
                                continue
                            v2_obj = normalize_to_v2_card(raw_json, fallback_name=os.path.splitext(fn)[0], fallback_source=full_path)
                    except Exception:
                        continue

                    seen_stems.add(stem_key)
                    data = v2_obj["data"]
                    tok_est = estimate_card_tokens(v2_obj)
                    mtime = os.path.getmtime(full_path)
                    found.append({
                        "id": f"local:{full_path}",
                        "platform": "local",
                        "localPath": full_path,
                        "url": full_path,
                        "title": data.get("name") or os.path.splitext(fn)[0],
                        "creator": data.get("creator") or "Local",
                        "tokens": f"~{tok_est} Tokens" if tok_est else "Unknown",
                        "tokenNum": tok_est,
                        "mtime": mtime,
                        "snippet": (data.get("description") or "")[:180].replace("\n", " "),
                        "tags": data.get("tags") or [],
                        "v2CardData": v2_obj,
                    })

            self.root.after(0, lambda: self._on_local_scan_complete(found))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_local_scan_complete(self, cards: list):
        self.all_local_cards = cards
        self.render_local_page()

    def render_local_page(self):
        q = self.var_search.get().strip().lower()
        tag_sel = self.var_tag.get().strip()
        tag_filter = ""
        if tag_sel and tag_sel != "-- Any Tag --":
            alias = tag_sel.split("|")[0].strip().lower()
            entry = ALIAS_LOOKUP.get(alias)
            tag_filter = (entry["label"] if entry else alias).lower()

        filtered = []
        for c in self.all_local_cards:
            if tag_filter and not any(tag_filter in str(t).lower() for t in (c.get("tags") or [])):
                continue
            if q:
                hay = f"{c['title']} {c['creator']} {c['snippet']} {' '.join(str(t) for t in c['tags'])}".lower()
                if q not in hay:
                    continue
            filtered.append(c)

        sort_by = self.var_sort.get()
        if sort_by == "name":
            filtered.sort(key=lambda x: x["title"].lower())
        elif sort_by == "tokens":
            filtered.sort(key=lambda x: x.get("tokenNum", 0), reverse=True)
        else:
            filtered.sort(key=lambda x: x.get("mtime", 0), reverse=True)

        per_page = 30
        self.total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
        self.current_page = min(self.current_page, self.total_pages)
        start = (self.current_page - 1) * per_page
        page_slice = filtered[start : start + per_page]

        self.lbl_page.configure(text=f"Page {self.current_page} / {self.total_pages}")
        self.lbl_list_status.configure(text=f"Local: {len(filtered)} matching card(s) (showing {len(page_slice)})")
        self.render_card_list(page_slice)

    def fetch_remote_cards(self):
        cfg = self.app.collect_config()
        cfg["platform"] = self.source
        sort_val = self.var_sort.get()
        cfg["sort_order"] = "" if sort_val == "name" else sort_val

        q_raw = self.var_search.get().strip()
        tag_sel = self.var_tag.get().strip()
        tags = []
        if tag_sel and tag_sel != "-- Any Tag --":
            alias = tag_sel.split("|")[0].strip().lower()
            if alias in ALIAS_LOOKUP:
                tags.append(ALIAS_LOOKUP[alias])

        job = {
            "label": f"[Browser] {q_raw or 'Browse'}",
            "query": q_raw,
            "tags": tags,
            "platform": self.source,
            "startPage": self.current_page,
        }
        if re.match(r"^https?://", q_raw, re.I):
            job["sourceUrl"] = q_raw

        self.lbl_list_status.configure(text=f"Fetching {self.source.upper()} page {self.current_page}...")

        def _worker():
            try:
                session = self.engine.get_thread_session(cfg)
                page_url = self.engine.build_search_url(job, self.current_page, cfg)
                if self.source == "chub":
                    cards, det_pages = self.engine.fetch_chub_search_page(session, page_url, self.current_page, job["label"], cfg)
                else:
                    resp = self.engine.fetch_with_retry(session, page_url, cfg)
                    soup = BeautifulSoup(resp.text, "html.parser")
                    det_pages = self.engine.get_total_pages_janny(soup)
                    cards = self.engine.extract_cards_from_janny_soup(soup, job["label"])
                self.root.after(0, lambda: self._on_remote_loaded(cards, det_pages))
            except Exception as exc:
                self.root.after(0, lambda: self.lbl_list_status.configure(text=f"Error: {exc}"))
                self.app.log("err", f"[Browser] {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_remote_loaded(self, cards: list, det_pages: int):
        self.total_pages = max(1, det_pages)
        self.lbl_page.configure(text=f"Page {self.current_page} / {self.total_pages}")
        self.lbl_list_status.configure(text=f"{self.source.upper()}: {len(cards)} card(s) on page {self.current_page}")
        self.render_card_list(cards)

    def render_card_list(self, cards: list):
        self.displayed_cards = cards
        for w in self.cards_container.winfo_children():
            w.destroy()
        self.canvas.yview_moveto(0)

        if not cards:
            tk.Label(self.cards_container, text="No character cards found.", bg="#0f172a", fg="#64748b", font=("Segoe UI", 9), pady=24).pack()
            return

        for card in cards:
            is_saved = card["id"] in self.engine.history_ids or card["platform"] == "local"
            row = tk.Frame(self.cards_container, bg="#1e293b", padx=8, pady=6, highlightbackground="#334155", highlightthickness=1, cursor="hand2")
            row.pack(fill="x", padx=6, pady=3)

            badge = " [LOCAL]" if card["platform"] == "local" else (" [SAVED]" if is_saved else "")
            title_lbl = tk.Label(row, text=f"{card['title']}{badge}", bg="#1e293b", fg="#4ade80" if is_saved else "#f8fafc", font=("Segoe UI", 9, "bold"), anchor="w")
            title_lbl.pack(fill="x")

            tags_str = ", ".join(str(t) for t in (card.get("tags") or [])[:6])
            sub_lbl = tk.Label(row, text=f"{card.get('tokens', 'Unknown')}  |  {tags_str or 'No tags'}", bg="#1e293b", fg="#93c5fd", font=("Segoe UI", 7), anchor="w")
            sub_lbl.pack(fill="x")

            if card.get("snippet"):
                snip_lbl = tk.Label(row, text=card["snippet"][:140], bg="#1e293b", fg="#94a3b8", font=("Segoe UI", 8), anchor="w", wraplength=380, justify="left")
                snip_lbl.pack(fill="x", pady=(2, 0))

            for widget in (row, title_lbl, sub_lbl, *row.winfo_children()):
                widget.bind("<Button-1>", lambda e, c=card: self.select_card(c))

    def select_card(self, card: dict):
        self.selected_card = card
        self.selected_v2 = None
        self.selected_png_bytes = None

        self.lbl_insp_title.configure(text=card["title"])
        self.lbl_insp_sub.configure(text=f"Creator: {card.get('creator', '--')} | {card.get('tokens', '--')} | Platform: {card['platform'].upper()}")
        self.lbl_insp_tags.configure(text=f"Tags: {', '.join(str(t) for t in (card.get('tags') or [])) or 'None'}")
        self.btn_open_ext.configure(state="normal")

        if card["platform"] == "local":
            self.btn_dl_card.configure(state="disabled")
            self.btn_export_v2.configure(state="normal")
            v2_obj = card.get("v2CardData") or {}
            png_bytes = None
            if card.get("localPath", "").lower().endswith(".png"):
                try:
                    with open(card["localPath"], "rb") as f:
                        png_bytes = f.read()
                except Exception:
                    pass
            self._populate_inspector(v2_obj, png_bytes)
            return

        self.btn_dl_card.configure(state="normal")
        self.btn_export_v2.configure(state="disabled")
        self.lbl_insp_sub.configure(text=f"Loading full V2 card data from {card['platform'].upper()}...")

        def _hydrate():
            try:
                cfg = self.app.collect_config()
                v2_obj, png_bytes, merged_tags, creator = self.engine.fetch_character_details(card, cfg)
                self.root.after(0, lambda: self._on_remote_hydrated(card, v2_obj, png_bytes, merged_tags, creator))
            except Exception as exc:
                self.root.after(0, lambda: self.lbl_insp_sub.configure(text=f"Preview fetch error: {exc}"))

        threading.Thread(target=_hydrate, daemon=True).start()

    def _on_remote_hydrated(self, card: dict, v2_obj: dict, png_bytes: bytes | None, merged_tags: list, creator: str):
        if self.selected_card and self.selected_card["id"] != card["id"]:
            return
        self.lbl_insp_sub.configure(text=f"Creator: {creator} | {card.get('tokens', '--')} | Platform: {card['platform'].upper()}")
        self.lbl_insp_tags.configure(text=f"Tags: {', '.join(str(t) for t in merged_tags) or 'None'}")
        self.btn_export_v2.configure(state="normal")
        self._populate_inspector(v2_obj, png_bytes)

    def _populate_inspector(self, v2_obj: dict, png_bytes: bytes | None):
        self.selected_v2 = v2_obj
        self.selected_png_bytes = png_bytes
        data = v2_obj.get("data") if isinstance(v2_obj.get("data"), dict) else v2_obj

        if png_bytes:
            try:
                pil_img = Image.open(BytesIO(png_bytes)).convert("RGBA")
                pil_img.thumbnail((115, 150))
                self.preview_photo = ImageTk.PhotoImage(pil_img)
                self.lbl_avatar.configure(image=self.preview_photo, text="", width=115, height=150)
            except Exception:
                self.lbl_avatar.configure(image="", text="Image\nError", width=16, height=8)
        else:
            self.lbl_avatar.configure(image="", text="JSON\nOnly", width=16, height=8)

        alt_greetings = data.get("alternate_greetings") or []
        first_mes_text = data.get("first_mes") or ""
        if alt_greetings:
            alt_block = "\n\n".join(f"--- Alternate Greeting #{i+1} ---\n{g}" for i, g in enumerate(alt_greetings))
            first_mes_text = f"{first_mes_text}\n\n{alt_block}".strip()

        field_map = {
            "description": data.get("description") or "",
            "personality": data.get("personality") or "",
            "scenario": data.get("scenario") or "",
            "first_mes": first_mes_text,
            "mes_example": data.get("mes_example") or "",
            "raw_json": json.dumps(v2_obj, indent=2, ensure_ascii=False),
        }
        for key, content in field_map.items():
            widget = self.insp_texts[key]
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("1.0", content or "(Empty)")
            widget.configure(state="disabled")

    def download_selected_card(self):
        if not self.selected_card or self.selected_card["platform"] == "local":
            return
        card = dict(self.selected_card)
        cfg = self.app.collect_config()
        cfg["download_png"] = True

        def _worker():
            res = self.engine.process_single_character(card, 1, 1, cfg)
            self.engine.save_history()
            self.root.after(0, lambda: self.app.lbl_history.configure(text=f"History: {len(self.engine.history_ids)}"))
            if "error" not in res:
                self.app.log("ok", f"[Browser] Downloaded {res['title']} -> {cfg['output_dir']}")

        threading.Thread(target=_worker, daemon=True).start()

    def export_selected_json(self):
        if not self.selected_v2 or not self.selected_card:
            return
        default_name = f"{sanitize_filename(self.selected_card['title'])}.json"
        save_path = filedialog.asksaveasfilename(defaultextension=".json", initialfile=default_name, filetypes=[("JSON Files", "*.json")])
        if save_path:
            with open(save_path, "w", encoding="utf-8") as f:
                json.dump(self.selected_v2, f, indent=2, ensure_ascii=False)
            self.app.log("ok", f"[Browser] Exported V2 JSON: {os.path.basename(save_path)}")

    def open_selected_location(self):
        if not self.selected_card:
            return
        target = self.selected_card.get("localPath") or self.selected_card.get("url")
        if not target:
            return
        try:
            if os.path.exists(target):
                folder = os.path.dirname(os.path.abspath(target))
                if sys.platform.startswith("win"):
                    os.startfile(folder)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", folder])
                else:
                    subprocess.Popen(["xdg-open", folder])
            else:
                import webbrowser
                webbrowser.open(target)
        except Exception as exc:
            self.app.log("err", f"Failed to open target: {exc}")