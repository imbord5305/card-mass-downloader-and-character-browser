import base64
import json
import re
import struct
import time
import zlib
from io import BytesIO
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from PIL import Image, ImageDraw

from config import ALIAS_LOOKUP


# ================= PNG METADATA INJECTION & EXTRACTION =================
def image_bytes_to_clean_png(raw_bytes: bytes | None) -> bytes:
    if not raw_bytes:
        img = Image.new("RGB", (400, 600), color=(30, 30, 46))
        draw = ImageDraw.Draw(img)
        draw.text((120, 290), "Character Card", fill=(205, 214, 244))
    else:
        img = Image.open(BytesIO(raw_bytes)).convert("RGBA")

    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def embed_chara_metadata_in_png(png_bytes: bytes, card_json_obj: dict) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    if not png_bytes.startswith(sig):
        raise ValueError("Invalid PNG signature")

    b64_payload = base64.b64encode(json.dumps(card_json_obj, ensure_ascii=False).encode("utf-8"))
    chunk_data = b"chara\x00" + b64_payload
    chunk_type = b"tEXt"
    crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
    full_chunk = struct.pack(">I", len(chunk_data)) + chunk_type + chunk_data + struct.pack(">I", crc)

    iend_offset = len(png_bytes) - 12
    return png_bytes[:iend_offset] + full_chunk + png_bytes[iend_offset:]


def extract_chara_metadata_from_png(png_bytes: bytes) -> dict | None:
    """Reads V2/V3 'chara' or 'ccv3' JSON metadata embedded in PNG tEXt/zTXt/iTXt chunks."""
    sig = b"\x89PNG\r\n\x1a\n"
    if not png_bytes or not png_bytes.startswith(sig):
        return None

    pos = 8
    found_payloads = {}
    total_len = len(png_bytes)

    while pos + 12 <= total_len:
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length

        if ctype == b"tEXt" and b"\x00" in cdata:
            key, val = cdata.split(b"\x00", 1)
            k_str = key.decode("latin-1", errors="ignore").lower()
            if k_str in ("chara", "ccv3"):
                found_payloads[k_str] = val
        elif ctype == b"zTXt" and b"\x00" in cdata:
            key, rest = cdata.split(b"\x00", 1)
            k_str = key.decode("latin-1", errors="ignore").lower()
            if k_str in ("chara", "ccv3") and len(rest) > 1:
                try:
                    found_payloads[k_str] = zlib.decompress(rest[1:])
                except Exception:
                    pass
        elif ctype == b"iTXt" and b"\x00" in cdata:
            key, rest = cdata.split(b"\x00", 1)
            k_str = key.decode("latin-1", errors="ignore").lower()
            if k_str in ("chara", "ccv3") and len(rest) >= 2:
                comp_flag = rest[0]
                parts = rest[2:].split(b"\x00", 2)
                if len(parts) == 3:
                    raw_txt = parts[2]
                    if comp_flag == 1:
                        try:
                            raw_txt = zlib.decompress(raw_txt)
                        except Exception:
                            continue
                    found_payloads[k_str] = raw_txt
        elif ctype == b"IEND":
            break

    raw_b64 = found_payloads.get("ccv3") or found_payloads.get("chara")
    if not raw_b64:
        return None

    try:
        decoded_str = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
        return json.loads(decoded_str)
    except Exception:
        try:
            return json.loads(raw_b64.decode("utf-8", errors="replace"))
        except Exception:
            return None


