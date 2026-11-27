import os
import re
import sys
from urllib.parse import unquote, urlparse

HISTORY_FILE = "jmd_downloaded_ids_v1.json"
SESSION_AUTH_FILE = "jmd_session_auth_v1.json"

COMPATIBLE_DOMAINS = (
    "jannyai.com",
    "chub.ai",
    "charhub.io",
)

# ================= TAG LEGEND & ALIAS MAP =================
TAG_LEGEND = [
    {"aliases": ["male"], "label": "Male", "full": "👨‍🦰 Male", "fallbackId": 1},
    {"aliases": ["female"], "label": "Female", "full": "👩‍🦰 Female", "fallbackId": 2},
    {"aliases": ["nonbinary", "nb"], "label": "Non-binary", "full": "🌈 Non-binary", "fallbackId": 3},
    {"aliases": ["celebrity", "celeb"], "label": "Celebrity", "full": "🎭 Celebrity", "fallbackId": 4},
    {"aliases": ["oc"], "label": "OC", "full": "🧑‍🎨 OC", "fallbackId": 5},
    {"aliases": ["fictional"], "label": "Fictional", "full": "📚 Fictional", "fallbackId": 6},
    {"aliases": ["real"], "label": "Real", "full": "👤 Real", "fallbackId": 7},
    {"aliases": ["game"], "label": "Game", "full": "🎮 Game", "fallbackId": 8},
    {"aliases": ["anime"], "label": "Anime", "full": "📺 Anime", "fallbackId": 9},
    {"aliases": ["historical"], "label": "Historical", "full": "🏰 Historical", "fallbackId": 10},
    {"aliases": ["royalty"], "label": "Royalty", "full": "👑 Royalty", "fallbackId": 11},
    {"aliases": ["detective"], "label": "Detective", "full": "🕵️‍♀️ Detective", "fallbackId": 12},
    {"aliases": ["hero"], "label": "Hero", "full": "🦸‍♂️ Hero", "fallbackId": 13},
    {"aliases": ["villain"], "label": "Villain", "full": "🦹‍♂️ Villain", "fallbackId": 14},
    {"aliases": ["magical"], "label": "Magical", "full": "🔮 Magical", "fallbackId": 15},
    {"aliases": ["nonhuman"], "label": "Non-human", "full": "🦄 Non-human", "fallbackId": 16},
    {"aliases": ["monster"], "label": "Monster", "full": "👹 Monster", "fallbackId": 17},
    {"aliases": ["monstergirl"], "label": "Monster Girl", "full": "👧 Monster Girl", "fallbackId": 18},
    {"aliases": ["alien"], "label": "Alien", "full": "👽 Alien", "fallbackId": 19},
    {"aliases": ["robot"], "label": "Robot", "full": "🤖 Robot", "fallbackId": 20},
    {"aliases": ["politics"], "label": "Politics", "full": "📜 Politics", "fallbackId": 21},
    {"aliases": ["vampire"], "label": "Vampire", "full": "🧛‍♂️ Vampire", "fallbackId": 22},
    {"aliases": ["giant"], "label": "Giant", "full": "🧖🏼‍♀️ Giant", "fallbackId": 23},
    {"aliases": ["openai"], "label": "OpenAI", "full": "🤐 OpenAI", "fallbackId": 24},
    {"aliases": ["elf"], "label": "Elf", "full": "🧝‍♀️ Elf", "fallbackId": 25},
    {"aliases": ["multiple"], "label": "Multiple", "full": "👭 Multiple", "fallbackId": 26},
    {"aliases": ["vtuber"], "label": "VTuber", "full": "👩🏼‍💻 VTuber", "fallbackId": 27},
    {"aliases": ["dominant", "dom"], "label": "Dominant", "full": "⛓️ Dominant", "fallbackId": 28},
    {"aliases": ["submissive", "sub"], "label": "Submissive", "full": "🙇 Submissive", "fallbackId": 29},
    {"aliases": ["scenario"], "label": "Scenario", "full": "🪢 Scenario", "fallbackId": 30},
    {"aliases": ["pokemon"], "label": "Pokemon", "full": "🐙 Pokemon", "fallbackId": 31},
    {"aliases": ["assistant"], "label": "Assistant", "full": "💁 Assistant", "fallbackId": 32},
    {"aliases": ["nonenglish"], "label": "Non-English", "full": "🌎 Non-English", "fallbackId": 33},
    {"aliases": ["philosophy"], "label": "Philosophy", "full": "📙 Philosophy", "fallbackId": 34},
    {"aliases": ["rpg"], "label": "RPG", "full": "🎲 RPG", "fallbackId": 35},
    {"aliases": ["religion"], "label": "Religon", "full": "⛪️ Religon", "fallbackId": 36},
    {"aliases": ["books"], "label": "Books", "full": "📚 Books", "fallbackId": 37},
    {"aliases": ["anypov"], "label": "AnyPOV", "full": "👤 AnyPOV", "fallbackId": 38},
    {"aliases": ["angst"], "label": "Angst", "full": "💔 Angst", "fallbackId": 39},
    {"aliases": ["demihuman"], "label": "Demi-Human", "full": "🧬 Demi-Human", "fallbackId": 40},
    {"aliases": ["enemies-to-lovers", "e2l"], "label": "Enemies to Lovers", "full": "⚔️ Enemies to Lovers", "fallbackId": 41},
    {"aliases": ["smut"], "label": "Smut", "full": "❤️‍🔥 Smut", "fallbackId": 42},
    {"aliases": ["mlm"], "label": "MLM", "full": "👨‍❤️‍👨 MLM", "fallbackId": 43},
    {"aliases": ["wlw"], "label": "WLW", "full": "👩‍❤️‍👩 WLW", "fallbackId": 44},
    {"aliases": ["deaddove"], "label": "Dead Dove", "full": "🕊️🗡️ Dead Dove", "fallbackId": 45},
    {"aliases": ["fluff"], "label": "Fluff", "full": "❤️‍🩹 Fluff", "fallbackId": 46},
    {"aliases": ["horror"], "label": "Horror", "full": "🔦 Horror", "fallbackId": 47},
    {"aliases": ["comedy"], "label": "Comedy", "full": "😂 Comedy", "fallbackId": 48},
    {"aliases": ["furry"], "label": "Furry", "full": "🐺 Furry", "fallbackId": 49},
    {"aliases": ["fempov"], "label": "FemPov", "full": "👩 FemPov", "fallbackId": 50},
    {"aliases": ["malepov"], "label": "MalePov", "full": "👨 MalePov", "fallbackId": 51},
    {"aliases": ["switch"], "label": "Switch", "full": "🌗 Switch", "fallbackId": 52},
    {"aliases": ["trans"], "label": "Trans", "full": "🏳️‍⚧️ Trans", "fallbackId": 53},
    {"aliases": ["staffpick"], "label": "Staff Pick", "full": "🌀 Staff Pick", "fallbackId": 54},
    {"aliases": ["beginning"], "label": "The Beginning", "full": "🐉 The Beginning", "fallbackId": 55},
    {"aliases": ["scifi", "sci-fi"], "label": "Sci-Fi", "full": "🛸 Sci-Fi", "fallbackId": 56},
    {"aliases": ["music"], "label": "Music Mania", "full": "💽 Music Mania", "fallbackId": 57},
]

