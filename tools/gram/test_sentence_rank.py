"""整句重排的语料隔离与 Python 编译器到 Lua 过滤器的往返验证。"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np

GRAM_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GRAM_DIR))
import sentence_rank as rank


class SentenceRankTests(unittest.TestCase):
    def test_document_frequency_respects_phrase_boundaries_and_split(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "source.tsv"
            path.write_text("a\t天气\t天气\n" * 3 + "a\t冬天\n" + "a\t秋天\n", encoding="utf-8")
            keys, scale = rank.source_keys(path, root / "counts")
            self.assertEqual(np.count_nonzero(keys == ord("气")), 3)
            self.assertNotIn(ord("气") << 16 | ord("天"), keys)
            self.assertNotIn(ord("冬"), keys)
            kept, rates = next(rank.merge_counts([(keys, scale)]))
            self.assertNotIn(ord("秋"), kept)
            self.assertAlmostEqual(rates[kept == ord("天")].item(), 4 * scale, places=5)
            del keys

    def test_signed_scores_and_block_boundaries(self):
        # 同一首字下跨过二元块，末尾前缀的后继跨过两个三元块。
        pairs = [(ord("山") << 16) | (0x4e00 + j) for j in range(9)]
        triples = [(pairs[-1] << 16) | (0x5000 + j) for j in range(33)]
        keys = np.array(pairs + triples, dtype=np.uint64)
        scores = np.array([-128] * len(pairs) + [-1, 0, 127] * 11, dtype=np.int8)
        with tempfile.TemporaryDirectory() as td:
            model = Path(td) / "rank.bin"
            rank.write_model(model, keys, scores)
            np.testing.assert_array_equal(rank.positive_triples(model), triples[2::3])

    @unittest.skipUnless(shutil.which("lua"), "需要 Lua 5.3 或更高版本")
    def test_ranking_preserves_prefixes_and_handles_missing_or_truncated_models(self):
        program = """
            rime_api = { get_user_data_dir = function() return arg[1] end }
            local rank = dofile(arg[2])
            local env = {}
            rank.init(env)
            local function sentence(text)
                return { type = "sentence", text = text, start = 0, _end = 12,
                    to_sentence = function() return {weight = -5} end }
            end
            local a, b = sentence("长江睡"), sentence("长江水")
            local prefix = {type = "phrase", text = "长江"}
            local stream = {a, b, prefix}
            local input = {iter = function()
                local index = 0
                return function() index = index + 1 return stream[index] end
            end}
            local output = {}
            function yield(c) table.insert(output, c) end
            rank.func(input, env)
            assert(#output == 2 and output[2] == prefix)
            assert(output[1] == (arg[3] == "ranked" and b or a))
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "source.tsv"
            path.write_text("a\t长江水\n" * 8, encoding="utf-8")
            model = root / "lua/sentence_rank.bin"
            module = GRAM_DIR.parents[1] / "lua/sentence_rank.lua"
            command = ["lua", "-", str(root), str(module)]
            subprocess.run([*command, "fallback"], input=program, text=True, check=True)
            rank.build([path], model)
            subprocess.run([*command, "ranked"], input=program, text=True, check=True)
            model.write_bytes(model.read_bytes()[:-1])
            subprocess.run([*command, "fallback"], input=program, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
