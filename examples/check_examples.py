"""Offline checks for the published examples. No model or network required."""
from collections import Counter
from fractions import Fraction as F
from itertools import permutations
from math import comb
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import subprocess
import sys
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
CASES = ("materials", "ar1-review", "prediction-followup", "circuit",
         "friction", "roads", "stairs", "pointers")


def page(name):
    return (ROOT / (name + ".md")).read_text(encoding="utf-8")


def moments(c, a, noise_variance):
    mean = F(c) / (1 - a)
    variance = F(noise_variance) / (1 - a * a)
    return mean, variance, a * variance, a * a * variance


class Examples(unittest.TestCase):
    def test_pages_and_links(self):
        guide = page("README")
        for name in CASES:
            self.assertIn(f"]({name}.md)", guide)
            text = page(name)
            self.assertEqual(text.count("学生提问"), 2 if name == "prediction-followup" else 1)
            self.assertEqual(text.count("学生提问"), text.count("试讲回答"))
            self.assertIn("## 怎样核对", text)
            self.assertEqual(text.count("```") % 2, 0)
            self.assertNotIn("$", text)
            self.assertNotRegex(text, r"\\(?:frac|varepsilon|gamma|underbrace|xrightarrow)\b")
            for link in re.findall(r"\]\(([^)]+)\)", text):
                self.assertTrue((ROOT / link).is_file(), link)

    def test_display_equations(self):
        files = set()
        for name in CASES:
            for label, path in re.findall(r"!\[([^\]]+)\]\((equations/[\w-]+\.svg)\)", page(name)):
                with self.subTest(path=path):
                    doc = ET.parse(ROOT / path).getroot()
                    self.assertEqual(doc.findtext("{*}title"), label)
                    self.assertIsNotNone(doc.find(".//{*}path"))
                    self.assertIsNone(doc.find(".//{*}script"))
                    self.assertFalse(any(node.get("data-mml-node") == "merror"
                                         for node in doc.iter()))
                    files.add(path)
        self.assertEqual(len(files), 22)
        self.assertIn("εₜ", page("ar1-review"))
        self.assertIn("Xₜ₋₁", page("ar1-review"))

    def test_materials(self):
        with ZipFile(ROOT / "ar1/lecture.pptx") as deck:
            self.assertIsNone(deck.testzip())
            self.assertIn("slide2.xml", [Path(name).name for name in deck.namelist()])
        self.assertTrue((ROOT / "ar1/practice.pdf").read_bytes().startswith(b"%PDF-"))
        self.assertIn("一步预测是 14", (ROOT / "ar1/classroom.srt").read_text(encoding="utf-8"))
        slots = re.findall(r"\| (\d+)–(\d+) 分钟", page("materials"))
        self.assertEqual([(int(a), int(b)) for a, b in slots],
                         [(0, 5), (5, 15), (15, 30), (30, 40)])
        for a, mean, prediction in [(F(4, 5), 10, 14), (F(-4, 5), F(10, 9), -10)]:
            self.assertEqual(2 + a * mean, mean)
            self.assertEqual(2 + a * 15, prediction)

    def test_ar1(self):
        self.assertEqual(moments(3, F(1, 2), 3), (6, 4, 2, 1))
        self.assertEqual(moments(4, F(3, 5), 16), (10, 25, 15, 9))
        self.assertEqual(moments(4, F(-3, 5), 16), (F(5, 2), 25, -15, 9))
        self.assertEqual(moments(5, F(-1, 4), 15), (4, 16, -4, 1))
        mean, var, lag1, lag2 = moments(6, F(-1, 2), 9)
        self.assertEqual((mean, var, lag1, lag2), (4, 12, -6, 3))
        self.assertEqual((lag1 / var, lag2 / var), (F(-1, 2), F(1, 4)))

    def test_prediction_followup(self):
        for c, a, mean, prediction in [(2, F(3, 5), 5, 8), (2, F(-3, 5), F(5, 4), -4),
                                       (8, F(-3, 5), 5, 2)]:
            self.assertEqual(c + a * mean, mean)
            self.assertEqual(mean + a * (10 - mean), prediction)

    def test_circuit(self):
        # Cross-check the node equations using equivalent resistances.
        for load, voltage in [(4, 8), (1 / (F(1, 4) + F(1, 4)), 6)]:
            self.assertEqual(F(12) * load / (2 + load), voltage)
        self.assertEqual(F(12 - 6, 2), F(6, 4) + F(6, 4))

    def test_friction(self):
        friction = 18 - 23
        self.assertEqual(friction, -5)
        self.assertLess(abs(friction), 6)
        self.assertEqual(23 + friction - 18, 0)

    def test_roads(self):
        edges = ("AB_1", "AB_2", "AC", "BC", "BD", "CD_1", "CD_2")
        label = re.search(r"!\[([^]]+)\]\(equations/roads-4\.svg\)", page("roads")).group(1)
        label = label.replace("₁", "_1").replace("₂", "_2")
        route = re.findall(r"—([A-D]{2}(?:_[12])?)→ ([A-D])", label)
        self.assertCountEqual([edge for edge, end in route], edges)
        start = label[0]
        here = start
        for road, end in route:
            self.assertCountEqual(road[:2], here + end)
            here = end
        self.assertEqual({start, here}, {"A", "D"})

        # Exhaust all 4 * 7! possibilities, keeping parallel roads distinct.
        routes = Counter()
        for start in "ABCD":
            for order in permutations(edges):
                here = start
                for road in order:
                    if here not in road[:2]:
                        break
                    here = road[1] if here == road[0] else road[0]
                else:
                    routes[start, here] += 1
        self.assertEqual(routes, {("A", "D"): 44, ("D", "A"): 44})

    def test_stairs(self):
        # Run the reviewed Python file, never arbitrary code from Markdown.
        code = (ROOT / "stairs.py").read_text(encoding="utf-8").strip()
        self.assertIn(code, page("stairs"))
        output = subprocess.check_output([sys.executable, "-I", str(ROOT / "stairs.py")],
                                         text=True, timeout=10)
        # k double steps give n-k steps of which k are doubles.
        total = sum(comb(5 - k, k) for k in range(3))
        self.assertEqual(int(output.strip()), total)

    def test_pointers(self):
        # Both variables refer to one cell. Model the two writes without a C compiler.
        x = [3]
        p = q = x
        p[0] = 8
        first = q[0]
        q[0] += 2
        output = f"{first}\n{x[0]} {p[0]} {q[0]}"
        self.assertIn("\n" + output + "\n", page("pointers"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
