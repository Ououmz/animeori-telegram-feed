import hashlib
import html
from io import BytesIO
import json
import os
import re
import time
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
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


def load_seen() -> set[str]:
    if not os.path.exists(STATE_FILE):
        return set()
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return set(str(x).strip() for x in data if str(x).strip()) if isinstance(data, list) else set()


def save_seen(seen: set[str]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=2, ensure_ascii=False)


def normalize_hash(raw_hash: str) -> str:
    h = raw_hash.strip()
    if not h:
        return ""
    if not h.startswith("#"):
        h = "#" + (h if h.startswith("/") else "/" + h)
    elif len(h) > 1 and not h[1:].startswith("/"):
        h = "#/" + h[1:]
    return h


def get_episode_keys(ep: dict) -> list[str]:
    keys: list[str] = []
    raw_id = str(ep.get("id") or "").strip()
    raw_hash = normalize_hash(str(ep.get("hash") or "")).lower()
    title = re.sub(r"\s+", " ", str(ep.get("title") or "").strip().lower())
    episode = re.sub(r"\s+", " ", str(ep.get("episode") or "").strip().lower())

    if raw_id:
        keys.append(raw_id)
    if raw_hash:
        keys.append(raw_hash)
    if title or episode:
        keys.append(f"ep::{title}::{episode}")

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
    with open(SENT_MESSAGES_FILE, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2, ensure_ascii=False)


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


def expand_range_episode_keys(ep: dict) -> list[str]:
    keys = get_episode_keys(ep)
    raw_title = re.sub(r"\s+", " ", str(ep.get("title") or "").strip().lower())
    start_num, end_num = _episode_bounds(ep)

    if raw_title and start_num is not None and end_num is not None and end_num >= start_num:
        if (end_num - start_num) <= 500:
            for n in range(start_num, end_num + 1):
                single_key = f"ep::{raw_title}::{n}"
                if single_key not in keys:
                    keys.append(single_key)
    return keys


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
    use_light_theme = luma_dom > 205.0
    return dominant_rgb, accent_rgb, use_light_theme


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=255)
    return mask


