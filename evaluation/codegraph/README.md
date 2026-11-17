# CodeGraph search baseline

已实现 Python 调原生 CLI 的独立评测，已用用户手动安装的 CodeGraph **1.6.2** 验证
init/status/query、小样本报告和跨运行索引复用。2026-11-02 改为与 CodeSense 共用源码缓存，
原生索引独立保存在共享项目内 .codegraph/。尚未运行完整真实 benchmark。

- [设计规范](../../docs/superpowers/specs/2026-11-01-codegraph-search-baseline-design.md)
- [共享缓存调整计划](../../docs/superpowers/plans/2026-11-02-codegraph-shared-projects.md)
- [首次实现与验收记录](../../docs/superpowers/plans/2026-11-01-codegraph-search-baseline.md)
- [evaluation 总览](../README.md)

## 运行

先手动安装固定版本 CLI，确认 `codegraph --version` 与脚本的 CODEGRAPH_VERSION 一致。
评测不要求 clone/build CodeGraph 工具源码，也不需要配置 Agent 的 `codegraph install`。

修改 [scripts/evaluate_codegraph.py](../../scripts/evaluate_codegraph.py) 顶部参数：

| 参数 | 用途 |
| --- | --- |
| BENCHMARK | 与 CodeSense 对齐的 JSONL；每项需 query_id、repo、完整 base_commit、query、answer |
| CODEGRAPH_BIN / CODEGRAPH_VERSION | 可执行文件名或路径、预期精确版本；默认 codegraph / 1.6.2 |
| SEARCH_LIMIT / QUERY_LIMIT | 原生符号数 K；最多评测多少条，0 表示全部 |
| QUERY_TIMEOUT / INDEX_TIMEOUT | 搜索与准备命令超时，单位秒 |
| PROJECTS_DIR / OUTPUT | 共用源码缓存目录，默认 evaluation/projects；报告文件路径由 OUTPUT 指定 |
| INCLUDE_TEST_FILES | 是否将测试文件 gold 纳入评分，默认 False |
| REBUILD_INDEX | 显式重建索引，默认 False；同一 repo/commit 每次运行最多准备一次 |

所有相对数据路径按仓库根解析；参数由 main() 注入业务对象，不使用另一份配置文件。
例如设置 `OUTPUT = "evaluation/codegraph/outputs/debug/report.json"` 可固定报告位置。
报告必须留在专属 outputs/ 内；原始证据保存在报告所在目录的 raw/，重复使用同一目录会覆盖其报告和同序号 raw 文件。

```bash
conda activate codesearch
python scripts/evaluate_codegraph.py
```

先复用 evaluation/projects/<owner>__<repo>__<base_commit>/ 中已有源码；不存在时
才 clone 并 checkout benchmark 指定版本。已有目录核对 HEAD 和源码状态，不自动切换版本
或覆盖源码。索引按工具版本、准备记录与原生 status 核对后复用。旧索引缺少准备记录
或身份失配时，默认报告 index_mismatch；确认需重建后设置 REBUILD_INDEX=True。
1.6.2 不支持 init --local-only，因此采用用户确认的 `init ROOT --yes`，共享 projects/
已加入忽略。允许在共享 checkout 中生成独立 .codegraph/，不改写源码或 CodeSense 索引。

## 评测与计时

实验标识固定为 `codegraph-search`；每条有效 query 执行一次：

```text
codegraph query --path REPO_PATH --limit 20 --json -- QUERY
```

Python 用 argv 列表、shell=False，query 作为单个参数。不通过 Agent/MCP，不调用 LLM、
explore，不改写、重试、排序或补齐原生结果。保留原生类型、字符串 symbol_id、顺序与分数，
文件路径转为仓库相对路径。Top K 是符号数，可能包含同一文件的多个符号。

search_elapsed 只记录启动命令到退出并收齐原始 stdout/stderr bytes。CLI 启动和索引打开
属于命令耗时；解码、JSON 解析、hit 转换、评分、落盘、viewer 不计入。clone、checkout、
init 和状态检查属于准备成本，报告中的 indexes 单列 prepare_elapsed。
elapsed/wall_elapsed 为 search_elapsed 的兼容副本，latency_scope=cli_command。

双方复用 evaluation/retrieval_metrics.py 和 retrieval_report.py 的文件/函数/类指标、
MRR 与汇总；CodeSense 原有计时语义保持不变。零命中正常评分；命令失败、超时、非法输出
记录错误且无 metrics，不能当成零命中。一般错误继续处理，取消时回收子进程并保存部分报告。

默认`METRIC_CUTOFFS=(1,5,10,20)`，须不大于`SEARCH_LIMIT`；空tuple禁用多K指标。
每个query仍只有一次原生query，`metrics.at_k`和加分组的同名块按原始元素排名前缀计算
文件/函数/类Recall和文件MRR，同文件多个元素不提前去重补位。
`retrieval_stats`显示返回数、不同文件数、fill_ratio和underfilled；CodeGraph没有lexical补齐，
primary_returned_count等于最终数，backfill_count为0。比较CodeSense时应同时查看其primary指标
和补齐来源，不能把混合结果称为纯codegen。不同K前缀不会增加CLI或LLM调用。

## 输出与查看

```text
evaluation/
  projects/                         # 两套评测共用，运行产物已忽略
    <owner>__<repo>__<base_commit>/
      ...目标项目源码
      .codegraph/                   # CodeGraph 原生索引
    .indexes/                       # CodeSense 索引
  codegraph/
    models.py / adapter.py / index.py / runner.py
    .metadata/                      # CodeGraph 索引身份与准备记录，忽略
    outputs/                        # 报告和 raw，忽略
      <OUTPUT 指定的报告文件>
      raw/                          # 原始 stdout/stderr 和命令元数据
```

report.json 保存参数、CLI 版本、源码 commit、benchmark 摘要、样本清单、命中、指标和错误。
raw 按样本序号命名，不将外部 query_id 当路径。源码缓存限于 evaluation 内配置的 projects 根；索引、数据库、准备记录和输出均校验实际路径边界。
旧 evaluation/codegraph/projects/ 缓存保留但默认不再使用，不自动迁移或删除。

离线查看时运行统一 viewer，在页面的 CodeGraph 分组中选择生成的 report.json：

```bash
python evaluation/evaluation_viewer.py
```

验证包含本地假 CLI 的真实 subprocess 测试及固定 1.6.2 的小型 Java 仓库验收；这不代表
完整 benchmark 的质量或性能结果。跨系统比较时需对齐 query_id/repo/commit、gold 和 K，
同时检查失败数及各自的计时边界。
