# 离线评估对比 Viewer

用户已批准在当前会话实施。新增 `evaluation/evaluation_compare_viewer.py`，保持原单报告viewer、搜索与评估算法不变；不提交、不推送、不重跑真实模型。

## 方案

选择独立viewer，复用报告读取、HTTP/SSE服务和已有结果字段；不向原单报告页面加入多报告状态。直接扩展原viewer会把单报告与多报告的对齐规则混在一起，因此未采用。

顶部 `REPORTS: dict[str, Path]` 保存显示名与路径，默认CodeSense/CodeGraph当前报告；`PORT=8768`。沿用用户手动配置约定，仅打印地址，不自动打开浏览器。读取一次、按Ctrl+C退出。

按非空query_id进行并集对齐，保留首份报告顺序并追加后续独有ID；不按文件顺序或模糊query文字匹配。单份报告缺少或重复ID时报清晰错误，不能静默合并。每个报告内每条route成为一行，支持任意多个报告与同名route（用报告名限定）。

每条query显示查询文本和横向指标表：文件/函数/类P/R/F1、MRR、耗时、返回数；query自身与query+trace分开，多K表按已有cutoffs展示。支持原始primary与补齐状态的折叠详情，展示gold diff和命中列表及来源。仅读取已有分数，不回算旧报告，不生成新评分。

缺失、skipped、error、成功零命中分别展示；None/旧字段显示破折号。校验repo、base_commit、query、gold、include_test_files、search_limit是否一致；缺少必要比较信息也提示。存在差异时保留原数据并禁止最佳值高亮。耗时标注原报告计时范围，不宣称两种计时边界相同。多K只在同一K列比较，缺失K不补零。

页面只绑定127.0.0.1，以textContent写入外部文本，不允许路径由HTTP请求指定；不修改任何报告文件。原reader增量保留base_commit和比较需要的config字段，原HTTP viewer允许注入可信静态page，默认行为不变。
