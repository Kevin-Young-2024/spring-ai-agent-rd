#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地 mock GitHub API，用于在没有真实仓库与 token 的情况下跑通整条链路。
实现 baseline_kit 用到的六个端点：
  /repos/{o}/{r}                             仓库信息
  /repos/{o}/{r}/deployments                 部署记录
  /repos/{o}/{r}/deployments/{id}/statuses   部署状态（state 与上线完成时间）
  /repos/{o}/{r}/commits/{sha}               提交时间
  /repos/{o}/{r}/actions/runs                CI 运行
  /repos/{o}/{r}/issues                      Issue 标签（缺陷来源）

    python mock_server.py --port 8765 --variant a
    python mock_server.py --port 8766 --variant b    # 数据略不同，用来测交叉验证

variant b 的 lead time 整体上浮约 30%，compare 应能抓出超阈值项。
token 传 "bad" 时返回 401，用来验证失败路径。
"""

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)

# 状态补上之后，deployed_at 取的是 status 里最后一条 success 的时间，
# 所以下面这些集合决定了自检会看到什么：
BUILD_MIN = 6                     # 构建耗时，让"开始构建"与"上线完成"分开
FAIL_IDS = {1003, 1017}           # 2/30 失败，失败率约 7%，不触发 50% 警告
UNKNOWN_IDS = {1029}              # 1 条没有任何状态，验证"未知不计入分母"
RETRY_IDS = {1009}                # 先 failure 后 success，验证取最后一条 success


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def statuses_for(dep_id):
    """部署状态，新的在前。空列表代表拿不到状态，采集侧会留作 unknown。"""
    if dep_id in UNKNOWN_IDS:
        return []
    t0 = BASE + timedelta(days=(dep_id - 1000) * 2, hours=4)
    out = []
    if dep_id in RETRY_IDS:
        out.append({"state": "failure", "created_at": _iso(t0 + timedelta(minutes=3))})
    if dep_id in FAIL_IDS:
        out.append({"state": "failure", "created_at": _iso(t0 + timedelta(minutes=BUILD_MIN))})
    else:
        out.append({"state": "success", "created_at": _iso(t0 + timedelta(minutes=BUILD_MIN))})
    out.sort(key=lambda s: s["created_at"], reverse=True)
    return out


def build_issues():
    """Issue 标签：pre / post / 双标签 / 无标签 / PR，覆盖 collect_issues 的每个分支。"""
    def d(day):
        return _iso(BASE + timedelta(days=day))

    return [
        {"number": 101, "created_at": d(5), "labels": [{"name": "found-in:pre"}]},
        {"number": 102, "created_at": d(9), "labels": [{"name": "found-in:post"}]},
        # 两个标签都在，按 post 算
        {"number": 103, "created_at": d(11),
         "labels": [{"name": "found-in:pre"}, {"name": "found-in:post"}]},
        # 无关标签，应被跳过
        {"number": 104, "created_at": d(12), "labels": [{"name": "question"}]},
        # PR 不是缺陷，默认排除
        {"number": 105, "created_at": d(13), "labels": [{"name": "found-in:pre"}],
         "pull_request": {"url": "https://api.github.com/repos/x/y/pulls/105"}},
        {"number": 106, "created_at": d(17), "labels": [{"name": "found-in:post"}]},
        {"number": 107, "created_at": d(21), "labels": [{"name": "found-in:pre"}]},
    ]


def build_dataset(variant):
    n = 30
    deps, commits = [], {}
    for i in range(n):
        deployed = BASE + timedelta(days=i * 2, hours=4)
        lead_h = 2 + (i % 7) * 1.0
        if variant == "b":
            lead_h *= 1.3
        commit_at = deployed - timedelta(hours=lead_h)
        # 用哈希生成 40 位 sha：早先用 "%040x" 补零，前 12 位全是 0，
        # 采集侧按 sha[:12] 去重时会误判成"全部重复"。
        sha = hashlib.sha1(("commit-%d" % i).encode()).hexdigest()
        deps.append({
            "id": 1000 + i,
            "sha": sha,
            "environment": "production",
            "created_at": deployed.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        commits[sha] = {
            "sha": sha,
            "commit": {"committer": {"date": commit_at.strftime("%Y-%m-%dT%H:%M:%SZ")}},
        }

    runs = []
    for i in range(100):
        start = BASE + timedelta(days=i // 4, hours=(i % 4) * 2)
        dur = 600 + (i % 10) * 45
        runs.append({
            "id": i,
            "name": "build",
            "created_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_at": (start + timedelta(seconds=dur)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conclusion": "success",
        })
    return deps, commits, runs, build_issues()


class Handler(BaseHTTPRequestHandler):
    variant = "a"

    def log_message(self, fmt, *args):
        pass  # 静音，避免刷屏

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization", "") == "Bearer bad":
            return self._send(401, {"message": "Bad credentials"})

        path = urlparse(self.path).path
        deps, commits, runs, issues = build_dataset(self.variant)

        parts = [p for p in path.split("/") if p]
        # /repos/{owner}/{repo}
        if len(parts) == 3 and parts[0] == "repos":
            return self._send(200, {
                "full_name": "%s/%s" % (parts[1], parts[2]),
                "default_branch": "main",
            })
        if len(parts) == 4 and parts[0] == "repos" and parts[3] == "deployments":
            return self._send(200, deps)
        # /repos/{owner}/{repo}/deployments/{id}/statuses
        if (len(parts) == 6 and parts[0] == "repos"
                and parts[3] == "deployments" and parts[5] == "statuses"):
            return self._send(200, statuses_for(int(parts[4])))
        if len(parts) == 5 and parts[0] == "repos" and parts[3] == "commits":
            sha = parts[4]
            if sha in commits:
                return self._send(200, commits[sha])
            return self._send(404, {"message": "No commit found"})
        if len(parts) == 5 and parts[0] == "repos" and parts[3] == "actions" and parts[4] == "runs":
            return self._send(200, {"workflow_runs": runs})
        # /repos/{owner}/{repo}/issues
        if len(parts) == 4 and parts[0] == "repos" and parts[3] == "issues":
            return self._send(200, issues)

        return self._send(404, {"message": "Not Found", "path": path})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--variant", default="a", choices=["a", "b"])
    args = ap.parse_args()

    Handler.variant = args.variant
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print("mock github api on http://127.0.0.1:%d (variant %s)" % (args.port, args.variant))
    srv.serve_forever()


if __name__ == "__main__":
    main()
