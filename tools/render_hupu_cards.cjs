// 无网络，仅读取本地头像缓存和站点标识。按输入顺序每行输出一张 JPEG。
const fs = require('node:fs');
const path = require('node:path');
const { createCanvas, loadImage } = require('@napi-rs/canvas');
const { renderHupuCardBlob } = require('../panel/static/hupu_card.js');

async function loadAsset(url) {
  const id = /^\/api\/nba\/headshot\/(\d+)\.png$/.exec(url);
  const file = id ? path.join(process.argv[2], 'headshots', id[1] + '.png')
    : url === '/static/logo-mark.png' ? path.join(__dirname, '../panel/static/logo-mark.png') : null;
  if (!file) return null;
  try {
    return await loadImage(fs.readFileSync(file));
  } catch {
    return null;
  }
}

async function main() {
  for (const card of JSON.parse(fs.readFileSync(0, 'utf8'))) {
    const jpeg = await renderHupuCardBlob(card, 1, 'image/jpeg', { createCanvas, loadImage: loadAsset });
    process.stdout.write(jpeg.toString('base64') + '\n');
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
