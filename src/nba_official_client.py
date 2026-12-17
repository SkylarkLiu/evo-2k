"""2KOL2「赛事经理 / 今日NBA」官方只读接口 Python 直连客户端（方案 B）。

设计原则：
1. 严格只读白名单：仅允许调用 6 个只读查询 Token（赛程、球员池、历史、排行榜、月历、初始化），
   代码层禁止任何提交阵容、购买竞猜券、领奖或修改角色等写操作。
2. 本地最小凭据存储：仅将当前登录会话 Cookie 保存在本地 git 忽略的 data/nba_official_session.json
   （权限 0600），绝不在日志或终端输出任何 Cookie / Token 明文。
3. 自动过期检测：当本地会话不存在或腾讯 AMS/IDE 返回未登录/过期错误码时，抛出 SessionExpiredError，
   明确提示用户重新登录并刷新本地会话。
"""

from __future__ import annotations

import json
import os
import random
import ssl
import string
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .paths import get_data_dir

BJT = timezone(timedelta(hours=8))
IDE_URL = "https://comm.ams.game.qq.com/ide/"
ACT_ID = "1054175"
ACT_REFERER = "https://nba2k2.qq.com/cp/a20260902Fd2x9k/"
ACT_ORIGIN = "https://nba2k2.qq.com"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 严格只读白名单（token -> iChartId），来源：gmi_act.desc.js (iActivityId=1054175)
READONLY_TOKENS: dict[str, str] = {
    "25DM86": "611267",  # 活动初始化（今日开放场次 macthList、ContestMatches、竞猜券余额、昨日收益榜）
    "gyNcQ1": "625753",  # 可领奖红点状态
    "Ct8nHU": "611426",  # 7 日官方竞猜赛程
    "SBT5jf": "611469",  # 单场官方球员池（iPlayerId、官方位置、精确工资、近10场战力与分项）
    "OSslTF": "611479",  # 按竞猜日查询个人历史提交阵容与结算战力/档位/收益
    "Fk9LZR": "611480",  # 单场排行榜与真实 T4 上榜门槛
    "kmsVtb": "614593",  # 月度参与与领奖日历
}

# 显式授权的阵容提交 Token（仅通过 submit_lineup / save_draft_lineup 调用，不经过只读 emit）
SUBMIT_TOKENS: dict[str, str] = {
    "kjsW1l": "613129",  # 正式提交阵容（消耗 1 张竞猜券，券不足时服务端返回 40001）
    "ZnBZiF": "613035",  # 保存临时草稿阵容（不消耗竞猜券）
}

# 显式授权的合同费购买竞猜券 Token（来源：gmi_act.desc.js & js/project.js getPoint，每张扣 5 万合同费）
BUY_TICKET_TOKENS: dict[str, str] = {
    "rhngzG": "621122",  # 道聚城扣合同费购买竞猜券
}

# 腾讯 AMS/IDE 常见登录态过期/未登录错误码与关键字
_EXPIRED_RETS: frozenset[str] = frozenset(
    {"101", "1000", "1001", "1002", "1003", "10000", "10001", "600", "-100", "20001"}
)
_EXPIRED_KEYWORDS: tuple[str, ...] = (
    "未登录",
    "请登录",
    "重新登录",
    "登录态",
    "登录已过期",
    "登录超时",
    "授权失败",
    "login",
    "session",
    "access_token",
    "not login",
)


class SessionExpiredError(RuntimeError):
    """官方会话不存在或已过期，需要用户重新扫码/授权登录。"""


class OfficialApiError(RuntimeError):
    """官方只读接口返回非预期业务错误或网络错误。"""


def get_session_path() -> Path:
    return get_data_dir() / "nba_official_session.json"


def _build_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _detect_proxy_url(explicit_proxy: str = "") -> str:
    if explicit_proxy:
        return explicit_proxy.strip()
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    sys_proxies = urllib.request.getproxies()
    return str(sys_proxies.get("https") or sys_proxies.get("http") or "").strip()


