"""Comprehensive local unit tests for Mr.bot v3 (14 test suites, zero live API calls or state mutation)."""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import analytics_feedback
import make_script
import make_video
import mrbot_utils
import publish_all
import series_manager
import tg_bridge


class TestMrBotV3(unittest.TestCase):
    # 1. monthrange & Dec->Jan year rollover
    def test_01_monthrange_and_year_rollover(self):
        with patch.dict(os.environ, {"SERIES_LENGTH": ""}):
            self.assertEqual(series_manager.month_total_episodes("2027-01"), 31)
            self.assertEqual(series_manager.month_total_episodes("2027-02"), 28)
            self.assertEqual(series_manager.month_total_episodes("2028-02"), 29)
            self.assertEqual(series_manager.month_total_episodes("2027-04"), 30)
        self.assertEqual(series_manager.next_month_key("2027-12"), "2028-01")
        self.assertEqual(series_manager.next_month_key("2027-01"), "2027-02")

    # 2. Roles, badges, title tags, no-loop exception on FINALE
    def test_02_series_roles_badges_titles_and_finale_no_loop(self):
        self.assertEqual(series_manager.get_episode_role(1, 31), "START")
        self.assertEqual(series_manager.get_episode_role(16, 31), "TWIST")
        self.assertEqual(series_manager.get_episode_role(31, 31), "FINALE")
        self.assertEqual(series_manager.get_episode_role(14, 28), "TWIST")
        self.assertEqual(series_manager.get_episode_role(15, 29), "TWIST")
        self.assertEqual(series_manager.get_episode_role(15, 30), "TWIST")
        self.assertEqual(series_manager.get_episode_role(5, 31), "EPISODE")

        b_start = series_manager.get_episode_badge(1, 1, 31, "START")
        b_fin = series_manager.get_episode_badge(1, 31, 31, "FINALE")
        self.assertIn("START", b_start["pill"])
        self.assertIn("SEASON 1 PREMIERE", b_start["frame1"])
        self.assertIn("FINALE", b_fin["pill"])
        self.assertIn("END OF SEASON 1", b_fin["end_card"])

        self.assertTrue(series_manager.format_episode_title(1, 31, "START", "Hello").startswith("[Ep 1/31 | START]"))
        self.assertTrue(series_manager.format_episode_title(16, 31, "TWIST", "Boom").startswith("[Ep 16/31]"))
        self.assertTrue(series_manager.format_episode_title(31, 31, "FINALE", "End").startswith("[Ep 31/31 | FINALE]"))

        ep1 = series_manager.build_series_episode_payload("2027-01", 1, dry_run=True)
        ep31 = series_manager.build_series_episode_payload("2027-01", 31, dry_run=True)
        self.assertFalse(ep1["no_loop"])
        self.assertTrue(ep31["no_loop"])

    # 3. _pending_continuity never mutates series_state.json before publish
    def test_03_pending_continuity_does_not_mutate_state_before_publish(self):
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "series_state.json"
            init_state = {
                "season_number": 1,
                "month_key": "2027-01",
                "total_episodes": 31,
                "current_episode": 1,
                "last_published_episode": 0,
                "story_so_far": "",
                "open_clues": [],
                "last_ending_line": "",
                "next_season_teaser": "",
            }
            st_path.write_text(json.dumps(init_state), encoding="utf-8")
            before = st_path.read_text(encoding="utf-8")

            draft = series_manager.build_series_episode_payload("2027-01", 1, state=init_state, dry_run=True)
            self.assertIn("_pending_continuity", draft)
            self.assertEqual(st_path.read_text(encoding="utf-8"), before)

            # Commit only on publish
            updated = series_manager.commit_episode_continuity(draft, state_path=st_path)
            self.assertEqual(updated["last_published_episode"], 1)
            self.assertEqual(updated["current_episode"], 2)
            self.assertNotEqual(st_path.read_text(encoding="utf-8"), before)

    # 4. Rolling-24h cap guard: blocks burst (<22h), defers oldest >=22h, counts mixed, ignores IG-only ab tests
    def test_04_rolling_24h_yt_cap_guard(self):
        now_dt = datetime.datetime(2027, 1, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            od = Path(td)
            # 3 uploads: oldest 23h ago (>=22h -> defer), plus IG-only ab test (must be ignored)
            (od / "day15_en.json").write_text(json.dumps({
                "yt_video_id": "y1", "_published_at": (now_dt - datetime.timedelta(hours=23)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }), encoding="utf-8")
            (od / "sci_day16_en.json").write_text(json.dumps({
                "yt_video_id": "y2", "_published_at": (now_dt - datetime.timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }), encoding="utf-8")
            (od / "series_2027-01_ep01_en.json").write_text(json.dumps({
                "yt_video_id": "y3", "_published_at": (now_dt - datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }), encoding="utf-8")
            # IG-only trial reel (no yt_video_id)
            (od / "sci_day16_ja.json").write_text(json.dumps({
                "ig_trial_media_id": "ig_trial_1", "_published_at": (now_dt - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }), encoding="utf-8")

            res_defer = publish_all.check_rolling_24h_yt_cap(od, account_scope="primary", now_dt=now_dt)
            self.assertEqual(res_defer["count"], 3)
            self.assertFalse(res_defer["allowed"])
            self.assertEqual(res_defer["status"], "defer")

            # Change oldest to 10h ago (<22h -> hard block)
            (od / "day15_en.json").write_text(json.dumps({
                "yt_video_id": "y1", "_published_at": (now_dt - datetime.timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }), encoding="utf-8")
            res_block = publish_all.check_rolling_24h_yt_cap(od, account_scope="primary", now_dt=now_dt)
            self.assertEqual(res_block["status"], "block")
            self.assertFalse(res_block["allowed"])

            # Separate account scope (SERIES_) is unaffected
            res_other = publish_all.check_rolling_24h_yt_cap(od, account_scope="series", now_dt=now_dt)
            self.assertTrue(res_other["allowed"])

    # 5. Per-platform idempotency: YT ID saved + IG failed -> retry skips YT
    def test_05_per_platform_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            od = Path(td)
            meta = od / "sci_day16_en.json"
            mp4 = od / "sci_day16_en.mp4"
            mp4.write_bytes(b"0" * 60_000)
            meta.write_text(json.dumps({
                "day": 16, "lang": "en", "yt_title": "Test",
                "yt_video_id": "already_yt", "yt_url": "https://youtube.com/shorts/already_yt",
                "fb_reel_id": "already_fb", "fb_video_id": "already_fb",
            }), encoding="utf-8")

            with (
                patch.object(publish_all, "publish_youtube") as mock_yt,
                patch.object(publish_all, "publish_facebook_reel") as mock_fb,
                patch.object(publish_all, "publish_instagram_reel", return_value="new_ig") as mock_ig,
                patch.object(publish_all, "_tg"),
                patch.object(publish_all.time, "sleep"),
            ):
                publish_all._publish_one(meta, mp4, "Day 16", 16, "en", force=False, dry_run=False, out_dir=od)
                mock_yt.assert_not_called()
                mock_fb.assert_not_called()
                mock_ig.assert_called_once()
                saved = json.loads(meta.read_text(encoding="utf-8"))
                self.assertEqual(saved["ig_media_id"], "new_ig")
                self.assertTrue(saved["_published"])

    # 6. Slot-aware pending_queue isolation + prefix routing + 35 13 retry safety
    def test_06_slot_aware_pending_queue_and_retry_safety(self):
        state = {
            "last_update_id": 0,
            "pending_queue": {
                "sci_day16_en": {
                    "slot": "science_morning", "item_id": "sci_day16_en",
                    "preview_sent_at": "2027-01-01T03:05:00Z", "status": "pending",
                },
                "series_2027-01_ep01_en": {
                    "slot": "night_series", "item_id": "series_2027-01_ep01_en",
                    "preview_sent_at": "2027-01-01T13:05:00Z", "status": "pending",
                },
            },
        }
        # Bare command picks most recent
        self.assertEqual(tg_bridge.select_pending_entry(state)["item_id"], "series_2027-01_ep01_en")
        # Prefix routing
        self.assertEqual(tg_bridge.parse_tg_command("ok sci"), ("ok", "sci"))
        self.assertEqual(tg_bridge.parse_tg_command("ok ep"), ("ok", "ep"))
        self.assertEqual(tg_bridge.parse_tg_command("alt ep"), ("alt", "ep"))
        self.assertEqual(tg_bridge.parse_tg_command("ab ep"), ("ab", "ep"))
        self.assertEqual(tg_bridge.select_pending_entry(state, target_hint="sci")["item_id"], "sci_day16_en")
        self.assertEqual(tg_bridge.select_pending_entry(state, target_hint="ep")["item_id"], "series_2027-01_ep01_en")

        # 35 13 retry skips ONLY when preview_sent_at exists in pending_queue
        self.assertTrue(tg_bridge._has_series_preview_today(state, "2027-01-01"))
        state_no_sent = {"pending_queue": {"series_2027-01_ep01_en": {"slot": "night_series", "preview_sent_at": ""}}}
        self.assertFalse(tg_bridge._has_series_preview_today(state_no_sent, "2027-01-01"))

    # 7. Science numbering + analytics cohort separation + 5% floor & 4-day cooldown
    def test_07_science_numbering_and_cohort_separation(self):
        with tempfile.TemporaryDirectory() as td:
            od = Path(td)
            (od / "day15_en.json").write_text(json.dumps({"day": 15, "_generated_date": "2026-12-20"}), encoding="utf-8")
            self.assertEqual(mrbot_utils.next_science_day(od, today_str="2027-01-01"), 16)
            # Midday reuses today's sci_day16
            (od / "sci_day16_en.json").write_text(json.dumps({"day": 16, "_generated_date": "2027-01-01"}), encoding="utf-8")
            self.assertEqual(mrbot_utils.find_today_science_day(od, today_str="2027-01-01"), 16)
            self.assertEqual(mrbot_utils.next_science_day(od, today_str="2027-01-01"), 16)

        pool = [
            {"cohort": "science", "lang": "ja", "total_views": 950, "algo_score": 800, "hook_archetype": "myth_buster", "runtime_bucket": "18-26s", "topic_cluster": "everyday_invention", "instagram": {}},
            {"cohort": "series", "lang": "hi", "total_views": 99999, "algo_score": 50000, "hook_archetype": "visceral_pov", "runtime_bucket": "28-38s", "topic_cluster": "mystery", "instagram": {}},
        ]
        weights_out = analytics_feedback._derive_cohort_weights(pool)
        self.assertIn("ja", weights_out["science_language_performance"])
        self.assertNotIn("hi", weights_out["science_language_performance"])

        rw = make_script.compute_regional_language_weights(
            {"science_language_performance": {"ja": {"avg_views": 950}}},
            recent_langs=["te"],
            min_floor=0.05,
        )
        self.assertNotIn("te", rw)
        self.assertGreaterEqual(min(rw.values()), 0.05)

    # 8. Per-segment blackdetect auto-swap yields valid non-black yuv420p segment
    def test_08_per_segment_blackdetect_auto_swap(self):
        with tempfile.TemporaryDirectory() as td:
            seg = Path(td) / "seg_0.mp4"
            seg.write_bytes(b"x" * 20_000)
            with (
                patch.object(make_video, "verify_segment_clip", side_effect=[(False, "black frames 0-1.2s"), (True, "ok")]),
                patch.object(make_video, "fetch_stock_portrait_video", return_value=(True, 8.2)),
                patch.object(make_video, "normalize_video_to_portrait") as mock_norm,
            ):
                out = make_video._ensure_non_black_segment(
                    seg, 2.5, 0, None, "standard", 0.0, [], 0.002,
                    alt_query="glowing lab", shared_dir=Path(td), used_stock_ids=set(), narration="Test",
                )
                self.assertEqual(out, seg)
                mock_norm.assert_called_once()

    # 9. edge_tts.Communicate receives boundary="WordBoundary"
    def test_09_edge_tts_receives_word_boundary(self):
        captured = {}

        class FakeComm:
            def __init__(self, text, voice, **kwargs):
                captured["kwargs"] = kwargs

            async def stream(self):
                yield {"type": "audio", "data": b"A" * 2000}
                yield {"type": "WordBoundary", "offset": 1000000, "duration": 2000000, "text": "Hello"}

        fake_mod = MagicMock()
        fake_mod.Communicate = FakeComm
        with tempfile.TemporaryDirectory() as td, patch.dict("sys.modules", {"edge_tts": fake_mod}):
            out_mp3 = Path(td) / "b.mp3"
            events = asyncio.run(make_video._synth_edge_tts_with_boundaries("Hello", out_mp3, "en-US-AndrewNeural", "+0%", "+0Hz"))
            self.assertEqual(captured["kwargs"].get("boundary"), "WordBoundary")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["word"], "Hello")

    # 10. Canonical scorecard formatting; no parse_mode; underscores/regional tags safe
    def test_10_canonical_scorecard_and_no_parse_mode(self):
        sc = tg_bridge.format_scorecard({
            "hook_archetype": "impossible_number",
            "runtime_s": 22.4,
            "qa_status": "PASS",
            "mean_db": -14.1,
            "sfx_cues": 5,
            "broll_score": 8.4,
            "sync_mode": "edge_word_boundary",
            "cta_type": "specific_recipient_identity",
        })
        self.assertIn("impossible_number", sc)
        self.assertIn("22.40s", sc)
        self.assertIn("PASS (-14.1dB)", sc)
        self.assertIn("5 cues", sc)
        self.assertIn("8.4/10", sc)
        self.assertIn("edge_word_boundary", sc)

        # Legacy qa_report fallback still works
        sc_leg = tg_bridge.format_scorecard({
            "qa_report": {"passed": True, "duration_sec": 20.0, "mean_volume_db": -16.2, "sfx_cues": 4, "broll_match_score": 7.5, "word_sync_mode": "edge_word_boundary"},
        })
        self.assertIn("20.00s", sc_leg)
        self.assertIn("7.5/10", sc_leg)

        # Verify send_message sends NO parse_mode
        with patch("requests.post") as mock_post, patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            mock_post.return_value.ok = True
            tg_bridge.send_message("day16_ja_test #雑学")
            sent_data = mock_post.call_args.kwargs["data"]
            self.assertNotIn("parse_mode", sent_data)

    # 11. Deprecated Gemini model strings absent + gemini-3.5-flash-lite config omits all 5 sampling params
    def test_11_no_deprecated_gemini_models_and_safe_35_config(self):
        banned = [
            "gemini-" + "2.5-flash-lite",
            "gemini-" + "2.5-flash",
            "gemini-" + "2.0-flash",
            "gemini-" + "1.5-flash",
            "gemini-" + "3-flash-preview",
        ]
        root = Path(__file__).resolve().parent
        scan_files = [
            p for p in root.glob("*.py")
            if p.name not in {"test_mrbot.py", "common.py"}
        ] + [root / ".github" / "workflows" / "daily_pipeline.yml"]
        for f in scan_files:
            if not f.exists():
                continue
            txt = f.read_text(encoding="utf-8")
            for b in banned:
                self.assertNotIn(b, txt, msg=f"Deprecated model '{b}' found in {f.name}")

        cfg = mrbot_utils.build_gemini_config("gemini-3.5-flash-lite", temperature=0.7)
        for bad_param in ("frequency_penalty", "presence_penalty", "temperature", "top_p", "top_k"):
            self.assertNotIn(bad_param, cfg)

    # 12. Script validator rejects mid-sentence ending, banned openers, cta mismatch, wrong word bucket & Wiki contradiction
    def test_12_script_validator_and_wiki_contradiction(self):
        wiki = (
            "In 1919, William E. Corbin, Henry Chase, and Harold Titus developed Nibroc Paper Towels at Brown Company. "
            "Scott Paper Company introduced kitchen rolls in 1931."
        )
        bad_script = {
            "yt_title": "Paper Towel Secret",
            "cta_type": "opinion_split_debate",
            "yt_description": "A short summary with no question.",
            "ig_caption": "Caption.",
            "fb_caption": "Caption.",
            "beats": [
                {"narration": "Did you know Scott Paper invented Nibroc towels in 1925?"},
                {"narration": "And that is why you should wonder about the history behind"},
            ],
        }
        errs = make_script.validate_script(
            bad_script, wiki, "en", {"min_words": 48, "max_words": 75}
        )
        joined = " | ".join(errs)
        self.assertIn("Banned opener", joined)
        self.assertIn("Word count", joined)
        self.assertIn("mid-sentence", joined)
        self.assertIn("opinion_split_debate", joined)
        self.assertTrue("Attribution conflict" in joined or "Year 1925" in joined)

    # 13. Missing-voice guard: silencedetect rejects 2s mute gap even when mean_volume is -17 dB
    def test_13_silencedetect_rejects_mute_gap(self):
        with tempfile.TemporaryDirectory() as td:
            fake_vid = Path(td) / "fake.mp4"
            fake_vid.write_bytes(b"0" * 200_000)
            with (
                patch.object(make_video, "get_duration", return_value=20.0),
                patch.object(
                    make_video,
                    "run_cmd",
                    side_effect=[
                        type("R", (), {"stderr": "mean_volume: -17.0 dB", "returncode": 0})(),
                        type("R", (), {"stderr": "silence_start: 5.0 silence_end: 7.0 silence_duration: 2.0", "returncode": 0})(),
                    ],
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    make_video.qa_verify_final_video(fake_vid, 20.0, "en", Path(td))
                self.assertIn("silence gap", str(ctx.exception).lower())

    # 14. Workflow 2-job check/heavy, exact 12 crons, artifact reuse, safe DRY_SLOT, conditional series commit, lip-sync hysteresis
    def test_14_workflow_contract_and_lipsync_hysteresis(self):
        wf = (Path(__file__).resolve().parent / ".github" / "workflows" / "daily_pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("actions: read", wf)
        self.assertIn("check:", wf)
        self.assertIn("heavy:", wf)
        self.assertIn("upload-artifact@v4", wf)
        self.assertIn("compgen -G 'series/*.json'", wf)
        self.assertNotIn("*/15", wf)
        self.assertNotIn("*/30", wf)
        self.assertIn("DRY_SLOT=", wf)

        import re as _re
        crons = _re.findall(r"cron:\s*'([^']+)'", wf)
        self.assertEqual(len(crons), 12)

        # Lip-sync hysteresis prevents single-frame chatter
        rms = [0.01, 0.12, 0.01, 0.11, 0.10, 0.10, 0.02, 0.01, 0.01]
        states = make_video.compute_lipsync_states(rms, window_ms=80, open_thresh=0.08, close_thresh=0.04, min_hold_ms=130)
        self.assertEqual(len(states), len(rms))
        # After opening at index 1, must hold open at least 2 steps (160ms >= 130ms) even if rms dips at index 2
        self.assertTrue(states[1])
        self.assertTrue(states[2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
