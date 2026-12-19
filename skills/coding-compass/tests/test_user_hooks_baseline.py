"""Self-check the frozen local-compass baseline fixtures.

This test only reads tests/fixtures/local_compat. It does not replay the hooks,
read a real board directory, consult git history, install into the real HOME or
make network calls.
"""

import json
from pathlib import Path
import re
import unittest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "local_compat"
EXPECTED_FILES = ("manifest.json", "hooks.json", "install.json", "board.json")
PRIVATE_MARKERS = (
    "acct-b-",
    "supersheepbear",
    "SampleProject",
    "SampleRepo",
    "D:/data",
    "/srv/user",
)
REQUIRED_HOOK_CASES = {
    "guard_read_frozen_data_allowed",
    "guard_write_frozen_denied",
    "guard_edit_frozen_denied",
    "guard_multiedit_frozen_denied",
    "guard_notebookedit_frozen_denied",
    "guard_write_adjacent_nonfrozen_allowed",
    "guard_bash_read_frozen_allowed",
    "guard_bash_write_frozen_denied",
    "guard_bash_delete_frozen_denied",
    "guard_powershell_write_frozen_denied",
    "guard_g7_source_reminder",
    "guard_no_config_frozen_write_denied",
    "guard_frozen_write_from_other_repo_denied",
    "guard_bad_event_json",
    "guard_publish_reminder_once",
    "guard_dangerous_git_denied",
    "after_compact_plan_reminder",
    "after_large_context_stamp",
    "after_bad_event_json",
    "permission_absent_denied",
    "permission_present_allowed",
    "reread_compact_full_skill_and_refs",
    "reread_startup_short",
    "reread_alert_truncation_ten",
    "reread_corrupt_alert_state_skipped",
    "reread_bad_event_json",
}
REQUIRED_WATCH_CASES = {
    "watch_unread_latest_turn",
    "watch_queued_still_active",
    "watch_session_isolation",
    "watch_ops_alert_daily",
    "watch_ops_alert_escalates_once",
    "watch_ops_alert_downgrade_quiet",
    "watch_corrupt_ops_state_skipped",
}
REQUIRED_STOP_CASES = {
    "stop_guard_blocks_mine_only",
    "stop_guard_other_session_allowed",
    "stop_guard_unread_mine_blocks",
    "stop_guard_unread_read_allowed",
    "stop_guard_unread_dismissed_allowed",
    "stop_guard_unread_other_session_allowed",
    "stop_guard_unread_warns_when_active",
}
REQUIRED_INSTALL_CASES = {
    "empty_home",
    "second_install_idempotent",
    "legacy_python_migrated",
    "hand_edited_registration_kept",
    "duplicate_registration_collapsed",
    "windows_skip_shell",
}


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class TestUserHooksBaseline(unittest.TestCase):
    def setUp(self):
        self.manifest = load("manifest.json")
        self.hooks = load("hooks.json")
        self.install = load("install.json")
        self.board = load("board.json")
        self.all_text = "\n".join(
            (FIXTURES / name).read_text(encoding="utf-8") for name in EXPECTED_FILES
        )

    def test_fixture_set_is_fixed_and_complete(self):
        for name in EXPECTED_FILES:
            self.assertTrue((FIXTURES / name).is_file(), name)
        self.assertTrue(self.manifest["baseline_sha"].startswith("70f204a"))
        self.assertIn("--baseline 70f204a", self.manifest["tool_command"])
        self.assertIn("--source-board", self.manifest["tool_command"])
        sources = {item["path"] for item in self.manifest["source_files"]}
        for required in ("user_hooks/guard.py", "user_hooks/after.py", "user_hooks/permission.py",
                         "user_hooks/reread.py", "user_hooks/install.py", "user_hooks/compass-watch-all",
                         "agents/agents.json", "agents/account_tiers.json", "SKILL.md"):
            self.assertIn(required, sources)
        for item in self.manifest["source_files"]:
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(item["lines"], 0)
        self.assertRegex(self.manifest["external_board"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.manifest["external_board"]["lines"], 447)
        self.assertEqual(self.manifest["external_board"]["index_lines"], 1033)
        self.assertFalse(self.manifest["real_install_audited"])
        self.assertTrue(self.manifest["unverified_real_install"])

    def test_declared_case_ids_match_fixtures(self):
        ids = self.manifest["case_ids"]
        self.assertEqual({c["id"] for c in self.hooks["cases"]}, set(ids["hooks"]))
        self.assertEqual({c["id"] for c in self.hooks["watch_all_cases"]}, set(ids["watch_all"]))
        self.assertEqual({c["id"] for c in self.hooks["stop_guard_cases"]}, set(ids["stop_guard"]))
        self.assertEqual({c["id"] for c in self.install["cases"]} | {self.install["windows_case"]["id"]},
                         set(ids["install"]))
        self.assertEqual({c["id"] for c in self.board["cases"]}, set(ids["board"]))
        self.assertEqual({c["id"] for c in self.hooks["notify_cases"]["cases"]}, set(ids["notify"]))
        self.assertEqual({c["id"] for c in self.hooks["host_counter_cases"]["cases"]}, set(ids["host_counters"]))

    def test_symbols_are_declared_and_legacy_values_expand(self):
        declared = set(self.manifest["redaction"]["symbols"])
        for name, text in {
            "legacy": json.dumps(self.install["migration_inventory"]["legacy_values"]),
        }.items():
            for token in re.findall(r"<symbol:([^>]+)>", text):
                self.assertIn(token, declared, name)
        for token in re.findall(r"<symbol:([^>]+)>", self.all_text):
            self.assertIn(token, declared, token)
        self.assertTrue(self.manifest["redaction"]["rules"])
        self.assertTrue(self.manifest["normalization"]["fields"])
        self.assertIn("allow/deny decisions", self.manifest["normalization"]["kept"])

    def test_no_private_values_or_topic_identities(self):
        for marker in PRIVATE_MARKERS:
            self.assertNotIn(marker, self.all_text, marker)
        self.assertNotIn("ntfy-topic", self.all_text)
        self.assertNotIn("@", self.all_text)

    def test_hooks_cover_the_required_observable_matrix(self):
        cases = {c["id"]: c for c in self.hooks["cases"]}
        self.assertEqual(set(cases), REQUIRED_HOOK_CASES)
        for case in cases.values():
            self.assertIn("event", case)
            self.assertIn("steps", case)
            self.assertTrue(case["steps"])
            for step in case["steps"]:
                self.assertIn("exit_code", step)
                self.assertIn("stdout", step)
                self.assertIn("stderr", step)
                self.assertIn("hook_output", step)
        for case_id in ("guard_write_frozen_denied", "guard_edit_frozen_denied",
                        "guard_multiedit_frozen_denied", "guard_notebookedit_frozen_denied",
                        "guard_bash_write_frozen_denied", "guard_bash_delete_frozen_denied",
                        "guard_powershell_write_frozen_denied", "guard_no_config_frozen_write_denied",
                        "guard_frozen_write_from_other_repo_denied"):
            output = cases[case_id]["steps"][0]["hook_output"]["hookSpecificOutput"]
            self.assertEqual(output["permissionDecision"], "deny", case_id)
        for case_id in ("guard_read_frozen_data_allowed", "guard_write_adjacent_nonfrozen_allowed",
                        "guard_bash_read_frozen_allowed", "guard_bad_event_json"):
            self.assertIsNone(cases[case_id]["steps"][0]["hook_output"], case_id)
        self.assertEqual(cases["guard_publish_reminder_once"]["steps"][0]["exit_code"], 0)
        self.assertIn("Reminder (G5)", cases["guard_publish_reminder_once"]["steps"][0]["stdout"])
        self.assertIn("fake-session.publish", cases["guard_publish_reminder_once"]["state_files"])
        self.assertIsNone(cases["guard_publish_reminder_once"]["steps"][1]["hook_output"])
        self.assertIn("Reminder (G7)", cases["guard_g7_source_reminder"]["steps"][0]["stdout"])
        self.assertIn("Reminder (A3)", cases["after_large_context_stamp"]["steps"][0]["stdout"])
        self.assertIn("fake-ctx.ctx", cases["after_large_context_stamp"]["state_files"])
        self.assertEqual(cases["permission_absent_denied"]["steps"][0]["hook_output"]
                         ["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertIsNone(cases["permission_present_allowed"]["steps"][0]["hook_output"])

        full = cases["reread_compact_full_skill_and_refs"]["steps"][0]["hook_output"]
        ctx = full["hookSpecificOutput"]["additionalContext"]
        self.assertIn("<BASELINE_SKILL_MD sha256=", ctx)
        for ref in ("backends.md", "verification.md", "gates.md", "worker-sessions.md",
                    "plan-format.md", "supervisor-style.md", "review-verdict.md"):
            self.assertIn(ref, ctx)
        trunc = cases["reread_alert_truncation_ten"]["steps"][0]["hook_output"]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("当前未处理的运维报警（12 条）", trunc)
        self.assertIn("fake-key-9 daily synthetic alert 9", trunc)
        self.assertNotIn("fake-key-10", trunc)
        self.assertIn("另有 2 条", trunc)
        corrupt = cases["reread_corrupt_alert_state_skipped"]["steps"][0]["hook_output"]["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("当前未处理的运维报警", corrupt)

        ntfy = self.hooks["notify_cases"]["cases"][0]["observations"]
        self.assertFalse(ntfy["missing_ok"])
        self.assertTrue(ntfy["present_ok"])
        self.assertEqual(ntfy["stderr"], "")
        self.assertEqual(len(ntfy["sent"]), 1)
        self.assertEqual(ntfy["sent"][0]["url"], "https://ntfy.sh/")
        self.assertIn("<TOPIC>", ntfy["sent"][0]["body"])
        self.assertEqual(self.hooks["notify_cases"]["network_calls"], 0)

        host = self.hooks["host_counter_cases"]["cases"][0]["observations"]
        names = [p["executable"] for p in host["processes"]]
        self.assertIn("procfs:gnome-fake", names)
        self.assertIn("procfs:rustdesk", names)
        self.assertNotIn("python3", names)
        self.assertGreater(host["busy_seconds"], 0)

    def test_shell_watch_and_stop_cases_cover_session_scope_and_alerts(self):
        watch = {c["id"]: c for c in self.hooks["watch_all_cases"]}
        self.assertEqual(set(watch), REQUIRED_WATCH_CASES)
        self.assertIn("[fake-run-unread] SUCCESS", watch["watch_unread_latest_turn"]["stdout"])
        self.assertIn("wait-exit=0", watch["watch_unread_latest_turn"]["stdout"])
        self.assertIn("watching: fake-run-queue", watch["watch_queued_still_active"]["stdout"])
        self.assertIn("watching: fake-run-mine", watch["watch_session_isolation"]["stdout"])
        self.assertNotIn("fake-run-theirs", watch["watch_session_isolation"]["stdout"])
        self.assertIn("[ops-alert] fake-ops-key daily", watch["watch_ops_alert_daily"]["stdout"])
        self.assertIn("[ops-alert] fake-ops-key immediate", watch["watch_ops_alert_escalates_once"]["stdout"])
        self.assertNotIn("[ops-alert]", watch["watch_ops_alert_downgrade_quiet"]["stdout"])
        self.assertNotIn("[ops-alert]", watch["watch_corrupt_ops_state_skipped"]["stdout"])
        stop = {c["id"]: c for c in self.hooks["stop_guard_cases"]}
        self.assertEqual(set(stop), REQUIRED_STOP_CASES)
        blocked = stop["stop_guard_blocks_mine_only"]["hook_output"]
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("fake-run-mine", blocked["reason"])
        self.assertNotIn("fake-run-theirs", blocked["reason"])
        self.assertIsNone(stop["stop_guard_other_session_allowed"]["hook_output"])
        unread = stop["stop_guard_unread_mine_blocks"]["hook_output"]
        self.assertEqual(unread["decision"], "block")
        self.assertIn("fake-run-unread", unread["reason"])
        self.assertIn("agy-task.py receipt", unread["reason"])
        self.assertIn("agy-task.py dismiss", unread["reason"])
        self.assertIsNone(stop["stop_guard_unread_read_allowed"]["hook_output"])
        self.assertIsNone(stop["stop_guard_unread_dismissed_allowed"]["hook_output"])
        self.assertIsNone(stop["stop_guard_unread_other_session_allowed"]["hook_output"])
        warning = stop["stop_guard_unread_warns_when_active"]["stdout"]
        self.assertIn("systemMessage", warning)
        self.assertNotIn("decision", warning)
        self.assertIn("fake-run-unread", warning)

    def test_installer_and_migration_inventory(self):
        cases = {c["id"]: c for c in self.install["cases"]}
        self.assertTrue(self.install["no_local_json_migration"])
        self.assertIn("no local.json migration", self.install["no_local_json_note"])
        self.assertTrue(REQUIRED_INSTALL_CASES <= (set(cases) | {self.install["windows_case"]["id"]}))
        self.assertIn("already up to date", cases["second_install_idempotent"]["changes"])
        legacy = cases["legacy_python_migrated"]["registrations"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(legacy.startswith("python3"), legacy)
        edited = cases["hand_edited_registration_kept"]["registrations"]["PreToolUse"]
        self.assertEqual(edited[0]["hooks"][0]["command"].split()[0], "python")
        self.assertIn("-u", edited[0]["hooks"][0]["command"])
        duplicates = cases["duplicate_registration_collapsed"]["registrations"]["PreToolUse"]
        self.assertEqual(len(duplicates), 1)
        self.assertIn("Read", duplicates[0]["matcher"])
        windows = self.install["windows_case"]
        self.assertFalse(windows["observations"]["shell_exists"])
        self.assertNotIn("Stop", windows["observations"]["settings"]["hooks"])

        legacy_values = self.install["migration_inventory"]["legacy_values"]
        for key in ("schema_version", "agents", "connections", "accounts", "notify", "hooks", "ops", "board", "host"):
            self.assertIn(key, legacy_values)
        for field in self.install["migration_inventory"]["field_sources"]:
            self.assertTrue(field["path"] and field["source"] and field["value"])

        compare = self.install["profile_account_comparison"]
        observations = compare["observations"]
        self.assertEqual(observations["get_agent_limits"]["profiles"], ["fake-profile-1", "fake-profile-2"])
        self.assertEqual(observations["check_spawn_concurrency"]["profile"], "fake-profile-1")
        self.assertIn(observations["relay_pick"], ("fake-profile-1", "fake-profile-2"))
        self.assertEqual(len(observations["model_accounts"]), 6)
        self.assertEqual(observations["select_account"]["premium_neon"], [True, "fake-premium-1"])
        self.assertEqual(observations["select_account"]["cheap_hydrogen"], [True, "fake-cheap-1"])
        self.assertIn("-p", observations["build_cmd"])
        self.assertEqual(observations["build_cmd"][observations["build_cmd"].index("-p") + 1], "fake-profile-1")
        self.assertEqual(compare["a2_new_acceptance"]["status"], "not verified in this baseline")

    def test_board_protocol_sync_and_page_links(self):
        protocol = self.board["protocol"]
        self.assertEqual(protocol["aggregate_keys"], ["rows", "note"])
        self.assertEqual(protocol["statuses"], ["进行中", "等你拍板", "排队", "待开单", "做完了", "放弃或已并入"])
        self.assertEqual(protocol["milestone_default"], "未分")
        self.assertIn("America/New_York", protocol["updated"])
        cases = {c["id"]: c for c in self.board["cases"]}
        pending = cases["set_pending_without_ticket"]
        self.assertEqual(pending["steps"][0]["exit_code"], 0)
        self.assertEqual(pending["row"]["ticket"], "")
        self.assertEqual(pending["row"]["milestone"], "未分")
        self.assertEqual(pending["row"]["custom"], "keep")
        self.assertEqual(pending["row"]["updated"], "<NOW_ET>")
        rejected = cases["pending_to_active_without_ticket_rejected"]
        self.assertEqual(rejected["steps"][0]["exit_code"], 1)
        self.assertIn("必须先开工单", rejected["steps"][0]["stderr"])
        self.assertEqual(rejected["row"]["status"], "待开单")
        merge = cases["set_merge_preserves_unknown_fields_and_ticket"]
        self.assertEqual(merge["row"]["custom_field"], {"a": 1})
        self.assertEqual(merge["row"]["ticket"], "#1")
        note = cases["note_and_build_aggregate"]
        self.assertEqual(set(note["board"]), {"rows", "note"})
        self.assertEqual(note["board"]["note"], "Synthetic note")
        sync = cases["sync_closed_open_failure_timeout_duplicate_lock_reread"]
        self.assertEqual(sync["rows"]["fake-one"]["status"], "做完了")
        self.assertEqual(sync["rows"]["fake-one-dup"]["status"], "做完了")
        self.assertEqual(sync["rows"]["fake-two"]["status"], "排队")
        self.assertEqual(sync["rows"]["fake-three"]["status"], "等你拍板")
        self.assertEqual(sync["rows"]["fake-four"]["status"], "进行中")
        self.assertEqual(sync["rows"]["fake-five"]["status"], "做完了")
        self.assertIn("重复工单号清单", sync["steps"][0]["stdout"])
        self.assertIn("timed out after 15 seconds", sync["steps"][0]["stdout"])
        page = cases["page_full_url_priority_and_shorthand"]["ticket_info"]
        self.assertEqual(page[0]["href"], "https://example.test/full/42")
        self.assertEqual(page[1]["href"], "https://github.com/fake-owner/fake-skuld/issues/1")
        self.assertEqual(page[2]["href"], "https://github.com/fake-owner/fake-sbs/issues/2")
        self.assertEqual(page[3]["label"], "SBS#9")
        self.assertEqual(page[3]["href"], "https://github.com/fake-owner/fake-sbs/issues/9")
        self.assertEqual(page[4]["label"], "PR #7")
        self.assertEqual(self.board["external_board"]["board_py_lines"], 447)
        self.assertEqual(self.board["external_board"]["index_lines"], 1033)


if __name__ == "__main__":
    unittest.main()
