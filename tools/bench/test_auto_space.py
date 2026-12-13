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
KP_ENTER = (0xFF8D, 0)
LINEFEED = (0xFF0A, 0)
BACKSPACE = (0xFF08, 0)
LEFT = (0xFF51, 0)
RIGHT = (0xFF53, 0)
CAPS_LOCK = (0xFFE5, 0)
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
            phrases.write(
                "\n第2张U盘\tmixdigit\t100\n"
                "C++语言\tcpplang\t100\n"
                "50%通过\tpctpass\t100\n"
                "你好<div>标签\thtmltag\t100\n"
                "你好</div>标签\thtmlend\t100\n"
            )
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
            elif (code, 0) in (ENTER, KP_ENTER, LINEFEED) or 0x20 <= code <= 0x7E:
                char = "\n" if (code, 0) in (ENTER, KP_ENTER, LINEFEED) else chr(code)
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
        # 退格取消光标中待上屏英文后，左右邻字应保持完整（继续输入英文、数字或中文都正确）
        self.assertEqual(self.text_after("ni'hao ", LEFT, *SWITCH, "a", BACKSPACE, *SWITCH, "de "), "你的好")
        self.assertEqual(self.text_after("ni'hao ", LEFT, *SWITCH, "a", BACKSPACE, "b", *SWITCH), "你 b 好")
        self.assertEqual(self.text_after("ni'hao ", LEFT, *SWITCH, "a", BACKSPACE, *SWITCH, "9", RIGHT), "你 9 好")

    def test_clear_after_navigation_or_modifier_during_composing(self):
        # 编码态按导航键或修饰键后前端直接 CLEAR（焦点切换），新输入框开头不得残留旧邻字误加空格
        for schema, code in (("lufs_pinyin", "9hao"), ("lufs_flypy", "9hc")):
            if schema not in SCHEMAS:
                continue
            jiu = "jiu " if schema == "lufs_pinyin" else "jq "
            for extra_key in (RIGHT, SHIFT_DOWN, (0xFFE3, 4)):
                with self.subTest(schema=schema, extra_key=extra_key):
                    commands = [
                        "OPT\tauto_space\t1",
                        *(f"KEY\t{ord(c):x}\t0" for c in code),
                        f"KEY\t{extra_key[0]:x}\t{extra_key[1]:x}",
                        "CLEAR",
                        *(f"KEY\t{ord(c):x}\t0" for c in jiu),
                    ]
                    rows = bench.run_probe_session(self.probe, self.user_dir, schema, commands)
                    self.assertEqual(rows[-1], ["KEY", "1", "就"])

    def test_newline_and_suffix_boundaries(self):
        # 各类换行键（含 Shift+Return / KP_Enter / Linefeed）后接中文绝不误加前导空格
        self.assertEqual(self.text_after("9", ENTER, "jiu "), "9\n就")
        self.assertEqual(self.text_after("9", (0xFF0D, 1), "jiu "), "9\n就")
        self.assertEqual(self.text_after("9", KP_ENTER, "jiu "), "9\n就")
        self.assertEqual(self.text_after("9", LINEFEED, "jiu "), "9\n就")
        self.assertEqual(self.text_after("9", ENTER, BACKSPACE, "jiu "), "9 就")
        # 模拟 Telegram 等应用拦截 Shift+Return / Option+Return / Control+Return，只漏过修饰键本身
        self.assertEqual(self.text_after("9", (0xFFE1, 1), (0xFFE1, 0x40000000), "jiu "), "9就")
        self.assertEqual(self.text_after("9", (0xFFE9, 8), (0xFFE9, 0x40000000), "jiu "), "9就")
        self.assertEqual(self.text_after("9", (0xFFE3, 4), (0xFFE3, 0x40000000), "jiu "), "9就")
        # 正常 Shift_L 打大写字母时仍保留前导空格
        self.assertEqual(self.text_after("ni'hao ", (0xFFE1, 1), SHIFT_T, (0xFFE1, 0x40000000), "est", ENTER), "你好 Test")
        # 编码态下 Alt+Return 和 Linefeed 不应意外提交原码
        for key in ((0xFF0D, 8), LINEFEED):
            with self.subTest(key=key):
                commands = [
                    "OPT\tauto_space\t1",
                    *(f"KEY\t{ord(c):x}\t0" for c in "ni hao"),
                    f"KEY\t{key[0]:x}\t{key[1]:x}",
                    f"KEY\t{ord(' '):x}\t0",
                ]
                rows = bench.run_probe_session(self.probe, self.user_dir, "lufs_pinyin", commands)
                self.assertEqual(rows[-2], ["KEY", "0", ""])
                self.assertEqual(rows[-1], ["KEY", "1", "好"])
        # 技术/单位后缀（C++ / C# / 50%）与 HTML 标签边界自动补空格
        self.assertEqual(self.text_after("ni'hao ", "C++ ", "yuyan "), "你好 C++ 语言")
        self.assertEqual(self.text_after("ni'hao ", *SWITCH, "C#", *SWITCH, "yuyan "), "你好 C# 语言")
        self.assertEqual(self.text_after("ni'hao ", "50%", "tongguo "), "你好 50% 通过")
        self.assertEqual(self.text_after("ni'hao ", LEFT, "50% ", RIGHT), "你 50% 好")
        self.assertEqual(self.text_after("ni'hao ", "<div> ", "biaoqian "), "你好 <div> 标签")
        self.assertEqual(self.text_after("cpplang "), "C++ 语言")
        self.assertEqual(self.text_after("pctpass "), "50% 通过")
        self.assertEqual(self.text_after("htmltag "), "你好 <div> 标签")
        self.assertEqual(self.text_after("htmlend "), "你好 </div> 标签")
        # 孤立符号不误加空格
        self.assertEqual(self.text_after("ni'hao ", *SWITCH, "#", *SWITCH, "jiu "), "你好#就")

    def test_prediction_with_leading_space(self):
        # auto_space 在英文/数字/后缀后补前导空格时，简体模式联想仍应查原始候选且保留空格
        for seq, expected in (
            ("C++ xi'an 1", "C++ 西安旅游"),
            ("50%xi'an 1", "50% 西安旅游"),
            ("<div> xi'an 1", "<div> 西安旅游"),
            ("9xi'an 1", "9 西安旅游"),
        ):
            with self.subTest(seq=seq):
                commands = [
                    "OPT\tauto_space\t1",
                    "OPT\tprediction\t1",
                    *(f"KEY\t{ord(c):x}\t0" for c in seq),
                ]
                rows = bench.run_probe_session(self.probe, self.user_dir, "lufs_pinyin", commands)[2:]
                committed = "".join(r[2] for r in rows)
                self.assertEqual(committed, expected)

    def test_caps_lock_resets_without_ascii_composer(self):
        # 默认未启用 ascii_composer 时，Caps_Lock 切系统英文输入法应清空邻字，防止外部换行后误加空格
        with tempfile.TemporaryDirectory(prefix="rime-space-default-") as tmp:
            udir = Path(tmp)
            ok, prisms = bench.build_temp_user_dir(udir, bench.ROOT / "qwen-zh-hans.gram", schemas=("lufs_pinyin",))
            self.assertTrue(ok, f"Deploy failed: {prisms}")
            events = [(ord("9"), 0), CAPS_LOCK, CAPS_LOCK, *((ord(c), 0) for c in "jiu ")]
            cmds = ["OPT\tauto_space\t1", *(f"KEY\t{c:x}\t{m:x}" for c, m in events)]
            rows = bench.run_probe_session(self.probe, udir, "lufs_pinyin", cmds)[1:]
            committed = "".join(r[2] for r in rows)
            self.assertEqual(committed, "9就")

    def test_schema_consistency(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                chinese = bench.load_schema_encoder(schema)("ni hao")
                self.assertEqual(self.text_after(chinese + " ", *SWITCH, "Test", schema=schema), "你好 Test")
                self.assertEqual(self.text_after(chinese + " 2" + chinese + " ", schema=schema), "你好 2 你好")


if __name__ == "__main__":
    unittest.main()
