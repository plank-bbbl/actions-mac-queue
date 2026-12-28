#!/usr/bin/env python3
"""Actions Mac Queue — GitHub Actions macOS 排队监控 / 提前触发 / 有上限重试。

实话先说：GitHub 的 macOS runner 队列没有插队口。
- 并行刷多个 run 不会更快，只会把队列堵得更死（还可能触发滥用风控）。
- 取消再重排 = 掉到队尾，通常更慢。
真正能做的只有三件：提前触发、选对 label（不同 label 是不同池子）、
盯着排队状态并在卡死时有上限地重试一次。本工具只做这三件，
带防重复触发护栏，不刷、不占机空转、不多账号。

用法见 README.md。零依赖，Python 3.9+，Termux / Linux / macOS / Windows 可跑。
鉴权：优先用已登录的 gh CLI；没有 gh 时用 GH_TOKEN / GITHUB_TOKEN 环境变量。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

VERSION = "0.1.0"
MIN_POLL = 15          # 秒：轮询下限，防止打爆 API
MAX_ATTEMPTS_CAP = 3   # 重试上限硬顶
MIN_COOLDOWN = 60      # 秒：重试冷却下限

# 2026-12 现状（actions/runner-images + GitHub changelog 2026-10-01）：
# macos-latest = macos-26 (arm64)；macos-15 (arm64) 在役；
# macos-14 已于 2026-11-02 退役；Intel 只剩 macos-15-intel / macos-26-intel，池子小。
MAC_LABELS = {
    "macos-latest": ("arm64", "现指向 macos-26，会随迁移变；建议钉死版本"),
    "macos-26": ("arm64", "最新池子"),
    "macos-15": ("arm64", "在役；26 排长队时可换这个池子试（不要两个一起发）"),
    "macos-15-intel": ("x86_64", "Intel 池子小、排队久，非 x86 刚需别用"),
    "macos-26-intel": ("x86_64", "Intel 池子小、排队久，非 x86 刚需别用"),
    "macos-14": ("arm64", "已于 2026-11-02 退役，job 会直接失败"),
    "macos-13": ("x86_64", "已退役"),
    "macos-12": ("x86_64", "已退役"),
}


# ---------- 纯函数（有单测） ----------

def parse_duration(s: str) -> float:
    """'90s' / '20m' / '1h' / '1h30m' / 纯数字=分钟 -> 秒"""
    s = s.strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s) * 60
    total, pos = 0.0, 0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)([smh])", s):
        total += float(num) * {"s": 1, "m": 60, "h": 3600}[unit]
        pos += len(num) + 1
    if pos != len(s) or total <= 0:
        raise ValueError(f"时长格式不对: {s!r}（例 90s / 20m / 1h30m）")
    return total


def fmt_dur(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def percentile(values: list[float], p: float) -> float:
    if not values:
        raise ValueError("empty")
    vs = sorted(values)
    k = (len(vs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(vs) - 1)
    return vs[lo] + (vs[hi] - vs[lo]) * (k - lo)


def queue_wait_sec(run: dict, job: dict) -> float | None:
    """排队等待估算：run 创建 -> job 第一个 step 真正开始。
    API 的 job.started_at 在排队时也会填，不可信；step 的 started_at
    是 runner 真接单后才有的。没有 step 时间就返回 None，不编数。"""
    created = parse_ts(run.get("created_at"))
    steps = [parse_ts(s.get("started_at")) for s in job.get("steps") or []]
    steps = [t for t in steps if t]
    if not created or not steps:
        return None
    return max(0.0, (min(steps) - created).total_seconds())


def is_mac_job(job: dict) -> bool:
    return any("macos" in str(l).lower() for l in job.get("labels") or [])


def active_runs(runs: list[dict], workflow_path: str | None, branch: str | None) -> list[dict]:
    """同 workflow + 同分支上 queued/in_progress 的 run（防重复触发护栏用）。"""
    out = []
    for r in runs:
        if r.get("status") not in ("queued", "in_progress", "waiting", "pending", "requested"):
            continue
        if workflow_path and r.get("path") != workflow_path:
            continue
        if branch and r.get("head_branch") != branch:
            continue
        out.append(r)
    return out


def cron_for_local_time(hhmm: str, tz_name: str) -> tuple[str, str]:
    """本地 HH:MM -> GitHub schedule cron（UTC）。返回 (cron, 说明)。
    只支持固定偏移换算的常见时区；夏令时地区请注意偏移会变。"""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm.strip())
    if not m:
        raise ValueError(f"时间格式不对: {hhmm!r}（例 07:30）")
    h, mi = int(m.group(1)), int(m.group(2))
    offsets = {"Asia/Shanghai": 8, "Asia/Tokyo": 9, "UTC": 0,
               "America/New_York": -5, "America/Los_Angeles": -8, "Europe/London": 0}
    if tz_name not in offsets:
        raise ValueError(f"暂不支持时区 {tz_name}，支持: {', '.join(offsets)}")
    utc_h = (h - offsets[tz_name]) % 24
    note = "GitHub schedule 用 UTC，且高峰期会延迟甚至丢弃；只在默认分支生效。"
    if tz_name in ("America/New_York", "America/Los_Angeles", "Europe/London"):
        note += " 该时区有夏令时，偏移半年变一次，记得改 cron。"
    return f"{mi} {utc_h} * * *", note


def next_local_datetime(hhmm: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now().astimezone()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm.strip())
    if not m:
        raise ValueError(f"时间格式不对: {hhmm!r}（例 07:30）")
    target = now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                         second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def plan_advice(yaml_text: str) -> list[str]:
    """静态分析 workflow，给排队相关建议。只看文本，不跑 YAML 解析器。"""
    tips: list[str] = []
    labels = re.findall(r"runs-on:\s*\[?([^\n\]]+)", yaml_text)
    flat = " ".join(labels).lower()
    if "macos" not in flat:
        tips.append("没找到 macOS runs-on：这不是 mac job，不用抢 mac 队列。")
        return tips
    for label, (_arch, note) in MAC_LABELS.items():
        if re.search(rf"\b{re.escape(label)}\b", flat):
            if label in ("macos-14", "macos-13", "macos-12"):
                tips.append(f"🔴 {label}：{note}。改 macos-15 或 macos-26。")
            elif "intel" in label:
                tips.append(f"🟡 {label}：{note}。能跑 arm64 就换 macos-15/26。")
            elif label == "macos-latest":
                tips.append(f"🟡 macos-latest：{note}。钉 macos-26 或 macos-15，"
                            "两个池子哪个排得短用哪个（一次只发一个）。")
            else:
                tips.append(f"🟢 {label}：{note}。")
    if "timeout-minutes" not in yaml_text:
        tips.append("🟡 没设 timeout-minutes：卡死的 job 能占机 6 小时。mac job 建议 30–60。")
    if "concurrency:" not in yaml_text:
        tips.append("🟡 没设 concurrency：连推几次就排几个 mac job 互相堵。"
                    "push 型 CI 加 concurrency + cancel-in-progress: true，旧的自动让位。")
    if "actions/cache" not in yaml_text and "cache:" not in yaml_text:
        tips.append("🟡 没看到缓存：mac 分钟最贵，依赖缓存能少占机几分钟，队列也跟着短。")
    if "schedule:" not in yaml_text and "workflow_dispatch" not in yaml_text:
        tips.append("🟡 没有 workflow_dispatch/schedule：想提前触发得先有手动或定时入口。")
    if re.search(r"(?m)^\s*(?:-\s*)?(?:run:\s*)?sleep\s+\d", yaml_text):
        tips.append("🔴 workflow 里有 sleep 占机：空转不算抢机，还可能被判滥用。删掉。")
    tips.append("💡 把能在 Linux 做的步骤（lint/打包/上传）拆到 ubuntu job，"
                "mac job 只留必须在 mac 上跑的，占机越短排队越快。")
    return tips


# ---------- GitHub API ----------

class GH:
    def __init__(self):
        self.token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        self.use_gh = not self.token and shutil.which("gh") is not None
        if not self.token and not self.use_gh:
            sys.exit("没找到 gh CLI，也没设 GH_TOKEN/GITHUB_TOKEN。先装 gh 并 gh auth login。")

    def call(self, method: str, path: str, body: dict | None = None):
        if self.use_gh:
            cmd = ["gh", "api", "-X", method, path]
            if body is not None:
                cmd += ["--input", "-"]
            p = subprocess.run(cmd, input=json.dumps(body) if body is not None else None,
                               capture_output=True, text=True)
            if p.returncode != 0:
                raise RuntimeError(f"gh api {method} {path} 失败: {p.stderr.strip()[:300]}")
            return json.loads(p.stdout) if p.stdout.strip() else None
        req = urllib.request.Request(
            "https://api.github.com" + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "User-Agent": f"actions-mac-queue/{VERSION}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code in (403, 429):
                raise RuntimeError(f"API 限流/拒绝 ({e.code})，停手别重试刷: {detail}")
            raise RuntimeError(f"API {method} {path} -> {e.code}: {detail}")


def runs_of(gh: GH, repo: str, workflow: str | None, per_page: int = 30) -> list[dict]:
    if workflow:
        data = gh.call("GET", f"/repos/{repo}/actions/workflows/{workflow}/runs?per_page={per_page}")
    else:
        data = gh.call("GET", f"/repos/{repo}/actions/runs?per_page={per_page}")
    return data.get("workflow_runs", [])


def jobs_of(gh: GH, repo: str, run_id: int) -> list[dict]:
    return gh.call("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100").get("jobs", [])


def notify(title: str, text: str):
    print("\a", end="", flush=True)  # 终端响铃
    for cmd in (["termux-notification", "--title", title, "--content", text],
                ["notify-send", title, text]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, capture_output=True)
            return


def run_line(r: dict) -> str:
    created = parse_ts(r.get("created_at"))
    age = fmt_dur((datetime.now(timezone.utc) - created).total_seconds()) if created else "?"
    return (f"#{r['run_number']} id={r['id']} {r['name']} [{r['status']}"
            f"{'/' + r['conclusion'] if r.get('conclusion') else ''}] "
            f"分支={r.get('head_branch')} 已等/已跑={age} {r.get('html_url','')}")


# ---------- 子命令 ----------

def cmd_status(gh, a):
    runs = runs_of(gh, a.repo, a.workflow)
    shown = 0
    for r in runs:
        if not a.all and r["status"] == "completed":
            continue
        print(run_line(r))
        if r["status"] != "completed":
            for j in jobs_of(gh, a.repo, r["id"]):
                labels = ",".join(j.get("labels") or [])
                print(f"    job {j['name']} [{j['status']}] labels={labels}"
                      f"{' 🍎mac' if is_mac_job(j) else ''}")
        shown += 1
    if not shown:
        print("没有排队/运行中的 run。用 dispatch 提前触发，或 --all 看最近完成的。")
    return 0


def watch(gh, repo, run_id, interval, timeout, do_notify) -> dict | None:
    interval = max(MIN_POLL, interval)
    deadline = time.time() + timeout if timeout else None
    last = None
    t0 = time.time()
    while True:
        r = gh.call("GET", f"/repos/{repo}/actions/runs/{run_id}")
        state = f"{r['status']}/{r.get('conclusion')}"
        if state != last:
            print(f"[{fmt_dur(time.time()-t0)}] {run_line(r)}", flush=True)
            if last and r["status"] == "in_progress":
                print("🍎 抢到了，runner 已接单。")
                if do_notify:
                    notify("mac runner 接单了", f"{repo} #{r['run_number']}")
            last = state
        if r["status"] == "completed":
            if do_notify:
                notify("Actions run 完成", f"{repo} #{r['run_number']} {r.get('conclusion')}")
            return r
        if deadline and time.time() > deadline:
            print(f"⏰ 盯了 {fmt_dur(timeout)} 还没完，状态 {state}。run 还在 GitHub 上排/跑，没取消它。")
            return None
        time.sleep(interval)


def cmd_watch(gh, a):
    r = watch(gh, a.repo, a.run_id, a.interval,
              parse_duration(a.timeout) if a.timeout else None, a.notify)
    if r is None:
        return 2
    return 0 if r.get("conclusion") == "success" else 1


def do_dispatch(gh, repo, workflow, ref, inputs, force, dry_run) -> dict | None:
    wf_path = workflow if workflow.startswith(".github/") else f".github/workflows/{workflow}"
    before = runs_of(gh, repo, workflow, per_page=30)
    actives = active_runs(before, wf_path, ref)
    if actives and not force:
        print("🛑 同 workflow 同分支已有排队/运行中的 run，再发一个只会堵队列，不发：")
        for r in actives:
            print("   " + run_line(r))
        print("盯它用 watch；真要再发加 --force（不推荐）。")
        return actives[0]
    if dry_run:
        print(f"[dry-run] 会 dispatch {repo} {workflow} ref={ref} inputs={inputs}，没真发。")
        return None
    max_id = max([r["id"] for r in before], default=0)
    gh.call("POST", f"/repos/{repo}/actions/workflows/{workflow}/dispatches",
            {"ref": ref, "inputs": inputs})
    print(f"已触发 {workflow}@{ref}，等新 run 出现…")
    for _ in range(12):
        time.sleep(5)
        for r in runs_of(gh, repo, workflow, per_page=10):
            if r["id"] > max_id and r.get("head_branch") == ref:
                print(run_line(r))
                return r
    print("触发成功但 60s 内没查到新 run，去 Actions 页看。")
    return None


def parse_inputs(pairs) -> dict:
    out = {}
    for p in pairs or []:
        if "=" not in p:
            sys.exit(f"--input 要 k=v 形式: {p}")
        k, v = p.split("=", 1)
        out[k] = v
    return out


def cmd_dispatch(gh, a):
    r = do_dispatch(gh, a.repo, a.workflow, a.ref, parse_inputs(a.input),
                    a.force, a.dry_run)
    if r and a.watch and not a.dry_run:
        done = watch(gh, a.repo, r["id"], a.interval, None, a.notify)
        return 0 if done and done.get("conclusion") == "success" else 1
    return 0


def cmd_retry(gh, a):
    """排队超过 max-wait 还没接单，才取消+rerun。有上限、有冷却、要确认。
    警告：rerun 回队尾，多数情况比继续等更慢——只适合疑似卡死（排 30m+）时用。"""
    max_wait = parse_duration(a.max_wait)
    attempts = min(a.max_attempts, MAX_ATTEMPTS_CAP)
    cooldown = max(MIN_COOLDOWN, parse_duration(a.cooldown))
    print(f"⚠️ 取消重排会掉到队尾，通常更慢。只在排队 >{fmt_dur(max_wait)} 疑似卡死时用。"
          f"最多重试 {attempts} 次，冷却 {fmt_dur(cooldown)}。")
    for attempt in range(attempts + 1):
        t0 = time.time()
        while True:
            r = gh.call("GET", f"/repos/{a.repo}/actions/runs/{a.run_id}")
            created = parse_ts(r["created_at"])
            queued_for = (datetime.now(timezone.utc) - created).total_seconds() \
                if r["status"] == "queued" else 0
            print(f"[{fmt_dur(time.time()-t0)}] {run_line(r)}", flush=True)
            if r["status"] == "completed":
                return 0 if r.get("conclusion") == "success" else 1
            if r["status"] == "in_progress":
                print("🍎 已接单，不重试，盯到完成。")
                done = watch(gh, a.repo, a.run_id, a.interval, None, a.notify)
                return 0 if done and done.get("conclusion") == "success" else 1
            if r["status"] == "queued" and queued_for >= max_wait:
                break
            time.sleep(max(MIN_POLL, a.interval))
        if attempt >= attempts:
            print(f"已重试 {attempts} 次还排队，停手。run 留在队列里继续等，或换 label 池子。")
            return 2
        if a.dry_run:
            print(f"[dry-run] 会取消 run {a.run_id}，冷却 {fmt_dur(cooldown)} 后 rerun。没真做。")
            return 0
        if not a.yes:
            if not sys.stdin.isatty():
                sys.exit("非交互环境要加 --yes 才执行取消重排。")
            if input(f"排队已超 {fmt_dur(max_wait)}，取消并重排？[y/N] ").lower() != "y":
                print("不重试，继续排队。")
                return 2
        gh.call("POST", f"/repos/{a.repo}/actions/runs/{a.run_id}/cancel")
        print("已发取消，等它落到 completed…")
        for _ in range(24):
            time.sleep(5)
            r = gh.call("GET", f"/repos/{a.repo}/actions/runs/{a.run_id}")
            if r["status"] == "completed":
                break
        print(f"冷却 {fmt_dur(cooldown)}（防刷）…")
        time.sleep(cooldown)
        gh.call("POST", f"/repos/{a.repo}/actions/runs/{a.run_id}/rerun")
        print(f"已 rerun（第 {attempt+1}/{attempts} 次重试），重新排队。")
    return 2


def cmd_stats(gh, a):
    runs = runs_of(gh, a.repo, a.workflow, per_page=min(a.limit, 50))
    waits, by_label = [], {}
    for r in runs:
        if r["status"] != "completed":
            continue
        for j in jobs_of(gh, a.repo, r["id"]):
            if not is_mac_job(j):
                continue
            w = queue_wait_sec(r, j)
            if w is None:
                continue
            waits.append(w)
            for l in j.get("labels") or []:
                if "macos" in l.lower():
                    by_label.setdefault(l, []).append(w)
    if not waits:
        print(f"最近 {len(runs)} 个 run 里没有可测的 mac job 排队数据"
              "（没跑过 mac / 被排队取消没 step 时间）。")
        return 0
    print(f"mac job 排队等待样本 {len(waits)} 个（run 创建→第一个 step 开始）：")
    print(f"  中位 {fmt_dur(percentile(waits,50))}  p90 {fmt_dur(percentile(waits,90))}"
          f"  最长 {fmt_dur(max(waits))}")
    for label, ws in sorted(by_label.items()):
        print(f"  {label}: {len(ws)} 个，中位 {fmt_dur(percentile(ws,50))}")
    med = percentile(waits, 50)
    print(f"💡 提前量建议：想在 T 时刻拿到结果，至少提前 {fmt_dur(percentile(waits,90))}（p90）触发；"
          f"中位情况提前 {fmt_dur(med)} 够。")
    return 0


def cmd_plan(gh, a):
    if a.file:
        text = open(a.file, encoding="utf-8").read()
        print(f"分析 {a.file}：")
    elif a.repo and a.workflow:
        path = a.workflow if a.workflow.startswith(".github/") \
            else f".github/workflows/{a.workflow}"
        data = gh.call("GET", f"/repos/{a.repo}/contents/{path}")
        text = base64.b64decode(data["content"]).decode()
        print(f"分析 {a.repo} {path}：")
    else:
        sys.exit("plan 要给本地文件，或 --repo + --workflow")
    for tip in plan_advice(text):
        print(" ", tip)
    return 0


def cmd_at(gh, a):
    """本地等到指定时刻再 dispatch 一次 = 提前抢机的正经做法：
    提前的是触发时间，不是占着机器。"""
    if a.in_:
        wait = parse_duration(a.in_)
        target = datetime.now().astimezone() + timedelta(seconds=wait)
    else:
        target = next_local_datetime(a.time)
        wait = (target - datetime.now().astimezone()).total_seconds()
    print(f"将在 {target:%Y-%m-%d %H:%M} 触发 {a.repo} {a.workflow}@{a.ref}"
          f"（等 {fmt_dur(wait)}，Ctrl-C 取消）")
    if a.dry_run:
        print("[dry-run] 不等、不发。")
        return 0
    while wait > 0:
        step = min(wait, 60)
        time.sleep(step)
        wait -= step
        if wait > 0:
            print(f"  还差 {fmt_dur(wait)}", flush=True)
    r = do_dispatch(gh, a.repo, a.workflow, a.ref, parse_inputs(a.input), a.force, False)
    if r and a.watch:
        done = watch(gh, a.repo, r["id"], a.interval, None, a.notify)
        return 0 if done and done.get("conclusion") == "success" else 1
    return 0


def cmd_cron(_gh, a):
    cron, note = cron_for_local_time(a.time, a.tz)
    print(f"# {a.tz} {a.time} 提前触发（贴进 workflow 的 on: 下）")
    print("on:")
    print("  schedule:")
    print(f'    - cron: "{cron}"')
    print("  workflow_dispatch:")
    print(f"# {note}")
    print("# 避开整点：GitHub schedule 整点最堵，分钟错开几分钟（如 :07/:37）更准时。")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="macqueue",
                                description="GitHub Actions macOS 排队监控/提前触发/有上限重试")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, repo=True):
        if repo:
            sp.add_argument("repo", help="owner/repo")
        sp.add_argument("--interval", type=int, default=30, help="轮询秒数（下限 15）")
        sp.add_argument("--notify", action="store_true", help="接单/完成时响铃+系统通知")

    sp = sub.add_parser("status", help="看排队/运行中的 run 和 mac job")
    sp.add_argument("repo"); sp.add_argument("--workflow"); sp.add_argument("--all", action="store_true")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("watch", help="盯一个 run 到接单/完成")
    common(sp); sp.add_argument("run_id", type=int); sp.add_argument("--timeout")
    sp.set_defaults(fn=cmd_watch)

    for name, fn, help_ in (("dispatch", cmd_dispatch, "触发一次（防重复护栏）"),
                            ("at", cmd_at, "等到指定时刻再触发一次")):
        sp = sub.add_parser(name, help=help_)
        common(sp)
        if name == "at":
            g = sp.add_mutually_exclusive_group(required=True)
            g.add_argument("--time", help="本地 HH:MM")
            g.add_argument("--in", dest="in_", help="多久后，如 30m")
        sp.add_argument("--workflow", required=True)
        sp.add_argument("--ref", default="main")
        sp.add_argument("--input", action="append", help="k=v，可多次")
        sp.add_argument("--watch", action="store_true")
        sp.add_argument("--force", action="store_true", help="已有排队也硬发（不推荐）")
        sp.add_argument("--dry-run", action="store_true")
        sp.set_defaults(fn=fn)

    sp = sub.add_parser("retry", help="排队超限才取消重排（有上限/冷却）")
    common(sp); sp.add_argument("run_id", type=int)
    sp.add_argument("--max-wait", default="30m")
    sp.add_argument("--max-attempts", type=int, default=1)
    sp.add_argument("--cooldown", default="5m")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(fn=cmd_retry)

    sp = sub.add_parser("stats", help="历史 mac 排队等待中位/p90，算提前量")
    sp.add_argument("repo"); sp.add_argument("--workflow")
    sp.add_argument("--limit", type=int, default=30)
    sp.set_defaults(fn=cmd_stats)

    sp = sub.add_parser("plan", help="分析 workflow 的 label/超时/concurrency")
    sp.add_argument("file", nargs="?"); sp.add_argument("--repo"); sp.add_argument("--workflow")
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("cron", help="生成提前触发的 schedule cron（UTC 换算）")
    sp.add_argument("--time", required=True); sp.add_argument("--tz", default="Asia/Shanghai")
    sp.set_defaults(fn=cmd_cron)

    a = p.parse_args(argv)
    gh = None if a.cmd in ("cron",) or (a.cmd == "plan" and a.file) else GH()
    try:
        return a.fn(gh, a)
    except KeyboardInterrupt:
        print("\n停了。已触发的 run 不受影响。")
        return 130
    except RuntimeError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
