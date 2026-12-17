# 参照模板说明

本目录用于存放 2KOL2 街头 3v3 各界面的灰度参照图（仅裁切固定文字区域，不含可变数字与玩家名）：

- `street_box_score.png`：街头 3v3 技术统计页标题区域
- `street_settlement.png`：胜负 / 段位结算页标题区域
- `street_loading.png`：街头 3v3 开局对阵加载页（用于“赛前遇熟人”本地提示）
- `street_lobby.png`：街头大厅区域

## 标定方法

准备好 1920×1080（或其他 16:9）无裁剪原图后运行：

```bash
python3 tools/calibrate.py save-template street_box_score captures/your_box_score.png
python3 tools/calibrate.py preview-box captures/your_box_score.png
```
