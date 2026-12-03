import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent

import pytest


WORKFLOW_DIRECTORY = Path(".github/workflows")


def _workflow_step(workflow: str, name: str) -> str:
    marker = f"      - name: {name}\n"
    assert marker in workflow
    return workflow.split(marker, 1)[1].split("\n      - name: ", 1)[0]


def _assert_publish_retries(step: str) -> None:
    """A transient GitHub push error must not fail the run or lose receipts."""
    retry = step.split("for attempt in 1 2 3; do", 1)[1].split("          done", 1)[0]
    assert 'git pull --rebase origin "${GITHUB_REF_NAME}" && git push origin "HEAD:${GITHUB_REF_NAME}"' in retry
    assert "git rebase --abort" in retry
    assert "exit 1" in retry and "sleep" in retry


def test_code_push_ci_verifies_outputs_without_external_service_credentials():
    path = WORKFLOW_DIRECTORY / "ci.yml"
    assert path.is_file(), "code changes need a hosted test run without live collection or AI"
    ci = path.read_text(encoding="utf-8")
    assert "push:" in ci and "'src/**'" in ci and "'.github/workflows/**'" in ci
    assert "contents: read" in ci and "persist-credentials: false" in ci
    assert "python -m pytest -q" in ci
    assert "secrets." not in ci and "git push" not in ci and "schedule:" not in ci
    assert "python -m diamond_feed." not in ci


