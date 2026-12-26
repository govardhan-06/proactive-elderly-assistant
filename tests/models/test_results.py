"""The published scores belong to the prompts, errand types and thresholds in the repo."""

import json

from evals import run


def test_the_scores_are_for_what_is_in_the_repo_now():
    saved = json.loads(run.RESULTS.read_text())["hash"]
    assert saved == run.prompts_hash(), "prompts, errand types or thresholds changed: run evals/run.py again"


def test_a_change_to_any_of_them_changes_the_hash(monkeypatch, tmp_path):
    import shutil

    for folder in ("prompts", "errand_types", "app/models"):
        shutil.copytree(run.ROOT / folder, tmp_path / folder)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    before = run.prompts_hash()
    for name in ("prompts/judge.toml", "prompts/read.md", "errand_types/refill.toml", "app/models/shapes.py"):
        path = tmp_path / name
        original = path.read_text()
        path.write_text(original + "\n# changed")
        assert run.prompts_hash() != before, name
        path.write_text(original)
    assert run.prompts_hash() == before
