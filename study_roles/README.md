# 复算
解压至 evo-2k 下一级目录，使用 Python 3.14、NumPy 和项目依赖。records.jsonl.gz 为上轮冻结基准，用于核验及补充单换。

```bash
mkdir -p frozen
git -C .. archive fff86678b361e376c8cae0470d8a60aaa7cf87ce src config datasets tools | tar -x -C frozen
bash prep.sh
PYTHONPATH=frozen python3 roles.py
python3 count.py
python3 verify.py
python3 swaps.py
```

已附 out.jsonl，可从 count.py 开始。可选 PYTHONPATH=frozen python3 check_case.py 依赖上级项目本地 11:24 卡片，输出见 case.txt，独立于两季主分析。

pairs、accuracy、lineups、power 是只用档案结果的候选对、排序统计、逐场和整套统计。power 中无可评分变阵时的零不表示规则有效。all 不限预警，alert 各有预警，personal 各有个人预警，double 各兼两种。s5 为首发，role 为综合。m/e 为预计分钟和战力，t/a 为实际分钟和战力。dev/val/cross 为开发、时间留出、跨季。changes 是补核后所有验证变阵（同场不同规则会重复），sources 是核验链接。verified.txt 依次为触发场次的样本数、均差和区间，胜负与总差，最后为全部场次结果。extra.txt 为单换与细分组检查，单换 None 按 sources 核验为零。
