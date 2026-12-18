# 复算
解包到仓库下一级目录，Python 3.14、NumPy 与项目依赖。在分析目录中运行 python3 policies.py 和 python3 summary.py 可直接从冻结赛前候选重算策略和评分。若需重建候选，先运行以下命令。

```bash
mkdir -p frozen
git -C .. archive fff86678b361e376c8cae0470d8a60aaa7cf87ce src config datasets tools | tar -x -C frozen
bash prep.sh
PYTHONPATH=frozen python3 pairs.py
```

case10.json 为额外历史代理，case_clock.py 允许无当场技术统计的预定赛程。card.json 为原卡替换集合，独立于两季验证。可选 PYTHONPATH=frozen python3 card.py 只读本地 11:24 原卡另行核实。

pairs.csv 是全部槽位合法替换，cost 为牺牲预测，saving 为省薪，delta 为整阵实得差，空白不可评分。bands.csv 按组合。focus.csv 只看 4–5 分档每场一换。policies.csv 全场策略汇总，n 为换人次数，known 为已计分次数，mean 为换人均差，pergame 以全部可计分场次为分母。picks.csv 为逐次选择。dev、val、cross、verify 依次为开发、留出、本季和两段验证合并。策略后缀是让分上限，详细定义见 policies.py。三个 sources 文件仅用于核对赛后名单。
