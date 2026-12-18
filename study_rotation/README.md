# 复现

在 evo-2k 仓库下一级目录解包，用 Python 3.14、NumPy 和仓库依赖运行。以下命令只操作分析目录和临时数据库。

```bash
mkdir -p frozen
git -C .. archive fff86678b361e376c8cae0470d8a60aaa7cf87ce src config tools datasets | tar -x -C frozen
bash run.sh
```

已附 records.jsonl.gz，准备 frozen 后可直接 PYTHONPATH=frozen python3 metrics.py 跳过重建。case.py 独立读取上层本地库的 11:24 卡片，不参与主实验，case.txt 是该次输出。

- lineups.csv 每场一行，星号为队长，base 默认，rank 排序收缩，risk 个人，comp 竞争，both 任一，single 事前单换。nlegal / known 为合法及可评估替换数，loss 为可见损失。空白表示未知。
- players.csv 的 s/e/m/avg/prob 分别为工资、预计战力、预计分钟、历史平均分钟、出战概率。a/t 为实得及实际分钟。rival 为候选队友 ID，corr 为历史相关，pick 为默认选中。
- swaps.csv 每行一种换法，gain 含队长倍率，diff_expected 不含。按 id 与 lineups.csv 关联。
- summary.json 按 dev、val、cross 分组。common 和 pairs 数组依次为样本数、均值、上下限。各策略单独配对数组再附可计分变阵数、胜、负、变阵均差、最差两成均差、全部变阵数。Delta 允许相同权重抵消。其余见 metrics.py。