def build_geometric_backdrop(
    width: int,
    height: int,
    dominant_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    light_theme: bool,
    seed: int,
) -> Image.Image:
    """Sfondo geometrico stratificato con gradiente, glow, fasce diagonali e texture leggera."""
    if light_theme:
        base_top = (
            _clamp_channel(236 + (dominant_rgb[0] - 200) * 0.10),
            _clamp_channel(238 + (dominant_rgb[1] - 200) * 0.10),
            _clamp_channel(244 + (dominant_rgb[2] - 200) * 0.10),
        )
        base_bot = (
            _clamp_channel(212 + (accent_rgb[0] - 128) * 0.16),
            _clamp_channel(216 + (accent_rgb[1] - 128) * 0.16),
            _clamp_channel(226 + (accent_rgb[2] - 128) * 0.16),
        )
    else:
        base_top = (
            _clamp_channel(dominant_rgb[0] * 0.25 + 14),
            _clamp_channel(dominant_rgb[1] * 0.25 + 15),
            _clamp_channel(dominant_rgb[2] * 0.29 + 22),
        )
        base_bot = (
            _clamp_channel(dominant_rgb[0] * 0.12 + 7),
            _clamp_channel(dominant_rgb[1] * 0.12 + 8),
            _clamp_channel(dominant_rgb[2] * 0.16 + 12),
        )

    backdrop = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    draw = ImageDraw.Draw(backdrop)
    for y in range(height):
        t = y / float(max(1, height - 1))
        r = _clamp_channel(base_top[0] * (1.0 - t) + base_bot[0] * t)
        g = _clamp_channel(base_top[1] * (1.0 - t) + base_bot[1] * t)
        b = _clamp_channel(base_top[2] * (1.0 - t) + base_bot[2] * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b, 255))

    # Glow radiale centrato dietro al trittico
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    center_x = (width // 2) + ((seed % 70) - 35)
    center_y = (height // 2) + (((seed >> 3) % 50) - 25)
    base_alpha = 56 if light_theme else 84

    for rad, mult in ((440, 0.26), (310, 0.52), (200, 0.85), (120, 1.0)):
        a = _clamp_channel(base_alpha * mult)
        gdraw.ellipse(
            (center_x - rad, center_y - int(rad * 0.72), center_x + rad, center_y + int(rad * 0.72)),
            fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], a),
        )

    sec_x = center_x + 190
    sec_y = center_y + (85 if (seed % 2 == 0) else -85)
    sec_alpha = 34 if light_theme else 52
    for rad, mult in ((280, 0.35), (170, 0.75), (95, 1.0)):
        a = _clamp_channel(sec_alpha * mult)
        gdraw.ellipse(
            (sec_x - rad, sec_y - int(rad * 0.75), sec_x + rad, sec_y + int(rad * 0.75)),
            fill=(dominant_rgb[0], dominant_rgb[1], dominant_rgb[2], a),
        )

    glow = glow.filter(ImageFilter.GaussianBlur(radius=60))
    backdrop = Image.alpha_composite(backdrop, glow)

    # Fasce diagonali sfumate + linea sottile
    accent_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(accent_layer)
    offset_y = ((seed >> 8) % 90) - 45
    stripe_alpha = 34 if light_theme else 48
    adraw.polygon(
        [
            (220, height),
            (470, height),
            (width + 120, 160 + offset_y),
            (width + 120, 240 + offset_y),
        ],
        fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], stripe_alpha),
    )
    adraw.polygon(
        [
            (-80, 180 - offset_y),
            (-80, 225 - offset_y),
            (720, height + 60),
            (590, height + 60),
        ],
        fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], max(14, stripe_alpha // 2)),
    )
    adraw.line(
        [(54, height - 30), (width - 54, 30)],
        fill=(accent_rgb[0], accent_rgb[1], accent_rgb[2], 78 if light_theme else 108),
        width=2,
    )
    accent_layer = accent_layer.filter(ImageFilter.GaussianBlur(radius=3.0))
    backdrop = Image.alpha_composite(backdrop, accent_layer)

    # Texture puntinata discreta
    dots = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ddraw = ImageDraw.Draw(dots)
    dot_alpha = 14 if light_theme else 18
    dot_color = (25, 28, 38, dot_alpha) if light_theme else (255, 255, 255, dot_alpha)
    for y in range(28, height - 20, 36):
        for x in range(28, width - 20, 36):
            ddraw.ellipse((x - 1, y - 1, x + 1, y + 1), fill=dot_color)
    return Image.alpha_composite(backdrop, dots)


def _make_card_pro(
    src_img: Image.Image,
    size: tuple[int, int],
    radius: int,
    accent_rgb: tuple[int, int, int],
    dominant_rgb: tuple[int, int, int],
    light_theme: bool,
    is_center: bool = False,
) -> tuple[Image.Image, Image.Image, int]:
    w, h = size
    card = ImageOps.fit(src_img.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS)

    if not is_center:
        card = ImageEnhance.Color(card).enhance(0.72)
        card = card.filter(ImageFilter.GaussianBlur(radius=2.6))
        card_rgba = card.convert("RGBA")
        veil_color = (
            _clamp_channel(dominant_rgb[0] * 0.22),
            _clamp_channel(dominant_rgb[1] * 0.22),
            _clamp_channel(dominant_rgb[2] * 0.25),
            110 if not light_theme else 85,
        )
        card_rgba = Image.alpha_composite(card_rgba, Image.new("RGBA", (w, h), veil_color))
    else:
        card = ImageEnhance.Contrast(card).enhance(1.05)
        card_rgba = card.convert("RGBA")

    # Rim-light sottile lungo i bordi arrotondati
    border = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(border)
    rim_rgb = (
        _clamp_channel(accent_rgb[0] * 0.45 + 140),
        _clamp_channel(accent_rgb[1] * 0.45 + 140),
        _clamp_channel(accent_rgb[2] * 0.45 + 140),
    )
    bdraw.rounded_rectangle(
        [(0, 0), (w - 1, h - 1)],
        radius=radius,
        outline=(rim_rgb[0], rim_rgb[1], rim_rgb[2], 165 if is_center else 72),
        width=2 if is_center else 1,
    )

    mask = _rounded_mask((w, h), radius=radius)
    card_rgba = Image.alpha_composite(card_rgba, border)
    card_rgba.putalpha(mask)

    # Ombra morbida sfalsata
    pad = 52
    shadow = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle(
        [(pad, pad + 10), (pad + w, pad + h + 10)],
        radius=radius,
        fill=(0, 0, 0, 160 if is_center else 98),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=22 if is_center else 14))
    return card_rgba, shadow, pad


