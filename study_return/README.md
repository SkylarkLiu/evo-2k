# 复算
在仓库下一级目录解压。Python 3.14、NumPy 和项目依赖。可直接从已冻结 decisions.jsonl 和上轮 records.jsonl.gz 复算统计，运行 python3 conditional.py 和 python3 sensitivity.py。完整重建如下。

```bash
mkdir -p frozen
git -C .. archive fff86678b361e376c8cae0470d8a60aaa7cf87ce src config datasets tools | tar -x -C frozen
bash prep.sh
PYTHONPATH=frozen python3 test_return.py
python3 conditional.py > stats.txt
python3 sensitivity.py > sensitivity.txt
```

可选 PYTHONPATH=frozen python3 case_return.py 依赖上级本地库的 11:24 卡片，结果已附。只读复核，不进入主实验。

events 是回归者与目标比赛，recipients 是替补与目标比赛，kind=injury 且 target=True 为主分析。proxy 与 injury 可能重叠。conditional 是条件分钟，err 为含出战概率的预计分钟减实际。lineups 每场每方案一行，base/new 为实得，delta 允许同权抵消，空白为缺失。proxy / injury / role / star / guard / full 依次对应报告表格。sources 和 verified 仅为评分使用。raw.txt 为未补核统计。stats 前半分钟误差直接比较展示分钟与出场样本，仅供审计，正文使用后半 conditional 分离出场概率。复算脚本中的 replay 和 roles 来自上轮，作为依赖保留。
