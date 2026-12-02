import json

import pytest

from aws_auto_research import aws
from aws_auto_research.experiment_runners.ec2 import EC2Runner
from aws_auto_research.experiment_runners.local import LocalRunner
from conftest import FakeBackend, build


# ---- shared steps (backend-agnostic) -----------------------------------------

def test_sync_code_issues_checkout(settings, project):
    be = FakeBackend()
    r = build(LocalRunner, settings, project, be)
    r.sync_code()
    assert any("git checkout -f -B" in c and settings.branch in c for c in be.commands)


def test_run_eval_reads_metrics(settings, project, capsys):
    be = FakeBackend(outputs={"metrics.json": '{"metric": 0.87, "peak_vram_mb": 512}'})
    r = build(LocalRunner, settings, project, be)
    m = r.run_eval()
    assert m is not None and m.metric == 0.87
    # stale-clear happened before the eval
    assert any(c.startswith("rm -f metrics.json") for c in be.commands)
    out = capsys.readouterr().out
    assert "metric: 0.87" in out and "peak_vram_mb: 512" in out


def test_run_eval_missing_metrics_is_crash(settings, project, capsys):
    be = FakeBackend()  # no metrics.json output
    r = build(LocalRunner, settings, project, be)
    assert r.run_eval() is None
    assert "ERROR" in capsys.readouterr().out


def test_push_and_collect_commands(settings, project):
    be = FakeBackend()
    r = build(LocalRunner, settings, project, be)
    r.push_branch()
    r.collect_artifacts("/tmp/ckpt")
    cmds = "\n".join(be.commands)
    assert f"git push origin {settings.branch}" in cmds
    assert "aws s3 cp run.log s3://bucket/demo/experiments/step-1-baseline/run.log" in cmds
    assert "aws s3 cp benchmarks/ s3://bucket/demo/benchmarks/step-1-baseline/" in cmds
    assert "aws s3 cp '/tmp/ckpt' s3://bucket/demo/checkpoints/step-1-baseline/" in cmds


# ---- results carry no self-reported cost (dispatcher meters it) -------------

@pytest.mark.parametrize("runner_cls", [LocalRunner, EC2Runner])
def test_write_result_has_no_cost(settings, project, runner_cls):
    r = build(runner_cls, settings, project, FakeBackend())
    r.write_result("keep", "0.5", "null", 300, notes="x")
    res = json.loads(open(settings.result_file).read())
    assert "cost_usd" not in res and "worker_uptime_seconds" not in res
    assert res["metric_value"] == "0.5" and res["peak_vram_mb"] is None and res["run_seconds"] == 300


def test_ec2_finalize_raises_when_stop_fails(settings, project, mocker):
    mocker.patch.object(aws, "stop_instance", return_value=False)
    r = build(EC2Runner, settings, project, FakeBackend())
    with pytest.raises(RuntimeError):
        r.finalize()


# ---- ec2 prepare state machine (mocked AWS, no real waits) -------------------

def test_ec2_prepare_ready(settings, project, mocker):
    mocker.patch.object(aws, "instance_state", return_value="running")
    mocker.patch.object(aws, "wait_state", return_value=True)
    be = FakeBackend(outputs={".worker-bootstrap-complete": ""})  # test -f -> ok (exit 0)
    r = build(EC2Runner, settings, project, be)
    r.prepare(sleep=lambda _s: None)  # marker present immediately
    assert any("test -f ~/.worker-bootstrap-complete" in c for c in be.commands)


def test_ec2_prepare_starts_when_stopped(settings, project, mocker):
    # prepare checks state twice before starting (initial + the "!= running" gate), then again in
    # the readiness loop → stopped, stopped, running.
    states = iter(["stopped", "stopped", "running"])
    mocker.patch.object(aws, "instance_state", side_effect=lambda *a, **k: next(states, "running"))
    mocker.patch.object(aws, "wait_state", return_value=True)
    start = mocker.patch.object(aws, "start_instance")
    be = FakeBackend(outputs={".worker-bootstrap-complete": ""})
    r = build(EC2Runner, settings, project, be)
    r.prepare(sleep=lambda _s: None)
    start.assert_called_once()


def test_ec2_prepare_capacity_error(settings, project, mocker):
    mocker.patch.object(aws, "instance_state", return_value="stopped")
    mocker.patch.object(aws, "wait_state", return_value=True)
    r = build(EC2Runner, settings, project, FakeBackend())
    mocker.patch.object(r, "_start", side_effect=aws.CapacityError("no capacity"))
    with pytest.raises(aws.CapacityError):
        r.prepare(sleep=lambda _s: None)


def test_eval_time_accumulates_across_resumed_runs_and_wins_over_the_agent(settings, project, monkeypatch):
    from aws_auto_research.experiment_runners import base
    clock = iter([0.0, 5400.0, 6000.0, 8100.0])             # two run-eval calls: 90 min, then 35 min
    import types, time as _time
    monkeypatch.setattr(base, "time", types.SimpleNamespace(**{**vars(_time), "monotonic": lambda: next(clock)}))
    r = build(LocalRunner, settings, project, FakeBackend())
    r.run_eval(); r.run_eval()
    r.write_result("keep", "0.5", "null", 0, notes="the agent could not know")
    assert json.loads(open(settings.result_file).read())["run_seconds"] == 7500


def test_write_result_keeps_the_agents_time_when_nothing_was_measured(settings, project):
    r = build(LocalRunner, settings, project, FakeBackend())
    r.write_result("crash", "null", "null", 42)
    assert json.loads(open(settings.result_file).read())["run_seconds"] == 42
