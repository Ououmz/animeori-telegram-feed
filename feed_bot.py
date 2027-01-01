import hashlib
import html
from io import BytesIO
import json
import os
import re
import time
from PIL import Image, ImageDraw, ImageFilter, ImageOps
import requests

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
FEED_URL = os.environ["EPISODES_FEED_URL"]
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "https://animeori.edgeone.dev").rstrip("/")
MEDIA_BASE_URL = os.environ.get("MEDIA_BASE_URL", "https://animeori.ai.studio").rstrip("/")
GROUP_URL = os.environ.get("TELEGRAM_GROUP_URL", "").strip()
STATE_FILE = "seen_episodes.json"
SENT_MESSAGES_FILE = "sent_messages.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
}


def _atomic_write_json(path: str, data: object) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    serialized = json.dumps(data, indent=2, ensure_ascii=False)
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(serialized)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def load_seen() -> set[str]:
    if not os.path.exists(STATE_FILE):
        return set()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(str(x).strip() for x in data if str(x).strip()) if isinstance(data, list) else set()
    except Exception as exc:
        print(f"[seen_episodes.json] Errore lettura: {exc}")
        return set()


def save_seen(seen: set[str]) -> None:
    _atomic_write_json(STATE_FILE, sorted(seen))


def normalize_hash(raw_hash: str) -> str:
    h = raw_hash.strip()
    if not h:
        return ""
    if not h.startswith("#"):
        h = "#" + (h if h.startswith("/") else "/" + h)
    elif len(h) > 1 and not h[1:].startswith("/"):
        h = "#/" + h[1:]
    return h


def is_dub_ita(title: str) -> bool:
    has_sub_ita = bool(re.search(r"\bSUB\s*ITA\b", title, flags=re.IGNORECASE))
    if has_sub_ita:
        return False
    return bool(
        re.search(r"\(\s*ITA\s*\)", title, flags=re.IGNORECASE)
        or re.search(r"\bITA\b", title, flags=re.IGNORECASE)
    )


def clean_title_for_key(title: str) -> str:
    cleaned = re.sub(r"\(\s*ITA\s*\)", "", title, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bSUB\s*ITA\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bITA\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bHD\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -–—|")
    return cleaned or title.strip()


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


def _episode_bounds(ep: dict) -> tuple[int | None, int | None]:
    label, end_num, is_range = parse_episode_range(ep)
    if not label:
        return None, None
    parts = label.split("-")
    start_num = _extract_int(parts[0])
    if is_range and len(parts) > 1:
        parsed_end = _extract_int(parts[1])
        return start_num, parsed_end if parsed_end is not None else end_num
    return start_num, start_num


def get_episode_keys(ep: dict) -> list[str]:
    keys: list[str] = []
    raw_id = str(ep.get("id") or "").strip()
    raw_hash = normalize_hash(str(ep.get("hash") or "")).lower()
    raw_title = str(ep.get("title") or "").strip()
    title = re.sub(r"\s+", " ", raw_title.lower())
    canon_title = re.sub(r"\s+", " ", clean_title_for_key(raw_title).lower())
    episode = re.sub(r"\s+", " ", str(ep.get("episode") or "").strip().lower())
    ep_label, _, _ = parse_episode_range(ep)
    dub_tag = "ita" if is_dub_ita(raw_title) else "sub"

    if raw_id:
        keys.append(raw_id)
    if raw_hash:
        keys.append(raw_hash)
    if title or episode:
        keys.append(f"ep::{title}::{episode}")
    if canon_title or ep_label:
        keys.append(f"canon::{canon_title}::{ep_label.lower()}::{dub_tag}")

    seen_local: set[str] = set()
    ordered: list[str] = []
    for k in keys:
        if k and k not in seen_local:
            seen_local.add(k)
            ordered.append(k)
    return ordered


def get_primary_ep_id(ep: dict) -> str:
    keys = get_episode_keys(ep)
    return keys[0] if keys else ""


def expand_range_episode_keys(ep: dict) -> list[str]:
    keys = get_episode_keys(ep)
    raw_title = str(ep.get("title") or "").strip()
    title = re.sub(r"\s+", " ", raw_title.lower())
    canon_title = re.sub(r"\s+", " ", clean_title_for_key(raw_title).lower())
    dub_tag = "ita" if is_dub_ita(raw_title) else "sub"
    start_num, end_num = _episode_bounds(ep)

    if start_num is not None and end_num is not None and end_num >= start_num:
        if (end_num - start_num) <= 500:
            for n in range(start_num, end_num + 1):
                for base in (title, canon_title):
                    if not base:
                        continue
                    for k in (f"ep::{base}::{n}", f"canon::{base}::{n}::{dub_tag}"):
                        if k not in keys:
                            keys.append(k)
    return keys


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
                        "photo_url": str(info.get("photo_url") or "").strip(),
                        "title": str(info.get("title") or "").strip(),
                        "episode": str(info.get("episode") or "").strip(),
                        "hash": str(info.get("hash") or "").strip(),
                        "has_banner": bool(info.get("has_banner", False)),
                    }
            return result
    except Exception as exc:
        print(f"[sent_messages.json] Errore lettura: {exc}")
    return {}


