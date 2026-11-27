import concurrent.futures
import json
import os
import queue
import re
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests

from auth_manager import SessionAuthManager
from card_utils import (
    embed_chara_metadata_in_png,
    extract_chara_metadata_from_png,
    image_bytes_to_clean_png,
    normalize_to_v2_card,
)
from config import (
    HISTORY_FILE,
    format_bytes,
    map_sort_to_chub,
    parse_token_numeric,
    sanitize_filename,
)


class ScraperEngine:
    def __init__(self, ui_callback, auth_manager: SessionAuthManager):
        self.ui = ui_callback
        self.auth = auth_manager
        self.lock = threading.Lock()
        self.history_lock = threading.Lock()
        self.thread_local = threading.local()
        self.run_id = 0

        self.pause_event = threading.Event()
        self.pause_event.set()
        self.stop_requested = False
        self.status = "IDLE"
        self.scanning_active = False

        self.history_ids = self.load_history()
        self.reference_excluded_ids = set()

        self.discovered_queue = []
        self.completed_ids = set()
        self.failed_cards = []
        self.all_results = []
        self.job_progress_map = {}

        self.pages_fetched = 0
        self.pages_failed = 0
        self.total_planned_pages = 0
        self.skipped_by_filter = 0
        self.png_downloaded = 0
        self.png_failed = 0
        self.total_png_bytes = 0
        self.start_time = 0.0

    def create_session(self, cfg: dict):
        self.auth.sync_manual_fields(
            cfg.get("cf_clearance"),
            cfg.get("custom_ua"),
            cfg.get("chub_token"),
        )
        session = curl_requests.Session(impersonate="chrome")
        self.auth.apply_to_session(session)
        return session

    def get_thread_session(self, cfg: dict):
        """Returns a persistent keep-alive HTTP/2 session dedicated to the calling worker thread."""
        sess = getattr(self.thread_local, "session", None)
        sess_run_id = getattr(self.thread_local, "run_id", -1)
        if sess is None or sess_run_id != self.run_id:
            sess = self.create_session(cfg)
            self.thread_local.session = sess
            self.thread_local.run_id = self.run_id
        else:
            self.auth.apply_to_session(sess)
        return sess

    def fetch_with_retry(self, session, url: str, cfg: dict, max_retries: int = 3, is_json: bool = False):
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        req_headers = {}

        if "chub.ai" in host or "charhub.io" in host:
            req_headers["Origin"] = "https://chub.ai"
            req_headers["Referer"] = "https://chub.ai/"
            if is_json:
                req_headers["Accept"] = "application/json, text/plain, */*"
        elif "jannyai.com" in host:
            req_headers["Referer"] = "https://jannyai.com/"
            req_headers["Sec-Fetch-Dest"] = "document"
            req_headers["Sec-Fetch-Mode"] = "navigate"
            req_headers["Sec-Fetch-Site"] = "same-origin"

        last_err = None
        cdp_attempted = False

        for attempt in range(1, max_retries + 1):
            try:
                self.auth.apply_to_session(session, host)
                resp = session.get(url, headers=req_headers, timeout=25)

                if resp.status_code in (401, 403):
                    cf_mitigated = resp.headers.get("cf-mitigated", "")
                    cf_ray = resp.headers.get("cf-ray", "unknown")
                    is_cf_challenge = "challenge" in cf_mitigated.lower() or "just a moment" in resp.text.lower()

                    if cfg.get("auto_cdp") and not cdp_attempted:
                        cdp_attempted = True
                        target_origin = f"{parsed.scheme}://{parsed.netloc}/"
                        self.auth.grab_from_cdp(
                            cfg.get("cdp_url") or "http://localhost:9222",
                            target_sites=[target_origin],
                            force=False,
                        )
                        self.auth.apply_to_session(session, host)
                        continue

                    if resp.status_code == 401:
                        raise RuntimeError(
                            f"401 Unauthorized on {url}. Log into {parsed.netloc} in Chrome and click 'Grab Login & CF Cookies'."
                        )
                    if is_cf_challenge:
                        raise RuntimeError(
                            f"403 Cloudflare Challenge (cf-ray: {cf_ray}). Enable 'Auto-Grab via Chrome CDP' or click 'Grab Login & CF Cookies'."
                        )
                    raise RuntimeError(
                        f"403 WAF Block (cf-ray: {cf_ray}) on {url}. Lower thread count or refresh login cookies."
                    )

                if resp.status_code == 429 or resp.status_code >= 500:
                    raise RuntimeError(f"HTTP {resp.status_code}")

                resp.raise_for_status()
                return resp.json() if is_json else resp
            except Exception as exc:
                last_err = exc
                if attempt < max_retries:
                    time.sleep(1.0 * (2 ** (attempt - 1)))
        raise last_err

    def fetch_chub_json(self, session, path_and_query: str, cfg: dict) -> dict:
        """Queries api.chub.ai first with automatic fallback to gateway.chub.ai."""
        hosts = ["https://api.chub.ai", "https://gateway.chub.ai"]
        last_err = None
        for base in hosts:
            try:
                return self.fetch_with_retry(session, f"{base}{path_and_query}", cfg, max_retries=2, is_json=True)
            except Exception as exc:
                last_err = exc
        raise last_err

    def load_history(self) -> set:
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                    return set(json.load(f))
            except Exception:
                return set()
        return set()

    def save_history(self):
        with self.history_lock:
            try:
                with self.lock:
                    snapshot = sorted(list(self.history_ids))
                with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                    json.dump(snapshot, f)
            except Exception:
                pass

    def build_search_url(self, job: dict, page_num: int, cfg: dict) -> str:
        target_platform = job.get("platform") or cfg["platform"]

        if job.get("sourceUrl"):
            parsed = urlparse(job["sourceUrl"])
            qs = parse_qs(parsed.query, keep_blank_values=True)
            if target_platform == "janny":
                if cfg["hide_low_quality"]:
                    qs["hide_bot"] = ["checked"]
                else:
                    qs.pop("hide_bot", None)
                if cfg["sort_order"]:
                    qs["sort"] = [cfg["sort_order"]]
            qs["page"] = [str(page_num)]
            new_query = urlencode(qs, doseq=True)
            return urlunparse(parsed._replace(query=new_query))

        if target_platform == "chub":
            tags = job.get("tags") or []
            primary_tag = tags[0]["label"] if len(tags) > 0 else None
            extra_tags = ",".join(t["label"] for t in tags[1:]) if len(tags) > 1 else ""
            base_path = f"/tags/{primary_tag}" if primary_tag else "/characters"

            params = {
                "first": "48",
                "page": str(page_num),
                "namespace": "characters",
                "include_forks": "true",
                "nsfw": "true",
                "nsfw_only": "false",
                "nsfl": "true",
                "asc": "false",
                "sort": map_sort_to_chub(cfg["sort_order"]),
                "venus": "true",
                "chub": "true",
            }
            if (job.get("query") or "").strip():
                params["search"] = job["query"].strip()
            if extra_tags:
                params["tags"] = extra_tags
            if cfg["min_tokens"] > 0:
                params["min_tokens"] = str(cfg["min_tokens"])
            if cfg["max_tokens"] > 0:
                params["max_tokens"] = str(cfg["max_tokens"])
            if cfg["blacklist_terms"]:
                params["exclude_tags"] = ",".join(cfg["blacklist_terms"])
            return f"https://chub.ai{base_path}?{urlencode(params)}"

        tag_ids = ",".join(str(t["fallbackId"]) for t in (job.get("tags") or []))
        params = {
            "query": (job.get("query") or "").strip(),
            "tag_id": tag_ids,
            "page": str(page_num),
        }
        if cfg["hide_low_quality"]:
            params["hide_bot"] = "checked"
        if cfg["sort_order"]:
            params["sort"] = cfg["sort_order"]
        return f"https://jannyai.com/?{urlencode(params)}"

    def passes_user_filters(self, card: dict, cfg: dict) -> bool:
        if cfg["skip_history"]:
            with self.lock:
                if card["id"] in self.history_ids or card["id"] in self.reference_excluded_ids:
                    return False

        tok = parse_token_numeric(card.get("tokens"))
        if tok > 0:
            if cfg["min_tokens"] > 0 and tok < cfg["min_tokens"]:
                return False
            if cfg["max_tokens"] > 0 and tok > cfg["max_tokens"]:
                return False

        if cfg["blacklist_terms"]:
            haystack = f"{card.get('title', '')} {card.get('snippet', '')} {' '.join(card.get('tags') or [])}".lower()
            for bad in cfg["blacklist_terms"]:
                if bad in haystack:
                    return False

        return True

    def get_total_pages_janny(self, soup: BeautifulSoup) -> int:
        max_page = 1
        for link in soup.select("nav ul li a, a[href*='page=']"):
            href = link.get("href") or ""
            m = re.search(r"[?&]page=(\d+)", href)
            if m:
                max_page = max(max_page, int(m.group(1)))
            txt = link.get_text(strip=True)
            if txt.isdigit():
                max_page = max(max_page, int(txt))
        return max_page

    def extract_cards_from_janny_soup(self, soup: BeautifulSoup, matched_query_label: str) -> list:
        cards = []
        seen_urls = set()
        for a in soup.select('a[href^="/characters/"]'):
            href = a.get("href")
            if not href or href == "/characters/search" or href in seen_urls:
                continue
            seen_urls.add(href)

            full_url = urljoin("https://jannyai.com", href)
            m_id = re.search(r"/characters/([a-f0-9-]+)_", href, re.I)
            cid = f"janny:{m_id.group(1)}" if m_id else full_url

            h5 = a.find("h5")
            title = h5.get_text(strip=True) if h5 else "(Untitled)"
            img = a.find("img")
            avatar = img.get("src", "") if img else ""
            tok_span = a.select_one('span[title*="Tokens"]')
            tokens = tok_span.get_text(strip=True) if tok_span else "Unknown"
            snip_div = a.select_one("div.overflow-hidden")
            snippet = snip_div.get_text(strip=True) if snip_div else ""
            tags = [s.get_text(strip=True) for s in a.select("ul li span") if s.get_text(strip=True)]

            cards.append({
                "id": cid,
                "platform": "janny",
                "url": full_url,
                "title": title,
                "avatar": avatar,
                "tokens": tokens,
                "snippet": snippet,
                "tags": tags,
                "matchedQuery": matched_query_label,
            })
        return cards

    def fetch_chub_search_page(self, session, page_url: str, page_num: int, matched_query_label: str, cfg: dict):
        parsed = urlparse(page_url)
        qs = parse_qs(parsed.query)
        m_tag_path = re.match(r"^/tags/([^/]+)", parsed.path)
        m_user_path = re.match(r"^/users/([^/]+)", parsed.path)

        primary_tag = unquote(m_tag_path.group(1)) if m_tag_path else ""
        extra_tags = qs.get("tags", [""])[0]
        combined_tags = ",".join(t for t in [primary_tag, *extra_tags.split(",")] if t)

        api_params = {
            "first": qs.get("first", ["48"])[0],
            "page": str(page_num),
            "namespace": "characters",
            "include_forks": "true",
            "nsfw": "true",
            "nsfw_only": "false",
            "nsfl": "true",
            "asc": "false",
            "sort": qs.get("sort", ["default"])[0],
            "venus": "true",
            "chub": "true",
        }
        if m_user_path:
            api_params["username"] = unquote(m_user_path.group(1))
        elif qs.get("username"):
            api_params["username"] = qs["username"][0]

        if qs.get("min_tokens"):
            api_params["min_tokens"] = qs["min_tokens"][0]
        if qs.get("max_tokens"):
            api_params["max_tokens"] = qs["max_tokens"][0]
        if qs.get("search"):
            api_params["search"] = qs["search"][0]
        elif qs.get("query"):
            api_params["search"] = qs["query"][0]
        if combined_tags:
            api_params["tags"] = combined_tags
        if qs.get("exclude_tags"):
            api_params["exclude_tags"] = qs["exclude_tags"][0]

        data = self.fetch_chub_json(session, f"/search?{urlencode(api_params)}", cfg)
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        nodes = payload.get("nodes") or []
        total_count = payload.get("count") or len(nodes)
        per_page = max(1, int(api_params["first"]))
        detected_pages = max(1, (total_count + per_page - 1) // per_page)

        cards = []
        for node in nodes:
            full_path = node.get("fullPath") or f"{node.get('creator') or 'anon'}/{node.get('name') or node.get('id')}"
            creator = node.get("creator") or node.get("author") or (full_path.split("/")[0] if "/" in full_path else "ChubAI")
            full_url = f"https://chub.ai/characters/{full_path}"
            n_tok = node.get("nTokens") or node.get("n_tokens")
            raw_topics = node.get("topics") or node.get("tags") or []
            fallback_img = node.get("max_res_url") or node.get("avatar_url") or ""
            card_png_url = f"https://avatars.charhub.io/avatars/{full_path}/chara_card_v2.png"

            cards.append({
                "id": f"chub:{full_path}",
                "platform": "chub",
                "fullPath": full_path,
                "creator": creator,
                "url": full_url,
                "title": node.get("name") or "(Untitled)",
                "avatar": fallback_img or card_png_url,
                "fallbackAvatar": fallback_img,
                "tokens": f"{n_tok} Tokens" if n_tok else "Unknown",
                "snippet": node.get("tagline") or node.get("description") or "",
                "tags": raw_topics if isinstance(raw_topics, list) else [],
                "matchedQuery": matched_query_label,
            })
        return cards, detected_pages

    def build_v2_card_object(self, card: dict, merged_tags: list, sections: dict, astro_props: list, full_text: str) -> dict:
        found = {}

        def walk(obj):
            if isinstance(obj, list):
                if len(obj) == 2 and isinstance(obj[0], int):
                    walk(obj[1])
                else:
                    for item in obj:
                        walk(item)
                return
            if isinstance(obj, dict):
                for k, v in obj.items():
                    val = v[1] if (isinstance(v, list) and len(v) == 2 and isinstance(v[0], int)) else v
                    low = k.lower()
                    if isinstance(val, str) and val.strip():
                        if low in ("name", "title") and "name" not in found:
                            found["name"] = val
                        elif low in ("description", "personality", "persona", "bio") and "description" not in found:
                            found["description"] = val
                        elif low == "personality" and "personality" not in found:
                            found["personality"] = val
                        elif low in ("scenario", "setting") and "scenario" not in found:
                            found["scenario"] = val
                        elif low in ("first_mes", "first_message", "firstmessage", "greeting", "intro") and "first_mes" not in found:
                            found["first_mes"] = val
                        elif low in ("mes_example", "example_dialogue", "examples") and "mes_example" not in found:
                            found["mes_example"] = val
                        elif low in ("creator", "author", "username") and "creator" not in found:
                            found["creator"] = val
                    elif isinstance(val, (dict, list)):
                        walk(val)

        for prop in astro_props:
            walk(prop)

        sec_low = {k.lower(): v for k, v in sections.items()}
        name = found.get("name") or card.get("title") or "Unnamed Character"
        description = (
            found.get("description")
            or sec_low.get("description")
            or sec_low.get("personality")
            or sec_low.get("character definition")
            or sec_low.get("about")
            or card.get("snippet")
            or full_text
        )
        personality = found.get("personality") or sec_low.get("personality") or ""
        scenario = found.get("scenario") or sec_low.get("scenario") or sec_low.get("setting") or ""
        first_mes = (
            found.get("first_mes")
            or sec_low.get("first message")
            or sec_low.get("greeting")
            or sec_low.get("opening message")
            or ""
        )
        mes_example = (
            found.get("mes_example")
            or sec_low.get("example dialogue")
            or sec_low.get("example messages")
            or sec_low.get("examples")
            or ""
        )
        creator = (
            found.get("creator")
            or card.get("creator")
            or sec_low.get("creator")
            or sec_low.get("author")
            or ("ChubAI" if card.get("platform") == "chub" else "JannyAI")
        )

        return {
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": name,
                "description": description,
                "personality": personality,
                "scenario": scenario,
                "first_mes": first_mes,
                "mes_example": mes_example,
                "creator_notes": f"Imported from {card['url']} | Matched Query: {card.get('matchedQuery')} | Tokens: {card.get('tokens')}",
                "system_prompt": "",
                "post_history_instructions": "",
                "alternate_greetings": [],
                "tags": merged_tags,
                "creator": creator,
                "character_version": "1.0",
                "extensions": {
                    "source_platform": card.get("platform"),
                    "source_id": card["id"],
                    "source_url": card["url"],
                    "tokens": card.get("tokens"),
                    "matched_query": card.get("matchedQuery"),
                },
            },
            "name": name,
            "description": description,
            "personality": personality,
            "scenario": scenario,
            "first_mes": first_mes,
            "mes_example": mes_example,
        }

    def format_card_filename(self, card: dict, title: str, creator: str, fmt: str, ext: str) -> str:
        c_title = sanitize_filename(title)
        c_creator = sanitize_filename(creator or "Unknown")
        c_query = sanitize_filename(card.get("matchedQuery") or "search")[:30]
        short_id = sanitize_filename(re.sub(r"^(janny|chub):", "", card["id"]))[:12]

        if fmt == "creator_title":
            return f"{c_creator} - {c_title}_{short_id}.{ext}"
        if fmt == "query_title_id":
            return f"{c_query}_{c_title}_{short_id}.{ext}"
        return f"{c_title}_{short_id}.{ext}"

    def fetch_character_details(self, card: dict, cfg: dict) -> tuple[dict, bytes | None, list, str]:
        """Fetches full V2 card metadata (and raw PNG bytes if available) using the thread-local persistent session."""
        session = self.get_thread_session(cfg)

        if card.get("platform") == "chub":
            full_path = card.get("fullPath") or unquote(card["url"].split("/characters/")[-1])
            png_card_url = f"https://avatars.charhub.io/avatars/{full_path}/chara_card_v2.png"

            v2_card = None
            merged_tags = list(card.get("tags") or [])
            creator = card.get("creator") or (full_path.split("/")[0] if "/" in full_path else "ChubAI")
            node_title = card.get("title") or "(Untitled)"
            fallback_avatar = card.get("fallbackAvatar") or ""

            try:
                meta_json = self.fetch_chub_json(session, f"/api/characters/{full_path}?full=true", cfg)
                node = meta_json.get("node") if isinstance(meta_json.get("node"), dict) else meta_json
                defn = node.get("definition") if isinstance(node.get("definition"), dict) else {}
                raw_topics = node.get("topics") or node.get("tags") or []
                if isinstance(raw_topics, list):
                    merged_tags = list(dict.fromkeys([*merged_tags, *raw_topics]))
                creator = node.get("creator") or node.get("author") or creator
                node_title = defn.get("name") or node.get("name") or node_title
                fallback_avatar = node.get("max_res_url") or node.get("avatar_url") or fallback_avatar

                raw_v2 = {
                    "spec": "chara_card_v2",
                    "spec_version": "2.0",
                    "data": {
                        "name": node_title,
                        "description": defn.get("description") or node.get("description") or card.get("snippet") or "",
                        "personality": defn.get("personality") or "",
                        "scenario": defn.get("scenario") or "",
                        "first_mes": defn.get("first_mes") or "",
                        "mes_example": defn.get("mes_example") or "",
                        "creator_notes": defn.get("creator_notes") or f"Imported from {card['url']}",
                        "system_prompt": defn.get("system_prompt") or "",
                        "post_history_instructions": defn.get("post_history_instructions") or "",
                        "alternate_greetings": defn.get("alternate_greetings") or [],
                        "tags": merged_tags,
                        "creator": creator,
                        "character_version": "1.0",
                        "extensions": {
                            "source_platform": "chub",
                            "source_id": card["id"],
                            "source_url": card["url"],
                            "tokens": f"{node.get('nTokens') or node.get('n_tokens')} Tokens" if (node.get("nTokens") or node.get("n_tokens")) else card.get("tokens"),
                        },
                    },
                }
                if isinstance(defn.get("embedded_lorebook"), dict):
                    raw_v2["data"]["character_book"] = defn["embedded_lorebook"]
                v2_card = normalize_to_v2_card(raw_v2, fallback_name=node_title, fallback_source=card["url"])
            except Exception:
                pass

            if not v2_card:
                v2_card = self.build_v2_card_object({**card, "title": node_title, "creator": creator}, merged_tags, {}, [], card.get("snippet", ""))

            final_png_bytes = None
            try:
                direct_resp = self.fetch_with_retry(session, png_card_url, cfg, max_retries=2)
                if direct_resp.content.startswith(b"\x89PNG\r\n\x1a\n"):
                    final_png_bytes = direct_resp.content
                    embedded_v2 = extract_chara_metadata_from_png(final_png_bytes)
                    if embedded_v2:
                        v2_card = normalize_to_v2_card(embedded_v2, fallback_name=node_title, fallback_source=card["url"])
                        v2_tags = (v2_card.get("data") or {}).get("tags") or []
                        merged_tags = list(dict.fromkeys([*merged_tags, *v2_tags]))
                        (v2_card["data"])["tags"] = merged_tags
            except Exception:
                pass

            if final_png_bytes is None:
                av_bytes = None
                for av_candidate in [fallback_avatar, card.get("avatar")]:
                    if av_candidate and "chara_card_v2.png" not in av_candidate:
                        try:
                            av_bytes = self.fetch_with_retry(session, av_candidate, cfg, max_retries=2).content
                            if av_bytes:
                                break
                        except Exception:
                            pass
                clean_png = image_bytes_to_clean_png(av_bytes)
                final_png_bytes = embed_chara_metadata_in_png(clean_png, v2_card)

            return v2_card, final_png_bytes, merged_tags, creator

        # JannyAI Pipeline
        resp = self.fetch_with_retry(session, card["url"], cfg)
        soup = BeautifulSoup(resp.text, "html.parser")

        astro_props = []
        for island in soup.select("astro-island[props]"):
            try:
                astro_props.append(json.loads(island.get("props")))
            except Exception:
                pass

        h1 = soup.find("h1")
        detail_title = h1.get_text(strip=True) if h1 else card["title"]
        detail_avatar = card.get("avatar") or ""
        if not detail_avatar:
            av_img = soup.select_one('img[src*="character"], img[alt*="avatar" i], main img')
            if av_img:
                detail_avatar = av_img.get("src", "")

        detail_tags = [el.get_text(strip=True) for el in soup.select('a[href*="tag_id"]') if el.get_text(strip=True)]
        merged_tags = list(dict.fromkeys([*(card.get("tags") or []), *detail_tags]))

        sections = {}
        for header in soup.select("h1, h2, h3, h4, strong, label"):
            key = header.get_text(strip=True).rstrip(":")
            if not key or len(key) > 60:
                continue
            container = header.find_parent(["div", "section"])
            if container:
                txt = container.get_text(" ", strip=True).replace(header.get_text(strip=True), "", 1).strip()
                if txt and key not in sections:
                    sections[key] = txt

        main_el = soup.select_one("div.max-w-7xl") or soup.body or soup
        full_text = re.sub(r"\s+", " ", main_el.get_text(" ", strip=True)).strip()

        hydrated = {**card, "title": detail_title, "avatar": detail_avatar}
        v2_card = self.build_v2_card_object(hydrated, merged_tags, sections, astro_props, full_text)
        creator = (v2_card.get("data") or {}).get("creator") or "JannyAI"

        direct_url = None
        for a in soup.select("a[href]"):
            href = a.get("href") or ""
            if re.search(r"\.png(\?|$)", href, re.I) and re.search(r"(download|card|export|png)", a.get_text() + href, re.I):
                direct_url = urljoin("https://jannyai.com", href)
                break

        if direct_url:
            final_png_bytes = self.fetch_with_retry(session, direct_url, cfg).content
        else:
            av_bytes = None
            if detail_avatar:
                try:
                    av_bytes = self.fetch_with_retry(session, detail_avatar, cfg).content
                except Exception:
                    pass
            clean_png = image_bytes_to_clean_png(av_bytes)
            final_png_bytes = embed_chara_metadata_in_png(clean_png, v2_card)

        return v2_card, final_png_bytes, merged_tags, creator

    def process_single_character(self, card: dict, idx: int, total_hint: int, cfg: dict) -> dict:
        out_dir = cfg["output_dir"]
        os.makedirs(out_dir, exist_ok=True)

        try:
            v2_card, final_png_bytes, merged_tags, creator = self.fetch_character_details(card, cfg)
            detail_title = (v2_card.get("data") or {}).get("name") or card["title"]
            png_filename = None

            if cfg["download_png"] and final_png_bytes:
                try:
                    png_filename = self.format_card_filename(card, detail_title, creator, cfg["filename_format"], "png")
                    with open(os.path.join(out_dir, png_filename), "wb") as f:
                        f.write(final_png_bytes)

                    with self.lock:
                        self.png_downloaded += 1
                        self.total_png_bytes += len(final_png_bytes)
                        cur_total = max(total_hint, len(self.discovered_queue))
                    tag_prefix = "[Chub] " if card.get("platform") == "chub" else ""
                    self.ui.log("png", f"[{idx}/{cur_total}] {tag_prefix}Saved PNG: {png_filename} ({len(merged_tags)} tags, {format_bytes(len(final_png_bytes))})")
                except Exception as png_err:
                    with self.lock:
                        self.png_failed += 1
                    self.ui.log("err", f"[{idx}] PNG error ({detail_title}): {png_err}")

            if cfg["download_card_json"]:
                json_filename = self.format_card_filename(card, detail_title, creator, cfg["filename_format"], "json")
                with open(os.path.join(out_dir, json_filename), "w", encoding="utf-8") as f:
                    json.dump(v2_card, f, indent=2, ensure_ascii=False)

            with self.lock:
                self.completed_ids.add(card["id"])
                self.history_ids.add(card["id"])
            return {**card, "title": detail_title, "creator": creator, "tags": merged_tags, "pngFilename": png_filename, "v2CardData": v2_card}

        except Exception as exc:
            with self.lock:
                self.failed_cards.append(card)
            self.ui.log("err", f"[{idx}] Fetch failed ({card['title']}): {exc}")
            return {**card, "error": str(exc)}

    def get_remaining_queue(self) -> list:
        with self.lock:
            return [c for c in self.discovered_queue if c["id"] not in self.completed_ids]

    def get_remaining_search_jobs(self) -> list:
        remaining = []
        with self.lock:
            for entry in self.job_progress_map.values():
                if entry["done"]:
                    continue
                start_p = entry["startPage"]
                tot_p = entry["totalPages"]
                comp = entry["completedPages"]
                resume_p = start_p
                while resume_p in comp:
                    resume_p += 1
                if tot_p is not None and resume_p > tot_p:
                    continue
                remaining.append({
                    "job": entry["job"],
                    "nextPage": resume_p,
                    "totalPages": tot_p,
                })
        return remaining

    def export_discovered_urls_txt(self, cfg: dict, custom_path: str | None = None):
        with self.lock:
            queue_copy = list(self.discovered_queue)
        if not queue_copy:
            return
        os.makedirs(cfg["output_dir"], exist_ok=True)
        base_name = sanitize_filename(cfg["base_name"] or "cards")
        path = custom_path or os.path.join(
            cfg["output_dir"],
            f"{cfg['platform']}_discovered_urls_{base_name}_{int(time.time())}.txt",
        )
        lines = [
            f"// Discovered Character URLs ({cfg['platform'].upper()})",
            f"// Exported: {datetime.now().isoformat()}",
            f"// Total Bots Found: {len(queue_copy)}",
            "",
        ]
        for bot in queue_copy:
            lines.append(f"// BOT_TITLE: {bot['title']}")
            lines.append(f"// BOT_QUERY: {bot.get('matchedQuery', '')}")
            lines.append(bot["url"])
            lines.append("")

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        self.ui.log("ok", f'Saved {len(queue_copy)} bot URL(s) to "{os.path.basename(path)}"')

    def export_resume_txt(self, cfg: dict, reason: str = "Manual", custom_path: str | None = None):
        rem_bots = self.get_remaining_queue()
        rem_jobs = self.get_remaining_search_jobs()
        if not rem_bots and not rem_jobs:
            self.ui.log("info", "No remaining bots or unscanned search URLs left to save.")
            return

        os.makedirs(cfg["output_dir"], exist_ok=True)
        base_name = sanitize_filename(cfg["base_name"] or "cards")
        path = custom_path or os.path.join(
            cfg["output_dir"],
            f"{cfg['platform']}_RESUME_{len(rem_jobs)}searches_{len(rem_bots)}bots_{base_name}_{int(time.time())}.txt",
        )
        lines = [
            f"// Card Downloader RESUME File ({reason})",
            f"// Saved: {datetime.now().isoformat()}",
            f"// Remaining Search Jobs: {len(rem_jobs)} | Remaining Bot URLs: {len(rem_bots)} | Completed: {len(self.completed_ids)}",
            f"@platform: {cfg['platform']}",
            f"@title: {base_name}",
            f"@hide_bot: {str(cfg['hide_low_quality']).lower()}",
            f"@sort: {cfg['sort_order']}",
            "",
        ]

        if rem_jobs:
            lines.append(f"// ==================== REMAINING SEARCH URLS ({len(rem_jobs)}) ====================")
            for entry in rem_jobs:
                resume_page = max(1, entry["nextPage"])
                search_url = self.build_search_url(entry["job"], resume_page, cfg)
                total_tag = f"{resume_page}-{entry['totalPages']}" if entry.get("totalPages") else str(resume_page)
                lines.append(f"// SEARCH_JOB: {entry['job']['label']}")
                lines.append(f"// SEARCH_PAGE_RANGE: {total_tag}")
                lines.append(f"@search_url: {search_url}")
                lines.append("")

        if rem_bots:
            lines.append(f"// ==================== REMAINING CHARACTER URLS ({len(rem_bots)}) ====================")
            for bot in rem_bots:
                lines.append(f"// BOT_TITLE: {bot['title']}")
                lines.append(f"// BOT_QUERY: {bot.get('matchedQuery', '')}")
                lines.append(bot["url"])
                lines.append("")

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        self.ui.log("warn", f'Saved RESUME file ({len(rem_jobs)} search URLs + {len(rem_bots)} bots) -> "{os.path.basename(path)}"')

    def export_failed_txt(self, cfg: dict, custom_path: str | None = None):
        with self.lock:
            failed_copy = list(self.failed_cards)
        if not failed_copy:
            return
        os.makedirs(cfg["output_dir"], exist_ok=True)
        path = custom_path or os.path.join(
            cfg["output_dir"],
            f"{cfg['platform']}_FAILED_{len(failed_copy)}_{int(time.time())}.txt",
        )
        lines = [
            "// Card Downloader FAILED Queue",
            f"// Exported: {datetime.now().isoformat()}",
            f"@platform: {cfg['platform']}",
            "",
        ]
        for bot in failed_copy:
            lines.append(f"// BOT_TITLE: {bot['title']}")
            lines.append(f"// BOT_QUERY: {bot.get('matchedQuery', '')}")
            lines.append(bot["url"])
            lines.append("")

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        self.ui.log("warn", f'Exported {len(failed_copy)} failed URL(s) to "{os.path.basename(path)}"')

    def export_master_json(self, cfg: dict, suffix: str = ""):
        with self.lock:
            results_copy = list(self.all_results)
        if not cfg["export_master_json"] or not results_copy:
            return
        os.makedirs(cfg["output_dir"], exist_ok=True)
        base_name = sanitize_filename(cfg["base_name"] or "export")
        path = os.path.join(cfg["output_dir"], f"{cfg['platform']}_{base_name}{suffix}_{int(time.time())}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(results_copy, f, indent=2, ensure_ascii=False)
        self.ui.log("ok", f"Exported JSON index ({len(results_copy)} records): {os.path.basename(path)}")

    def run(self, jobs: list, preloaded_cards: list, cfg: dict):
        self.stop_requested = False
        self.pause_event.set()
        self.start_time = time.time()
        self.run_id += 1

        self.auth.sync_manual_fields(
            cfg.get("cf_clearance"),
            cfg.get("custom_ua"),
            cfg.get("chub_token"),
        )

        self.discovered_queue = []
        self.completed_ids = set()
        self.failed_cards = []
        self.all_results = []
        self.job_progress_map = {}
        self.pages_fetched = 0
        self.pages_failed = 0
        self.total_planned_pages = len(jobs)
        self.skipped_by_filter = 0
        self.png_downloaded = 0
        self.png_failed = 0
        self.total_png_bytes = 0

        discovered_ids = set()
        scan_queue = queue.Queue()
        download_queue = queue.Queue()
        download_seq_counter = 0

        for item in preloaded_cards:
            if item["id"] not in discovered_ids and self.passes_user_filters(item, cfg):
                discovered_ids.add(item["id"])
                self.discovered_queue.append(item)
                download_seq_counter += 1
                download_queue.put((download_seq_counter, item))

        if self.discovered_queue:
            self.ui.log("info", f"Pre-loaded {len(self.discovered_queue)} direct/remaining bot URL(s) into download pool.")

        for idx, job in enumerate(jobs):
            start_p = max(1, job.get("startPage") or 1)
            self.job_progress_map[idx] = {
                "job": job,
                "startPage": start_p,
                "totalPages": job.get("knownTotalPages"),
                "completedPages": set(),
                "emptyPages": 0,
                "aborted": False,
                "done": False,
            }
            scan_queue.put((idx, start_p, True))

        conc = cfg["concurrency"]
        self.scanning_active = bool(jobs)

        if jobs:
            self.status = "DISCOVERING"
            self.ui.set_status("DISCOVERING")
            self.ui.log(
                "info",
                f"Launching {conc} independent scanner thread(s) + {conc} independent downloader thread(s) ({cfg['platform'].upper()})...",
            )
        else:
            self.status = "DOWNLOADING"
            self.ui.set_status("DOWNLOADING")
            self.ui.log("info", f"Launching {conc} independent downloader thread(s) for {len(self.discovered_queue)} bot(s)...")

        def enqueue_discovered_cards(raw_cards: list) -> int:
            nonlocal download_seq_counter
            kept = 0
            for card in raw_cards:
                with self.lock:
                    if card["id"] in discovered_ids:
                        continue
                    discovered_ids.add(card["id"])

                if self.passes_user_filters(card, cfg):
                    with self.lock:
                        self.discovered_queue.append(card)
                        download_seq_counter += 1
                        seq_num = download_seq_counter
                    download_queue.put((seq_num, card))
                    kept += 1
                else:
                    with self.lock:
                        self.skipped_by_filter += 1
            return kept

        def fetch_page_worker(job: dict, page_num: int):
            local_session = self.get_thread_session(cfg)
            page_url = self.build_search_url(job, page_num, cfg)
            eff_platform = job.get("platform") or cfg["platform"]

            if eff_platform == "chub":
                cards, detected_pages = self.fetch_chub_search_page(local_session, page_url, page_num, job["label"], cfg)
            else:
                resp = self.fetch_with_retry(local_session, page_url, cfg)
                soup = BeautifulSoup(resp.text, "html.parser")
                detected_pages = self.get_total_pages_janny(soup)
                cards = self.extract_cards_from_janny_soup(soup, job["label"])

            with self.lock:
                self.pages_fetched += 1
            return page_url, cards, detected_pages

        def scanner_worker():
            while not self.stop_requested:
                self.pause_event.wait()
                if self.stop_requested:
                    break

                try:
                    q_idx, page_num, is_initial = scan_queue.get_nowait()
                except queue.Empty:
                    break

                try:
                    prog_entry = self.job_progress_map[q_idx]
                    job = prog_entry["job"]

                    with self.lock:
                        if prog_entry["aborted"]:
                            continue

                    if is_initial:
                        self.ui.log("info", f"[Scan {q_idx+1}/{len(jobs)}] {job['label']} (starting p.{page_num})")

                    page_url, cards, detected = fetch_page_worker(job, page_num)

                    if is_initial:
                        self.ui.log("info", f"[Scan {q_idx+1}] URL -> {page_url}")
                        known_tot = job.get("knownTotalPages")
                        effective_detected = max(known_tot, detected) if known_tot else detected
                        query_total_pages = min(cfg["max_pages"], effective_detected) if cfg["max_pages"] > 0 else effective_detected

                        with self.lock:
                            prog_entry["totalPages"] = query_total_pages
                            self.total_planned_pages += max(0, query_total_pages - page_num)

                        kept = enqueue_discovered_cards(cards)
                        with self.lock:
                            prog_entry["completedPages"].add(page_num)
                            if page_num >= query_total_pages:
                                prog_entry["done"] = True

                        self.ui.log(
                            "info",
                            f"[Scan {q_idx+1}] Detected {effective_detected} page(s); queuing p.{page_num}..{query_total_pages} across threads. Page {page_num}: +{kept} kept.",
                        )

                        for next_p in range(page_num + 1, query_total_pages + 1):
                            if self.stop_requested:
                                break
                            scan_queue.put((q_idx, next_p, False))
                    else:
                        kept = enqueue_discovered_cards(cards)
                        with self.lock:
                            prog_entry["completedPages"].add(page_num)
                            tot_p = prog_entry["totalPages"] or page_num
                            if not cards:
                                prog_entry["emptyPages"] += 1
                                if prog_entry["emptyPages"] >= conc:
                                    prog_entry["aborted"] = True
                                    prog_entry["done"] = True
                                    self.ui.log("warn", f"[Scan {q_idx+1}] Multiple empty pages detected; stopping remaining pages for this term.")
                            elif len(prog_entry["completedPages"]) >= (tot_p - prog_entry["startPage"] + 1):
                                prog_entry["done"] = True

                            queued_tot = len(self.discovered_queue)

                        self.ui.log("info", f"[Scan {q_idx+1} | p.{page_num}/{tot_p}] +{kept} new URL(s) (Queued: {queued_tot}).")

                    with self.lock:
                        pf = self.pages_fetched
                        pt = max(1, self.total_planned_pages)
                    self.ui.update_progress(
                        f"Scanning ({pf}/{pt} pg) & Downloading...",
                        q_idx + 1,
                        len(jobs),
                        pf,
                        pt,
                    )

                    if not self.stop_requested and cfg["page_delay_ms"] > 0:
                        time.sleep(cfg["page_delay_ms"] / 1000.0)

                except Exception as exc:
                    with self.lock:
                        self.pages_failed += 1
                    self.ui.log("err", f"[Scan {q_idx+1} | Page {page_num}] Failed: {exc}")
                finally:
                    scan_queue.task_done()

        def downloader_worker():
            while not self.stop_requested:
                self.pause_event.wait()
                if self.stop_requested:
                    break

                try:
                    item = download_queue.get(timeout=0.25)
                except queue.Empty:
                    continue

                if item is None:
                    download_queue.task_done()
                    break

                seq_num, card = item
                try:
                    if self.stop_requested:
                        continue

                    result = self.process_single_character(card, seq_num, len(self.discovered_queue), cfg)

                    should_save_hist = False
                    backup_count = None
                    with self.lock:
                        self.all_results.append(result)
                        res_len = len(self.all_results)
                        comp_len = len(self.completed_ids)
                        tot_disc = len(self.discovered_queue)
                        if comp_len % 10 == 0:
                            should_save_hist = True
                        if cfg["export_master_json"] and cfg["auto_save_every"] > 0 and (res_len % cfg["auto_save_every"] == 0):
                            backup_count = res_len

                    if should_save_hist:
                        self.save_history()
                    if backup_count is not None:
                        self.export_master_json(cfg, f"_backup_{backup_count}")

                    self.ui.update_progress(f"Downloading: {comp_len}/{tot_disc} completed...")

                    if not self.stop_requested and cfg["char_delay_ms"] > 0:
                        time.sleep(cfg["char_delay_ms"] / 1000.0)
                finally:
                    download_queue.task_done()

        dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=conc, thread_name_prefix="CardDL")
        dl_futures = [dl_pool.submit(downloader_worker) for _ in range(conc)]

        if jobs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=conc, thread_name_prefix="PageScan") as scan_pool:
                scan_futures = [scan_pool.submit(scanner_worker) for _ in range(conc)]
                concurrent.futures.wait(scan_futures)

            self.scanning_active = False
            with self.lock:
                tot_queued = len(self.discovered_queue)
                skipped_cnt = self.skipped_by_filter
            self.ui.log("ok", f"Phase 1 Complete! Queued {tot_queued} total bot(s) ({skipped_cnt} skipped).")

            if tot_queued > 0 and cfg["auto_save_urls"] and not self.stop_requested:
                self.export_discovered_urls_txt(cfg)

            if not self.stop_requested and tot_queued > len(self.completed_ids):
                self.status = "DOWNLOADING"
                self.ui.set_status("DOWNLOADING")

        for _ in range(conc):
            download_queue.put(None)

        concurrent.futures.wait(dl_futures)
        dl_pool.shutdown(wait=True)
        self.save_history()

        rem_bots = self.get_remaining_queue()
        rem_searches = self.get_remaining_search_jobs()
        if self.stop_requested and (rem_bots or rem_searches) and cfg["auto_save_resume"]:
            self.export_resume_txt(cfg, "Stopped Early")

        self.status = "DONE"
        self.ui.set_status("DONE")
        msg = (
            f"Stopped! Saved {self.png_downloaded} PNGs ({len(rem_searches)} searches + {len(rem_bots)} bots left)."
            if self.stop_requested
            else (
                "Finished — 0 new bots left to download."
                if len(self.discovered_queue) == 0
                else f"Complete! Saved {self.png_downloaded} PNG card(s)."
            )
        )
        self.ui.update_progress(msg)
        self.ui.log("ok", f"Run finished! Saved: {self.png_downloaded} | Failed: {len(self.failed_cards)} | Remaining: {len(rem_bots)} | Volume: {format_bytes(self.total_png_bytes)}")
        self.export_master_json(cfg, "_FINAL")