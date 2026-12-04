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
import time
import os
import statistics
import subprocess
import sys
import urllib.error
import urllib.parse
import http.client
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

def http_json(url, token=None, timeout=30, retries=3):
    """带重试的 GET。大响应偶发被代理截断（IncompleteRead），重试通常能过。
    4xx 不重试——鉴权或配额问题重试也没用，只会拖慢报错。"""
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "baseline-kit/1.0")

    last_err = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:200]
            if 400 <= e.code < 500:
                raise RuntimeError("HTTP %s for %s | %s" % (e.code, url, body))
            last_err = "HTTP %s for %s | %s" % (e.code, url, body)
        except (http.client.IncompleteRead, urllib.error.URLError,
                TimeoutError, ConnectionError, OSError) as e:
            last_err = "%s: %s" % (type(e).__name__, e)
        if attempt < retries - 1:
            time.sleep(1 + attempt)
    raise RuntimeError("请求失败（已重试 %d 次）：%s | %s" % (retries, last_err, url))


# ---------------------------------------------------------------- 导出：Issue 与部署状态

def label_to_stage(labels, pre_label="found-in:pre", post_label="found-in:post"):
    """标签决定缺陷在哪一阶段被发现。
    两个标签都有时按 post 算——"上线后才发现"是更严重的事实，
    不该被 pre 标签冲淡。"""
    low = {str(x).lower() for x in labels}
    if post_label.lower() in low:
        return "post"
    if pre_label.lower() in low:
        return "pre"
    return None


def issue_to_defect_row(issue, service, pre_label, post_label):
    if not isinstance(issue, dict):
        return None
    labels = [l.get("name") for l in issue.get("labels", []) if isinstance(l, dict)]
    stage = label_to_stage(labels, pre_label, post_label)
    created = issue.get("created_at")
    if not stage or not created or issue.get("number") is None:
        return None
    return {
        "defect_id": "#%s" % issue.get("number"),
        "service": service,
        "found_stage": stage,
        "first_seen": created,
    }


def collect_issues(cfg):
    """按标签从 Issue 里抽缺陷。返回 (rows, service)。"""
    repo = require(cfg, "github.repo", "填 owner/repo 全名")
    token = cfg.get("github.token", "")
    base = cfg.get("github.api_base", "https://api.github.com")
    pre_label = cfg.get("issues.pre_label", "found-in:pre")
    post_label = cfg.get("issues.post_label", "found-in:post")
    include_prs = str(cfg.get("issues.include_prs", "false")).lower() == "true"
    limit = int(cfg.get("issues.limit", "300"))
    service = cfg.get("issues.service") or repo.split("/")[-1]

    rows, seen, page = [], set(), 1
    while len(rows) < limit and page <= 10:
        q = urllib.parse.urlencode({"state": "all", "per_page": 100, "page": page})
        batch = http_json("%s/repos/%s/issues?%s" % (base, repo, q), token)
        if not batch:
            break
        for it in batch:
            if "pull_request" in it and not include_prs:
                continue          # PR 不是缺陷，默认排除
            row = issue_to_defect_row(it, service, pre_label, post_label)
            if row and row["defect_id"] not in seen:
                seen.add(row["defect_id"])
                rows.append(row)
        if len(batch) < 100:
            break
        page += 1
    return rows[:limit], service


def deployment_to_failure_row(event):
    """部署状态转成 failures.csv 的一行。
    state 未知的返回 None——不能用"没有状态"冒充"部署成功"，
    否则失败率会被系统性地压低。"""
    state = str(event.get("state") or "unknown").lower()
    if state == "unknown":
        return None
    return {
        "promotion_id": "gh-%s" % (event.get("deployment_id") or event.get("revision")),
        "service": event.get("service") or "unknown",
        "failed": "1" if state in ("failure", "error") else "0",
    }


