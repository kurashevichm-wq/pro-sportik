# -*- coding: utf-8 -*-
"""Morning newspaper module (section 7): top-5 overnight football & hockey stories + cover image."""
import io
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

import espn
from config import DOCS_DIR, HTTP_UA, LEAGUES, LOGO_CANDIDATES, MSK, OUT_DIR, ROOT
from gemini_client import call_json
from telegram_client import esc

log = logging.getLogger("newspaper")
ALLOWED_BADGES = {"ХОККЕЙ", "ФУТБОЛ", "СКАНДАЛ", "ИНСАЙД"}
TEMPLATE_CANDIDATES = [ROOT / "shablon_gazety.jpg.jpeg", ROOT / "shablon_gazety.jpg"]


def _load_font(size: int, bold: bool = True):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _download_photo(url: str):
    if not url:
        return None
    try:
        resp = requests.get(url, headers={"User-Agent": HTTP_UA}, timeout=12)
        if resp.status_code == 200 and len(resp.content) > 4500:
            im = Image.open(io.BytesIO(resp.content)).convert("RGB")
            # Reject flat vector team-logo split banners (dominated by 2-3 solid background colors)
            thumb = im.resize((120, 90))
            counts = sorted((c for c, _ in (thumb.getcolors(120 * 90) or [])), reverse=True)
            if counts and sum(counts[:6]) / (120 * 90) > 0.30:
                return None
            return im
    except (requests.RequestException, OSError):
        return None
    return None


def _fallback_card(w: int, h: int) -> Image.Image:
    im = Image.new("RGB", (w, h), (22, 25, 34))
    dr = ImageDraw.Draw(im)
    for step in range(0, w + h, 26):
        dr.line([(step, 0), (0, step)], fill=(35, 40, 54), width=4)
    dr.rectangle([0, h - 10, w, h], fill=(225, 22, 52))
    return im


def _fit_photo(img: Image.Image, w: int, h: int) -> Image.Image:
    iw, ih = img.size
    scale = max(w / iw, h / ih)
    nw, nh = int(iw * scale), int(ih * scale)
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - w) // 2
    top = max(0, int((nh - h) * 0.18))
    cropped = resized.crop((left, top, left + w, top + h))
    # Unified light editorial filter across all 3 photos
    cropped = ImageEnhance.Contrast(cropped).enhance(1.09)
    cropped = ImageEnhance.Color(cropped).enhance(0.94)
    cropped = ImageEnhance.Brightness(cropped).enhance(0.97)
    return cropped


def _paste_chamfered(canvas: Image.Image, photo: Image.Image, x0: int, y0: int, w: int, h: int, chamfer: int) -> None:
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    poly = [(0, 0), (w - 1, 0), (w - 1, h - 1 - chamfer), (w - 1 - chamfer, h - 1), (0, h - 1)]
    md.polygon(poly, fill=255)
    canvas.paste(photo, (x0, y0), mask)
    dr = ImageDraw.Draw(canvas)
    border_pts = [
        (x0, y0),
        (x0 + w, y0),
        (x0 + w, y0 + h - chamfer),
        (x0 + w - chamfer, y0 + h),
        (x0, y0 + h),
        (x0, y0),
    ]
    dr.line(border_pts, fill=(134, 139, 146), width=4)