ALIAS_LOOKUP = {}
for _entry in TAG_LEGEND:
    for _alias in _entry["aliases"]:
        ALIAS_LOOKUP[_alias.lower()] = _entry


# ================= GENERAL HELPER FUNCTIONS =================
def format_bytes(size_bytes: int) -> str:
    if not size_bytes:
        return "0 B"
    units = ["B", "KB", "MB", "GB"]
    idx = 0
    val = float(size_bytes)
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.2f} {units[idx]}"


def format_duration(seconds: float) -> str:
    if seconds < 0 or seconds == float("inf"):
        return "--"
    if seconds < 1:
        return f"{int(seconds * 1000)}ms"
    total_sec = int(seconds)
    mins, secs = divmod(total_sec, 60)
    return f"{mins}m {secs}s" if mins > 0 else f"{secs}s"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "untitled")).strip()
    return cleaned[:100] or "untitled"


def parse_token_numeric(token_str) -> int:
    if not token_str:
        return 0
    digits = re.sub(r"[^\d]", "", str(token_str))
    return int(digits) if digits else 0


def estimate_card_tokens(v2_obj: dict) -> int:
    data = v2_obj.get("data") if isinstance(v2_obj.get("data"), dict) else v2_obj
    ext = data.get("extensions") if isinstance(data.get("extensions"), dict) else {}
    tok = parse_token_numeric(ext.get("tokens"))
    if tok > 0:
        return tok
    combined = " ".join(
        str(data.get(k) or "")
        for k in ("name", "description", "personality", "scenario", "first_mes", "mes_example", "system_prompt")
    )
    return max(1, len(combined) // 4) if combined.strip() else 0


def map_sort_to_chub(sort_order: str) -> str:
    return {
        "popular": "download_count",
        "newest": "created_at",
        "trending": "trending",
        "tokens": "n_tokens",
    }.get(sort_order, "default")


def is_single_character_url(url: str) -> tuple[bool, str, str]:
    """Returns (is_single, platform, id_or_path) if URL points directly to a character page."""
    if not re.match(r"^https?://", url, re.I):
        return False, "", ""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")

    if "chub.ai" in host:
        m = re.match(r"^/characters/([^/]+/[^/]+)$", path)
        if m:
            return True, "chub", unquote(m.group(1))
    elif "jannyai.com" in host:
        m = re.match(r"^/characters/([^/]+)$", path)
        if m and m.group(1).lower() != "search":
            return True, "janny", unquote(m.group(1))
    return False, "", ""


def find_chrome_executable() -> str | None:
    candidates = []
    if sys.platform.startswith("win"):
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
                candidates.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    else:
        candidates.extend([
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ])
    for path in candidates:
        if os.path.exists(path):
            return path
    return None