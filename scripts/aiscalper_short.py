from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import requests
import soundfile as sf
from kokoro_onnx import Kokoro
from num2words import num2words
from PIL import Image, ImageDraw, ImageFont

IST = ZoneInfo("Asia/Kolkata")
WIDTH, HEIGHT, FPS = 1080, 1920, 30
VOICE = "am_michael"
VOICE_MODEL = "Kokoro ONNX v1.0 (82M)"
CHANNEL_ID = "6af01ffc62b70b94b0baef5e"
BUFFER_API_URL = "https://api.buffer.com"
BUFFER_MUTATION = """
mutation CreateAiscalperShort($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id status dueAt } }
    ... on MutationError { message }
  }
}
"""
PALETTE = {
    "bg": (7, 12, 21),
    "panel": (15, 25, 39),
    "panel2": (20, 33, 49),
    "line": (42, 60, 79),
    "text": (242, 246, 250),
    "muted": (156, 174, 193),
    "mint": (87, 231, 183),
    "orange": (255, 177, 105),
    "red": (255, 117, 117),
    "blue": (106, 175, 255),
}
PUBLISHER_NAMES = {
    "reuters.com": "Reuters",
    "apnews.com": "AP",
    "bloomberg.com": "Bloomberg",
    "cnbc.com": "CNBC",
    "wsj.com": "The Wall Street Journal",
    "ft.com": "Financial Times",
    "marketwatch.com": "MarketWatch",
    "finance.yahoo.com": "Yahoo Finance",
    "yahoo.com": "Yahoo Finance",
    "benzinga.com": "Benzinga",
    "morningstar.com": "Morningstar",
    "investing.com": "Investing.com",
}


class HoldError(RuntimeError):
    """The report or release did not meet the fail-closed publishing contract."""


def number(value: Any) -> float | None:
    try:
        result = float(value)
        if math.isfinite(result):
            return result
    except (TypeError, ValueError):
        pass
    return None


