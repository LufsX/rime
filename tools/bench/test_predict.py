import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import run_bench as bench


SCHEMAS = bench.ALL_SCHEMAS if os.environ.get("RIME_BENCH_ALL_SCHEMAS") else ("lufs_pinyin",)


@unittest.skipUnless(bench.LIBRIME_DYLIB.is_file(), "Squirrel librime is required")
class PredictionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = bench.ensure_probe()
        temp = tempfile.TemporaryDirectory(prefix="rime-predict-test-")
        cls.addClassCleanup(temp.cleanup)
        cls.user_dir = Path(temp.name)
        ok, prisms = bench.build_temp_user_dir(cls.user_dir, bench.ROOT / "qwen-zh-hans.gram", schemas=SCHEMAS)
        if not ok:
            raise RuntimeError(f"Schema deployment failed ({prisms})")

    def test_prediction_matches_script(self):
        for schema in SCHEMAS:
            with self.subTest(schema=schema):
                code = bench.load_schema_encoder(schema)("ruan jian")
                rows = bench.run_probe_session(self.probe, self.user_dir, schema, [
                    "OPT\ttraditionalization\t0",
                    f"PRED\t4\t{code}\t软件",
                    "OPT\ttraditionalization\t1",
                    f"PRED\t4\t{code}\t軟件",
                ])
                self.assertEqual(rows[1], ["PRED", "1", "更新|怎么用|装好了|有问题"])
                self.assertEqual(rows[3], ["PRED", "1", "更新|怎麼用|裝好了|有問題"])

    def test_switch_script_while_prediction_menu_is_open(self):
        for schema in SCHEMAS:
            code = bench.load_schema_encoder(schema)("an zhuang")
            for start, commit, prediction in [(0, "安装", "軟件"), (1, "安裝", "软件")]:
                with self.subTest(schema=schema, start=start):
                    rows = bench.run_probe_session(self.probe, self.user_dir, schema, [
                        f"OPT\ttraditionalization\t{start}",
                        "OPT\tprediction\t1",
                        f"KEYS\t{code} ",
                        f"OPT\ttraditionalization\t{1 - start}",
                        "KEY\t31\t0",
                        "KEY\t31\t0",
                    ])
                    self.assertEqual(rows[2], ["KEYS", commit])
                    self.assertEqual(rows[4:], [["KEY", "1", prediction], ["KEY", "0", ""]])

    def test_taiwan_conversion_uses_original_candidate(self):
        with tempfile.TemporaryDirectory(prefix="rime-predict-taiwan-test-") as temp:
            user_dir = Path(temp)
            ok, prisms = bench.build_temp_user_dir(user_dir, bench.ROOT / "qwen-zh-hans.gram")
            if not ok:
                raise RuntimeError(f"Schema deployment failed ({prisms})")
            (user_dir / "lufs_pinyin.custom.yaml").write_text(
                "patch:\n  traditionalize/opencc_config: s2twp.json\n", encoding="utf-8"
            )
            subprocess.run(
                [bench.RIME_DEPLOYER, "--build", user_dir, bench.SQUIRREL_SHARED],
                capture_output=True, check=True,
            )
            rows = bench.run_probe_session(self.probe, user_dir, "lufs_pinyin", [
                "OPT\ttraditionalization\t1",
                "PRED\t4\truanjian\t軟體",
                "PRED\t4\truanti\t軟體",
            ])
            self.assertEqual(rows[1], ["PRED", "1", "更新|怎麼用|裝好了|有問題"])
            self.assertEqual(rows[2][:2], ["PRED", "1"])
            self.assertEqual(rows[2][2].split("|")[0], "動物")

            # 著 itself is a prediction key. Selecting the converted 着 must end the menu.
            rows = bench.run_probe_session(self.probe, user_dir, "lufs_pinyin", [
                "OPT\ttraditionalization\t1",
                "OPT\tprediction\t1",
                "KEYS\tdichui ",
                "KEY\t31\t0",
                "KEY\t31\t0",
            ])
            self.assertEqual(rows[2:], [["KEYS", "低垂"], ["KEY", "1", "著"], ["KEY", "0", ""]])
