"""把任意回测专题目录打包成「回测工作台」页面可直接读取的数据包。

用法（在仓库根目录）：

    py=study_bounds/.venv/bin/python
    $py tools/backtest_pack.py --study study_roll --spec backtest/specs/roll.json

做的事情：
  1. 读 <study>/summary.csv   -> summary  （各方案 × 各区间的配对统计）
  2. 读 <study>/results.csv.gz -> games    （只保留「至少一个方案改变了阵容」的场次）
                                   series   （逐比赛日的 delta，供累计收益曲线）
  3. 读 spec.swaps 指定的明细表 -> swaps    （逐场换人归因，可选）
  4. 输出 backtest/bundles/<id>.js（window.EVO_BT[id] = {...}）与 bundles/index.js

页面只认这个 schema，所以新回测只要产出 summary.csv + results.csv.gz，
再写一份 spec（规则中文名、分组、周期标签、结论文字），就能直接打开看，
不需要再改页面代码。
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent

# summary.csv 里页面固定识别的列（缺列自动补 None）
CORE_COLS = {
    'n': 'n', 'changed': 'ch', 'win': 'w', 'loss': 'l', 'tie': 't',
    'mean': 'm', 'lo': 'lo', 'hi': 'hi', 'perswap': 'ps', 'score': 'sc',
    'bonus': 'bn', 'captain': 'cp', 'dnp': 'dn',
}
# 各家专题列名略有出入，这里做别名归一
ALIASES = {
    'no_inference': 'no_inf', 'full_reports': 'full_rep', 'full_report': 'full_rep',
}


def r4(v):
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    return round(float(v), 4)


def r2(v):
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    return round(float(v), 2)


def pack_summary(path: Path) -> list[dict]:
    s = pd.read_csv(path)
    rows = []
    for rec in s.to_dict('records'):
        out = {'p': str(rec['period']), 'r': str(rec['rule']), 'f': str(rec['ref'])}
        for src, dst in CORE_COLS.items():
            out[dst] = r4(rec.get(src)) if src in rec else None
        extra = {}
        for k, v in rec.items():
            if k in CORE_COLS or k in ('period', 'rule', 'ref'):
                continue
            if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
                extra[ALIASES.get(k, k)] = r4(v)
        if extra:
            out['x'] = extra
        rows.append(out)
    return rows


def pack_games(path: Path, baseline: str, detail_rules: list[str]) -> tuple[list[dict], dict, dict]:
    d = pd.read_csv(path, dtype={'gid': str})
    d['day'] = d['day'].astype(str)

    games: list[dict] = []
    base_rows = d[d.rule == baseline].set_index('gid')
    total_games = int(base_rows.shape[0])

    for gid, z in d.groupby('gid', sort=False):
        if not (z.changed.fillna(False).astype(bool)).any():
            continue
        b = z[z.rule == baseline]
        if b.empty:
            continue
        b = b.iloc[0]
        entry = {
            'g': gid,
            'd': str(b['day']),
            'y': int(b['year']),
            'm': str(b.get('game') or ''),
            'c': str(b.get('cut') or ''),
            'b': r2(b.get('base')),
            'bd': int(b.get('base_dnp') or 0),
            'bi': int(b.get('base_imp') or 0),
            'rp': int(b.get('reports') or 0),
            'av': int(b.get('available') or 0),
            'lb': str(b.get('line') or ''),
        }
        dl, ln, dn = {}, {}, {}
        for rec in z.to_dict('records'):
            rule = str(rec['rule'])
            if rule == baseline:
                continue
            delta = rec.get('delta')
            if delta is None or (isinstance(delta, float) and math.isnan(delta)):
                continue
            if not bool(rec.get('changed')) and abs(float(delta)) < 1e-9:
                continue
            dl[rule] = r2(delta)
            if rule in detail_rules and bool(rec.get('changed')):
                ln[rule] = str(rec.get('line') or '')
                dn[rule] = int(rec.get('dnp') or 0)
        if not dl:
            continue
        entry['dl'] = dl
        if ln:
            entry['ln'] = ln
            entry['dn'] = dn
        games.append(entry)

    games.sort(key=lambda e: (e['d'], e['g']))

    # 逐比赛日序列：days 全局共享，每个方案只存 sum / n
    days = sorted(d.day.unique())
    day_idx = {x: i for i, x in enumerate(days)}
    series: dict[str, dict] = {}
    for rule, z in d.groupby('rule'):
        if rule == baseline:
            continue
        g = z.groupby('day')['delta'].agg(['sum', 'size'])
        sums = [0.0] * len(days)
        ns = [0] * len(days)
        for day, row in g.iterrows():
            i = day_idx[day]
            sums[i] = round(float(row['sum']), 2)
            ns[i] = int(row['size'])
        series[str(rule)] = {'s': sums, 'n': ns}

    meta_counts = {
        'games_total': total_games,
        'games_changed': len(games),
        'rules_in_results': sorted(d.rule.unique().tolist()),
        'days': days,
    }
    return games, series, meta_counts


def pack_swaps(study: Path, spec: dict) -> dict:
    out = {}
    for rule, fname in (spec.get('swaps') or {}).items():
        path = study / fname
        if not path.is_file():
            print(f'  ! swaps 文件缺失，已跳过：{path}')
            continue
        s = pd.read_csv(path, dtype={'gid': str})
        table = {}
        for rec in s.to_dict('records'):
            row = {}
            for k, v in rec.items():
                if k in ('gid', 'year', 'day'):
                    continue
                if isinstance(v, bool):
                    row[k] = bool(v)
                elif isinstance(v, (int, float)):
                    row[k] = r2(v)
            table[str(rec['gid'])] = row
        out[rule] = table
    return out


def update_index(bundles: Path, entry: dict) -> None:
    idx_path = bundles / 'index.js'
    items: list[dict] = []
    if idx_path.is_file():
        raw = idx_path.read_text(encoding='utf-8')
        m = re.search(r'window\.EVO_BT_INDEX\s*=\s*(\[.*\])\s*;?\s*$', raw, re.S)
        if m:
            try:
                items = json.loads(m.group(1))
            except json.JSONDecodeError:
                items = []
    items = [x for x in items if x.get('id') != entry['id']]
    items.append(entry)
    items.sort(key=lambda x: x.get('order', 999))
    idx_path.write_text(
        'window.EVO_BT_INDEX=' + json.dumps(items, ensure_ascii=False, separators=(',', ':')) + ';\n',
        encoding='utf-8',
    )


def sync_assets() -> None:
    """把面板的设计语言资源同步到 backtest/assets，让工作台脱离面板服务也能独立打开。"""
    import shutil

    src = ROOT / 'panel' / 'static'
    dst = ROOT / 'backtest' / 'assets'
    dst.mkdir(parents=True, exist_ok=True)
    for name in ('style.css', 'logo-mark.png', 'favicon.png'):
        s = src / name
        if s.is_file():
            shutil.copy2(s, dst / name)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--study', required=True, help='回测专题目录，如 study_roll')
    ap.add_argument('--spec', required=True, help='spec JSON，如 backtest/specs/roll.json')
    ap.add_argument('--out', default=None, help='输出 js 路径，默认 backtest/bundles/<id>.js')
    ap.add_argument('--summary', default=None)
    ap.add_argument('--results', default=None)
    args = ap.parse_args()

    sync_assets()

    study = (ROOT / args.study).resolve()
    spec = json.loads(Path(args.spec).read_text(encoding='utf-8'))
    sid = spec['id']
    bundles = ROOT / 'backtest' / 'bundles'
    bundles.mkdir(parents=True, exist_ok=True)
    out = Path(args.out) if args.out else bundles / f'{sid}.js'

    summary_path = Path(args.summary) if args.summary else study / 'summary.csv'
    results_path = Path(args.results) if args.results else study / 'results.csv.gz'
    baseline = spec.get('baseline', 'base')
    detail_rules = spec.get('detail_rules') or [spec.get('primary')]

    print(f'[{sid}] summary <- {summary_path}')
    summary = pack_summary(summary_path)
    print(f'  summary 行数 {len(summary)}')

    print(f'[{sid}] results <- {results_path}')
    games, series, counts = pack_games(results_path, baseline, detail_rules)
    print(f"  场次 {counts['games_total']}，有变阵的场次 {counts['games_changed']}，方案 {len(series)}")

    swaps = pack_swaps(study, spec)
    if swaps:
        print('  swaps: ' + ', '.join(f'{k}={len(v)}' for k, v in swaps.items()))

    # spec 里没写到的方案，自动补一个占位标签，避免页面出现裸 key
    rules = dict(spec.get('rules') or {})
    for r in counts['rules_in_results']:
        rules.setdefault(r, {'label': r, 'group': '未分组', 'desc': ''})
    for r in {row['r'] for row in summary} | {row['f'] for row in summary}:
        rules.setdefault(r, {'label': r, 'group': '未分组', 'desc': ''})

    meta = {
        'id': sid,
        'title': spec['title'],
        'subtitle': spec.get('subtitle', ''),
        'source': spec.get('source_dir', args.study),
        'report': spec.get('report', ''),
        'generated': pd.Timestamp.now().strftime('%Y-%m-%d %H:%M'),
        'baseline': baseline,
        'primary': spec.get('primary'),
        'detail_rules': detail_rules,
        'periods': spec.get('periods') or [],
        'rules': rules,
        'rule_order': spec.get('rule_order') or list(rules),
        'notes': spec.get('notes') or [],
        'conclusion': spec.get('conclusion') or [],
        'caveats': spec.get('caveats') or [],
        'games_total': counts['games_total'],
        'games_changed': counts['games_changed'],
        'days': counts['days'],
        'extra_cols': spec.get('extra_cols') or {},
    }

    payload = {'meta': meta, 'summary': summary, 'games': games, 'series': series, 'swaps': swaps}
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    out.write_text(f'window.EVO_BT=window.EVO_BT||{{}};window.EVO_BT[{json.dumps(sid)}]={text};\n',
                   encoding='utf-8')
    print(f'  写出 {out}  {len(text) / 1e6:.2f} MB')

    update_index(bundles, {
        'id': sid,
        'title': spec['title'],
        'subtitle': spec.get('subtitle', ''),
        'order': spec.get('order', 50),
        'file': out.name,
        'games': counts['games_total'],
        'generated': meta['generated'],
    })
    print(f'  更新 {bundles / "index.js"}')


if __name__ == '__main__':
    main()
