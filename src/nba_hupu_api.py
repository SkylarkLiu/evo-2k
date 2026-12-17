"""虎扑桌面接口。只接受本机单独配置的授权，不接收面板传入的凭据或上传地址。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import time
from email.utils import formatdate
from io import BytesIO

import requests
from PIL import Image

from .paths import get_data_dir

BBS = "https://bbs.hupu.com"
TOPIC = 300
EDITOR = f"{BBS}/newpost/{TOPIC}"
CREATE = BBS + "/pcmapi/pc/bbs/v1/createThread"
HSS = "https://hss.hupu.com/kaleido/hss"
BUCKET = "hupu-i6i10"
REGION = "oss-cn-hangzhou"
UNKNOWN = "无法确认发布结果，请先到虎扑查看我的帖子。为避免重复，已停止重发。"
MISSING = "未配置有效的虎扑接口授权，仅可预览和复制。"
FIELDS = ("cookie", "app_id", "app_secret")


def credentials():
    path = get_data_dir() / "hupu_api.json"
    try:
        if os.name != "nt" and path.stat().st_mode & 0o077:
            return None
        cfg = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(cfg, dict) and all(isinstance(cfg.get(k), str) and cfg[k].strip()
                                         and cfg[k].isprintable() for k in FIELDS):
            return cfg
    except (ValueError, OSError):
        pass
    return None


def _headers(cfg):
    return {"Cookie": cfg["cookie"], "Origin": BBS, "Referer": EDITOR}


def check_access(cfg):
    if not cfg:
        return "failed", MISSING
    try:
        resp = requests.get(EDITOR, headers=_headers(cfg), allow_redirects=False, timeout=(5, 10))
        if resp.status_code == 200 and "NBA2KOL2" in resp.text:
            return "ready", "可访问 NBA2KOL2 发帖页。尚未验证上传和发布权限。"
        return "failed", "未能确认 NBA2KOL2 专区访问权限，请检查接口授权和登录状态。"
    except (requests.RequestException, ValueError):
        return "failed", "无法连接虎扑，请检查网络或接口配置。"


def _sign(key, text, *, urlsafe=False):
    mac = hmac.digest(key.encode(), text.encode(), "sha1")
    return base64.b64encode(mac, altchars=b"-_" if urlsafe else None).decode()


def _upload_data(response):
    if response.status_code != 200:
        raise ValueError("上传服务不可用")
    result = response.json()
    if not isinstance(result, dict) or str(result.get("code")) != "0" or not isinstance(result.get("data"), dict):
        raise ValueError("上传授权或响应无效")
    return result["data"]


def upload_card(cfg, jpeg):
    with Image.open(BytesIO(jpeg)) as image:
        if image.format != "JPEG":
            raise ValueError("需要 JPEG 卡片")
        width, height = image.size
        image.verify()
    digest = hashlib.md5(jpeg, usedforsecurity=False).hexdigest()
    params = dict(action="1", appId=cfg["app_id"], extension="jpeg", fileHash=digest,
                  module="editor-oss", path="/editor", timestamp=int(time.time() * 1000))
    # HSS 只签名这七个字段。尺寸在签名完成后追加。
    canonical = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    params.update(hss_sign=_sign(cfg["app_secret"], canonical, urlsafe=True), width=width, height=height)
    options = dict(headers=_headers(cfg), allow_redirects=False, timeout=(5, 15))
    data = _upload_data(requests.get(HSS + "/app/file/credentials", params=params, **options))
    key = f"editor/{digest}_w_{width}_h_{height}_.jpeg"
    if data.get("status") == "processing":
        if (data.get("bucket"), data.get("region"), data.get("objectKey")) != (BUCKET, REGION, key):
            raise ValueError("上传目标不匹配")
        date = formatdate(usegmt=True)
        token = data["token"]
        canonical = f"PUT\n\nimage/jpeg\n{date}\nx-oss-security-token:{token}\n/{BUCKET}/{key}"
        auth = "OSS " + data["accessKey"] + ":" + _sign(data["secretKey"], canonical)
        # 不向 OSS 发送论坛 Cookie，临时授权只能用于本张图片。
        uploaded = requests.put(f"https://{BUCKET}.{REGION}.aliyuncs.com/{key}", data=jpeg,
                                headers={"Authorization": auth, "Date": date, "Content-Type": "image/jpeg",
                                         "x-oss-security-token": token},
                                allow_redirects=False, timeout=(5, 30))
        if uploaded.status_code != 200:
            raise ValueError("OSS 上传失败")
        data = _upload_data(requests.post(HSS + "/uploadStatus", json={"fileHash": digest}, **options))
    url = data.get("fileSrc", "")
    if not re.fullmatch(r"https://i\d+\.hoopchina\.com\.cn/" + re.escape(key), url):
        raise ValueError("卡片地址不匹配")
    return url


def article(post, urls):
    parts = []
    for section, url in zip(post["sections"], urls, strict=True):
        parts.extend("<p>" + (html.escape(line) or "<br>") + "</p>" for line in section["text"].split("\n"))
        parts.append(f'<div data-hupu-node="image"><img src="{html.escape(url)}"></div>')
    return "".join(parts)


def submit(cfg, post, images):
    status, message = check_access(cfg)
    if status != "ready":
        return status, message
    if not images or len(images) != len(post["sections"]):
        return "failed", "卡片不完整，未发布。"
    urls = []
    for i, image in enumerate(images, 1):
        try:
            urls.append(upload_card(cfg, image))
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError, AttributeError):
            return "failed", f"第 {i} 张卡片上传或校验失败，未提交帖子。请检查图片授权和网络。"
    payload = dict(title=post["title"], content=article(post, urls), topicId=TOPIC, fid=0)
    # 创建请求不能自动重放。只有明确的业务拒绝才允许手动重试。
    try:
        response = requests.post(CREATE, headers=_headers(cfg), json=payload,
                                 timeout=(5, 30), allow_redirects=False)
        if response.status_code != 200:
            return "unknown", UNKNOWN
        result = response.json()
        if isinstance(result, dict):
            if str(result.get("code")) == "0":
                return "failed", "虎扑拒绝发帖，请检查接口授权、专区权限和图文内容。"
            if str(result.get("code")) == "1" and isinstance(result.get("data"), dict):
                tid = str(result["data"].get("tid"))
                if re.fullmatch("[1-9][0-9]*", tid):
                    return "ok", f"{BBS}/{tid}.html"
    except (requests.RequestException, ValueError):
        pass
    return "unknown", UNKNOWN
