"""Unit tests for adot_cli.coder (ADA-style code-block coding harness)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adot_cli.client import ChatResult
from adot_cli.coder import parse_file_edits, render_diff, run_coding_loop


class TestCoderHarness(unittest.TestCase):
    def test_parse_full_file_and_search_replace_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

            resp = (
                "### FILE: hello.txt\n"
                "```text\n"
                "hi there\n"
                "```\n\n"
                "### PATCH: calc.py\n"
                "```diff\n"
                "<<<<<<< SEARCH\n"
                "    return a - b\n"
                "=======\n"
                "    return a + b\n"
                ">>>>>>> REPLACE\n"
                "```\n"
            )
            edits = parse_file_edits(resp, work)
            self.assertEqual(len(edits), 2)
            self.assertIsNone(edits[0].error)
            self.assertEqual(edits[0].rel_path, "hello.txt")
            self.assertEqual(edits[0].new_content, "hi there\n")
            self.assertIsNone(edits[1].error)
            self.assertIn("return a + b", edits[1].new_content)
            self.assertIn("+    return a + b", render_diff(edits[1]))

    def test_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            edits = parse_file_edits("### FILE: ../evil.txt\n```text\nboom\n```", work)
            self.assertEqual(len(edits), 1)
            self.assertIsNotNone(edits[0].error)

    def test_self_healing_loop_fixes_failing_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            fake_client = mock.MagicMock()

            turn1 = ChatResult(
                dialog_id="d1",
                conversation_id="conv-code-1",
                text=(
                    "### FILE: math_util.py\n"
                    "```python\n"
                    "def mul(a, b):\n"
                    "    return a + b\n"
                    "```\n"
                    "### FILE: test_math.py\n"
                    "```python\n"
                    "import unittest\n"
                    "from math_util import mul\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_mul(self):\n"
                    "        self.assertEqual(mul(3, 4), 12)\n"
                    "```\n"
                ),
                ended="done",
            )
            turn2 = ChatResult(
                dialog_id="d2",
                conversation_id="conv-code-1",
                text=(
                    "### PATCH: math_util.py\n"
                    "```diff\n"
                    "<<<<<<< SEARCH\n"
                    "    return a + b\n"
                    "=======\n"
                    "    return a * b\n"
                    ">>>>>>> REPLACE\n"
                    "```\n"
                ),
                ended="done",
            )
            fake_client.chat.side_effect = [turn1, turn2]

            res = run_coding_loop(
                client=fake_client,
                task="mul 함수와 테스트 만들어줘",
                work_dir=work,
                test_cmd=f'"{sys.executable}" -m unittest discover -s . -v',
                max_turns=3,
                auto_approve=True,
            )

            self.assertTrue(res.test_passed)
            self.assertEqual(res.turns, 2)
            self.assertIn("math_util.py", res.written_files)
            self.assertIn("return a * b", (work / "math_util.py").read_text(encoding="utf-8"))

    def test_syntax_guard_prevents_overwriting_working_file(self) -> None:
        from adot_cli.coder import check_python_syntax, extract_error_context

        err = check_python_syntax("broken.py", "def f():\n    return (1 + 2\n")
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("SyntaxError", err)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            good = work / "good.py"
            good.write_text("def ok():\n    return 42\n", encoding="utf-8")

            fake_client = mock.MagicMock()
            fake_client.chat.side_effect = [
                ChatResult(
                    dialog_id="d1",
                    conversation_id="c-syn",
                    text="### FILE: good.py\n```python\ndef ok():\n    return (42\n```\n",
                    ended="done",
                ),
                ChatResult(
                    dialog_id="d2",
                    conversation_id="c-syn",
                    text="### FILE: good.py\n```python\ndef ok():\n    return 99\n```\n",
                    ended="done",
                ),
            ]
            res = run_coding_loop(
                client=fake_client,
                task="ok를 99로 바꿔줘",
                work_dir=work,
                max_turns=2,
                auto_approve=True,
            )
            self.assertEqual(res.turns, 2)
            self.assertIn("return 99", good.read_text(encoding="utf-8"))

            files, ctx = extract_error_context(f'File "{good}", line 2, in ok\nValueError', work)
            self.assertEqual(files, ["good.py"])
            self.assertIn("return 99", ctx)

    def test_error_dedup_score_parsing_and_patch_sanitizer(self) -> None:
        from adot_cli.coder import (
            deduplicate_test_output,
            extract_planned_files,
            parse_test_score,
        )

        # 1. Score parsing
        self.assertEqual(parse_test_score("Ran 17 tests in 0.01s\n\nFAILED (failures=2, errors=1)"), (14, 17))
        self.assertEqual(parse_test_score("Ran 8 tests in 0.01s\n\nOK"), (8, 8))
        self.assertEqual(parse_test_score("10 passed, 2 failed in 0.3s"), (10, 12))

        # 2. Error deduplication collapses identical errors
        sep = "=" * 70
        dup_log = (
            "test_a ... ERROR\ntest_b ... ERROR\n"
            f"{sep}\nERROR: test_a\n---\nSyntaxError: bad token\n"
            f"{sep}\nERROR: test_b\n---\nSyntaxError: bad token\n"
        )
        deduped = deduplicate_test_output(dup_log)
        self.assertIn("동일 에러 2건", deduped)

        # 3. Planned file extraction
        plan = "- `parser.py`: tokenizer\n- engine.py: executor\n- test_csvql.py: tests\n"
        self.assertEqual(extract_planned_files(plan), ["parser.py", "engine.py", "test_csvql.py"])

        # 4. Patch marker contamination guard
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "a.py").write_text("x = 1\n", encoding="utf-8")
            bad_patch = (
                "### PATCH: a.py\n"
                "```diff\n"
                "<<<<<<< SEARCH\n"
                "x = 1\n"
                "=======\n"
                "x = 2\n"
                "=======\n"
                ">>>>>>> REPLACE\n"
                "```\n"
            )
            edits = parse_file_edits(bad_patch, work)
            self.assertIsNotNone(edits[0].error)
            self.assertIn("마커", edits[0].error or "")


if __name__ == "__main__":
    unittest.main()
