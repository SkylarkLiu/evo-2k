# 回测工作台（backtest/）

一个页面看所有回测专题。**新回测不用再写页面**：只要专题目录产出标准的
`summary.csv` + `results.csv.gz`，再写一份 spec，打包即可在页面上对比、筛选、逐场核对。

直接用浏览器打开 `backtest/index.html` 即可（纯静态、无后端、不写任何配置）。
支持 `?study=<id>`、`?open=<gid>`（自动展开某场）、`?rule=<key>`。

## 页面能做什么

| 区域 | 内容 |
|---|---|
| 方案对比 | 各方案对基准的场均差、95% 区间（带可视化条）、变阵场次、胜/负/平、每次变阵收益、队长变化、DNP 净增、场均实得；可切区间、切基准、按分组筛选、搜索、排序、只看显著、只看配对比较、导出 CSV |
| 逐季与累计 | 关注方案（点 ★）的逐季场均差柱状图 + 区间竖线，以及按比赛日累计的实得分差曲线 |
| 逐场明细 | 某个方案所有变阵场次；可按赛季、结果、排序、对阵/球员搜索；展开看原阵容 vs 变阵后阵容、换下/换上、换人归因、本场各方案差值 |
| 口径与结论 | 专题的数据边界、结论与保留意见 |

左上「导入数据包」或直接把 `.js` / `.json` 拖进页面，可以临时预览一个还没打包进
`bundles/` 的新数据包（只在本会话有效，不写盘）。

## 接入一个新回测（三步）

1. **产出两个标准文件**（列名与 `study_reopt` / `study_roll` 一致即可）

   - `summary.csv`：`period, rule, ref, n, changed, win, loss, mean, lo, hi, perswap, score, bonus, captain, dnp`
     （可选 `tie` 与任意附加列，会原样带到页面）
   - `results.csv.gz`：每场每方案一行，需要 `gid, day, year, cut, game, rule, changed, line, delta,
     base, base_dnp, base_imp, reports, available, score, dnp`；`line` 为 `球员1|…|球员5|队长`。

2. **写 spec**：`backtest/specs/<id>.json`，字段见 `specs/roll.json`

   - `rules`：每个方案的中文名、分组、说明（说明会作为悬停提示）
   - `periods`：区间 key 与中文标签
   - `rule_order`、`primary`（主方案，用于 KPI 与默认逐场筛选）、`detail_rules`（逐场展开时保留完整阵容的方案）
   - `notes` / `conclusion` / `caveats`：口径、结论、保留意见
   - `swaps`：可选，`{"<rule>": "<逐场换人明细.csv>"}`
   - `extra_cols`：附加列的中文名

3. **打包**

   ```bash
   py=study_bounds/.venv/bin/python
   $py tools/backtest_pack.py --study <专题目录> --spec backtest/specs/<id>.json
   ```

   会写出 `backtest/bundles/<id>.js`、更新 `bundles/index.js`，并把 `panel/static` 的
   设计资源同步到 `backtest/assets/`（页面因此可以脱离面板服务独立打开）。

## 已接入

| id | 专题 | 场次 | 说明 |
|---|---|---:|---|
| `roll` | 七季滚动重训 · 校正收益归因 | 5,558 | 逐场向前验证、特征阶梯、过拟合对照、逐场换人归因 |
| `reopt` | 七季整套重解 · 冻结前三季模型 | 6,477 | 固定规则七季全量 + 后四季留出验证 |

## 文件

- `index.html` / `lab.js` / `lab.css`：页面本体（设计语言来自 `assets/style.css`，即面板同款）
- `specs/*.json`：各专题的说明文件
- `bundles/*.js`：打包产物（由 `tools/backtest_pack.py` 生成，不要手改）
- `../tools/backtest_pack.py`：打包工具