def write_rows_csv(path, rows, fields):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})
    return len(rows)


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
    use_status = str(cfg.get("github.use_deployment_status", "true")).lower() != "false"
    for d in deployments:
        sha = d.get("sha")
        deployed_at = parse_time(d.get("created_at"))
        # 生效时间的来源：status=取到了部署状态（真·生效），
        # created_at=没取到，退回平台开始构建的时刻。后者会让 lead time 偏短，
        # 出表时必须降档并注明是下限，不能当真实交付时间。
        deployed_at_source = "created_at"
        state = "unknown"
        # created_at 是"平台开始构建"的时刻，不是上线完成的时刻。
        # 真正的生效时间要读 deployment status 里 state=success 的那条，
        # 代价是每个部署多一次请求（可用 github.use_deployment_status=false 关掉）。
        if use_status and d.get("id"):
            try:
                statuses = http_json(
                    "%s/repos/%s/deployments/%s/statuses?per_page=100" % (base, repo, d["id"]),
                    token)
                if statuses:
                    state = statuses[0].get("state") or "unknown"   # 最新在前
                    ok = [x for x in statuses if x.get("state") == "success"]
                    if ok:
                        # 取最后一条 success：一个部署可能被重试多次
                        done_at = parse_time(ok[-1].get("created_at"))
                        if done_at:
                            deployed_at = done_at
                            deployed_at_source = "status"
            except RuntimeError:
                pass          # 拿不到状态就退回 created_at，不让整批失败（会在出表时降档）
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
            "deployed_at_source": deployed_at_source,
            "state": state,
            "deployment_id": d.get("id"),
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
    """合并到生效时长（秒），按服务分组。
    部署失败（state=failure/error）的没有"生效"这一刻，按口径不进分母，单独计数留痕。
    另统计每个服务有多少条拿不到真正的生效时间（退回开始构建时刻），
    出表时据此降档——否则排队延迟会被当成交付时间，还标 A 档。"""
    by_service = {}
    proxy_by_service = {}
    excluded_by_service = {}
    for e in events:
        svc = e["service"]
        if str(e.get("state") or "").lower() in ("failure", "error"):
            excluded_by_service[svc] = excluded_by_service.get(svc, 0) + 1
            continue  # 失败的部署从未生效，不能拿开始构建时间来充数
        delta = (e["deployed_at"] - e["commit_at"]).total_seconds()
        if delta < 0:
            continue  # 时间倒挂，多半是 rebase 或时区问题，剔除不猜
        by_service.setdefault(svc, []).append(delta)
        if e.get("deployed_at_source", "status") != "status":
            proxy_by_service[svc] = proxy_by_service.get(svc, 0) + 1
    out = {}
    for svc, values in by_service.items():
        s = summarize_seconds(values)
        s["proxy"] = proxy_by_service.get(svc, 0)
        s["excluded"] = excluded_by_service.get(svc, 0)
        out[svc] = s
    return out


def compute_deploy_frequency(events, window_days):
    """每服务每周成功进入生产的次数。
    部署失败的不算一次发布；状态未知的无法证伪，仍计入但单独留痕。"""
    if not events:
        return {}
    by_service = {}
    excluded = {}
    unknown = {}
    for e in events:
        svc = e["service"]
        state = str(e.get("state") or "").lower()
        if state in ("failure", "error"):
            excluded[svc] = excluded.get(svc, 0) + 1
            continue  # 失败的部署没有"进入生产"
        by_service.setdefault(svc, []).append(e["deployed_at"])
        if state == "unknown":
            unknown[svc] = unknown.get(svc, 0) + 1
    out = {}
    for svc, times in by_service.items():
        weeks = max(window_days / 7.0, 1.0)
        out[svc] = {
            "per_week": round(len(times) / weeks, 2),
            "count": len(times),
            "excluded": excluded.get(svc, 0),
            "unknown": unknown.get(svc, 0),
        }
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


