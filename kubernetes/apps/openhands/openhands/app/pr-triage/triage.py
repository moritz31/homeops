"""Review homeops pull requests in OpenHands. Only --apply writes GitHub labels."""

import argparse
import base64
import functools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
REPO = "moritz31/homeops"
REPORTS = Path("/reports")
CODEX = "/tools/node_modules/.bin/codex"
LABELS = {
    "merge: easy": "2da44e",
    "merge: moderate": "e3b341",
    "merge: hard": "d93f0b",
    "merge: unknown": "8b949e",
    "merge: breaking change": "b60205",
    "security: fixes urgent CVE": "e11d48",
    "security: urgent CVE open": "990000",
    "triage: needs review": "8250df",
}


class IncompleteDiff(ValueError):
    pass


def fetch(request):
    with urlopen(request, timeout=30) as response:
        return json.load(response)


class GitHub:
    def __init__(self, token):
        self.token = token
        self.known_labels = None

    def request(self, path, method="GET", data=None):
        request = Request(f"https://api.github.com/repos/{REPO}/{path}", method=method)
        if self.token:
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
            request.data = json.dumps(data).encode()
        return fetch(request)

    def pages(self, path):
        page = 1
        while True:
            batch = self.request(f"{path}?per_page=100&page={page}")
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def evidence(self, pr):
        files = self.request(f"pulls/{pr['number']}/files?per_page=100")
        if not files or len(files) >= 100:
            raise IncompleteDiff("Empty or oversized diff")
        changes, manifests = [], set()
        for item in files:
            path = item["filename"]
            names = (path, item.get("previous_filename", ""))
            if not item.get("patch") or any(".sops." in name for name in names):
                raise IncompleteDiff("Incomplete, binary or encrypted diff")
            changes.append({"path": path, "patch": item["patch"]})
            if re.fullmatch(r"kubernetes/[\w./-]+/(helmrelease|ocirepository)\.yaml", path):
                if item["status"] != "removed":
                    folder = path.rsplit("/", 1)[0]
                    manifests.update({f"{folder}/helmrelease.yaml", f"{folder}/ocirepository.yaml"})
        evidence = {"title": pr["title"], "changes": changes, "manifests": {}}
        for path in sorted(manifests):
            try:
                file = self.request(f"contents/{quote(path)}?ref={pr['head']['sha']}")
            except HTTPError as error:
                if error.code == 404:
                    continue
                raise
            evidence["manifests"][path] = base64.b64decode(file["content"]).decode()
        if len(json.dumps(evidence)) > 100_000:
            raise IncompleteDiff("Review input exceeds size limit")
        return evidence

    def reconcile(self, pr, desired):
        if not desired <= LABELS.keys():
            raise ValueError("Unexpected label")
        current = {label["name"] for label in pr["labels"]} & LABELS.keys()
        if current == desired:
            return
        path = f"issues/{pr['number']}/labels"
        if desired - current:
            if self.known_labels is None:
                self.known_labels = {item["name"] for item in self.pages("labels")}
            for name in sorted(desired - self.known_labels):
                self.request("labels", "POST", {"name": name, "color": LABELS[name]})
                self.known_labels.add(name)
            self.request(path, "POST", {"labels": sorted(desired - current)})
        for label in sorted(current - desired):
            self.request(f"{path}/{quote(label, safe='')}", "DELETE")


def review(evidence):
    # Allowlist the environment so GitHub credentials and API keys stay out of Codex.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "CODEX_HOME") if key in os.environ}
    with tempfile.TemporaryDirectory() as work:
        status = subprocess.run([CODEX, "login", "status"], cwd=work, env=env,
                                capture_output=True, text=True, timeout=20)
        if status.returncode or "Logged in using ChatGPT" not in (status.stdout + status.stderr).splitlines():
            raise RuntimeError("Run codex login with ChatGPT. API keys are disabled.")
        prompt = (ROOT / "review.md").read_text() + "\n" + json.dumps(evidence)
        command = [
            CODEX, "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "apps",
            "--disable", "plugins", "--no-subagents", "--web-search", "live",
            "-c", 'forced_login_method="chatgpt"', "-c", 'approval_policy="never"',
            "--output-schema", str(ROOT / "review.schema.json"), "-",
        ]
        result = subprocess.run(command, cwd=work, env=env, input=prompt, text=True,
                                capture_output=True, timeout=600, check=True)
        return json.loads(result.stdout)


