"""Offline unit and conformance tests for UzhiDecideAdapter."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jevbench.adapters.conformance import check_adapter
from jevbench.adapters.uzhi_decide import (
    LATENT_REG_TOKENS,
    OPTION_ANCHORS,
    SCORE_SYS,
    SYSTEMONE_SYS,
    UzhiDecideAdapter,
)
from jevbench.cli import main as cli_main
from jevbench.tasks import Task


def _make_task(
    kind: str = "choice",
    criteria=None,
    labels=None,
    state=None,
    expected="gold-must-not-leak",
) -> Task:
    if criteria is None and kind == "choice":
        criteria = {"a": "Alpha", "b": "Beta"}
    if labels is None:
        labels = ["no", "yes"] if kind == "noul" else (["0", "1", "2"] if kind == "score" else ["a", "b"])
    return Task(
        id="private-id-must-not-leak",
        family="secret-family-must-not-leak",
        state={"text": "Evidence"} if state is None else state,
        question={"type": kind, "instructions": "Decide this.", "criteria": criteria},
        labels=labels,
        expected=expected,
        split="private",
        provenance={"rationale": "rationale-must-not-leak"},
    )


def _mock_vllm_response(anchor_logprobs: dict[str, float], model: str = "Uzhi-AI/Uzhi-Decide-4B") -> dict:
    return {
        "id": "cmpl-test",
        "model": model,
        "choices": [
            {
                "text": max(anchor_logprobs, key=anchor_logprobs.get) if anchor_logprobs else "",
                "logprobs": {"top_logprobs": [anchor_logprobs]},
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 1},
    }


class UzhiDecideAdapterTests(unittest.TestCase):
    def test_prompt_mapping_and_zero_leakage(self):
        choice_task = _make_task("choice")
        prompt, labels, anchors = UzhiDecideAdapter.build_prompt(choice_task)
        self.assertEqual(labels, ["a", "b"])
        self.assertEqual(anchors, ["A", "B"])
        self.assertIn(SYSTEMONE_SYS, prompt)
        self.assertIn(LATENT_REG_TOKENS, prompt)
        self.assertIn("A. a: Alpha\nB. b: Beta", prompt)
        self.assertIn("Question (choice):", prompt)
        self.assertNotIn("must-not-leak", prompt)

        noul_task = _make_task(
            "noul",
            criteria={"true": "Within limit", "false": "Over limit"},
            labels=["no", "yes"],
            expected="yes",
        )
        prompt, labels, anchors = UzhiDecideAdapter.build_prompt(noul_task)
        self.assertEqual(labels, ["no", "yes"])
        self.assertEqual(anchors, ["A", "B"])
        self.assertIn("A. No — Over limit\nB. Yes — Within limit", prompt)
        self.assertIn("Answer (A or B):", prompt)
        self.assertNotIn("must-not-leak", prompt)

        score_task = _make_task(
            "score",
            criteria=["Empty", "Partial", "Complete"],
            labels=["0", "1", "2"],
            expected=2,
        )
        prompt, labels, anchors = UzhiDecideAdapter.build_prompt(score_task)
        self.assertEqual(labels, ["0", "1", "2"])
        self.assertEqual(anchors, ["A", "B", "C"])
        self.assertIn(SCORE_SYS, prompt)
        self.assertIn("A. Score 0: Empty\nB. Score 1: Partial\nC. Score 2: Complete", prompt)
        self.assertIn("Answer (A..C):", prompt)
        self.assertNotIn("must-not-leak", prompt)

    def test_vllm_direct_native_softmax_and_metadata(self):
        raw = _mock_vllm_response({"A": -1.6094379124, "B": -0.2231435513})  # ~0.2 / 0.8
        with patch("jevbench.adapters.uzhi_decide.http_post_json", return_value=(200, raw, 0.08)) as post:
            res = UzhiDecideAdapter(endpoint="http://127.0.0.1:8000", key_env="").run(_make_task("choice"))
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.probs_source, "native")
        self.assertAlmostEqual(res.probs["a"], 0.2, places=6)
        self.assertAlmostEqual(res.probs["b"], 0.8, places=6)
        self.assertEqual(res.usage, {"input_tokens": 120, "output_tokens": 1})
        self.assertEqual(res.latency_s, 0.08)
        self.assertEqual(res.raw["runtime"]["probability_origin"], "native-option-anchor-softmax")
        self.assertEqual(res.raw["runtime"]["temperature"], 1.0)
        self.assertNotIn("Authorization", post.call_args.args[2])
        self.assertNotIn("must-not-leak", json.dumps(res.request_body))

    def test_vllm_direct_strips_whitespace_and_uses_max_anchor_logprob(self):
        raw = _mock_vllm_response({" A": -2.0, "A": -0.5, " B": -0.5})
        with patch("jevbench.adapters.uzhi_decide.http_post_json", return_value=(200, raw, 0.05)):
            res = UzhiDecideAdapter(key_env="").run(_make_task("choice"))
        self.assertTrue(res.ok, res.error)
        self.assertAlmostEqual(res.probs["a"], 0.5, places=6)
        self.assertAlmostEqual(res.probs["b"], 0.5, places=6)

    def test_optional_calibration_json_applies_temperature(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "cal.json"
            cal_path.write_text(
                json.dumps(
                    {
                        "calibration_version": "test-cal-v1",
                        "temperatures": {"choice:2": 2.0},
                    }
                ),
                encoding="utf-8",
            )
            raw = _mock_vllm_response({"A": 0.0, "B": -2.0})
            adapter = UzhiDecideAdapter(key_env="", calibration_path=str(cal_path))
            with patch("jevbench.adapters.uzhi_decide.http_post_json", return_value=(200, raw, 0.05)):
                res = adapter.run(_make_task("choice"))
        self.assertTrue(res.ok, res.error)
        expected_a = 1.0 / (1.0 + math.exp(-1.0))
        self.assertAlmostEqual(res.probs["a"], expected_a, places=6)
        self.assertEqual(res.raw["runtime"]["temperature"], 2.0)
        self.assertEqual(res.raw["runtime"]["calibration_version"], "test-cal-v1")

    def test_systemone_mode_does_not_repair_probabilities(self):
        raw = {
            "model": "Uzhi-AI/Uzhi-Decide-4B",
            "answers": {
                "decision": {
                    "type": "choice",
                    "choice": "a",
                    "probabilities": {"a": 0.2, "b": 0.2},
                }
            },
            "usage": {"input_tokens": 50, "output_tokens": 1},
        }
        adapter = UzhiDecideAdapter(key_env="", mode="systemone")
        with patch("jevbench.adapters.uzhi_decide.http_post_json", return_value=(200, raw, 0.04)):
            res = adapter.run(_make_task("choice"))
        self.assertTrue(res.ok)
        self.assertEqual(res.probs, {"a": 0.2, "b": 0.2})

    def test_no_retries_no_truncation_and_error_propagation(self):
        with patch(
            "jevbench.adapters.uzhi_decide.http_post_json",
            return_value=(429, {"error": "rate limited"}, 0.03),
        ) as post:
            res = UzhiDecideAdapter(key_env="").run(_make_task("choice"))
            self.assertFalse(res.ok)
            self.assertEqual(res.status, 429)
            self.assertEqual(post.call_count, 1)

        with patch("jevbench.adapters.uzhi_decide.http_post_json") as post:
            too_many = len(OPTION_ANCHORS) + 1
            many = _make_task(
                "choice",
                criteria={str(i): str(i) for i in range(too_many)},
                labels=[str(i) for i in range(too_many)],
                expected="0",
            )
            res = UzhiDecideAdapter(key_env="").run(many)
            self.assertFalse(res.ok)
            self.assertIn("no truncation", res.error)
            post.assert_not_called()

        for bad_raw in [
            {"choices": []},
            {"choices": [{"logprobs": {"top_logprobs": [{"X": -0.1}]}}]},
            {"choices": [{"logprobs": {"top_logprobs": [{"A": float("nan")}]}}]},
            "not-json",
        ]:
            with self.subTest(bad_raw=bad_raw), patch(
                "jevbench.adapters.uzhi_decide.http_post_json",
                return_value=(200, bad_raw, 0.02),
            ):
                res = UzhiDecideAdapter(key_env="").run(_make_task("choice"))
                self.assertFalse(res.ok)

    def test_missing_requested_key_fails_without_network(self):
        with patch.dict("os.environ", {}, clear=True), patch(
            "jevbench.adapters.uzhi_decide.http_post_json"
        ) as post:
            res = UzhiDecideAdapter(key_env="MISSING_UZHI_KEY").run(_make_task("choice"))
            self.assertFalse(res.ok)
            self.assertIn("MISSING_UZHI_KEY", res.error)
            post.assert_not_called()

    def test_conformance_kit_vllm_direct_zero_violations_zero_warnings(self):
        def fake_post(url, body, headers, timeout_s):
            self.assertTrue(url.endswith("/v1/completions"))
            self.assertNotIn("conformance-fixture-", json.dumps(body))
            raw = _mock_vllm_response({"A": -1.0, "B": -0.3, "C": -1.5})
            return 200, raw, 0.02

        adapter = UzhiDecideAdapter(endpoint="http://127.0.0.1:8000", key_env="")
        with patch("jevbench.adapters.uzhi_decide.http_post_json", side_effect=fake_post):
            report = check_adapter(adapter)
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(report.violations, [])
        self.assertEqual(report.warnings, [])
        self.assertEqual(report.checked, 4)

    def test_conformance_kit_systemone_zero_violations_zero_warnings(self):
        def fake_post(url, body, headers, timeout_s):
            self.assertTrue(url.endswith("/v1/systemone"))
            q = body["questions"]["decision"]
            qtype = q["type"]
            if qtype == "noul":
                ans = {"type": "noul", "noul": 0.85}
            elif qtype == "score":
                n = len(q["criteria"])
                ans = {"type": "score", "probabilities": {str(i): 1.0 / n for i in range(n)}}
            else:
                keys = list(q["criteria"].keys())
                ans = {"type": "choice", "choice": keys[0], "probabilities": {k: 1.0 / len(keys) for k in keys}}
            return 200, {"model": "Uzhi-AI/Uzhi-Decide-4B", "answers": {"decision": ans}, "usage": {"input_tokens": 42, "output_tokens": 1}}, 0.02

        adapter = UzhiDecideAdapter(endpoint="http://127.0.0.1:8088", key_env="", mode="systemone")
        with patch("jevbench.adapters.uzhi_decide.http_post_json", side_effect=fake_post):
            report = check_adapter(adapter)
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(report.violations, [])
        self.assertEqual(report.warnings, [])
        self.assertEqual(report.checked, 4)

    def test_cli_end_to_end_with_mocked_vllm(self):
        repo_root = Path(__file__).resolve().parents[1]
        easy_path = str(repo_root / "datasets" / "public" / "easy.jsonl")
        with tempfile.TemporaryDirectory() as tmp:
            res_path = str(Path(tmp) / "results.jsonl")
            raw_dir = str(Path(tmp) / "raw")
            ledger_path = str(Path(tmp) / "ledger.jsonl")
            manifest_path = str(Path(tmp) / "manifest.json")

            def fake_post(url, body, headers, timeout_s):
                return 200, _mock_vllm_response({"A": -0.1, "B": -2.5, "C": -3.0, "D": -3.5}), 0.02

            with patch("jevbench.adapters.uzhi_decide.http_post_json", side_effect=fake_post):
                rc = cli_main([
                    "run",
                    "--adapter", "uzhi_decide",
                    "--endpoint", "http://127.0.0.1:8000",
                    "--key-env", "",
                    "--model", "Uzhi-AI/Uzhi-Decide-4B",
                    "--tasks", easy_path,
                    "--limit", "2",
                    "--cost-basis", "self_hosted_gpu",
                    "--reserve-usd", "0",
                    "--cap-usd", "0",
                    "--results", res_path,
                    "--raw-dir", raw_dir,
                    "--ledger", ledger_path,
                    "--manifest", manifest_path,
                ])
            self.assertEqual(rc, 0)
            lines = Path(res_path).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            rec0 = json.loads(lines[0])
            self.assertTrue(rec0["ok"])
            self.assertTrue(rec0["valid"])
            self.assertTrue(rec0["strict_valid"])
            self.assertEqual(rec0["probs_source"], "native")
            self.assertIsNone(rec0["cost_usd"])
            manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            self.assertEqual(manifest["adapter"], "uzhi_decide")
            self.assertEqual(manifest["n_attempted"], 2)


if __name__ == "__main__":
    unittest.main()