def build_banner_image(ep: dict, photo_url: str, title: str) -> bytes | None:
    if not photo_url:
        return None
    try:
        resp = requests.get(photo_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        src_img = Image.open(BytesIO(resp.content)).convert("RGB")

        width, height = 1200, 600
        seed = _seed_from_title(clean_title_for_key(title) or title)
        dominant_rgb, accent_rgb, light_theme = extract_palette(src_img)

        canvas = build_geometric_backdrop(width, height, dominant_rgb, accent_rgb, light_theme, seed)

        # Card laterali leggermente arretrate e con rim-light
        side_w, side_h = 256, 376
        side_y = (height - side_h) // 2
        left_x = 86
        right_x = width - 86 - side_w

        left_card, left_shadow, pad_s = _make_card_pro(
            src_img, (side_w, side_h), radius=20, accent_rgb=accent_rgb,
            dominant_rgb=dominant_rgb, light_theme=light_theme, is_center=False,
        )
        right_card, right_shadow, _ = _make_card_pro(
            src_img, (side_w, side_h), radius=20, accent_rgb=accent_rgb,
            dominant_rgb=dominant_rgb, light_theme=light_theme, is_center=False,
        )

        canvas.alpha_composite(left_shadow, dest=(left_x - pad_s, side_y - pad_s))
        canvas.alpha_composite(left_card, dest=(left_x, side_y))

        canvas.alpha_composite(right_shadow, dest=(right_x - pad_s, side_y - pad_s))
        canvas.alpha_composite(right_card, dest=(right_x, side_y))

        # Card centrale dominante in primo piano
        center_w, center_h = 388, 544
        center_x = (width - center_w) // 2
        center_y = (height - center_h) // 2

        center_card, center_shadow, pad_c = _make_card_pro(
            src_img, (center_w, center_h), radius=24, accent_rgb=accent_rgb,
            dominant_rgb=dominant_rgb, light_theme=light_theme, is_center=True,
        )
        canvas.alpha_composite(center_shadow, dest=(center_x - pad_c, center_y - pad_c))
        canvas.alpha_composite(center_card, dest=(center_x, center_y))

        out = BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=93, optimize=True, subsampling=0)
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
        if any(k in seen or k in run_seen_keys for k in ep_keys):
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

    for merged_ep, members in batches:
        ep_id = get_primary_ep_id(merged_ep)
        if not ep_id:
            continue

        ok, mid, has_banner = send_telegram_item(merged_ep)
        if ok:
            for member in members:
                for k in expand_range_episode_keys(member):
                    seen.add(k)
            for k in expand_range_episode_keys(merged_ep):
                seen.add(k)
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

    if sent_messages_dirty[0]:
        save_sent_messages(sent_messages)
    if new_sent > 0:
        save_seen(seen)
        print(f"Pubblicati {new_sent} nuovi invii.")
    else:
        print("Nessun nuovo episodio da pubblicare.")


if __name__ == "__main__":
    main()
