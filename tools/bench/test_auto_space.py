import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import run_bench as bench

# 默认只跑全拼，RIME_BENCH_ALL_SCHEMAS=1 时才覆盖另外四套
SCHEMAS = bench.ALL_SCHEMAS if os.environ.get("RIME_BENCH_ALL_SCHEMAS") else ("lufs_pinyin",)


ENTER = (0xFF0D, 0)
BACKSPACE = (0xFF08, 0)
LEFT = (0xFF51, 0)
RIGHT = (0xFF53, 0)
SHIFT_DOWN = (0xFFE2, 1)
SHIFT_UP = (0xFFE2, 0x40000000)
SHIFT_T = (ord("T"), 1)
SWITCH = [SHIFT_DOWN, SHIFT_UP]


@unittest.skipUnless(bench.LIBRIME_DYLIB.is_file(), "Squirrel librime is required")
class AutoSpaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = bench.ensure_probe()
        temp = tempfile.TemporaryDirectory(prefix="rime-space-test-")
        cls.addClassCleanup(temp.cleanup)
        cls.user_dir = Path(temp.name)
        ok, prisms = bench.build_temp_user_dir(cls.user_dir, bench.ROOT / "qwen-zh-hans.gram", schemas=SCHEMAS)
        if not ok:
            raise RuntimeError(f"Schema deployment failed ({prisms})")
        with (cls.user_dir / "custom_phrase.txt").open("a", encoding="utf-8") as phrases:
            phrases.write("\n第2张U盘\tmixdigit\t100\n")
        for schema in SCHEMAS:
            shutil.copyfile(bench.ROOT / "tools/patch/enable_ascii.yaml", cls.user_dir / f"{schema}.custom.yaml")
        subprocess.run(
            [str(bench.RIME_DEPLOYER), "--build", str(cls.user_dir), str(bench.SQUIRREL_SHARED)],
            capture_output=True, check=True,
        )

    def text_after(self, *inputs, auto_space=True, schema="lufs_pinyin"):
        events = []
        for item in inputs:
            events.extend([(ord(char), 0) for char in item] if isinstance(item, str) else [item])
        commands = [f"OPT\tauto_space\t{int(auto_space)}", *(f"KEY\t{code:x}\t{mask:x}" for code, mask in events)]
        rows = bench.run_probe_session(self.probe, self.user_dir, schema, commands)[1:]
        text, caret = "", 0
        for (code, _), (_, handled, commit) in zip(events, rows, strict=True):
            text = text[:caret] + commit + text[caret:]
            caret += len(commit)
            if handled == "1":
                continue
            if (code, 0) == LEFT:
                caret = max(0, caret - 1)
            elif (code, 0) == RIGHT:
                caret = min(len(text), caret + 1)
            elif (code, 0) == BACKSPACE and caret:
                text = text[:caret - 1] + text[caret:]
                caret -= 1
            elif (code, 0) == ENTER or 0x20 <= code <= 0x7E:
                char = "\n" if (code, 0) == ENTER else chr(code)
                text = text[:caret] + char + text[caret:]
                caret += 1
        return text

    def test_raw_input_and_newline(self):
        self.assertEqual(self.text_after("ni'hao Test", ENTER, ENTER, "Test", ENTER), "你好 Test\nTest")
        self.assertEqual(self.text_after("ni'hao Test ", ENTER), "你好 Test\n")
        self.assertEqual(self.text_after("ni'hao Test", ENTER, auto_space=False), "你好Test")
        self.assertEqual(self.text_after("ni'haoTest "), "你好 Test")
        self.assertEqual(self.text_after("ni'hao Test,"), "你好 Test，")
        self.assertEqual(self.text_after("ni'hao 123"), "你好 123")

    def test_cursor_and_selection(self):
        self.assertEqual(self.text_after("ni'hao ", LEFT, "Test", ENTER), "你 Test 好")
        self.assertEqual(self.text_after("ni'hao ", LEFT, "Test,"), "你 Test，好")
        self.assertEqual(self.text_after("ni'hao ", LEFT, RIGHT, "Test", ENTER), "你好 Test")
        self.assertEqual(self.text_after("Test", ENTER, "ni'hao["), "Test 你")

    def test_empty_field(self):
        self.assertEqual(self.text_after("AI", ENTER), "AI")
        self.assertEqual(self.text_after("ni ", BACKSPACE, "AI", ENTER), "AI")
        for before_clear in ("ni ", "ni x"):
            with self.subTest(before_clear=before_clear):
                commands = ["OPT\tauto_space\t1", f"KEYS\t{before_clear}", "CLEAR"]
                commands.extend(f"KEY\t{ord(char):x}\t0" for char in "AI ")
                rows = bench.run_probe_session(self.probe, self.user_dir, "lufs_pinyin", commands)
                self.assertEqual(rows[1], ["KEYS", "你"])
                self.assertEqual(rows[-1], ["KEY", "1", "AI"])

    def test_consecutive_chinese_commits(self):
        words = "shangtou liangzhangka de "
        self.assertEqual(self.text_after("Fast ", words), "Fast 上头两张卡的")
        self.assertEqual(self.text_after("FastX ", LEFT, words, RIGHT), "Fast 上头两张卡的 X")

    def test_digit_boundaries(self):
        self.assertEqual(self.text_after("ni 2de "), "你 2 的")
        self.assertEqual(self.text_after("ni ", (0xFFB2, 0), "de "), "你 2 的")
        self.assertEqual(self.text_after("ni'hao ", LEFT, "23", RIGHT), "你 23 好")
        self.assertEqual(self.text_after("ni 2.5de "), "你 2.5 的")
        self.assertEqual(self.text_after("mixdigit "), "第 2 张U盘")
        self.assertEqual(self.text_after("ni 2de ", auto_space=False), "你2的")
        self.assertEqual(self.text_after("ni2"), self.text_after("ni2", auto_space=False))

    def test_repeated_separator(self):
        for extra in range(4):
            with self.subTest(extra=extra):
                spaces = " " * max(1, extra)
                self.assertEqual(
                    self.text_after("ni'hao ", LEFT, "Test" + " " * (1 + extra)),
                    "你 Test" + spaces + "好",
                )
                self.assertEqual(self.text_after("Test", ENTER, " " * (1 + extra) + "de "), "Test" + spaces + "的")
                self.assertEqual(self.text_after(*SWITCH, "Test" + " " * (1 + extra)), "Test" + spaces)
        self.assertEqual(self.text_after("   AI", ENTER), "   AI")
        self.assertEqual(self.text_after("Test", ENTER, "  de ", auto_space=False), "Test  的")

    def test_ascii_switch_and_shift_capitalization(self):
        self.assertEqual(
            self.text_after("ni'hao ", *SWITCH, SHIFT_DOWN, SHIFT_T, SHIFT_UP, "est", *SWITCH, "ni'hao "),
            "你好 Test 你好",
        )
        self.assertEqual(self.text_after("ni'hao hei", *SWITCH, "Test"), "你好 heiTest")
        self.assertEqual(self.text_after("ni'hao ", LEFT, *SWITCH, "Test", *SWITCH), "你 Test 好")
        self.assertEqual(self.text_after("ni'hao ", LEFT, *SWITCH, "Test", ENTER), "你 Test\n好")

    def test_schema_consistency(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                chinese = bench.load_schema_encoder(schema)("ni hao")
                self.assertEqual(self.text_after(chinese + " ", *SWITCH, "Test", schema=schema), "你好 Test")
                self.assertEqual(self.text_after(chinese + " 2" + chinese + " ", schema=schema), "你好 2 你好")


if __name__ == "__main__":
    unittest.main()