PROXY_LIMIT = 0.3     # 拿不到部署状态的比例超过三成，lead time 只能当下限（与导出自检同一口径）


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
        proxy = s.get("proxy", 0)
        ratio = proxy / float(s["count"]) if s["count"] else 0.0
        if ratio > PROXY_LIMIT:
            # 拿不到生效时间（部署失败、或压根没状态）时 deployed_at 退回"开始构建"，
            # 测到的是入队延迟而不是交付时间，只能当下限用。
            lt_grade = "C"
            lt_note = ("%d/%d 条未取到生效时间（部署失败或无状态），"
                       "实为「合入主干→开始构建」延迟，仅作下限" % (proxy, s["count"]))
        else:
            lt_grade = grade_by_sample(s["count"])
            lt_note = ("合入主干到生产生效" if s["count"] >= 20
                       else "样本 %d 条，不足 20，仅作参考" % s["count"])
            if proxy:
                # 少量缺失不影响主结论，但必须留痕，不能悄悄混进去
                lt_note += "；其中 %d 条未取到生效时间（部署失败或无状态），按开始构建时间计" % proxy
        if s.get("excluded"):
            # 剔除本身会影响样本量，写出来才查得清为什么 count 和部署数对不上
            lt_note += "；已剔除 %d 条失败部署" % s["excluded"]
        rows.append({
            "metric": "lead_time", "service": svc,
            "value": fmt_hours(s["p50"]), "count": s["count"],
            "p50": fmt_hours(s["p50"]), "p90": fmt_hours(s["p90"]),
            "max": fmt_hours(s["max"]), "window": "%d 天" % window_days,
            "grade": lt_grade,
            "note": lt_note,
        })

    df = compute_deploy_frequency(events, window_days)
    for svc, v in df.items():
        df_note = "成功进入生产的部署"
        if v["excluded"]:
            df_note += "；已剔除 %d 条失败部署" % v["excluded"]
        if v["unknown"]:
            df_note += "；其中 %d 条状态未知，按成功计" % v["unknown"]
        rows.append({
            "metric": "deploy_frequency", "service": svc,
            "value": "%s 次/周" % v["per_week"], "count": "", "p50": "", "p90": "", "max": "",
            "window": "%d 天" % window_days,
            "grade": grade_by_sample(v["count"]),
            "note": df_note,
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

    # ---- 导出映射：标签 → 阶段、状态 → 失败 ----
    ok4 = (label_to_stage(["found-in:pre"]) == "pre"
           and label_to_stage(["found-in:post"]) == "post"
           and label_to_stage(["found-in:pre", "found-in:post"]) == "post"
           and label_to_stage(["bug"]) is None)
    print("[自检] 标签映射：pre / post / 两者都有按 post / 无关标签忽略 -> %s"
          % ("PASS" if ok4 else "FAIL"))

    fake_issue = {"number": 42, "created_at": "2026-10-01T10:00:00Z",
                  "labels": [{"name": "found-in:post"}]}
    row = issue_to_defect_row(fake_issue, "svc", "found-in:pre", "found-in:post")
    ok5 = (row["defect_id"] == "#42" and row["found_stage"] == "post"
           and row["service"] == "svc" and row["first_seen"].startswith("2026-10-01"))
    print("[自检] Issue → defects 行（id 带 #、阶段、服务、时间）-> %s"
          % ("PASS" if ok5 else "FAIL"))

    ok6 = (deployment_to_failure_row({"service": "svc", "state": "failure",
                                      "deployment_id": 7})["failed"] == "1"
           and deployment_to_failure_row({"service": "svc", "state": "success",
                                          "deployment_id": 8})["failed"] == "0"
           and deployment_to_failure_row({"service": "svc", "state": "unknown"}) is None)
    print("[自检] 部署状态映射：failure=1 / success=0 / unknown 不计入 -> %s"
          % ("PASS" if ok6 else "FAIL"))

    ok7 = selftest_export()

    # 拿不到部署状态时（deployed_at 退回开始构建时刻），lead time 必须降档注明下限；
    # 少量缺失只留痕、不改档，否则真实数据几乎永远进不了 A 档。
    def _lt_row(evts):
        return [r for r in build_rows(evts, ci_runs, failures, defects, 84)
                if r["metric"] == "lead_time"][0]

    all_proxy = _lt_row([dict(e, deployed_at_source="created_at") for e in events])
    part_proxy = _lt_row([dict(e, deployed_at_source="created_at") if i == 0 else e
                          for i, e in enumerate(events)])
    ok8 = (all_proxy["grade"] == "C" and "下限" in all_proxy["note"]
           and "未取到生效时间" in all_proxy["note"]
           and part_proxy["grade"] == "B"          # 1/12 未超三成，档位不变
           and "1 条未取到生效时间" in part_proxy["note"])
    print("[自检] 缺状态：全缺降 C 并注明下限（%s）；少量缺失保留档位但留痕（%s / %s）-> %s"
          % (all_proxy["grade"], part_proxy["grade"], part_proxy["note"],
             "PASS" if ok8 else "FAIL"))

    # 部署失败从未生效，不能进 lead_time 分母
    mixed = [dict(e, state="failure") if i < 2 else dict(e, state="success")
             for i, e in enumerate(events)]
    mrow = _lt_row(mixed)
    ok9 = (mrow["count"] == 10 and "已剔除 2 条失败部署" in mrow["note"])
    print("[自检] 失败部署剔除：12 条含 2 条 failure -> 样本 %d（期望 10），note=%s -> %s"
          % (mrow["count"], mrow["note"], "PASS" if ok9 else "FAIL"))

    # 发布频率同样只算成功进入生产的部署
    freq = compute_deploy_frequency(mixed, 84)["order-svc"]
    frow = [r for r in build_rows(mixed, ci_runs, failures, defects, 84)
            if r["metric"] == "deploy_frequency"][0]
    ok10 = (freq["count"] == 10 and freq["excluded"] == 2
            and abs(freq["per_week"] - round(10 / 12.0, 2)) < 1e-9
            and "已剔除 2 条失败部署" in frow["note"])
    print("[自检] 发布频率剔除失败部署：%s 次/周（期望 %s，分母 10 条）-> %s"
          % (freq["per_week"], round(10 / 12.0, 2), "PASS" if ok10 else "FAIL"))

    return 0 if (ok and ok2 and ok3 and ok4 and ok5 and ok6 and ok7
                 and ok8 and ok9 and ok10) else 1


# ---------------------------------------------------------------- 入口

def selftest_export():
    """用桩数据把 export 整条管线跑一遍：不联网，验证文件落盘与过滤规则。"""
    global collect_github, collect_issues
    real_g, real_i = collect_github, collect_issues
    t0 = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
    events = []
    for i, state in enumerate(["success", "success", "failure", "unknown"]):
        commit = t0 + timedelta(days=i)
        events.append({"service": "order-svc", "revision": "%012d" % i,
                       "deployed_at": commit + timedelta(hours=2),
                       "commit_at": commit, "state": state, "deployment_id": 100 + i})
    raw_issues = [
        {"number": 1, "created_at": "2026-10-02T09:00:00Z", "labels": [{"name": "found-in:pre"}]},
        {"number": 2, "created_at": "2026-10-03T09:00:00Z",
         "labels": [{"name": "found-in:post"}, {"name": "found-in:pre"}]},
        {"number": 3, "created_at": "2026-10-04T09:00:00Z", "labels": [{"name": "question"}]},
    ]
    collect_github = lambda cfg: (events, [{"workflow": "CI", "duration_s": 60}])
    collect_issues = lambda cfg: (
        [r for r in (issue_to_defect_row(o, "order-svc", "found-in:pre", "found-in:post")
                     for o in raw_issues) if r], "order-svc")
    try:
        import tempfile
        out = tempfile.mkdtemp()
        export_cmd({"window_days": "84", "github.repo": "x/y"}, out)
        with open(os.path.join(out, "failures.csv"), encoding="utf-8-sig") as f:
            flines = f.read().strip().split("\n")
        with open(os.path.join(out, "defects.csv"), encoding="utf-8-sig") as f:
            dlines = f.read().strip().split("\n")
        ok = (len(flines) == 4                     # 表头 + 3 行（unknown 被剔除）
              and flines[0] == "promotion_id,service,failed"
              and any(l.endswith(",1") for l in flines)
              and len(dlines) == 3                 # 表头 + 2 行（无关标签被忽略）
              and dlines[0] == "defect_id,service,found_stage,first_seen"
              and os.path.isfile(os.path.join(out, "baseline.csv")))
        print("[自检] export 管线：失败行 %d（期望 3）、缺陷行 %d（期望 2）、基线文件已生成 -> %s"
              % (len(flines) - 1, len(dlines) - 1, "PASS" if ok else "FAIL"))
        return ok
    finally:
        collect_github, collect_issues = real_g, real_i


def export_cmd(cfg, out_dir):
    """把 Issue 和部署状态导出成 baseline_kit 认识的 failures.csv / defects.csv。
    跑完 `run` 就能直接读这两个文件，不用手填。"""
    os.makedirs(out_dir, exist_ok=True)

    events, ci_runs = collect_github(cfg)
    frows = [r for r in (deployment_to_failure_row(e) for e in events) if r]
    fpath = os.path.join(out_dir, "failures.csv")
    write_rows_csv(fpath, frows, ["promotion_id", "service", "failed"])

    irows, service = collect_issues(cfg)
    dpath = os.path.join(out_dir, "defects.csv")
    write_rows_csv(dpath, irows, ["defect_id", "service", "found_stage", "first_seen"])

    # ---- 导出自检：数据不可用时早说，别等出表才发现 ----
    total = len(events)
    uniq = len({e["revision"] for e in events})
    unknown = sum(1 for e in events if str(e.get("state") or "unknown").lower() == "unknown")
    failed = sum(1 for r in frows if r["failed"] == "1")
    pre = sum(1 for r in irows if r["found_stage"] == "pre")
    post = sum(1 for r in irows if r["found_stage"] == "post")

    print("\n== 导出自检 ==")
    print("部署 %d 条，去重后 %d 个提交（重复率 %.0f%%）"
          % (total, uniq, (1 - uniq / total) * 100 if total else 0))
    print("状态未知 %d 条，不计入失败率" % unknown)
    if failed + (total - unknown):
        print("失败 %d 条，失败率 %.1f%%（分母是不含未知状态的部署数）"
              % (failed, failed * 100.0 / (failed + total - unknown - failed) if (total - unknown) else 0))
    print("缺陷 %d 条（上线前 %d / 上线后 %d），服务名 %s" % (len(irows), pre, post, service))

    warn = []
    if total and (1 - uniq / total) > 0.2:
        warn.append("同一提交对应多条部署记录，重复率过高——发布频率会被高估")
    if total and unknown / total > 0.3:
        warn.append("超过三成部署拿不到状态——失败率分母偏小，结果只能当下限")
    if total - unknown and failed / (total - unknown) > 0.5:
        warn.append("失败率超过 50%——先确认这个环境是不是真的生产，或部署确实在大量失败")
    if not irows:
        warn.append("没有抽到带标签的缺陷——确认 Issue 上打了 found-in:pre / found-in:post")
    for w in warn:
        print("[警告] " + w)

    rows = build_rows(events, ci_runs, frows, irows, int(cfg.get("window_days", "84")))
    bpath = os.path.join(out_dir, "baseline.csv")
    write_csv(bpath, rows)

    print("\n已写入：%s、%s、%s" % (fpath, dpath, bpath))
    print()
    print_report(rows, bpath)
    return 0


def main():
    ap = argparse.ArgumentParser(description="两周基线冲刺采集工具")
    ap.add_argument("mode", choices=["selftest", "run", "export"])
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-o", "--output", default="baseline.csv")
    args = ap.parse_args()

    if args.mode == "selftest":
        sys.exit(selftest())

    if args.mode == "export":
        if not os.path.isfile(args.config):
            raise SystemExit("找不到 %s，先复制 config.example.yaml" % args.config)
        cfg = load_config(args.config)
        sys.exit(export_cmd(cfg, args.output if args.output != "baseline.csv" else "exported"))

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