@functools.lru_cache(maxsize=1)
def exploited():
    try:
        feed = fetch("https://raw.githubusercontent.com/cisagov/kev-data/main/known_exploited_vulnerabilities.json")
        return {entry["cveID"] for entry in feed["vulnerabilities"]}
    except (OSError, KeyError, ValueError):
        # A published critical score can still establish urgency independently.
        print("CISA KEV unavailable, checking CVSS only", file=sys.stderr)
        return set()


def urgency(cve):
    if not re.fullmatch(r"CVE-[0-9]{4}-[0-9]{4,10}", cve):
        raise ValueError("Invalid CVE identifier")
    if cve in exploited():
        return "CISA KEV"
    record = fetch(f"https://cveawg.mitre.org/api/cve/{cve}")
    if record["cveMetadata"]["state"] != "PUBLISHED":
        raise ValueError("Unpublished CVE")
    containers = record["containers"]
    scores = [metric[key]["baseScore"]
              for source in [containers["cna"], *containers.get("adp", [])]
              for metric in source.get("metrics", [])
              for key in ("cvssV3_0", "cvssV3_1", "cvssV4_0") if key in metric]
    if scores and max(scores) >= 9:
        return f"CVSS {max(scores)}"
    return None


def classify(report):
    difficulty = report["difficulty"]
    if difficulty not in ("easy", "moderate", "hard", "unknown") or not report["summary"].strip():
        raise ValueError("Invalid assessment")
    labels = set()
    gaps = [report["uncertainty"]] if report["uncertainty"] else []
    has_sources = any(source.startswith("https://") for source in report["sources"])
    if report["adjustments"]:
        difficulty = "hard"
        if has_sources:
            labels.add("merge: breaking change")
        else:
            gaps.append("Breaking change lacks upstream evidence")
    for item in report["cves"]:
        try:
            if not item["impact"] or not item["source"].startswith("https://"):
                raise ValueError("Missing advisory")
            item["verified"] = urgency(item["id"])
            if not item["verified"]:
                raise ValueError("Urgency unconfirmed")
            labels.add({"fixed": "security: fixes urgent CVE",
                        "remaining": "security: urgent CVE open",
                        "introduced": "security: urgent CVE open"}[item["status"]])
            if item["status"] == "introduced":
                difficulty = "hard"
        except (OSError, KeyError, ValueError):
            gaps.append(f"Could not verify {item['id']}")
    if gaps or difficulty == "unknown":
        labels.add("triage: needs review")
    report["difficulty"] = difficulty
    report["uncertainty"] = "\n".join(gaps)
    labels.add(f"merge: {difficulty}")
    return labels


def eligible(pr):
    return (pr["state"] == "open" and not pr["draft"]
            and (pr["head"]["repo"] or {}).get("full_name") == REPO)


def revision(pr):
    # Merging an unrelated PR into main should not re-run every open review.
    return [pr["head"]["sha"], pr["base"]["ref"]]


def triage(api, pr, apply=False, force=False):
    number = pr["number"]
    version = revision(pr)
    path = REPORTS / f"{number}.json"
    if not force and path.exists() and time.time() - path.stat().st_mtime < 86400:
        cached = json.loads(path.read_text())
        if cached["version"] == version:
            if apply:
                api.reconcile(pr, set(cached["labels"]) & LABELS.keys())
            else:
                print(json.dumps(cached, indent=2))
            return

    try:
        report = review(api.evidence(pr))
    except IncompleteDiff as error:
        report = {"difficulty": "unknown", "summary": "Review the diff manually.",
                  "uncertainty": str(error), "sources": [], "adjustments": [], "cves": []}
    labels = classify(report)
    latest = api.request(f"pulls/{number}")
    if not eligible(latest) or revision(latest) != version:
        raise RuntimeError("PR changed during review, skipping stale results")
    report.update(number=number, version=version, labels=sorted(labels))
    if not apply:
        print(json.dumps(report, indent=2))
        return
    # Keep the assessment even if a GitHub write needs to be retried.
    REPORTS.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)
    api.reconcile(latest, labels)
    print(f"#{number}: {', '.join(sorted(labels))} ({path})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, help="review a single PR number")
    parser.add_argument("--apply", action="store_true", help="publish labels and save reports")
    parser.add_argument("--force", action="store_true", help="ignore the 24-hour report cache")
    args = parser.parse_args()
    api = GitHub(os.getenv("GH_TOKEN"))
    if args.apply and not api.token:
        parser.error("Set GH_TOKEN before applying labels")
    prs = [api.request(f"pulls/{args.pr}")] if args.pr else api.pages("pulls")
    failed = False
    for pr in prs:
        if not eligible(pr):
            print(f"#{pr['number']}: skipping draft, closed PR or fork")
            continue
        try:
            triage(api, pr, args.apply, args.force)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"#{pr['number']}: {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
