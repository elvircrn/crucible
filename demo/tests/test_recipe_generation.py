import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import chdir
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

DEMO = Path(__file__).resolve().parents[1]
PACK = DEMO / "recipe-generator"
RUNNER = DEMO / "campaign-runner"
sys.path.insert(0, str(PACK))
from plan import initial_state, plan
from policy import candidate_key, eval_passes, update_frontier
from score import ingest, write_recipe


def pd_generation():
    config = json.loads((PACK / "generation.example.json").read_text())
    config["name"] = "test-pd"
    config["islands"] = [{"name": "pd", "gpus": 2, "slots": [0], "axes": False,
                          "recipe": "campaign/examples/campaign.nvl72-pd.json"}]
    config["workloads"] = config["workloads"][:1]
    return config


def report(throughput, accuracy=None):
    return {
        "status": "completed",
        "gpu_hours": 0.1,
        "measurements": [{"p99_ttft_ms": 100, "p99_tpot_ms": 10, "output_tps": throughput}],
        "evals": [] if accuracy is None else [{"task": "gsm8k", "accuracy": accuracy, "samples": 20}],
    }


def finish_round(state, config, result):
    proposals = state["pending"]
    outputs = {proposal["instance"]: result for proposal in proposals}
    ingest(state, config, proposals, outputs, [])
    state["iterations"] += 1