def load_brief(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HoldError(f"Cannot read the AISCALPER snapshot: {exc}") from exc
    if not isinstance(value, dict):
        raise HoldError("The AISCALPER snapshot is not a JSON object.")
    return value


def validate_brief(brief: dict[str, Any], now: datetime | None = None) -> None:
    if brief.get("schema_version") != 2 or brief.get("paper_only") is not True:
        raise HoldError("Unsupported or non-paper AISCALPER report.")
    if brief.get("publication_eligible") is not True:
        raise HoldError("AISCALPER report is not publication eligible; ledger or trade reconciliation is not clean.")
    if brief.get("reconciliation_required"):
        raise HoldError("Open paper trades need reconciliation.")
    account = brief.get("paper_account") or {}
    if number(account.get("cash_remaining_usd")) is None or number(account.get("equity_usd")) is None:
        raise HoldError("Verified paper cash and equity are required for the requested account snapshot.")
    generated = brief.get("generated_at")
    try:
        snapshot_time = datetime.fromisoformat(str(generated).replace("Z", "+00:00"))
        if snapshot_time.tzinfo is None:
            snapshot_time = snapshot_time.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HoldError("Snapshot timestamp is missing or invalid.") from exc
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = (now.astimezone(timezone.utc) - snapshot_time.astimezone(timezone.utc)).total_seconds()
    if age < -300 or age > 20 * 60 * 60:
        raise HoldError(f"Snapshot is stale or future-dated ({age:.0f} seconds old).")
    if not isinstance(brief.get("trades", []), list):
        raise HoldError("Trade journal has an invalid shape.")


def spell_money(value: float, signed: bool = False) -> str:
    amount = abs(float(value))
    whole = int(amount)
    cents = int(round((amount - whole) * 100))
    words = num2words(whole)
    if cents:
        words += " dollars and " + num2words(cents) + " cents"
    else:
        words += " dollars"
    if signed:
        return ("a gain of " if value >= 0 else "a loss of ") + words
    return words


def signed_money(value: float) -> str:
    return ("+" if value >= 0 else "-") + "$" + f"{abs(value):,.2f}"


def ticker_speech(symbol: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9]", " ", str(symbol).upper()).strip()
    return " ".join(clean.split())


def publisher_names(values: list[str]) -> list[str]:
    return [PUBLISHER_NAMES.get(str(value).lower(), str(value)) for value in values[:4]]


def best_trade(brief: dict[str, Any]) -> dict[str, Any] | None:
    trades = list(brief.get("trades") or [])
    if not trades:
        return None
    return sorted(
        trades,
        key=lambda row: (
            int(row.get("impact_score") or 0),
            str(row.get("entered_at") or ""),
            str(row.get("status") == "CLOSED"),
        ),
        reverse=True,
    )[0]


def build_story(brief: dict[str, Any]) -> list[dict[str, Any]]:
    validate_brief(brief)
    generated = datetime.fromisoformat(str(brief["generated_at"]).replace("Z", "+00:00"))
    local = generated.astimezone(IST)
    date_label = local.strftime("%d %B %Y")
    journal = brief.get("journal") or {}
    account = brief["paper_account"]
    cash = float(account["cash_remaining_usd"])
    equity = float(account["equity_usd"])
    realized = float(journal.get("realized_pnl_gross_usd_today") or 0)
    unrealized = float(journal.get("open_unrealized_pnl_usd_now") or 0)
    combined = float(journal.get("realized_plus_open_unrealized_pnl_usd") or 0)
    scenes: list[dict[str, Any]] = []
    trade = best_trade(brief)

    if trade:
        symbol = str(trade.get("symbol", "the ticker"))
        symbol_say = ticker_speech(symbol)
        direction = str(trade.get("direction", "")).lower()
        direction_label = "long" if direction == "long" else "short"
        status = str(trade.get("status", "OPEN")).upper()
        headline = " ".join(str(trade.get("headline") or "Verified market catalyst").split())
        if len(headline) > 155:
            headline = headline[:152].rsplit(" ", 1)[0] + "..."
        impact = int(trade.get("impact_score") or 0)
        publishers = publisher_names(list(trade.get("news_publishers") or []))
        publisher_text = ", ".join(publishers) if publishers else "independent market publishers"
        confirmation = trade.get("technical_confirmation") or {}
        spread = number(confirmation.get("spread_pct"))
        vwap = number(confirmation.get("vwap_usd"))
        last_close = number(confirmation.get("last_close_usd"))
        volume_ratio = number(confirmation.get("recent_volume_ratio"))
        avg_dollar_volume = number(confirmation.get("average_dollar_volume_usd"))
        entry = number(trade.get("entry_price_usd")) or 0
        qty = number(trade.get("quantity")) or 0

        scenes.append({
            "kind": "hook",
            "title": f"{symbol} {direction_label.upper()}",
            "body": "The actual AISCALPER paper-trade journal",
            "metric": "TRADE LOGIC",
            "speech": f"A I Scalper paper journal for {date_label}. Here is the actual decision behind the {symbol_say} {direction_label} trade.",
        })
        scenes.append({
            "kind": "catalyst",
            "title": "THE CATALYST",
            "body": headline,
            "metric": f"{impact} / 10",
            "footer": publisher_text,
            "score": impact,
            "publishers": publishers,
            "speech": f"The catalyst was this reported event: {headline}. It scored {num2words(impact)} out of ten, was corroborated by {publisher_text}, and had a linked primary source.",
        })
        if spread is not None and vwap is not None and last_close is not None and volume_ratio is not None:
            relationship = "above" if last_close > vwap else "below"
            liquidity = (
                f" Average daily dollar volume was {spell_money(avg_dollar_volume)}."
                if avg_dollar_volume is not None else ""
            )
            scenes.append({
                "kind": "logic",
                "title": "WHY IT QUALIFIED",
                "body": f"Spread {spread:.2f}%  |  Last $" + f"{last_close:,.2f}" + "  |  VWAP $" + f"{vwap:,.2f}" + f"  |  Volume {volume_ratio:.2f}x",
                "metric": f"{spread:.2f}%",
                "footer": "SPREAD • VWAP • VOLUME • LIQUIDITY",
                "spread": spread,
                "last_close": last_close,
                "vwap": vwap,
                "volume_ratio": volume_ratio,
                "average_dollar_volume": avg_dollar_volume,
                "speech": f"At confirmation, the spread was {num2words(spread)} percent. The last close was {relationship} session V W A P, and recent five-bar volume was {num2words(volume_ratio)} times the prior five-bar window.{liquidity}",
            })
        stop_verified = bool(trade.get("protective_trailing_stop_verified"))
        stop_label = "3% TRAILING STOP VERIFIED" if stop_verified else "NO VERIFIED STOP CLAIM"
        protection_speech = (
            "The broker-managed three percent trailing stop was verified for this trade."
            if stop_verified else
            "The record does not show a verified protective trailing stop for this trade, so this video makes no stop-protection claim."
        )
        scenes.append({
            "kind": "execution",
            "title": "THE PAPER FILL",
            "body": f"{direction_label.upper()}  •  {qty:g} shares  •  {stop_label}",
            "metric": "$" + f"{entry:,.2f}",
            "footer": "ENTRY PRICE • BROKER FILL",
            "entry_price": entry,
            "quantity": qty,
            "direction": direction_label,
            "stop_verified": stop_verified,
            "speech": f"The verified paper entry was {num2words(qty)} shares at {spell_money(entry)}. The order used the strategy's bounded limit-price rule. {protection_speech}",
        })
        if status == "CLOSED":
            exit_price = number(trade.get("exit_price_usd")) or 0
            pnl = number(trade.get("realized_pnl_gross_usd")) or 0
            pct = number(trade.get("realized_pnl_pct")) or 0
            outcome = "gain" if pnl >= 0 else "loss"
            scenes.append({
                "kind": "result",
                "title": "CLOSED TRADE",
                "body": "Exit $" + f"{exit_price:,.2f}  •  {pct:+.2f}%  •  GROSS / PRE-FEES",
                "metric": signed_money(pnl),
                "footer": "REALISED P/L",
                "pnl": pnl,
                "pnl_pct": pct,
                "entry_price": entry,
                "exit_price": exit_price,
                "trade_status": "CLOSED",
                "speech": f"The trade closed at {spell_money(exit_price)}. Its realised gross result was {spell_money(pnl, signed=True)}, or {num2words(abs(pct))} percent as a {outcome}, before fees.",
            })
        else:
            mark = number(trade.get("mark_price_usd")) or 0
            pnl = number(trade.get("unrealized_pnl_usd")) or 0
            pct = number(trade.get("unrealized_pnl_pct")) or 0
            outcome = "up" if pnl >= 0 else "down"
            scenes.append({
                "kind": "result",
                "title": "POSITION STILL OPEN",
                "body": "Mark $" + f"{mark:,.2f}  •  {pct * 100:+.2f}%  •  NOT REALISED",
                "metric": signed_money(pnl),
                "footer": "UNREALISED P/L",
                "pnl": pnl,
                "pnl_pct": pct,
                "entry_price": entry,
                "mark_price": mark,
                "trade_status": "OPEN",
                "speech": f"This position is still open. At the latest broker mark of {spell_money(mark)}, its unrealised result was {spell_money(pnl, signed=True)}. That is not a realised profit or loss.",
            })
    else:
        screened = int(brief.get("screened_headlines") or 0)
        passed = int(brief.get("passed_news_gate") or 0)
        scenes.append({
            "kind": "hook",
            "title": "NO FORCED TRADES",
            "body": "A verified no-fill day is part of the journal",
            "metric": "NO NEW FILL",
            "speech": f"A I Scalper paper journal for {date_label}. There was no verified new paper fill in this report, and the system does not force a trade just to make a video.",
        })
        scenes.append({
            "kind": "no_trade",
            "title": "THE NEWS FILTER",
            "body": f"{screened} headlines screened  •  {passed} passed the high-impact evidence gate",
            "metric": f"{passed} PASSED",
            "footer": "2 INDEPENDENT PUBLISHERS • PRIMARY SOURCE • IMPACT 8+",
            "screened": screened,
            "passed": passed,
            "speech": (
                f"The research screen reviewed {num2words(screened)} headlines. "
                f"{num2words(passed)} passed the high-impact evidence gate, which requires at least two independent publishers and a primary source."
            ),
        })
        scenes.append({
            "kind": "logic",
            "title": "NO SHORTCUTS",
            "body": "Fresh quote  •  Spread ≤ 0.20%  •  Liquidity ≥ $25m",
            "metric": "VWAP + TREND",
            "footer": "5-BAR VOLUME CONFIRMATION REQUIRED",
            "speech": "An entry also needs a fresh quote, a spread no wider than zero point two percent, at least twenty-five million dollars of average daily liquidity, expanding five-bar volume, and price confirmation against V W A P and trend.",
        })
        scenes.append({
            "kind": "no_trade",
            "title": "NO FILLED ENTRY",
            "body": "Four entries per day is a limit, not a target",
            "metric": "DISCIPLINE",
            "footer": "NO EXECUTION • NO INVENTED P/L",
            "speech": "No new entry was filled in this snapshot. The four-entry daily limit is a ceiling, not a quota. If the full conditions do not line up, the system stays out.",
        })

    scenes.append({
        "kind": "journal",
        "title": "TODAY'S JOURNAL P/L",
        "body": f"Realised {signed_money(realized)}  •  Open unrealised {signed_money(unrealized)}",
        "metric": signed_money(combined),
        "footer": "COMBINED JOURNAL VIEW • GROSS / PRE-FEES",
        "realized": realized,
        "unrealized": unrealized,
        "combined": combined,
        "speech": f"Across the AISCALPER journal, realised gross profit and loss today was {spell_money(realized, signed=True)}. Current open positions show {spell_money(unrealized, signed=True)} unrealised. Combined, that is {spell_money(combined, signed=True)}, before fees.",
    })
    equity_change = number(account.get("equity_change_since_prior_close_usd"))
    account_speech = (
        f"Paper cash remaining was {spell_money(cash)}. Total paper account equity was {spell_money(equity)}."
    )
    if equity_change is not None:
        account_speech += f" Account equity changed by {spell_money(equity_change, signed=True)} since the prior close."
    account_speech += f" This snapshot was taken at {local.strftime('%I:%M %p')} India time. Cash and equity are different measures. Account figures include all account activity, while the P and L above is the AISCALPER journal only."
    scenes.append({
        "kind": "account",
        "title": "PAPER ACCOUNT SNAPSHOT",
        "body": "Cash remaining is not the same as total account equity",
        "metric": "$" + f"{cash:,.2f}",
        "submetric": "$" + f"{equity:,.2f}",
        "footer": "CASH REMAINING                         PAPER EQUITY",
        "cash": cash,
        "equity": equity,
        "speech": account_speech,
    })
    scenes.append({
        "kind": "disclaimer",
        "title": "PAPER TRADING ONLY",
        "body": "Real journal data • Original graphics • Source-linked",
        "metric": "NOT A SIGNAL",
        "footer": "EDUCATIONAL JOURNAL • NOT INVESTMENT ADVICE",
        "speech": "This is a record of a simulated paper-trading system, not a recommendation to buy or sell. Paper fills and results do not guarantee live trading outcomes.",
    })
    return scenes


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size=size)


