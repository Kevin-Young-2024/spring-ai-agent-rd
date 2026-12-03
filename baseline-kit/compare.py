#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Day 9-10 交叉验证
把两份 baseline.csv（例如 GitHub 一份、Argo CD 一份）逐行对比，
差异超过阈值就标出来，退出码非零，可直接当闸门用。

用法：
    python compare.py baseline_github.csv baseline_argo.csv
    python compare.py a.csv b.csv -t 20 -o compare_report.md
    python compare.py selftest
"""

import argparse
import csv
import os
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# value 与 p50 在本工具的输出里是同一个数，只比 value 与 p90，避免重复行
FIELDS = ("value", "p90")
NUM = re.compile(r"^-?\d+(\.\d+)?")


def to_number(text):
    """'7.5 h' -> 7.5 ；'15.0%' -> 15.0 ；'1.0 次/周' -> 1.0 ；'N/A' -> None"""
    if text is None:
        return None
    t = str(text).strip()
    if not t or t.upper() == "N/A":
        return None
    m = NUM.match(t)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def index(rows):
    """(metric, service, field) -> (raw, num)"""
    out = {}
    for r in rows:
        key_base = (r.get("metric", ""), r.get("service", ""))
        for f in FIELDS:
            raw = r.get(f, "")
            num = to_number(raw)
            if num is not None:
                out[key_base + (f,)] = (raw, num)
    return out


def compare(a_rows, b_rows, threshold):
    a, b = index(a_rows), index(b_rows)
    keys = sorted(set(a) & set(b))
    results = []
    for k in keys:
        raw_a, na = a[k]
        raw_b, nb = b[k]
        base = max(abs(na), abs(nb))
        diff = 0.0 if base == 0 else abs(na - nb) / base * 100
        results.append({
            "metric": k[0], "service": k[1], "field": k[2],
            "a": raw_a, "b": raw_b, "diff": diff,
            "verdict": "超阈值" if diff > threshold else "一致",
        })
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    return results, only_a, only_b


def render(results, only_a, only_b, threshold, path_a, path_b):
    lines = []
    lines.append("# 交叉验证报告\n")
    lines.append("对比：`%s` ↔ `%s`　阈值：%d%%\n" % (
        os.path.basename(path_a), os.path.basename(path_b), threshold))
    bad = [r for r in results if r["verdict"] == "超阈值"]
    lines.append("共比对 %d 项，超阈值 %d 项。\n" % (len(results), len(bad)))
    lines.append("| 指标 | 服务 | 字段 | 源 A | 源 B | 差异 | 判定 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in results:
        lines.append("| %s | %s | %s | %s | %s | %.1f%% | %s |" % (
            r["metric"], r["service"], r["field"], r["a"], r["b"], r["diff"],
            ("**%s**" % r["verdict"]) if r["verdict"] == "超阈值" else r["verdict"]))
    if only_a or only_b:
        lines.append("\n## 单边出现的项（多半是采集范围不同，不是口径问题）\n")
        for k in only_a[:20]:
            lines.append("- 仅 A：%s / %s / %s" % k)
        for k in only_b[:20]:
            lines.append("- 仅 B：%s / %s / %s" % k)
    lines.append("\n## 怎么处置\n")
    lines.append("- 差异 ≤ 阈值：口径一致，取 A 源为主值，B 源作备注")
    lines.append("- 差异 > 阈值：回 Day 1 查三条，时间点定义、分母范围、去重规则")
    lines.append("- 单边出现：先确认两边采集窗口与服务范围是否一致，再判断是否口径问题")
    return "\n".join(lines)


def selftest():
    base = [
        {"metric": "lead_time", "service": "svc", "value": "7.5 h", "p50": "7.5 h", "p90": "12.0 h"},
        {"metric": "change_fail_rate", "service": "all", "value": "15.0%", "p50": "", "p90": ""},
        {"metric": "deploy_frequency", "service": "svc", "value": "1.0 次/周", "p50": "", "p90": ""},
    ]
    other = [
        {"metric": "lead_time", "service": "svc", "value": "7.5 h", "p50": "7.6 h", "p90": "20.0 h"},
        {"metric": "change_fail_rate", "service": "all", "value": "18.0%", "p50": "", "p90": ""},
        {"metric": "deploy_frequency", "service": "svc", "value": "1.0 次/周", "p50": "", "p90": ""},
    ]
    results, _, _ = compare(base, other, 20)
    by = {(r["metric"], r["field"]): r["diff"] for r in results}
    checks = [
        ("lead_time value 差异 < 5%", by[("lead_time", "value")] < 5),
        ("lead_time p90 差异 40%（20 vs 12）", abs(by[("lead_time", "p90")] - 40.0) < 0.5),
        ("CFR 差异约 16.7%（18 vs 15）", abs(by[("change_fail_rate", "value")] - 16.67) < 0.5),
        ("发布频率一致", by[("deploy_frequency", "value")] == 0.0),
    ]
    ok = True
    for name, cond in checks:
        print("[自检] %s -> %s" % (name, "PASS" if cond else "FAIL"))
        ok = ok and cond
    bad = [r for r in results if r["verdict"] == "超阈值"]
    print("[自检] 超阈值项 = %d（期望 1：p90 40%% 超，CFR 16.7%% 不超）-> %s" % (
        len(bad), "PASS" if len(bad) == 1 else "FAIL"))
    return 0 if ok and len(bad) == 1 else 1


def main():
    ap = argparse.ArgumentParser(description="Day 9-10 两源交叉验证")
    ap.add_argument("files", nargs="*")
    ap.add_argument("-t", "--threshold", type=float, default=20.0)
    ap.add_argument("-o", "--output", default="compare_report.md")
    args = ap.parse_args()

    if args.files and args.files[0] == "selftest":
        sys.exit(selftest())

    if len(args.files) != 2:
        raise SystemExit("需要两个 CSV：python compare.py a.csv b.csv [-t 20]")

    a_path, b_path = args.files
    for p in (a_path, b_path):
        if not os.path.isfile(p):
            raise SystemExit("找不到 %s" % p)

    results, only_a, only_b = compare(load(a_path), load(b_path), args.threshold)
    md = render(results, only_a, only_b, args.threshold, a_path, b_path)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(md)

    print(md)
    print("\n已写入 %s" % args.output)

    bad = [r for r in results if r["verdict"] == "超阈值"]
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
