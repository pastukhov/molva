import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml

from molva.evaluation import blind, freeze, read, score
from molva.study import run, save


def finding(text, refs=None, category="defect"):
    return {
        "scenario": text,
        "evidence": "file",
        "category": category,
        "sources": refs or [],
    }


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "run"
        (self.root / "public").write_text("unused " * 240 + "travel bags")
        (self.root / "code").write_text("INTERNAL")
        self.opts = {"patience": 1, "interview_inputs": ["public"], "excerpts": 1}
        self.cfg = {
            "model": "demo",
            "domain": "shopping",
            "question": "test",
            "inputs": ["code", "public"],
            "count": 2,
            "profile": "adaptive",
            "usd_per_million": [1, 2],
            "adaptive": self.opts,
        }
        self.batches = [
            [finding("Lost bag", ["P01"], "need")],
            [finding("LOST BAG!", ["P06"])],
        ]
        self.calls = []
        self.usage = {"prompt_tokens": 50, "completion_tokens": 10}

    def launch(self):
        path = self.root / "study.yaml"
        path.write_text(yaml.safe_dump(self.cfg))
        encode = json.dumps

        async def post(client, url, json):
            prompt = json["messages"][1]["content"]
            self.calls.append(prompt)
            self.assertGreater(json["max_tokens"], 0)
            if len(self.calls) == 1:
                self.assertIn("INTERNAL", prompt)
                result = [finding("A"), finding("B")]
            elif self.cfg["profile"] == "combined" and len(self.calls) == 2:
                self.assertIn("Проведи продуктовый аудит", prompt)
                result = getattr(self, "audit", [finding("A"), finding("C")])
            elif "history" in prompt and "Синтетический респондент" in prompt:
                self.assertNotIn("INTERNAL", prompt)
                self.assertNotIn("travel bags", prompt)
                result = {"profile": "travel", "history": ["bags", "bags"]}
            elif "Продолжи" in prompt:
                self.assertNotIn("INTERNAL", prompt)
                self.assertIn("travel bags", prompt)
                self.assertIn("public@1600", prompt)
                self.assertNotIn("P01", prompt)
                result = {"status": "complete", "answers": ["a", "b", "c"]}
            else:
                self.assertEqual(
                    "INTERNAL" in prompt, "code" in self.opts.get("analysis_inputs", [])
                )
                result = self.batches.pop(0)
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={
                    "model": "demo",
                    "usage": self.usage,
                    "choices": [{"message": {"content": encode(result)}}],
                },
            )

        with patch.object(httpx.AsyncClient, "post", post):
            asyncio.run(run(path, self.out, "http://localhost:1234/v1", None))

    def test_combined_controls_and_cost(self):
        self.cfg["profile"] = "combined"
        self.batches[0].append(finding("C!", ["P02"]))
        self.launch()
        self.assertEqual(len(self.calls), 24)
        self.assertEqual(
            [r["scenario"] for r in read(self.out / "combined.json")], ["Lost bag", "A"]
        )
        self.assertIn('"known": ["A", "B", "C"]', self.calls[12])
        blind(self.out)
        cases = read(self.out / "cases.json")
        self.assertEqual(len(cases), 4)
        save(
            self.root / "results",
            {
                cid: {"status": "observed", "reason": "test", "category": "defect"}
                for cid in cases
            },
        )
        report, _ = score(self.out, self.root / "results")
        self.assertEqual(report["verified_categories"]["combined"]["unique_defects"], 1)
        self.assertAlmostEqual(
            report["combined"]["incremental_usd_per_unique_defect"], 22 * 70 / 1e6
        )
        self.assertAlmostEqual(report["usd"], 24 * 70 / 1e6)

    def test_combined_rejects_duplicate_audit(self):
        self.cfg["profile"] = "combined"
        self.audit = [finding("B"), finding("b!")]
        with self.assertRaisesRegex(ValueError, "Invalid audit"):
            self.launch()
        self.assertFalse((self.out / "frozen.json").exists())

    def test_saturation_and_scoring(self):
        self.launch()
        self.assertEqual(len(self.calls), 23)
        self.assertEqual(read(self.out / "progress.json")["stop"], "saturation")
        self.assertEqual(len(read(self.out / "interviews.json")), 10)
        blind(self.out)
        cases = read(self.out / "cases.json")
        self.assertEqual(len(cases), 3)
        for row in cases.values():
            self.assertEqual(set(row), {"scenario", "evidence"})
        save(
            self.root / "results",
            {k: {"status": "observed", "reason": "test"} for k in cases},
        )
        report, _ = score(self.out, self.root / "results")
        self.assertEqual(report["methods"]["adaptive"]["unique"], 1)
        self.assertAlmostEqual(report["adaptive"]["incremental_usd"], 22 * 70 / 1e6)
        self.assertAlmostEqual(report["usd"], 23 * 70 / 1e6)
        self.assertEqual(
            report["predicted_categories"]["adaptive:1"]["category"], "need"
        )

    def test_price_stop(self):
        self.opts["max_usd_per_new"] = 0.0001
        self.launch()
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(read(self.out / "progress.json")["stop"], "max_usd_per_new")

    def test_limit_before_first_call(self):
        self.opts["max_usd"] = 0.00001
        with self.assertRaisesRegex(ValueError, "Budget"):
            self.launch()
        self.assertFalse(self.calls)
        self.assertFalse((self.out / "frozen.json").exists())

    def test_token_limit(self):
        self.opts["max_tokens"] = 1
        with self.assertRaisesRegex(ValueError, "Budget"):
            self.launch()
        self.assertFalse(self.calls)

    def test_missing_usage(self):
        self.usage = {}
        with self.assertRaisesRegex(ValueError, "usage"):
            self.launch()
        self.assertEqual(len(self.calls), 1)

    def test_bad_source(self):
        self.batches = [[finding("unknown", ["P06"])]]
        with self.assertRaisesRegex(ValueError, "attribution"):
            self.launch()

    def test_invalid_budget(self):
        self.opts["max_usd"] = 3
        del self.cfg["usd_per_million"]
        with self.assertRaisesRegex(ValueError, "prices"):
            self.launch()
        self.assertFalse(self.out.exists())

    def test_four_arms(self):
        for m in ["plain", "audit", "molva", "adaptive"]:
            save(self.root / (m + ".json"), [finding(m)])
        freeze(self.root)
        blind(self.root)
        self.assertEqual(len(read(self.root / "cases.json")), 4)

    def test_verified_categories_separate_from_prediction(self):
        self.launch()
        blind(self.out)
        verdicts = {
            cid: {
                "status": "observed",
                "reason": "test",
                "category": "defect" if row["scenario"] == "Lost bag" else "other",
            }
            for cid, row in read(self.out / "cases.json").items()
        }
        save(self.root / "results", verdicts)
        report, _ = score(self.out, self.root / "results")
        self.assertEqual(
            report["predicted_categories"]["adaptive:1"]["category"], "need"
        )
        self.assertEqual(report["verified_categories"]["adaptive"]["unique_defects"], 1)
        self.assertEqual(report["adaptive"]["usd_per_unique_defect"], report["usd"])

    def test_only_audit_matches_do_not_count_as_unique(self):
        self.batches = [[]]
        self.launch()
        blind(self.out)
        save(
            self.root / "results",
            {
                cid: {"status": "observed", "reason": "verified", "category": "ux"}
                for cid in read(self.out / "cases.json")
            },
        )
        report, _ = score(self.out, self.root / "results")
        self.assertEqual(report["cases"], 2)
        self.assertIsNone(report["adaptive"]["usd_per_unique_defect"])
        self.assertIsNone(report["adaptive"]["usd_per_unique_observation"])

    def test_invalid_allowlist(self):
        self.opts["interview_inputs"] = ["missing"]
        with self.assertRaisesRegex(ValueError, "must belong"):
            self.launch()
        self.assertFalse(self.calls)

    def test_unexpected_overrun_blocks_further_calls(self):
        self.opts["max_tokens"] = 10000
        self.usage["prompt_tokens"] = 11000
        with self.assertRaisesRegex(ValueError, "Budget"):
            self.launch()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read(self.out / "progress.json")["stop"], "budget_overrun")

    def test_screenshots_rotate_even_when_text_matches_more_words(self):
        from molva.adaptive import select
        from molva.study import Config, material

        for name in ("first.png", "next.png"):
            (self.root / name).write_bytes(b"fixture")
        self.opts.update(
            excerpts=2, interview_inputs=["public", "first.png", "next.png"]
        )
        self.cfg["inputs"] += ["first.png", "next.png"]
        path = self.root / "study.yaml"
        path.write_text(yaml.safe_dump(self.cfg))
        cfg = Config.load(path)
        parts, _ = material(self.root, cfg.inputs)
        for i, image in enumerate(("first.png", "next.png")):
            _, refs = select(cfg, parts, {"profile": "unused travel bags"}, i)
            self.assertIn(image, refs)
            self.assertIn("public@1600", refs)

    def test_completed_batch_preserved_if_next_is_too_expensive(self):
        self.opts["max_usd"] = 0.1
        self.usage["prompt_tokens"] = 5000
        self.launch()
        self.assertEqual(len(self.calls), 12)
        self.assertEqual(read(self.out / "progress.json")["stop"], "max_usd")
        self.assertTrue((self.out / "frozen.json").exists())

    def test_analysis_files_are_not_sent_to_respondents(self):
        self.opts["analysis_inputs"] = ["code"]
        self.batches = [[]]
        self.launch()
        self.assertEqual(len(self.calls), 12)
