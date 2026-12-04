#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Day 3-5 数据源体检
逐个探测配置里的数据源，能不能连上、有没有记录、字段齐不齐，
自动给出 A / B / C 档与理由，产出 probe_report.md。

用法：
    python probe.py -c config.yaml            # 体检
    python probe.py selftest                  # 自检判档逻辑，不联网
"""

import argparse
import csv
import os
import sys

import baseline_kit as bk

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# ---------------------------------------------------------------- 判档规则
# 纯函数，便于自检。count 是可用样本数，extra 是附加条件说明。
# proxy_ratio 是"拿不到部署状态"的比例，阈值与 baseline_kit 的 PROXY_LIMIT 保持一致，
# 否则会出现体检说 A、取数说 C 的矛盾。

PROBE_SAMPLE = 10     # 体检时抽查多少条部署状态（每条多一次请求，别把匿名配额吃光）


def grade(count, *, need_commit=False, has_commit=True, need_columns=False,
          columns_ok=True, proxy_ratio=0.0):
    """
    规则：
      C 档 = 没有记录、拿不到生效时间、或关键字段缺失（无法算）
      B 档 = 有记录但样本少（<20）或需清洗
      A 档 = 记录充足且字段齐
    """
    if count == 0:
        return "C", "无记录"
    if proxy_ratio > bk.PROXY_LIMIT:
        return "C", ("%.0f%% 的部署拿不到状态，测到的是入队延迟，只能当下限"
                     % (proxy_ratio * 100))
    if need_commit and not has_commit:
        return "C", "有部署记录但取不到 commit 时间"
    if need_columns and not columns_ok:
        return "B", "字段不全，需补齐后再算"
    if count < 20:
        return "B", "样本 %d 条，少于 20，结论不稳" % count
    return "A", "样本 %d 条" % count


def check_files(cfg, base_dir):
    """检查两个人工 CSV 是否存在、列是否齐、取值域是否干净。"""
    out = {}

    fpath = os.path.join(base_dir, cfg.get("files.failures", "failures.csv"))
    if os.path.isfile(fpath):
        rows = bk.load_csv(fpath)
        cols = set(rows[0].keys()) if rows else set()
        need = {"promotion_id", "service", "failed"}
        vals = {str(r.get("failed", "")).strip().lower() for r in rows}
        ok = need.issubset(cols) and vals.issubset({"0", "1", "true", "false", ""})
        out["change_fail_rate"] = (len(rows), ok, "列 %s，取值 %s" % (
            "齐" if need.issubset(cols) else "缺 " + ",".join(sorted(need - cols)),
            "干净" if ok else "含 0/1 之外的值"))
    else:
        out["change_fail_rate"] = (0, False, "文件不存在：%s" % fpath)

    dpath = os.path.join(base_dir, cfg.get("files.defects", "defects.csv"))
    if os.path.isfile(dpath):
        rows = bk.load_csv(dpath)
        cols = set(rows[0].keys()) if rows else set()
        need = {"defect_id", "service", "found_stage", "first_seen"}
        stages = {str(r.get("found_stage", "")).strip().lower() for r in rows}
        ok = need.issubset(cols) and stages.issubset({"pre", "post"})
        out["defect_escape"] = (len(rows), ok, "列 %s，阶段取值 %s" % (
            "齐" if need.issubset(cols) else "缺 " + ",".join(sorted(need - cols)),
            "合法" if stages.issubset({"pre", "post"}) else "含 pre/post 之外的值"))
    else:
        out["defect_escape"] = (0, False, "文件不存在：%s" % dpath)

    return out


# ---------------------------------------------------------------- 联网探测

def probe_github(cfg):
    repo = cfg.get("github.repo")
    token = cfg.get("github.token", "")
    base = cfg.get("github.api_base", "https://api.github.com")
    res = {}

    if not repo or repo.startswith("your-"):
        return {"_error": "github.repo 未填写"}

    try:
        info = bk.http_json("%s/repos/%s" % (base, repo), token)
        res["仓库可读"] = (True, "%s，默认分支 %s" % (info.get("full_name"), info.get("default_branch")))
    except RuntimeError as e:
        return {"_error": str(e)[:160]}

    env = cfg.get("github.environment", "production")
    try:
        deps = bk.http_json(
            "%s/repos/%s/deployments?environment=%s&per_page=100" % (base, repo, env), token)
        res["部署记录"] = (True, "%d 条（environment=%s）" % (len(deps), env))
    except RuntimeError as e:
        deps = []
        res["部署记录"] = (False, str(e)[:120])

    # commit 时间可解析性：抽第一条验证
    has_commit = False
    if deps and deps[0].get("sha"):
        try:
            c = bk.http_json("%s/repos/%s/commits/%s" % (base, repo, deps[0]["sha"]), token)
            has_commit = bool((c.get("commit", {}).get("committer") or {}).get("date"))
            res["commit 时间"] = (has_commit, "可解析" if has_commit else "取不到")
        except RuntimeError:
            res["commit 时间"] = (False, "接口报错")

    # 部署状态：抽查若干条，看拿不拿得到"生效"时间。
    # 不抽查就只能按样本量给 A，会出现体检说 A、取数却降 C 的矛盾。
    use_status = str(cfg.get("github.use_deployment_status", "true")).lower() != "false"
    fail_est, proxy_ratio = 0, 0.0
    if deps and not use_status:
        proxy_ratio = 1.0
        res["部署状态"] = (False, "配置里关掉了状态读取，lead time 只能当下限")
    elif deps:
        sample = deps[:int(cfg.get("github.probe_sample", PROBE_SAMPLE))]
        st_ok = st_fail = st_unknown = 0
        for d in sample:
            try:
                ss = bk.http_json(
                    "%s/repos/%s/deployments/%s/statuses?per_page=100" % (base, repo, d.get("id")),
                    token)
            except RuntimeError:
                ss = []
            state = ((ss[0].get("state") if ss else "") or "unknown").lower()
            if state in ("success",):
                st_ok += 1
            elif state in ("failure", "error"):
                st_fail += 1
            else:
                st_unknown += 1
        proxy_ratio = st_unknown / float(len(sample))
        # 失败部署不进 lead_time / 发布频率，按抽查比例折算到全量
        fail_est = int(round(st_fail * len(deps) / float(len(sample))))
        res["部署状态"] = (proxy_ratio <= bk.PROXY_LIMIT,
                       "抽查 %d 条：成功 %d / 失败 %d / 无状态 %d（失败按比例折算约 %d 条）"
                       % (len(sample), st_ok, st_fail, st_unknown, fail_est))

    effective = max(len(deps) - fail_est, 0)

    try:
        runs = bk.http_json("%s/repos/%s/actions/runs?per_page=100" % (base, repo), token)
        n = len(runs.get("workflow_runs", []))
        res["CI 运行"] = (True, "%d 条" % n)
    except RuntimeError:
        n = 0
        res["CI 运行"] = (False, "无权限或未启用 Actions")

    return {
        "_error": None,
        "_checks": res,
        "lead_time": grade(effective, need_commit=True, has_commit=has_commit,
                           proxy_ratio=proxy_ratio),
        "deploy_frequency": grade(effective),
        "ci_duration": grade(n),
    }


def probe_gitlab(cfg):
    pid = cfg.get("gitlab.project_id")
    token = cfg.get("gitlab.token", "")
    base = cfg.get("gitlab.api_base", "https://gitlab.com/api/v4")
    if not pid:
        return {"_error": "gitlab.project_id 未填写"}

    res = {}
    try:
        info = bk.http_json("%s/projects/%s" % (base, pid), token)
        res["项目可读"] = (True, info.get("path_with_namespace", pid))
    except RuntimeError as e:
        return {"_error": str(e)[:160]}

    env = cfg.get("gitlab.environment", "production")
    try:
        deps = bk.http_json(
            "%s/projects/%s/deployments?environment=%s&per_page=100" % (base, pid, env), token)
        res["部署记录"] = (True, "%d 条" % len(deps))
    except RuntimeError:
        deps = []
        res["部署记录"] = (False, "接口报错或无权限")

    has_commit = False
    if deps and deps[0].get("sha"):
        try:
            c = bk.http_json("%s/projects/%s/repository/commits/%s" % (base, pid, deps[0]["sha"]), token)
            has_commit = bool(c.get("committed_date"))
            res["commit 时间"] = (has_commit, "可解析" if has_commit else "取不到")
        except RuntimeError:
            res["commit 时间"] = (False, "接口报错")

    try:
        pipes = bk.http_json("%s/projects/%s/pipelines?per_page=100" % (base, pid), token)
        n = len(pipes)
        res["CI 流水线"] = (True, "%d 条" % n)
    except RuntimeError:
        n = 0
        res["CI 流水线"] = (False, "无权限")

    return {
        "_error": None,
        "_checks": res,
        "lead_time": grade(len(deps), need_commit=True, has_commit=has_commit),
        "deploy_frequency": grade(len(deps)),
        "ci_duration": grade(n),
    }


def probe_argo(cfg):
    server = cfg.get("argo.server", "").rstrip("/")
    token = cfg.get("argo.token", "")
    app = cfg.get("argo.app", "")
    repo_path = cfg.get("argo.repo_path", "")
    base = cfg.get("argo.api_base", "https://api.argocd.example.com")

    # Argo 的 REST 前缀与 web 地址不同，config 里没写就默认拼 /api/v1
    if not server:
        return {"_error": "argo.server 未填写"}
    if not app:
        return {"_error": "argo.app 未填写"}

    res = {}
    try:
        data = bk.http_json("%s/api/v1/applications/%s" % (server, app), token)
    except RuntimeError as e:
        return {"_error": str(e)[:160]}

    hist = (data.get("status") or {}).get("history") or []
    res["同步历史"] = (True, "%d 条" % len(hist))

    has_commit = False
    if repo_path and os.path.isdir(repo_path) and hist:
        rev = hist[-1].get("revision")
        has_commit = bk.git_commit_time(repo_path, rev) is not None
        res["commit 时间"] = (has_commit, (
            "本地 git 可回查" if has_commit else "rev %s 在本地仓库找不到" % str(rev)[:8]))
    elif not repo_path:
        res["commit 时间"] = (False, "未填 argo.repo_path，算不出 lead time")

    return {
        "_error": None,
        "_checks": res,
        "lead_time": grade(len(hist), need_commit=True, has_commit=has_commit),
        "deploy_frequency": grade(len(hist)),
        "ci_duration": ("C", "Argo 不含 CI 数据，需另配 github / gitlab"),
    }


# ---------------------------------------------------------------- 输出

def render(source, result, files_check):
    lines = []
    lines.append("# 数据源体检报告\n")
    lines.append("数据源：`%s`　生成时间：%s\n" % (source, bk.datetime.now().strftime("%Y-%m-%d %H:%M")))

    if result.get("_error"):
        lines.append("## 连接失败\n")
        lines.append("```\n%s\n```\n" % result["_error"])
        lines.append("先解决连接问题，再谈档位。常见原因：token 权限不足、地址缺 `/api/v1`、仓库名拼错。\n")
        return "\n".join(lines)

    lines.append("## 一、连接与字段\n")
    lines.append("| 检查项 | 结果 | 说明 |")
    lines.append("|---|---|---|")
    for k, (ok, detail) in result.get("_checks", {}).items():
        lines.append("| %s | %s | %s |" % (k, "通过" if ok else "不通过", detail))

    lines.append("\n## 二、五个数判档\n")
    lines.append("| 指标 | 档位 | 理由 |")
    lines.append("|---|---|---|")
    order = ["lead_time", "deploy_frequency", "change_fail_rate", "defect_escape", "ci_duration"]
    labels = {
        "lead_time": "lead time", "deploy_frequency": "发布频率",
        "change_fail_rate": "变更失败率", "defect_escape": "缺陷逃逸率",
        "ci_duration": "CI 时长",
    }
    for key in order:
        if key in files_check:
            n, ok, detail = files_check[key]
            g, why = grade(n, need_columns=True, columns_ok=ok)
            lines.append("| %s | %s | 人工 CSV：%s |" % (labels[key], g, detail))
        elif key in result:
            g, why = result[key]
            lines.append("| %s | %s | %s |" % (labels[key], g, why))

    lines.append("\n## 三、下一步\n")
    lines.append("- A 档：直接跑 `python baseline_kit.py run -c config.yaml`")
    lines.append("- B 档：先补样本或清洗字段，再跑；结果要注明“样本不足，仅作参考”")
    lines.append("- C 档：两周内埋点，或用替代口径并在表里写明是下限")
    return "\n".join(lines)


def selftest():
    cases = [
        ((0,), {}, "C"),
        ((5,), {}, "B"),
        ((50,), {}, "A"),
        ((50,), {"need_commit": True, "has_commit": False}, "C"),
        ((50,), {"need_columns": True, "columns_ok": False}, "B"),
        # 拿不到状态的占比超阈值，样本再多也只能是 C
        ((50,), {"proxy_ratio": 0.4}, "C"),
        # 少量缺失不影响档位，与 baseline_kit 口径一致
        ((50,), {"proxy_ratio": 0.1}, "A"),
    ]
    ok = True
    for args, kwargs, expect in cases:
        got = grade(*args, **kwargs)[0]
        flag = "PASS" if got == expect else "FAIL"
        if got != expect:
            ok = False
        print("[自检] grade%s%s = %s，期望 %s -> %s" % (args, kwargs, got, expect, flag))
    print("\n判档逻辑自检：%s" % ("全部通过" if ok else "有失败"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description="Day 3-5 数据源体检")
    ap.add_argument("mode", nargs="?", default="run", choices=["run", "selftest"])
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-o", "--output", default="probe_report.md")
    args = ap.parse_args()

    if args.mode == "selftest":
        sys.exit(selftest())

    if not os.path.isfile(args.config):
        raise SystemExit("找不到 %s，先复制 config.example.yaml" % args.config)

    cfg = bk.load_config(args.config)
    source = cfg.get("source", "github")
    base_dir = os.path.dirname(os.path.abspath(args.config))
    files_check = check_files(cfg, base_dir)

    print("体检数据源：%s" % source)
    if source == "github":
        result = probe_github(cfg)
    elif source == "gitlab":
        result = probe_gitlab(cfg)
    elif source == "argo":
        result = probe_argo(cfg)
    else:
        raise SystemExit("未知数据源：%s" % source)

    md = render(source, result, files_check)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(md)
    print(md)
    print("\n已写入 %s" % args.output)


if __name__ == "__main__":
    main()
