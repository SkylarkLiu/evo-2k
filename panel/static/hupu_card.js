function copyHupuPost(btn) {
  var target = btn.dataset.copyTarget && document.getElementById(btn.dataset.copyTarget);
  var text = target ? target.textContent : btn.getAttribute('data-copy-text') || '';
  if (!text) return;
  function markCopied() {
    var orig = btn.getAttribute('data-orig-label') || btn.textContent;
    btn.setAttribute('data-orig-label', orig);
    btn.textContent = '✓ 已复制发帖文案';
    btn.classList.add('copied');
    setTimeout(function () {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 2000);
  }
  function fallback() {
    if (fallbackCopy(text, markCopied)) return;
    if (!target) return;
    var dialog = target.closest('dialog');
    if (!dialog.open) dialog.showModal();
    target.hidden = false;
    dialog.addEventListener("close", () => { target.hidden = true; }, {once:true});
    window.getSelection().selectAllChildren(target);
    alert('浏览器未允许复制，已选中全文，请按 Ctrl+C 或 ⌘C。');
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(markCopied).catch(function () {
      fallback();
    });
  } else {
    fallback();
  }
}

function fallbackCopy(text, cb) {
  var ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  (document.querySelector('dialog[open]') || document.body).appendChild(ta);
  ta.select();
  var copied = false;
  try { copied = document.execCommand('copy'); } catch (e) {}
  ta.remove();
  if (copied && cb) cb();
  return copied;
}

function _loadImgSafe(src) {
  return new Promise(function (resolve) {
    if (!src) { resolve(null); return; }
    var img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = function () { resolve(img); };
    img.onerror = function () { resolve(null); };
    img.src = src;
  });
}

function _roundRectPath(ctx, x, y, w, h, r) {
  var rr = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rr, y);
  ctx.arcTo(x + w, y, x + w, y + h, rr);
  ctx.arcTo(x + w, y + h, x, y + h, rr);
  ctx.arcTo(x, y + h, x, y, rr);
  ctx.arcTo(x, y, x + w, y, rr);
  ctx.closePath();
}

function _wrapCnLines(ctx, text, maxW, maxLines) {
  var out = [];
  var paras = String(text || '').split(/\n+/);
  for (var p = 0; p < paras.length; p++) {
    var line = '';
    var chars = Array.from(paras[p].trim());
    if (!chars.length) continue;
    for (var i = 0; i < chars.length; i++) {
      var test = line + chars[i];
      if (ctx.measureText(test).width > maxW && line) {
        out.push(line);
        line = chars[i];
        if (maxLines && out.length >= maxLines) {
          out[out.length - 1] = out[out.length - 1].slice(0, -1) + '…';
          return out;
        }
      } else {
        line = test;
      }
    }
    if (line) {
      out.push(line);
      if (maxLines && out.length >= maxLines) return out;
    }
  }
  return out;
}

var HUPU_TEAM_COLORS = {
  '老鹰': '#E03A3E', '凯尔特人': '#007A33', '篮网': '#5a5a5a', '黄蜂': '#00788C', '公牛': '#CE1141',
  '骑士': '#860038', '独行侠': '#0064B1', '小牛': '#0064B1', '掘金': '#1D428A', '活塞': '#C8102E',
  '勇士': '#1D428A', '火箭': '#CE1141', '步行者': '#0A3A7A', '快船': '#C8102E', '湖人': '#552583',
  '灰熊': '#5D76A9', '热火': '#98002E', '雄鹿': '#00471B', '森林狼': '#236192', '鹈鹕': '#1B3A66',
  '尼克斯': '#F58426', '雷霆': '#007AC1', '魔术': '#0077C0', '76人': '#006BB6', '太阳': '#E56020',
  '开拓者': '#E03A3E', '国王': '#5A2D81', '马刺': '#7b8088', '猛龙': '#CE1141', '爵士': '#1B3A66',
  '奇才': '#0B2E5C'
};

function _teamColor(cn) { return HUPU_TEAM_COLORS[cn] || '#3b4a63'; }

function _hexA(hex, a) {
  var h = String(hex || '#3b4a63').replace('#', '');
  var r = parseInt(h.substr(0, 2), 16), g = parseInt(h.substr(2, 2), 16), b = parseInt(h.substr(4, 2), 16);
  return 'rgba(' + r + ',' + g + ',' + b + ',' + a + ')';
}

function _fitText(ctx, text, maxW) {
  text = String(text || '');
  if (ctx.measureText(text).width <= maxW) return text;
  while (text.length > 1 && ctx.measureText(text + '…').width > maxW) text = text.slice(0, -1);
  return text + '…';
}

function _setSpacing(ctx, px) {
  if ('letterSpacing' in ctx) ctx.letterSpacing = px + 'px';
}

