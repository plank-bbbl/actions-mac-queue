import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import macqueue as m

def test_duration():
    assert m.parse_duration("90s") == 90
    assert m.parse_duration("20m") == 1200
    assert m.parse_duration("1h30m") == 5400
    assert m.parse_duration("15") == 900

def test_percentile():
    assert m.percentile([10, 20, 30], 50) == 20
    assert m.percentile([0, 100], 90) == 90

def test_queue_wait():
    run = {"created_at": "2026-12-28T10:00:00Z"}
    job = {"labels": ["macos-15"], "steps": [{"started_at": "2026-12-28T10:12:00Z"}]}
    assert m.queue_wait_sec(run, job) == 720
    assert m.queue_wait_sec(run, {"labels": [], "steps": []}) is None
    assert m.is_mac_job(job) and not m.is_mac_job({"labels": ["ubuntu-latest"]})

def test_active_guard():
    runs = [
        {"status": "queued", "path": ".github/workflows/mac.yml", "head_branch": "main"},
        {"status": "completed", "path": ".github/workflows/mac.yml", "head_branch": "main"},
        {"status": "in_progress", "path": ".github/workflows/ci.yml", "head_branch": "main"},
    ]
    assert len(m.active_runs(runs, ".github/workflows/mac.yml", "main")) == 1

def test_cron():
    cron, _ = m.cron_for_local_time("07:30", "Asia/Shanghai")
    assert cron == "30 23 * * *"
    cron, _ = m.cron_for_local_time("20:07", "Asia/Tokyo")
    assert cron == "7 11 * * *"

def test_plan():
    tips = "\n".join(m.plan_advice("jobs:\n  b:\n    runs-on: macos-14\n"))
    assert "退役" in tips and "timeout-minutes" in tips and "concurrency" in tips
    tips = "\n".join(m.plan_advice("runs-on: ubuntu-latest\n"))
    assert "不是 mac" in tips
    ok = ("concurrency: x\njobs:\n  b:\n    runs-on: macos-15\n"
          "    timeout-minutes: 30\n    steps:\n      - uses: actions/cache@v4\n"
          "on: workflow_dispatch\n")
    tips = "\n".join(m.plan_advice(ok))
    assert "🔴" not in tips and "🟡" not in tips
