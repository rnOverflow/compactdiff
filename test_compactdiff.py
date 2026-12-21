import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import compactdiff as cd


class Log:
    """Builds a session log shaped like the real ones."""

    def __init__(self):
        self.rows, self.n = [], 0

    def add(self, row):
        self.n += 1
        row.setdefault("uuid", f"u{self.n}")
        self.rows.append(row)
        return row["uuid"]

    def prompt(self, text, **extra):
        return self.add(dict(type="user", message=dict(role="user", content=text), **extra))

    def use(self, name, tid, **args):
        return self.add(dict(type="assistant", message=dict(id=f"m{self.n}", role="assistant",
                             content=[dict(type="tool_use", id=tid, name=name, input=args)])))

    def result(self, tid, text="ok", error=False):
        return self.add(dict(type="user", message=dict(role="user", content=[
            dict(type="tool_result", tool_use_id=tid, content=text, is_error=error)])))

    def say(self, text):
        return self.add(dict(type="assistant", message=dict(id=f"m{self.n}", role="assistant",
                             content=[dict(type="text", text=text)])))

    def compact(self, summary, keep=(), pre=500_000, post=40_000, trigger="auto", blocks=False):
        meta = dict(trigger=trigger, preTokens=pre, postTokens=post)
        if keep:
            meta["preservedSegment"] = dict(headUuid=keep[0], tailUuid=keep[-1], anchorUuid="x")
        self.add(dict(type="system", subtype="compact_boundary", content="Conversation compacted",
                      compactMetadata=meta, timestamp="2026-12-21T10:00:00.000Z"))
        content = [dict(type="text", text=summary)] if blocks else summary
        self.add(dict(type="user", isCompactSummary=True, message=dict(role="user", content=content)))

    def write(self, root, name="abc.jsonl", junk=True):
        folder = Path(root) / "-demo-app"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        text = "".join(json.dumps(r) + "\n" for r in self.rows)
        path.write_text(text + ("{half a line\n\n[1]\n" if junk else ""))
        return path


