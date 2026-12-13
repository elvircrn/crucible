import io
import json
import os
import ssl
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

PACK = Path(__file__).resolve().parents[1] / "campaign-runner"


class CampaignFailureTests(unittest.TestCase):
    def test_the_watch_preserves_failed_job_evidence_and_rejects_api_errors(self):
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            root = Path(temp)
            spec = spec_from_file_location("nvl72_job", PACK / "nvl72-job.py")
            job = module_from_spec(spec)
            spec.loader.exec_module(job)
            job.SA_DIR = root
            (root / "token").write_text("test")
            fixture = {"namespace": "vllm", "campaign_id": "trial", "job": "campaign-trial",
                       "experiment": {"g": 2}, "config": {"runner_image": "runner", "results_pvc": "results"}}
            job.write_state(fixture)
            summary = {"status": "completed", "started_at": "2026-01-02T03:00:00Z",
                       "finished_at": "2026-01-02T03:15:00Z", "overlays": []}
            kubernetes_job = {"status": {"conditions": [{"type": "Failed", "status": "True",
                                                         "message": "Job has reached the specified backoff limit"}]}}

            readers = []

            def respond(request, **kwargs):
                path = urlsplit(request.full_url).path
                if path.endswith("/jobs/campaign-trial"):
                    data = json.dumps(kubernetes_job).encode()
                elif request.method == "POST":
                    readers.append(json.loads(request.data)["metadata"]["name"])
                    data = b"{}"
                elif request.method == "DELETE":
                    data = b"{}"
                elif "/pods/campaign-fetch-trial-" in path and not path.endswith("/log"):
                    data = b'{"status":{"phase":"Failed"}}'
                elif "/pods/campaign-fetch-trial-" in path and path.endswith("/log"):
                    data = b"file not found"
                elif "/pods/campaign-summary-trial-" in path and not path.endswith("/log"):
                    data = b'{"status":{"phase":"Succeeded"}}'
                elif "/pods/campaign-summary-trial-" in path and path.endswith("/log"):
                    data = json.dumps(summary).encode()
                else:
                    self.fail(f"unexpected Kubernetes request {request.method} {path}")
                reply = io.BytesIO(data)
                reply.status = 200
                return reply

            inputs = root / "inputs.json"
            with (patch.dict(os.environ, CRUCIBLE_INPUTS_FILE=str(inputs)),
                  patch.object(ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
                  patch("urllib.request.urlopen", side_effect=respond),
                  redirect_stderr(io.StringIO())):
                with redirect_stdout(io.StringIO()) as out:
                    job.watch()
                watch = json.loads(out.getvalue())
                self.assertEqual(watch, {"campaign_id": "trial", "status": "failed"})
                inputs.write_text(json.dumps({"watch": watch}))
                with redirect_stdout(io.StringIO()) as out:
                    job.report()
                result = json.loads(out.getvalue())
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["gpu_hours"], 0.5)
                self.assertEqual(json.loads(Path(result["summary_path"]).read_text()), summary)
                self.assertTrue(Path(result["report_path"]).is_file())
                again = job.fetch_pvc_bytes("vllm", fixture["config"], "campaign-summary-trial",
                                            "/workload/campaigns/trial/summary.json", 1)
                self.assertEqual(json.loads(again), summary)
                self.assertEqual(len(readers), 3)
                self.assertEqual(len(set(readers)), 3)
                error = HTTPError("url", 403, "", {}, io.BytesIO())
                with error, patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaisesRegex(RuntimeError, "reading job vllm/campaign-trial failed: HTTP 403"):
                        job.watch()
