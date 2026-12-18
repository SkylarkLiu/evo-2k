/* Evo-2K 回测工作台
 * 只认 tools/backtest_pack.py 产出的数据包 schema：
 *   window.EVO_BT_INDEX = [{id,title,subtitle,file,...}]
 *   window.EVO_BT[id]   = {meta, summary, games, series, swaps}
 * 新回测只要重新打包即可，不需要改这个文件。
 */
(function () {
  'use strict';

  var COLORS = ['#7aa5ff', '#f6b93b', '#1fd88a', '#ff4d6a', '#b48cff', '#4dd0e1'];
  var PAGE_SIZE = 20;

  var state = {
    index: window.EVO_BT_INDEX || [],
    id: null,
    b: null,
    period: null,
    ref: 'base',
    group: 'all',
    search: '',
    sigOnly: false,
    pairOnly: false,
    extraCols: false,
    sort: { key: 'm', dir: 'desc' },
    focus: [],
    gameRule: null,
    gameSeason: 'all',
    gameResult: 'all',
    gameSearch: '',
    gameSort: 'date_desc',
    page: 1,
    openGid: null
  };

  /* ---------- 小工具 ---------- */
  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function num(v, d) {
    if (v == null || isNaN(v)) return '—';
    return Number(v).toFixed(d == null ? 3 : d);
  }
  function sgn(v, d) {
    if (v == null || isNaN(v)) return '—';
    return (v >= 0 ? '+' : '−') + Math.abs(Number(v)).toFixed(d == null ? 3 : d);
  }
  function cls(v) { return v > 0 ? 'nba-delta-pos' : (v < 0 ? 'nba-delta-neg' : 'muted'); }
  function ruleMeta(key) {
    var m = state.b && state.b.meta.rules[key];
    return m || { label: key, group: '未分组', desc: '' };
  }
  function periodLabel(key) {
    var ps = (state.b && state.b.meta.periods) || [];
    for (var i = 0; i < ps.length; i++) if (ps[i].key === key) return ps[i].label;
    return key;
  }
  function sig(row) {
    if (row.lo == null || row.hi == null) return 0;
    if (row.lo > 0) return 1;
    if (row.hi < 0) return -1;
    return 0;
  }
  function notice(msg, kind) {
    $('notice').innerHTML = msg
      ? '<div class="alert ' + (kind === 'err' ? 'alert-loss' : 'alert-info') + '">' + msg + '</div>'
      : '';
  }

  /* ---------- 载入专题 ---------- */
  function loadScript(src) {
    return new Promise(function (res, rej) {
      var s = document.createElement('script');
      s.src = src;
      s.onload = res;
      s.onerror = function () { rej(new Error('数据包加载失败：' + src)); };
      document.head.appendChild(s);
    });
  }

  function selectStudy(id) {
    var item = state.index.filter(function (x) { return x.id === id; })[0];
    if (!item) { notice('未找到专题 ' + esc(id), 'err'); return; }
    if (window.EVO_BT && window.EVO_BT[id]) { apply(id); return; }
    notice('正在载入数据包 ' + esc(item.file) + ' …');
    loadScript('bundles/' + item.file)
      .then(function () { apply(id); })
      .catch(function (e) { notice(esc(e.message), 'err'); });
  }

  function apply(id) {
    var b = window.EVO_BT[id];
    state.id = id;
    state.b = b;
    state.period = (b.meta.periods[0] || {}).key || null;
    state.ref = b.meta.baseline;
    state.group = 'all';
    state.search = '';
    state.sigOnly = false;
    state.pairOnly = false;
    state.extraCols = false;
    state.sort = { key: 'm', dir: 'desc' };
    state.focus = b.meta.primary ? [b.meta.primary] : [];
    state.gameRule = b.meta.primary;
    state.gameSeason = 'all';
    state.gameResult = 'all';
    state.gameSearch = '';
    state.gameSort = 'date_desc';
    state.page = 1;
    state.openGid = null;
    $('ruleSearch').value = '';
    $('gameSearch').value = '';
    $('sigOnly').checked = false;
    $('pairOnly').checked = false;
    $('extraCols').checked = false;
    var q = location.search.match(/[?&]open=([^&]+)/);
    if (q) {
      var gid = decodeURIComponent(q[1]);
      var gm = b.games.filter(function (x) { return x.g === gid; })[0];
      if (gm) {
        state.openGid = gid;
        if (gm.dl[state.gameRule] == null) {
          var best = null;
          Object.keys(gm.dl).forEach(function (k) {
            if (best == null || Math.abs(gm.dl[k]) > Math.abs(gm.dl[best])) best = k;
          });
          state.gameRule = best;
        }
      }
    }
    var qr = location.search.match(/[?&]rule=([^&]+)/);
    if (qr) { state.gameRule = decodeURIComponent(qr[1]); state.focus = [state.gameRule]; }
    notice('');
    renderAll();
    if (history.replaceState) {
      var keep = '?study=' + encodeURIComponent(id) +
        (state.openGid ? '&open=' + encodeURIComponent(state.openGid) : '');
      history.replaceState(null, '', keep);
    }
  }

  function renderAll() {
    renderSidebar();
    renderHead();
    renderKPIs();
    renderRefSelect();
    renderGroupChips();
    renderSummary();
    renderFocusChips();
    renderSeasonChart();
    renderCumChart();
    renderGameControls();
    renderGames();
    renderNotes();
  }

  /* ---------- 侧栏 / 页头 ---------- */
  function renderSidebar() {
    var html = '<div class="nav-label">回测专题</div>';
    state.index.forEach(function (it) {
      html += '<a href="#" data-study="' + esc(it.id) + '" class="' + (it.id === state.id ? 'active' : '') + '">' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">' +
        '<path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/></svg>' +
        '<span class="nav-text"><span class="nav-en">' + esc(it.id) + '</span>' +
        '<span class="nav-cn">' + esc(it.title) + '</span></span></a>';
    });
    $('studyNav').innerHTML = html;
    Array.prototype.forEach.call($('studyNav').querySelectorAll('a[data-study]'), function (a) {
      a.addEventListener('click', function (e) { e.preventDefault(); selectStudy(a.getAttribute('data-study')); });
    });
  }

  function renderHead() {
    var m = state.b.meta;
    $('studyTitle').firstChild.nodeValue = m.title;
    $('studySub').textContent = m.subtitle || '';
    $('bundleInfo').textContent = '数据包 ' + m.id + ' · ' + m.generated;
    var seg = '';
    m.periods.forEach(function (p) {
      seg += '<a href="#" data-period="' + esc(p.key) + '" class="' + (p.key === state.period ? 'active' : '') + '">' +
        esc(p.label) + '</a>';
    });
    $('periodSeg').innerHTML = seg;
    Array.prototype.forEach.call($('periodSeg').querySelectorAll('a'), function (a) {
      a.addEventListener('click', function (e) {
        e.preventDefault();
        state.period = a.getAttribute('data-period');
        state.page = 1;
        renderHead();
        renderKPIs();
        renderSummary();
      });
    });
    var link = $('reportLink');
    if (m.report) { link.href = '../' + m.report; link.style.display = ''; }
    else { link.style.display = 'none'; }
  }

  /* ---------- KPI ---------- */
  function findRow(period, rule, ref) {
    var rows = state.b.summary;
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].p === period && rows[i].r === rule && rows[i].f === ref) return rows[i];
    }
    return null;
  }

  function renderKPIs() {
    var m = state.b.meta;
    var row = m.primary ? findRow(state.period, m.primary, m.baseline) : null;
    var html = '';
    html += kpi('可评分场次', m.games_total.toLocaleString(),
      '有变阵的场次 ' + m.games_changed.toLocaleString());
    if (row) {
      html += kpi(ruleMeta(m.primary).label + ' 场均差', sgn(row.m),
        '95% 区间 ' + sgn(row.lo) + ' 至 ' + sgn(row.hi), cls(row.m));
      html += kpi('变阵场次', row.ch + ' / ' + row.n,
        row.w + ' 胜 · ' + row.l + ' 负' + (row.t ? ' · ' + row.t + ' 平' : ''));
      html += kpi('每次变阵收益', sgn(row.ps),
        '队长变化 ' + row.cp + ' 次 · DNP 净增 ' + sgn(row.dn, 0), cls(row.ps));
    } else {
      html += kpi('主方案', m.primary || '—', '该区间无结果');
    }
    $('kpiRow').innerHTML = html;
  }

  function kpi(label, val, sub, color) {
    return '<div class="nba-rkpi"><div class="nba-rkpi-lbl">' + esc(label) + '</div>' +
      '<div class="nba-rkpi-val"' + (color ? ' style="color:' + color + ';"' : '') + '>' + esc(val) + '</div>' +
      '<div class="nba-rkpi-sub">' + esc(sub || '') + '</div></div>';
  }

  /* ---------- 方案对比 ---------- */
  function renderRefSelect() {
    var m = state.b.meta;
    var refs = {};
    state.b.summary.forEach(function (r) { refs[r.f] = true; });
    var keys = Object.keys(refs).sort(function (a, b) {
      var ia = m.rule_order.indexOf(a), ib = m.rule_order.indexOf(b);
      return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
    });
    $('refSel').innerHTML = keys.map(function (k) {
      return '<option value="' + esc(k) + '"' + (k === state.ref ? ' selected' : '') + '>基准：' +
        esc(ruleMeta(k).label) + '</option>';
    }).join('');
  }

  function renderGroupChips() {
    var groups = {};
    state.b.summary.forEach(function (r) {
      if (r.p !== state.period) return;
      groups[ruleMeta(r.r).group] = true;
    });
    var keys = Object.keys(groups);
    var html = '<span class="bt-chip' + (state.group === 'all' ? ' on' : '') + '" data-group="all">全部分组</span>';
    keys.forEach(function (g) {
      html += '<span class="bt-chip' + (state.group === g ? ' on' : '') + '" data-group="' + esc(g) + '">' + esc(g) + '</span>';
    });
    $('groupChips').innerHTML = html;
    Array.prototype.forEach.call($('groupChips').querySelectorAll('.bt-chip'), function (c) {
      c.addEventListener('click', function () {
        state.group = c.getAttribute('data-group');
        renderGroupChips();
        renderSummary();
      });
    });
  }

  function currentRows() {
    var m = state.b.meta;
    var rows = state.b.summary.filter(function (r) {
      return r.p === state.period && r.f === state.ref && (!state.pairOnly || r.f !== m.baseline);
    });
    if (state.group !== 'all') {
      rows = rows.filter(function (r) { return ruleMeta(r.r).group === state.group; });
    }
    if (state.search) {
      var q = state.search.toLowerCase();
      rows = rows.filter(function (r) {
        var rm = ruleMeta(r.r);
        return (r.r + ' ' + rm.label + ' ' + rm.group + ' ' + rm.desc).toLowerCase().indexOf(q) >= 0;
      });
    }
    if (state.sigOnly) rows = rows.filter(function (r) { return sig(r) !== 0; });
    var k = state.sort.key, dir = state.sort.dir === 'asc' ? 1 : -1;
    rows.sort(function (a, b) {
      var x = a[k], y = b[k];
      if (k === 'rule') { x = ruleMeta(a.r).label; y = ruleMeta(b.r).label; }
      if (x == null) return 1;
      if (y == null) return -1;
      if (typeof x === 'string') return x.localeCompare(y) * dir;
      return (x - y) * dir;
    });
    return rows;
  }

  function ciBar(row, maxAbs) {
    var W = 132, H = 18, mid = W / 2;
    if (row.lo == null || row.hi == null || !maxAbs) return '<svg width="' + W + '" height="' + H + '"></svg>';
    var sc = function (v) { return mid + (v / maxAbs) * (mid - 4); };
    var s = sig(row);
    var color = s > 0 ? 'var(--win)' : (s < 0 ? 'var(--loss)' : 'var(--muted)');
    var x1 = sc(row.lo), x2 = sc(row.hi), xm = sc(row.m);
    return '<svg width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + ' ' + H + '">' +
      '<line x1="' + mid + '" y1="2" x2="' + mid + '" y2="' + (H - 2) + '" stroke="var(--line-2)" stroke-width="1"/>' +
      '<rect x="' + Math.min(x1, x2) + '" y="6" width="' + Math.max(1.5, Math.abs(x2 - x1)) + '" height="6" rx="3" fill="' + color + '" opacity="0.38"/>' +
      '<line x1="' + xm + '" y1="3" x2="' + xm + '" y2="' + (H - 3) + '" stroke="' + color + '" stroke-width="2.4"/>' +
      '</svg>';
  }

  function renderSummary() {
    var m = state.b.meta;
    var rows = currentRows();
    var maxAbs = 0;
    rows.forEach(function (r) {
      maxAbs = Math.max(maxAbs, Math.abs(r.lo || 0), Math.abs(r.hi || 0), Math.abs(r.m || 0));
    });
    var extraKeys = {};
    rows.forEach(function (r) {
      Object.keys(r.x || {}).forEach(function (k) { if (m.extra_cols && m.extra_cols[k]) extraKeys[k] = true; });
    });
    var extraCols = state.extraCols ? Object.keys(extraKeys) : [];

    var th = '<th style="width:32px;"></th>';
    function head(key, label) {
      var arrow = state.sort.key === key ? '<span class="arrow">' + (state.sort.dir === 'asc' ? '▲' : '▼') + '</span>' : '';
      return '<th class="bt-sortable" data-sort="' + key + '">' + label + arrow + '</th>';
    }
    th += head('rule', '方案') + head('n', '场次') + head('ch', '变阵') +
      '<th>胜 / 负 / 平</th>' + head('m', '场均差') + '<th>95% 区间</th>' +
      head('ps', '每次变阵') + head('cp', '队长变化') + head('dn', 'DNP 净增') + head('sc', '场均实得');
    extraCols.forEach(function (k) { th += '<th>' + esc(m.extra_cols[k]) + '</th>'; });

    var body = '';
    rows.forEach(function (r) {
      var rm = ruleMeta(r.r);
      var s = sig(r);
      var pair = r.f !== m.baseline;
      var starOn = state.focus.indexOf(r.r) >= 0;
      body += '<tr class="bt-row ' + (s > 0 ? 'sig-pos' : (s < 0 ? 'sig-neg' : '')) + '" data-rule="' + esc(r.r) + '">' +
        '<td><button class="bt-star' + (starOn ? ' on' : '') + '" data-star="' + esc(r.r) + '" title="加入 / 移除关注">★</button></td>' +
        '<td title="' + esc(rm.desc) + '"><div class="bt-rule"><span class="bt-rule-name">' + esc(rm.label) + '</span>' +
        '<span class="bt-rule-key">' + esc(r.r) + (pair ? ' − ' + esc(r.f) : '') + '</span>' +
        '<span class="bt-group">' + esc(rm.group) + '</span></div></td>' +
        '<td class="n">' + r.n + '</td>' +
        '<td class="n">' + r.ch + '</td>' +
        '<td class="n" style="font-size:13px;">' + r.w + ' / ' + r.l + ' / ' + (r.t == null ? '—' : r.t) + '</td>' +
        '<td class="n ' + cls(r.m) + '">' + sgn(r.m) + '</td>' +
        '<td><div class="bt-ci">' + ciBar(r, maxAbs) +
        '<span class="bt-ci-num">' + sgn(r.lo, 2) + ' ~ ' + sgn(r.hi, 2) + '</span></div></td>' +
        '<td class="n ' + cls(r.ps) + '">' + sgn(r.ps) + '</td>' +
        '<td class="n">' + (r.cp == null ? '—' : r.cp) + '</td>' +
        '<td class="n">' + (r.dn == null ? '—' : sgn(r.dn, 0)) + '</td>' +
        '<td class="n">' + num(r.sc, 2) + '</td>';
      extraCols.forEach(function (k) {
        var v = (r.x || {})[k];
        body += '<td class="n" style="font-size:13px;">' + (v == null ? '—' : num(v, 2)) + '</td>';
      });
      body += '</tr>';
    });

    if (!rows.length) {
      $('sumWrap').innerHTML = '<div class="bt-empty">该区间与筛选条件下没有结果。</div>';
    } else {
      $('sumWrap').innerHTML = '<table><thead><tr>' + th + '</tr></thead><tbody>' + body + '</tbody></table>';
    }
    $('sumSub').textContent = periodLabel(state.period) + ' · 基准 ' + ruleMeta(state.ref).label;
    $('sumFoot').textContent = '共 ' + rows.length + ' 行。场均差为全部场次（含未变阵）的平均实得分差；' +
      '每次变阵只统计改变阵容的场次；区间不含零才算显著（本页未做多重比较校正）。';

    Array.prototype.forEach.call($('sumWrap').querySelectorAll('th.bt-sortable'), function (t) {
      t.addEventListener('click', function () {
        var k = t.getAttribute('data-sort');
        if (state.sort.key === k) state.sort.dir = state.sort.dir === 'asc' ? 'desc' : 'asc';
        else state.sort = { key: k, dir: k === 'rule' ? 'asc' : 'desc' };
        renderSummary();
      });
    });
    Array.prototype.forEach.call($('sumWrap').querySelectorAll('button.bt-star'), function (b) {
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        toggleFocus(b.getAttribute('data-star'));
      });
    });
    Array.prototype.forEach.call($('sumWrap').querySelectorAll('tr.bt-row'), function (tr) {
      tr.addEventListener('click', function () {
        var rule = tr.getAttribute('data-rule');
        state.gameRule = rule;
        state.page = 1;
        state.openGid = null;
        renderGameControls();
        renderGames();
        $('sec-games').scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
    });
  }

  function toggleFocus(rule) {
    var i = state.focus.indexOf(rule);
    if (i >= 0) state.focus.splice(i, 1);
    else if (state.focus.length < COLORS.length) state.focus.push(rule);
    else { notice('关注方案最多 ' + COLORS.length + ' 个。'); return; }
    renderSummary();
    renderFocusChips();
    renderSeasonChart();
    renderCumChart();
  }

  function renderFocusChips() {
    var html = '';
    state.focus.forEach(function (r, i) {
      html += '<span class="bt-chip on" data-focus="' + esc(r) + '"><span class="dot" style="background:' + COLORS[i] + '"></span>' +
        esc(ruleMeta(r).label) + ' <span style="color:var(--dim)">✕</span></span>';
    });
    if (!state.focus.length) html = '<span class="muted">未选择关注方案。</span>';
    $('focusChips').innerHTML = html;
    Array.prototype.forEach.call($('focusChips').querySelectorAll('.bt-chip'), function (c) {
      c.addEventListener('click', function () { toggleFocus(c.getAttribute('data-focus')); });
    });
  }

  /* ---------- 逐季柱状图 ---------- */
  function renderSeasonChart() {
    var box = $('seasonChart');
    if (!state.focus.length) { box.innerHTML = '<div class="bt-empty">在方案对比表点 ★ 选择关注方案。</div>'; return; }
    var m = state.b.meta;
    var seasons = m.periods.filter(function (p) { return /^\d{4}$/.test(p.key); })
      .map(function (p) { return p.key; }).sort();
    if (!seasons.length) { box.innerHTML = '<div class="bt-empty">该专题没有逐季区间。</div>'; return; }

    var W = 920, H = 300, L = 52, R = 16, T = 14, B = 46;
    var pw = W - L - R, ph = H - T - B;
    var lo = 0, hi = 0;
    var data = state.focus.map(function (rule) {
      return seasons.map(function (s) { return findRow(s, rule, m.baseline); });
    });
    data.forEach(function (arr) {
      arr.forEach(function (r) {
        if (!r) return;
        lo = Math.min(lo, r.lo == null ? r.m : r.lo);
        hi = Math.max(hi, r.hi == null ? r.m : r.hi);
      });
    });
    if (lo === hi) { lo -= 1; hi += 1; }
    var pad = (hi - lo) * 0.08;
    lo -= pad; hi += pad;
    var y = function (v) { return T + ph - (v - lo) / (hi - lo) * ph; };
    var gw = pw / seasons.length;
    var bw = Math.min(28, (gw - 14) / state.focus.length);

    var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet">';
    var ticks = 5;
    for (var i = 0; i <= ticks; i++) {
      var v = lo + (hi - lo) * i / ticks;
      svg += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="var(--line)" stroke-width="1"/>' +
        '<text x="' + (L - 8) + '" y="' + (y(v) + 4) + '" text-anchor="end" font-size="11" fill="var(--muted)">' + v.toFixed(1) + '</text>';
    }
    svg += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(0) + '" y2="' + y(0) + '" stroke="var(--line-2)" stroke-width="1.5"/>';

    seasons.forEach(function (s, si) {
      var cx = L + gw * si + gw / 2;
      state.focus.forEach(function (rule, ri) {
        var r = data[ri][si];
        var x = cx - (state.focus.length * bw) / 2 + ri * bw;
        if (!r) {
          svg += '<text x="' + (x + bw / 2) + '" y="' + (y(0) + 4) + '" text-anchor="middle" font-size="10" fill="var(--dim)">—</text>';
          return;
        }
        var top = y(Math.max(0, r.m)), bot = y(Math.min(0, r.m));
        svg += '<rect x="' + x + '" y="' + top + '" width="' + (bw - 2) + '" height="' + Math.max(1, bot - top) + '" rx="2" fill="' + COLORS[ri] + '" opacity="0.85"/>';
        if (r.lo != null && r.hi != null) {
          var mx = x + (bw - 2) / 2;
          svg += '<line x1="' + mx + '" x2="' + mx + '" y1="' + y(r.lo) + '" y2="' + y(r.hi) + '" stroke="var(--text-2)" stroke-width="1.2"/>' +
            '<line x1="' + (mx - 4) + '" x2="' + (mx + 4) + '" y1="' + y(r.lo) + '" y2="' + y(r.lo) + '" stroke="var(--text-2)" stroke-width="1.2"/>' +
            '<line x1="' + (mx - 4) + '" x2="' + (mx + 4) + '" y1="' + y(r.hi) + '" y2="' + y(r.hi) + '" stroke="var(--text-2)" stroke-width="1.2"/>';
        }
        svg += '<text x="' + (x + (bw - 2) / 2) + '" y="' + (r.m >= 0 ? y(r.m) - 6 : y(r.m) + 14) + '" text-anchor="middle" font-size="10" fill="var(--text-2)">' + sgn(r.m, 2) + '</text>';
      });
      svg += '<text x="' + cx + '" y="' + (H - 18) + '" text-anchor="middle" font-size="11" fill="var(--muted)">' + esc(periodLabel(s)) + '</text>';
      var n = (data[0][si] || {}).n;
      if (n) svg += '<text x="' + cx + '" y="' + (H - 5) + '" text-anchor="middle" font-size="10" fill="var(--dim)">' + n + ' 场</text>';
    });
    svg += '</svg>';
    box.innerHTML = '<div class="bt-chart-title">逐季场均差（对基线）</div>' + svg;
  }

  /* ---------- 累计曲线 ---------- */
  function renderCumChart() {
    var box = $('cumChart');
    var m = state.b.meta;
    var days = m.days || [];
    var series = state.b.series || {};
    var rules = state.focus.filter(function (r) { return series[r]; });
    if (!rules.length || !days.length) { box.innerHTML = ''; return; }

    var W = 920, H = 260, L = 52, R = 92, T = 14, B = 26;
    var pw = W - L - R, ph = H - T - B;
    var lines = rules.map(function (r) {
      var s = series[r].s, cum = [], acc = 0;
      for (var i = 0; i < s.length; i++) { acc += s[i]; cum.push(acc); }
      return { rule: r, cum: cum };
    });
    var lo = 0, hi = 0;
    lines.forEach(function (l) {
      l.cum.forEach(function (v) { lo = Math.min(lo, v); hi = Math.max(hi, v); });
    });
    if (lo === hi) { lo -= 1; hi += 1; }
    var pad = (hi - lo) * 0.06;
    lo -= pad; hi += pad;
    var x = function (i) { return L + (days.length < 2 ? 0 : i / (days.length - 1) * pw); };
    var y = function (v) { return T + ph - (v - lo) / (hi - lo) * ph; };

    var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet">';
    for (var i = 0; i <= 4; i++) {
      var v = lo + (hi - lo) * i / 4;
      svg += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="var(--line)" stroke-width="1"/>' +
        '<text x="' + (L - 8) + '" y="' + (y(v) + 4) + '" text-anchor="end" font-size="11" fill="var(--muted)">' + Math.round(v) + '</text>';
    }
    svg += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(0) + '" y2="' + y(0) + '" stroke="var(--line-2)" stroke-width="1.5"/>';
    lines.forEach(function (l, i) {
      var pts = l.cum.map(function (v, j) { return x(j).toFixed(1) + ',' + y(v).toFixed(1); }).join(' ');
      svg += '<polyline fill="none" stroke="' + COLORS[state.focus.indexOf(l.rule)] + '" stroke-width="1.8" points="' + pts + '"/>';
      var last = l.cum[l.cum.length - 1];
      svg += '<text x="' + (W - R + 8) + '" y="' + (y(last) + 4) + '" font-size="11" fill="' + COLORS[state.focus.indexOf(l.rule)] + '">' +
        sgn(last, 0) + '</text>';
    });
    svg += '<text x="' + L + '" y="' + (H - 8) + '" font-size="11" fill="var(--muted)">' + esc(days[0]) + '</text>' +
      '<text x="' + (W - R) + '" y="' + (H - 8) + '" text-anchor="end" font-size="11" fill="var(--muted)">' + esc(days[days.length - 1]) + '</text>';
    svg += '</svg>';
    box.innerHTML = '<div class="bt-chart-title">累计实得分差（全部场次，含未变阵）</div>' + svg;
  }

  /* ---------- 逐场明细 ---------- */
  function renderGameControls() {
    var m = state.b.meta;
    var present = {};
    state.b.games.forEach(function (g) { Object.keys(g.dl).forEach(function (k) { present[k] = true; }); });
    var keys = Object.keys(present).sort(function (a, b) {
      var ia = m.rule_order.indexOf(a), ib = m.rule_order.indexOf(b);
      return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
    });
    if (!present[state.gameRule]) state.gameRule = m.primary && present[m.primary] ? m.primary : keys[0];
    $('gameRule').innerHTML = keys.map(function (k) {
      return '<option value="' + esc(k) + '"' + (k === state.gameRule ? ' selected' : '') + '>' + esc(ruleMeta(k).label) + '</option>';
    }).join('');

    var years = {};
    state.b.games.forEach(function (g) { years[g.y] = true; });
    var ys = Object.keys(years).sort();
    $('gameSeason').innerHTML = '<option value="all">全部赛季</option>' + ys.map(function (y) {
      return '<option value="' + y + '"' + (String(state.gameSeason) === y ? ' selected' : '') + '>' + (y - 1) + '–' + String(y).slice(2) + '</option>';
    }).join('');
  }

  function gameRows() {
    var rule = state.gameRule;
    var q = state.gameSearch.toLowerCase();
    return state.b.games.filter(function (g) {
      if (g.dl[rule] == null) return false;
      if (state.gameSeason !== 'all' && String(g.y) !== String(state.gameSeason)) return false;
      var d = g.dl[rule];
      if (state.gameResult === 'win' && !(d > 0)) return false;
      if (state.gameResult === 'loss' && !(d < 0)) return false;
      if (state.gameResult === 'big' && Math.abs(d) < 20) return false;
      if (q) {
        var hay = (g.m + ' ' + g.g + ' ' + g.lb + ' ' + ((g.ln || {})[rule] || '')).toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      return true;
    });
    var key = state.gameSort;
    rows.sort(function (a, b) {
      var da = a.dl[rule], db2 = b.dl[rule];
      if (key === 'abs_desc') return Math.abs(db2) - Math.abs(da);
      if (key === 'delta_desc') return db2 - da;
      if (key === 'delta_asc') return da - db2;
      return a.d < b.d ? 1 : (a.d > b.d ? -1 : 0);
    });
    return rows;
  }

  function lineupHTML(line, baseSet) {
    var parts = String(line || '').split('|');
    var players = parts.slice(0, 5), cap = parts[5];
    return '<div class="bt-line">' + players.map(function (p) {
      var c = '';
      if (baseSet) c = baseSet.indexOf(p) < 0 ? ' class="add"' : '';
      return '<span' + c + '>' + esc(p) + '</span>';
    }).join(' · ') + (cap ? ' <span class="cap">★' + esc(cap) + '</span>' : '') + '</div>';
  }

  function renderGames() {
    var rows = gameRows();
    var total = rows.length;
    var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    if (state.openGid) {
      var oi = -1;
      for (var k = 0; k < rows.length; k++) if (rows[k].g === state.openGid) { oi = k; break; }
      if (oi >= 0) state.page = Math.floor(oi / PAGE_SIZE) + 1;
    }
    if (state.page > pages) state.page = pages;
    var slice = rows.slice((state.page - 1) * PAGE_SIZE, state.page * PAGE_SIZE);
    var rule = state.gameRule;

    $('gameSub').textContent = ruleMeta(rule).label + ' · 共 ' + total + ' 场变阵';
    if (!slice.length) {
      $('gameWrap').innerHTML = '<div class="bt-empty">没有符合筛选条件的变阵场次。</div>';
      $('gamePager').innerHTML = '';
      return;
    }

    var body = '';
    slice.forEach(function (g) {
      var d = g.dl[rule];
      var open = state.openGid === g.g;
      body += '<tr class="bt-row" data-gid="' + esc(g.g) + '">' +
        '<td class="muted">' + esc(g.d) + '</td>' +
        '<td><strong>' + esc(g.m) + '</strong></td>' +
        '<td class="n">' + num(g.b, 2) + '</td>' +
        '<td class="n">' + num(g.b + d, 2) + '</td>' +
        '<td class="n ' + cls(d) + '">' + sgn(d, 2) + '</td>' +
        '<td class="n">' + g.bd + (g.dn && g.dn[rule] != null ? ' → ' + g.dn[rule] : '') + '</td>' +
        '<td><span class="badge ' + (d > 0 ? 'badge-win' : (d < 0 ? 'badge-loss' : 'badge-neutral')) + '">' +
        (d > 0 ? '更赚' : (d < 0 ? '更亏' : '持平')) + '</span></td>' +
        '<td class="muted">' + (open ? '收起 ▲' : '展开 ▼') + '</td></tr>';
      if (open) body += detailRow(g, rule);
    });

    $('gameWrap').innerHTML = '<table><thead><tr>' +
      '<th>比赛日</th><th>对阵</th><th>基线实得</th><th>变阵后</th><th>差值</th><th>未上场人数</th><th>结果</th><th></th>' +
      '</tr></thead><tbody>' + body + '</tbody></table>';

    Array.prototype.forEach.call($('gameWrap').querySelectorAll('tr.bt-row'), function (tr) {
      tr.addEventListener('click', function () {
        var gid = tr.getAttribute('data-gid');
        state.openGid = state.openGid === gid ? null : gid;
        renderGames();
      });
    });

    $('gamePager').innerHTML =
      '<button class="btn btn-sm" id="pgPrev"' + (state.page <= 1 ? ' disabled' : '') + '>上一页</button>' +
      '<span>第 ' + state.page + ' / ' + pages + ' 页 · 每页 ' + PAGE_SIZE + ' 场</span>' +
      '<button class="btn btn-sm" id="pgNext"' + (state.page >= pages ? ' disabled' : '') + '>下一页</button>';
    var prev = $('pgPrev'), next = $('pgNext');
    if (prev) prev.addEventListener('click', function () { if (state.page > 1) { state.page--; renderGames(); } });
    if (next) next.addEventListener('click', function () { if (state.page < pages) { state.page++; renderGames(); } });
  }

  function detailRow(g, rule) {
    var baseParts = String(g.lb || '').split('|');
    var baseSet = baseParts.slice(0, 5);
    var newLine = (g.ln || {})[rule];
    var dropped = [], added = [];
    if (newLine) {
      var newSet = newLine.split('|').slice(0, 5);
      dropped = baseSet.filter(function (p) { return newSet.indexOf(p) < 0; });
      added = newSet.filter(function (p) { return baseSet.indexOf(p) < 0; });
    }
    var d = g.dl[rule];

    var html = '<tr class="bt-detail"><td colspan="8"><div class="bt-detail-grid">';

    html += '<div class="bt-box"><h4>原阵容（基线）</h4>' + lineupHTML(g.lb) +
      kv('基线实得', num(g.b, 2)) + kv('未上场人数', g.bd) + kv('缺行补零', g.bi) +
      kv('有赛前报告的队', g.rp + ' / 2') + kv('新增可行底薪', g.av) +
      '<div class="muted" style="margin-top:6px;">截止 ' + esc(g.c) + '</div></div>';

    html += '<div class="bt-box"><h4>变阵后（' + esc(ruleMeta(rule).label) + '）</h4>' +
      (newLine ? lineupHTML(newLine, baseSet) : '<div class="muted">该方案未改变阵容，仅队长或数值变化。</div>') +
      kv('变阵后实得', num(g.b + d, 2)) + kv('差值', sgn(d, 2)) +
      kv('换下', dropped.join('、') || '—') + kv('换上', added.join('、') || '—') +
      kv('队长是否变化', baseParts[5] && newLine && newLine.split('|')[5] !== baseParts[5] ? '是' : '否') +
      '</div>';

    var sw = (state.b.swaps || {})[rule];
    if (sw && sw[g.g]) {
      var s = sw[g.g];
      html += '<div class="bt-box"><h4>换人归因</h4>' +
        kv('换下 / 换上人数', s.n_drop + ' / ' + s.n_add) +
        kv('换下者 预测 → 实际', num(s.drop_pred, 1) + ' → ' + num(s.drop_actual, 1)) +
        kv('换上者 预测 → 实际', num(s.add_pred, 1) + ' → ' + num(s.add_actual, 1)) +
        kv('换下者 校正量', sgn(s.drop_corr, 2)) + kv('换上者 校正量', sgn(s.add_corr, 2)) +
        kv('换下者被高估人数', s.drop_over || 0) +
        kv('换上者被低估人数', s.add_under || 0) +
        kv('换下 / 换上 未上场', (s.drop_dnp || 0) + ' / ' + (s.add_dnp || 0)) +
        kv('基础分差（不含队长加成）', sgn(s.gain, 2)) + '</div>';
    }

    var others = Object.keys(g.dl).map(function (k) { return { k: k, v: g.dl[k] }; })
      .sort(function (a, b) { return Math.abs(b.v) - Math.abs(a.v); }).slice(0, 10);
    html += '<div class="bt-box"><h4>本场各方案差值</h4>' + others.map(function (o) {
      return '<div class="bt-kv"><span>' + esc(ruleMeta(o.k).label) + '</span><span class="' + cls(o.v) + '">' + sgn(o.v, 2) + '</span></div>';
    }).join('') + '</div>';

    html += '</div></td></tr>';
    return html;
  }

  function kv(k, v) {
    return '<div class="bt-kv"><span>' + esc(k) + '</span><span>' + esc(v) + '</span></div>';
  }

  /* ---------- 口径与结论 ---------- */
  function renderNotes() {
    var m = state.b.meta;
    function box(title, items, empty) {
      if (!items || !items.length) return '';
      return '<div class="bt-box"><h4>' + esc(title) + '</h4><ul>' +
        items.map(function (t) { return '<li>' + esc(t) + '</li>'; }).join('') + '</ul></div>';
    }
    $('notesWrap').innerHTML =
      box('数据边界与口径', m.notes) + box('结论', m.conclusion) + box('保留意见', m.caveats) +
      '<div class="bt-box"><h4>数据包</h4><ul>' +
      '<li>来源目录：' + esc(m.source) + '</li>' +
      '<li>可评分场次 ' + m.games_total + '，有变阵的场次 ' + m.games_changed + '</li>' +
      '<li>方案数 ' + Object.keys(m.rules).length + '，比赛日 ' + (m.days || []).length + ' 天</li>' +
      '<li>生成时间 ' + esc(m.generated) + '</li></ul></div>';
  }

  /* ---------- 导入 / 导出 ---------- */
  function importBundle(text, name) {
    var obj = null;
    try { obj = JSON.parse(text); } catch (e) {
      var i = text.indexOf('{'), j = text.lastIndexOf('}');
      if (i >= 0 && j > i) {
        try { obj = JSON.parse(text.slice(i, j + 1)); } catch (e2) { obj = null; }
      }
    }
    if (!obj || !obj.meta || !obj.summary) { notice('无法识别数据包：' + esc(name), 'err'); return; }
    var id = obj.meta.id || name.replace(/\.(js|json)$/, '');
    window.EVO_BT = window.EVO_BT || {};
    window.EVO_BT[id] = obj;
    var exists = state.index.some(function (x) { return x.id === id; });
    if (!exists) {
      state.index.push({ id: id, title: obj.meta.title, subtitle: obj.meta.subtitle, file: '', games: obj.meta.games_total, generated: obj.meta.generated });
    }
    apply(id);
    notice('已载入本地数据包 ' + esc(name) + '（仅本次会话有效，未写入 bundles/）。');
  }

  function exportCSV() {
    var rows = currentRows();
    var m = state.b.meta;
    var head = ['方案', 'key', '基准', '区间', '场次', '变阵', '胜', '负', '平', '场均差', '区间下界', '区间上界',
      '每次变阵', '队长变化', 'DNP净增', '场均实得'];
    var lines = [head.join(',')];
    rows.forEach(function (r) {
      lines.push([ruleMeta(r.r).label, r.r, r.f, periodLabel(r.p), r.n, r.ch, r.w, r.l, r.t, r.m, r.lo, r.hi,
        r.ps, r.cp, r.dn, r.sc].map(function (v) {
          var s = v == null ? '' : String(v);
          return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
        }).join(','));
    });
    var blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'evo2k-backtest-' + m.id + '-' + state.period + '.csv';
    a.click();
  }

  /* ---------- 事件绑定 ---------- */
  function bind() {
    $('themeToggle').addEventListener('click', function () {
      var next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('evo2k-theme', next);
    });
    $('refSel').addEventListener('change', function () { state.ref = $('refSel').value; renderSummary(); });
    $('sigOnly').addEventListener('change', function () { state.sigOnly = $('sigOnly').checked; renderSummary(); });
    $('pairOnly').addEventListener('change', function () { state.pairOnly = $('pairOnly').checked; renderSummary(); });
    $('extraCols').addEventListener('change', function () { state.extraCols = $('extraCols').checked; renderSummary(); });
    $('ruleSearch').addEventListener('input', function () { state.search = $('ruleSearch').value.trim(); renderSummary(); });
    $('focusClear').addEventListener('click', function () {
      state.focus = [];
      renderSummary(); renderFocusChips(); renderSeasonChart(); renderCumChart();
    });
    $('gameRule').addEventListener('change', function () {
      state.gameRule = $('gameRule').value; state.page = 1; state.openGid = null; renderGames();
    });
    $('gameSeason').addEventListener('change', function () {
      state.gameSeason = $('gameSeason').value; state.page = 1; state.openGid = null; renderGames();
    });
    $('gameResult').addEventListener('change', function () {
      state.gameResult = $('gameResult').value; state.page = 1; state.openGid = null; renderGames();
    });
    $('gameSort').addEventListener('change', function () {
      state.gameSort = $('gameSort').value; state.page = 1; state.openGid = null; renderGames();
    });
    $('gameSearch').addEventListener('input', function () {
      state.gameSearch = $('gameSearch').value.trim(); state.page = 1; state.openGid = null; renderGames();
    });
    $('exportBtn').addEventListener('click', exportCSV);
    $('importFile').addEventListener('change', function (e) {
      var f = e.target.files[0];
      if (!f) return;
      var rd = new FileReader();
      rd.onload = function () { importBundle(String(rd.result), f.name); };
      rd.readAsText(f);
      e.target.value = '';
    });
    window.addEventListener('dragover', function (e) { e.preventDefault(); });
    window.addEventListener('drop', function (e) {
      e.preventDefault();
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (!f) return;
      var rd = new FileReader();
      rd.onload = function () { importBundle(String(rd.result), f.name); };
      rd.readAsText(f);
    });
  }

  /* ---------- 启动 ---------- */
  bind();
  var want = (location.search.match(/[?&]study=([^&]+)/) || [])[1];
  var first = state.index[0] ? state.index[0].id : null;
  if (want) selectStudy(decodeURIComponent(want));
  else if (first) selectStudy(first);
  else notice('bundles/index.js 里没有专题，请先运行 tools/backtest_pack.py。', 'err');
})();