class Case(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def analyse(self, log):
        return cd.analyse(log.write(self.root))


class Numbers(Case):
    def test_reads_tokens_trigger_and_summary_size(self):
        log = Log()
        log.prompt("hello there friend")
        log.compact("a summary", pre=700_000, post=35_000, trigger="manual")
        c = self.analyse(log)[0]
        self.assertEqual((c["trigger"], c["pre"], c["post"]), ("manual", 700_000, 35_000))
        self.assertEqual(c["summary_chars"], len("a summary"))

    def test_summary_given_as_blocks(self):
        log = Log()
        log.use("Edit", "t1", file_path="/app/billing.py")
        log.result("t1")
        log.compact("Changed billing.py", blocks=True)
        self.assertEqual(self.analyse(log)[0]["files_lost"], [])

    def test_no_compaction_gives_empty_list(self):
        log = Log()
        log.prompt("hello")
        self.assertEqual(self.analyse(log), [])


class Files(Case):
    def test_changed_file_named_in_summary_is_kept_and_unnamed_is_lost(self):
        log = Log()
        for tid, path in (("t1", "/app/src/billing.py"), ("t2", "/app/src/refunds.py")):
            log.use("Edit", tid, file_path=path)
            log.result(tid)
        log.compact("We fixed the rounding in billing.py only.")
        c = self.analyse(log)[0]
        self.assertEqual(c["files_lost"], ["/app/src/refunds.py"])
        self.assertEqual(c["files_changed"], 2)

    def test_reads_are_not_counted_as_changes(self):
        log = Log()
        log.use("Read", "t1", file_path="/app/notes.txt")
        log.result("t1")
        log.compact("nothing")
        c = self.analyse(log)[0]
        self.assertEqual((c["files_changed"], c["files_lost"]), (0, []))

    def test_whole_path_in_summary_counts(self):
        log = Log()
        log.use("Write", "t1", file_path="/app/src/new_module.py")
        log.result("t1")
        log.compact("Created /app/src/new_module.py")
        self.assertEqual(self.analyse(log)[0]["files_lost"], [])

    def test_messages_kept_word_for_word_are_not_reported_lost(self):
        log = Log()
        log.use("Edit", "t1", file_path="/app/old_file.py")
        log.result("t1")
        a = log.use("Edit", "t2", file_path="/app/recent_file.py")
        b = log.result("t2")
        log.compact("short summary", keep=(a, b))
        self.assertEqual(self.analyse(log)[0]["files_lost"], ["/app/old_file.py"])

    def test_second_compaction_only_looks_at_new_work(self):
        log = Log()
        log.use("Edit", "t1", file_path="/app/first_file.py")
        log.result("t1")
        log.compact("nothing useful")
        log.use("Edit", "t2", file_path="/app/second_file.py")
        log.result("t2")
        log.compact("also nothing")
        first, second = self.analyse(log)
        self.assertEqual(first["files_lost"], ["/app/first_file.py"])
        self.assertEqual(second["files_lost"], ["/app/second_file.py"])

    def test_side_chain_work_is_ignored(self):
        log = Log()
        log.add(dict(type="assistant", isSidechain=True, message=dict(id="s", role="assistant", content=[
            dict(type="tool_use", id="t9", name="Edit", input=dict(file_path="/app/agent_only.py"))])))
        log.compact("none")
        self.assertEqual(self.analyse(log)[0]["files_changed"], 0)


class Prompts(Case):
    def test_instruction_missing_from_summary_is_flagged_and_covered_one_is_not(self):
        log = Log()
        log.prompt("Never touch the production database migrations folder, only add new files.")
        log.prompt("Always run the linter before committing anything to the repository.")
        log.compact("The user asked to always run the linter before committing to the repository.")
        c = self.analyse(log)[0]
        self.assertEqual(len(c["instructions_lost"]), 1)
        self.assertIn("production database", c["instructions_lost"][0])

    def test_ordinary_requests_are_listed_separately_from_instructions(self):
        log = Log()
        log.prompt("Please rewrite the invoice exporter so it streams large customer files.")
        log.compact("Unrelated words only.")
        c = self.analyse(log)[0]
        self.assertEqual(c["instructions_lost"], [])
        self.assertEqual(len(c["requests_lost"]), 1)

    def test_short_replies_are_ignored(self):
        log = Log()
        for text in ("yes", "ok go on", "Not now", "thanks"):
            log.prompt(text)
        log.compact("nothing")
        c = self.analyse(log)[0]
        self.assertEqual((c["instructions_lost"], c["requests_lost"]), ([], []))

    def test_app_messages_and_tool_results_are_not_prompts(self):
        log = Log()
        log.prompt("<local-command-stdout>Never do this lengthy thing at all</local-command-stdout>")
        log.prompt("Never do this lengthy automated thing at all", isMeta=True)
        log.prompt("<system-reminder>Always remember all the lengthy reminders</system-reminder>")
        log.use("Bash", "t1", command="ls")
        log.result("t1", "Never print this lengthy tool output please")
        log.compact("nothing")
        c = self.analyse(log)[0]
        self.assertEqual((c["instructions_lost"], c["requests_lost"]), ([], []))

    def test_instruction_kept_word_for_word_in_preserved_messages_is_not_lost(self):
        log = Log()
        a = log.prompt("Never rename the public exported functions in the sdk package.")
        log.compact("short", keep=(a,))
        self.assertEqual(self.analyse(log)[0]["instructions_lost"], [])


class Failures(Case):
    def test_unmentioned_failure_is_listed_and_mentioned_one_is_not(self):
        log = Log()
        log.use("Bash", "t1", command="pytest tests/test_refunds.py")
        log.result("t1", "KeyError: 'SAVE10' while loading rates fixture", error=True)
        log.use("Bash", "t2", command="npm run build")
        log.result("t2", "TypeError: undefined is not a function in webpack config", error=True)
        log.compact("The build failed with a TypeError in the webpack config.")
        c = self.analyse(log)[0]
        self.assertEqual(len(c["failures_lost"]), 1)
        self.assertIn("pytest", c["failures_lost"][0])


class Readable(Case):
    def test_exit_code_line_is_skipped_to_show_the_real_error(self):
        log = Log()
        log.use("Bash", "t1", command="make deploy")
        log.result("t1", "Exit code 2\nmissing separator in Makefile", error=True)
        log.compact("none")
        self.assertIn("missing separator", self.analyse(log)[0]["failures_lost"][0])


class Terminal(Case):
    def run_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.object(cd, "PROJECTS", Path(self.root)), contextlib.redirect_stdout(out):
            code = cd.main(list(argv))
        return code, out.getvalue()

    def build(self):
        log = Log()
        log.use("Edit", "t1", file_path="/app/lost_file.py")
        log.result("t1")
        log.prompt("Never delete the archive tables when you clean the schema up.")
        log.compact("A summary with nothing from before.", pre=600_000, post=30_000)
        return log.write(self.root)

    def test_report_shows_the_numbers_and_what_was_lost(self):
        self.build()
        code, out = self.run_cli("abc")
        self.assertEqual(code, 0)
        for text in ("600,000", "30,000", "lost_file.py", "archive tables"):
            self.assertIn(text, out)

    def test_restore_note_is_markdown_and_masks_secrets(self):
        log = Log()
        log.prompt("Never print the deploy key sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 in any logs.")
        log.compact("nothing")
        log.write(self.root)
        code, out = self.run_cli("abc", "--restore")
        self.assertEqual(code, 0)
        self.assertIn("deploy key", out)
        self.assertNotIn("ABCDEFGHIJKLMNOP", out)

    def test_control_characters_do_not_reach_the_terminal(self):
        log = Log()
        log.use("Edit", "t1", file_path="/app/\x1b[2Jevil\x07.py")
        log.result("t1")
        log.compact("none")
        log.write(self.root)
        for args in (("abc",), ("abc", "--restore")):
            self.assertNotIn("\x1b", self.run_cli(*args)[1])

    def test_session_without_compaction_says_so(self):
        log = Log()
        log.prompt("hello")
        log.write(self.root)
        code, out = self.run_cli("abc")
        self.assertIn("no compaction", out)

    def test_list_shows_only_sessions_with_compactions(self):
        self.build()
        plain = Log()
        plain.prompt("hello")
        plain.write(self.root, "zzz.jsonl")
        code, out = self.run_cli("list")
        self.assertIn("abc", out)
        self.assertNotIn("zzz", out)

    def test_ambiguous_prefix_is_refused_and_unknown_is_reported(self):
        self.build()
        Log().write(self.root, "abd.jsonl")
        with self.assertRaises(SystemExit):
            self.run_cli("ab")
        with self.assertRaises(SystemExit):
            self.run_cli("nope")

    def test_current_folder_never_falls_back_to_another_project(self):
        self.build()
        with mock.patch.object(cd, "PROJECTS", Path(self.root)):
            with self.assertRaises(SystemExit):
                cd.find(None, "/somewhere/else")

    def test_which_compaction_can_be_chosen(self):
        log = Log()
        for i, name in enumerate(("first_only.py", "second_only.py")):
            log.use("Edit", f"t{i}", file_path=f"/app/{name}")
            log.result(f"t{i}")
            log.compact("none")
        log.write(self.root)
        out = self.run_cli("abc", "--which", "1")[1]
        self.assertIn("first_only.py", out)
        self.assertNotIn("second_only.py", out)
        with self.assertRaises(SystemExit):
            self.run_cli("abc", "--which", "7")


if __name__ == "__main__":
    unittest.main()
