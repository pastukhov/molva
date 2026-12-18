import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from molva.evaluation import blind, freeze, read, score
from molva.study import Config, material, run, save


class Study(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.out = self.base / "out"

    def test_full(self):
        config = self.base / "study.yaml"
        config.write_text(
            "model: demo\nquestion: test\ndomain: Chat\ninputs: [sample]\nprofile: full\ncount: 1\nusd_per_million: [1, 2]"
        )
        (self.base / "sample").write_text("PRODUCT")
        calls = []

        async def post(client, url, json):
            self.assertEqual(json["model"], "demo")
            prompt = json["messages"][1]["content"]
            calls.append(prompt)
            if "history" in prompt and "Синтетический респондент" in prompt:
                self.assertNotIn("PRODUCT", prompt)
                if "P22" in prompt:
                    self.assertTrue((self.out / "frozen.json").exists())
                result = {"profile": "person", "history": ["a", "b"]}
            elif "Продолжи" in prompt:
                self.assertIn("PRODUCT", prompt)
                self.assertNotIn("P01", prompt)
                result = {"status": "complete", "answers": ["a", "b", "c"]}
            elif "контрпример" in prompt:
                result = {"counterexample": "no", "experiment": "test"}
            else:
                self.assertIn("PRODUCT", prompt)
                result = [
                    {
                        "scenario": "s",
                        "evidence": "e",
                        "sources": ["P01"] if "P01" in prompt else [],
                    }
                ]
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={
                    "model": "demo",
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                    "choices": [{"message": {"content": dumps(result)}}],
                },
            )

        dumps = json.dumps
        with patch.object(httpx.AsyncClient, "post", post):
            asyncio.run(run(config, self.out, "http://localhost:1234/v1", "secret"))
        self.assertEqual(len(calls), 64)
        self.assertEqual(len(read(self.out / "holdout.json")), 9)
        self.assertNotIn("secret", (self.out / "plan.json").read_text())
        blind(self.out)
        self.assertNotIn("P01", (self.out / "cases.json").read_text())
        self.assertEqual(len(read(self.out / "cases.json")), 3)
        verdict = self.base / "results"
        save(
            verdict,
            {
                c: {"status": "unknown", "reason": "pending"}
                for c in read(self.out / "key.json")
            },
        )
        self.assertEqual(score(self.out, verdict)[0]["usd"], 64 * 9 / 1e6)

    def test_archive(self):
        root = self.base
        for method in ["plain", "molva"]:
            save(
                root / (method + ".json"),
                [{"scenario": s, "evidence": "file"} for s in ["a", "b"]],
            )
        freeze(root)
        group = root / "groups"
        save(group, [["plain:1", "plain:2"]])
        with self.assertRaises(ValueError):
            blind(root, group)
        group.write_text('[["plain:1","molva:1"]]')
        blind(root, group, 42)
        key = read(root / "key.json")
        singles = [c for c, g in key.items() if len(g) == 1]
        save(root / "families", [singles])
        verdict = root / "verdict"
        save(verdict, {})
        with self.assertRaises(ValueError):
            score(root, verdict)
        verdict.write_text(
            json.dumps(
                {
                    c: {
                        "status": "observed" if c in singles else "unknown",
                        "reason": "test",
                    }
                    for c in key
                }
            )
        )
        report, _ = score(root, verdict, root / "families")
        self.assertIsNone(report["usd"])
        for stats in report["methods"].values():
            self.assertEqual(
                (stats["unique"], stats["unknown"], stats["unique_families"]), (1, 1, 0)
            )
        (root / "cases.json").write_text("{}")
        with self.assertRaises(ValueError):
            score(root, verdict)
        (root / "plain.json").write_text("[]")
        with self.assertRaises(ValueError):
            blind(root)

    def test_inputs(self):
        with self.assertRaises(ValueError):
            material(self.base, ["../outside"])
        with self.assertRaises(ValueError):
            Config(model="m", question="q", domain="d", inputs=["x"], count=0)
        (self.base / "image.png").write_bytes(b"test")
        self.assertTrue(
            material(self.base, ["image.png"])[0][0]["image_url"]["url"].startswith(
                "data:image/png;base64,"
            )
        )
