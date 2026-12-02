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
from functools import lru_cache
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
VOICE = os.getenv("AISCALPER_SHORT_VOICE", "af_bella").strip() or "af_bella"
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
    total_cents = int(round(abs(float(value)) * 100))
    whole, cents = divmod(total_cents, 100)
    words = num2words(whole)
    if cents:
        words += " dollars and " + num2words(cents) + " cents"
    else:
        words += " dollars"
    if signed:
        if total_cents == 0:
            return "zero dollars"
        return ("a gain of " if value > 0 else "a loss of ") + words
    return words


def signed_money(value: float) -> str:
    return ("+" if value >= 0 else "-") + "$" + f"{abs(value):,.2f}"


def ticker_speech(symbol: str) -> str:
    parts: list[str] = []
    for character in str(symbol).upper():
        if character.isalpha():
            parts.append(character)
        elif character.isdigit():
            parts.append(num2words(int(character)))
        elif character == ".":
            parts.append("dot")
        elif character == "-":
            parts.append("dash")
    return " ".join(parts) or str(symbol)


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
    realized = float(journal.get("realized_pnl_gross_usd_latest_session") or 0)
    pnl_session_date = journal.get("pnl_session_date_new_york")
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
            "speech": f"AISCALPER paper journal, {date_label}. One actual {symbol_say} {direction_label} trade, from catalyst to result.",
        })
        scenes.append({
            "kind": "catalyst",
            "title": "THE CATALYST",
            "body": headline,
            "metric": f"{impact} / 10",
            "footer": publisher_text,
            "score": impact,
            "publishers": publishers,
            "speech": f"The catalyst: {headline}. It scored {num2words(impact)} out of ten, was reported by {publisher_text}, and linked to a primary source.",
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
                "speech": f"The recorded checks showed a {num2words(spread)} percent spread, price {relationship} V W A P, and recent five-bar volume {num2words(volume_ratio)} times the prior five bars.{liquidity}",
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
            "speech": f"Paper fill: {num2words(qty)} shares at {spell_money(entry)}. The strategy used a bounded limit price. {protection_speech}",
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
                "speech": f"Closed at {spell_money(exit_price)}. Realised gross P and L: {spell_money(pnl, signed=True)}, {num2words(abs(pct))} percent, before fees.",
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
                "speech": f"The position remains open. At broker mark {spell_money(mark)}, unrealised P and L is {spell_money(pnl, signed=True)}. It is not realised.",
            })
    else:
        screened = int(brief.get("screened_headlines") or 0)
        passed = int(brief.get("passed_news_gate") or 0)
        scenes.append({
            "kind": "hook",
            "title": "NO FORCED TRADES",
            "body": "A verified no-fill day is part of the journal",
            "metric": "NO NEW FILL",
            "speech": f"AISCALPER paper journal, {date_label}. No new paper fill was recorded. The system never forces a trade just to make a video.",
        })
        candidates = list(brief.get("candidates") or [])
        if candidates:
            candidate = candidates[0]
            candidate_symbol = str(candidate.get("symbol") or "Market")
            candidate_headline = " ".join(str(candidate.get("headline") or "Verified market catalyst").split())
            candidate_score = int(candidate.get("impact_score") or 0)
            candidate_publishers = publisher_names(list(candidate.get("news_publishers") or []))
            candidate_source_text = ", ".join(candidate_publishers) if candidate_publishers else "independent publishers"
            scenes.append({
                "kind": "catalyst",
                "title": "RESEARCH CANDIDATE • NOT A TRADE",
                "body": candidate_symbol + ": " + candidate_headline,
                "metric": f"{candidate_score} / 10",
                "score": candidate_score,
                "publishers": candidate_publishers,
                "footer": "NEWS EVIDENCE CLEARED • EXECUTION NOT RECORDED",
                "speech": (
                    f"Research candidate {candidate_symbol}: {candidate_headline}. "
                    f"It scored {num2words(candidate_score)} out of ten and cleared the independent-publisher and primary-source checks. "
                    "It is not a trade signal; this report records no filled entry."
                ),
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
                f"The screen reviewed {num2words(screened)} headlines; {num2words(passed)} passed the high-impact gate requiring two independent publishers and a primary source."
            ),
        })
        scenes.append({
            "kind": "logic",
            "title": "NO SHORTCUTS",
            "body": "Fresh quote  •  Spread ≤ 0.20%  •  Liquidity ≥ $25m",
            "metric": "VWAP + TREND",
            "footer": "5-BAR VOLUME CONFIRMATION REQUIRED",
            "speech": "No order is allowed without a fresh quote, spread at or below zero point two percent, twenty-five million dollars in average daily liquidity, expanding five-bar volume, and V W A P plus trend alignment.",
        })
        scenes.append({
            "kind": "no_trade",
            "title": "NO FILLED ENTRY",
            "body": "Four entries per day is a limit, not a target",
            "metric": "DISCIPLINE",
            "footer": "NO EXECUTION • NO INVENTED P/L",
            "speech": "No entry was filled. Four entries per day is a limit, not a target. If every condition does not line up, the system stays out.",
        })

    scenes.append({
        "kind": "journal",
        "title": (
            "LATEST SESSION P/L"
            if pnl_session_date else "NO RECENT CLOSED SESSION"
        ),
        "body": f"Realised {signed_money(realized)}  •  Open unrealised {signed_money(unrealized)}",
        "metric": signed_money(combined),
        "footer": (
            f"US SESSION {pnl_session_date} • GROSS / PRE-FEES"
            if pnl_session_date else "NO CLOSED TRADE IN THE LAST SEVEN DAYS"
        ),
        "realized": realized,
        "unrealized": unrealized,
        "combined": combined,
        "speech": (
            f"Latest U S session, {pnl_session_date}: realised gross P and L {spell_money(realized, signed=True)}. "
            f"Open bot positions: {spell_money(unrealized, signed=True)} unrealised. "
            f"Combined: {spell_money(combined, signed=True)}, before fees."
            if pnl_session_date else
            f"No closed trade in the last seven days. Realised P and L: {spell_money(realized, signed=True)}. "
            f"Open bot positions: {spell_money(unrealized, signed=True)} unrealised."
        ),
    })
    equity_change = number(account.get("equity_change_since_prior_close_usd"))
    account_speech = (
        f"Paper cash remaining: {spell_money(cash)}. Total account equity: {spell_money(equity)}."
    )
    if equity_change is not None:
        account_speech += f" Equity changed {spell_money(equity_change, signed=True)} since the prior close."
    account_speech += f" Snapshot time: {local.strftime('%I:%M %p')} India time. Cash and equity differ; account balances cover all account activity, while the P and L above is AISCALPER only."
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
        "speech": "This is simulated paper trading, not investment advice. Paper results do not predict live or future performance.",
    })
    return scenes