def save_sent_messages(sent_messages: dict[str, dict]) -> None:
    ordered = {k: sent_messages[k] for k in sorted(sent_messages.keys())}
    _atomic_write_json(SENT_MESSAGES_FILE, ordered)


def collect_sent_message_keys(sent_messages: dict[str, dict]) -> set[str]:
    known: set[str] = set()
    for ep_id, info in sent_messages.items():
        ep_key = str(ep_id or "").strip().lower()
        if ep_key:
            known.add(ep_key)
        raw_hash = normalize_hash(str(info.get("hash") or "")).lower()
        if raw_hash:
            known.add(raw_hash)
        synthetic_ep = {
            "title": info.get("title") or "",
            "episode": info.get("episode") or "",
            "hash": info.get("hash") or "",
        }
        for k in get_episode_keys(synthetic_ep):
            known.add(k)
    return known


def order_episodes_chronologically(episodes: list) -> list[dict]:
    valid = [ep for ep in episodes if isinstance(ep, dict)]
    return list(reversed(valid))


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


def coalesce_episodes_for_run(episodes: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Non accorpa episodi separati del feed: rispetta solo gli intervalli già presenti in /episodes-feed.json."""
    return [(ep, [ep]) for ep in episodes]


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


def _is_movie_release(ep: dict) -> bool:
    return _extract_anime_type(ep) == "movie" or _truthy_flag(
        ep.get("isMovie") if ep.get("isMovie") is not None else ep.get("is_movie")
    )


def is_single_total_release(ep: dict, end_ep_num: int | None) -> bool:
    containers: list[dict] = [ep]
    for sub_key in ("show", "series", "anime", "meta", "metadata"):
        sub_val = ep.get(sub_key)
        if isinstance(sub_val, dict):
            containers.append(sub_val)

    total_keys = ("totalEpisodes", "total_episodes", "lastEpisode", "last_episode", "maxEpisodes", "max_episodes")
    total_vals: list[int] = []
    for box in containers:
        for key in total_keys:
            val = _extract_int(box.get(key))
            if val is not None and val > 0:
                total_vals.append(val)

    if total_vals and max(total_vals) == 1:
        return True

    count_val = _extract_int(ep.get("episodesCount") if ep.get("episodesCount") is not None else ep.get("episodes_count"))
    if count_val == 1 and not total_vals:
        return True

    if _is_movie_release(ep) and (not total_vals or max(total_vals) <= 1) and (end_ep_num is None or end_ep_num <= 1):
        return True

    return False


def is_final_episode(ep: dict, end_ep_num: int | None) -> bool:
    if is_single_total_release(ep, end_ep_num):
        return False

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
        if total_val is not None and total_val > 1 and end_ep_num is not None and end_ep_num >= total_val:
            return True

    return False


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
    elif _is_movie_release(ep):
        tags.append("<b>(Nuovo Movie)</b>")
    elif anime_type == "special" or _truthy_flag(ep.get("isSpecial") if ep.get("isSpecial") is not None else ep.get("is_special")):
        tags.append("<b>(Nuovo Special)</b>")
    elif anime_type == "ova" or _truthy_flag(ep.get("isOva") if ep.get("isOva") is not None else ep.get("is_ova")):
        tags.append("<b>(Nuovo OVA)</b>")

    return tags


def format_caption(ep: dict) -> str:
    raw_title = str(ep.get("title") or "Nuovo episodio").strip()
    ep_label, end_ep_num, is_range = parse_episode_range(ep)

    if _is_movie_release(ep):
        ep_part = f"Film Ep. {ep_label}" if ep_label else "Film"
    elif ep_label:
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
    rows = [[{"text": ep_btn_label, "url": episode_url}]]
    if GROUP_URL:
        rows.append([{"text": "👥 GRUPPO", "url": GROUP_URL}])
    return {"inline_keyboard": rows}


def _clamp_channel(val: float) -> int:
    return max(0, min(255, int(round(val))))


def extract_palette(src_img: Image.Image) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    small = src_img.convert("RGB").resize((120, 120), Image.Resampling.BILINEAR)
    quant = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT).convert("RGB")
    palette_counts = quant.getcolors(maxcolors=128) or []
    palette_counts.sort(key=lambda item: item[0], reverse=True)

    dominant_rgb = palette_counts[0][1] if palette_counts else (25, 25, 77)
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

    r_a, g_a, b_a = accent_rgb
    max_a = max(r_a, g_a, b_a)
    if max_a < 110:
        scale = 155.0 / float(max(1, max_a))
        accent_rgb = (_clamp_channel(r_a * scale), _clamp_channel(g_a * scale), _clamp_channel(b_a * scale))

    return dominant_rgb, accent_rgb


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=255)
    return mask


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        _clamp_channel(c1[0] * (1.0 - t) + c2[0] * t),
        _clamp_channel(c1[1] * (1.0 - t) + c2[1] * t),
        _clamp_channel(c1[2] * (1.0 - t) + c2[2] * t),
    )


def build_triptych_backdrop(
    width: int,
    height: int,
    dominant_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
) -> Image.Image:
    """Sfondo con gradiente verticale #19194D -> #161239 -> #0B0816, glow centrale e vignettatura."""
    stop_top = (25, 25, 77)     # #19194D
    stop_mid = (22, 18, 57)     # #161239
    stop_bot = (11, 8, 22)      # #0B0816

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    draw = ImageDraw.Draw(canvas)
    denom = float(max(1, height - 1))
    for y in range(height):
        pos = y / denom
        if pos <= 0.5:
            rgb = _lerp_rgb(stop_top, stop_mid, pos / 0.5)
        else:
            rgb = _lerp_rgb(stop_mid, stop_bot, (pos - 0.5) / 0.5)
        draw.line([(0, y), (width, y)], fill=(rgb[0], rgb[1], rgb[2], 255))

    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    cx = width // 2
    cy = height // 2 - 12
    glow_rgb = (
        _clamp_channel(accent_rgb[0] * 0.55 + 36),
        _clamp_channel(accent_rgb[1] * 0.50 + 38),
        _clamp_channel(max(accent_rgb[2], dominant_rgb[2]) * 0.72 + 78),
    )
    for rad, alpha in ((480, 28), (340, 48), (220, 68), (120, 82)):
        gdraw.ellipse(
            (cx - rad, cy - int(rad * 0.62), cx + rad, cy + int(rad * 0.62)),
            fill=(glow_rgb[0], glow_rgb[1], glow_rgb[2], alpha),
        )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=64))
    canvas = Image.alpha_composite(canvas, glow)

    vignette = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    vdraw = ImageDraw.Draw(vignette)
    vdraw.rectangle([(0, 0), (width, 36)], fill=(0, 0, 0, 90))
    vdraw.rectangle([(0, height - 42), (width, height)], fill=(0, 0, 0, 115))
    vignette = vignette.filter(ImageFilter.GaussianBlur(radius=26))
    return Image.alpha_composite(canvas, vignette)