def normalize_to_v2_card(raw_obj: dict, fallback_name: str = "Unnamed", fallback_source: str = "") -> dict:
    """Ensures any V1/V2/V3 card dictionary has standard V2 'data' fields populated."""
    if not isinstance(raw_obj, dict):
        raw_obj = {}
    src = raw_obj.get("data") if isinstance(raw_obj.get("data"), dict) else raw_obj

    name = src.get("name") or raw_obj.get("name") or fallback_name
    description = src.get("description") or raw_obj.get("description") or ""
    personality = src.get("personality") or raw_obj.get("personality") or ""
    scenario = src.get("scenario") or raw_obj.get("scenario") or ""
    first_mes = src.get("first_mes") or raw_obj.get("first_mes") or ""
    mes_example = src.get("mes_example") or raw_obj.get("mes_example") or ""
    tags = src.get("tags") if isinstance(src.get("tags"), list) else []
    creator = src.get("creator") or raw_obj.get("creator") or "Unknown"
    alt_greetings = src.get("alternate_greetings") if isinstance(src.get("alternate_greetings"), list) else []
    ext = dict(src.get("extensions")) if isinstance(src.get("extensions"), dict) else {}
    if fallback_source and "source_url" not in ext:
        ext["source_url"] = fallback_source

    normalized = {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": name,
            "description": description,
            "personality": personality,
            "scenario": scenario,
            "first_mes": first_mes,
            "mes_example": mes_example,
            "creator_notes": src.get("creator_notes") or "",
            "system_prompt": src.get("system_prompt") or "",
            "post_history_instructions": src.get("post_history_instructions") or "",
            "alternate_greetings": alt_greetings,
            "tags": tags,
            "creator": creator,
            "character_version": src.get("character_version") or "1.0",
            "extensions": ext,
        },
        "name": name,
        "description": description,
        "personality": personality,
        "scenario": scenario,
        "first_mes": first_mes,
        "mes_example": mes_example,
    }
    if isinstance(src.get("character_book"), dict):
        normalized["data"]["character_book"] = src["character_book"]
    return normalized


# ================= TXT PARSERS (SEARCH & RESUME) =================
def parse_search_txt_file(raw_text: str) -> dict:
    lines = raw_text.splitlines()
    result = {
        "title": "",
        "desc": "",
        "globalTags": [],
        "globalTerms": [],
        "toggles": [],
        "warnings": [],
    }
    current_toggle = None

    def resolve_aliases(raw_list, line_num):
        resolved = []
        for item in raw_list:
            clean = item.strip().lower()
            if not clean:
                continue
            entry = ALIAS_LOOKUP.get(clean)
            if not entry:
                result["warnings"].append(f'Line {line_num}: Unknown tag alias "{item.strip()}" ignored.')
            elif not any(r["label"] == entry["label"] for r in resolved):
                resolved.append(entry)
        return resolved

    for idx, raw_line in enumerate(lines, start=1):
        trimmed = raw_line.strip()
        if not trimmed or trimmed.startswith("//"):
            continue

        m_start = re.match(r"^\[toggle:\s*(.+?)\]$", trimmed, re.IGNORECASE)
        if m_start:
            if current_toggle:
                result["warnings"].append(f'Line {idx}: Nested [toggle] detected; auto-closing "{current_toggle["name"]}".')
                result["toggles"].append(current_toggle)
            current_toggle = {
                "id": f"toggle_{len(result['toggles'])}_{int(time.time()*1000)}",
                "name": m_start.group(1).strip(),
                "enabled": True,
                "tags": [],
                "terms": [],
            }
            continue

        if re.match(r"^\[/toggle\]$", trimmed, re.IGNORECASE):
            if not current_toggle:
                result["warnings"].append(f"Line {idx}: Stray [/toggle] without matching opening tag.")
            else:
                result["toggles"].append(current_toggle)
                current_toggle = None
            continue

        if trimmed.startswith("@"):
            m_dir = re.match(r"^@([a-zA-Z0-9_-]+)\s*:\s*(.*)$", trimmed)
            if not m_dir:
                result["warnings"].append(f'Line {idx}: Malformed directive "{trimmed}" ignored.')
                continue
            key = m_dir.group(1).lower()
            val = m_dir.group(2).strip()
            if key == "title":
                result["title"] = val
            elif key == "desc":
                result["desc"] = val
            elif key == "tag":
                parsed_tags = resolve_aliases(val.split(","), idx)
                target_list = current_toggle["tags"] if current_toggle else result["globalTags"]
                for t in parsed_tags:
                    if not any(x["label"] == t["label"] for x in target_list):
                        target_list.append(t)
            else:
                result["warnings"].append(f'Line {idx}: Unknown directive "@{key}" ignored.')
            continue

        if current_toggle:
            current_toggle["terms"].append(trimmed)
        else:
            result["globalTerms"].append(trimmed)

    if current_toggle:
        result["warnings"].append(f"EOF: Unclosed [toggle: {current_toggle['name']}] auto-closed.")
        result["toggles"].append(current_toggle)

    return result