class RecipeGenerationTests(unittest.TestCase):
    def test_pd_repeats_the_baseline_then_validates_both_slos_on_its_own_endpoint(self):
        config = pd_generation()
        state = initial_state(config["name"], config)
        for throughput in (100, 110):
            experiments, validations, _ = plan(config, state)
            self.assertEqual(len(experiments), 1)
            self.assertFalse(validations)
            self.assertEqual(json.loads(experiments[0])["rc"], config["islands"][0]["recipe"])
            finish_round(state, config, report(throughput))
            self.assertEqual(state["frontier"], {})

        experiments, validations, _ = plan(config, state)
        self.assertFalse(experiments)
        self.assertEqual(len(validations), 1)
        exp = json.loads(validations[0])
        self.assertTrue(exp["ev"])
        self.assertEqual(exp["g"], 2)
        self.assertLessEqual(len(("validate[" + validations[0].replace("/", "%2F") + "]").encode()), 255)

        with tempfile.TemporaryDirectory() as temp, chdir(RUNNER):
            inputs = Path(temp) / "inputs.json"
            inputs.write_text(json.dumps({"params": {"config": "campaign/examples/campaign.nvl72-pr-rack3-eval.json"}}))
            spec = spec_from_file_location("nvl72_job", RUNNER / "nvl72-job.py")
            job = module_from_spec(spec)
            spec.loader.exec_module(job)
            with patch.dict(os.environ, CRUCIBLE_INPUTS_FILE=str(inputs)):
                campaign = job.campaign.validate_config(job.campaign_config(exp))
            self.assertEqual([b["tool"] for b in campaign["benchmarks"]], ["nyann", "lm-eval"])
            self.assertEqual(campaign["benchmarks"][1]["tasks"], config["eval"]["tasks"])
            endpoint = job.campaign.router_release(campaign["id"]) + "-epp"
            self.assertIn(endpoint, campaign["base_url"])
            overlay = campaign["overlays"][0]
            manifest = job.campaign.render_overlay(DEMO.parent, overlay)
            rendered = job.campaign.prepare_overlay_manifest(manifest, campaign, overlay)
            documents = list(job.campaign.yaml.safe_load_all(rendered))
            workers = list(job.campaign.worker_pods(documents))
            self.assertEqual({r for r, _, _ in workers}, {"prefill", "decode"})
            inline = {**overlay, "manifest_yaml": manifest}
            campaign["overlays"] = [inline]
            job.campaign.validate_config(campaign)
            self.assertEqual(job.campaign.render_overlay(Path(temp), inline), manifest)

        finish_round(state, config, report(105, 0.85))
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            write_recipe(config["name"], config, state)
            points = json.loads(Path("recipe.json").read_text())["frontier"]
        self.assertEqual({p["slo"] for p in points}, {"interactive", "throughput"})
        self.assertTrue(all(p["validated"] and p["goodput"] == 105 for p in points))
        self.assertFalse(state["awaiting_eval"])
        self.assertEqual(plan(config, state)[:2], ([], []))

    def test_a_failed_eval_keeps_the_last_validated_recipe(self):
        config = pd_generation()
        config["stop"]["max_iterations"] = 10
        config["islands"][0]["axes"] = True
        config["axes"] = [{"name": "max_num_seqs", "values": [64]}]
        state = initial_state(config["name"], config)
        for result in (report(100), report(100), report(100, 0.85), report(140), report(140)):
            plan(config, state)
            finish_round(state, config, result)
        self.assertTrue(state["awaiting_eval"])
        _, validations, _ = plan(config, state)
        self.assertEqual(json.loads(validations[0])["t"], {"max_num_seqs": 64})
        finish_round(state, config, report(140, 0.25))
        self.assertEqual(len(state["frontier"]), 2)
        self.assertTrue(all(p["tuning"] == {} for p in state["frontier"].values()))
        self.assertFalse(state["awaiting_eval"])
        self.assertEqual(plan(config, state)[:2], ([], []))

    def test_validation_promotes_only_the_slos_it_still_meets(self):
        config = pd_generation()
        state = initial_state(config["name"], config)
        for _ in range(2):
            plan(config, state)
            finish_round(state, config, report(100))
        plan(config, state)
        result = report(100, 0.85)
        result["measurements"][0]["p99_ttft_ms"] = 750
        finish_round(state, config, result)
        self.assertEqual(list(state["frontier"]), ["throughput|pd|chat"])
        self.assertFalse(state["awaiting_eval"])

    def test_an_hour_long_child_still_owns_its_slot(self):
        config = pd_generation()
        state = initial_state(config["name"], config)
        plan(config, state)
        state["pending_at"] = time.time() - 3600
        pending = list(state["pending"])
        self.assertEqual(plan(config, state), ([], [], "a round is already in flight"))
        self.assertEqual(pending, state["pending"])

    def test_a_legacy_frontier_requires_passing_eval_evidence(self):
        config = pd_generation()
        point = {"slo": "interactive", "island": "pd", "workload": "chat", "tuning": {}, "objective": 100}
        key = candidate_key("pd", "chat", {})
        for accuracy, eligible, accepted in [(0.85, True, True), (0.85, False, False), (0.25, True, False)]:
            state = {"frontier": {"interactive|pd|chat": point}, "validated": {
                key: {**report(100, accuracy), "eligible": eligible}
            }}
            update_frontier(state, config)
            self.assertEqual(bool(state["frontier"]), accepted)
            self.assertFalse(state["awaiting_eval"])
        state = {"frontier": {"interactive|pd|chat": point}}
        update_frontier(state, config)
        self.assertEqual(state["awaiting_eval"], [point])

    def test_missing_or_invalid_accuracy_cannot_pass_a_zero_threshold(self):
        config = {"eval": {"min_accuracy": 0, "tasks": ["gsm8k"]}}
        for value in (None, float("nan"), float("inf"), -1, 2, False, "0.85"):
            self.assertFalse(eval_passes([{"task": "gsm8k", "accuracy": value}], config))
        self.assertFalse(eval_passes([], config))
        self.assertFalse(eval_passes([{"task": "gsm8k", "accuracy": 0.85, "samples": 0}], config))
        self.assertTrue(eval_passes([{"task": "gsm8k", "accuracy": 0, "samples": 20}], config))

    def test_exhausting_the_gpu_budget_leaves_a_candidate_unpublished(self):
        config = pd_generation()
        state = initial_state(config["name"], config)
        for _ in range(2):
            plan(config, state)
            finish_round(state, config, report(100))
        config["stop"]["gpu_hours_budget"] = state["gpu_hours"]
        experiments, validations, reason = plan(config, state)
        self.assertEqual((experiments, validations), ([], []))
        self.assertIn("gpu-hour budget", reason)
        self.assertFalse(state["frontier"])
        self.assertTrue(state["awaiting_eval"])


if __name__ == "__main__":
    unittest.main()
