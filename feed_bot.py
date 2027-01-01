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


def find_font(size: int, bold: bool = True) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _clamp_channel(val: float) -> int:
    return max(0, min(255, int(round(val))))


def extract_accent_color(src_img: Image.Image) -> tuple[int, int, int]:
    small = src_img.convert("RGB").resize((120, 120), Image.Resampling.BILINEAR)
    quant = small.quantize(colors=8, method=Image.Quantize.MEDIANCUT).convert("RGB")
    palette_counts = quant.getcolors(maxcolors=128) or []
    palette_counts.sort(key=lambda item: item[0], reverse=True)

    accent_rgb = palette_counts[0][1] if palette_counts else (55, 65, 95)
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

    max_a = max(accent_rgb)
    if max_a < 110:
        scale = 155.0 / float(max(1, max_a))
        accent_rgb = tuple(_clamp_channel(c * scale) for c in accent_rgb)  # type: ignore[assignment]
    return accent_rgb


def _fit_full_bleed(src_img: Image.Image, width: int, height: int, vertical_focus: float = 0.24) -> Image.Image:
    """Adatta la cover all'intera immagine (1200x600) cercando di preservare volti/soggetti in alto."""
    rgb = src_img.convert("RGB")
    sw, sh = rgb.size
    target_ratio = width / float(height)
    src_ratio = sw / float(max(1, sh))

    if src_ratio > target_ratio:
        crop_h = sh
        crop_w = min(sw, int(sh * target_ratio))
        cx = (sw - crop_w) // 2
        cy = 0
    else:
        crop_w = sw
        crop_h = min(sh, int(sw / target_ratio))
        cx = 0
        cy = max(0, int((sh - crop_h) * vertical_focus))

    cropped = rgb.crop((cx, cy, cx + crop_w, cy + crop_h))
    return cropped.resize((width, height), Image.Resampling.LANCZOS).filter(
        ImageFilter.UnsharpMask(radius=1.0, percent=35, threshold=4)
    )


def _draw_badges(canvas: Image.Image, ep: dict, accent_rgb: tuple[int, int, int]) -> Image.Image:
    badges: list[str] = []
    if _is_movie_release(ep):
        badges.append("MOVIE")
    else:
        atype = _extract_anime_type(ep)
        if atype in ("ova", "special"):
            badges.append(atype.upper())

    if not badges:
        return canvas

    font = find_font(20, bold=True)
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    x_right = canvas.width - 28
    y = 28
    for label in badges:
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 16, 8
        bw = tw + pad_x * 2
        bh = th + pad_y * 2
        x0 = x_right - bw
        y0 = y

        draw.rounded_rectangle([(x0, y0), (x0 + bw, y0 + bh)], radius=12, fill=(14, 16, 24, 215))
        draw.rounded_rectangle(
            [(x0, y0), (x0 + bw, y0 + bh)],
            radius=12,
            outline=(accent_rgb[0], accent_rgb[1], accent_rgb[2], 235),
            width=2,
        )
        draw.text((x0 + pad_x, y0 + pad_y - 2), label, font=font, fill=(255, 255, 255, 255))
        y += bh + 10

    return Image.alpha_composite(canvas, layer)


def build_banner_image(ep: dict, photo_url: str, title: str) -> bytes | None:
    if not photo_url:
        return None
    try:
        resp = requests.get(photo_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        src_img = Image.open(BytesIO(resp.content)).convert("RGB")

        width, height = 1200, 600
        accent_rgb = extract_accent_color(src_img)

        # Base full-bleed
        base = _fit_full_bleed(src_img, width, height, vertical_focus=0.22).convert("RGBA")

        # Fusione speculare morbida sui lati per riempire senza tagli duri
        mirrored = ImageOps.mirror(base).filter(ImageFilter.GaussianBlur(radius=18))
        edge_mask = Image.new("L", (width, height), 0)
        emask_draw = ImageDraw.Draw(edge_mask)
        fade = int(width * 0.24)
        for x in range(fade):
            alpha = int(175 * (1.0 - (x / float(max(1, fade)))))
            emask_draw.line([(x, 0), (x, height)], fill=alpha)
            emask_draw.line([(width - 1 - x, 0), (width - 1 - x, height)], fill=alpha)
        mirrored.putalpha(edge_mask)
        canvas = Image.alpha_composite(base, mirrored)

        # Vignettatura leggera sopra/sotto e bordo sottile per profondità
        vign = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        vdraw = ImageDraw.Draw(vign)
        vdraw.rectangle([(0, 0), (width, 46)], fill=(0, 0, 0, 68))
        vdraw.rectangle([(0, height - 46), (width, height)], fill=(0, 0, 0, 88))
        vign = vign.filter(ImageFilter.GaussianBlur(radius=24))
        canvas = Image.alpha_composite(canvas, vign)

        canvas = _draw_badges(canvas, ep, accent_rgb)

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
