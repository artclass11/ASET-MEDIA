from __future__ import annotations

from datetime import datetime, timezone

import pytest

from scripts.aiscalper_short import HoldError, analyse_frame_motion, build_story, caption_chunks, parse_audio_stats, validate_brief


def make_brief(trades=None):
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "report_date_new_york": "2026-12-02",
        "paper_only": True,
        "publication_eligible": True,
        "reconciliation_required": False,
        "screened_headlines": 50,
        "passed_news_gate": 1,
        "paper_account": {
            "cash_remaining_usd": 900.0,
            "equity_usd": 1100.0,
            "equity_change_since_prior_close_usd": 20.0,
        },
        "journal": {
            "filled_entries_today": 1,
            "closed_trades_today": 1,
            "realized_pnl_gross_usd_today": 25.0,
            "open_unrealized_pnl_usd_now": 15.0,
            "realized_plus_open_unrealized_pnl_usd": 40.0,
        },
        "trades": trades or [],
        "candidates": [],
    }


def test_closed_trade_story_uses_the_actual_journal_data_and_labels_account_scope():
    brief = make_brief([{
        "status": "CLOSED",
        "symbol": "ABC",
        "direction": "long",
        "quantity": 5,
        "entry_price_usd": 100.0,
        "exit_price_usd": 105.0,
        "realized_pnl_gross_usd": 25.0,
        "realized_pnl_pct": 5.0,
        "headline": "ABC beats quarterly revenue estimates",
        "impact_score": 9,
        "news_publishers": ["reuters.com", "cnbc.com"],
        "primary_sources": ["https://www.sec.gov/Archives/example"],
        "source_urls": ["https://www.reuters.com/example"],
        "technical_confirmation": {
            "spread_pct": 0.1,
            "vwap_usd": 99.5,
            "last_close_usd": 101.0,
            "average_dollar_volume_usd": 50_000_000,
            "recent_volume_ratio": 1.2,
        },
        "protective_trailing_stop_verified": True,
    }])
    scenes = build_story(brief)
    kinds = [scene["kind"] for scene in scenes]
    assert "catalyst" in kinds
    assert "logic" in kinds
    assert "execution" in kinds
    assert "result" in kinds
    result = next(scene for scene in scenes if scene["kind"] == "result")
    account = next(scene for scene in scenes if scene["kind"] == "account")
    assert result["metric"] == "+$25.00"
    assert "realised gross result" in result["speech"]
    assert account["metric"] == "$900.00"
    assert account["submetric"] == "$1,100.00"
    assert "AISCALPER only" in account["speech"]
    assert sum(len(scene["speech"].split()) for scene in scenes) <= 220


def test_open_trade_story_never_calls_unrealized_pnl_realized():
    brief = make_brief([{
        "status": "OPEN",
        "symbol": "ABC",
        "direction": "long",
        "quantity": 5,
        "entry_price_usd": 100.0,
        "mark_price_usd": 103.0,
        "unrealized_pnl_usd": 15.0,
        "unrealized_pnl_pct": 0.03,
        "headline": "ABC beats quarterly revenue estimates",
        "impact_score": 9,
        "news_publishers": ["reuters.com", "cnbc.com"],
        "primary_sources": ["https://www.sec.gov/Archives/example"],
        "source_urls": ["https://www.reuters.com/example"],
        "technical_confirmation": {"spread_pct": 0.1, "vwap_usd": 99.5, "last_close_usd": 101.0, "recent_volume_ratio": 1.2},
        "protective_trailing_stop_verified": True,
    }])
    result = next(scene for scene in build_story(brief) if scene["kind"] == "result")
    assert result["metric"] == "+$15.00"
    assert "still open" in result["speech"]
    assert "not a realised profit or loss" in result["speech"]


def test_no_trade_story_says_no_forced_entry_and_does_not_invent_a_pnl():
    brief = make_brief([])
    scenes = build_story(brief)
    assert any("NO FORCED TRADES" in scene["title"] for scene in scenes)
    assert any("no new entry was filled" in scene["speech"] for scene in scenes)
    assert not any(scene.get("trade_status") for scene in scenes)


def test_rejects_live_or_unreconciled_account():
    brief = make_brief([])
    brief["paper_only"] = False
    with pytest.raises(HoldError):
        validate_brief(brief)
    brief["paper_only"] = True
    brief["publication_eligible"] = False
    with pytest.raises(HoldError):
        validate_brief(brief)


def test_caption_chunks_are_limited_to_two_readable_lines():
    chunks = caption_chunks("This narration explains the exact catalyst and then the technical entry confirmation before the position result is shown on screen.")
    assert len(chunks) >= 2
    assert all(len(chunk.splitlines()) <= 2 for chunk in chunks)
    assert all(all(len(line) <= 36 for line in chunk.splitlines()) for chunk in chunks)
    reconstructed = " ".join(" ".join(chunk.splitlines()) for chunk in chunks)
    assert reconstructed == " ".join("This narration explains the exact catalyst and then the technical entry confirmation before the position result is shown on screen.".split())



def test_research_candidate_is_clearly_not_a_trade_and_sources_are_preserved():
    brief = make_brief([])
    brief["candidates"] = [{
        "symbol": "ABC",
        "direction": "long",
        "impact_score": 9,
        "headline": "ABC receives a material regulatory approval",
        "news_publishers": ["reuters.com", "cnbc.com"],
        "primary_sources": ["https://www.sec.gov/example"],
        "source_urls": ["https://www.reuters.com/example"],
    }]
    scenes = build_story(brief)
    candidate = next(scene for scene in scenes if scene.get("score") == 9)
    assert candidate["title"] == "RESEARCH CANDIDATE • NOT A TRADE"
    assert "not a trade signal" in candidate["speech"]
    assert any("no new paper fill" in scene["speech"] for scene in scenes)
    assert sum(len(scene["speech"].split()) for scene in scenes) <= 220



def test_caption_chunks_preserve_actual_newlines_and_all_words():
    source = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen"
    chunks = caption_chunks(source, width=18, max_lines=2)
    assert len(chunks) >= 2
    assert all(len(chunk.splitlines()) <= 2 for chunk in chunks)
    assert all(all(len(line) <= 18 for line in chunk.splitlines()) for chunk in chunks)
    assert " ".join(" ".join(chunk.splitlines()) for chunk in chunks) == source


def test_audio_qa_parses_ffmpeg_loudness_and_silence_metrics():
    log = """[Parsed_volumedetect_0] mean_volume: -18.4 dB
[Parsed_volumedetect_0] max_volume: -1.2 dB
[silencedetect] silence_duration: 0.21
[silencedetect] silence_duration: 0.55"""
    assert parse_audio_stats(log) == (-18.4, -1.2, 0.55)


def test_audio_qa_fails_closed_when_loudness_metrics_are_missing():
    with pytest.raises(HoldError):
        parse_audio_stats("FFmpeg completed but volume metrics were missing")



def test_visual_motion_gate_rejects_a_frozen_video():
    import numpy as np

    frozen = np.zeros((10, 8, 8, 3), dtype=np.uint8)
    with pytest.raises(HoldError):
        analyse_frame_motion(frozen)


def test_visual_motion_gate_accepts_a_moving_original_graphic():
    import numpy as np

    frames = np.zeros((10, 8, 8, 3), dtype=np.uint8)
    for index in range(10):
        frames[index, :, index % 8, :] = 255
    mean_delta, moving_fraction = analyse_frame_motion(frames)
    assert mean_delta > 0.4
    assert moving_fraction >= 0.60
