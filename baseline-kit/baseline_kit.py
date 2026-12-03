#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
基线采集工具（Day 3-8 自动化）
只用 Python 3 标准库，不需要 pip install。

用法：
    python baseline_kit.py selftest                  # 自检，用合成数据跑一遍
    python baseline_kit.py run -c config.yaml        # 按配置采集，输出 baseline.csv

支持三类数据源：
    github  : 部署记录 + commit 时间 + Actions 运行时长
    gitlab  : deployments + pipelines
    argo    : Argo CD 同步历史（lead time 需配合本地 git 仓库取 commit 时间）

两个数（变更失败率、缺陷逃逸率）第三方系统给不全，需人工提供 CSV：
    failures.csv : promotion_id,service,failed(1/0)
    defects.csv  : defect_id,service,found_stage(pre|post),first_seen
脚本只做聚合，不改写原始数据。
"""

import argparse
import csv
import json
import os
import statistics
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# ---------------------------------------------------------------- 基础工具

def parse_time(text):
    """解析 ISO8601，兼容 Z 结尾与毫秒。"""
    if not text:
        return None
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        # 退化处理：截到秒
        try:
            dt = datetime.fromisoformat(t[:19])
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def pct(values, q):
    """分位数，空返回 None。q 取 0-100。"""
    if not values:
        return None
    vals = sorted(values)
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (q / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    frac = k - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac


def fmt_hours(seconds):
    """不足一小时用分钟，否则用小时。分钟级的数显示成 0.0 h 会让人以为是零。"""
    if seconds is None:
        return "N/A"
    if seconds < 3570:      # 59.5 分钟以内用分钟，再往上换小时，避免出现 60.0 min
        return "%.1f min" % (seconds / 60.0)
    return "%.1f h" % (seconds / 3600.0)


def summarize_seconds(seconds_list):
    """返回 dict：count / p50 / p90 / max，单位秒。"""
    if not seconds_list:
        return {"count": 0, "p50": None, "p90": None, "max": None}
    return {
        "count": len(seconds_list),
        "p50": pct(seconds_list, 50),
        "p90": pct(seconds_list, 90),
        "max": max(seconds_list),
    }


# ---------------------------------------------------------------- 配置

def load_config(path):
    """
    只解析 key: value 形式，避免引入 PyYAML。
    支持 # 注释、空行、两级缩进（section.key）。
    """
    cfg = {}
    section = ""
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            if not line.startswith(" ") and line.rstrip().endswith(":"):
                section = line.strip().rstrip(":")
                continue
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            cfg[(section + "." + k) if section and line.startswith(" ") else k] = v
    return cfg


# ---------------------------------------------------------------- HTTP

def http_json(url, token=None, timeout=30):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "baseline-kit/1.0")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:200]
        raise RuntimeError("HTTP %s for %s | %s" % (e.code, url, body))


# ---------------------------------------------------------------- 采集前校验

def require(cfg, key, hint):
    val = cfg.get(key)
    if val is None or str(val).strip() == "" or str(val).startswith("your-"):
        raise RuntimeError("缺少配置项 %s（%s）" % (key, hint))
    return val


# ---------------------------------------------------------------- 采集：GitHub

def collect_github(cfg):
    """
    返回 events: [{service, revision, deployed_at, commit_at}]
    以及 ci_runs: [{workflow, duration_s}]
    """
    repo = require(cfg, "github.repo", "填 owner/repo 全名")
    token = cfg.get("github.token", "")
    env = cfg.get("github.environment", "production")
    limit = int(cfg.get("github.limit", "100"))
    base = cfg.get("github.api_base", "https://api.github.com")

    q = urllib.parse.urlencode({"environment": env, "per_page": min(limit, 100)})
    deployments = http_json("%s/repos/%s/deployments?%s" % (base, repo, q), token)
    deployments = deployments[:limit]

    commit_cache = {}
    events = []
    for d in deployments:
        sha = d.get("sha")
        deployed_at = parse_time(d.get("created_at"))
        if not sha or not deployed_at:
            continue
        if sha not in commit_cache:
            try:
                c = http_json("%s/repos/%s/commits/%s" % (base, repo, sha), token)
                commit_cache[sha] = parse_time(
                    (c.get("commit", {}).get("committer") or {}).get("date")
                )
            except RuntimeError:
                commit_cache[sha] = None
        commit_at = commit_cache[sha]
        if not commit_at:
            continue
        events.append({
            "service": repo.split("/")[-1],
            "revision": sha[:12],
            "deployed_at": deployed_at,
            "commit_at": commit_at,
        })

    ci_runs = []
    try:
        runs = http_json(
            "%s/repos/%s/actions/runs?per_page=100" % (base, repo), token
        ).get("workflow_runs", [])
        for r in runs:
            created = parse_time(r.get("created_at"))
            updated = parse_time(r.get("updated_at"))
            if created and updated and r.get("conclusion") in ("success", "failure"):
                ci_runs.append({
                    "workflow": r.get("name") or "unknown",
                    "duration_s": (updated - created).total_seconds(),
                })
    except RuntimeError:
        pass

    return events, ci_runs


# ---------------------------------------------------------------- 采集：GitLab

def collect_gitlab(cfg):
    project = require(cfg, "gitlab.project_id", "填项目数字 ID 或 path")
    token = cfg.get("gitlab.token", "")
    env = cfg.get("gitlab.environment", "production")
    base = cfg.get("gitlab.api_base", "https://gitlab.com/api/v4")

    deps = http_json(
        "%s/projects/%s/deployments?environment=%s&per_page=100"
        % (base, project, env), token
    )
    events = []
    for d in deps:
        deployed_at = parse_time(d.get("created_at") or d.get("finished_at"))
        sha = d.get("sha")
        if not deployed_at or not sha:
            continue
        try:
            c = http_json("%s/projects/%s/repository/commits/%s" % (base, project, sha), token)
            commit_at = parse_time(c.get("committed_date"))
        except RuntimeError:
            commit_at = None
        if commit_at:
            events.append({
                "service": str(project),
                "revision": sha[:12],
                "deployed_at": deployed_at,
                "commit_at": commit_at,
            })

    ci_runs = []
    try:
        pipes = http_json("%s/projects/%s/pipelines?per_page=100" % (base, project), token)
        for p in pipes:
            s, e = parse_time(p.get("started_at")), parse_time(p.get("finished_at") or p.get("updated_at"))
            if s and e:
                ci_runs.append({"workflow": "pipeline", "duration_s": (e - s).total_seconds()})
    except RuntimeError:
        pass

    return events, ci_runs


# ---------------------------------------------------------------- 采集：Argo CD

def collect_argo(cfg):
    """
    Argo CD 只给 deployedAt 与 revision，commit 时间用本地 git 仓库回查。
    """
    server = require(cfg, "argo.server", "填 https://argocd.example.com").rstrip("/")
    token = cfg.get("argo.token", "")
    app = require(cfg, "argo.app", "填 Argo CD 应用名")
    repo_path = cfg.get("argo.repo_path", "")
    service = cfg.get("argo.service", app)

    data = http_json("%s/api/v1/applications/%s" % (server, app), token)
    history = (data.get("status") or {}).get("history") or []

    events = []
    for h in history:
        deployed_at = parse_time(h.get("deployedAt"))
        rev = h.get("revision")
        if not deployed_at or not rev:
            continue
        commit_at = git_commit_time(repo_path, rev) if repo_path else None
        if commit_at:
            events.append({
                "service": service,
                "revision": rev[:12],
                "deployed_at": deployed_at,
                "commit_at": commit_at,
            })
    return events, []


def git_commit_time(repo_path, rev):
    if not repo_path or not os.path.isdir(repo_path):
        return None
    try:
        out = subprocess.run(
            ["git", "-C", repo_path, "show", "-s", "--format=%cI", rev],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode != 0:
            return None
        return parse_time(out.stdout.strip())
    except Exception:
        return None


# ---------------------------------------------------------------- 计算

def compute_lead_time(events):
    """合并到生效时长（秒），按服务分组。"""
    by_service = {}
    for e in events:
        delta = (e["deployed_at"] - e["commit_at"]).total_seconds()
        if delta < 0:
            continue  # 时间倒挂，多半是 rebase 或时区问题，剔除不猜
        by_service.setdefault(e["service"], []).append(delta)
    return {svc: summarize_seconds(v) for svc, v in by_service.items()}


def compute_deploy_frequency(events, window_days):
    """每服务每周部署次数。"""
    if not events:
        return {}
    by_service = {}
    for e in events:
        by_service.setdefault(e["service"], []).append(e["deployed_at"])
    out = {}
    for svc, times in by_service.items():
        weeks = max(window_days / 7.0, 1.0)
        out[svc] = round(len(times) / weeks, 2)
    return out


def compute_ci_duration(ci_runs):
    """按 workflow 分组，返回 p50/p90/max（秒）。"""
    by_wf = {}
    for r in ci_runs:
        by_wf.setdefault(r["workflow"], []).append(r["duration_s"])
    return {wf: summarize_seconds(v) for wf, v in by_wf.items()}


def compute_cfr(failures):
    """
    failures: [{promotion_id, service, failed(0/1)}]
    分母 = 总部署数（不含预发，预发在采集阶段已过滤）
    """
    if not failures:
        return None
    total = len(failures)
    bad = sum(1 for f in failures if str(f.get("failed")).strip() in ("1", "true", "True"))
    return {"failed": bad, "total": total, "rate": bad / total if total else None}


def compute_escape(defects):
    """
    defects: [{defect_id, service, found_stage(pre|post), first_seen}]
    同一 defect_id 多次回归只算一次：按 id 去重，stage 取最早一次。
    """
    if not defects:
        return None
    seen = {}
    for d in defects:
        did = d.get("defect_id")
        if not did:
            continue
        stage = (d.get("found_stage") or "").strip().lower()
        if did not in seen:
            seen[did] = stage
        elif stage == "post" and seen[did] == "pre":
            seen[did] = "post"
    post = sum(1 for s in seen.values() if s == "post")
    total = len(seen)
    return {"post": post, "total": total, "rate": post / total if total else None}


# ---------------------------------------------------------------- 输出

def load_csv(path):
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    fields = ["metric", "service", "value", "count", "p50", "p90", "max", "window", "grade", "note"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def grade_by_sample(count):
    """与 probe.py 同一套规则：0 条 C，少于 20 条 B，否则 A。
    两边规则必须一致，否则体检说 B、取数说 A，看的人不知道该信哪个。"""
    if count == 0:
        return "C"
    if count < 20:
        return "B"
    return "A"


def build_rows(events, ci_runs, failures, defects, window_days):
    rows = []

    lt = compute_lead_time(events)
    for svc, s in lt.items():
        rows.append({
            "metric": "lead_time", "service": svc,
            "value": fmt_hours(s["p50"]), "count": s["count"],
            "p50": fmt_hours(s["p50"]), "p90": fmt_hours(s["p90"]),
            "max": fmt_hours(s["max"]), "window": "%d 天" % window_days,
            "grade": grade_by_sample(s["count"]),
            "note": "合入主干到生产生效" if s["count"] >= 20 else "样本 %d 条，不足 20，仅作参考" % s["count"],
        })

    df = compute_deploy_frequency(events, window_days)
    for svc, v in df.items():
        rows.append({
            "metric": "deploy_frequency", "service": svc,
            "value": "%s 次/周" % v, "count": "", "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days,
            "grade": grade_by_sample(int(round(v * window_days / 7.0))),
            "note": "成功进入生产的部署",
        })

    ci = compute_ci_duration(ci_runs)
    for wf, s in ci.items():
        rows.append({
            "metric": "ci_duration", "service": wf,
            "value": fmt_hours(s["p50"]), "count": s["count"],
            "p50": fmt_hours(s["p50"]), "p90": fmt_hours(s["p90"]),
            "max": fmt_hours(s["max"]), "window": "近 100 次运行",
            "grade": grade_by_sample(s["count"]),
            "note": "p50/p90/最慢，不取均值" if s["count"] >= 20 else "样本 %d 条，不足 20，仅作参考" % s["count"],
        })

    cfr = compute_cfr(failures)
    if cfr:
        rows.append({
            "metric": "change_fail_rate", "service": "all",
            "value": "%.1f%%" % (cfr["rate"] * 100) if cfr["rate"] is not None else "N/A",
            "count": cfr["total"], "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days, "grade": "B",
            "note": "分子 %d / 分母 %d，分母不含预发" % (cfr["failed"], cfr["total"]),
        })
    else:
        rows.append({
            "metric": "change_fail_rate", "service": "all", "value": "N/A",
            "count": "", "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days, "grade": "C",
            "note": "缺 failures.csv，按 C 档处理，不猜",
        })

    esc = compute_escape(defects)
    if esc:
        rows.append({
            "metric": "defect_escape", "service": "all",
            "value": "%.1f%%" % (esc["rate"] * 100) if esc["rate"] is not None else "N/A",
            "count": esc["total"], "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days, "grade": "B",
            "note": "上线后 %d / 去重总数 %d" % (esc["post"], esc["total"]),
        })
    else:
        rows.append({
            "metric": "defect_escape", "service": "all", "value": "N/A",
            "count": "", "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days, "grade": "C",
            "note": "缺 defects.csv，按 C 档处理，不猜",
        })

    return rows


def print_report(rows, out_path):
    print("\n%-20s %-14s %-12s %6s %8s %8s  %s" % ("指标", "服务/工作流", "值", "样本", "p50", "p90", "档位"))
    print("-" * 82)
    for r in rows:
        print("%-20s %-14s %-12s %6s %8s %8s  %s" % (
            r["metric"], r["service"][:14], r["value"], r["count"], r["p50"], r["p90"], r["grade"]
        ))
    print("-" * 82)
    c_count = sum(1 for r in rows if r["grade"] == "C")
    print("已写入 %s" % out_path)
    if c_count:
        print("其中 %d 项为 C 档（无系统记录），按清单要求不得当成 A 档使用。" % c_count)


# ---------------------------------------------------------------- 自检

def selftest():
    """合成数据跑一遍，验证口径实现正确。"""
    t0 = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)
    events = []
    # 12 次部署，lead time 从 2h 到 13h 递增，便于核对 p50/p90
    for i in range(12):
        commit = t0 + timedelta(days=i * 2)
        events.append({
            "service": "order-svc",
            "revision": "abc%010d" % i,
            "commit_at": commit,
            "deployed_at": commit + timedelta(hours=2 + i),
        })
    ci_runs = [
        {"workflow": "build", "duration_s": (600 + i * 30)}
        for i in range(10)
    ]
    failures = [{"promotion_id": "p%d" % i, "service": "order-svc",
                 "failed": "1" if i < 3 else "0"} for i in range(20)]
    defects = [
        {"defect_id": "D1", "service": "order-svc", "found_stage": "pre"},
        {"defect_id": "D2", "service": "order-svc", "found_stage": "post"},
        {"defect_id": "D2", "service": "order-svc", "found_stage": "post"},  # 重复，应去重
        {"defect_id": "D3", "service": "order-svc", "found_stage": "pre"},
    ]

    rows = build_rows(events, ci_runs, failures, defects, 84)
    write_csv("baseline_selftest.csv", rows)
    print_report(rows, "baseline_selftest.csv")

    lt = compute_lead_time(events)["order-svc"]
    expect_p50_h = statistics.median([2 + i for i in range(12)])
    ok = abs(lt["p50"] / 3600 - expect_p50_h) < 0.01
    print("\n[自检] lead time p50 = %.1f h，期望 %.1f h -> %s" % (
        lt["p50"] / 3600, expect_p50_h, "PASS" if ok else "FAIL"))

    esc = compute_escape(defects)
    ok2 = esc["total"] == 3 and esc["post"] == 1
    print("[自检] 缺陷去重 = %d 条（期望 3），其中上线后 %d 条（期望 1）-> %s" % (
        esc["total"], esc["post"], "PASS" if ok2 else "FAIL"))

    cfr = compute_cfr(failures)
    ok3 = abs(cfr["rate"] - 0.15) < 0.0001
    print("[自检] 变更失败率 = %.2f%%（期望 15.00%%）-> %s" % (
        cfr["rate"] * 100, "PASS" if ok3 else "FAIL"))

    return 0 if (ok and ok2 and ok3) else 1


# ---------------------------------------------------------------- 入口

def main():
    ap = argparse.ArgumentParser(description="两周基线冲刺采集工具")
    ap.add_argument("mode", choices=["selftest", "run"])
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-o", "--output", default="baseline.csv")
    args = ap.parse_args()

    if args.mode == "selftest":
        sys.exit(selftest())

    if not os.path.isfile(args.config):
        raise SystemExit("找不到 %s，先复制 config.example.yaml" % args.config)

    cfg = load_config(args.config)
    source = cfg.get("source", "github")
    window_days = int(cfg.get("window_days", "84"))

    print("数据源: %s | 窗口: %d 天" % (source, window_days))
    try:
        if source == "github":
            events, ci_runs = collect_github(cfg)
        elif source == "gitlab":
            events, ci_runs = collect_gitlab(cfg)
        elif source == "argo":
            events, ci_runs = collect_argo(cfg)
        else:
            raise SystemExit("未知数据源: %s" % source)
    except RuntimeError as e:
        msg = str(e)
        hint = ""
        if "401" in msg or "403" in msg:
            hint = ("\n提示：token 权限不足。GitHub 需要 repo + actions:read，"
                    "GitLab 需要 read_api，Argo 需要只读账号。")
        elif "404" in msg:
            hint = ("\n提示：地址或名称不对。GitHub 用 owner/repo 全名；"
                    "Argo 的 server 只填 https://host，脚本自己拼 /api/v1。")
        elif "timed out" in msg.lower():
            hint = "\n提示：网络超时，检查是否需要代理或内网 VPN。"
        raise SystemExit("采集失败：%s%s" % (msg, hint))

    print("采到部署记录 %d 条，CI 运行 %d 条" % (len(events), len(ci_runs)))
    if not events:
        print("没有采到记录。若是 Argo 源，请确认 argo.repo_path 指向本地 git 仓库。")

    base_dir = os.path.dirname(os.path.abspath(args.config))

    def _resolve(p):
        return p if os.path.isabs(p) else os.path.join(base_dir, p)

    failures_path = _resolve(cfg.get("files.failures", "failures.csv"))
    defects_path = _resolve(cfg.get("files.defects", "defects.csv"))
    failures = load_csv(failures_path)
    defects = load_csv(defects_path)
    if not failures:
        if os.path.isfile(failures_path):
            print("failures.csv 存在但没有数据行，变更失败率将标为 C 档")
        else:
            print("未找到 failures.csv，变更失败率将标为 C 档")
    if not defects:
        if os.path.isfile(defects_path):
            print("defects.csv 存在但没有数据行（0 个缺陷），缺陷逃逸率将标为 C 档")
        else:
            print("未找到 defects.csv，缺陷逃逸率将标为 C 档")

    rows = build_rows(events, ci_runs, failures, defects, window_days)
    write_csv(args.output, rows)
    print_report(rows, args.output)


if __name__ == "__main__":
    main()
