# OpenHands PR triage

Flux deploys an hourly CronJob alongside Agent Canvas. It runs at minute 20,
after the scheduled Renovate run. It reviews open, non-draft PRs from branches
in `moritz31/homeops`. Forks are excluded to limit who can use the subscription.
A new head commit or target branch triggers a new review on the next run.
Unchanged PRs are checked again after 24 hours for newly disclosed CVEs.

## Enable the job

1. Confirm OpenHands has a working ChatGPT login in
   `/home/openhands/.codex`. The job uses the same writable `codex` directory on
   `data-openhands-0`, so refreshed credentials persist. If needed, sign in
   from the OpenHands terminal as the OpenHands user with
   `npx --yes @openai/codex@0.180.0 login --device-auth`.
   Keep the session on the trusted cluster. Never put it in Git or GitHub Actions.
   Use [ChatGPT sign-in](https://learn.chatgpt.com/docs/auth), which consumes
   plan usage. The script refuses API-key authentication and strips API keys
   from the CLI environment. Check your account's extra usage settings if you
   also want a hard limit on subscription overages.
2. Create a [fine-grained GitHub token](https://github.com/settings/personal-access-tokens/new)
   restricted to `moritz31/homeops`. Grant **Contents** read and **Pull requests**
   read/write for [label management](https://docs.github.com/en/rest/issues/labels).
   From the repository root, open the encrypted Secret with SOPS.

   ```sh
   sops edit kubernetes/apps/openhands/openhands/app/pr-triage/github-token.sops.yaml
   ```

   Replace the value of `stringData.GH_TOKEN` with the raw GitHub token. Save
   and close the editor. SOPS re-encrypts the value automatically. Confirm
   the value starts with `ENC[` in the file on disk before committing it.
   Flux decrypts the Secret for the CronJob in the `openhands` namespace.

3. After Flux reconciles the changes on `main`, check the job in the home cluster.

   ```sh
   export KUBECONFIG="$HOME/.kube/k3s.yaml"
   kubectl -n openhands get cronjob openhands-pr-triage
   kubectl -n openhands get jobs
   kubectl -n openhands logs job/<job-name> -c triage
   ```

The scheduler forbids overlapping jobs. Avoid concurrent manual runs with the
same login. The init container installs the locked CLI without either credential.
The reviewer gets PR patches and nearby HelmRelease and OCIRepository manifests
as data, runs with shell tools disabled, and uses live web search. The wrapper
alone uses the GitHub token. The job never checks out branches or merges PRs.

## Read the results

The job creates missing labels, replaces only its own labels, and saves the
summary, required adjustments, CVE IDs, version evidence and sources in
`/home/openhands/workspace/pr-triage/<PR number>.json` in Agent Canvas.

| Label | Meaning |
| --- | --- |
| `merge: easy` | Routine rollout |
| `merge: moderate` | Targeted testing or coordination needed |
| `merge: hard` | Migration, downtime, required edits or newly introduced urgent CVE |
| `merge: unknown` | Insufficient evidence to assess difficulty |
| `merge: breaking change` | A specific pre-merge adjustment has supporting evidence |
| `security: fixes urgent CVE` | The proposed version patches an urgent exposure |
| `security: urgent CVE open` | An urgent exposure remains or is introduced |
| `triage: needs review` | Incomplete evidence or a finding that could not be verified |

An urgent CVE must appear in [CISA KEV](https://github.com/cisagov/kev-data)
or have a CVSS v3 or v4 base score of at least 9 in the published CVE record.
Codex assesses applicability from the upstream advisories and version ranges.
This can miss findings, especially transitive dependencies or runtime settings.
A missing security label does not guarantee safety. Binary, encrypted, missing
or oversized patches require manual review. On transport, authentication or
quota failure the job reports an error and prior labels can be stale.

## Verify changes

Run `python3 -B -m unittest` and `kustomize build ..` from this directory.
The tests mock all model and GitHub calls. For a live preview in the cluster,
run a one-off copy of the job with container arguments `["--pr", "460", "--force"]`
using an open PR number. Omitting `--apply` prints the report without writing
labels or updating the cache. A live preview uses subscription allowance.
