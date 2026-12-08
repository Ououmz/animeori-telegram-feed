import hashlib
import html
from io import BytesIO
import json
import os
import re
import time
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
import requests

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()
FEED_URL = os.environ["EPISODES_FEED_URL"]
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "https://animeori.edgeone.dev").rstrip("/")
MEDIA_BASE_URL = os.environ.get("MEDIA_BASE_URL", "https://animeori.ai.studio").rstrip("/")
GROUP_URL = os.environ.get("TELEGRAM_GROUP_URL", "").strip()
FANART_API_KEY = os.environ.get("FANART_API_KEY", "").strip()
STATE_FILE = "seen_episodes.json"
CUSTOM_LOGOS_FILE = "custom_logos.json"
DM_STATE_FILE = "logo_dm_state.json"
SENT_MESSAGES_FILE = "sent_messages.json"
LOGO_RETRY_FILE = "logo_retry_state.json"

MAX_AUTO_RETRY_ATTEMPTS = 24
MAX_AUTO_RETRIES_PER_RUN = 6

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", flags=re.IGNORECASE)
KEY_URL_LINE_REGEX = re.compile(r"^([^:\n]+?)\s*:\s*(https?://\S+)?\s*$", flags=re.IGNORECASE)


def load_seen() -> set[str]:
    if not os.path.exists(STATE_FILE):
        return set()
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return set(str(x) for x in data) if isinstance(data, list) else set()


def save_seen(seen: set[str]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=2, ensure_ascii=False)


