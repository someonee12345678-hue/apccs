"""Inputs: local build metadata. Outputs: sample panel data. Errors: missing fields are reported."""

from pathlib import Path

from apccs2_mission_versions import git_commit, revision


PANEL = {"id": "about-this-build", "title": "About this build", "order": 10}


def data(ctx: dict) -> dict:
    """Inputs: server context. Outputs: revision, observation time and test status. Errors: none."""
    config = ctx["config"]
    commit = revision(config.get("commit_sha")) or git_commit(Path(config["repo_root"]))
    tests = config.get("test_status")
    return {
        "commit": commit,
        "time": ctx["now"].isoformat(),
        "tests": tests if isinstance(tests, str) and tests.strip() else "No test result recorded",
    }