def parse_resume_txt_file(raw_text: str) -> tuple[list, list, dict]:
    lines = raw_text.splitlines()
    cards = []
    search_jobs = []
    seen_ids = set()
    meta = {"title": "", "hideBot": None, "sort": None, "platform": None}

    pending_title = ""
    pending_query = "Resume Queue"
    pending_job_label = ""
    pending_start_page = 1
    pending_known_total_pages = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("//"):
            m_title = re.match(r"^//\s*BOT_TITLE:\s*(.*)$", line, re.IGNORECASE)
            if m_title:
                pending_title = m_title.group(1).strip()
                continue
            m_query = re.match(r"^//\s*BOT_QUERY:\s*(.*)$", line, re.IGNORECASE)
            if m_query:
                pending_query = m_query.group(1).strip()
                continue
            m_job = re.match(r"^//\s*SEARCH_JOB:\s*(.*)$", line, re.IGNORECASE)
            if m_job:
                pending_job_label = m_job.group(1).strip()
                continue
            m_page = re.match(r"^//\s*SEARCH_PAGE_RANGE:\s*(\d+)(?:\s*-\s*(\d+))?", line, re.IGNORECASE)
            if m_page:
                pending_start_page = max(1, int(m_page.group(1)))
                pending_known_total_pages = int(m_page.group(2)) if m_page.group(2) else None
                continue
            continue

        if line.startswith("@"):
            m_dir = re.match(r"^@([a-zA-Z0-9_-]+)\s*:\s*(.*)$", line)
            if m_dir:
                k = m_dir.group(1).lower()
                v = m_dir.group(2).strip()
                if k == "title":
                    meta["title"] = v
                elif k == "hide_bot":
                    meta["hideBot"] = v.lower() in ("true", "checked", "1")
                elif k == "sort":
                    meta["sort"] = v
                elif k == "platform":
                    meta["platform"] = v.lower()
                elif k == "search_url" and v:
                    parsed = urlparse(v)
                    qs = parse_qs(parsed.query)
                    is_chub = "chub.ai" in parsed.netloc.lower()
                    url_page = int(qs.get("page", ["1"])[0]) if qs.get("page") else 1
                    start_page = max(pending_start_page, url_page)
                    q_param = (qs.get("query") or qs.get("search") or [""])[0]
                    search_jobs.append({
                        "label": pending_job_label or f"[Resume Search] {q_param or parsed.path} (from p.{start_page})",
                        "query": q_param,
                        "tags": [],
                        "sourceUrl": v,
                        "platform": "chub" if is_chub else "janny",
                        "startPage": start_page,
                        "knownTotalPages": pending_known_total_pages,
                    })
                    pending_job_label = ""
                    pending_start_page = 1
                    pending_known_total_pages = None
            continue

        parts = re.split(r"\t|\s+\|\s+", line)
        url_candidate = parts[0].strip()
        is_janny = bool(re.match(r"^https?://.*jannyai\.com/characters/", url_candidate, re.I)) or url_candidate.startswith("/characters/")
        is_chub = bool(re.match(r"^https?://.*chub\.ai/characters/", url_candidate, re.I))

        if is_janny or is_chub:
            base_origin = "https://chub.ai" if is_chub else "https://jannyai.com"
            full_url = urljoin(base_origin, url_candidate)
            platform = "chub" if is_chub else "janny"
            m_id = re.search(r"/characters/([^/?#]+(?:/[^/?#]+)?)", full_url, re.I)
            raw_id = unquote(m_id.group(1)) if m_id else full_url
            cid = f"{platform}:{raw_id}"
            if cid in seen_ids:
                continue
            seen_ids.add(cid)

            slug_part = unquote(full_url.split("/characters/")[-1])
            slug_part = re.sub(r"^[a-f0-9-]+_", "", slug_part, flags=re.I)
            slug_part = re.sub(r"^[^/]+/", "", slug_part)
            slug_title = re.sub(r"[-_]+", " ", slug_part).strip()

            title = (parts[1] if len(parts) > 1 and parts[1].strip() else (pending_title or slug_title or "(Untitled)")).strip()
            matched_query = (parts[2] if len(parts) > 2 and parts[2].strip() else (pending_query or "Resume Queue")).strip()

            card_item = {
                "id": cid,
                "platform": platform,
                "url": full_url,
                "title": title,
                "avatar": "",
                "tokens": "Unknown",
                "snippet": "",
                "tags": [],
                "matchedQuery": matched_query,
            }
            if platform == "chub":
                card_item["fullPath"] = raw_id
                card_item["creator"] = raw_id.split("/")[0] if "/" in raw_id else "ChubAI"
            cards.append(card_item)
            pending_title = ""

    return cards, search_jobs, meta