def _make_card(
    src_img: Image.Image,
    size: tuple[int, int],
    radius: int,
    blur_radius: float = 0.0,
    veil_rgba: tuple[int, int, int, int] = (0, 0, 0, 0),
    shadow_alpha: int = 140,
) -> tuple[Image.Image, Image.Image]:
    w, h = size
    card = ImageOps.fit(src_img.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS).convert("RGBA")
    if blur_radius > 0:
        card = card.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    if veil_rgba[3] > 0:
        veil = Image.new("RGBA", (w, h), veil_rgba)
        card = Image.alpha_composite(card, veil)

    mask = _rounded_mask((w, h), radius=radius)
    card.putalpha(mask)

    shadow = Image.new("RGBA", (w + 48, h + 48), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle([(24, 28), (24 + w, 28 + h)], radius=radius, fill=(0, 0, 0, shadow_alpha))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=18))
    return card, shadow


def build_banner_image(ep: dict, photo_url: str, title: str) -> bytes | None:
    if not photo_url:
        return None
    try:
        resp = requests.get(photo_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        src_img = Image.open(BytesIO(resp.content)).convert("RGB")

        width, height = 1200, 600
        dominant_rgb, accent_rgb = extract_palette(src_img)
        canvas = build_triptych_backdrop(width, height, dominant_rgb, accent_rgb)

        side_w, side_h = 260, 376
        side_y = (height - side_h) // 2
        left_x = 96
        right_x = width - 96 - side_w
        side_veil = (22, 18, 57, 122)

        left_card, left_shadow = _make_card(
            src_img, (side_w, side_h), radius=18, blur_radius=3.2, veil_rgba=side_veil, shadow_alpha=85
        )
        right_card, right_shadow = _make_card(
            src_img, (side_w, side_h), radius=18, blur_radius=3.2, veil_rgba=side_veil, shadow_alpha=85
        )

        canvas.alpha_composite(left_shadow, dest=(left_x - 24, side_y - 24))
        canvas.alpha_composite(left_card, dest=(left_x, side_y))

        canvas.alpha_composite(right_shadow, dest=(right_x - 24, side_y - 24))
        canvas.alpha_composite(right_card, dest=(right_x, side_y))

        center_w, center_h = 376, 540
        center_x = (width - center_w) // 2
        center_y = (height - center_h) // 2

        center_card, center_shadow = _make_card(
            src_img, (center_w, center_h), radius=22, blur_radius=0.0, veil_rgba=(0, 0, 0, 0), shadow_alpha=165
        )
        canvas.alpha_composite(center_shadow, dest=(center_x - 24, center_y - 24))
        canvas.alpha_composite(center_card, dest=(center_x, center_y))

        out = BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=92, optimize=True)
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
        return None
    try:
        return resp.json().get("result", {}).get("message_id")
    except Exception:
        return None