def _random_tag() -> str:
    now_str = datetime.now(BJT).strftime("%m%d%H%M%S")
    rand6 = "".join(random.choices(string.ascii_letters + string.digits, k=6))
    return f"AMS-nba2kx-{now_str}-{rand6}-{ACT_ID}-0"


def _is_expired_response(payload: dict[str, Any]) -> tuple[bool, str]:
    ret = str(payload.get("iRet", payload.get("ret", ""))).strip()
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    jdata = (
        payload.get("jData")
        if isinstance(payload.get("jData"), dict)
        else (details.get("jData") if isinstance(details.get("jData"), dict) else {})
    )
    inner_ret = str(jdata.get("iRet", details.get("iRet", details.get("ret", "")))).strip()
    msg = " ".join(
        str(x or "")
        for x in (payload.get("sMsg"), details.get("sMsg"), jdata.get("sMsg"))
    ).strip()
    msg_lower = msg.lower()

    if ret in _EXPIRED_RETS or inner_ret in _EXPIRED_RETS:
        return True, msg or f"iRet={ret or inner_ret}"
    if (ret not in ("", "0") or inner_ret not in ("", "0")) and any(
        kw in msg_lower for kw in _EXPIRED_KEYWORDS
    ):
        return True, msg
    return False, ""


def save_session_from_browser(
    space_name: str = "nba2k2 event login",
    session_path: Path | None = None,
) -> dict[str, Any]:
    """从已登录的 ego-browser 页面安全导出会话 Cookie 到本地 0600 文件（不打印明文凭据）。"""
    target = (session_path or get_session_path()).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    js = f"""
const SPACE_NAME = {json.dumps(space_name, ensure_ascii=False)};
let task;
try {{
  task = await useTaskSpace(SPACE_NAME);
}} catch {{
  task = await claimTaskSpace(SPACE_NAME);
}}
const page = task.page("p1");
const url = await page.url();
if (!url.includes("nba2k2.qq.com/cp/")) {{
  throw new Error("当前标签页不是 2KOL2 赛事经理活动页: " + url);
}}
const session = await page.evaluate(() => {{
  if (typeof handler === "undefined" || !handler.isLogin) {{
    throw new Error("当前浏览器页面未登录 QQ，请先扫码/授权登录");
  }}
  return {{
    saved_at: new Date().toISOString(),
    act_id: String(handler.iActId || "{ACT_ID}"),
    nickname: String(handler.userInfo?.nickName || ""),
    user_agent: navigator.userAgent,
    cookie: document.cookie,
  }};
}});
const fs = await import("node:fs/promises");
await fs.writeFile({json.dumps(str(target), ensure_ascii=False)}, JSON.stringify(session, null, 2), {{ encoding: "utf-8", mode: 0o600 }});
await task.finish({{ keep: ["p1"] }});
console.log(JSON.stringify({{ ok: true, saved_at: session.saved_at, nickname: session.nickname, cookie_len: session.cookie.length }}));
"""
    proc = subprocess.run(
        ["ego-browser", "nodejs"],
        input=js,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise SessionExpiredError(
            f"无法从 ego-browser 导出登录态（请确认已在浏览器中完成 QQ 登录）：{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    meta = json.loads(target.read_text(encoding="utf-8"))
    return {
        "session_path": str(target),
        "saved_at": meta.get("saved_at", ""),
        "nickname": meta.get("nickname", ""),
        "has_cookie": bool(meta.get("cookie")),
    }


class OfficialReadonlyClient:
    """基于本地已保存 QQ 会话的 2KOL2 官方只读直连客户端（脱离浏览器运行）。"""

    def __init__(
        self,
        session_path: Path | None = None,
        proxy_url: str = "",
        min_interval_sec: float = 1.25,
        timeout_sec: float = 15.0,
    ):
        self.session_path = (session_path or get_session_path()).resolve()
        self.proxy_url = _detect_proxy_url(proxy_url)
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.timeout_sec = float(timeout_sec)
        self._last_req_ts = 0.0
        self._ssl_ctx = _build_ssl_context()
        self._session = self._load_session()

    def _load_session(self) -> dict[str, Any]:
        if not self.session_path.is_file():
            raise SessionExpiredError(
                f"未找到本地官方会话文件（{self.session_path}）。"
                "请先在 ego-browser 登录活动页后运行：python3 tools/nba_official_sync.py --save-session"
            )
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionExpiredError(f"本地官方会话文件损坏，请重新导出：{exc}") from exc

        cookie = str(data.get("cookie") or "").strip()
        if not cookie or ("openid=" not in cookie and "p_skey=" not in cookie):
            raise SessionExpiredError(
                "本地官方会话缺少有效 QQ 登录 Cookie（openid/access_token）。"
                "请在 ego-browser 重新登录并运行：python3 tools/nba_official_sync.py --save-session"
            )
        return data

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[Any] = [urllib.request.HTTPSHandler(context=self._ssl_ctx)]
        if self.proxy_url:
            handlers.append(
                urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url})
            )
        return urllib.request.build_opener(*handlers)

    def _post_ide(
        self,
        token: str,
        s_data: dict[str, Any] | None = None,
        *,
        allow_submit: bool = False,
        allow_buy_ticket: bool = False,
    ) -> dict[str, Any]:
        allowed = dict(READONLY_TOKENS)
        if allow_submit:
            allowed.update(SUBMIT_TOKENS)
        if allow_buy_ticket:
            allowed.update(BUY_TICKET_TOKENS)
        if token not in allowed:
            raise ValueError(f"安全拦截：Token '{token}' 不在允许白名单内，拒绝调用")

        chart_id = allowed[token]
        form: dict[str, str] = {
            "iChartId": chart_id,
            "iSubChartId": chart_id,
            "sIdeToken": token,
            "e_code": "0",
            "g_code": "0",
            "eas_url": urllib.parse.quote(ACT_REFERER, safe=""),
            "eas_refer": urllib.parse.quote(ACT_REFERER, safe=""),
            "sMiloTag": _random_tag(),
        }
        for k, v in (s_data or {}).items():
            if v is not None:
                form[str(k)] = str(v)

        body = urllib.parse.urlencode(form).encode("utf-8")
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": ACT_ORIGIN,
            "Referer": ACT_REFERER,
            "User-Agent": str(self._session.get("user_agent") or DEFAULT_UA),
            "Cookie": str(self._session["cookie"]),
        }
        req = urllib.request.Request(IDE_URL, data=body, headers=headers, method="POST")
        opener = self._build_opener()
        try:
            with opener.open(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            raise OfficialApiError(
                f"直连官方接口失败（请确认 VPN 代理已放行 game.qq.com）：{exc}"
            ) from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OfficialApiError(f"官方接口返回非 JSON 内容：{raw[:200]}") from exc

    def emit(
        self,
        token: str,
        s_data: dict[str, Any] | None = None,
        max_retry: int = 3,
    ) -> dict[str, Any]:
        """调用单个只读接口，内置频控节流、110001 退避重试与登录态过期检测。"""
        for attempt in range(max_retry):
            elapsed = time.monotonic() - self._last_req_ts
            if self.min_interval_sec > 0 and elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
            self._last_req_ts = time.monotonic()

            payload = self._post_ide(token, s_data)
            expired, reason = _is_expired_response(payload)
            if expired:
                raise SessionExpiredError(
                    f"官方 QQ 登录态已过期或失效（{reason}）。"
                    "请在 ego-browser 重新扫码/授权登录活动页，然后运行：\n"
                    "  python3 tools/nba_official_sync.py --save-session"
                )

            ret = str(payload.get("iRet", payload.get("ret", ""))).strip()
            details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
            jdata = (
                payload.get("jData")
                if isinstance(payload.get("jData"), dict)
                else (details.get("jData") if isinstance(details.get("jData"), dict) else payload)
            )
            inner_ret = str(jdata.get("iRet", details.get("iRet", ret))).strip()

            if ret == "110001" or inner_ret == "110001":
                if attempt + 1 < max_retry:
                    time.sleep(2.5 * (attempt + 1))
                    continue
                raise OfficialApiError(f"官方接口触发频控（110001），重试 {max_retry} 次仍受限")

            return jdata

        raise OfficialApiError(f"官方接口调用失败: token={token}")

    def check_session(self) -> dict[str, Any]:
        """轻量化检测当前本地会话是否仍然有效（调用 25DM86 初始化只读接口）。"""
        init_data = self.emit("25DM86", {})
        return {
            "valid": True,
            "nowdate": str(init_data.get("nowdate") or ""),
            "dtDate": str(init_data.get("dtDate") or ""),
            "tickets": int(float(init_data.get("point") or 0)),
            "today_matches_count": len(init_data.get("macthList") or []),
            "session_saved_at": self._session.get("saved_at", ""),
        }

    def fetch_snapshot(self, days: int = 5, with_ranks: bool = True) -> dict[str, Any]:
        """纯 Python 直连拉取与浏览器版完全同构的官方快照 JSON。"""
        init_data = self.emit("25DM86", {})
        sched_data = self.emit("Ct8nHU", {})
        schedule = sched_data.get("list") if isinstance(sched_data.get("list"), list) else []

        today_matches = init_data.get("macthList") if isinstance(init_data.get("macthList"), list) else []
        contest_matches = init_data.get("ContestMatches") if isinstance(init_data.get("ContestMatches"), list) else []
        contest_id_by_match = {
            str(c.get("iMatchId") or ""): str(c.get("iId") or "")
            for c in contest_matches
            if isinstance(c, dict)
        }
        pools: list[dict[str, Any]] = []

        def _parse_players(arr: Any) -> list[dict[str, Any]]:
            if not isinstance(arr, list):
                return []
            out = []
            for x in arr:
                d = (x or {}).get("data") or {}
                res_jd = ((x or {}).get("result") or {}).get("jData") or {}
                out.append(
                    {
                        "iPlayerId": str(d.get("iPlayerId") or ""),
                        "sPlayerName": str(d.get("sPlayerName") or ""),
                        "iPosition": str(d.get("iPosition") or ""),
                        "iTeamId": str(d.get("iTeamId") or ""),
                        "iSalary": res_jd.get("iSalary", 0),
                        "fCombatPower": res_jd.get("fCombatPower", 0),
                        "stats": res_jd.get("data") or {},
                    }
                )
            return out

        for m in today_matches:
            nba_match_id = str(m.get("iMatchId") or m.get("iId") or "")
            contest_id = contest_id_by_match.get(nba_match_id) or str(m.get("iId") or "")
            pool_res = self.emit(
                "SBT5jf",
                {"MatchId": contest_id, "iMatchId": nba_match_id},
            )
            pools.append(
                {
                    "iId": contest_id,
                    "iMatchId": nba_match_id,
                    "dtDate": str(m.get("dtDate") or ""),
                    "dtTime": str(m.get("dtTime") or ""),
                    "sAwayTeamName": str(m.get("sAwayTeamName") or ""),
                    "sHomeTeamName": str(m.get("sHomeTeamName") or ""),
                    "cutoff_date": str(pool_res.get("date") or ""),
                    "away_players": _parse_players(pool_res.get("AwayTeamInfo")),
                    "home_players": _parse_players(pool_res.get("HomeTeamInfo")),
                }
            )

        now_bjt = datetime.now(BJT)
        history_dates = [(now_bjt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(max(1, days))]
        history: list[dict[str, Any]] = []
        ranks: list[dict[str, Any]] = []

        for g_date in history_dates:
            h_res = self.emit("OSslTF", {"dDate": g_date})
            matches = h_res.get("data") if isinstance(h_res.get("data"), list) else []
            contests = h_res.get("ContestMatches") if isinstance(h_res.get("ContestMatches"), list) else []
            my_list = h_res.get("mydata") if isinstance(h_res.get("mydata"), list) else []
            raw_pinfo = h_res.get("playerInfo")
            pinfo_iter = (
                raw_pinfo
                if isinstance(raw_pinfo, list)
                else (list(raw_pinfo.values()) if isinstance(raw_pinfo, dict) else [])
            )
            pinfo_map: dict[str, dict[str, str]] = {}
            for pi in pinfo_iter:
                if isinstance(pi, dict) and pi.get("iPlayerId"):
                    pinfo_map[str(pi["iPlayerId"])] = {
                        "iPlayerId": str(pi["iPlayerId"]),
                        "sPlayerName": str(pi.get("sPlayerName") or ""),
                        "iPosition": str(pi.get("iPosition") or ""),
                    }

            for m in matches:
                c_match = next((c for c in contests if str(c.get("iMatchId")) == str(m.get("iId"))), None)
                c_id = str(c_match["iId"]) if c_match else str(m.get("iId") or "")
                status = str(c_match.get("iDataStatus", "")) if c_match else ""
                my = next((x for x in my_list if str(x.get("MatchId")) == c_id), None)
                if my:
                    history.append(
                        {
                            "guess_date": g_date,
                            "iId": c_id,
                            "iMatchId": str(m.get("iId") or ""),
                            "iDataStatus": status,
                            "dtDate": str(m.get("dtDate") or ""),
                            "dtTime": str(m.get("dtTime") or ""),
                            "sAwayTeamName": str(m.get("sAwayTeamName") or ""),
                            "sHomeTeamName": str(m.get("sHomeTeamName") or ""),
                            "mydata": my,
                            "player_info": pinfo_map,
                        }
                    )
                if with_ranks and status in ("4", "5") and c_match:
                    rk_res = self.emit("Fk9LZR", {"iCMatchId": c_id, "ddate": str(m.get("dtDate") or "")})
                    rk_list = rk_res.get("ranklist") if isinstance(rk_res.get("ranklist"), list) else []
                    rk_short = rk_res.get("rankshort") if isinstance(rk_res.get("rankshort"), list) else []
                    top1 = rk_list[0] if rk_list else None
                    t4 = rk_short[0] if rk_short else None
                    ranks.append(
                        {
                            "iId": c_id,
                            "iMatchId": str(m.get("iId") or ""),
                            "dtDate": str(m.get("dtDate") or ""),
                            "sAwayTeamName": str(m.get("sAwayTeamName") or ""),
                            "sHomeTeamName": str(m.get("sHomeTeamName") or ""),
                            "top1_score": float(top1["fSumScore"]) if top1 and top1.get("fSumScore") else None,
                            "top1_payout_w": (
                                round(float(top1["iPoint"]) / 10000.0, 4) if top1 and top1.get("iPoint") else None
                            ),
                            "t4_cutoff_score": float(t4["fSumScore"]) if t4 and t4.get("fSumScore") else None,
                            "t4_payout_w": (
                                round(float(t4["iPoint"]) / 10000.0, 4) if t4 and t4.get("iPoint") else None
                            ),
                        }
                    )

        return {
            "captured_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "source_mode": "direct_http",
            "act_id": ACT_ID,
            "nowdate": str(init_data.get("nowdate") or ""),
            "tickets": int(float(init_data.get("point") or 0)),
            "schedule": schedule,
            "pools": pools,
            "history": history,
            "ranks": ranks,
        }

    def fetch_init_and_schedule(self) -> dict[str, Any]:
        """轻量化只读拉取：仅拉取活动初始化（今日开放场次+参与状态+竞猜券）与 7 日官方赛程。"""
        init_data = self.emit("25DM86", {})
        sched_data = self.emit("Ct8nHU", {})
        today_matches = init_data.get("macthList") if isinstance(init_data.get("macthList"), list) else []
        contest_matches = init_data.get("ContestMatches") if isinstance(init_data.get("ContestMatches"), list) else []
        contest_id_by_match = {
            str(c.get("iMatchId") or ""): str(c.get("iId") or "")
            for c in contest_matches
            if isinstance(c, dict)
        }
        enriched_today = []
        for m in today_matches:
            nba_mid = str(m.get("iMatchId") or m.get("iId") or "")
            cid = contest_id_by_match.get(nba_mid) or str(m.get("iId") or "")
            enriched_today.append(
                {
                    **m,
                    "contest_id": cid,
                    "nba_match_id": nba_mid,
                    "already_submitted": int(m.get("issignok") or 0) == 1,
                }
            )
        return {
            "nowdate": str(init_data.get("nowdate") or ""),
            "dtDate": str(init_data.get("dtDate") or ""),
            "tickets": int(float(init_data.get("point") or 0)),
            "today_matches": enriched_today,
            "schedule": sched_data.get("list") if isinstance(sched_data.get("list"), list) else [],
        }

    def fetch_all_history(
        self,
        months: list[str] | None = None,
        with_ranks: bool = False,
        skip_guess_dates: set[str] | None = None,
    ) -> dict[str, Any]:
        """拉取整个活动周期的全部历史参与与结算记录（先按月调 kmsVtb 定位参与日，再逐日调 OSslTF）。"""
        if not months:
            now_bjt = datetime.now(BJT)
            months = []
            y, m = 2026, 10
            while (y, m) <= (now_bjt.year, now_bjt.month):
                months.append(f"{y:04d}-{m:02d}")
                m += 1
                if m > 12:
                    y, m = y + 1, 1

        guess_dates: list[str] = []
        seen_dates: set[str] = set()
        for ym in months:
            res = self.emit("kmsVtb", {"dDate": ym})
            for item in res.get("monthInfo") or []:
                dt_str = str((item or {}).get("dtDate") or "").strip()
                if not dt_str:
                    continue
                try:
                    g_date = (datetime.strptime(dt_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
                except ValueError:
                    continue
                if g_date not in seen_dates:
                    seen_dates.add(g_date)
                    guess_dates.append(g_date)

        guess_dates.sort(reverse=True)
        skip_set = skip_guess_dates or set()
        history: list[dict[str, Any]] = []
        ranks: list[dict[str, Any]] = []

        for g_date in guess_dates:
            if g_date in skip_set:
                continue
            h_res = self.emit("OSslTF", {"dDate": g_date})
            matches = h_res.get("data") if isinstance(h_res.get("data"), list) else []
            contests = h_res.get("ContestMatches") if isinstance(h_res.get("ContestMatches"), list) else []
            my_list = h_res.get("mydata") if isinstance(h_res.get("mydata"), list) else []
            raw_pinfo = h_res.get("playerInfo")
            pinfo_iter = (
                raw_pinfo
                if isinstance(raw_pinfo, list)
                else (list(raw_pinfo.values()) if isinstance(raw_pinfo, dict) else [])
            )
            pinfo_map: dict[str, dict[str, str]] = {}
            for pi in pinfo_iter:
                if isinstance(pi, dict) and pi.get("iPlayerId"):
                    pinfo_map[str(pi["iPlayerId"])] = {
                        "iPlayerId": str(pi["iPlayerId"]),
                        "sPlayerName": str(pi.get("sPlayerName") or ""),
                        "iPosition": str(pi.get("iPosition") or ""),
                    }

            for match in matches:
                c_match = next((c for c in contests if str(c.get("iMatchId")) == str(match.get("iId"))), None)
                c_id = str(c_match["iId"]) if c_match else str(match.get("iId") or "")
                status = str(c_match.get("iDataStatus", "")) if c_match else ""
                my = next((x for x in my_list if str(x.get("MatchId")) == c_id), None)
                if my:
                    history.append(
                        {
                            "guess_date": g_date,
                            "iId": c_id,
                            "iMatchId": str(match.get("iId") or ""),
                            "iDataStatus": status,
                            "dtDate": str(match.get("dtDate") or ""),
                            "dtTime": str(match.get("dtTime") or ""),
                            "sAwayTeamName": str(match.get("sAwayTeamName") or ""),
                            "sHomeTeamName": str(match.get("sHomeTeamName") or ""),
                            "mydata": my,
                            "player_info": pinfo_map,
                        }
                    )
                if with_ranks and status in ("4", "5") and c_match:
                    rk_res = self.emit("Fk9LZR", {"iCMatchId": c_id, "ddate": str(match.get("dtDate") or "")})
                    rk_list = rk_res.get("ranklist") if isinstance(rk_res.get("ranklist"), list) else []
                    rk_short = rk_res.get("rankshort") if isinstance(rk_res.get("rankshort"), list) else []
                    top1 = rk_list[0] if rk_list else None
                    t4 = rk_short[0] if rk_short else None
                    ranks.append(
                        {
                            "iId": c_id,
                            "iMatchId": str(match.get("iId") or ""),
                            "dtDate": str(match.get("dtDate") or ""),
                            "sAwayTeamName": str(match.get("sAwayTeamName") or ""),
                            "sHomeTeamName": str(match.get("sHomeTeamName") or ""),
                            "top1_score": float(top1["fSumScore"]) if top1 and top1.get("fSumScore") else None,
                            "top1_payout_w": (
                                round(float(top1["iPoint"]) / 10000.0, 4) if top1 and top1.get("iPoint") else None
                            ),
                            "t4_cutoff_score": float(t4["fSumScore"]) if t4 and t4.get("fSumScore") else None,
                            "t4_payout_w": (
                                round(float(t4["iPoint"]) / 10000.0, 4) if t4 and t4.get("iPoint") else None
                            ),
                        }
                    )

        return {
            "months": months,
            "guess_dates": guess_dates,
            "history": history,
            "ranks": ranks,
        }

    def submit_lineup(
        self,
        contest_id: str,
        official_player_ids: list[str],
        captain_official_id: str,
        *,
        draft_only: bool = False,
    ) -> dict[str, Any]:
        """向官方网关提交 5 人阵容（kjsW1l）或保存草稿（ZnBZiF）。

        安全校验：
        - 必须是 5 个互不相同的非空官方 iPlayerId，且队长在 5 人之中
        - 正式提交不自动购买竞猜券；若券不足（40001）直接报错返回
        - 登录态过期时抛出 SessionExpiredError 提示重登
        """
        cid = str(contest_id or "").strip()
        pids = [str(x or "").strip() for x in official_player_ids]
        cap = str(captain_official_id or "").strip()
        if not cid:
            raise ValueError("缺少官方场次 MatchId")
        if len(pids) != 5 or any(not p for p in pids) or len(set(pids)) != 5:
            raise ValueError("提交阵容必须包含 5 名互不相同的官方球员 ID")
        if cap not in pids:
            raise ValueError("队长必须在已选 5 名球员之中")

        token = "ZnBZiF" if draft_only else "kjsW1l"
        s_data = {
            "MatchId": cid,
            "player1": pids[0],
            "player2": pids[1],
            "player3": pids[2],
            "player4": pids[3],
            "player5": pids[4],
            "iKingPlayer": cap,
        }

        elapsed = time.monotonic() - self._last_req_ts
        if self.min_interval_sec > 0 and elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_req_ts = time.monotonic()

        payload = self._post_ide(token, s_data, allow_submit=True)
        expired, reason = _is_expired_response(payload)
        if expired:
            raise SessionExpiredError(
                f"官方 QQ 登录态已过期或失效（{reason}）。"
                "请在 ego-browser 重新扫码/授权登录活动页，然后运行：\n"
                "  python3 tools/nba_official_sync.py --save-session"
            )

        ret = str(payload.get("iRet", payload.get("ret", ""))).strip()
        jdata = payload.get("jData") if isinstance(payload.get("jData"), dict) else {}
        inner_ret = str(jdata.get("iRet", ret)).strip()
        msg = str(jdata.get("sMsg") or payload.get("sMsg") or "").strip()

        if ret == "40001" or inner_ret == "40001":
            raise OfficialApiError("官方竞猜券不足（iRet=40001），未提交阵容，请先在活动页领取或购买竞猜券")
        if ret not in ("", "0") or inner_ret not in ("", "0"):
            raise OfficialApiError(f"官方提交失败（iRet={inner_ret or ret}）：{msg or '未知错误'}")

        return {
            "ok": True,
            "draft_only": draft_only,
            "contest_id": cid,
            "player_ids": pids,
            "captain_id": cap,
            "message": msg or ("临时草稿保存成功" if draft_only else "队伍提交成功"),
            "raw": jdata,
        }

    def buy_ticket_with_contract_fee(self, buy_num: int = 1) -> dict[str, Any]:
        """使用合同费购买官方竞猜券（Token rhngzG / iChartId=621122，含道聚城必需 _app_id=1003，单次硬上限 5 张防误扣）。"""
        qty = int(buy_num)
        if qty < 1 or qty > 5:
            raise ValueError(f"单次购买竞猜券数量必须在 1~5 之间，收到: {buy_num}")

        s_data = {
            "_app_id": "1003",
            "djcActId": "47729",
            "gameId": "nba2kx",
            "propid": "1667471",
            "buyNum": str(qty),
            "jifen_dikou": "0",
            "jifen_amount": "0",
            "paytype": "1",
            "apptype": "4",
        }

        payload: dict[str, Any] = {}
        for attempt in range(2):
            elapsed = time.monotonic() - self._last_req_ts
            if self.min_interval_sec > 0 and elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
            self._last_req_ts = time.monotonic()

            payload = self._post_ide("rhngzG", s_data, allow_buy_ticket=True)
            expired, reason = _is_expired_response(payload)
            if expired:
                raise SessionExpiredError(
                    f"官方 QQ 登录态已过期或失效（{reason}）。"
                    "请在 ego-browser 重新扫码/授权登录活动页，然后运行：\n"
                    "  python3 tools/nba_official_sync.py --save-session"
                )
            ret = str(payload.get("iRet", payload.get("ret", ""))).strip()
            if ret == "110001" and attempt == 0:
                time.sleep(2.5)
                continue
            break

        ret = str(payload.get("iRet", payload.get("ret", ""))).strip()
        details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
        mod_ret = details.get("modRet") if isinstance(details.get("modRet"), dict) else {}
        jdata = (
            payload.get("jData")
            if isinstance(payload.get("jData"), dict)
            else (
                details.get("jData")
                if isinstance(details.get("jData"), dict)
                else (mod_ret.get("jData") if isinstance(mod_ret.get("jData"), dict) else {})
            )
        )
        inner_ret = str(jdata.get("ret", jdata.get("iRet", details.get("iRet", ret)))).strip()
        msg = str(
            jdata.get("msg")
            or jdata.get("sMsg")
            or details.get("sMsg")
            or payload.get("sMsg")
            or ""
        ).strip()

        if ret not in ("", "0") or inner_ret not in ("", "0"):
            raise OfficialApiError(f"合同费购买竞猜券失败（iRet={inner_ret or ret}）：{msg or '未知错误'}")

        return {
            "ok": True,
            "bought": qty,
            "message": msg or f"已使用合同费购买竞猜券×{qty}",
            "raw": jdata,
        }
