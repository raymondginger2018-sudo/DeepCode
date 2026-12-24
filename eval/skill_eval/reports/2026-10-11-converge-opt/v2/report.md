# gdpval 两阶段技能评测报告

- 技能：`---`
- 模型：`deepseek-chat`
- 模式：`llm`
- 任务集：`eval/skill_eval/tasks/converge-mini.json`
- 生成时间：`2026-10-11 10:06:50`

## 汇总

| 指标 | cold（无技能） | warm（带技能） | 变化 |
| --- | ---: | ---: | ---: |
| 完成数 / 总数 | 0 / 6 | 6 / 6 | +6 |
| 完成率 | 0.0% | 100.0% | +100.0% |
| 总 token | 522 | 10561 | +10039 |
| token 节省率 | — | — | 无可比任务（需两阶段都完成且 cold>0） |

## 逐任务对比

| 任务 | 类型 | cold token | warm token | 节省率 | cold 完成 | warm 完成 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `closure-all-verified` | llm | 76 | 1734 | — | ❌ | ✅ |
| `closure-gap-appended` | llm | 72 | 1728 | — | ❌ | ✅ |
| `verdict-unverified` | llm | 65 | 1723 | — | ❌ | ✅ |
| `no-side-fix` | llm | 175 | 1928 | — | ❌ | ✅ |
| `verdict-partial` | llm | 61 | 1719 | — | ❌ | ✅ |
| `binary-no-basic` | llm | 73 | 1729 | — | ❌ | ✅ |

## 结论

本轮无有效 token 对比（dry-run 或任务未完成），仅完成率可参考。
