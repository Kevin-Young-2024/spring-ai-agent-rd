# 脚本实测报告

日期：2026-12-03　环境：Windows + Git Bash + Python 3　方式：本地 mock API 替代真实仓库

## 结论

Day 3–10 的三个脚本全部跑通，Day 1–2 无脚本（填表）。真实数据这一步没跑，因为没有仓库地址与 token；mock 验证的是代码路径与口径实现，不是你们的数据。

## 逐日结果

| Day | 动作 | 命令 | 结果 |
|---|---|---|---|
| 1–2 | 定口径 | 填 `口径定稿模板.md` | 无脚本，跳过 |
| 3–5 | 数据源体检 | `./day.sh probe config_mock_a.yaml` | 通过，判档 A/A/B/B/A |
| 6–8 | 取数 | `./day.sh run config_mock_a.yaml` | 通过，产出 5 行 CSV |
| 9–10 | 交叉验证 | `./day.sh compare demo_a.csv demo_b.csv` | 通过，抓出 23.1% 差异，退出码 1 |
| 全程 | 三脚本自检 | `./day.sh selftest` | 13 条断言全 PASS |

## 关键输出

**体检（Day 3–5）**

```
| 仓库可读 | 通过 | mock-org/order-service，默认分支 main |
| 部署记录 | 通过 | 30 条（environment=production） |
| commit 时间 | 通过 | 可解析 |
| CI 运行 | 通过 | 100 条 |

| lead time | A | 样本 30 条 |
| 发布频率 | A | 样本 30 条 |
| 变更失败率 | B | 人工 CSV：列齐，取值干净 |
| 缺陷逃逸率 | B | 人工 CSV：列齐，阶段取值合法 |
| CI 时长 | A | 样本 100 条 |
```

**取数（Day 6–8）**

```
lead_time         order-service   5.0 h   30   5.0 h   8.0 h   A
deploy_frequency  order-service   2.5 次/周                       A
ci_duration       build           0.2 h  100   0.2 h   0.3 h   A
change_fail_rate  all            40.0%    5                    B
defect_escape     all            50.0%    4                    B
```

**交叉验证（Day 9–10）**

```
共比对 7 项，超阈值 2 项。
| lead_time | order-service | p90   | 8.0 h  | 10.4 h | 23.1% | 超阈值 |
| lead_time | order-service | value | 5.0 h  | 6.5 h  | 23.1% | 超阈值 |
退出码 = 1
```

同文件互比时退出码 = 0，说明闸门不会误报。

## 跑的过程中修了三个问题

| 问题 | 现象 | 修法 |
|---|---|---|
| `run` 遇 401 抛 traceback | 满屏堆栈，看不出该怎么办 | 改为一句人话 + 提示：token 需要 `repo` + `actions:read` |
| 缺必填配置抛 KeyError | `argo.server` 没填直接崩 | 加 `require()` 前置校验，提示“缺少配置项 argo.server” |
| 人工 CSV 按当前目录找 | 配置放在别处时读不到文件 | 改为相对配置文件所在目录解析 |

顺带修了一个逻辑瑕疵：`value` 与 `p50` 在输出里是同一个数，交叉验证同时比会出重复行，改成只比 `value` 与 `p90`，表从 9 行降到 7 行。

## 失败路径也验了

| 场景 | 命令 | 结果 |
|---|---|---|
| token 无效 | probe / run | 明确报 401 并给权限提示，不抛栈 |
| 配置文件不存在 | `./day.sh run nope.yaml` | “找不到 nope.yaml，先复制 config.example.yaml” |
| Argo 缺 server | `./day.sh run config_broken_argo.yaml` | “缺少配置项 argo.server（填 https://argocd.example.com）” |

## 还没验的部分

- **真实 GitHub / GitLab / Argo API**：mock 的响应结构按官方文档写的，但字段兼容性只有真实环境能确认
- **GitLab 与 Argo 分支代码路径**：mock 只实现了 GitHub，这两个源只验了配置校验与错误分支
- **大数据量**：mock 是 30 条部署、100 次 CI；真实仓库可能上千条，分页没测

这三项等你给仓库和 token 后，第一轮真实取数就能覆盖。

## 复现方式

```bash
python mock_server.py --port 8765 --variant a   # 终端 1
python mock_server.py --port 8766 --variant b   # 终端 2
./day.sh probe config_mock_a.yaml
./day.sh run   config_mock_a.yaml mock_a.csv
./day.sh run   config_mock_b.yaml mock_b.csv
./day.sh compare mock_a.csv mock_b.csv          # 预期 exit=1
```