def send_telegram_item(ep: dict) -> tuple[bool, int | None, bool]:
    raw_title = str(ep.get("title") or "Nuovo episodio").strip()
    caption = format_caption(ep)
    reply_markup = build_reply_markup(ep)
    photo_url = build_image_url(ep)
    api_base = f"https://api.telegram.org/bot{BOT_TOKEN}"

    banner_bytes = build_banner_image(ep, photo_url, raw_title)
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
            return True, mid, True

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
            return True, mid, False

    mid = send_text_message(api_base, caption, reply_markup)
    return mid is not None, mid, False


def edit_telegram_banner(message_id: int, ep: dict, photo_url: str, title: str) -> bool:
    banner_bytes = build_banner_image(ep, photo_url, title)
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
) -> None:
    if not sent_messages:
        return

    ep_by_id: dict[str, dict] = {}
    for ep in episodes:
        for key in get_episode_keys(ep):
            ep_by_id.setdefault(key, ep)

    updated_count = 0
    for ep_id, info in sent_messages.items():
        prev_photo_url = str(info.get("photo_url") or "").strip()
        ep = ep_by_id.get(ep_id) or ep_by_id.get(str(info.get("hash") or "").strip().lower())
        new_photo_url = build_image_url(ep) if ep else prev_photo_url

        if not (ep and new_photo_url and new_photo_url != prev_photo_url):
            continue
        if not info.get("has_banner"):
            continue

        effective_ep = ep or {
            "id": ep_id,
            "title": info.get("title") or "",
            "episode": info.get("episode") or "",
            "hash": info.get("hash") or "",
            "image": prev_photo_url,
        }
        raw_title = str(effective_ep.get("title") or "").strip()
        message_id = int(info["message_id"])

        if edit_telegram_banner(message_id, effective_ep, new_photo_url, raw_title):
            info["photo_url"] = new_photo_url
            if ep:
                info["title"] = str(ep.get("title") or info.get("title") or "").strip()
                info["episode"] = str(ep.get("episode") or info.get("episode") or "").strip()
                info["hash"] = str(ep.get("hash") or info.get("hash") or "").strip()
            sent_messages_dirty[0] = True
            updated_count += 1
            time.sleep(1.2)

    if updated_count > 0:
        save_sent_messages(sent_messages)
        print(f"Aggiornati {updated_count} messaggi già inviati.")