@lru_cache(maxsize=32)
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
    regular = font("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 33)
    medium = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 29)
    title_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 50)
    metric_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 85)
    small = font("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 23)
    label_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 21)
    kind = str(scene.get("kind", "journal"))
    progress = min(1.0, elapsed / max(duration, 0.1))
    eased = 1 - (1 - min(1.0, elapsed / 0.6)) ** 3
    accent = PALETTE["red"] if str(scene.get("metric", "")).startswith("-$") else PALETTE["mint"]

    # Abstract animated research canvas; not a fabricated price-history chart.
    offset = int(elapsed * 38) % 120
    for x in range(-120 + offset, WIDTH + 120, 120):
        draw.line((x, 0, x, HEIGHT), fill=(60, 85, 109, 27), width=1)
    for y in range(-120 + offset, HEIGHT + 120, 120):
        draw.line((0, y, WIDTH, y), fill=(60, 85, 109, 24), width=1)
    draw.line((0, int((elapsed * 205) % HEIGHT), WIDTH, int((elapsed * 205) % HEIGHT)), fill=(*PALETTE["mint"], 25), width=2)
    draw.rounded_rectangle((62, 58, 1018, 151), radius=27, fill=(15, 27, 41, 238), outline=(62, 87, 111, 190), width=2)
    draw.text((96, 88), "AISCALPER  /  DAILY PAPER JOURNAL", font=medium, fill=PALETTE["text"])
    draw.rounded_rectangle((795, 82, 985, 130), radius=18, fill=(30, 56, 70, 255))
    draw.text((821, 93), "PAPER ONLY", font=small, fill=PALETTE["mint"])
    draw.rounded_rectangle((62, 250, 1018, 1640), radius=38, fill=(*PALETTE["panel"], 245), outline=(*PALETTE["line"], 255), width=3)
    draw.rounded_rectangle((96, 292, 342, 346), radius=18, fill=(30, 49, 66, 255))
    draw.text((119, 306), kind.replace("_", " ").upper(), font=small, fill=PALETTE["mint"])
    draw.text((96, 392), str(scene.get("title", "MARKET JOURNAL")), font=title_font, fill=PALETTE["text"])

    def text_lines(value: str, x: int, y: int, width: int = 820, face: ImageFont.FreeTypeFont = regular, color: tuple = PALETTE["text"], gap: int = 48, limit: int = 4) -> None:
        for index, line in enumerate(wrap_for_pixels(draw, value, face, width)[:limit]):
            draw.text((x, y + index * gap), line, font=face, fill=color)

    def label(value: str, x: int, y: int, color: tuple = PALETTE["muted"]) -> None:
        draw.text((x, y), value.upper(), font=label_font, fill=color)

    def meter(x: int, y: int, width: int, ratio: float, color: tuple, height: int = 22) -> None:
        draw.rounded_rectangle((x, y, x + width, y + height), radius=height // 2, fill=(42, 59, 76, 255))
        fill_width = int(width * max(0.0, min(1.0, ratio)) * eased)
        if fill_width:
            draw.rounded_rectangle((x, y, x + fill_width, y + height), radius=height // 2, fill=(*color, 255))

    if kind == "catalyst":
        score = max(0, min(10, int(scene.get("score") or 0)))
        label("Evidence-weighted impact score", 102, 540)
        draw.text((100, 600), str(score), font=metric_font, fill=PALETTE["mint"])
        draw.text((220, 660), "/ 10", font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40), fill=PALETTE["muted"])
        meter(102, 790, 760, score / 10, PALETTE["mint"], 28)
        text_lines(str(scene.get("body", "")), 102, 900, face=regular, gap=50, limit=4)
        label("Independent reporting", 102, 1205)
        for index, publisher in enumerate(list(scene.get("publishers") or [])[:4]):
            px = 102 + (index % 2) * 405
            py = 1260 + (index // 2) * 72
            draw.rounded_rectangle((px, py, px + 365, py + 52), radius=17, fill=(30, 48, 65, 255), outline=(74, 101, 125, 180), width=1)
            draw.text((px + 18, py + 13), str(publisher)[:26], font=small, fill=PALETTE["text"])
        draw.text((102, 1450), "PRIMARY SOURCE LINKED  •  CATALYST WITHIN 24H", font=small, fill=PALETTE["mint"])

    elif kind == "logic":
        spread = number(scene.get("spread")) or 0
        last_close = number(scene.get("last_close")) or 0
        vwap = number(scene.get("vwap")) or 0
        volume_ratio = number(scene.get("volume_ratio")) or 0
        avg_dollar_volume = number(scene.get("average_dollar_volume")) or 0
        cards = [
            (102, 555, "SPREAD", f"{spread:.2f}%", PALETTE["mint"]),
            (530, 555, "5-BAR VOLUME", f"{volume_ratio:.2f}x", PALETTE["blue"]),
        ]
        for x, y, heading, value, color in cards:
            draw.rounded_rectangle((x, y, x + 400, y + 250), radius=25, fill=(*PALETTE["panel2"], 255), outline=(*color, 190), width=2)
            label(heading, x + 22, y + 32)
            draw.text((x + 22, y + 105), value, font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 60), fill=color)
        label("Actual close compared with session VWAP", 102, 890)
        draw.line((145, 1030, 885, 1030), fill=(91, 112, 132, 255), width=8)
        draw.ellipse((130, 1015, 160, 1045), fill=PALETTE["blue"])
        draw.ellipse((870, 1015, 900, 1045), fill=PALETTE["mint"])
        draw.text((110, 1080), "VWAP  USD " + f"{vwap:,.2f}", font=medium, fill=PALETTE["blue"])
        draw.text((560, 1080), "CLOSE  USD " + f"{last_close:,.2f}", font=medium, fill=PALETTE["mint"])
        label("Average daily dollar volume", 102, 1320)
        draw.text((535, 1310), "USD " + f"{avg_dollar_volume / 1_000_000:,.1f}m", font=medium, fill=PALETTE["text"])
        meter(102, 1370, 760, avg_dollar_volume / 100_000_000, PALETTE["orange"], 18)
        text_lines(str(scene.get("body", "")), 102, 1450, face=small, gap=34, limit=2)

    elif kind == "execution":
        entry = number(scene.get("entry_price")) or 0
        qty = number(scene.get("quantity")) or 0
        verified = bool(scene.get("stop_verified"))
        direction = str(scene.get("direction", "long")).upper()
        label("Broker-confirmed entry fill", 102, 570)
        draw.text((100, 635), "USD " + f"{entry:,.2f}", font=metric_font, fill=PALETTE["mint"])
        label(f"{direction}  •  {qty:g} shares", 105, 785)
        draw.line((165, 1050, 855, 1050), fill=(93, 118, 142, 255), width=9)
        draw.ellipse((145, 1030, 185, 1070), fill=PALETTE["blue"])
        draw.polygon([(840, 1030), (880, 1050), (840, 1070)], fill=PALETTE["mint"] if verified else PALETTE["orange"])
        label("ENTRY FILL", 112, 1120, PALETTE["blue"])
        label("PROTECTION", 735, 1120, PALETTE["mint"] if verified else PALETTE["orange"])
        status = "3% TRAILING STOP VERIFIED" if verified else "STOP NOT VERIFIED IN RECORD"
        text_lines(status, 102, 1280, face=medium, color=PALETTE["mint"] if verified else PALETTE["orange"], gap=44, limit=2)
        text_lines(str(scene.get("body", "")), 102, 1400, face=small, color=PALETTE["muted"], gap=35, limit=2)

    elif kind == "result":
        pnl = number(scene.get("pnl")) or 0
        entry = number(scene.get("entry_price")) or 0
        is_closed = scene.get("trade_status") == "CLOSED"
        exit_value = number(scene.get("exit_price")) if is_closed else number(scene.get("mark_price"))
        draw.text((100, 575), signed_money(pnl), font=metric_font, fill=PALETTE["mint"] if pnl >= 0 else PALETTE["red"])
        label("Realised gross P/L • before fees" if is_closed else "Open position • unrealised P/L", 104, 720)
        draw.line((140, 990, 870, 990), fill=(88, 106, 126, 255), width=5)
        draw.line((505, 950, 505, 1030), fill=PALETTE["muted"], width=4)
        width = int(300 * eased)
        if pnl >= 0:
            draw.rounded_rectangle((505, 966, 505 + width, 1014), radius=16, fill=(*PALETTE["mint"], 255))
        else:
            draw.rounded_rectangle((505 - width, 966, 505, 1014), radius=16, fill=(*PALETTE["red"], 255))
        draw.text((115, 1090), "ENTRY  USD " + f"{entry:,.2f}", font=medium, fill=PALETTE["blue"])
        if exit_value is not None:
            prefix = "EXIT  USD " if is_closed else "MARK  USD "
            draw.text((560, 1090), prefix + f"{exit_value:,.2f}", font=medium, fill=PALETTE["text"])
        text_lines(str(scene.get("body", "")), 102, 1280, face=regular, color=PALETTE["muted"], gap=48, limit=3)
        label("Paper result • not a return forecast", 102, 1460, PALETTE["orange"])

    elif kind == "journal":
        realized = number(scene.get("realized")) or 0
        unrealized = number(scene.get("unrealized")) or 0
        combined = number(scene.get("combined")) or 0
        entries = [
            ("REALISED", realized, PALETTE["mint"]),
            ("OPEN / UNREALISED", unrealized, PALETTE["blue"]),
        ]
        for index, (heading, value, color) in enumerate(entries):
            y = 585 + index * 235
            label(heading, 102, y)
            draw.text((102, y + 42), signed_money(value), font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 57), fill=color if value >= 0 else PALETTE["red"])
            meter(102, y + 130, 760, abs(value) / max(abs(realized), abs(unrealized), 1.0), color if value >= 0 else PALETTE["red"], 22)
        draw.rounded_rectangle((102, 1110, 930, 1380), radius=25, fill=(29, 47, 65, 255), outline=(*PALETTE["mint"], 180), width=2)
        label("Combined journal view • gross / pre-fees", 130, 1150)
        draw.text((130, 1215), signed_money(combined), font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 76), fill=PALETTE["mint"] if combined >= 0 else PALETTE["red"])
        text_lines(str(scene.get("body", "")), 102, 1450, face=small, color=PALETTE["muted"], gap=35, limit=2)

    elif kind == "account":
        cards = [
            (102, 575, "CASH REMAINING", str(scene.get("metric", "")), PALETTE["mint"]),
            (530, 575, "PAPER EQUITY", str(scene.get("submetric", "")), PALETTE["blue"]),
        ]
        for x, y, heading, value, color in cards:
            draw.rounded_rectangle((x, y, x + 400, y + 395), radius=27, fill=(*PALETTE["panel2"], 255), outline=(*color, 210), width=3)
            label(heading, x + 24, y + 45)
            value_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 42)
            box = draw.textbbox((0, 0), value, font=value_font)
            while box[2] > 350 and value_font.size > 27:
                value_font = font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", value_font.size - 2)
                box = draw.textbbox((0, 0), value, font=value_font)
            draw.text((x + 22, y + 185), value, font=value_font, fill=color)
        text_lines(str(scene.get("body", "")), 102, 1100, face=regular, gap=48, limit=3)
        label("Account balances ≠ bot journal P/L", 102, 1390, PALETTE["orange"])

    elif kind == "no_trade":
        screened = int(scene.get("screened") or 0)
        passed = int(scene.get("passed") or 0)
        stages = [
            ("NEWS REVIEW", f"{screened} headlines", 1.0, PALETTE["blue"]),
            ("EVIDENCE GATE", f"{passed} passed", passed / max(screened, 1), PALETTE["mint"]),
            ("EXECUTION", "No forced entry", 0.0, PALETTE["orange"]),
        ]
        for index, (heading, value, ratio, color) in enumerate(stages):
            y = 570 + index * 265
            draw.rounded_rectangle((102, y, 930, y + 205), radius=25, fill=(*PALETTE["panel2"], 255), outline=(*color, 160), width=2)
            label(heading, 130, y + 30, color)
            draw.text((130, y + 83), value, font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48), fill=PALETTE["text"])
            meter(130, y + 155, 750, ratio, color, 18)

    elif kind == "disclaimer":
        draw.rounded_rectangle((150, 610, 870, 1090), radius=42, fill=(27, 48, 63, 255), outline=(*PALETTE["mint"], 210), width=4)
        draw.text((218, 700), "SIMULATED", font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 76), fill=PALETTE["mint"])
        draw.text((218, 805), "PAPER", font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 112), fill=PALETTE["text"])
        draw.text((218, 940), "TRADING ONLY", font=font("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 55), fill=PALETTE["orange"])
        text_lines(str(scene.get("body", "")), 102, 1190, face=regular, gap=50, limit=3)
        label("Not personal financial advice", 102, 1450, PALETTE["orange"])

    else:
        draw.text((100, 590), str(scene.get("metric", "")), font=metric_font, fill=accent)
        text_lines(str(scene.get("body", "")), 102, 825, face=regular, gap=54, limit=5)
        draw.text((102, 1450), str(scene.get("footer", ""))[:75], font=small, fill=PALETTE["muted"])

    # Decorative equaliser moves independently of price data.
    base_y = 1730
    for index in range(13):
        wave = (math.sin(elapsed * 3.0 + index * 0.62) + math.sin(elapsed * 1.4 + index) + 2) / 4
        height = 18 + int(wave * 100)
        bx = 95 + index * 68
        draw.rounded_rectangle((bx, base_y - height, bx + 38, base_y), radius=9, fill=(*PALETTE["mint"], 90 + int(wave * 100)))
    draw.text((95, 1790), "ORIGINAL GRAPHICS  •  VERIFIED PAPER JOURNAL  •  SOURCE-LINKED", font=small, fill=PALETTE["muted"])
    draw.rounded_rectangle((90, 1860, 990, 1875), radius=7, fill=(45, 61, 77, 255))
    progress_width = int(900 * progress)
    if progress_width:
        draw.rounded_rectangle((90, 1860, 90 + progress_width, 1875), radius=7, fill=(*PALETTE["mint"], 255))
    return image

def caption_chunks(text: str, width: int = 36, max_lines: int = 2) -> list[str]:
    words = text.split()
    chunks: list[str] = []
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if len(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = word
        if len(lines) == max_lines:
            chunks.append("\n".join(lines))
            lines = []
    if current:
        lines.append(current)
    if lines:
        chunks.append("\n".join(lines[:max_lines]))
    return chunks or [text[:width]]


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
    # Keep neighbouring scene narration together so Kokoro can use a natural
    # context window instead of repeatedly synthesising very short fragments.
    narration_groups: list[list[dict[str, Any]]] = []
    active_group: list[dict[str, Any]] = []
    active_words = 0
    for scene in scenes:
        scene_words = max(1, len(scene["speech"].split()))
        if active_group and active_words >= 75 and active_words + scene_words > 125:
            narration_groups.append(active_group)
            active_group = []
            active_words = 0
        active_group.append(scene)
        active_words += scene_words
    if active_group:
        if narration_groups and active_words < 65:
            previous_words = sum(len(row["speech"].split()) for row in narration_groups[-1])
            if previous_words + active_words <= 175:
                narration_groups[-1].extend(active_group)
            else:
                narration_groups.append(active_group)
        else:
            narration_groups.append(active_group)

    narration: list[np.ndarray] = []
    scene_durations: list[float] = []
    sample_rate: int | None = None
    group_durations: list[float] = []
    for group in narration_groups:
        passage = " ".join(scene["speech"].strip() for scene in group)
        samples, rate = model.create(passage, voice=VOICE, speed=1.0, lang="en-us")
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            raise HoldError("Kokoro produced an empty narration passage.")
        if sample_rate is None:
            sample_rate = int(rate)
        if int(rate) != sample_rate:
            raise HoldError("TTS returned inconsistent sample rates.")
        narration.append(audio)
        group_durations.append(len(audio) / float(rate))

    assert sample_rate is not None
    silence = np.zeros(int(sample_rate * 0.22), dtype=np.float32)
    chunks: list[np.ndarray] = []
    cues: list[tuple[float, float, str]] = []
    cursor = 0.0
    for group, audio, group_duration in zip(narration_groups, narration, group_durations):
        scene_weights = [max(1, len(scene["speech"].split())) for scene in group]
        total_words = sum(scene_weights)
        for scene, weight in zip(group, scene_weights):
            scene_duration = group_duration * (weight / total_words)
            caption_parts = caption_chunks(scene["speech"])
            part_weights = [max(1, len(part.replace("\n", " ").split())) for part in caption_parts]
            total_caption_words = sum(part_weights)
            part_start = cursor
            for part, part_weight in zip(caption_parts, part_weights):
                part_end = part_start + scene_duration * (part_weight / total_caption_words)
                cues.append((part_start, part_end, part))
                part_start = part_end
            scene_durations.append(scene_duration)
            cursor += scene_duration
        chunks.append(audio)
        chunks.append(silence)
        cursor += 0.22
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
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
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
    # One immutable per-day release tag makes retries idempotent and prevents
    # a second Buffer post from being created for the same reporting snapshot.
    release_tag = f"aiscalper-short-{publish_date_ist}"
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
            for row in (list(brief.get("trades", [])) + list(brief.get("candidates", [])))
            for url in (row.get("source_urls") or []) + (row.get("primary_sources") or [])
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


def analyse_frame_motion(frames: np.ndarray) -> tuple[float, float]:
    """Return mean frame-to-frame pixel change and moving-transition fraction."""
    if frames.ndim != 4 or frames.shape[0] < 8:
        raise HoldError("Not enough sampled video frames to validate motion.")
    differences = np.abs(np.diff(frames.astype(np.int16), axis=0)).mean(axis=(1, 2, 3))
    mean_change = float(differences.mean()) if differences.size else 0.0
    moving_fraction = float((differences > 0.25).mean()) if differences.size else 0.0
    if mean_change < 0.4 or moving_fraction < 0.60:
        raise HoldError(
            f"Video appears frozen or insufficiently animated "
            f"(mean frame delta={mean_change:.3f}, moving transitions={moving_fraction:.1%})."
        )
    return mean_change, moving_fraction


def visual_motion_stats(video_path: Path) -> tuple[float, float, int]:
    ffmpeg = os.getenv("FFMPEG", "ffmpeg")
    sample_width, sample_height = 270, 480
    frame_bytes = sample_width * sample_height * 3
    extracted = run_command([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video_path),
        "-vf", f"fps=1,scale={sample_width}:{sample_height}:flags=area",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ])
    usable_bytes = len(extracted.stdout) - (len(extracted.stdout) % frame_bytes)
    frame_count = usable_bytes // frame_bytes
    if frame_count < 8:
        raise HoldError("Video did not provide enough sampled frames for motion QA.")
    frames = np.frombuffer(extracted.stdout[:usable_bytes], dtype=np.uint8).reshape(
        frame_count, sample_height, sample_width, 3
    )
    mean_change, moving_fraction = analyse_frame_motion(frames)
    return mean_change, moving_fraction, frame_count


def parse_audio_stats(audio_log: str) -> tuple[float, float, float]:
    """Parse FFmpeg volumedetect/silencedetect output; fail when metrics are absent."""
    mean_match = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB", audio_log)
    peak_match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?) dB", audio_log)
    silence_matches = [
        float(value)
        for value in re.findall(r"silence_duration:\s*(\d+(?:\.\d+)?)", audio_log)
    ]
    if mean_match is None or peak_match is None:
        raise HoldError("Audio loudness could not be measured.")
    return (
        float(mean_match.group(1)),
        float(peak_match.group(1)),
        max(silence_matches, default=0.0),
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
    mean_frame_change, moving_fraction, sampled_frames = visual_motion_stats(video_path)
    audio_stats = run_command([
        ffmpeg, "-hide_banner", "-i", str(video_path), "-map", "0:a:0",
        "-af", "volumedetect,silencedetect=noise=-48dB:d=2.0",
        "-f", "null", "-",
    ])
    audio_log = audio_stats.stderr.decode("utf-8", errors="replace")
    mean_volume, peak_volume, longest_silence = parse_audio_stats(audio_log)
    if not -30.0 <= mean_volume <= -10.0:
        raise HoldError(f"Audio mean level is outside the release range ({mean_volume:.1f} dB).")
    if peak_volume > -0.5:
        raise HoldError(f"Audio peak is too close to clipping ({peak_volume:.1f} dB).")
    if longest_silence > 2.2:
        raise HoldError(f"Audio contains a long silent gap ({longest_silence:.1f}s).")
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
        "sampled_frames_for_motion": sampled_frames,
        "mean_frame_pixel_change": round(mean_frame_change, 3),
        "moving_frame_transition_fraction": round(moving_fraction, 3),
        "visual_motion_gate": "PASS",
        "audio_mean_volume_db": round(mean_volume, 2),
        "audio_peak_volume_db": round(peak_volume, 2),
        "longest_silent_gap_seconds": round(longest_silence, 2),
        "audio_level_gate": "PASS",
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