def wrap_for_pixels(draw: ImageDraw.ImageDraw, text: str, face: ImageFont.FreeTypeFont, width: int) -> list[str]:
    words = str(text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if draw.textbbox((0, 0), candidate, font=face)[2] <= width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def background_image() -> Image.Image:
    gradient = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    top = np.array(PALETTE["bg"], dtype=np.float32)
    bottom = np.array((15, 25, 38), dtype=np.float32)
    for y in range(HEIGHT):
        blend = y / max(1, HEIGHT - 1)
        gradient[y, :, :] = (top * (1 - blend) + bottom * blend).astype(np.uint8)
    return Image.fromarray(gradient, mode="RGB")


def draw_frame(scene: dict[str, Any], elapsed: float, duration: float, bg: Image.Image) -> Image.Image:
    image = bg.copy()
    draw = ImageDraw.Draw(image, "RGBA")
    regular = font("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 36)
    medium = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 31)
    title_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 55)
    metric_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 100)
    small = font("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
    accent = PALETTE["red"] if str(scene.get("metric", "")).startswith("-$") else PALETTE["mint"]

    offset = int(elapsed * 42) % 120
    for x in range(-120 + offset, WIDTH + 120, 120):
        draw.line((x, 0, x, HEIGHT), fill=(60, 85, 109, 35), width=1)
    for y in range(-120 + offset, HEIGHT + 120, 120):
        draw.line((0, y, WIDTH, y), fill=(60, 85, 109, 30), width=1)
    scan_y = int((elapsed * 220) % HEIGHT)
    draw.line((0, scan_y, WIDTH, scan_y), fill=(*PALETTE["mint"], 30), width=2)

    draw.rounded_rectangle((70, 65, 1010, 155), radius=28, fill=(15, 27, 41, 230), outline=(62, 87, 111, 190), width=2)
    draw.text((105, 91), "AISCALPER  /  DAILY PAPER JOURNAL", font=medium, fill=PALETTE["text"])
    draw.rounded_rectangle((785, 88, 970, 135), radius=18, fill=(30, 56, 70, 255))
    draw.text((810, 98), "PAPER ONLY", font=small, fill=PALETTE["mint"])

    progress = min(1.0, elapsed / 0.55)
    ease = 1 - (1 - progress) ** 3
    x0 = int(85 + (1 - ease) * 970)
    x1 = x0 + 910
    draw.rounded_rectangle((x0, 265, x1, 1615), radius=40, fill=(*PALETTE["panel"], 245), outline=(*PALETTE["line"], 255), width=3)
    draw.rounded_rectangle((x0 + 35, 310, x0 + 300, 365), radius=18, fill=(30, 49, 66, 255))
    draw.text((x0 + 58, 323), str(scene.get("kind", "journal")).upper(), font=small, fill=PALETTE["mint"])
    draw.text((x0 + 50, 415), str(scene.get("title", "MARKET JOURNAL")), font=title_font, fill=PALETTE["text"])

    kind = scene.get("kind")
    if kind == "account":
        cards = [
            (x0 + 45, 600, x0 + 440, 1015, "CASH REMAINING", str(scene.get("metric", "")), PALETTE["mint"]),
            (x0 + 465, 600, x0 + 865, 1015, "PAPER EQUITY", str(scene.get("submetric", "")), PALETTE["blue"]),
        ]
        for left, top, right, bottom, label, value, color in cards:
            draw.rounded_rectangle((left, top, right, bottom), radius=26, fill=(*PALETTE["panel2"], 255), outline=(*color, 210), width=3)
            draw.text((left + 25, top + 36), label, font=small, fill=PALETTE["muted"])
            value_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 47)
            draw.text((left + 25, top + 160), value, font=value_font, fill=color)
        body_y = 1100
    else:
        metric = str(scene.get("metric", ""))
        if metric:
            draw.text((x0 + 55, 585), metric, font=metric_font, fill=accent)
        body_y = 830 if metric else 640

    body_lines = wrap_for_pixels(draw, str(scene.get("body", "")), regular, 790)
    for index, line in enumerate(body_lines[:7]):
        draw.text((x0 + 55, body_y + index * 58), line, font=regular, fill=PALETTE["text"])

    footer = str(scene.get("footer", ""))
    if footer:
        footer_lines = wrap_for_pixels(draw, footer, small, 790)
        footer_y = min(1485, body_y + len(body_lines[:7]) * 58 + 65)
        for index, line in enumerate(footer_lines[:3]):
            draw.text((x0 + 55, footer_y + index * 38), line, font=small, fill=PALETTE["muted"])

    base_y = 1740
    bar_width = 42
    gap = 22
    for index in range(13):
        wave = (math.sin(elapsed * 2.2 + index * 0.55) + 1) / 2
        height = 22 + int(wave * 100)
        bx = 90 + index * (bar_width + gap)
        draw.rounded_rectangle((bx, base_y - height, bx + bar_width, base_y), radius=10, fill=(*PALETTE["mint"], 100 + int(wave * 100)))
    draw.text((90, 1800), "SOURCE-LED  •  VERIFIED FILLS  •  PAPER ACCOUNT", font=small, fill=PALETTE["muted"])

    progress_width = int(900 * min(1.0, elapsed / max(duration, 0.1)))
    draw.rounded_rectangle((90, 1860, 990, 1875), radius=7, fill=(45, 61, 77, 255))
    draw.rounded_rectangle((90, 1860, 90 + progress_width, 1875), radius=7, fill=(*PALETTE["mint"], 255))
    return image


