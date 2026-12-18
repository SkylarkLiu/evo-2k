# 复算

解压至 evo-2k 下一级目录，使用 Python 3.14、NumPy 和仓库依赖。python3 audit.py 可直接复算冻结阵容的评分、区间与归因。若要从归档重解，在分析目录运行以下命令。

```bash
mkdir -p frozen
git -C .. archive fff86678b361e376c8cae0470d8a60aaa7cf87ce src config datasets tools | tar -x -C frozen
bash prep.sh
PYTHONPATH=frozen python3 solve.py
python3 audit.py > checks.txt
```

decisions.jsonl 是上轮赛前风险及扣分，records.jsonl.gz 仅评分使用。solutions.jsonl 是本轮冻结阵容。verified.txt 和 extra.txt 为赛后核验补充，来源在 sources.csv 及 additional_sources.csv。上轮信号可另用同项目 study_return 复建。

summary 汇总，outcomes 全部策略，attribution 逐场增量，single_swaps 主分析单换，captains 主分析换队长。group 为 dev 开发、val 留出、cross 本季。signal 主分析 injury，proxy 无需伤报，role 轮换恢复，star 严格主力，guard 窄同位置，full 窄同位置全收回。method 中 single 选择性单换，multi 只动风险位，forced 强制单换，fixed 固定原队长，free 整套。星号标记队长。空白为未知或不适用。重点看 delta，不要把未知绝对总分补零。