function _layoutReason(ctx, reason, maxW, FONT) {
  var out = [];
  var NO_LINE_START = /^[，。、；：）》】」！？,.]/;
  String(reason || '').split(/\n+/).forEach(function (raw) {
    var t = raw.trim();
    if (!t) return;
    var bullet = false;
    if (/^[•·\-\*]/.test(t)) { bullet = true; t = t.replace(/^[•·\-\*]\s*/, ''); }
    var head = '', body = t;
    var ci = t.indexOf('：');
    if (ci > 0 && ci <= 10) { head = t.slice(0, ci + 1); body = t.slice(ci + 1).trim(); }
    ctx.font = '700 15px ' + FONT;
    var hw = head ? ctx.measureText(head).width + 6 : 0;
    ctx.font = '400 15px ' + FONT;
    // 保持连续数字/小数/千分位（如 98,400 / 78.75 / ×1.5）不断行
    var tokens = body.match(/[0-9A-Za-z×+%-]+(?:[.,\/][0-9A-Za-z%]+)*|./g) || [];
    var line = '', first = true, avail = maxW - hw;
    for (var i = 0; i < tokens.length; i++) {
      var tok = tokens[i];
      var test = line + tok;
      if (ctx.measureText(test).width > avail && line && !NO_LINE_START.test(tok)) {
        out.push({ bullet: first && bullet, head: first ? head : '', hw: first ? hw : 0, text: line.trimEnd() });
        first = false; line = tok.trimStart(); avail = maxW;
      } else {
        line = test;
      }
    }
    if (line) {
      out.push({ bullet: first && bullet, head: first ? head : '', hw: first ? hw : 0, text: line.trimEnd() });
    }
  });
  return out;
}