def load_sent_messages() -> dict[str, dict]:
    if not os.path.exists(SENT_MESSAGES_FILE):
        return {}
    try:
        with open(SENT_MESSAGES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            result: dict[str, dict] = {}
            for ep_id, info in data.items():
                if isinstance(info, dict) and info.get("message_id") is not None:
                    result[str(ep_id)] = {
                        "message_id": int(info["message_id"]),
                        "logo_key": str(info.get("logo_key") or "").strip().lower(),
                        "logo_sig": str(info.get("logo_sig") or "").strip(),
                        "photo_url": str(info.get("photo_url") or "").strip(),
                        "has_banner": bool(info.get("has_banner", False)),
                    }
            return result
    except Exception as exc:
        print(f"[sent_messages.json] Errore lettura: {exc}")
    return {}


def save_sent_messages(sent_messages: dict[str, dict]) -> None:
    ordered = {k: sent_messages[k] for k in sorted(sent_messages.keys())}
    with open(SENT_MESSAGES_FILE, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2, ensure_ascii=False)


def normalize_custom_entry(val: object) -> dict:
    if isinstance(val, dict):
        fanart_flag = bool(val.get("fanart", False))
        url_val = str(val.get("url") or "").strip()
        return {"fanart": fanart_flag, "url": url_val}
    if isinstance(val, str):
        url_val = val.strip()
        return {"fanart": False, "url": url_val}
    return {"fanart": False, "url": ""}


def load_custom_logos() -> dict[str, dict]:
    if not os.path.exists(CUSTOM_LOGOS_FILE):
        return {}
    try:
        with open(CUSTOM_LOGOS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            result: dict[str, dict] = {}
            for k, v in data.items():
                key = str(k).strip().lower()
                if key:
                    result[key] = normalize_custom_entry(v)
            return result
    except Exception as exc:
        print(f"[custom_logos.json] Errore lettura: {exc}")
    return {}


def save_custom_logos(custom_logos: dict[str, dict]) -> None:
    ordered = {
        k: {
            "fanart": bool(custom_logos[k].get("fanart", False)),
            "url": str(custom_logos[k].get("url") or "").strip(),
        }
        for k in sorted(custom_logos.keys())
    }
    with open(CUSTOM_LOGOS_FILE, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2, ensure_ascii=False)


def get_logo_signature(logo_key: str, custom_logos: dict[str, dict]) -> str:
    entry = custom_logos.get(logo_key)
    if not isinstance(entry, dict):
        return ""
    fanart_flag = bool(entry.get("fanart", False))
    url_val = str(entry.get("url") or "").strip()
    return f"{int(fanart_flag)}|{url_val}"


def load_logo_retry_state() -> dict[str, dict]:
    if not os.path.exists(LOGO_RETRY_FILE):
        return {}
    try:
        with open(LOGO_RETRY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            result: dict[str, dict] = {}
            for k, v in data.items():
                key = str(k).strip().lower()
                if key and isinstance(v, dict):
                    result[key] = {
                        "attempts": int(v.get("attempts") or 0),
                        "last_error": str(v.get("last_error") or "").strip(),
                        "last_checked_ts": float(v.get("last_checked_ts") or 0.0),
                        "sample_ep": v.get("sample_ep") if isinstance(v.get("sample_ep"), dict) else {},
                        "title": str(v.get("title") or key).strip(),
                    }
            return result
    except Exception as exc:
        print(f"[logo_retry_state.json] Errore lettura: {exc}")
    return {}


def save_logo_retry_state(retry_state: dict[str, dict]) -> None:
    ordered = {k: retry_state[k] for k in sorted(retry_state.keys())}
    with open(LOGO_RETRY_FILE, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2, ensure_ascii=False)


def record_logo_failure(
    retry_state: dict[str, dict],
    retry_dirty: list[bool],
    cache_key: str,
    title: str,
    ep: dict,
    reason: str,
) -> None:
    prev = retry_state.get(cache_key) or {}
    attempts = int(prev.get("attempts") or 0) + 1
    compact_ep = {}
    for k in ("id", "hash", "title", "tvdb_id", "tvdbId", "thetvdb_id", "tvdb", "tmdb_id", "tmdbId", "tmdb", "show_id", "series_id"):
        if k in ep and ep[k] is not None:
            compact_ep[k] = ep[k]
    for sub in ("show", "series", "anime", "ids"):
        if isinstance(ep.get(sub), dict):
            compact_ep[sub] = ep[sub]

    retry_state[cache_key] = {
        "attempts": attempts,
        "last_error": reason[:240],
        "last_checked_ts": time.time(),
        "sample_ep": compact_ep or (prev.get("sample_ep") or {}),
        "title": title.strip() or prev.get("title") or cache_key,
    }
    retry_dirty[0] = True


def clear_logo_failure(
    retry_state: dict[str, dict],
    retry_dirty: list[bool],
    cache_key: str,
) -> None:
    if cache_key in retry_state:
        del retry_state[cache_key]
        retry_dirty[0] = True


def load_dm_state() -> dict:
    default_state = {
        "last_update_id": 0,
        "requested_keys": [],
        "pending_queue": [],
    }
    if not os.path.exists(DM_STATE_FILE):
        return default_state
    try:
        with open(DM_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            last_upd = int(data.get("last_update_id") or 0)
            req_keys = [
                str(x).strip().lower()
                for x in (data.get("requested_keys") or [])
                if str(x).strip()
            ]
            queue: list[dict] = []
            for item in (data.get("pending_queue") or []):
                if isinstance(item, dict) and str(item.get("key") or "").strip():
                    queue.append({
                        "key": str(item["key"]).strip().lower(),
                        "title": str(item.get("title") or item["key"]).strip(),
                        "message_id": item.get("message_id"),
                    })
            return {
                "last_update_id": last_upd,
                "requested_keys": req_keys,
                "pending_queue": queue,
            }
    except Exception as exc:
        print(f"[logo_dm_state.json] Errore lettura: {exc}")
    return default_state


def save_dm_state(dm_state: dict) -> None:
    clean_state = {
        "last_update_id": int(dm_state.get("last_update_id") or 0),
        "requested_keys": sorted(set(str(x).strip().lower() for x in (dm_state.get("requested_keys") or []) if str(x).strip())),
        "pending_queue": [
            {
                "key": str(item["key"]).strip().lower(),
                "title": str(item.get("title") or item["key"]).strip(),
                "message_id": item.get("message_id"),
            }
            for item in (dm_state.get("pending_queue") or [])
            if isinstance(item, dict) and str(item.get("key") or "").strip()
        ],
    }
    with open(DM_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(clean_state, f, indent=2, ensure_ascii=False)


def order_episodes_chronologically(episodes: list) -> list[dict]:
    valid = [ep for ep in episodes if isinstance(ep, dict)]
    return list(reversed(valid))


def normalize_hash(raw_hash: str) -> str:
    h = raw_hash.strip()
    if not h:
        return ""
    if not h.startswith("#"):
        h = "#" + (h if h.startswith("/") else "/" + h)
    elif len(h) > 1 and not h[1:].startswith("/"):
        h = "#/" + h[1:]
    return h


def build_episode_url(ep: dict) -> str:
    ep_hash = normalize_hash(str(ep.get("hash") or ""))
    if ep_hash:
        return f"{SITE_BASE_URL}/{ep_hash}"
    return f"{SITE_BASE_URL}/"


def build_image_url(ep: dict) -> str:
    img = str(ep.get("image") or "").strip()
    if not img:
        return ""
    if img.startswith("http://") or img.startswith("https://"):
        return img
    if img.startswith("/"):
        return f"{MEDIA_BASE_URL}{img}"
    return f"{MEDIA_BASE_URL}/{img}"


def is_dub_ita(title: str) -> bool:
    has_sub_ita = bool(re.search(r"\bSUB\s*ITA\b", title, flags=re.IGNORECASE))
    if has_sub_ita:
        return False
    return bool(
        re.search(r"\(\s*ITA\s*\)", title, flags=re.IGNORECASE)
        or re.search(r"\bITA\b", title, flags=re.IGNORECASE)
    )


def clean_title_for_logo(title: str) -> str:
    cleaned = re.sub(r"\(\s*ITA\s*\)", "", title, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bSUB\s*ITA\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bITA\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bHD\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—|")
    return cleaned or title.strip()


def get_logo_key(title: str) -> str:
    return clean_title_for_logo(title).strip().lower()


def _extract_int(val: object) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    m = re.search(r"\d+", str(val))
    return int(m.group(0)) if m else None


def parse_episode_range(ep: dict) -> tuple[str, int | None, bool]:
    raw_ep = str(ep.get("episode") or "").strip()
    cleaned_ep = re.sub(r"^\s*episodi?\s*[:\-]?\s*|\s*ep\.?\s*", "", raw_ep, flags=re.IGNORECASE).strip()

    start_val = _extract_int(ep.get("episodeStart") if ep.get("episodeStart") is not None else ep.get("episode_start"))
    end_val = _extract_int(ep.get("episodeEnd") if ep.get("episodeEnd") is not None else ep.get("episode_end"))
    count_val = _extract_int(ep.get("episodesCount") if ep.get("episodesCount") is not None else ep.get("episodes_count"))

    range_match = re.search(r"(\d+)\s*[-–—]\s*(\d+)", cleaned_ep)
    if range_match:
        a = int(range_match.group(1))
        b = int(range_match.group(2))
        if b > a:
            return f"{a}-{b}", b, True
        return f"{a}", a, False

    if start_val is not None and end_val is not None and end_val > start_val:
        return f"{start_val}-{end_val}", end_val, True

    single_match = re.search(r"\d+", cleaned_ep)
    single_num = int(single_match.group(0)) if single_match else start_val

    if count_val is not None and count_val > 1 and single_num is not None:
        end_calc = single_num + count_val - 1
        return f"{single_num}-{end_calc}", end_calc, True

    if single_num is not None:
        return str(single_num), single_num, False

    return cleaned_ep, None, False


def is_final_episode(ep: dict, end_ep_num: int | None) -> bool:
    for flag_key in ("isFinal", "is_final", "isLastEpisode", "is_last_episode", "isCompleted", "is_completed", "final"):
        val = ep.get(flag_key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes", "fine"):
            return True

    if re.search(r"\(\s*FINE\s*\)|\bFINE\b", str(ep.get("episode") or ""), flags=re.IGNORECASE):
        return True

    for total_key in ("totalEpisodes", "total_episodes", "lastEpisode", "last_episode", "maxEpisodes", "max_episodes"):
        total_val = _extract_int(ep.get(total_key))
        if total_val is not None and total_val > 0 and end_ep_num is not None and end_ep_num >= total_val:
            return True

    return False


def _truthy_flag(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "si", "sì")
    return False


def _extract_anime_type(ep: dict) -> str:
    containers: list[dict] = [ep]
    for sub_key in ("show", "series", "anime", "meta", "metadata"):
        sub_val = ep.get(sub_key)
        if isinstance(sub_val, dict):
            containers.append(sub_val)

    type_keys = ("animeType", "anime_type", "type", "mediaType", "media_type", "format")
    for box in containers:
        for key in type_keys:
            val = box.get(key)
            if isinstance(val, str) and val.strip():
                normalized = val.strip().lower()
                if normalized in ("tv", "ova", "ona", "special", "movie"):
                    return normalized
    return ""


def _is_first_release_of_series(ep: dict) -> bool:
    for flag_key in ("isNewSeries", "is_new_series", "newSeries", "new_series", "isFirstEpisode", "is_first_episode"):
        if _truthy_flag(ep.get(flag_key)):
            return True

    start_val = _extract_int(ep.get("episodeStart") if ep.get("episodeStart") is not None else ep.get("episode_start"))
    if start_val == 1:
        return True

    ep_label, _, _ = parse_episode_range(ep)
    if ep_label:
        first_num = _extract_int(ep_label.split("-")[0])
        if first_num == 1:
            return True

    return False


def extract_extra_tags(ep: dict) -> list[str]:
    anime_type = _extract_anime_type(ep)
    tags: list[str] = []

    if anime_type in ("tv", "ona") and _is_first_release_of_series(ep):
        tags.append("<b>(Nuova Serie)</b>")
    elif anime_type == "movie" or _truthy_flag(ep.get("isMovie") if ep.get("isMovie") is not None else ep.get("is_movie")):
        tags.append("<b>(Nuovo Movie)</b>")
    elif anime_type == "special" or _truthy_flag(ep.get("isSpecial") if ep.get("isSpecial") is not None else ep.get("is_special")):
        tags.append("<b>(Nuovo Special)</b>")
    elif anime_type == "ova" or _truthy_flag(ep.get("isOva") if ep.get("isOva") is not None else ep.get("is_ova")):
        tags.append("<b>(Nuovo OVA)</b>")

    return tags


def download_rgba_image(url: str, retries: int = 3) -> tuple[Image.Image | None, str]:
    if not url:
        return None, "URL vuoto"
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            r.raise_for_status()
            img = Image.open(BytesIO(r.content)).convert("RGBA")
            if img.width < 20 or img.height < 10:
                msg = f"Dimensioni troppo piccole ({img.width}x{img.height})"
                print(f"[Logo] {msg} per {url}")
                return None, msg
            return img, ""
        except Exception as exc:
            last_err = str(exc)
            print(f"[Logo] Tentativo {attempt}/{retries} fallito per ({url}): {exc}")
            if attempt < retries:
                time.sleep(1.5 * attempt)
    return None, last_err or "Errore download"


def extract_fanart_show_id(ep: dict) -> str:
    candidate_keys = (
        "tvdb_id",
        "tvdbId",
        "thetvdb_id",
        "tvdb",
        "tmdb_id",
        "tmdbId",
        "tmdb",
        "show_id",
        "showId",
        "series_id",
        "seriesId",
    )
    containers: list[dict] = [ep]
    for sub_key in ("show", "series", "anime", "ids", "meta", "metadata"):
        sub_val = ep.get(sub_key)
        if isinstance(sub_val, dict):
            containers.append(sub_val)

    for box in containers:
        for key in candidate_keys:
            val = box.get(key)
            if val is None:
                continue
            s = str(val).strip()
            digits = re.sub(r"\D+", "", s)
            if digits and (s.isdigit() or key.lower().startswith(("tvdb", "tmdb", "show", "series"))):
                return digits
    return ""


def fetch_from_fanart_tv(ep: dict, query_title: str) -> tuple[Image.Image | None, str]:
    if not FANART_API_KEY:
        msg = "FANART_API_KEY assente"
        print(f"[Fanart.tv] {msg} per '{query_title}'")
        return None, msg

    show_id = extract_fanart_show_id(ep)
    if not show_id:
        msg = "Nessun ID serie nel feed"
        print(f"[Fanart.tv] {msg} per '{query_title}' (chiavi: {list(ep.keys())})")
        return None, msg

    try:
        url = f"https://webservice.fanart.tv/v3/tv/{show_id}"
        resp = requests.get(
            url,
            params={"api_key": FANART_API_KEY},
            headers=HEADERS,
            timeout=20,
        )
        if resp.status_code != 200:
            msg = f"HTTP {resp.status_code}"
            print(f"[Fanart.tv] {msg} per '{query_title}' (ID {show_id})")
            return None, msg

        data = resp.json()

        def lang_rank(lang_val: str) -> int:
            lang = lang_val.strip().lower()
            if lang == "ja":
                return 0
            if lang == "en":
                return 1
            return 2

        candidates: list[tuple[int, int, str, str]] = []
        for field_idx, field in enumerate(("hdtvlogo", "clearlogo")):
            items = data.get(field)
            if not isinstance(items, list) or not items:
                continue
            for it in items:
                if not isinstance(it, dict):
                    continue
                logo_url = str(it.get("url") or "").strip()
                if not logo_url:
                    continue
                lang_label = str(it.get("lang") or "").strip()
                candidates.append((lang_rank(lang_label), field_idx, lang_label or "n/d", logo_url))

        candidates.sort(key=lambda item: (item[0], item[1]))

        last_dl_err = ""
        for _, _, lang_label, logo_url in candidates:
            logo_img, dl_err = download_rgba_image(logo_url, retries=3)
            if logo_img is not None:
                print(f"[Fanart.tv] Logo (lang={lang_label}) trovato per '{query_title}' (ID {show_id})")
                return logo_img, ""
            if dl_err:
                last_dl_err = dl_err

        msg = last_dl_err or "Nessun logo valido in hdtvlogo/clearlogo"
        print(f"[Fanart.tv] {msg} per '{query_title}' (ID {show_id})")
        return None, msg
    except Exception as exc:
        msg = str(exc)
        print(f"[Fanart.tv] Errore per '{query_title}' (ID {show_id}): {msg}")
        return None, msg


def get_anime_logo(
    ep: dict,
    title: str,
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    *,
    force_refresh: bool = False,
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> Image.Image | None:
    query_title = clean_title_for_logo(title)
    cache_key = query_title.strip().lower()
    if not cache_key:
        return None

    if not force_refresh and cache_key in logo_cache:
        cached = logo_cache[cache_key]
        return cached.copy() if cached is not None else None

    entry = custom_logos.get(cache_key)
    is_new_entry = entry is None
    if is_new_entry:
        entry = {"fanart": False, "url": ""}

    fanart_enabled = bool(entry.get("fanart", False))
    custom_url = str(entry.get("url") or "").strip()

    if not fanart_enabled and custom_url:
        logo_img, dl_err = download_rgba_image(custom_url, retries=3)
        if logo_img is not None:
            print(f"[custom_logos.json] Logo custom caricato per '{query_title}'")
            if retry_state is not None and retry_dirty is not None:
                clear_logo_failure(retry_state, retry_dirty, cache_key)
            logo_cache[cache_key] = logo_img.copy()
            return logo_img
        err_msg = f"URL custom non valido ({dl_err})"
        print(f"[custom_logos.json] {err_msg} per '{query_title}': {custom_url}")
        if retry_state is not None and retry_dirty is not None:
            record_logo_failure(retry_state, retry_dirty, cache_key, query_title, ep, err_msg)
        logo_cache[cache_key] = None
        return None

    logo_img, fanart_err = fetch_from_fanart_tv(ep, query_title)
    if logo_img is not None:
        if is_new_entry or not fanart_enabled:
            custom_logos[cache_key] = {"fanart": True, "url": custom_url}
            custom_logos_dirty[0] = True
        if retry_state is not None and retry_dirty is not None:
            clear_logo_failure(retry_state, retry_dirty, cache_key)
        logo_cache[cache_key] = logo_img.copy()
        return logo_img

    if is_new_entry:
        custom_logos[cache_key] = {"fanart": False, "url": custom_url}
        custom_logos_dirty[0] = True
        print(f"[custom_logos.json] Aggiunto '{cache_key}' (fanart=false) in attesa di URL")

    if retry_state is not None and retry_dirty is not None:
        record_logo_failure(retry_state, retry_dirty, cache_key, query_title, ep, fanart_err or "Logo non caricato")

    logo_cache[cache_key] = None
    return None


def auto_repair_failed_logos(
    episodes: list[dict],
    retry_state: dict[str, dict],
    retry_dirty: list[bool],
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    updated_logo_keys: set[str],
) -> None:
    if not retry_state:
        return

    latest_ep_by_key: dict[str, dict] = {}
    for ep in episodes:
        t = str(ep.get("title") or "").strip()
        k = get_logo_key(t)
        if k and k not in latest_ep_by_key:
            latest_ep_by_key[k] = ep

    now = time.time()
    eligible: list[tuple[float, str, dict]] = []

    for key, info in retry_state.items():
        attempts = int(info.get("attempts") or 0)
        if attempts >= MAX_AUTO_RETRY_ATTEMPTS:
            continue

        last_ts = float(info.get("last_checked_ts") or 0.0)
        # Backoff progressivo: minimo 15 min, poi 30 min, poi 60 min
        min_interval = 900.0 if attempts <= 2 else (1800.0 if attempts <= 6 else 3600.0)
        if last_ts > 0 and (now - last_ts) < min_interval:
            continue

        ep_ctx = latest_ep_by_key.get(key) or (info.get("sample_ep") if isinstance(info.get("sample_ep"), dict) else {})
        title_ctx = str((ep_ctx or {}).get("title") or info.get("title") or key).strip()
        eligible.append((last_ts, key, {"ep": ep_ctx or {}, "title": title_ctx}))

    eligible.sort(key=lambda x: x[0])
    checked = 0

    for _, key, ctx in eligible:
        if checked >= MAX_AUTO_RETRIES_PER_RUN:
            break
        checked += 1
        title_ctx = ctx["title"]
        ep_ctx = ctx["ep"]

        prev_sig = get_logo_signature(key, custom_logos)
        logo_img = get_anime_logo(
            ep_ctx,
            title_ctx,
            logo_cache,
            custom_logos,
            custom_logos_dirty,
            force_refresh=True,
            retry_state=retry_state,
            retry_dirty=retry_dirty,
        )
        new_sig = get_logo_signature(key, custom_logos)

        if logo_img is not None:
            print(f"[Auto-Repair] Logo recuperato automaticamente per '{key}'")
            if new_sig != prev_sig or key in retry_state:
                updated_logo_keys.add(key)
            clear_logo_failure(retry_state, retry_dirty, key)
        else:
            print(f"[Auto-Repair] Tentativo fallito per '{key}': {retry_state.get(key, {}).get('last_error', '')}")


def format_caption(ep: dict) -> str:
    raw_title = str(ep.get("title") or "Nuovo episodio").strip()
    ep_label, end_ep_num, is_range = parse_episode_range(ep)

    if ep_label:
        ep_part = f"Episodi {ep_label}" if is_range else f"Episodio {ep_label}"
    else:
        ep_part = "Nuovo episodio"

    tag_part = "ITA HD" if is_dub_ita(raw_title) else "SUB ITA HD"
    suffixes: list[str] = []
    suffixes.extend(extract_extra_tags(ep))
    if is_final_episode(ep, end_ep_num):
        suffixes.append("<b>(FINE)</b>")
    suffix_str = (" " + " ".join(suffixes)) if suffixes else ""

    clean_title = html.escape(raw_title)
    clean_ep_part = html.escape(ep_part)
    clean_tag_part = html.escape(tag_part)

    return f"↘️ Disponibile 「<b>{clean_title}</b>」 - {clean_ep_part} {clean_tag_part}{suffix_str}"


def build_reply_markup(ep: dict) -> dict:
    ep_label, _, _ = parse_episode_range(ep)
    if ep_label:
        ep_btn_label = f"Ep. {ep_label} Streaming & Download"
    else:
        ep_btn_label = "Streaming & Download"

    episode_url = build_episode_url(ep)
    rows = [
        [{"text": ep_btn_label, "url": episode_url}]
    ]

    if GROUP_URL:
        rows.append([{"text": "👥 GRUPPO", "url": GROUP_URL}])

    return {"inline_keyboard": rows}


def find_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def wrap_text_to_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _seed_from_title(title: str) -> int:
    digest = hashlib.md5(title.strip().lower().encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def _clamp_channel(val: float) -> int:
    return max(0, min(255, int(round(val))))


def extract_palette(src_img: Image.Image) -> tuple[tuple[int, int, int], tuple[int, int, int], bool]:
    small = src_img.convert("RGB").resize((120, 120), Image.Resampling.BILINEAR)
    quant = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT).convert("RGB")
    palette_counts = quant.getcolors(maxcolors=128) or []
    palette_counts.sort(key=lambda item: item[0], reverse=True)

    dominant_rgb = palette_counts[0][1] if palette_counts else (28, 30, 42)
    accent_rgb = dominant_rgb
    best_score = -1.0

    for _, rgb in palette_counts:
        r, g, b = rgb
        max_c = max(r, g, b)
        min_c = min(r, g, b)
        sat = (max_c - min_c) / float(max(1, max_c))
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        if 35 <= luma <= 230:
            score = sat * 1.4 + (1.0 - abs(luma - 135) / 135.0) * 0.4
            if score > best_score:
                best_score = score
                accent_rgb = rgb

    if best_score < 0.25 and len(palette_counts) > 1:
        accent_rgb = palette_counts[1][1]

    r_a, g_a, b_a = accent_rgb
    max_a = max(r_a, g_a, b_a)
    if max_a < 110:
        scale = 155.0 / float(max(1, max_a))
        accent_rgb = (_clamp_channel(r_a * scale), _clamp_channel(g_a * scale), _clamp_channel(b_a * scale))

    luma_dom = 0.299 * dominant_rgb[0] + 0.587 * dominant_rgb[1] + 0.114 * dominant_rgb[2]
    use_light_theme = luma_dom > 175.0
    return dominant_rgb, accent_rgb, use_light_theme


def extract_logo_colors(logo_img: Image.Image | None, fallback_rgb: tuple[int, int, int]) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    if logo_img is None:
        return fallback_rgb, fallback_rgb

    rgba = logo_img.convert("RGBA").resize((120, 64), Image.Resampling.BILINEAR)
    px = rgba.getdata()
    samples: list[tuple[float, tuple[int, int, int]]] = []

    for r, g, b, a in px:
        if a < 45:
            continue
        max_c = max(r, g, b)
        min_c = min(r, g, b)
        sat = (max_c - min_c) / float(max(1, max_c))
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        if 25 <= luma <= 245:
            score = sat * 1.5 + (a / 255.0) * 0.4
            samples.append((score, (r, g, b)))

    if not samples:
        return fallback_rgb, fallback_rgb

    samples.sort(key=lambda item: item[0], reverse=True)
    primary = samples[0][1]
    secondary = primary

    for _, rgb in samples[1:]:
        dist = ((rgb[0] - primary[0]) ** 2 + (rgb[1] - primary[1]) ** 2 + (rgb[2] - primary[2]) ** 2) ** 0.5
        if dist >= 45.0:
            secondary = rgb
            break

    def boost(c: tuple[int, int, int]) -> tuple[int, int, int]:
        m = max(c)
        if m < 115:
            s = 160.0 / float(max(1, m))
            return (_clamp_channel(c[0] * s), _clamp_channel(c[1] * s), _clamp_channel(c[2] * s))
        return c

    return boost(primary), boost(secondary)


def build_dynamic_backdrop(
    width: int,
    height: int,
    dominant_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    logo_primary_rgb: tuple[int, int, int],
    logo_secondary_rgb: tuple[int, int, int],
    light_theme: bool,
    seed: int,
) -> Image.Image:
    if light_theme:
        base_top = (
            _clamp_channel(238 + (dominant_rgb[0] - 200) * 0.12),
            _clamp_channel(240 + (dominant_rgb[1] - 200) * 0.12),
            _clamp_channel(246 + (dominant_rgb[2] - 200) * 0.12),
        )
        base_bot = (
            _clamp_channel(214 + (logo_primary_rgb[0] - 128) * 0.18),
            _clamp_channel(218 + (logo_primary_rgb[1] - 128) * 0.18),
            _clamp_channel(228 + (logo_primary_rgb[2] - 128) * 0.18),
        )
    else:
        base_top = (
            _clamp_channel(dominant_rgb[0] * 0.26 + 14),
            _clamp_channel(dominant_rgb[1] * 0.26 + 15),
            _clamp_channel(dominant_rgb[2] * 0.30 + 22),
        )
        base_bot = (
            _clamp_channel(dominant_rgb[0] * 0.14 + 8),
            _clamp_channel(dominant_rgb[1] * 0.14 + 9),
            _clamp_channel(dominant_rgb[2] * 0.18 + 14),
        )

    backdrop = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    draw = ImageDraw.Draw(backdrop)
    for y in range(height):
        t = y / float(max(1, height - 1))
        r = _clamp_channel(base_top[0] * (1.0 - t) + base_bot[0] * t)
        g = _clamp_channel(base_top[1] * (1.0 - t) + base_bot[1] * t)
        b = _clamp_channel(base_top[2] * (1.0 - t) + base_bot[2] * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b, 255))

    logo_glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ldraw = ImageDraw.Draw(logo_glow)
    center_x = 830 + ((seed % 110) - 55)
    center_y = 300 + (((seed >> 3) % 90) - 45)
    base_alpha = 52 if light_theme else 74

    for rad, mult in ((390, 0.28), (275, 0.55), (175, 0.90), (105, 1.0)):
        a = _clamp_channel(base_alpha * mult)
        ldraw.ellipse(
            (center_x - rad, center_y - rad * 0.72, center_x + rad, center_y + rad * 0.72),
            fill=(logo_primary_rgb[0], logo_primary_rgb[1], logo_primary_rgb[2], a),
        )

    sec_x = center_x + 150
    sec_y = center_y + (95 if (seed % 2 == 0) else -95)
    sec_alpha = 38 if light_theme else 54
    for rad, mult in ((280, 0.35), (170, 0.75), (95, 1.0)):
        a = _clamp_channel(sec_alpha * mult)
        ldraw.ellipse(
            (sec_x - rad, sec_y - rad * 0.75, sec_x + rad, sec_y + rad * 0.75),
            fill=(logo_secondary_rgb[0], logo_secondary_rgb[1], logo_secondary_rgb[2], a),
        )

    logo_glow = logo_glow.filter(ImageFilter.GaussianBlur(radius=56))
    backdrop = Image.alpha_composite(backdrop, logo_glow)

    accent_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(accent_layer)
    stripe_alpha = 36 if light_theme else 48
    offset_y = ((seed >> 8) % 100) - 50
    adraw.polygon(
        [
            (460, height),
            (610, height),
            (width + 80, 195 + offset_y),
            (width + 80, 250 + offset_y),
        ],
        fill=(logo_primary_rgb[0], logo_primary_rgb[1], logo_primary_rgb[2], stripe_alpha),
    )
    adraw.line(
        [(485, height - 34), (width - 42, 34)],
        fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], 85 if light_theme else 105),
        width=2,
    )
    return Image.alpha_composite(backdrop, accent_layer)


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=255)
    return mask


def draw_poster_card(
    canvas_rgba: Image.Image,
    src_img: Image.Image,
    accent_rgb: tuple[int, int, int],
    seed: int,
) -> Image.Image:
    card_w, card_h = 376, 524
    card_x, card_y = 38, 38
    radius = 22

    poster = ImageOps.fit(src_img.convert("RGB"), (card_w, card_h), method=Image.Resampling.LANCZOS).convert("RGBA")
    mask = _rounded_mask((card_w, card_h), radius=radius)

    shadow = Image.new("RGBA", (card_w + 36, card_h + 36), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle(
        [(22, 24), (22 + card_w, 24 + card_h)],
        radius=radius,
        fill=(0, 0, 0, 125),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=14))
    canvas_rgba.alpha_composite(shadow, dest=(card_x - 18, card_y - 16))

    border_box = Image.new("RGBA", (card_w + 6, card_h + 6), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border_box)
    bdraw.rounded_rectangle(
        [(0, 0), (card_w + 5, card_h + 5)],
        radius=radius + 2,
        fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], 190),
    )
    canvas_rgba.alpha_composite(border_box, dest=(card_x - 3, card_y - 3))

    poster.putalpha(mask)
    canvas_rgba.alpha_composite(poster, dest=(card_x, card_y))

    if (seed % 3) == 0:
        badge_layer = Image.new("RGBA", canvas_rgba.size, (0, 0, 0, 0))
        b_draw = ImageDraw.Draw(badge_layer)
        b_draw.rounded_rectangle(
            [(card_x + 14, card_y + 14), (card_x + 74, card_y + 20)],
            radius=3,
            fill=(255, 255, 255, 215),
        )
        canvas_rgba = Image.alpha_composite(canvas_rgba, badge_layer)

    return canvas_rgba


def draw_logo_or_title(
    canvas_rgba: Image.Image,
    title: str,
    left_w: int,
    logo_img: Image.Image | None,
    light_theme: bool,
) -> Image.Image:
    width, height = canvas_rgba.size
    right_x0 = left_w + 36
    right_width = width - right_x0 - 44

    if logo_img is not None:
        max_w = right_width
        max_h = int(height * 0.62)
        fitted_logo = ImageOps.contain(logo_img, (max_w, max_h), method=Image.Resampling.LANCZOS).convert("RGBA")

        lx = right_x0 + (right_width - fitted_logo.width) // 2
        ly = (height - fitted_logo.height) // 2

        shadow = Image.new("RGBA", fitted_logo.size, (0, 0, 0, 0))
        shadow_alpha = fitted_logo.split()[3].point(lambda a: int(a * (0.28 if light_theme else 0.50)))
        shadow.putalpha(shadow_alpha)
        canvas_rgba.alpha_composite(shadow, dest=(lx + 3, ly + 4))
        canvas_rgba.alpha_composite(fitted_logo, dest=(lx, ly))
        return canvas_rgba

    canvas_rgb = canvas_rgba.convert("RGB")
    draw = ImageDraw.Draw(canvas_rgb)
    font_size = 46
    font = find_font(font_size, bold=True)
    lines = wrap_text_to_width(draw, title, font, right_width)

    while len(lines) > 4 and font_size > 28:
        font_size -= 4
        font = find_font(font_size, bold=True)
        lines = wrap_text_to_width(draw, title, font, right_width)

    lines = lines[:5]
    line_heights = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_heights.append(bbox[3] - bbox[1])

    gap = 14
    total_text_h = sum(line_heights) + gap * max(0, len(lines) - 1)
    y = (height - total_text_h) // 2

    text_color = (20, 22, 32) if light_theme else (255, 255, 255)
    shadow_color = (255, 255, 255) if light_theme else (0, 0, 0)

    for line, lh in zip(lines, line_heights):
        bbox = draw.textbbox((0, 0), line, font=font)
        lw = bbox[2] - bbox[0]
        x = right_x0 + (right_width - lw) // 2
        draw.text((x + 2, y + 3), line, font=font, fill=shadow_color)
        draw.text((x, y), line, font=font, fill=text_color)
        y += lh + gap

    return canvas_rgb.convert("RGBA")


def build_banner_image(
    ep: dict,
    photo_url: str,
    title: str,
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> bytes | None:
    if not photo_url:
        return None
    try:
        resp = requests.get(photo_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        src_img = Image.open(BytesIO(resp.content)).convert("RGB")

        width, height = 1200, 600
        left_w = 440
        seed = _seed_from_title(clean_title_for_logo(title) or title)

        dominant_rgb, accent_rgb, light_theme = extract_palette(src_img)
        logo_img = get_anime_logo(
            ep,
            title,
            logo_cache,
            custom_logos,
            custom_logos_dirty,
            retry_state=retry_state,
            retry_dirty=retry_dirty,
        )
        logo_primary_rgb, logo_secondary_rgb = extract_logo_colors(logo_img, accent_rgb)

        canvas_rgba = build_dynamic_backdrop(
            width,
            height,
            dominant_rgb,
            accent_rgb,
            logo_primary_rgb,
            logo_secondary_rgb,
            light_theme,
            seed,
        )
        canvas_rgba = draw_poster_card(canvas_rgba, src_img, accent_rgb, seed)
        canvas_rgba = draw_logo_or_title(canvas_rgba, title, left_w=left_w, logo_img=logo_img, light_theme=light_theme)

        canvas = canvas_rgba.convert("RGB")
        out = BytesIO()
        canvas.save(out, format="JPEG", quality=92, optimize=True)
        return out.getvalue()
    except Exception as exc:
        print(f"Errore generazione banner: {exc}")
        return None


def telegram_post_with_retry(
    url: str,
    *,
    json_payload: dict | None = None,
    data: dict | None = None,
    files: dict | None = None,
    max_retries: int = 3,
) -> requests.Response | None:
    for _ in range(max_retries):
        resp = requests.post(url, json=json_payload, data=data, files=files, timeout=30)
        if resp.status_code == 429:
            retry_after = 5
            try:
                body = resp.json()
                retry_after = int(body.get("parameters", {}).get("retry_after", 5))
            except Exception:
                pass
            wait_sec = max(1, retry_after) + 1
            print(f"[Telegram 429] Attendo {wait_sec}s prima di riprovare...")
            time.sleep(wait_sec)
            continue
        return resp
    return None


def send_dm_text(text: str, reply_to_message_id: int | None = None) -> int | None:
    if not ADMIN_CHAT_ID:
        return None
    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
    payload: dict = {
        "chat_id": ADMIN_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id

    resp = telegram_post_with_retry(f"{api_base}/sendMessage", json_payload=payload)
    if resp is None or not resp.ok:
        return None
    try:
        body = resp.json()
        if body.get("ok"):
            return body.get("result", {}).get("message_id")
    except Exception:
        pass
    return None


def parse_key_url_pairs_from_text(text: str) -> list[tuple[str, str]]:
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    pairs: list[tuple[str, str]] = []
    idx = 0

    while idx < len(raw_lines):
        line = raw_lines[idx]
        m = KEY_URL_LINE_REGEX.match(line)
        if m:
            raw_key = m.group(1).strip().lower()
            inline_url = (m.group(2) or "").strip()

            next_url = ""
            if idx + 1 < len(raw_lines):
                nxt = raw_lines[idx + 1].strip()
                if not KEY_URL_LINE_REGEX.match(nxt) and not URL_REGEX.match(nxt) and (
                    nxt.startswith("/") or (inline_url and not inline_url.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")))
                ):
                    next_url = nxt
                    idx += 1

            combined_url = f"{inline_url}{next_url}".strip().rstrip(".,;:!?")
            if raw_key and re.match(r"^https?://\S+$", combined_url, flags=re.IGNORECASE):
                pairs.append((raw_key, combined_url))
            idx += 1
            continue

        if line.endswith(":") and len(line) > 1 and idx + 1 < len(raw_lines):
            raw_key = line[:-1].strip().lower()
            nxt = raw_lines[idx + 1].strip()
            url_matches = URL_REGEX.findall(nxt)
            if raw_key and url_matches:
                pairs.append((raw_key, url_matches[0].rstrip(".,;:!?")))
                idx += 2
                continue

        idx += 1

    return pairs


def process_dm_replies(
    dm_state: dict,
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    dm_state_dirty: list[bool],
    updated_logo_keys: set[str],
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> None:
    if not ADMIN_CHAT_ID:
        return

    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
    offset = int(dm_state.get("last_update_id") or 0) + 1

    try:
        resp = requests.get(
            f"{api_base}/getUpdates",
            params={"offset": offset, "timeout": 5, "allowed_updates": json.dumps(["message"])},
            timeout=20,
        )
        if not resp.ok:
            print(f"[DM getUpdates] HTTP {resp.status_code}")
            return
        body = resp.json()
        if not body.get("ok"):
            return
        updates = body.get("result") or []
    except Exception as exc:
        print(f"[DM getUpdates] Errore: {exc}")
        return

    max_seen_update_id = int(dm_state.get("last_update_id") or 0)
    queue: list[dict] = list(dm_state.get("pending_queue") or [])

    for upd in updates:
        if not isinstance(upd, dict):
            continue
        upd_id = int(upd.get("update_id") or 0)
        if upd_id > max_seen_update_id:
            max_seen_update_id = upd_id
            dm_state_dirty[0] = True

        msg = upd.get("message")
        if not isinstance(msg, dict):
            continue

        chat = msg.get("chat") or {}
        if str(chat.get("id") or "") != ADMIN_CHAT_ID:
            continue

        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            continue

        reply_to = msg.get("reply_to_message")
        replied_mid = reply_to.get("message_id") if isinstance(reply_to, dict) else None

        kv_pairs = parse_key_url_pairs_from_text(text)
        if kv_pairs:
            updated_items: list[str] = []
            handled_keys = set(k for k, _ in kv_pairs)
            queue = [q for q in queue if str(q.get("key") or "").strip().lower() not in handled_keys]

            for key, logo_url in kv_pairs:
                custom_logos[key] = {"fanart": False, "url": logo_url}
                updated_logo_keys.add(key)
                if retry_state is not None and retry_dirty is not None:
                    clear_logo_failure(retry_state, retry_dirty, key)
                updated_items.append(f"• <code>{html.escape(key)}</code> → {html.escape(logo_url)}")
                print(f"[DM] Salvato logo per '{key}' -> {logo_url}")

            custom_logos_dirty[0] = True
            dm_state_dirty[0] = True
            send_dm_text(
                "✅ Loghi aggiornati su <code>custom_logos.json</code>:\n" + "\n".join(updated_items),
                reply_to_message_id=msg.get("message_id"),
            )
            continue

        matches = URL_REGEX.findall(text)
        if not matches:
            continue

        logo_url = matches[0].rstrip(".,;:!?")
        if not queue:
            send_dm_text("ℹ️ Nessun anime in attesa di logo al momento.", reply_to_message_id=msg.get("message_id"))
            continue

        target_idx = 0
        if replied_mid is not None:
            for idx, q_item in enumerate(queue):
                if q_item.get("message_id") == replied_mid:
                    target_idx = idx
                    break

        target = queue.pop(target_idx)
        key = str(target["key"]).strip().lower()
        title_label = str(target.get("title") or key).strip()

        custom_logos[key] = {"fanart": False, "url": logo_url}
        updated_logo_keys.add(key)
        if retry_state is not None and retry_dirty is not None:
            clear_logo_failure(retry_state, retry_dirty, key)
        custom_logos_dirty[0] = True
        dm_state_dirty[0] = True

        print(f"[DM] Salvato logo per '{key}' -> {logo_url}")
        send_dm_text(
            f"✅ Logo salvato per <b>{html.escape(title_label)}</b> (<code>{html.escape(key)}</code>):\n{html.escape(logo_url)}\nAggiorno le locandine già inviate e lo userò per i prossimi episodi.",
            reply_to_message_id=msg.get("message_id"),
        )

    dm_state["last_update_id"] = max_seen_update_id
    dm_state["pending_queue"] = queue


def notify_missing_custom_logos(
    dm_state: dict,
    custom_logos: dict[str, dict],
    dm_state_dirty: list[bool],
) -> None:
    if not ADMIN_CHAT_ID:
        return

    requested_set = set(str(x).strip().lower() for x in (dm_state.get("requested_keys") or []) if str(x).strip())
    queue: list[dict] = list(dm_state.get("pending_queue") or [])
    queued_keys = set(str(item.get("key") or "").strip().lower() for item in queue)

    for key in sorted(custom_logos.keys()):
        entry = custom_logos[key]
        fanart_enabled = bool(entry.get("fanart", False))
        url_val = str(entry.get("url") or "").strip()

        if fanart_enabled or url_val:
            continue
        if key in requested_set or key in queued_keys:
            continue

        mid = send_dm_text(
            f"🖼️ Nessun logo trovato su Fanart.tv per <b>{html.escape(key)}</b>.\n"
            f"Rispondi a questo messaggio con l'URL diretto, oppure scrivi <code>{html.escape(key)}: URL</code>."
        )
        requested_set.add(key)
        queue.append({
            "key": key,
            "title": key,
            "message_id": mid,
        })
        dm_state_dirty[0] = True
        time.sleep(0.5)

    dm_state["requested_keys"] = sorted(requested_set)
    dm_state["pending_queue"] = queue


def send_text_message(api_base: str, text: str, reply_markup: dict) -> int | None:
    resp = telegram_post_with_retry(
        f"{api_base}/sendMessage",
        json_payload={
            "chat_id": CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": reply_markup,
        },
    )
    if resp is None or not resp.ok or not resp.json().get("ok", False):
        status = resp.status_code if resp is not None else "no-resp"
        detail = resp.text if resp is not None else ""
        print(f"Errore sendMessage Telegram: {status} {detail}")
        return None
    try:
        return resp.json().get("result", {}).get("message_id")
    except Exception:
        return None


def send_telegram_item(
    ep: dict,
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> tuple[bool, int | None, str, bool]:
    raw_title = str(ep.get("title") or "Nuovo episodio").strip()
    caption = format_caption(ep)
    reply_markup = build_reply_markup(ep)
    photo_url = build_image_url(ep)
    logo_key = get_logo_key(raw_title)
    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"

    banner_bytes = build_banner_image(
        ep,
        photo_url,
        raw_title,
        logo_cache,
        custom_logos,
        custom_logos_dirty,
        retry_state=retry_state,
        retry_dirty=retry_dirty,
    )
    if banner_bytes:
        resp = telegram_post_with_retry(
            f"{api_base}/sendPhoto",
            data={
                "chat_id": CHAT_ID,
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": json.dumps(reply_markup),
            },
            files={"photo": ("banner.jpg", banner_bytes, "image/jpeg")},
        )
        if resp is not None and resp.ok and resp.json().get("ok", False):
            mid = resp.json().get("result", {}).get("message_id")
            return True, mid, logo_key, True
        status = resp.status_code if resp is not None else "no-resp"
        detail = resp.text if resp is not None else ""
        print(f"Invio banner non riuscito, provo con URL: {status} {detail}")

    if photo_url:
        resp = telegram_post_with_retry(
            f"{api_base}/sendPhoto",
            json_payload={
                "chat_id": CHAT_ID,
                "photo": photo_url,
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
            },
        )
        if resp is not None and resp.ok and resp.json().get("ok", False):
            mid = resp.json().get("result", {}).get("message_id")
            return True, mid, logo_key, False
        status = resp.status_code if resp is not None else "no-resp"
        detail = resp.text if resp is not None else ""
        print(f"sendPhoto con URL non riuscito, uso sendMessage: {status} {detail}")

    mid = send_text_message(api_base, caption, reply_markup)
    return mid is not None, mid, logo_key, False


def edit_telegram_banner(
    message_id: int,
    ep: dict,
    photo_url: str,
    title: str,
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> bool:
    banner_bytes = build_banner_image(
        ep,
        photo_url,
        title,
        logo_cache,
        custom_logos,
        custom_logos_dirty,
        retry_state=retry_state,
        retry_dirty=retry_dirty,
    )
    if not banner_bytes:
        return False

    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"
    caption = format_caption(ep)
    reply_markup = build_reply_markup(ep)
    media_payload = {
        "type": "photo",
        "media": "attach://banner.jpg",
        "caption": caption,
        "parse_mode": "HTML",
    }

    resp = telegram_post_with_retry(
        f"{api_base}/editMessageMedia",
        data={
            "chat_id": CHAT_ID,
            "message_id": str(message_id),
            "media": json.dumps(media_payload),
            "reply_markup": json.dumps(reply_markup),
        },
        files={"banner.jpg": ("banner.jpg", banner_bytes, "image/jpeg")},
    )
    if resp is not None and resp.ok and resp.json().get("ok", False):
        return True

    status = resp.status_code if resp is not None else "no-resp"
    detail = resp.text if resp is not None else ""
    print(f"[editMessageMedia] Errore su message_id={message_id}: {status} {detail}")
    return False


def refresh_existing_messages(
    episodes: list[dict],
    sent_messages: dict[str, dict],
    sent_messages_dirty: list[bool],
    updated_logo_keys: set[str],
    logo_cache: dict[str, Image.Image | None],
    custom_logos: dict[str, dict],
    custom_logos_dirty: list[bool],
    retry_state: dict[str, dict] | None = None,
    retry_dirty: list[bool] | None = None,
) -> None:
    if not sent_messages:
        return

    ep_by_id: dict[str, dict] = {}
    for ep in episodes:
        ep_id = str(ep.get("id") or ep.get("hash") or "").strip()
        if ep_id:
            ep_by_id[ep_id] = ep

    updated_count = 0
    for ep_id, info in sent_messages.items():
        if not info.get("has_banner"):
            continue

        ep = ep_by_id.get(ep_id)
        if not ep:
            continue

        msg_logo_key = str(info.get("logo_key") or "").strip().lower()
        prev_photo_url = str(info.get("photo_url") or "").strip()
        new_photo_url = build_image_url(ep)

        prev_logo_sig = str(info.get("logo_sig") or "").strip()
        current_logo_sig = get_logo_signature(msg_logo_key, custom_logos)

        logo_changed = bool(
            (updated_logo_keys and msg_logo_key in updated_logo_keys)
            or (current_logo_sig and current_logo_sig != prev_logo_sig)
        )
        cover_changed = bool(new_photo_url and new_photo_url != prev_photo_url)

        if not logo_changed and not cover_changed:
            continue

        effective_photo_url = new_photo_url or prev_photo_url
        raw_title = str(ep.get("title") or msg_logo_key).strip()
        message_id = int(info["message_id"])

        if edit_telegram_banner(
            message_id,
            ep,
            effective_photo_url,
            raw_title,
            logo_cache,
            custom_logos,
            custom_logos_dirty,
            retry_state=retry_state,
            retry_dirty=retry_dirty,
        ):
            info["photo_url"] = effective_photo_url
            info["logo_sig"] = get_logo_signature(msg_logo_key, custom_logos)
            sent_messages_dirty[0] = True
            updated_count += 1
            reasons = []
            if logo_changed:
                reasons.append("logo")
            if cover_changed:
                reasons.append("copertina")
            print(f"[editMessageMedia] Aggiornato ({', '.join(reasons)}) per ep_id={ep_id} (msg={message_id})")
            time.sleep(1.2)

    if updated_count > 0:
        print(f"Aggiornati {updated_count} messaggi già inviati.")


def main() -> None:
    custom_logos = load_custom_logos()
    custom_logos_dirty = [False]
    dm_state = load_dm_state()
    dm_state_dirty = [False]
    sent_messages = load_sent_messages()
    sent_messages_dirty = [False]
    retry_state = load_logo_retry_state()
    retry_dirty = [False]
    updated_logo_keys: set[str] = set()

    process_dm_replies(
        dm_state,
        custom_logos,
        custom_logos_dirty,
        dm_state_dirty,
        updated_logo_keys,
        retry_state=retry_state,
        retry_dirty=retry_dirty,
    )

    res = requests.get(FEED_URL, headers=HEADERS, timeout=30)
    res.raise_for_status()
    payload = res.json()

    if isinstance(payload, list):
        episodes = payload
    elif isinstance(payload, dict):
        episodes = payload.get("episodes") or payload.get("items") or []
    else:
        episodes = []

    all_feed_dicts = [ep for ep in episodes if isinstance(ep, dict)]
    logo_cache: dict[str, Image.Image | None] = {}

    auto_repair_failed_logos(
        all_feed_dicts,
        retry_state,
        retry_dirty,
        logo_cache,
        custom_logos,
        custom_logos_dirty,
        updated_logo_keys,
    )

    ordered_episodes = order_episodes_chronologically(episodes)
    seen = load_seen()
    new_sent = 0

    for ep in ordered_episodes:
        ep_id = str(ep.get("id") or ep.get("hash") or "").strip()
        if not ep_id or ep_id in seen:
            continue
        ok, mid, logo_key, has_banner = send_telegram_item(
            ep,
            logo_cache,
            custom_logos,
            custom_logos_dirty,
            retry_state=retry_state,
            retry_dirty=retry_dirty,
        )
        if ok:
            seen.add(ep_id)
            new_sent += 1
            if mid is not None:
                sent_messages[ep_id] = {
                    "message_id": mid,
                    "logo_key": logo_key,
                    "logo_sig": get_logo_signature(logo_key, custom_logos),
                    "photo_url": build_image_url(ep),
                    "has_banner": has_banner,
                }
                sent_messages_dirty[0] = True
            time.sleep(1.5)

    refresh_existing_messages(
        all_feed_dicts,
        sent_messages,
        sent_messages_dirty,
        updated_logo_keys,
        logo_cache,
        custom_logos,
        custom_logos_dirty,
        retry_state=retry_state,
        retry_dirty=retry_dirty,
    )

    preview_items: list = []
    if isinstance(payload, dict):
        for extra_key in ("upcoming", "recentAdditions", "recent_additions", "calendar"):
            extra_val = payload.get(extra_key)
            if isinstance(extra_val, list):
                preview_items.extend(extra_val)

    for item in preview_items:
        if not isinstance(item, dict):
            continue
        preview_title = str(item.get("title") or "").strip()
        if preview_title:
            get_anime_logo(
                item,
                preview_title,
                logo_cache,
                custom_logos,
                custom_logos_dirty,
                retry_state=retry_state,
                retry_dirty=retry_dirty,
            )

    notify_missing_custom_logos(dm_state, custom_logos, dm_state_dirty)

    if custom_logos_dirty[0]:
        save_custom_logos(custom_logos)

    if dm_state_dirty[0]:
        save_dm_state(dm_state)

    if sent_messages_dirty[0]:
        save_sent_messages(sent_messages)

    if retry_dirty[0]:
        save_logo_retry_state(retry_state)

    if new_sent > 0:
        save_seen(seen)
        print(f"Pubblicati {new_sent} nuovi episodi.")
    else:
        print("Nessun nuovo episodio da pubblicare.")


if __name__ == "__main__":
    main()