def main() -> None:
    sent_messages = load_sent_messages()
    sent_messages_dirty = [False]
    sent_known_keys = collect_sent_message_keys(sent_messages)

    res = requests.get(FEED_URL, headers=HEADERS, timeout=30)
    res.raise_for_status()
    payload = res.json()

    if isinstance(payload, list):
        episodes = payload
    elif isinstance(payload, dict):
        episodes = payload.get("episodes") or payload.get("items") or []
    else:
        episodes = []

    ordered_episodes = order_episodes_chronologically(episodes)
    seen = load_seen()
    run_seen_keys: set[str] = set()

    unseen_episodes: list[dict] = []
    for ep in ordered_episodes:
        ep_keys = get_episode_keys(ep)
        expanded_keys = expand_range_episode_keys(ep)
        if not ep_keys:
            continue
        if any(k in seen or k in run_seen_keys or k in sent_known_keys for k in ep_keys):
            continue

        start_num, end_num = _episode_bounds(ep)
        raw_title = re.sub(r"\s+", " ", str(ep.get("title") or "").strip().lower())
        if (
            raw_title
            and start_num is not None
            and end_num is not None
            and (end_num - start_num) <= 500
            and all(f"ep::{raw_title}::{n}" in seen for n in range(start_num, end_num + 1))
        ):
            for k in expanded_keys:
                seen.add(k)
            continue

        for k in expanded_keys:
            run_seen_keys.add(k)
        unseen_episodes.append(ep)

    batches = coalesce_episodes_for_run(unseen_episodes)
    new_sent = 0

    try:
        for merged_ep, members in batches:
            ep_id = get_primary_ep_id(merged_ep)
            if not ep_id:
                continue

            ep_keys = get_episode_keys(merged_ep)
            if any(k in seen or k in sent_known_keys for k in ep_keys):
                continue

            ok, mid, has_banner = send_telegram_item(merged_ep)
            if ok:
                for member in members:
                    for k in expand_range_episode_keys(member):
                        seen.add(k)
                        sent_known_keys.add(k)
                for k in expand_range_episode_keys(merged_ep):
                    seen.add(k)
                    sent_known_keys.add(k)
                new_sent += 1
                save_seen(seen)

                if mid is not None:
                    sent_messages[ep_id] = {
                        "message_id": mid,
                        "photo_url": build_image_url(merged_ep),
                        "title": str(merged_ep.get("title") or "").strip(),
                        "episode": str(merged_ep.get("episode") or "").strip(),
                        "hash": str(merged_ep.get("hash") or "").strip(),
                        "has_banner": has_banner,
                    }
                    sent_messages_dirty[0] = True
                    save_sent_messages(sent_messages)
                time.sleep(1.5)

        refresh_existing_messages(
            [ep for ep in episodes if isinstance(ep, dict)],
            sent_messages,
            sent_messages_dirty,
        )
    finally:
        if sent_messages_dirty[0]:
            save_sent_messages(sent_messages)
        if new_sent > 0:
            save_seen(seen)

    if new_sent > 0:
        print(f"Pubblicati {new_sent} nuovi invii.")
    else:
        print("Nessun nuovo episodio da pubblicare.")


if __name__ == "__main__":
    main()
