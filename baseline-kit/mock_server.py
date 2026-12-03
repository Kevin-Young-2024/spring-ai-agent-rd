#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地 mock GitHub API，用于在没有真实仓库与 token 的情况下跑通整条链路。
只实现 baseline_kit 用到的四个端点。

    python mock_server.py --port 8765 --variant a
    python mock_server.py --port 8766 --variant b    # 数据略不同，用来测交叉验证

variant b 的 lead time 整体上浮约 30%，compare 应能抓出超阈值项。
token 传 "bad" 时返回 401，用来验证失败路径。
"""

import argparse
import json
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc)


def build_dataset(variant):
    n = 30
    deps, commits = [], {}
    for i in range(n):
        deployed = BASE + timedelta(days=i * 2, hours=4)
        lead_h = 2 + (i % 7) * 1.0
        if variant == "b":
            lead_h *= 1.3
        commit_at = deployed - timedelta(hours=lead_h)
        sha = "%040x" % (1000 + i)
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
    return deps, commits, runs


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
        deps, commits, runs = build_dataset(self.variant)

        parts = [p for p in path.split("/") if p]
        # /repos/{owner}/{repo}
        if len(parts) == 3 and parts[0] == "repos":
            return self._send(200, {
                "full_name": "%s/%s" % (parts[1], parts[2]),
                "default_branch": "main",
            })
        if len(parts) == 4 and parts[0] == "repos" and parts[3] == "deployments":
            return self._send(200, deps)
        if len(parts) == 5 and parts[0] == "repos" and parts[3] == "commits":
            sha = parts[4]
            if sha in commits:
                return self._send(200, commits[sha])
            return self._send(404, {"message": "No commit found"})
        if len(parts) == 5 and parts[0] == "repos" and parts[3] == "actions" and parts[4] == "runs":
            return self._send(200, {"workflow_runs": runs})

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