async function renderHupuCardBlob(data, scale = 2, mime = "image/png", runtime) {
  const makeCanvas = runtime ? runtime.createCanvas : () => document.createElement("canvas");
  const loadAsset = runtime ? runtime.loadImage : _loadImgSafe;
  var FONT = '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, sans-serif';
  var NUM = '"DIN Alternate", "SF Pro Display", "Helvetica Neue", Arial, sans-serif';
  var W = 1200, PAD = 36, GAP = 14;
  var slots = data.slots || [];
  var CW = Math.floor((W - PAD * 2 - GAP * 4) / 5);
  var CH = 436, PH = 172;
  var BANNER_H = 118;
  var HAS_CTX = !!(data.away_ctx || data.home_ctx);
  var CTX_H = HAS_CTX ? 38 : 0;
  var META_H = 92;

  var measure = makeCanvas(1, 1).getContext('2d');
  var RX = PAD + 30, RW = W - PAD * 2 - 60;
  var reasonLines = data.reason ? _layoutReason(measure, data.reason, RW - 16, FONT) : [];
  if (reasonLines.length > 13) {
    reasonLines = reasonLines.slice(0, 13);
    reasonLines[12].text = reasonLines[12].text.slice(0, -1) + '…';
  }
  var REASON_H = reasonLines.length ? 64 + reasonLines.length * 27 + 12 : 0;
  var FOOT_H = 68;

  var yBanner = PAD;
  var yCtx = yBanner + BANNER_H + (HAS_CTX ? 10 : 0);
  var yMeta = yCtx + CTX_H + 14;
  var yCards = yMeta + META_H + 16;
  var yReason = yCards + CH + 18;
  var H = yReason + (REASON_H ? REASON_H + 18 : 0) + FOOT_H;

  var loadedAssets = await Promise.all(
    slots.map(function (s) { return loadAsset(s.headshot); }).concat([loadAsset('/static/logo-mark.png')])
  );
  var imgs = loadedAssets.slice(0, slots.length);
  var logoImg = loadedAssets[slots.length];

  var DPR = scale;
  var canvas = makeCanvas(W * DPR, H * DPR);
  if (!runtime) { canvas.width = W * DPR; canvas.height = H * DPR; }
  var ctx = canvas.getContext('2d');
  ctx.scale(DPR, DPR);
  ctx.textBaseline = 'alphabetic';

  var awayC = _teamColor(data.away), homeC = _teamColor(data.home);

  // ---------- 背景：深色底 + 两队主色光晕 + 细网格 ----------
  ctx.fillStyle = '#080b11';
  ctx.fillRect(0, 0, W, H);
  [[0, 0, awayC], [W, 0, homeC]].forEach(function (g) {
    var rg = ctx.createRadialGradient(g[0], g[1], 0, g[0], g[1], 760);
    rg.addColorStop(0, _hexA(g[2], 0.30));
    rg.addColorStop(1, _hexA(g[2], 0));
    ctx.fillStyle = rg;
    ctx.fillRect(0, 0, W, H);
  });
  ctx.strokeStyle = 'rgba(255,255,255,0.022)';
  ctx.lineWidth = 1;
  for (var gx = 0; gx <= W; gx += 48) { ctx.beginPath(); ctx.moveTo(gx + 0.5, 0); ctx.lineTo(gx + 0.5, H); ctx.stroke(); }
  for (var gy = 0; gy <= H; gy += 48) { ctx.beginPath(); ctx.moveTo(0, gy + 0.5); ctx.lineTo(W, gy + 0.5); ctx.stroke(); }

  // ---------- 对阵横幅 ----------
  var bx = PAD, bw = W - PAD * 2;
  ctx.save();
  _roundRectPath(ctx, bx, yBanner, bw, BANNER_H, 18);
  ctx.clip();
  ctx.fillStyle = '#0c1018';
  ctx.fillRect(bx, yBanner, bw, BANNER_H);
  var bg = ctx.createLinearGradient(bx, 0, bx + bw, 0);
  bg.addColorStop(0, _hexA(awayC, 0.95));
  bg.addColorStop(0.40, _hexA(awayC, 0.22));
  bg.addColorStop(0.5, 'rgba(0,0,0,0.0)');
  bg.addColorStop(0.60, _hexA(homeC, 0.22));
  bg.addColorStop(1, _hexA(homeC, 0.95));
  ctx.fillStyle = bg;
  ctx.fillRect(bx, yBanner, bw, BANNER_H);
  var gloss = ctx.createLinearGradient(0, yBanner, 0, yBanner + BANNER_H);
  gloss.addColorStop(0, 'rgba(255,255,255,0.10)');
  gloss.addColorStop(0.5, 'rgba(255,255,255,0.0)');
  ctx.fillStyle = gloss;
  ctx.fillRect(bx, yBanner, bw, BANNER_H);
  // 中央时间块
  var cbw = 190, cbx = W / 2 - cbw / 2;
  ctx.fillStyle = 'rgba(5,7,11,0.92)';
  ctx.fillRect(cbx, yBanner, cbw, BANNER_H);
  ctx.restore();
  _roundRectPath(ctx, bx, yBanner, bw, BANNER_H, 18);
  ctx.strokeStyle = 'rgba(255,255,255,0.10)';
  ctx.lineWidth = 1;
  ctx.stroke();

  var tParts = String(data.time || '').split(' ');
  var dPart = tParts.length > 1 ? tParts[0] : '';
  var hPart = tParts.length > 1 ? tParts[1] : (tParts[0] || '');
  ctx.textAlign = 'center';
  ctx.font = '700 40px ' + NUM;
  ctx.fillStyle = '#f6b93b';
  ctx.fillText(hPart || 'VS', W / 2, yBanner + 66);
  ctx.font = '500 13px ' + FONT;
  ctx.fillStyle = 'rgba(226,232,240,0.62)';
  ctx.fillText(data.center_sub || (dPart ? (dPart.replace('-', '/') + ' · 北京时间') : '今日NBA'), W / 2, yBanner + 92);

  if (data.away && data.home) {
    ctx.textAlign = 'left';
    _setSpacing(ctx, 3);
    ctx.font = '600 12px ' + FONT;
    ctx.fillStyle = 'rgba(255,255,255,0.72)';
    ctx.fillText('AWAY · 客队', bx + 30, yBanner + 42);
    _setSpacing(ctx, 0);
    ctx.font = 'italic 900 46px ' + FONT;
    ctx.fillStyle = '#ffffff';
    ctx.fillText(data.away, bx + 28, yBanner + 94);

    ctx.textAlign = 'right';
    _setSpacing(ctx, 3);
    ctx.font = '600 12px ' + FONT;
    ctx.fillStyle = 'rgba(255,255,255,0.72)';
    ctx.fillText('HOME · 主队', bx + bw - 30, yBanner + 42);
    _setSpacing(ctx, 0);
    ctx.font = 'italic 900 46px ' + FONT;
    ctx.fillStyle = '#ffffff';
    ctx.fillText(data.home, bx + bw - 28, yBanner + 94);
  } else {
    ctx.textAlign = 'left';
    ctx.font = 'italic 900 38px ' + FONT;
    ctx.fillStyle = '#ffffff';
    ctx.fillText(data.matchup || '今日NBA', bx + 28, yBanner + 76);
  }
  ctx.textAlign = 'left';

  // ---------- 球队赛季战绩与攻防数据条 ----------
  if (HAS_CTX) {
    _roundRectPath(ctx, PAD, yCtx, bw, CTX_H, 10);
    ctx.fillStyle = 'rgba(255,255,255,0.03)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(255,255,255,0.06)';
    ctx.stroke();
    ctx.font = '500 13px ' + FONT;
    if (data.away_ctx) {
      ctx.textAlign = 'left';
      ctx.fillStyle = 'rgba(226,232,240,0.84)';
      ctx.fillText(_fitText(ctx, data.away_ctx, bw / 2 - 28), PAD + 18, yCtx + 24);
    }
    if (data.home_ctx) {
      ctx.textAlign = 'right';
      ctx.fillStyle = 'rgba(226,232,240,0.84)';
      ctx.fillText(_fitText(ctx, data.home_ctx, bw / 2 - 28), PAD + bw - 18, yCtx + 24);
    }
    ctx.textAlign = 'left';
  }

  // ---------- 概览条：策略 / 队长 / 备选 / 风险提示 / 总战力 / 总工资 ----------
  _roundRectPath(ctx, PAD, yMeta, bw, META_H, 16);
  ctx.fillStyle = 'rgba(255,255,255,0.035)';
  ctx.fill();
  ctx.strokeStyle = 'rgba(255,255,255,0.07)';
  ctx.stroke();

  var mx = PAD + 22, mcy = yMeta + META_H / 2;
  ctx.font = '800 14px ' + FONT;
  var lbl = data.label || '推荐阵容';
  var lw = ctx.measureText(lbl).width + 24;
  _roundRectPath(ctx, mx, yMeta + 15, lw, 28, 8);
  var lg = ctx.createLinearGradient(mx, 0, mx + lw, 0);
  lg.addColorStop(0, '#fcd34d');
  lg.addColorStop(1, '#f59e0b');
  ctx.fillStyle = lg;
  ctx.fill();
  ctx.fillStyle = '#1a1205';
  ctx.fillText(lbl, mx + 12, yMeta + 34);

  // 左上行：队长 + 位置加成
  var cx0 = mx + lw + 16;
  var row1Y = yMeta + 35;
  ctx.font = '500 13px ' + FONT;
  ctx.fillStyle = 'rgba(203,213,225,0.72)';
  ctx.fillText('队长', cx0, row1Y);
  var capLabelW = ctx.measureText('队长').width + 8;
  ctx.font = '800 19px ' + FONT;
  ctx.fillStyle = '#f6b93b';
  var capName = data.captain || '';
  ctx.fillText(capName, cx0 + capLabelW, row1Y + 1);
  var capNameW = ctx.measureText(capName).width;
  ctx.font = '500 13px ' + FONT;
  ctx.fillStyle = 'rgba(203,213,225,0.78)';
  var captainBonus = data.captain_bonus == null ? '' : String(data.captain_bonus);
  var captainLine = '  ' + (data.captain_slot || '') + ' · ×1.5';
  if (captainBonus) captainLine += ' 加成 ' + (/^[+-]/.test(captainBonus) ? '' : '+') + captainBonus;
  if (capName) ctx.fillText(captainLine, cx0 + capLabelW + capNameW, row1Y);

  // 左下行：备选队长 + 策略备注 + GTD 风险提示条
  var subX = mx, row2Y = yMeta + 70;
  var maxSubX = PAD + bw - 480;
  if (data.backup) {
    ctx.font = '500 12.5px ' + FONT;
    ctx.fillStyle = 'rgba(148,163,184,0.92)';
    var bkTxt = '备选队长 · ' + data.backup;
    ctx.fillText(bkTxt, subX, row2Y);
    subX += ctx.measureText(bkTxt).width + 14;
  }
  if (data.strategy_note && subX < maxSubX - 80) {
    ctx.font = '600 11.5px ' + FONT;
    var snTxt = _fitText(ctx, data.strategy_note, maxSubX - subX - 24);
    var snW = ctx.measureText(snTxt).width + 16;
    _roundRectPath(ctx, subX, row2Y - 15, snW, 22, 6);
    ctx.fillStyle = 'rgba(59,130,246,0.16)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(96,165,250,0.45)';
    ctx.stroke();
    ctx.fillStyle = '#93c5fd';
    ctx.fillText(snTxt, subX + 8, row2Y);
    subX += snW + 10;
  }
  var riskList = data.risk_notes || [];
  if (riskList.length && subX < maxSubX - 60) {
    ctx.font = '600 11.5px ' + FONT;
    var rkTxt = _fitText(ctx, '⚠ ' + riskList.join(' / '), maxSubX - subX - 18);
    var rkW = ctx.measureText(rkTxt).width + 16;
    _roundRectPath(ctx, subX, row2Y - 15, rkW, 22, 6);
    ctx.fillStyle = 'rgba(245,158,11,0.14)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(251,191,36,0.48)';
    ctx.stroke();
    ctx.fillStyle = '#fcd34d';
    ctx.fillText(rkTxt, subX + 8, row2Y);
  } else if (!data.has_questionable && subX < maxSubX - 90) {
    ctx.font = '600 11.5px ' + FONT;
    var okTxt = data.ok_badge || '✓ 全员健康 · 无成疑标记';
    var okW = ctx.measureText(okTxt).width + 16;
    _roundRectPath(ctx, subX, row2Y - 15, okW, 22, 6);
    ctx.fillStyle = 'rgba(16,185,129,0.14)';
    ctx.fill();
    ctx.strokeStyle = 'rgba(52,211,153,0.45)';
    ctx.stroke();
    ctx.fillStyle = '#6ee7b7';
    ctx.fillText(okTxt, subX + 8, row2Y);
  }

  // 右侧：总战力（最右）+ 总工资
  var rx = PAD + bw - 26;
  ctx.textAlign = 'right';
  ctx.font = '700 44px ' + NUM;
  var pg = ctx.createLinearGradient(rx - 160, 0, rx, 0);
  pg.addColorStop(0, '#ff8a9b');
  pg.addColorStop(1, '#ff4d6a');
  ctx.fillStyle = pg;
  var pwrText = String(data.total_power || '0.00');
  ctx.fillText(pwrText, rx, mcy + 16);
  var pwrW = ctx.measureText(pwrText).width;
  var pwrLabel = data.power_label || '预计总战力';
  ctx.font = '600 12px ' + FONT;
  ctx.fillStyle = 'rgba(148,163,184,0.9)';
  ctx.fillText(pwrLabel, rx - pwrW - 12, mcy + 12);
  var sepX = rx - pwrW - 12 - ctx.measureText(pwrLabel).width - 24;
  ctx.strokeStyle = 'rgba(255,255,255,0.10)';
  ctx.beginPath();
  ctx.moveTo(sepX, mcy - 22);
  ctx.lineTo(sepX, mcy + 22);
  ctx.stroke();
  var sx = sepX - 22;
  var capSubText = data.cap_sub != null ? String(data.cap_sub) : ('/ ' + data.salary_cap + ' · 余 ' + data.remaining_cap);
  ctx.font = '500 12px ' + FONT;
  ctx.fillStyle = 'rgba(148,163,184,0.85)';
  ctx.fillText(capSubText, sx, mcy + 16);
  var capTxtW = ctx.measureText(capSubText).width;
  ctx.font = '700 26px ' + NUM;
  ctx.fillStyle = '#f1f5f9';
  ctx.fillText(String(data.cap_val != null ? data.cap_val : (data.total_salary || '0')), sx - capTxtW - 8, mcy + 16);
  ctx.font = '600 12px ' + FONT;
  ctx.fillStyle = 'rgba(148,163,184,0.9)';
  ctx.fillText(data.cap_label || '总工资', sx, mcy - 12);
  ctx.textAlign = 'left';

  // ---------- 球员卡 ----------
  for (var i = 0; i < slots.length; i++) {
    var s = slots[i];
    var x = PAD + i * (CW + GAP), y = yCards;
    var isCap = !!s.is_captain;
    var tc = _teamColor(s.team);

    // 卡片底 + 队长光晕
    ctx.save();
    if (isCap) { ctx.shadowColor = 'rgba(246,185,59,0.45)'; ctx.shadowBlur = 28; }
    _roundRectPath(ctx, x, y, CW, CH, 18);
    var cbg = ctx.createLinearGradient(0, y, 0, y + CH);
    cbg.addColorStop(0, isCap ? '#1d1a12' : '#131823');
    cbg.addColorStop(1, isCap ? '#14120c' : '#0e121a');
    ctx.fillStyle = cbg;
    ctx.fill();
    ctx.restore();

    // 头像区：球队主色渐变 + 队名水印 + 大头像
    ctx.save();
    _roundRectPath(ctx, x, y, CW, CH, 18);
    ctx.clip();
    var phg = ctx.createLinearGradient(0, y, 0, y + PH);
    phg.addColorStop(0, _hexA(isCap ? '#f6b93b' : tc, isCap ? 0.42 : 0.62));
    phg.addColorStop(1, _hexA(isCap ? '#f6b93b' : tc, 0.06));
    ctx.fillStyle = phg;
    ctx.fillRect(x, y, CW, PH);
    // 斜线纹理
    ctx.strokeStyle = 'rgba(255,255,255,0.045)';
    ctx.lineWidth = 10;
    for (var k = -PH; k < CW; k += 26) {
      ctx.beginPath();
      ctx.moveTo(x + k, y + PH);
      ctx.lineTo(x + k + PH, y);
      ctx.stroke();
    }
    ctx.lineWidth = 1;
    // 队名水印
    ctx.font = '900 58px ' + FONT;
    ctx.fillStyle = 'rgba(255,255,255,0.07)';
    ctx.textAlign = 'right';
    ctx.fillText(s.team || '', x + CW - 8, y + PH - 16);
    ctx.textAlign = 'left';
    // 头像（600x436 透明 PNG，底部对齐）
    if (imgs[i]) {
      var im = imgs[i];
      var dw = CW * 1.04, dh = dw * (im.height / im.width);
      if (dh > PH - 30) { dh = PH - 30; dw = dh * (im.width / im.height); }
      ctx.drawImage(im, x + (CW - dw) / 2, y + PH - dh, dw, dh);
    } else {
      ctx.font = '900 64px ' + FONT;
      ctx.fillStyle = 'rgba(255,255,255,0.35)';
      ctx.textAlign = 'center';
      ctx.fillText((s.name || '?').slice(0, 1), x + CW / 2, y + PH - 40);
      ctx.textAlign = 'left';
    }
    // 头像底部渐隐
    var fade = ctx.createLinearGradient(0, y + PH - 46, 0, y + PH);
    fade.addColorStop(0, isCap ? 'rgba(29,26,18,0)' : 'rgba(19,24,35,0)');
    fade.addColorStop(1, isCap ? 'rgba(29,26,18,1)' : 'rgba(19,24,35,1)');
    ctx.fillStyle = fade;
    ctx.fillRect(x, y + PH - 46, CW, 46);
    ctx.restore();

    // 边框
    _roundRectPath(ctx, x + 0.5, y + 0.5, CW - 1, CH - 1, 18);
    ctx.strokeStyle = isCap ? '#f6b93b' : 'rgba(255,255,255,0.09)';
    ctx.lineWidth = isCap ? 2 : 1;
    ctx.stroke();
    ctx.lineWidth = 1;

    // 左上：位置
    ctx.font = '800 13px ' + FONT;
    var posTxt = s.slot || '';
    var pw = ctx.measureText(posTxt).width + 18;
    _roundRectPath(ctx, x + 10, y + 10, pw, 26, 8);
    ctx.fillStyle = 'rgba(8,11,17,0.72)';
    ctx.fill();
    ctx.fillStyle = '#ff6b81';
    ctx.fillText(posTxt, x + 19, y + 28);

    // 右上：队长徽章 / 球队
    ctx.textAlign = 'right';
    if (isCap) {
      ctx.font = '800 12px ' + FONT;
      var ct = '★ 队长 ×1.5';
      var ctw = ctx.measureText(ct).width + 18;
      _roundRectPath(ctx, x + CW - 10 - ctw, y + 10, ctw, 26, 8);
      var cg = ctx.createLinearGradient(x + CW - ctw, 0, x + CW, 0);
      cg.addColorStop(0, '#fcd34d');
      cg.addColorStop(1, '#f59e0b');
      ctx.fillStyle = cg;
      ctx.fill();
      ctx.fillStyle = '#1a1205';
      ctx.fillText(ct, x + CW - 19, y + 28);
    } else {
      ctx.font = '700 12px ' + FONT;
      var tt = s.team || '';
      var ttw = ctx.measureText(tt).width + 18;
      _roundRectPath(ctx, x + CW - 10 - ttw, y + 10, ttw, 26, 8);
      ctx.fillStyle = 'rgba(8,11,17,0.72)';
      ctx.fill();
      ctx.fillStyle = 'rgba(241,245,249,0.92)';
      ctx.fillText(tt, x + CW - 19, y + 28);
    }

    // 姓名 + 球队/位置
    ctx.textAlign = 'center';
    var midX = x + CW / 2;
    ctx.font = '800 19px ' + FONT;
    ctx.fillStyle = '#ffffff';
    ctx.fillText(_fitText(ctx, s.name || '', CW - 20), midX, y + PH + 24);
    ctx.font = '500 12.5px ' + FONT;
    ctx.fillStyle = 'rgba(148,163,184,0.95)';
    var metaSub = (s.team ? s.team + ' · ' : '') + (s.pos || '');
    if (s.proj_min) metaSub += ' · 预计' + s.proj_min + '分';
    ctx.fillText(_fitText(ctx, metaSub, CW - 18), midX, y + PH + 44);

    // 多条数据依据标签（最多 3 条，全部保留以增强可信度）
    var pills = [];
    if (s.availability === 'QUESTIONABLE') {
      pills.push({
        txt: '⚠ ' + (s.injury_summary || '出战成疑') + ' ' + Math.round((s.play_prob || 0.78) * 100) + '%',
        color: '#fbbf24'
      });
    } else if (s.availability === 'RETURNING') {
      pills.push({ txt: '复出限时', color: '#60a5fa' });
    }
    var rawTags = s.tags || [];
    for (var ti = 0; ti < rawTags.length && pills.length < 3; ti++) {
      var tg = String(rawTags[ti] || '').trim();
      if (!tg) continue;
      // 避免与上方伤病徽章完全重复
      if (s.availability === 'QUESTIONABLE' && tg.indexOf('GTD') >= 0) continue;
      if (s.availability === 'RETURNING' && tg === '复出限时') continue;
      var c = '#34d399';
      if (/-\d/.test(tg) || tg.indexOf('压缩') >= 0 || tg.indexOf('冲突') >= 0 || tg.indexOf('背靠背') >= 0) {
        c = '#f87171';
      } else if (tg.indexOf('出战估计') >= 0 || tg.indexOf('GTD') >= 0) {
        c = '#fbbf24';
      } else if (tg.indexOf('复出') >= 0 || tg.indexOf('对手位置') >= 0) {
        c = '#60a5fa';
      }
      pills.push({ txt: tg, color: c });
    }
    var py0 = y + PH + 56;
    for (var pi = 0; pi < pills.length; pi++) {
      var pl = pills[pi];
      ctx.font = '600 11.5px ' + FONT;
      var ptxt = _fitText(ctx, pl.txt, CW - 30);
      var pbw = Math.min(CW - 18, ctx.measureText(ptxt).width + 18);
      var pby = py0 + pi * 28;
      _roundRectPath(ctx, midX - pbw / 2, pby, pbw, 22, 6);
      ctx.fillStyle = _hexA(pl.color, 0.13);
      ctx.fill();
      ctx.strokeStyle = _hexA(pl.color, 0.45);
      ctx.stroke();
      ctx.fillStyle = pl.color;
      ctx.fillText(ptxt, midX, pby + 15);
    }

    // 底部数值
    var dy = y + CH - 98;
    ctx.strokeStyle = 'rgba(255,255,255,0.08)';
    ctx.beginPath();
    ctx.moveTo(x + 16, dy);
    ctx.lineTo(x + CW - 16, dy);
    ctx.stroke();

    ctx.textAlign = 'left';
    ctx.font = '500 12px ' + FONT;
    ctx.fillStyle = 'rgba(148,163,184,0.9)';
    ctx.fillText(s.power_label || (isCap ? '×1.5 战力' : '预计战力'), x + 16, dy + 24);
    ctx.font = '700 34px ' + NUM;
    ctx.fillStyle = isCap ? '#fbbf24' : '#3ee08f';
    ctx.fillText(String(s.effective_power || '0'), x + 16, dy + 62);
    ctx.font = '500 11px ' + FONT;
    ctx.fillStyle = 'rgba(100,116,139,1)';
    ctx.fillText(s.power_sub != null ? String(s.power_sub) : ('近10均 ' + s.l10_avg), x + 16, dy + 84);

    ctx.textAlign = 'right';
    ctx.font = '500 12px ' + FONT;
    ctx.fillStyle = 'rgba(148,163,184,0.9)';
    ctx.fillText(s.right_label != null ? String(s.right_label) : ('工资 · ' + s.salary_src), x + CW - 16, dy + 24);
    ctx.font = '700 23px ' + NUM;
    ctx.fillStyle = '#f1f5f9';
    ctx.fillText(String(s.right_val != null ? s.right_val : (s.salary || '0')), x + CW - 16, dy + 60);
    ctx.font = '500 11px ' + FONT;
    ctx.fillStyle = 'rgba(100,116,139,1)';
    ctx.fillText(s.right_sub != null ? String(s.right_sub) : ('队10均 ' + s.team_l10 + ' (' + (s.team_l10_games != null ? s.team_l10_games : 10) + '/10)'), x + CW - 16, dy + 84);
    ctx.textAlign = 'left';
  }

  // ---------- 推荐理由 ----------
  if (REASON_H > 0) {
    ctx.save();
    _roundRectPath(ctx, PAD, yReason, bw, REASON_H, 16);
    ctx.clip();
    var rg2 = ctx.createLinearGradient(PAD, 0, PAD + bw, 0);
    rg2.addColorStop(0, 'rgba(255,77,106,0.10)');
    rg2.addColorStop(0.35, 'rgba(255,255,255,0.03)');
    rg2.addColorStop(1, 'rgba(255,255,255,0.025)');
    ctx.fillStyle = rg2;
    ctx.fillRect(PAD, yReason, bw, REASON_H);
    var ab = ctx.createLinearGradient(0, yReason, 0, yReason + REASON_H);
    ab.addColorStop(0, '#ff4d6a');
    ab.addColorStop(1, '#c2183a');
    ctx.fillStyle = ab;
    ctx.fillRect(PAD, yReason, 4, REASON_H);
    ctx.restore();
    _roundRectPath(ctx, PAD, yReason, bw, REASON_H, 16);
    ctx.strokeStyle = 'rgba(255,255,255,0.07)';
    ctx.stroke();

    var rTitle = data.reason_title || '推荐理由';
    ctx.font = '800 16px ' + FONT;
    ctx.fillStyle = '#ff6b81';
    ctx.fillText(rTitle, RX, yReason + 36);
    var ttlW = ctx.measureText(rTitle).width;
    _setSpacing(ctx, 2);
    ctx.font = '600 11px ' + NUM;
    ctx.fillStyle = 'rgba(148,163,184,0.6)';
    ctx.fillText(data.reason_en || 'WHY THIS LINEUP', RX + ttlW + 12, yReason + 35);
    _setSpacing(ctx, 0);

    var ly = yReason + 66;
    var tx = RX + 16;
    for (var li = 0; li < reasonLines.length; li++) {
      var L = reasonLines[li];
      if (L.bullet) {
        ctx.beginPath();
        ctx.arc(RX + 4, ly - 5, 3, 0, Math.PI * 2);
        ctx.fillStyle = '#ff4d6a';
        ctx.fill();
      }
      if (L.head) {
        ctx.font = '700 15px ' + FONT;
        ctx.fillStyle = '#f6c35b';
        ctx.fillText(L.head, tx, ly);
      }
      ctx.font = '400 15px ' + FONT;
      ctx.fillStyle = 'rgba(226,232,240,0.92)';
      ctx.fillText(L.text, tx + (L.hw || 0), ly);
      ly += 27;
    }
  }

  // ---------- 页脚（嵌入官方 EVO·2K 盾徽 Logo，与虎扑头像统一） ----------
  var fy = H - FOOT_H / 2 - 2;
  var logoSz = 42;
  var logoY = fy - logoSz / 2;
  if (logoImg) {
    ctx.save();
    _roundRectPath(ctx, PAD, logoY, logoSz, logoSz, 10);
    ctx.clip();
    ctx.drawImage(logoImg, PAD, logoY, logoSz, logoSz);
    ctx.restore();
    _roundRectPath(ctx, PAD + 0.5, logoY + 0.5, logoSz - 1, logoSz - 1, 10);
    ctx.strokeStyle = 'rgba(255, 77, 106, 0.50)';
    ctx.lineWidth = 1.2;
    ctx.stroke();
    ctx.lineWidth = 1;
  } else {
    _roundRectPath(ctx, PAD, fy - 15, 30, 30, 8);
    var lgx = ctx.createLinearGradient(PAD, fy - 15, PAD + 30, fy + 15);
    lgx.addColorStop(0, '#ff4d6a');
    lgx.addColorStop(1, '#c2183a');
    ctx.fillStyle = lgx;
    ctx.fill();
    ctx.font = '900 13px ' + NUM;
    ctx.fillStyle = '#fff';
    ctx.textAlign = 'center';
    ctx.fillText('2K', PAD + 15, fy + 5);
    ctx.textAlign = 'left';
  }
  var brandX = PAD + (logoImg ? logoSz + 14 : 42);
  ctx.font = '800 16px ' + FONT;
  ctx.fillStyle = '#f8fafc';
  ctx.fillText('EVO·2K', brandX, fy - 2);
  ctx.font = '500 12px ' + FONT;
  ctx.fillStyle = 'rgba(148,163,184,0.88)';
  ctx.fillText(data.footer_sub || '今日NBA 阵容推荐 · 严格 5 位置 · 10 万工资帽', brandX, fy + 16);
  ctx.textAlign = 'right';
  ctx.font = '500 12px ' + FONT;
  ctx.fillStyle = 'rgba(100,116,139,1)';
  ctx.fillText(data.footer_right || '数据仅供参考 · 临场伤病请赛前复核', W - PAD, fy + 5);
  ctx.textAlign = 'left';

  if (runtime) return canvas.encode('jpeg', 92);
  return new Promise(function (resolve) {
    canvas.toBlob(function (blob) { resolve(blob); }, mime, 0.92);
  });
}

