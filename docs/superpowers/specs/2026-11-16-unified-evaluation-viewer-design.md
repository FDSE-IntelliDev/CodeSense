# 综合 Evaluation Viewer

用户已批准在当前会话实施。唯一离线入口 evaluation/evaluation_viewer.py，默认端口8767；旧compare入口为兼容启动包装。实时LiveEvaluationViewer、start_evaluation_viewer/start_comparison_viewer旧接口保留，query_viewer的benchmark JSONL不整合。

## 选择的方案

共享目录索引、报告适配、HTTP服务和页面组件，不使用iframe、不新增前端框架，不把搜索/评分/LLM调用接入viewer。保留现有完整单报告与对比渲染器，通过无实时连接的组件模式共享；runtime字段来自一个公共组件。

## 行为

- 默认扫描evaluation/claude/outputs、evaluation/codegraph/outputs、outputs，递归发现合法评估JSON；排除raw、隐藏目录、JSONL和非报告JSON。缺目录为空。摘要按mtime/size缓存，不缓存所有完整报告；启动/手动刷新更新目录，不自动加载或切换报告。
- 顶部可搜索分组下拉：单模式radio、对比模式checkbox；显式加载，比较需至少两个唯一报告。切换模式保留选择、退出时保留第一项。目录刷新后保留仍存在的选择。
- 文件显示来源、相对路径、更新时间、query数、routes。服务只接受目录内opaque report ID；拒绝任意路径、目录穿越、越界符号链接。选中时重新校验范围并读取稳定文件快照；删除/损坏/正在写入只返回局部错误，前端保留上次成功展示。较晚返回的旧请求不能覆盖较新的选择。
- 单模式保留摘要、trace coverage、指标、gold diff、脚本、primary、来源。多模式沿用query_id并集与全部可比性保护；legacy缺/重复query_id仅禁止比较，仍可单独查看。不重算任何单query分数。摘要标明样本数，不对不同样本集合排名。
- 单模式和比较模式均直接显示runtime表：报告中记录的模型、input/output/total tokens、API/运行/检索/准备耗时、轮次、CLI费用估计USD；原始runtime折叠保留。总tokens/费用不推算，缺字段为—，不把运行成本当搜索质量指标或跨不同计时口径排名。
- 保持localhost只读、无导入期IO/启动、不自动开浏览器，无新依赖，无commit/push授权。

## 验收

目录发现/缓存/刷新/同名文件/部分写入/删除、任意路径/符号链接拒绝；单双切换/2个文件门槛/慢响应竞态/失败保留旧视图；真实JS DOM和HTTP测试；旧viewer与Claude runtime测试回归；ruff/format/default pytest（不选真实LLM slow用例）。像素级浏览器验收若未执行须明确。
