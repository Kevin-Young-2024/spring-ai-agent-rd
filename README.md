# Spring AI Agent 全流程研发系统

用 Spring AI Agent 把需求分析、原型设计、代码开发、测试、部署、运维自愈六个阶段接成一条有证据、可回退的链路。

当前状态：**设计态**。方案与门禁已成型，阈值未校准，尚无生产实现。

## 在线阅读

- 入口页：https://kevin-young-2024.github.io/spring-ai-agent-rd/
- 调研报告：https://kevin-young-2024.github.io/spring-ai-agent-rd/report.html
- 开工计划：https://kevin-young-2024.github.io/spring-ai-agent-rd/plan.html

`docs/` 下的页面由 GitHub Actions 在每次推送后重建，`report.html` 与 `plan.html` 由根目录的两份 HTML 复制而来，不在仓库里存副本。

## 目录

| 路径 | 内容 |
|---|---|
| `SpringAI-Agent全流程研发系统调研报告.html` | 主文档，124 章：总体设计、六个阶段专题、全链路治理专题、参考来源 |
| `开工计划与两周基线冲刺.html` | A4 两页，开工计划与基线冲刺清单，可直接打印 |
| `baseline-kit/` | 基线采集工具，Day 1–10 可用，含逐日手册与实测报告 |

## 基线采集

两周冲刺的取数工具，纯 Python 标准库，不需要 `pip install`。

```bash
cd baseline-kit
./day.sh selftest                        # 三个脚本自检
cp config.example.yaml config.yaml       # 填 repo / token
./day.sh probe                           # 体检，判 A/B/C 档
./day.sh run config.yaml baseline.csv    # 取数
./day.sh compare a.csv b.csv             # 两源交叉验证
```

没有真实仓库时可用内置 mock 演练：

```bash
python mock_server.py --port 8765 --variant a
./day.sh probe config_mock_a.yaml
```

详见 `baseline-kit/DAY1-10.md`。

## 五个基线数

lead time、发布频率、变更失败率、缺陷逃逸率、CI 时长。口径写在 `baseline-kit/口径定稿模板.md`，采样窗口 84 天。

取数规则：拿不到的标 C 档并写明替代口径，脚本不会把 C 档洗成 A 档，也不填估算值。

## 文档口径

- 所有阈值标注 `TO_CALIBRATE` 或“待基线校准”，不引外部行业均值
- 创新机制标注“本报告提出、无独立复现”
- 外部来源只引一手文档，二手数字不进门禁

## 已知缺口

1. 阈值未经真实项目校准，C0 退出条件未跨过
2. 无参考实现，报告中的代码为骨架片段，不可直接运行
3. 组织相关输入（团队、预算、服务名单）待填