function _downloadPngBlob(blob, filename) {
  var url = URL.createObjectURL(blob);
  var a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(function () { URL.revokeObjectURL(url); }, 1500);
}

async function copyHupuCardImage(btn, forceDownload) {
  var raw = btn.getAttribute('data-card-payload') || btn.closest('.lineup-share')?.querySelector('[data-card-payload]')?.dataset.cardPayload;
  if (!raw) return;
  var orig = btn.getAttribute('data-orig-label') || btn.textContent;
  btn.setAttribute('data-orig-label', orig);
  btn.disabled = true;
  btn.textContent = '生成卡片中…';

  function flash(msg) {
    btn.textContent = msg;
    btn.classList.add('copied');
    btn.disabled = false;
    setTimeout(function () {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 2400);
  }

  try {
    var data = JSON.parse(raw);
    var blob = await renderHupuCardBlob(data);
    if (!blob) throw new Error('toBlob failed');
    var safeName = ('2kol2_' + (data.matchup || 'lineup') + '_' + (data.label || 'card')).replace(/[^a-zA-Z0-9\u4e00-\u9fa5_-]+/g, '_') + '.png';
    if (!forceDownload && navigator.clipboard && navigator.clipboard.write && typeof ClipboardItem !== 'undefined') {
      try {
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
        flash('✓ 已复制图片（可直接粘贴虎扑）');
        return;
      } catch (clipErr) {
        // 浏览器不支持或被权限拦截时自动降级为下载 PNG
      }
    }
    _downloadPngBlob(blob, safeName);
    flash(forceDownload ? '✓ 已下载 PNG 图片' : '✓ 已下载图片（可拖入虎扑）');
  } catch (err) {
    btn.disabled = false;
    btn.textContent = '生成失败，请重试';
    setTimeout(function () { btn.textContent = orig; }, 2000);
  }
}

if (typeof module !== "undefined") module.exports = { renderHupuCardBlob };
