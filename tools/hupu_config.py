"""交互保存本机获授权使用的虎扑接口凭据。"""
import sys
from getpass import getpass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.nba_hupu_api import FIELDS
from src.paths import get_data_dir, _atomic_write_json


def main():
    if not sys.stdin.isatty():
        raise SystemExit("请使用本机交互终端。")
    print("请仅在取得虎扑自动发帖及图片上传授权后配置。已开启的定时任务将使用此授权。")
    values = {}
    for key, label in zip(FIELDS, ("论坛会话 Cookie", "上传 App ID", "上传 App Secret"), strict=True):
        value = getpass(label + " > ").strip()
        if not value or not value.isprintable():
            raise SystemExit("输入为空或无效，未保存。")
        values[key] = value
    _atomic_write_json(get_data_dir() / "hupu_api.json", values)
    print("已保存到本机，请刷新预测面板并检查接口。")


if __name__ == "__main__":
    main()
