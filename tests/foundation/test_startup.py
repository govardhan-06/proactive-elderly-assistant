import shutil

import pytest
from fastapi.testclient import TestClient

from app import delivery, errand_types, schedules, tasks
from app.agent import loop
from app.config import settings
from app.main import app


@pytest.fixture
def folder(tmp_path, monkeypatch):
    shutil.copytree(errand_types.FOLDER, tmp_path, dirs_exist_ok=True)
    monkeypatch.setattr(errand_types, "FOLDER", tmp_path)
    return tmp_path


def test_the_four_errand_types_load():
    types = errand_types.load()
    assert set(types) == {"refill", "grocery", "appointment", "general"}
    assert types["refill"].exact_match and not types["grocery"].exact_match


@pytest.mark.parametrize(
    "old, new",
    [
        ('use_when = "', 'surprise = 1\nuse_when = "'),
        ('share_before_yes = ["items"]', 'share_before_yes = ["items", "diagnosis"]'),
        ('share_before_yes = ["items"]', 'share_before_yes = ["items", "address"]'),
        ('share_after_yes = ["person_name", "address"]', 'share_after_yes = ["bank_account"]'),
        ('use_when = "', "use_when = "),
    ],
    ids=["unknown key", "shares a missing field", "address before a yes", "after a yes too", "broken file"],
)
def test_a_bad_errand_type_stops_startup_and_is_named(folder, old, new):
    text = (folder / "grocery.toml").read_text()
    assert old in text
    (folder / "grocery.toml").write_text(text.replace(old, new, 1))
    with pytest.raises(errand_types.BadErrandType, match="grocery.toml"):
        with TestClient(app):
            pass


def test_healthz_says_what_is_down(database, monkeypatch):
    with TestClient(app) as client:
        assert (client.get("/healthz").status_code, client.get("/healthz").json()) == (
            200,
            {"postgres": "ok", "redis": "ok"},
        )
        monkeypatch.setattr(settings, "redis_url", "redis://localhost:1/0")
        response = client.get("/healthz")
        assert (response.status_code, response.json()) == (503, {"postgres": "ok", "redis": "unreachable"})


@pytest.mark.parametrize(
    "task, module, args",
    [
        ("deliver", delivery, [7]),
        ("process_inbox", delivery, [7]),
        ("look_up", delivery, [7]),
        ("poll_inbound", delivery, []),
        ("run_wakeup", loop, [7]),
        ("scan", schedules, []),
    ],
)
def test_each_task_calls_its_function(monkeypatch, task, module, args):
    got = []
    monkeypatch.setattr(module, task, lambda *a: got.append(list(a)))
    getattr(tasks, task).apply(args=args, throw=True)
    assert got == [args]


def test_beat_names_real_tasks_and_nothing_is_acknowledged_late():
    schedule = {entry["task"]: entry["schedule"] for entry in tasks.celery.conf.beat_schedule.values()}
    assert schedule == {"app.tasks.scan": 30, "app.tasks.poll_inbound": 180}
    assert set(schedule) <= set(tasks.celery.tasks)
    assert not any(task.acks_late for task in tasks.celery.tasks.values())
