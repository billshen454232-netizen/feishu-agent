# 离线验收速查

在 `feishu_agent` 根目录使用已有项目 Python 环境。总入口仅用标准库，子套件沿用各自依赖。

| 门禁 | 模块 | 防止的回归 |
|---|---|---|
| D2 | `failure_replayer` | 历史故障重现、错误分区、重复副作用、租约和未知终态退化 |
| D3 | `security_fuzz` | 畸形输入导致解析崩溃、合同与路由校验失效 |
| D4 | `concurrency_contracts` | 并发重复领取、失租继续执行、管理台与审核及消息契约变化 |
| D5 | `team_kb_eval` | 检索遗漏、跨组召回、错误引用、拒答和冲突处理退化 |
| D6 | `drift_gate` | 配置示例、目录、清单、索引、Prompt 规则和仓库卫生漂移 |

## 四条常用命令

```powershell
python -m eval.verify_all --fast
python -m eval.verify_all
python -m eval.verify_all --with-probes --wiki-check
python -m pytest tests/test_failure_replayer.py tests/test_security_fuzz.py tests/test_concurrency_contracts.py tests/test_team_kb_eval.py tests/test_drift_gate.py tests/test_verify_all.py -p no:cacheprovider --basetemp (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
```

- 快速档只跑 D3、D6。默认全量。用 `--suites d2,d5` 单独选组。pytest 显式指定文件以避开 `tmp_test/`。
- 基线根目录按 `--plans-dir`、`FEISHU_EVAL_PLANS_DIR`、`D:\aiagent\.agent\plans` 依次选取。Wiki 根仓可用 `--aiagent-dir` 指定，默认从 plans 向上两级推导。
- `--format json` 输出纯 JSON。`--output <新报告.json>` 另存同一报告。先查 `failed_items` 的套件、ID、锚点与退出码。
- 主门禁失败、任意漂移、输出无法核验或启用的 Wiki 校验失败均返回 1。正常完成返回 0。
- `--with-probes` 单独运行诊断，已知问题默认告警。`--fail-on-probes` 启用严格模式。探针进程异常或协议损坏也返回 1。

## 基线与修复

1. 禁止用当前结果直接覆盖正式基线。先另存候选，核对范围、轮次、输入和逐条差异，经审阅后再替换。
2. D6 会自动发现新包。仅对原始 94 项基线的精确 SHA-256，入口在临时副本补入 `verify_all.entry` 和 `verify_all.credentials` 两项空错误预期，实际校验 96 项。直接用旧基线跑 D6 会报告这两项新增。其他版本原样比较。
3. 按探针 ID 复现并确认业务预期，修复后用 `--suites dN --with-probes --format json` 核对目标从 `active_probes` 转到 `resolved_probes`。D3、D5 按已知清单与本次发现集求差，需复核用例仍在运行。
4. 补回归断言并复跑全量。仍有同组探针时严格模式继续报红。行为变化引起的基线漂移另行审阅。
