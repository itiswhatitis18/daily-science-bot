import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import analytics_feedback
import make_script
import make_video
import publish_all
import tg_bridge


class TestMrBotUpgrades(unittest.TestCase):
    def test_hook_archetype_no_consecutive_repeat(self):
        with patch.object(make_script, "_recent_hook_archetypes", return_value=["myth_buster", "visceral_pov"]):
            chosen = make_script.select_hook_archetype(12, {})
            self.assertNotEqual(chosen["id"], "visceral_pov")
            self.assertIn(chosen["id"], {a["id"] for a in make_script.HOOK_ARCHETYPES})

    def test_dynamic_runtime_sizing(self):
        punchy = make_script.select_runtime_profile("impossible_number", {})
        self.assertEqual(punchy["profile"], "punchy_shocker")
        self.assertEqual(punchy["duration_range"], "18-26s")
        self.assertEqual(punchy["beat_count"], 6)

        narrative = make_script.select_runtime_profile("micro_mystery", {})
        self.assertEqual(narrative["profile"], "narrative_mystery")
        self.assertEqual(narrative["duration_range"], "28-38s")
        self.assertEqual(narrative["beat_count"], 7)

    def test_ig_hard_5_hashtag_cap_and_language_purity(self):
        raw = {
            "yt_hook_body": "Hook line here.",
            "ig_hook_body": "Send this to your friend who still believes this myth.",
            "fb_hook_body": "Do you agree or disagree?",
            "researched_hashtags": [
                "#shorts", "#हिन्दी", "#विज्ञान", "#science", "#history",
                "#microwave", "#facts", "#curious", "#extra1", "#extra2",
            ],
            "ig_hashtags": ["#shorts", "#हिन्दी", "#science", "#history", "#microwave", "#facts", "#curious", "#mrbot"],
        }
        res = make_script.format_platform_captions(raw, "en", "English")
        self.assertEqual(len(res["ig_hashtags"]), 5)
        self.assertNotIn("#shorts", [t.lower() for t in res["ig_hashtags"]])
        self.assertNotIn("#हिन्दी", res["ig_hashtags"])
        self.assertNotIn("Related searches:", res["ig_caption"])
        self.assertNotIn("#shorts", [t.lower() for t in res["fb_hashtags"]])

    def test_no_static_photos_first_6s(self):
        beats = [
            {"narration": "Beat 0", "use_wiki_photo": True, "stock_query": "lab"},
            {"narration": "Beat 1", "use_wiki_photo": True, "stock_query": "oven"},
            {"narration": "Beat 2", "use_wiki_photo": True, "stock_query": "magnetron"},
        ]
        norm = make_script._normalize_beats(beats, "Microwave")
        self.assertFalse(norm[0]["use_wiki_photo"])
        self.assertFalse(norm[1]["use_wiki_photo"])
        self.assertTrue(norm[2]["use_wiki_photo"])

    def test_cjk_unit_counting(self):
        ja_txt = "お湯を注いでたった二分で完成するインスタントラーメンの歴史"
        self.assertGreaterEqual(make_script.count_narration_units(ja_txt, "ja"), 8)
        self.assertEqual(make_script.count_narration_units("One two three four five", "en"), 5)

    def test_beat_adaptive_prosody_and_wordboundary_ass(self):
        r_hook, p_hook = make_video._adjust_rate_and_pitch("+4%", "hook", False)
        r_rev, p_rev = make_video._adjust_rate_and_pitch("+4%", "reveal", True)
        self.assertEqual(r_hook, "+8%")
        self.assertEqual(p_hook, "+2Hz")
        self.assertEqual(r_rev, "+1%")

        with tempfile.TemporaryDirectory() as td:
            ass_p = Path(td) / "test.ass"
            timed_beats = [
                {
                    "narration": "Chocolate melted fast",
                    "start": 0.0,
                    "end": 1.6,
                    "duration": 1.6,
                    "overlay_pill": "1945",
                    "words": [
                        {"word": "Chocolate", "start": 0.05, "end": 0.55},
                        {"word": "melted", "start": 0.56, "end": 1.05},
                        {"word": "fast", "start": 1.06, "end": 1.50},
                    ],
                }
            ]
            make_video.build_ass_subtitles(timed_beats, ass_p, "en", pov_badge="LAB MELTDOWN", include_ass_pills=True)
            txt = ass_p.read_text(encoding="utf-8")
            self.assertIn("HookBanner", txt)
            self.assertIn("LAB MELTDOWN", txt)
            self.assertIn("PillCard", txt)
            self.assertIn("1945", txt)
            self.assertIn(r"{\c&H0019E6FF&\fscx108\fscy108}CHOCOLATE", txt)

    def test_sfx_pack_and_qa_gate_logic(self):
        with tempfile.TemporaryDirectory() as td:
            sfx_dir = Path(td) / "sfx"
            if shutil.which("ffmpeg"):
                pack = make_video.ensure_sfx_pack(sfx_dir)
                for p in pack.values():
                    self.assertTrue(p.exists() and p.stat().st_size > 1000)
            else:
                with patch.object(make_video, "run_cmd") as mock_cmd:
                    pack = make_video.ensure_sfx_pack(sfx_dir)
                    self.assertEqual(mock_cmd.call_count, 3)
                    self.assertEqual(set(pack.keys()), {"stinger", "whoosh", "pop"})

            fake_vid = Path(td) / "fake.mp4"
            fake_vid.write_bytes(b"0" * 200_000)
            with (
                patch.object(make_video, "get_duration", return_value=20.0),
                patch.object(
                    make_video,
                    "run_cmd",
                    side_effect=[
                        type("R", (), {"stderr": "mean_volume: -14.2 dB", "returncode": 0})(),
                        type("R", (), {"stderr": "black_start:1.0 black_end:1.8 black_duration:0.8", "returncode": 0})(),
                    ],
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    make_video.qa_verify_final_video(fake_vid, 20.0, "en", Path(td))
                self.assertIn("Black frames", str(ctx.exception))

    def test_publish_payload_and_trial_mapping(self):
        self.assertEqual(publish_all._normalize_ig_trial_strategy("AUTO"), "SS_PERFORMANCE")
        self.assertEqual(publish_all._normalize_ig_trial_strategy("MANUAL"), "MANUAL")

        p1 = publish_all._build_yt_payload({"yt_title": "Test", "yt_description": "Body"}, "en")
        self.assertNotIn("containsSyntheticMedia", p1["status"])

        p2 = publish_all._build_yt_payload(
            {"yt_title": "Test", "yt_description": "Body", "_contains_synthetic_media": True, "yt_related_video_id": "abc123"},
            "en",
        )
        self.assertTrue(p2["status"]["containsSyntheticMedia"])
        self.assertIn("https://youtube.com/shorts/abc123", p2["snippet"]["description"])

    def test_scorecard_and_algo_ranking(self):
        sc = tg_bridge.format_scorecard({
            "hook_archetype": "impossible_number",
            "actual_duration_sec": 22.4,
            "word_count": 58,
            "cta_type": "specific_recipient_identity",
            "qa_report": {"passed": True, "mean_volume_db": -14.1, "sfx_active": True, "sfx_cues": 5, "broll_match_score": 8.4, "word_sync_mode": "edge_word_boundary"},
        })
        self.assertIn("impossible_number", sc)
        self.assertIn("edge_word_boundary", sc)
        self.assertIn("8.4/10", sc)

        high_ret = analytics_feedback.compute_algo_score(
            {"views": 800, "engaged_views": 650, "avg_view_percentage": 108.0, "shares": 12, "likes": 40, "comments": 6},
            {"views": 500, "reach": 450, "shares": 14, "saved": 10, "sends_per_reach_pct": 3.11, "saves_per_reach_pct": 2.22},
            {},
        )
        low_ret = analytics_feedback.compute_algo_score(
            {"views": 1200, "engaged_views": 200, "avg_view_percentage": 42.0, "shares": 0, "likes": 3, "comments": 0},
            {},
            {},
        )
        self.assertGreater(high_ret, low_ret)


if __name__ == "__main__":
    unittest.main(verbosity=2)