def wrap_caption(text: str, width: int = 42) -> str:
    return "\n".join(textwrap.wrap(text, width=width, break_long_words=False, break_on_hyphens=False))


def srt_time(seconds: float) -> str:
    millis = int(round(seconds * 1000))
    hours, remainder = divmod(millis, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_command(command: list[str], input_data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(command, input=input_data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        stderr = result.stderr.decode("utf-8", errors="replace")[-3000:]
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(command)}\n{stderr}")
    return result


def render_media(brief: dict[str, Any], out_dir: Path, model_path: Path, voices_path: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    scenes = build_story(brief)
    if len(scenes) < 7:
        raise HoldError("Story is too short to create a complete Short.")
    model = Kokoro(str(model_path), str(voices_path))
    narration: list[np.ndarray] = []
    scene_durations: list[float] = []
    sample_rate: int | None = None
    for scene in scenes:
        samples, rate = model.create(scene["speech"], voice=VOICE, speed=1.0, lang="en-us")
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            raise HoldError("Kokoro produced an empty narration segment.")
        if sample_rate is None:
            sample_rate = int(rate)
        if int(rate) != sample_rate:
            raise HoldError("TTS returned inconsistent sample rates.")
        narration.append(audio)
        scene_durations.append(len(audio) / float(rate) + 0.22)

    assert sample_rate is not None
    silence = np.zeros(int(sample_rate * 0.22), dtype=np.float32)
    chunks: list[np.ndarray] = []
    cues: list[tuple[float, float, str]] = []
    cursor = 0.0
    for scene, audio, duration in zip(scenes, narration, scene_durations):
        start = cursor
        spoken_duration = len(audio) / float(sample_rate)
        end = start + spoken_duration
        cues.append((start, end, wrap_caption(scene["speech"])))
        chunks.append(audio)
        chunks.append(silence)
        cursor += duration
    audio_path = out_dir / "narration.wav"
    sf.write(audio_path, np.concatenate(chunks), sample_rate, subtype="PCM_16")

    silent_video = out_dir / "silent-video.mp4"
    ffmpeg = os.getenv("FFMPEG", "ffmpeg")
    process = subprocess.Popen(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pixel_format", "rgb24",
            "-video_size", f"{WIDTH}x{HEIGHT}", "-framerate", str(FPS),
            "-i", "-", "-an", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "19", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(silent_video),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    bg = background_image()
    frame_count = 0
    try:
        assert process.stdin is not None
        for scene, duration in zip(scenes, scene_durations):
            frames = max(1, int(math.ceil(duration * FPS)))
            for frame_index in range(frames):
                elapsed = frame_index / float(FPS)
                frame = draw_frame(scene, elapsed, duration, bg)
                process.stdin.write(frame.tobytes())
                frame_count += 1
        process.stdin.close()
        stderr = process.stderr.read() if process.stderr else b""
        code = process.wait(timeout=900)
        if code:
            raise RuntimeError(stderr.decode("utf-8", errors="replace")[-3000:])
    except Exception:
        process.kill()
        raise

    final_video = out_dir / "aiscalper-daily-paper-journal.mp4"
    run_command([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(silent_video), "-i", str(audio_path),
        "-filter:a", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-shortest", "-movflags", "+faststart", str(final_video),
    ])

    srt_path = out_dir / "captions_en.srt"
    with srt_path.open("w", encoding="utf-8") as handle:
        for index, (start, end, caption) in enumerate(cues, start=1):
            handle.write(f"{index}\n{srt_time(start)} --> {srt_time(end)}\n{caption}\n\n")

    thumbnail_scene = next((scene for scene in scenes if scene["kind"] in {"result", "no_trade", "hook"}), scenes[0])
    draw_frame(thumbnail_scene, 1.0, 4.0, bg).save(out_dir / "thumbnail.jpg", quality=94, optimize=True)

    description = build_description(brief)
    (out_dir / "youtube_description.txt").write_text(description, encoding="utf-8")
    (out_dir / "youtube_title.txt").write_text(build_title(brief), encoding="utf-8")

    qa = quality_gate(final_video, srt_path, frame_count, len(scenes))
    if qa["duration_seconds"] < 45 or qa["duration_seconds"] > 90:
        raise HoldError(f"Rendered Short duration {qa['duration_seconds']:.1f}s is outside the 45–90 second target.")
    if qa["width"] != 1080 or qa["height"] != 1920 or qa["frame_rate"] != "30/1":
        raise HoldError("Rendered video does not meet the 1080x1920 / 30fps specification.")

    generated = datetime.fromisoformat(str(brief["generated_at"]).replace("Z", "+00:00"))
    publish_date_ist = generated.astimezone(IST).date().isoformat()
    run_id = os.getenv("GITHUB_RUN_ID", "local")
    run_attempt = os.getenv("GITHUB_RUN_ATTEMPT", "1")
    release_tag = f"aiscalper-short-{publish_date_ist}-{run_id}-{run_attempt}"
    manifest = {
        "schema_version": 1,
        "release_decision": "PASS_TECHNICAL_AND_DATA_GATES",
        "generated_at": brief["generated_at"],
        "report_date_new_york": brief.get("report_date_new_york"),
        "publish_date_ist": publish_date_ist,
        "release_tag": release_tag,
        "youtube_channel": "Aset",
        "youtube_channel_id": CHANNEL_ID,
        "youtube_title": build_title(brief),
        "youtube_category_id": "27",
        "youtube_privacy": "public",
        "voice": {
            "model": VOICE_MODEL,
            "voice": VOICE,
            "language": "en-us",
            "model_license": "Apache-2.0",
            "runtime": "kokoro-onnx==0.6.1",
            "runtime_license": "MIT",
        },
        "assets": {
            manifest_name: {"sha256": sha256_file(out_dir / manifest_name), "bytes": (out_dir / manifest_name).stat().st_size}
            for manifest_name in (final_video.name, "thumbnail.jpg", "captions_en.srt", "narration.wav")
        },
        "model_hashes": {
            "kokoro-v1.0.onnx": sha256_file(model_path),
            "voices-v1.0.bin": sha256_file(voices_path),
        },
        "sources": sorted({
            url
            for trade_row in brief.get("trades", [])
            for url in (trade_row.get("source_urls") or []) + (trade_row.get("primary_sources") or [])
        })[:20],
        "scene_count": len(scenes),
        "frame_count": frame_count,
        "qa": qa,
        "release_note": "Original AISCALPER paper-trading journal Short. Paper trading only; not investment advice.",
    }
    manifest_path = out_dir / "release_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    outputs_path = Path(os.getenv("GITHUB_OUTPUT", out_dir / "github-output.txt"))
    with outputs_path.open("a", encoding="utf-8") as handle:
        handle.write(f"release_tag={release_tag}\n")
        handle.write(f"output_dir={out_dir}\n")
    return manifest


def build_title(brief: dict[str, Any]) -> str:
    trade = best_trade(brief)
    generated = datetime.fromisoformat(str(brief["generated_at"]).replace("Z", "+00:00")).astimezone(IST)
    date_label = generated.strftime("%d %b %Y")
    if trade:
        symbol = str(trade.get("symbol", "Market"))
        status = "Trade Review" if trade.get("status") == "CLOSED" else "Open Trade Review"
        return f"AISCALPER {symbol} {status} | Paper Journal | {date_label} #Shorts"
    return f"AISCALPER No-Trade Logic | Paper Journal | {date_label} #Shorts"


def build_description(brief: dict[str, Any]) -> str:
    urls: list[str] = []
    for trade in brief.get("trades", []):
        urls.extend(trade.get("primary_sources") or [])
        urls.extend(trade.get("source_urls") or [])
    for candidate in brief.get("candidates", []):
        urls.extend(candidate.get("primary_sources") or [])
        urls.extend(candidate.get("source_urls") or [])
    unique_urls = list(dict.fromkeys(str(url) for url in urls if str(url).startswith(("https://", "http://"))))
    source_text = "\n".join(f"- {url}" for url in unique_urls[:12]) or "- No qualifying source links in this journal snapshot."
    return (
        "Daily AISCALPER paper-trading journal: the real catalyst checks, recorded execution logic, "
        "verified fills, and paper-account snapshot. Cash, equity, realised P/L and open unrealised "
        "P/L are separately labelled in the video.\n\n"
        "Sources:\n" + source_text + "\n\n"
        "This is a simulated paper-trading record for education and system transparency. "
        "It is not a recommendation to buy or sell any security. Paper fills and historical "
        "results do not guarantee live execution or future performance.\n\n"
        "#Shorts #PaperTrading #MarketJournal"
    )


def quality_gate(video_path: Path, srt_path: Path, frame_count: int, scene_count: int) -> dict[str, Any]:
    ffmpeg = os.getenv("FFMPEG", "ffmpeg")
    ffprobe = os.getenv("FFPROBE", "ffprobe")
    probe = run_command([
        ffprobe, "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_type,width,height,avg_frame_rate,sample_rate,channels",
        "-of", "json", str(video_path),
    ])
    metadata = json.loads(probe.stdout.decode("utf-8"))
    streams = metadata.get("streams", [])
    video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio_stream = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if not video_stream or not audio_stream:
        raise HoldError("MP4 is missing a video or audio stream.")
    duration = float((metadata.get("format") or {}).get("duration") or 0)
    size = int((metadata.get("format") or {}).get("size") or 0)
    if duration <= 0 or size < 300_000:
        raise HoldError("MP4 duration or file size is invalid.")
    run_command([ffmpeg, "-hide_banner", "-v", "error", "-i", str(video_path), "-f", "null", "-"])
    srt_text = srt_path.read_text(encoding="utf-8")
    cue_count = len(re.findall(r"(?m)^\d+$", srt_text))
    if cue_count < 7 or "-->" not in srt_text:
        raise HoldError("English captions are missing or incomplete.")
    if not (video_stream.get("width") and video_stream.get("height")):
        raise HoldError("Video dimensions are unavailable.")
    return {
        "status": "PASS",
        "duration_seconds": round(duration, 2),
        "file_bytes": size,
        "width": int(video_stream["width"]),
        "height": int(video_stream["height"]),
        "frame_rate": str(video_stream.get("avg_frame_rate")),
        "audio_sample_rate": int(audio_stream.get("sample_rate") or 0),
        "audio_channels": int(audio_stream.get("channels") or 0),
        "caption_cues": cue_count,
        "generated_frames": frame_count,
        "animated_scenes": scene_count,
        "full_file_decode": "PASS",
    }


def schedule_buffer_post(manifest_path: Path, output_dir: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    api_key = os.getenv("BUFFER_API_KEY", "").strip()
    if not api_key:
        raise HoldError("BUFFER_API_KEY is missing; the video is not being scheduled.")
    repository = os.getenv("GITHUB_REPOSITORY", "artclass11/ASET-MEDIA")
    due_local = datetime.combine(
        datetime.fromisoformat(manifest["publish_date_ist"]).date(),
        time(hour=9, minute=0),
        tzinfo=IST,
    )
    now = datetime.now(IST)
    if now.date() != due_local.date() or now >= due_local - timedelta(minutes=10):
        raise HoldError("The 08:50 IST publishing cutoff was missed; holding this day's video.")
    release_tag = manifest["release_tag"]
    video_name = "aiscalper-daily-paper-journal.mp4"
    video_url = f"https://github.com/{repository}/releases/download/{release_tag}/{video_name}"
    description = (output_dir / "youtube_description.txt").read_text(encoding="utf-8")
    due_at = due_local.isoformat(timespec="seconds")
    payload = {
        "query": BUFFER_MUTATION,
        "variables": {
            "input": {
                "text": description,
                "channelId": CHANNEL_ID,
                "schedulingType": "automatic",
                "mode": "customScheduled",
                "dueAt": due_at,
                "assets": [{
                    "video": {
                        "url": video_url,
                        "metadata": {
                            "title": manifest["youtube_title"],
                            "thumbnailOffset": 2500,
                        },
                    }
                }],
                "metadata": {
                    "youtube": {
                        "title": manifest["youtube_title"],
                        "categoryId": "27",
                        "privacy": "public",
                        "license": "youtube",
                        "notifySubscribers": True,
                        "embeddable": True,
                        "madeForKids": False,
                        "isAiGenerated": True,
                    }
                },
            }
        },
    }
    try:
        response = requests.post(
            BUFFER_API_URL,
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=(10, 45),
        )
    except requests.RequestException as exc:
        raise HoldError("Buffer request outcome is uncertain; reconcile the provider before retrying.") from exc
    if response.status_code >= 400:
        raise HoldError(f"Buffer rejected the scheduled YouTube post (HTTP {response.status_code}).")
    try:
        body = response.json()
    except ValueError as exc:
        raise HoldError("Buffer returned a non-JSON response; publication requires reconciliation.") from exc
    if body.get("errors"):
        raise HoldError("Buffer returned a GraphQL error; no publish success is claimed.")
    result = (body.get("data") or {}).get("createPost") or {}
    post = result.get("post") or {}
    post_id = post.get("id")
    status = str(post.get("status") or "").lower()
    provider_due = post.get("dueAt")
    if not post_id or status != "scheduled" or not provider_due:
        raise HoldError("Buffer did not confirm a scheduled post ID and due time.")
    receipt = {
        "provider": "Buffer",
        "channel": "Aset",
        "channel_id": CHANNEL_ID,
        "status": status,
        "post_id": str(post_id),
        "due_at": provider_due,
        "requested_due_at": due_at,
        "video_url": video_url,
    }
    (output_dir / "buffer_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"BUFFER_RECEIPT status={status} post_id={post_id} due_at={provider_due}")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and schedule an original AISCALPER YouTube Short.")
    parser.add_argument("--brief", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", type=Path, default=Path("kokoro-v1.0.onnx"))
    parser.add_argument("--voices", type=Path, default=Path("voices-v1.0.bin"))
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--publish-only", action="store_true")
    args = parser.parse_args()
    try:
        if args.publish_only:
            schedule_buffer_post(args.output / "release_manifest.json", args.output)
            return 0
        if args.brief is None:
            raise HoldError("--brief is required for a render run.")
        brief = load_brief(args.brief)
        validate_brief(brief)
        manifest = render_media(brief, args.output, args.model, args.voices)
        if args.publish:
            schedule_buffer_post(args.output / "release_manifest.json", args.output)
        print(
            "VIDEO_QA=PASS "
            f"duration={manifest['qa']['duration_seconds']:.2f}s "
            f"scenes={manifest['scene_count']} "
            f"sha256={manifest['assets']['aiscalper-daily-paper-journal.mp4']['sha256']}"
        )
        return 0
    except HoldError as exc:
        print(f"RELEASE_HOLD: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"PRODUCTION_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
