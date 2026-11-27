import json
import os
import re
import threading
import time
from urllib.parse import urlparse

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

from config import COMPATIBLE_DOMAINS, SESSION_AUTH_FILE


class SessionAuthManager:
    """
    Captures, stores, imports, and injects authentication cookies, Cloudflare clearance,
    User-Agent strings, and localStorage bearer/session tokens for JannyAI and Chub.ai.
    """

    def __init__(self, ui_callback=None):
        self.ui = ui_callback
        self.lock = threading.Lock()
        self.cdp_lock = threading.Lock()

        self.cookies = []               # list[dict]: {name, value, domain, path, ...}
        self.cf_clearance = ""          # manual or latest cf_clearance shortcut
        self.user_agent = ""            # browser User-Agent matching cookies
        self.auth_tokens = {}           # {"chub": "<bearer_or_samwise>", "janny": "<token>"}
        self.last_cdp_refresh_ts = 0.0
        self.last_updated_iso = ""

        self.load_from_disk()

    def _log(self, level: str, msg: str):
        if self.ui:
            self.ui.log(level, msg)

    def _is_compatible_domain(self, domain: str) -> bool:
        clean = (domain or "").lstrip(".").lower()
        return any(clean == d or clean.endswith(f".{d}") for d in COMPATIBLE_DOMAINS)

    def load_from_disk(self):
        if not os.path.exists(SESSION_AUTH_FILE):
            return
        try:
            with open(SESSION_AUTH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            with self.lock:
                self.cookies = [c for c in (data.get("cookies") or []) if isinstance(c, dict) and c.get("name")]
                self.cf_clearance = data.get("cf_clearance") or ""
                self.user_agent = data.get("user_agent") or ""
                self.auth_tokens = dict(data.get("auth_tokens") or {})
                self.last_updated_iso = data.get("last_updated_iso") or ""
        except Exception:
            pass

    def save_to_disk(self):
        with self.lock:
            payload = {
                "cookies": list(self.cookies),
                "cf_clearance": self.cf_clearance,
                "user_agent": self.user_agent,
                "auth_tokens": dict(self.auth_tokens),
                "last_updated_iso": self.last_updated_iso,
            }
        try:
            with open(SESSION_AUTH_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def clear_all(self):
        with self.lock:
            self.cookies = []
            self.cf_clearance = ""
            self.user_agent = ""
            self.auth_tokens = {}
            self.last_updated_iso = ""
            self.last_cdp_refresh_ts = 0.0
        if os.path.exists(SESSION_AUTH_FILE):
            try:
                os.remove(SESSION_AUTH_FILE)
            except Exception:
                pass
        if self.ui:
            self.ui.refresh_auth_ui()

    def sync_manual_fields(self, cf_val: str, ua_val: str, chub_token: str = ""):
        with self.lock:
            if cf_val is not None:
                self.cf_clearance = cf_val.strip()
            if ua_val is not None:
                self.user_agent = ua_val.strip()
            if chub_token is not None:
                clean_tok = re.sub(r"^Bearer\s+", "", chub_token.strip(), flags=re.I)
                if clean_tok:
                    self.auth_tokens["chub"] = clean_tok
                elif "chub" in self.auth_tokens and chub_token == "":
                    # Only clear if user explicitly emptied the field
                    del self.auth_tokens["chub"]

    def _upsert_cookies(self, new_cookies: list[dict]):
        with self.lock:
            by_key = {(c.get("domain", ""), c.get("path", "/"), c["name"]): c for c in self.cookies}
            for c in new_cookies:
                name = c.get("name")
                val = c.get("value")
                if not name or val is None:
                    continue
                domain = c.get("domain") or ".jannyai.com"
                path = c.get("path") or "/"
                if not self._is_compatible_domain(domain):
                    continue
                entry = {
                    "name": name,
                    "value": str(val),
                    "domain": domain,
                    "path": path,
                    "secure": bool(c.get("secure", True)),
                    "httpOnly": bool(c.get("httpOnly", False)),
                }
                by_key[(domain, path, name)] = entry
                if name == "cf_clearance" and str(val):
                    self.cf_clearance = str(val)
            self.cookies = list(by_key.values())
            self.last_updated_iso = time.strftime("%Y-%m-%d %H:%M:%S")

    def _extract_tokens_from_storage(self, storage_dict: dict, site_key: str) -> str:
        """Scans localStorage key/value pairs for JWT or session bearer tokens."""
        if not isinstance(storage_dict, dict):
            return ""
        priority_keys = ("samwise", "chub_auth_token", "urql_token", "auth_token", "access_token", "token", "jwt", "session")
        best_token = ""

        # Check priority keys first
        for pkey in priority_keys:
            for k, v in storage_dict.items():
                if pkey in k.lower() and isinstance(v, str):
                    cleaned = v.strip().strip('"')
                    if cleaned.startswith("eyJ") and len(cleaned) > 40:
                        return cleaned
                    if len(cleaned) >= 24 and " " not in cleaned and not cleaned.startswith("{"):
                        best_token = best_token or cleaned

        # Fallback: scan values for JWT signatures
        for k, v in storage_dict.items():
            if not isinstance(v, str):
                continue
            m_jwt = re.search(r"(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})", v)
            if m_jwt:
                return m_jwt.group(1)

        return best_token

    def grab_from_cdp(self, cdp_url: str = "http://localhost:9222", target_sites: list[str] | None = None, force: bool = False):
        """
        Connects to a running Chrome debug instance via CDP and harvests all login cookies,
        cf_clearance, User-Agent, and localStorage auth tokens for compatible websites.
        """
        if not HAS_PLAYWRIGHT:
            raise RuntimeError("Playwright is not installed. Run: pip install playwright")

        sites = target_sites or ["https://jannyai.com/", "https://chub.ai/"]

        with self.cdp_lock:
            if not force and (time.time() - self.last_cdp_refresh_ts < 10.0) and self.cf_clearance:
                return

            self._log("warn", f"Connecting to Chrome CDP ({cdp_url}) to capture login & Cloudflare cookies...")

            try:
                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp(cdp_url)
                    context = browser.contexts[0] if browser.contexts else browser.new_context()

                    captured_ua = ""
                    extracted_tokens = {}

                    for site_url in sites:
                        parsed = urlparse(site_url)
                        origin = f"{parsed.scheme}://{parsed.netloc}/"
                        site_key = "chub" if "chub.ai" in parsed.netloc.lower() else "janny"

                        # Reuse an already open tab on this domain so we preserve active login state
                        existing_page = None
                        for pg in context.pages:
                            try:
                                if parsed.netloc.lower() in (pg.url or "").lower():
                                    existing_page = pg
                                    break
                            except Exception:
                                pass

                        opened_temp = False
                        page = existing_page
                        if page is None:
                            page = context.new_page()
                            opened_temp = True
                            page.goto(origin, wait_until="domcontentloaded")

                        # Wait up to 45s if Cloudflare Turnstile is still solving
                        for _ in range(45):
                            cookies_now = context.cookies([origin])
                            has_cf = any(c["name"] == "cf_clearance" for c in cookies_now)
                            has_login = any(
                                c["name"] not in ("cf_clearance", "__cf_bm", "_cfuvid")
                                for c in cookies_now
                            )
                            if has_cf or has_login:
                                break
                            page.wait_for_timeout(1000)

                        try:
                            if not captured_ua:
                                captured_ua = page.evaluate("() => navigator.userAgent")
                            ls_data = page.evaluate("() => Object.assign({}, window.localStorage)")
                            tok = self._extract_tokens_from_storage(ls_data, site_key)
                            if tok:
                                extracted_tokens[site_key] = tok
                        except Exception:
                            pass

                        if opened_temp:
                            try:
                                page.close()
                            except Exception:
                                pass

                    # Harvest all cookies across the entire browser context for compatible domains
                    all_ctx_cookies = context.cookies()
                    compat_cookies = [c for c in all_ctx_cookies if self._is_compatible_domain(c.get("domain", ""))]

                    if not compat_cookies and not extracted_tokens:
                        raise RuntimeError(
                            "No cookies or session tokens found for JannyAI or Chub.ai in Chrome. Log into the site in the Chrome window first."
                        )

                    self._upsert_cookies(compat_cookies)
                    with self.lock:
                        if captured_ua:
                            self.user_agent = captured_ua
                        for sk, tv in extracted_tokens.items():
                            self.auth_tokens[sk] = tv
                        self.last_cdp_refresh_ts = time.time()

                    self.save_to_disk()

                    if self.ui:
                        self.ui.sync_auth_fields_from_manager()
                        self.ui.refresh_auth_ui()

                    janny_cnt = sum(1 for c in compat_cookies if "jannyai.com" in c.get("domain", "").lower())
                    chub_cnt = sum(1 for c in compat_cookies if "chub.ai" in c.get("domain", "").lower() or "charhub.io" in c.get("domain", "").lower())
                    tok_note = f" + Chub Auth Token" if "chub" in extracted_tokens else ""
                    self._log(
                        "ok",
                        f"Captured {len(compat_cookies)} cookie(s) (JannyAI: {janny_cnt}, Chub.ai: {chub_cnt}{tok_note})!",
                    )
            except Exception as exc:
                if "ECONNREFUSED" in str(exc) or "connect" in str(exc).lower():
                    raise RuntimeError(
                        f"Cannot reach Chrome at {cdp_url}. Click 'Launch Chrome (Debug)' first and log into JannyAI / Chub.ai."
                    ) from exc
                raise

    def import_cookie_input(self, raw_text: str, default_domain: str = ".jannyai.com") -> int:
        """
        Parses either:
        1) Cookie-Editor / EditThisCookie JSON list: [{"name": "...", "value": "...", "domain": "..."}]
        2) Raw HTTP Cookie header string: "cf_clearance=abc; session=xyz"
        """
        text = (raw_text or "").strip()
        if not text:
            return 0

        parsed_list = []
        if text.startswith("["):
            arr = json.loads(text)
            if not isinstance(arr, list):
                raise ValueError("JSON cookie export must be a list of cookie objects.")
            for item in arr:
                if isinstance(item, dict) and item.get("name") and "value" in item:
                    dom = item.get("domain") or default_domain
                    if self._is_compatible_domain(dom):
                        parsed_list.append({
                            "name": item["name"],
                            "value": str(item["value"]),
                            "domain": dom,
                            "path": item.get("path") or "/",
                            "secure": bool(item.get("secure", True)),
                            "httpOnly": bool(item.get("httpOnly", False)),
                        })
        else:
            clean_header = re.sub(r"^Cookie:\s*", "", text, flags=re.I)
            for pair in clean_header.split(";"):
                pair = pair.strip()
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k:
                    parsed_list.append({
                        "name": k,
                        "value": v,
                        "domain": default_domain,
                        "path": "/",
                        "secure": True,
                        "httpOnly": False,
                    })

        if not parsed_list:
            raise ValueError("No valid cookies for jannyai.com or chub.ai were found in the pasted text.")

        self._upsert_cookies(parsed_list)
        self.save_to_disk()
        if self.ui:
            self.ui.sync_auth_fields_from_manager()
            self.ui.refresh_auth_ui()
        return len(parsed_list)

    def apply_to_session(self, session, target_host: str = ""):
        """Applies stored cookies, User-Agent, and site-specific bearer headers to a curl_cffi session."""
        with self.lock:
            ua = self.user_agent
            cf = self.cf_clearance
            cookies_copy = list(self.cookies)
            tokens_copy = dict(self.auth_tokens)

        if ua:
            session.headers["User-Agent"] = ua

        for c in cookies_copy:
            try:
                session.cookies.set(
                    name=c["name"],
                    value=c["value"],
                    domain=c.get("domain", ".jannyai.com"),
                    path=c.get("path", "/"),
                )
            except Exception:
                pass

        if cf:
            for dom in (".jannyai.com", ".chub.ai", ".charhub.io"):
                try:
                    session.cookies.set("cf_clearance", cf, domain=dom)
                except Exception:
                    pass

        host_low = (target_host or "").lower()
        if ("chub.ai" in host_low or "charhub.io" in host_low) and tokens_copy.get("chub"):
            tok = tokens_copy["chub"]
            session.headers["Authorization"] = f"Bearer {tok}"
            session.headers["samwise"] = tok
        elif "jannyai.com" in host_low and tokens_copy.get("janny"):
            session.headers["Authorization"] = f"Bearer {tokens_copy['janny']}"

    def get_site_auth_summary(self) -> dict:
        with self.lock:
            janny_cookies = [c for c in self.cookies if "jannyai.com" in c.get("domain", "").lower()]
            chub_cookies = [
                c for c in self.cookies
                if "chub.ai" in c.get("domain", "").lower() or "charhub.io" in c.get("domain", "").lower()
            ]
            janny_auth_cookies = [c for c in janny_cookies if c["name"] not in ("cf_clearance", "__cf_bm", "_cfuvid")]
            chub_auth_cookies = [c for c in chub_cookies if c["name"] not in ("cf_clearance", "__cf_bm", "_cfuvid")]
            has_cf = bool(self.cf_clearance) or any(c["name"] == "cf_clearance" for c in self.cookies)

            return {
                "janny_total": len(janny_cookies),
                "janny_login": len(janny_auth_cookies) > 0 or bool(self.auth_tokens.get("janny")),
                "chub_total": len(chub_cookies),
                "chub_login": len(chub_auth_cookies) > 0 or bool(self.auth_tokens.get("chub")),
                "chub_has_token": bool(self.auth_tokens.get("chub")),
                "has_cf": has_cf,
                "last_updated": self.last_updated_iso,
            }