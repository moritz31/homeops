"""Offline tests. No access to GitHub or Codex is required."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import triage


def assessment(**updates):
    return dict({"difficulty": "easy", "summary": "Patch", "adjustments": [],
                 "uncertainty": "", "sources": [], "cves": []}, **updates)


def finding(status):
    return {"id": "CVE-2025-12345", "status": status, "impact": "Affected version",
            "source": "https://example.org/advisory"}


def pull(sha="head"):
    return {"number": 7, "title": "Bump", "head": {"sha": sha, "repo": {"full_name": triage.REPO}},
            "base": {"ref": "main"}, "state": "open", "draft": False, "labels": []}


class ReviewTests(unittest.TestCase):
    @patch("triage.subprocess.run")
    def test_api_auth_stops_before_review(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using an API key")
        with self.assertRaises(RuntimeError):
            triage.review({})
        run.assert_called_once()

    @patch.dict(os.environ, GH_TOKEN="github", OPENAI_API_KEY="api", CODEX_API_KEY="api")
    @patch("triage.subprocess.run")
    def test_only_subscription_and_no_credentials_in_prompt(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n"),
                           subprocess.CompletedProcess([], 0, json.dumps(assessment()), "")]
        self.assertEqual(triage.review({"title": "untrusted input"}), assessment())
        for invocation in run.call_args_list:
            self.assertFalse({"OPENAI_API_KEY", "CODEX_API_KEY", "GH_TOKEN"} & invocation.kwargs["env"].keys())
        command = run.call_args.args[0]
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("shell_tool", command)
        self.assertIn("read-only", command)
        self.assertNotIn("untrusted input", command)

    @patch("triage.exploited", return_value={"CVE-2025-12345"})
    def test_urgent_fix_can_also_require_migration(self, _):
        result = assessment(adjustments=["Rename values"], sources=["https://example.org"],
                            cves=[finding("fixed")])
        self.assertEqual(triage.classify(result), {
            "merge: hard", "merge: breaking change", "security: fixes urgent CVE"})

    @patch("triage.exploited", return_value=set())
    @patch("triage.fetch")
    def test_cvss_boundary_and_unresolved_exposure(self, fetch, _):
        metric = {"cvssV3_1": {"baseScore": 9.0}}
        fetch.return_value = {"cveMetadata": {"state": "PUBLISHED"},
                              "containers": {"cna": {}, "adp": [{"metrics": [metric]}]}}
        self.assertEqual(triage.classify(assessment(cves=[finding("introduced")])),
                         {"merge: hard", "security: urgent CVE open"})
        metric["cvssV3_1"]["baseScore"] = 8.9
        self.assertEqual(triage.classify(assessment(cves=[finding("remaining")])),
                         {"merge: easy", "triage: needs review"})

    @patch("triage.urgency", side_effect=OSError)
    def test_unavailable_feed_does_not_confirm_urgency(self, _):
        result = assessment(cves=[finding("fixed")], adjustments=["Change API"])
        self.assertEqual(triage.classify(result), {"merge: hard", "triage: needs review"})

    @patch("triage.fetch")
    def test_cvss_can_confirm_urgency_without_kev(self, fetch):
        self.addCleanup(triage.exploited.cache_clear)
        fetch.side_effect = [OSError(), {"cveMetadata": {"state": "PUBLISHED"},
                            "containers": {"cna": {"metrics": [{"cvssV4_0": {"baseScore": 10}}]}}}]
        with patch("builtins.print"):
            self.assertEqual(triage.urgency("CVE-2025-12345"), "CVSS 10")


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.api = triage.GitHub("test")
        self.api.request = Mock()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        reports = patch.object(triage, "REPORTS", Path(directory.name))
        reports.start()
        self.addCleanup(reports.stop)

    def test_forks_drafts_and_closed_prs_skipped(self):
        pr = pull()
        self.assertTrue(triage.eligible(pr))
        self.assertFalse(triage.eligible(dict(pr, draft=True)))
        self.assertFalse(triage.eligible(dict(pr, state="closed")))
        pr["head"]["repo"]["full_name"] = "stranger/homeops"
        self.assertFalse(triage.eligible(pr))

    def test_update_only_owned_labels(self):
        self.api.request.return_value = []
        pr = dict(pull(), labels=[{"name": "merge: easy"}, {"name": "dependencies"}])
        self.api.reconcile(pr, {"merge: moderate"})
        self.assertEqual(self.api.request.call_args_list, [
            call("labels?per_page=100&page=1"),
            call("labels", "POST", {"name": "merge: moderate", "color": "e3b341"}),
            call("issues/7/labels", "POST", {"labels": ["merge: moderate"]}),
            call("issues/7/labels/merge%3A%20easy", "DELETE")])

    @patch("triage.review", return_value=assessment())
    def test_stale_review_never_writes(self, _):
        self.api.request.side_effect = [[{"filename": "file", "patch": "change"}], pull("new")]
        with self.assertRaisesRegex(RuntimeError, "changed"):
            triage.triage(self.api, pull(), apply=True)
        self.assertEqual(self.api.request.call_count, 2)

    @patch("triage.review")
    def test_encrypted_diff_dry_run(self, review):
        self.api.request.side_effect = [[{"filename": "secret.sops.yaml", "patch": "data"}], pull()]
        with patch("builtins.print") as output:
            triage.triage(self.api, pull())
        self.assertIn("merge: unknown", output.call_args.args[0])
        review.assert_not_called()
        self.assertEqual(self.api.request.call_count, 2)

    @patch("triage.review", return_value=assessment())
    def test_cached_results_and_companion_manifest(self, review):
        self.api.request.side_effect = [
            [{"filename": "kubernetes/apps/example/app/ocirepository.yaml", "patch": "bump", "status": "modified"}],
            {"content": "YWJj"}, {"content": "ZGVm"}, pull()]
        self.api.reconcile = Mock()
        with patch("builtins.print"):
            triage.triage(self.api, pull(), apply=True)
            triage.triage(self.api, pull(), apply=True)
        review.assert_called_once()
        self.assertEqual(len(review.call_args.args[0]["manifests"]), 2)
        self.api.reconcile.assert_called_with(pull(), {"merge: easy"})
