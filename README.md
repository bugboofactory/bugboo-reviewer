<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/bugboofactory/.github/main/profile/bugboo-horizontal-color-dark.svg">
    <img src="https://raw.githubusercontent.com/bugboofactory/.github/main/profile/bugboo-horizontal-color-light.svg" alt="Bugboo" width="260">
  </picture>
</p>

# Bugboo Reviewer

[![CI](https://github.com/bugboofactory/bugboo-reviewer/actions/workflows/ci.yml/badge.svg)](https://github.com/bugboofactory/bugboo-reviewer/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

Review a Git change from your terminal. Bugboo reads the committed patch, checks proposed findings against the code, and writes a JSON report with file paths, line numbers, and a record of what it skipped. Point it at two revisions to review a feature branch locally or collect the report in CI.

From the [Bugboo](https://bugboo.dev/) project, alongside [Bugboo Factory](https://github.com/bugboofactory/bugboo).

## Install

Both installers run the same engine and require Git and Python 3.10 or later on your PATH.

### npm

With Node.js 18 or later, install the tagged release directly from GitHub.

```sh
npm install --global "git+https://github.com/bugboofactory/bugboo-reviewer.git#v0.5.0rc5"
bugboo-reviewer --describe
```

The CLI uses `python3` on macOS and Linux and `python` on Windows. Set `BUGBOO_PYTHON` to choose a specific interpreter.

### pip

Install in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install "bugboo-reviewer @ git+https://github.com/bugboofactory/bugboo-reviewer.git@v0.5.0rc5"
bugboo-reviewer --describe
```

## Review a branch

From the checkout you want to review, set the model name and base URL for your chat-completions provider. Supply its API key through the environment if authentication is required. The provider receives patch content and the repository context selected during review. Remote endpoints require HTTPS.

```sh
export SF_MODEL="your-model-id"
export SF_MODEL_BASE_URL="https://your-provider.example/v1"
# Supply SF_MODEL_API_KEY through your shell or CI secret store.
bugboo-reviewer --repo . --base origin/main --head HEAD --output review.json
```

Read the coverage alongside the findings. A partial review can contain valid comments and can also leave files unexamined.

```sh
python - <<'PY'
import json
from pathlib import Path

review = json.loads(Path("review.json").read_text())
print(review["status"], review["summary"])
for comment in review["comments"]:
    print(f"{comment['path']}:{comment['start_line']} [{comment['severity']}] {comment['title']}")
PY
```

## How a review works

1. **Read the patch.** The first pass examines changed lines, requests surrounding evidence when needed, and verifies proposed findings. Use `--plan plan.md` to include the intended behavior.
2. **Trace related behavior.** A follow-up pass uses the first review and revision-bound source reads to look for interactions across files.
3. **Return the evidence.** The report includes comments, skipped work, and an advisory recommendation. Use `--probes DIRECTORY` to save per-pass diagnostics.

## Resume a large review

Keep checkpoints outside the reviewed checkout. Run the first window, then increment the window number to continue the same revisions and configuration.

```sh
bugboo-reviewer --repo . --base origin/main --head HEAD \
  --checkpoint-dir ../review-checkpoints/pr-42 --window 1 --output review.json

bugboo-reviewer --repo . --base origin/main --head HEAD \
  --checkpoint-dir ../review-checkpoints/pr-42 --window 2 --output review.json
```

Each window has its own budget. Repeating a completed window returns its saved result. An interrupted window can reuse saved first-pass replies. The checkpoint contains raw model responses, so keep it in a private directory.

| Setting | Purpose | Default |
|---|---|---|
| `SF_REVIEW_CALLS` | Model-call allowance per window | 54 |
| `SF_REVIEW_SECONDS` | Wall-clock allowance per window | 760 |
| `SF_MODEL_STRUCTURED` | Request schema-constrained responses from a compatible provider | Off |
| `SF_REVIEW_RECONSIDER` | Revisit candidates rejected by the verifier | Off |

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

The integration suite creates real Git commits and serves model responses on loopback. It covers ordinary reviews, checkpoint integrity, concurrent access, interrupted runs, and resuming verification. CI builds a wheel and source distribution and exercises the installed package.

Licensed under [Apache-2.0](LICENSE).
