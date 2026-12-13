"""验证量化和裁剪经过真实 .gram 编译、导出后仍符合各档规则。"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compact
import sentence_rank


class CompactTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.base = self.root / "full.gram"
        self.rank = self.root / "rank.bin"
        self.builder = compact.ensure_builder()
        table = self.root / "input.tsv"
        table.write_text(
            "长江\t115555\n长江大桥\t130987\n长江大桥上\t111000\n"
            "长江大海\t148999\n山间小路\t149000\n大桥上面\t112900\n"
            "了$\t170321\n海边\t120800\n", encoding="utf-8",
        )
        subprocess.run([self.builder, "build", table, self.base], check=True)
        docs = self.root / "training.tsv"
        docs.write_text("a\t长江大桥\t大桥上\n" * 4, encoding="utf-8")
        sentence_rank.build([docs], self.rank)

    def entries(self, model):
        table = self.root / "check.tsv"
        subprocess.run([self.builder, "dump", model, table], check=True)
        rows = table.read_text(encoding="utf-8").splitlines()
        return {key: int(value) for key, value in (line.split("\t") for line in rows)}

    def test_quantize_only_leaves_and_rebuild_from_standard(self):
        standard = self.root / "standard.gram"
        compact.build(self.base, standard, "standard")
        mini = {"长江": 115555, "长江大桥": 130000, "山间小路": 150000, "了$": 170321, "海边": 120000}
        lite = {**mini, "长江大海": 148000, "大桥上面": 112000}
        complete = {**lite, "长江大桥": 130987, "长江大桥上": 112000}
        for profile, expected in (("standard", complete), ("lite", lite), ("mini", mini)):
            with self.subTest(profile=profile):
                direct = self.root / f"{profile}.gram"
                rebuilt = self.root / f"rebuilt-{profile}.gram"
                if profile != "standard":
                    compact.build(self.base, direct, profile, self.rank)
                compact.build(standard, rebuilt, profile, self.rank)
                self.assertEqual(self.entries(direct), expected)
                self.assertEqual(rebuilt.read_bytes(), direct.read_bytes())

    def test_invalid_rank_and_existing_output_leave_no_partial_model(self):
        target = self.root / "mini.gram"
        original = self.base.read_bytes()
        with self.assertRaises(FileExistsError):
            compact.build(self.base, self.base, "lite")
        self.assertEqual(self.base.read_bytes(), original)
        data = self.rank.read_bytes()
        for broken in (b"", b"bad" + data[3:], data[:-1]):
            self.rank.write_bytes(broken)
            with self.assertRaises(ValueError):
                compact.build(self.base, target, "mini", self.rank)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
