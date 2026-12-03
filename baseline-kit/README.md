# 基线采集工具（两周冲刺 Day 1–10）

> 逐日操作手册见 **`DAY1-10.md`**，这里只讲工具本身。

一个文件、只用 Python 标准库，不需要 `pip install`。目的：把 Day 1–2 定好的口径直接跑成数，不让三个人各写一版脚本。

## 三步跑起来

```bash
cd baseline-kit
./day.sh selftest                        # 三个脚本一起自检
cp config.example.yaml config.yaml       # 填 repo / token / 窗口
./day.sh probe                           # 先体检，判 A/B/C 档
./day.sh run config.yaml baseline.csv    # 再取数
```

自检覆盖：lead time p50、缺陷去重、变更失败率、判档规则、交叉验证阈值。全过说明口径实现是对的，再往真实数据上跑。


## 没有真实仓库时：本地演练

用内置 mock API 把整条链路走一遍，不用任何 token：

```bash
# 终端 1：起 A 源
python mock_server.py --port 8765 --variant a
# 终端 2：起 B 源（数据略不同，用来测交叉验证）
python mock_server.py --port 8766 --variant b

# 终端 3：照着手册跑
./day.sh probe config_mock_a.yaml
./day.sh run   config_mock_a.yaml mock_a.csv
./day.sh run   config_mock_b.yaml mock_b.csv
./day.sh compare mock_a.csv mock_b.csv     # 预期 exit=1，lead time 差异约 23%
```

`samples/demo_a.csv` 与 `samples/demo_b.csv` 是这次演练的产出，可以直接拿来试 `compare.py`。

## 它算什么、不算什么

| 指标 | 自动算 | 说明 |
|---|---|---|
| Lead time | 是 | 合并到生产生效，取 p50 / p90 / max，剔除时间倒挂的记录 |
| 发布频率 | 是 | 每服务每周成功进入生产的次数 |
| CI 时长 | 是 | 按 workflow 分组给 p50 / p90 / max，**不取均值** |
| 变更失败率 | 半自动 | 需 `failures.csv`，分母为总部署数，不含预发 |
| 缺陷逃逸率 | 半自动 | 需 `defects.csv`，按 defect_id 去重，同一缺陷多次回归只算一次 |

拿不到的指标会标 **C 档**并写进 `note`，不会用估算值填。这是清单里那条“不硬凑数”的机器化版本。

## 人工要补的两个 CSV

`failures.csv`（哪个部署造成了生产降级且需补救）
```csv
promotion_id,service,failed
p-2026-1001,order-svc,1
p-2026-1002,order-svc,0
```

`defects.csv`（缺陷在哪一阶段被发现）
```csv
defect_id,service,found_stage,first_seen
D-1001,order-svc,pre,2026-09-03
D-1002,order-svc,post,2026-09-11
```
`found_stage` 只认 `pre` / `post`，其余值会被忽略并在总数里消失，填之前先对齐一次。

## 常见问题

**Argo CD 只采到部署记录，没有 lead time**
`argo.repo_path` 没填或路径不对。工具要用 `git show -s --format=%cI <revision>` 回查 commit 时间，本地必须先 clone 一份。

**GitHub 报 403 或速率超限**
token 需要 `repo` 与 `actions:read`。`limit` 每拉一次部署会多打一次 commit 接口，100 条就是 100 次请求，建议先在单个仓库上跑。

**发布频率看起来偏高**
检查 `environment` 是否只填了 `production`。混入 staging 会把次数翻倍。

**变更失败率算出来是 0%**
先看 `failures.csv` 里 `failed` 是不是全 0，或者分子根本没导进来。0% 不是好消息，通常是数据没接上。

## 输出

`baseline.csv`，UTF-8 BOM，Excel 可直接打开。列：metric / service / value / count / p50 / p90 / max / window / grade / note。

这张表填回《开工计划与两周基线冲刺》第 2 页，Day 9–10 的交叉验证就用它做底稿。

## 自动导出失败与缺陷（不用手填）

两个数原来要人工提供 CSV，现在可以从仓库自动导出：

```bash
./day.sh export config.yaml exported     # 一次取数，写三个文件
```

产出：

| 文件 | 来源 | 说明 |
|---|---|---|
| `exported/failures.csv` | 部署状态 | `promotion_id,service,failed`，`failed=1` 表示这次部署状态是 failure 或 error |
| `exported/defects.csv` | Issue 标签 | `defect_id,service,found_stage,first_seen` |
| `exported/baseline.csv` | 以上两者 | 直接可用的基线表 |

### Issue 打标签的约定

| 标签 | 含义 | 写入 |
|---|---|---|
| `found-in:pre` | 上线前发现（测试、评审、预发） | `found_stage=pre` |
| `found-in:post` | 上线后发现（用户反馈、监控告警） | `found_stage=post` |

规则：

- 两个标签都有时按 `post` 算——"上线后才发现"是更严重的事实，不该被 `pre` 冲淡
- 没有这两个标签的 Issue 一律跳过，宁可少算也不猜
- PR 默认不算缺陷（`issues.include_prs: true` 可改）

### 部署状态怎么算失败

取 deployment 最后一条 status：`failure` / `error` 记为失败，`success` 记为成功。

**状态未知的不计入**——不能用"没有状态"冒充"成功"，否则失败率会被系统性压低。

### 导出自检

`export` 结束会打印四类警告，任何一条命中都建议先解决再拿去汇报：

| 警告 | 含义 |
|---|---|
| 重复率过高 | 同一提交对应多条部署记录，发布频率会被高估 |
| 状态未知过多 | 失败率分母偏小，结果只能当下限 |
| 失败率超过 50% | 先确认这个环境是不是真的生产 |
| 没抽到缺陷 | 标签约定没落地，或这些标签根本没人打 |