def test_github_workflows_obey_the_automation_contract():
    collect = (WORKFLOW_DIRECTORY / "collect.yml").read_text(encoding="utf-8")
    summarize = (WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8")
    evaluate = (WORKFLOW_DIRECTORY / "evaluate.yml").read_text(encoding="utf-8")

    assert "DEEPSEEK_API_KEY" not in collect
    assert "SEMANTIC_SCHOLAR_API_KEY" not in collect
    assert "BARK_TOKEN" not in collect
    key_binding = "OPENALEX_API_KEY: ${{ secrets.OPENALEX_API_KEY }}"
    assert collect.count("OPENALEX_API_KEY") == 2
    assert key_binding in _workflow_step(collect, "Collect diamond literature")
    assert "OPENALEX_API_KEY" not in summarize + evaluate
    assert "python -m diamond_feed.enrich" not in collect
    assert "python -m diamond_feed.recommend" not in collect
    assert "python -m diamond_feed.notify" not in collect

    for command_or_secret in (
        "SEMANTIC_SCHOLAR_API_KEY",
        "BARK_TOKEN",
        "python -m diamond_feed.enrich",
        "python -m diamond_feed.recommend",
        "python -m diamond_feed.notify",
        "python -m diamond_feed.promote",
    ):
        assert command_or_secret not in evaluate

    expected = {
        "collect": {
            "text": collect,
            "cron": "17 */6 * * *",
            "command": (
                "python -m diamond_feed.collect --config paper_feed_config.json "
                "--state state.json"
            ),
            "outputs": ("filtered_feed.xml", "state.json", "fetch_failures.tsv"),
        },
        "summarize": {
            "text": summarize,
            "cron": "47 0 * * *",
            "command": "python -m diamond_feed.summarize",
            "outputs": (
                "ai_summary_feed.xml",
                "ai_summary.html",
                "device_focus_feed.xml",
                "ai_usage.json",
                "state.json",
            ),
        },
    }

    for contract in expected.values():
        text = contract["text"]
        assert f"cron: '{contract['cron']}'" in text
        assert "contents: write" in text
        assert "group: diamond-paper-feed-${{ github.ref }}" in text
        assert "cancel-in-progress: false" in text
        assert "uses: actions/checkout@v6" in text
        assert "ref: ${{ github.ref_name }}" in text
        assert "fetch-depth: 0" in text
        assert "uses: actions/setup-python@v6" in text
        assert "python-version: '3.11'" in text
        assert 'python -m pip install ".[dev]"' in text
        assert "python -m pytest -q" in text
        assert contract["command"] in text
        assert "allowed_outputs=(" in text
        assert "existing_outputs=()" in text
        assert 'for output in "${allowed_outputs[@]}"; do' in text
        assert '[[ -e "${output}" ]]' in text
        assert 'git ls-files --error-unmatch -- "${output}"' in text
        assert 'existing_outputs+=("${output}")' in text
        assert 'if (( ${#existing_outputs[@]} > 0 )); then' in text
        assert 'git add -- "${existing_outputs[@]}"' in text
        for output in contract["outputs"]:
            assert f'"{output}"' in text
        fixed_pathspec = "git add -- " + " ".join(contract["outputs"])
        assert fixed_pathspec not in text
        assert "if git diff --cached --quiet; then" in text
        assert 'git pull --rebase origin "${GITHUB_REF_NAME}"' in text
        assert text.index("python -m pytest -q") < text.index(contract["command"])
        assert text.index('git add -- "${existing_outputs[@]}"') < text.index(
            "git commit -m"
        )
        assert text.index("git commit -m") < text.index("git pull --rebase")
        assert text.index("git pull --rebase") < text.index("git push")
        _assert_publish_retries(text)

    expected_digest_step = """      - name: Generate bounded DeepSeek digest
        id: summarize
        if: ${{ inputs.smoke_test != true }}
        continue-on-error: true
        env:
          DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
          SEMANTIC_SCHOLAR_API_KEY: ${{ secrets.SEMANTIC_SCHOLAR_API_KEY }}
          BARK_ENABLED: ${{ secrets.BARK_TOKEN != '' }}
        run: >-
          python -m diamond_feed.summarize
          --config paper_feed_config.json
          --state state.json
          --notification-plan "${{ runner.temp }}/diamond-notification.json"
"""
    assert expected_digest_step in summarize
    assert """      - name: Commit and push summary outputs
        id: publish
        if: ${{ !cancelled() && (steps.validate.outcome == 'success' || steps.validate.outcome == 'failure') }}
""" in summarize
    assert """      - name: Send Bark notifications
        if: ${{ inputs.smoke_test != true && steps.summarize.outcome == 'success' && steps.validate.outcome == 'success' && steps.publish.outputs.pushed == 'true' }}
        continue-on-error: true
        env:
          BARK_TOKEN: ${{ secrets.BARK_TOKEN }}
        run: >-
          python -m diamond_feed.notify
          --plan "${{ runner.temp }}/diamond-notification.json"
""" in summarize
    assert """      - name: Propagate summary failure
        if: ${{ always() && (steps.summarize.outcome == 'failure' || steps.validate.outcome == 'failure') }}
        run: exit 1
""" in summarize

    smoke_step = _workflow_step(summarize, "Run one logical DeepSeek smoke test")
    summary_step = _workflow_step(summarize, "Generate bounded DeepSeek digest")
    publish_step = _workflow_step(summarize, "Commit and push summary outputs")
    notify_step = _workflow_step(summarize, "Send Bark notifications")

    assert "SEMANTIC_SCHOLAR_API_KEY: ${{ secrets.SEMANTIC_SCHOLAR_API_KEY }}" in summary_step
    assert "BARK_ENABLED: ${{ secrets.BARK_TOKEN != '' }}" in summary_step
    assert "\n          BARK_TOKEN:" not in summary_step
    assert "SEMANTIC_SCHOLAR_API_KEY" not in smoke_step
    assert "BARK_TOKEN" not in smoke_step
    assert "RequestCounter()" in smoke_step
    assert "RequestBudget" not in smoke_step
    assert "id: publish" in publish_step
    assert 'echo "pushed=false" >> "$GITHUB_OUTPUT"' in publish_step
    assert 'git push origin "HEAD:${GITHUB_REF_NAME}"' in publish_step
    assert "steps.summarize.outcome == 'success'" in notify_step
    assert "steps.publish.outputs.pushed == 'true'" in notify_step
    assert "steps.publish.outcome" not in notify_step
    assert "continue-on-error: true" in notify_step
    assert "BARK_TOKEN: ${{ secrets.BARK_TOKEN }}" in notify_step
    assert "SEMANTIC_SCHOLAR_API_KEY" not in notify_step
    assert "python -m diamond_feed.notify" in notify_step
    assert summarize.index("git push origin") < summarize.index("python -m diamond_feed.notify")


def test_summary_notify_requires_an_actual_push_and_stages_only_summary_outputs():
    summarize = (WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8")
    publish_step = _workflow_step(summarize, "Commit and push summary outputs")
    notify_step = _workflow_step(summarize, "Send Bark notifications")

    exact_allowlist = """          allowed_outputs=(
            "ai_summary_feed.xml"
            "ai_summary.html"
            "device_focus_feed.xml"
            "ai_usage.json"
            "state.json"
          )
"""
    assert exact_allowlist in publish_step
    assert "diamond-notification.json" not in publish_step
    assert "runner.temp" not in publish_step
    assert "git add -- ." not in publish_step
    assert "git add -A" not in publish_step

    pushed_false = 'echo "pushed=false" >> "$GITHUB_OUTPUT"'
    no_op_guard = "if git diff --cached --quiet; then"
    push = 'git push origin "HEAD:${GITHUB_REF_NAME}"'
    pushed_true = 'echo "pushed=true" >> "$GITHUB_OUTPUT"'
    no_op_branch = publish_step.split(no_op_guard, 1)[1].split("fi", 1)[0]

    assert publish_step.index(pushed_false) < publish_step.index(no_op_guard)
    assert "exit 0" in no_op_branch
    assert publish_step.count(pushed_true) == 1
    assert publish_step.index(push) < publish_step.index(pushed_true)
    assert pushed_true not in publish_step.split(push, 1)[0]
    assert "steps.publish.outputs.pushed == 'true'" in notify_step


def test_empty_summary_queue_can_publish_without_preexisting_output_files():
    summarize = (WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8")

    guarded_add = """          if (( ${#existing_outputs[@]} > 0 )); then
            git add -- "${existing_outputs[@]}"
          fi
          if git diff --cached --quiet; then
"""
    assert guarded_add in summarize
    assert (
        "git add -- ai_summary_feed.xml ai_summary.html device_focus_feed.xml ai_usage.json state.json"
        not in summarize
    )


def test_summary_validates_generated_publication_before_commit_and_notification():
    summarize = (WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8")

    validation_step = _workflow_step(summarize, "Validate generated publication")
    publish_step = _workflow_step(summarize, "Commit and push summary outputs")
    notify_step = _workflow_step(summarize, "Send Bark notifications")
    failure_step = _workflow_step(summarize, "Propagate summary failure")

    assert "id: validate" in validation_step
    assert "continue-on-error: true" in validation_step
    assert "steps.summarize.outcome == 'success'" in validation_step
    assert "test_repository_outputs_have_sustainable_cross_file_invariants" in validation_step
    assert summarize.index("Generate bounded DeepSeek digest") < summarize.index(
        "Validate generated publication"
    ) < summarize.index("Commit and push summary outputs")
    assert "steps.validate.outcome == 'success'" in publish_step
    assert "steps.validate.outcome == 'success'" in notify_step
    assert "steps.validate.outcome == 'failure'" in failure_step


def test_failed_collection_keeps_only_this_runs_failure_report_without_publishing():
    workflow = (WORKFLOW_DIRECTORY / "collect.yml").read_text(encoding="utf-8")
    collect = _workflow_step(workflow, "Collect diamond literature")
    archive = _workflow_step(workflow, "Keep failed collection diagnostics")
    publish = _workflow_step(workflow, "Commit and push collection outputs")

    assert "id: collect" in collect and "continue-on-error" not in collect
    assert '--failures "${{ runner.temp }}/diamond-fetch-failures.tsv"' in collect
    assert "steps.collect.outcome == 'failure'" in archive and "failure()" in archive
    assert "uses: actions/upload-artifact@" in archive
    assert "path: ${{ runner.temp }}/diamond-fetch-failures.tsv" in archive
    assert "state.json" not in archive and "filtered_feed.xml" not in archive
    assert "steps.collect.outcome == 'success'" in publish
    assert 'cp -- "$RUNNER_TEMP/diamond-fetch-failures.tsv" fetch_failures.tsv' in publish


def test_partial_digest_is_validated_and_invalid_publication_can_stage_only_valid_usage():
    workflow = (WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8")
    validate = _workflow_step(workflow, "Validate generated publication")
    publish = _workflow_step(workflow, "Commit and push summary outputs")
    archive = _workflow_step(workflow, "Keep usage on validation failure")
    assert "!cancelled()" in validate
    assert "(steps.summarize.outcome == 'success' || steps.summarize.outcome == 'failure')" in validate
    assert "PUBLICATION_VALID: ${{ steps.validate.outcome == 'success' }}" in publish
    restricted = publish.split('if [[ "$PUBLICATION_VALID" != "true" ]]; then', 1)[1].split('existing_outputs=()', 1)[0]
    assert '_usage_entries' in restricted
    assert 'git restore --worktree -- "$output"' in restricted
    assert 'allowed_outputs=("ai_usage.json")' in restricted
    assert publish.index('allowed_outputs=("ai_usage.json")') < publish.index('git add --')
    assert "steps.validate.outcome == 'failure'" in archive
    assert "uses: actions/upload-artifact@" in archive and "path: ai_usage.json" in archive
    assert "state.json" not in archive and "summary_feed.xml" not in archive


@pytest.mark.parametrize("invalid_ledger", [False, True])
def test_failed_validation_publisher_against_a_local_git_remote(tmp_path, invalid_ledger):
    git = shutil.which("git")
    bash = (Path(git).resolve().parents[1] / "bin/bash.exe" if git and os.name == "nt"
            else shutil.which("bash"))
    if not git or not bash or not Path(bash).is_file():
        pytest.skip("requires Git and Bash as used by GitHub Actions")
    step = _workflow_step((WORKFLOW_DIRECTORY / "summarize.yml").read_text(encoding="utf-8"),
                          "Commit and push summary outputs")
    script = dedent(step.split("        run: |\n", 1)[1])
    repo = tmp_path / "repository"
    repo.mkdir()
    remote = tmp_path / "remote.git"

    def run_git(*args):
        return subprocess.check_output([git, *args], cwd=repo, text=True, encoding="utf-8").strip()

    run_git("init", "--bare", str(remote))
    run_git("init", "-b", "main")
    run_git("remote", "add", "origin", str(remote))
    published = ("ai_summary_feed.xml", "ai_summary.html", "device_focus_feed.xml", "state.json")
    for filename in published:
        (repo / filename).write_text("last valid publication\n", encoding="utf-8")
    shutil.copyfile("paper_feed_config.json", repo / "paper_feed_config.json")
    ledger = repo / "ai_usage.json"
    entry = dict(date="2026-12-01", token_usage_complete=True, candidates=1, processed=1,
                 selected=1, requests=1, prompt_tokens=20, completion_tokens=5, total_tokens=25)
    ledger.write_text(json.dumps([entry]), encoding="utf-8")
    run_git("add", "--", *published, "paper_feed_config.json", ledger.name)
    run_git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-m", "fixture")
    run_git("push", "origin", "main")
    before = run_git("rev-parse", "HEAD")
    for filename in published:
        (repo / filename).write_text("invalid generated output\n", encoding="utf-8")
    ledger.write_text("{}" if invalid_ledger else json.dumps([dict(entry, requests=3)]), encoding="utf-8")
    result = subprocess.run(
        [str(bash), "-eo", "pipefail", "-c", script], cwd=repo, capture_output=True,
        env={**os.environ, "PUBLICATION_VALID": "false", "GITHUB_REF_NAME": "main",
             "GITHUB_OUTPUT": (tmp_path / "step-output").as_posix(),
             "PYTHONPATH": str(Path("src").resolve()),
             "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])},
    )
    head = run_git("--git-dir", str(remote), "rev-parse", "main")
    if invalid_ledger:
        assert result.returncode != 0 and head == before
    else:
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert run_git("--git-dir", str(remote), "diff", "--name-only", before, head) == ledger.name
        assert json.loads(run_git("--git-dir", str(remote), "show", "main:ai_usage.json"))[0]["requests"] == 3


def test_ncd_workflow_screens_without_general_quota_and_persists_each_delivery_phase():
    path = WORKFLOW_DIRECTORY / "ncd.yml"
    assert path.is_file(), "NCD tracking must run automatically on GitHub"
    workflow = path.read_text(encoding="utf-8")
    assert "cron: '47 */6 * * *'" in workflow
    assert "group: diamond-paper-feed-${{ github.ref }}" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "smoke_paper_key:" in workflow
    assert "python -m pytest -q" in workflow
    screen = _workflow_step(workflow, "Screen every new NCD paper")
    publish = _workflow_step(workflow, "Publish NCD outbox before sending")
    deliver = _workflow_step(workflow, "Deliver pending NCD papers through Bark")
    receipts = _workflow_step(workflow, "Publish NCD delivery receipts")
    failure = _workflow_step(workflow, "Propagate NCD failures")
    assert 'git add -- "ncd_watch.json" "ncd_feed.xml"' in publish
    assert 'git add -- "ncd_watch.json" "ncd_feed.xml"' in receipts
    assert "diamond_feed.ncd --screen" in screen
    assert "DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}" in screen
    assert "SEMANTIC_SCHOLAR_API_KEY: ${{ secrets.SEMANTIC_SCHOLAR_API_KEY }}" in screen
    assert "BARK_TOKEN" not in screen
    assert "continue-on-error: true" in screen
    assert "NCD_SMOKE_PAPER_KEY: ${{ inputs.smoke_paper_key }}" in screen
    assert '"${{ inputs.smoke_paper_key }}"' not in screen
    assert "always()" in publish and "steps.screen.outcome" in publish
    assert "BARK_TOKEN: ${{ secrets.BARK_TOKEN }}" in deliver
    assert "DEEPSEEK_API_KEY" not in deliver
    assert "SEMANTIC_SCHOLAR_API_KEY" not in deliver
    assert "diamond_feed.ncd --deliver" in deliver
    assert "steps.publish.outcome == 'success'" in deliver
    assert "steps.publish.outputs.pushed" not in deliver, "Previously persisted failed notifications must also be retried"
    assert "continue-on-error: true" in deliver
    assert "always()" in receipts and "steps.deliver.outcome" in receipts
    _assert_publish_retries(publish)
    _assert_publish_retries(receipts)
    assert "steps.screen.outcome == 'failure'" in failure
    assert "steps.deliver.outcome == 'failure'" in failure
    assert workflow.index("Screen every new NCD paper") < workflow.index("Publish NCD outbox before sending") < workflow.index("Deliver pending NCD papers through Bark") < workflow.index("Publish NCD delivery receipts")
    assert "git add -A" not in workflow and "git add -- ." not in workflow


def test_readme_documents_the_independent_ncd_feed_url():
    readme = Path("README.md").read_text(encoding="utf-8")
    assert "https://llxyyds666.github.io/diamond-paper-feed/ncd_feed.xml" in readme
    assert "NCD/UNCD 专项 RSS" in readme
