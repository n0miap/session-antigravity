import json
import os
import pathlib
import sys
import tempfile
import unittest

ANALYZER_DIR = pathlib.Path(__file__).resolve().parent.parent / "sidecars" / "pulse"
sys.path.insert(0, str(ANALYZER_DIR))

import session_analyzer as sa  # noqa: E402


SAMPLE_GUARDRAILS = {
    "projects": {
        "hub_fw": {
            "label": "Hub Firmware",
            "match": ["/hub-fw/", "projects/hub-fw"],
            "build_exts": [".h", ".hpp", ".c", ".cpp", ".ino", ".ini"],
            "build_tool": "pio",
            "build_check_id": "pio_hub",
            "build_title": "Build PlatformIO (hub-fw)",
        },
        "node_fw": {
            "label": "Node Firmware",
            "match": ["node-fw", "node_fw"],
            "build_exts": [".h", ".hpp", ".c", ".cpp", ".ino", ".ini"],
            "build_tool": "pio",
            "build_check_id": "pio_node",
            "build_title": "Build PlatformIO (node-fw)",
        },
        "web_pwa": {
            "label": "Web PWA",
            "match": ["web-pwa", "web_pwa"],
            "asset_exts": [".js", ".html", ".htm", ".css", ".mjs", ".json"],
        },
    },
    "study_badge": {
        "id": "study_notes",
        "label": "Study Notes",
        "exts": [".md", ".asc", ".m", ".v", ".sv", ".slx", ".cir", ".lib", ".pdf"],
        "keywords": ["obsidian"],
    },
    "sync_pairs": [
        {
            "id": "protocol_sync",
            "title": "Protocol Sync (Protocol.h)",
            "left_project": "hub_fw",
            "left_files": ["protocol.h"],
            "right_project": "node_fw",
            "right_files": ["protocol.h"],
        },
        {
            "id": "web_fw_sync",
            "title": "Contract Web ↔ Firmware",
            "left_project": "hub_fw",
            "left_files": ["webdashboard.h"],
            "right_project": "web_pwa",
            "right_files": ["device.js"],
        },
    ],
    "version_bump_rules": [
        {
            "id": "pwa_sw_bump",
            "title": "PWA Cache Bust (sw.js)",
            "project": "web_pwa",
            "watch_exts": [".js", ".html", ".htm", ".css", ".mjs", ".json"],
            "bump_file": "sw.js",
        }
    ],
}


class SessionPulseTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.get(sa.GUARDRAILS_ENV)
        gf = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(SAMPLE_GUARDRAILS, gf, ensure_ascii=False)
        gf.close()
        self.guardrails_file = pathlib.Path(gf.name)
        os.environ[sa.GUARDRAILS_ENV] = str(self.guardrails_file)
        self.addCleanup(self._cleanup_guardrails)

    def _cleanup_guardrails(self):
        if self._old_env is None:
            os.environ.pop(sa.GUARDRAILS_ENV, None)
        else:
            os.environ[sa.GUARDRAILS_ENV] = self._old_env
        self.guardrails_file.unlink(missing_ok=True)

    def _write_transcript(self, lines: list[dict]) -> pathlib.Path:
        tf = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        self.addCleanup(lambda: pathlib.Path(tf.name).unlink(missing_ok=True))
        for item in lines:
            tf.write(json.dumps(item, ensure_ascii=False) + "\n")
        tf.close()
        return pathlib.Path(tf.name)

    def test_multi_step_non_monetary_metrics(self):
        tp = self._write_transcript([
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-05T10:00:00+07:00",
                "content": "<USER_REQUEST>Analyze RC filter notes</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:08+07:00",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 12_000,
                "cache_read_tokens": 0,
                "output_tokens": 1_000,
                "tool_calls": [{"name": "read_file", "args": {"Path": "C:/workspace/notes/rc_filter.md"}}],
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:14+07:00",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 3_000,
                "cache_read_tokens": 15_000,
                "output_tokens": 500,
            },
        ])
        rep = sa.analyze_transcript(tp, "11111111-1111-1111-1111-111111111111")

        raw_dump = json.dumps(rep)
        self.assertNotIn("total_cost", raw_dump)
        self.assertNotIn("usd_to_vnd", raw_dump)

        t = rep["totals"]
        self.assertEqual(t["burn_tokens"], 21_000)
        self.assertEqual(t["uncached_input_tokens"], 15_000)
        self.assertEqual(t["cached_tokens"], 15_000)
        self.assertEqual(t["output_tokens"], 1_500)
        self.assertEqual(t["cache_hit_pct"], 50.0)
        self.assertEqual(t["peak_context"], 18_000)
        self.assertEqual(rep["steps"][1]["delta_context"], 6_000)
        self.assertEqual(rep["radar"]["avg_step_ms"], 7000)
        self.assertEqual(rep["health"]["state"], "fresh")
        self.assertEqual(rep["health"]["score"], 100)

    def test_health_states_ok_compact_new(self):
        ok_lines = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": "<USER_REQUEST>Code</USER_REQUEST>"}
        ]
        for i in range(1, 7):
            ok_lines.append({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-12-05T10:00:{i*5:02d}Z",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 2_000,
                "cache_read_tokens": 58_000,
                "output_tokens": 400,
            })
        rep_ok = sa.analyze_transcript(self._write_transcript(ok_lines), "22222222-2222-2222-2222-222222222222")
        self.assertEqual(rep_ok["health"]["state"], "ok")
        self.assertGreaterEqual(rep_ok["health"]["score"], 60)

        cmp_lines = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": "<USER_REQUEST>Debug</USER_REQUEST>"}
        ]
        for i in range(1, 7):
            cmp_lines.append({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-12-05T10:00:{i*8:02d}Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 12_000,
                "cache_read_tokens": 148_000,
                "output_tokens": 800,
            })
        rep_cmp = sa.analyze_transcript(self._write_transcript(cmp_lines), "33333333-3333-3333-3333-333333333333")
        self.assertIn(rep_cmp["health"]["state"], ("compact", "new"))
        self.assertLess(rep_cmp["health"]["score"], 60)

        new_lines = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": "<USER_REQUEST>Big</USER_REQUEST>"}
        ]
        for i in range(1, 7):
            new_lines.append({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-12-05T10:{i:02d}:00Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 250_000,
                "cache_read_tokens": 10_000,
                "output_tokens": 2_000,
            })
        rep_new = sa.analyze_transcript(self._write_transcript(new_lines), "44444444-4444-4444-4444-444444444444")
        self.assertEqual(rep_new["health"]["state"], "new")
        self.assertLess(rep_new["health"]["score"], 35)
        self.assertGreaterEqual(rep_new["radar"]["cache_drop_count"], 4)

    def test_media_after_warn_and_model_switch_attribution(self):
        tp = self._write_transcript([
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-05T10:00:00Z",
                "content": "<USER_REQUEST>Inspect schematic</USER_REQUEST>",
                "media": [{"mime_type": "image/png", "uri": "a.png"}, {"mime_type": "image/jpeg", "uri": "b.jpg"}],
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:10Z",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 160_000,
                "cache_read_tokens": 0,
                "output_tokens": 500,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:25Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 165_000,
                "cache_read_tokens": 10_000,
                "output_tokens": 600,
                "tool_calls": [{"name": "read_file", "args": {"Path": "C:/study/lecture.pdf"}}],
            },
        ])
        rep = sa.analyze_transcript(tp, "55555555-5555-5555-5555-555555555555")
        r = rep["radar"]
        self.assertEqual(r["media_item_count"], 3)
        self.assertEqual(r["media_after_warn"], 3)
        self.assertEqual(r["model_switch_count"], 1)
        self.assertEqual(r["cache_drop_count"], 1)
        self.assertEqual(rep["steps"][1]["cache_drop_cause"], "model_switch")

    def test_config_driven_guardrails_sync_and_bump(self):
        partial_tp = self._write_transcript([
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": r"C:\projects\hub-fw\src\Protocol.h"}},
                    {"name": "edit_file", "args": {"Path": r"C:\projects\web-pwa\js\device.js"}},
                ],
            }
        ])
        rep_p = sa.analyze_transcript(partial_tp, "66666666-6666-6666-6666-666666666666")
        checks_p = {c["id"]: c["status"] for c in rep_p["guardrails"]["checks"]}
        self.assertEqual(checks_p["protocol_sync"], "warn")
        self.assertEqual(checks_p["web_fw_sync"], "warn")
        self.assertEqual(checks_p["pwa_sw_bump"], "warn")
        self.assertEqual(checks_p["pio_hub"], "warn")

        full_tp = self._write_transcript([
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {
                        "name": "mcp_agy-fast_fast_apply_edits",
                        "args": {
                            "cwd": '"C:\\projects\\hub-fw"',
                            "edits": json.dumps([
                                {"path": "src/Protocol.h", "hunks": []},
                                {"path": "src/WebDashboard.h", "hunks": []},
                            ]),
                        },
                    },
                    {"name": "edit_file", "args": {"Path": r"C:\projects\node-fw\include\Protocol.h"}},
                    {"name": "edit_file", "args": {"Path": r"C:\projects\web-pwa\js\device.js"}},
                ],
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": r"C:\projects\web-pwa\sw.js"}},
                ],
            },
        ])
        rep_f = sa.analyze_transcript(full_tp, "77777777-7777-7777-7777-777777777777")
        checks_f = {c["id"]: c["status"] for c in rep_f["guardrails"]["checks"]}
        self.assertEqual(checks_f["protocol_sync"], "ok")
        self.assertEqual(checks_f["web_fw_sync"], "ok")
        self.assertEqual(checks_f["pwa_sw_bump"], "ok")
        self.assertEqual(rep_f["guardrails"]["project_labels"]["hub_fw"], "Hub Firmware")

    def test_guardrails_background_pio_normal_and_truncated_and_reedit(self):
        tp = self._write_transcript([
            {
                "step_index": 10,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": r"C:\projects\hub-fw\src\Config.h"}},
                ],
            },
            {
                "step_index": 11,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": r'pio.exe run -d "C:\projects\hub-fw"'}},
                    {"name": "run_command", "args": {"CommandLine": r'pio.exe run -d "C:\projects\node-fw"'}},
                ],
            },
            {
                "step_index": 12,
                "type": "GENERIC",
                "content": 'Tool is running as a background task with task id: abc/task-1\nTask Description: pio.exe run -d "C:\\projects\\hub-fw"',
            },
            {
                "step_index": 13,
                "type": "GENERIC",
                "content": 'Tool is running as a background task with task id: abc/task-2\nTask Description: pio.exe run -d "C:\\projects\\node-fw"',
            },
            {
                "step_index": 14,
                "type": "SYSTEM_MESSAGE",
                "content": 'Task id "abc/task-1" finished with result:\nThe tool\'s output was truncated...\n=== [SUCCESS] Took 45.2s ===',
            },
            {
                "step_index": 15,
                "type": "SYSTEM_MESSAGE",
                "content": 'Task id "abc/task-2" finished with result:\nCommand exited with code 1.\n\nERROR',
            },
        ])
        rep = sa.analyze_transcript(tp, "88888888-8888-8888-8888-888888888888")
        checks = {c["id"]: c["status"] for c in rep["guardrails"]["checks"]}
        self.assertEqual(checks["pio_hub"], "ok")
        self.assertEqual(checks["pio_node"], "fail")

        # Edit hub_fw again at step 20 -> pio_hub returns to warn
        existing = [json.loads(l) for l in tp.read_text(encoding="utf-8").splitlines() if l.strip()]
        tp2 = self._write_transcript([
            *existing,
            {
                "step_index": 20,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": r"C:\projects\hub-fw\src\main.cpp"}},
                ],
            },
        ])
        rep2 = sa.analyze_transcript(tp2, "88888888-8888-8888-8888-888888888888")
        checks2 = {c["id"]: c["status"] for c in rep2["guardrails"]["checks"]}
        self.assertEqual(checks2["pio_hub"], "warn")

    def test_missing_guardrails_config_graceful_empty(self):
        os.environ[sa.GUARDRAILS_ENV] = str(self.guardrails_file.parent / "does-not-exist.json")
        tp = self._write_transcript([
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 5000,
                "output_tokens": 200,
                "tool_calls": [{"name": "edit_file", "args": {"Path": r"C:\projects\hub-fw\src\Protocol.h"}}],
            }
        ])
        rep = sa.analyze_transcript(tp, "99999999-9999-9999-9999-999999999999")
        self.assertEqual(rep["guardrails"]["active_projects"], [])
        self.assertFalse(rep["guardrails"]["has_ecosystem"])
        self.assertEqual(rep["guardrails"]["checks"], [])
        self.assertEqual(rep["guardrails"]["project_labels"], {})

    def test_model_comparison_enrichment(self):
        tp = self._write_transcript([
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-05T10:00:00Z",
                "content": "<USER_REQUEST>Compare models</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:05Z",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 45_000,
                "output_tokens": 500,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:25Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 50_000,
                "cache_read_tokens": 5_000,
                "output_tokens": 1_000,
            },
        ])
        rep = sa.analyze_transcript(tp, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        by_m = {m["model"]: m for m in rep["models"]}
        self.assertEqual(by_m["gemini-4-hydrogen-high"]["cache_drop_count"], 0)
        self.assertEqual(by_m["gemini-4-hydrogen-high"]["avg_duration_ms"], 5000)
        self.assertEqual(by_m["gemini-4-hydrogen-high"]["max_duration_ms"], 5000)
        self.assertEqual(by_m["gemini-4-hydrogen-high"]["avg_context"], 50_000)
        self.assertEqual(by_m["gemini-4-neon-high"]["cache_drop_count"], 1)
        self.assertEqual(by_m["gemini-4-neon-high"]["max_duration_ms"], 20_000)
        self.assertAlmostEqual(
            by_m["gemini-4-hydrogen-high"]["burn_share_pct"] + by_m["gemini-4-neon-high"]["burn_share_pct"],
            100.0,
            places=0,
        )
        cmp_info = rep["model_comparison"]
        self.assertIsNotNone(cmp_info)
        self.assertEqual(cmp_info["fastest_model"], "gemini-4-hydrogen-high")
        self.assertEqual(cmp_info["best_cache_model"], "gemini-4-hydrogen-high")
        self.assertEqual(cmp_info["most_drops_model"], "gemini-4-neon-high")

    def test_efficiency_redundant_reads_edit_retries_and_media_steps(self):
        tp = self._write_transcript([
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 10_000,
                "output_tokens": 100,
                "tool_calls": [
                    # Distinct ranged slices of main.cpp -> NOT redundant
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\src\main.cpp", "StartLine": 1, "EndLine": 200}},
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\src\main.cpp", "StartLine": 201, "EndLine": 400}},
                    # Duplicate full reads of Config.h -> redundant
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\src\Config.h"}},
                ],
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 160_000,
                "output_tokens": 100,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\src\Config.h"}},
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\src\Config.h"}},
                    {"name": "read_file", "args": {"Path": r"C:\projects\hub-fw\docs\diagram.png"}},
                ],
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "ERROR",
                "error": "target content not found in the file; the Target must exactly match existing file text",
            },
        ])
        rep = sa.analyze_transcript(tp, "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        eff = rep["efficiency"]
        self.assertEqual(eff["redundant_read_total"], 2)
        self.assertEqual(len(eff["redundant_reads"]), 1)
        self.assertEqual(eff["redundant_reads"][0]["file"], "Config.h")
        self.assertEqual(eff["redundant_reads"][0]["count"], 3)
        self.assertEqual(eff["media_high_ctx_steps"], [2])
        self.assertEqual(eff["edit_retry_count"], 1)
        self.assertEqual(len(eff["warnings"]), 3)

    def test_handoff_prompts_clean_basenames_and_guardrails(self):
        tp = self._write_transcript([
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>Update ESP-NOW packet and web UI</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen-high",
                "input_tokens": 20_000,
                "output_tokens": 300,
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": r"C:\projects\hub-fw\src\Protocol.h"}},
                    {"name": "edit_file", "args": {"Path": r"C:\projects\web-pwa\js\device.js"}},
                ],
            },
        ])
        rep = sa.analyze_transcript(tp, "cccccccc-cccc-cccc-cccc-cccccccccccc")
        ho = rep["handoff"]
        self.assertEqual(ho["recent_edited_files"], ["device.js", "Protocol.h"])
        self.assertTrue(ho["compact_prompt"].startswith("/compact"))
        self.assertIn("Protocol.h", ho["compact_prompt"])
        self.assertIn("device.js", ho["new_session_prompt"])
        self.assertIn("PWA Cache Bust", ho["new_session_prompt"])
        self.assertNotIn("C:\\", ho["new_session_prompt"])
        self.assertNotIn("C:/", ho["new_session_prompt"])


if __name__ == "__main__":
    unittest.main()
