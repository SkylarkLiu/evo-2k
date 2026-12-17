(() => {
  const bar = document.querySelector('.nba-share');
  const status = document.getElementById('hupu-status');
  const dialog = document.getElementById('hupu-dialog');
  const toggle = document.getElementById('hupu-schedule');
  const preview = document.getElementById('hupu-preview');
  const sections = [...dialog.querySelectorAll('article')];
  const title = document.querySelector('#prediction-preview strong').textContent;
  const text = document.getElementById('prediction-text').textContent;
  const caption = document.getElementById('share-message');
  let pending;
  function cardSource(section) {
    const pane = document.querySelector('[data-game-pane="' + CSS.escape(section.dataset.game) +
      '"][data-pane-id="lu-' + section.dataset.index + '"]');
    return pane.querySelector('.lineup-share [data-card-payload]').dataset.cardPayload;
  }
  for (const section of sections) {
    const button = section.querySelector('[data-preview-copy]');
    button.onclick = () => {
      button.dataset.cardPayload = cardSource(section);
      copyHupuCardImage(button, false);
    };
  }
  async function renderSections() {
    const cards = [];
    for (const section of sections) {
      const data = JSON.parse(cardSource(section));
      const image = section.querySelector('img');
      const blob = await renderHupuCardBlob(data, 1, 'image/jpeg');
      image.src = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });
      await image.decode();
      image.hidden = false;
      cards.push({text: section.querySelector('div').textContent, image});
    }
    return cards;
  }
  function prepare() {
    if (!pending) pending = renderSections().catch(error => { pending = null; throw error; });
    return pending;
  }
  preview.onclick = () => {
    dialog.showModal();
    prepare().catch(() => { caption.textContent = '卡片生成失败，请刷新重试。'; });
  };

  function richText(cards) {
    const article = document.createElement('article');
    function addLine(line) {
      const p = document.createElement('p');
      if (line) p.textContent = line;
      else p.append(document.createElement('br'));
      article.append(p);
    }
    addLine(title);
    for (const card of cards) {
      card.text.split('\n').forEach(addLine);
      const image = card.image.cloneNode();
      image.style.maxWidth = '100%';
      const p = document.createElement('p');
      p.append(image);
      article.append(p);
    }
    return new Blob([article.innerHTML], {type: 'text/html'});
  }

  // 剪贴板只能携带一份 PNG。仅接收图片的应用可粘贴整篇长图。
  function longPicture(cards) {
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    const font = '24px "PingFang SC", "Microsoft YaHei", sans-serif';
    ctx.font = font;
    const rows = cards.map(({text, image}) => ({lines: _wrapCnLines(ctx, text, 1120), image}));
    const h = rows.reduce((n, row) => n + row.lines.length * 36 + row.image.naturalHeight + 80, 90);
    const scale = Math.min(1, 16000 / h);
    canvas.width = Math.ceil(1200 * scale);
    canvas.height = Math.ceil(h * scale);
    ctx.scale(scale, scale);
    ctx.fillStyle = '#0f1117';
    ctx.fillRect(0, 0, 1200, h);
    ctx.fillStyle = '#fff';
    ctx.font = 'bold 32px "PingFang SC", sans-serif';
    ctx.fillText(title, 38, 55);
    ctx.font = font;
    let y = 90;
    for (const {lines, image} of rows) {
      for (const line of lines) {
        ctx.fillStyle = /^[【〔]/.test(line) ? '#ff7790' : '#f4f5f8';
        ctx.fillText(line, 38, y += 36);
      }
      ctx.drawImage(image, 0, y + 24);
      y += image.naturalHeight + 80;
    }
    return new Promise((resolve, reject) => canvas.toBlob(b => b ? resolve(b) : reject(), 'image/png'));
  }

  async function copyRich(button) {
    const original = button.textContent;
    const feedback = dialog.open ? caption : status;
    button.disabled = true;
    button.textContent = '正在生成图文…';
    try {
      if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error();
      // 将 Promise 直接交给剪贴板，保留点击产生的用户激活状态。
      const cards = prepare();
      await navigator.clipboard.write([new ClipboardItem({
        'text/html': cards.then(richText),
        'text/plain': new Blob([text], {type: 'text/plain'}),
        'image/png': cards.then(longPicture)
      })]);
      button.textContent = '已复制图文';
      feedback.textContent = '已复制文案和 ' + sections.length + ' 张卡片。若粘贴后缺图，可在虎扑发帖预览中逐张复制。';
    } catch {
      if (!dialog.open) preview.click();
      caption.textContent = '浏览器未能复制图文，请用「仅复制文案」和每套阵容下方的「复制卡片图片」。';
    } finally {
      button.disabled = false;
      setTimeout(() => { button.textContent = original; }, 2200);
    }
  }
  document.querySelectorAll('[data-share-rich]').forEach(btn => btn.onclick = () => copyRich(btn));


  async function act(action) {
    const publishing = action === 'publish';
    const controls = [...document.querySelectorAll('[data-hupu]:enabled'), toggle, preview];
    if (publishing) dialog.close();
    const previous = controls.map(el => el.disabled);
    controls.forEach(el => el.disabled = true);
    status.textContent = publishing ? '正在向虎扑提交完整预测，请勿重复操作…' : '正在处理…';
    try {
      const res = await fetch(bar.dataset.url, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action, enabled: toggle.checked, date: bar.dataset.date,
          digest: bar.dataset.digest, show_all: bar.dataset.all === '1'})
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.message);
      if (publishing && data.status !== 'changed') { location.reload(); return; }
      status.textContent = data.message;
    } catch (error) {
      if (action === 'schedule') toggle.checked = !toggle.checked;
      status.textContent = publishing ? '未收到结果，请刷新后核对发布记录。' : '操作失败，请刷新页面后重试。';
    } finally {
      controls.forEach((el, i) => el.disabled = previous[i]);
    }
  }
  toggle.onchange = () => act('schedule');
  document.querySelectorAll('[data-hupu]').forEach(el => el.onclick = () => act(el.dataset.hupu));
})();