def _draw_flush_trapezoid_badge(draw: ImageDraw.ImageDraw, x0: int, y0: int, height: int, min_w: int, text: str, font) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    top_w = max(min_w, tw + 110)
    slant = int(height * 0.56)
    poly = [(x0, y0), (x0 + top_w, y0), (x0 + top_w - slant, y0 + height), (x0, y0 + height)]
    draw.polygon(poly, fill=(214, 18, 36))
    tx = x0 + (top_w - slant // 2 - tw) // 2
    ty = y0 + (height - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=(255, 255, 255), font=font)


def render_cover(stories: list, out_path: Path) -> None:
    """
    Uses approved shablon_gazety.jpg template directly (1752x2336 -> 1200x1600):
    - Exact carbon/neon HUD frame, circular PS logo, PRO-SPORTIK & ФУТБОЛ • ХОККЕЙ header
    - NO words 'УТРЕННИЙ ВЫПУСК' or 'ТОП-5 ЗА НОЧЬ'
    - 3 real news photos with automatic fallback + dynamic red trapezoid badges
    """
    pool = [_download_photo(st.get("image", "")) for st in stories]

    def take_photo(slot_idx: int, w: int, h: int) -> Image.Image:
        if slot_idx < len(pool) and pool[slot_idx] is not None:
            im, pool[slot_idx] = pool[slot_idx], None
            return _fit_photo(im, w, h)
        for j, candidate in enumerate(pool):
            if candidate is not None:
                pool[j] = None
                return _fit_photo(candidate, w, h)
        return _fallback_card(w, h)

    tpl_path = next((p for p in TEMPLATE_CANDIDATES if p.exists()), None)
    if tpl_path is not None:
        canvas = Image.open(tpl_path).convert("RGB")
        if canvas.size != (1752, 2336):
            canvas = canvas.resize((1752, 2336), Image.Resampling.LANCZOS)
        dr = ImageDraw.Draw(canvas)
        f_hero_badge = _load_font(44, bold=True)
        f_sub_badge = _load_font(42, bold=True)

        # Slot 1: Hero photo (x=76..1675, y=601..1512, bottom-right chamfer=36)
        hero_photo = take_photo(0, 1600, 912)
        _paste_chamfered(canvas, hero_photo, 76, 601, 1600, 912, chamfer=36)
        _draw_flush_trapezoid_badge(dr, 74, 599, 92, 530, "ГЛАВНАЯ ТЕМА", f_hero_badge)

        # Slots 2 & 3: Bottom-left (x=76..841) and Bottom-right (x=911..1675), y=1579..2118
        slots_x = [(1, 76, 766, 26), (2, 911, 765, 0)]
        used_bottom_badges = set()
        for idx, x0, cw, chf in slots_x:
            st = stories[idx] if idx < len(stories) else {"sport": "Футбол"}
            sport_badge = "ХОККЕЙ" if st.get("sport") == "Хоккей" else "ФУТБОЛ"
            badge = (st.get("badge") or "").upper().strip()
            if badge not in ALLOWED_BADGES or badge in used_bottom_badges:
                badge = sport_badge if sport_badge not in used_bottom_badges else ("ХОККЕЙ" if sport_badge == "ФУТБОЛ" else "ФУТБОЛ")
            used_bottom_badges.add(badge)
            sub_photo = take_photo(idx, cw, 540)
            _paste_chamfered(canvas, sub_photo, x0, 1579, cw, 540, chamfer=chf)
            _draw_flush_trapezoid_badge(dr, x0 - 2, 1577, 86, 330, badge, f_sub_badge)

        final_im = canvas.resize((1200, 1600), Image.Resampling.LANCZOS)
    else:
        # Clean vector fallback if template file is ever absent
        W, H = 1080, 1350
        final_im = Image.new("RGB", (W, H), (12, 14, 19))
        dr = ImageDraw.Draw(final_im)
        dr.rectangle([40, 40, W - 40, 170], fill=(20, 23, 31), outline=(225, 22, 52), width=3)
        f_t = _load_font(52, bold=True)
        f_s = _load_font(24, bold=True)
        dr.text((70, 56), "PRO-SPORTIK", fill=(255, 255, 255), font=f_t)
        dr.text((72, 122), "ФУТБОЛ • ХОККЕЙ", fill=(225, 22, 52), font=f_s)
        final_im.paste(take_photo(0, W - 80, 580), (40, 200))
        cw = (W - 104) // 2
        final_im.paste(take_photo(1, cw, 470), (40, 810))
        final_im.paste(take_photo(2, cw, 470), (40 + cw + 24, 810))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    final_im.save(out_path, "JPEG", quality=93)


def generate() -> tuple:
    """Collects overnight football & hockey stories & results, builds cover + Telegram HTML caption."""
    football_raw, hockey_raw = [], []
    seen = set()

    for sport, league, espn_path, _, _ in LEAGUES:
        lim = 10 if sport == "Хоккей" else 4
        bucket = hockey_raw if sport == "Хоккей" else football_raw
        for art in espn.fetch_news(espn_path, limit=lim):
            hl = art["headline"]
            if hl in seen or ";" in hl or "espn fc" in hl.lower():
                continue
            seen.add(hl)
            bucket.append({"sport": sport, "league": league, **art})

    raw = []
    for item in (football_raw[:22] + hockey_raw[:10]):
        raw.append({"idx": len(raw), **item})

    prompt = f"""Ты главный редактор утренней спортивной газеты Telegram-канала PRO-SPORTIK.
Строго соблюдай правила:
1. Тематика СТРОГО только футбол и хоккей. В подборке из 5 новостей обязательно должны быть и футбол, и хоккей!
2. Отбери ровно 5 самых громких и цепляющих событий из списка ниже: сенсации, поражения топ-клубов, скандалы, инсайды, громкие травмы/трансферы/отставки, яркий околоспорт.
3. В топ-3 (позиции 1, 2, 3, которые пойдут на обложку с фото) выбирай новости с непустым полем image, причем среди позиций 1-3 должен быть хотя бы 1 хоккей и хотя бы 1 футбол.
4. СТРОЖАЙШИЙ ЗАПРЕТ НА ВЫДУМКИ: используй ТОЛЬКО факты, имена и детали, прямо указанные в полях headline и description выбранного элемента! Ничего не додумывай от себя.
5. КОМПАКТНОСТЬ ДЛЯ ОДНОГО ПОСТА С ФОТО (лимит подписи Telegram — до 850 символов суммарно на все 5 пунктов): каждый headline_ru делай хлестким (до 55 символов), а summary_ru — ровно 1 сжатое предложение (до 105 символов), чтобы все 5 новостей легко помещались прямо под картинкой в одном посте!

Верни JSON:
{{
  "stories": [
    {{
      "idx": 0,
      "sport": "Футбол или Хоккей",
      "badge": "ХОККЕЙ | ФУТБОЛ | СКАНДАЛ | ИНСАЙД",
      "headline_ru": "Хлесткий газетный заголовок на русском",
      "summary_ru": "Суть события строго по фактам источника в 1-2 короткие строки"
    }}
  ]
}}
Свежие новости с фото:
{json.dumps(raw[:34], ensure_ascii=False)}"""
    res, model = call_json(prompt, tier="fast", temperature=0.2)
    log.info("Newspaper editor model: %s", model)

    by_idx = {item["idx"]: item for item in raw}
    stories = []
    for st in res.get("stories", [])[:5]:
        src = by_idx.get(st.get("idx"), {})
        st["image"] = src.get("image", "")
        stories.append(st)

    cover_path = DOCS_DIR / "latest_cover.jpg"
    render_cover(stories, cover_path)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "test_newspaper.jpg").write_bytes(cover_path.read_bytes())

    nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    lines = ["🗞 <b>PRO-SPORTIK • УТРЕННЯЯ СВОДКА</b>"]
    for i, st in enumerate(stories[:5]):
        icon = "🏒" if st.get("sport") == "Хоккей" else "⚽"
        lines.append(
            f"{nums[i]} {icon} <b>{esc(st.get('headline_ru', ''))}</b>\n"
            f"{esc(st.get('summary_ru', ''))}"
        )
    caption = "\n\n".join(lines)
    (OUT_DIR / "newspaper_caption.html").write_text(caption, encoding="utf-8")
    return cover_path, caption, stories
