"""Evo-2K 本地战绩面板（Flask）。

提供 4 个核心页面 + JSON API：
- `/`          街头总览（胜率、场均数据、TS%/eFG%、段位星级走势、常用球星、最佳搭档）
- `/matches`   街头战绩明细（筛选、6 人完整 Box Score、待确认核对修正、战神卡 SVG、导出 CSV）
- `/ledger`    搭档/对手战绩簿（同队/对手统计、预设与自定义标签、备注、遇熟人速查）
- `/settings`  本机设置（我的昵称、WGC/低频采集、加载/清空演示数据）
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from urllib.parse import urlparse
from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, send_from_directory, url_for

from . import __version__
from .nba_data import BJT, today_bjt_str
from . import nba_hupu
from .nba_names import fetch_or_get_headshot_path, get_player_cn_name
from .nba_official import (
    build_day_review_hupu_text,
    build_match_review_hupu_summary,
    build_model_review_hupu_summary,
    build_profit_hupu_summary,
    normalize_cn_name,
)
from .nba_operators import (
    OPERATOR_SPECS,
    build_operator_view_models,
    config_fingerprint,
    default_operators_config,
    merge_operators_config,
    normalize_operators_config,
)
from .nba_rules import DEFAULT_SALARY_MODEL, REWARD_TIERS, SLOT_CN_LABEL
from .nba_scheduler import DailyNbaScheduler
from .nba_service import NbaDailyService
from .nba_comparison import summary as comparison_summary
from .paths import BACKTEST_DIR, PANEL_DIR, get_data_dir, load_json_config, load_nba_daily_config, load_settings, save_nba_daily_config, save_settings
from .share_card import render_match_share_svg
from .storage import Storage

PRESET_TAGS = ["黄金搭档", "传球好", "防守大闸", "稳定射手", "开黑常客", "独狼避坑", "挂机消极", "硬茬对手"]


def create_app(storage: Storage | None = None, start_scheduler: bool = False) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(PANEL_DIR / "templates"),
        static_folder=str(PANEL_DIR / "static"),
    )
    db = storage or Storage()
    nba_service = NbaDailyService(db)
    app.config["STORAGE"] = db
    app.config["NBA_SERVICE"] = nba_service

    if start_scheduler:
        scheduler = DailyNbaScheduler(nba_service)
        scheduler.start()
        app.config["NBA_SCHEDULER"] = scheduler

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        return {
            "app_version": __version__,
            "preset_tags": PRESET_TAGS,
            "ranks_cfg": load_json_config("ranks.json"),
        }

    app.jinja_env.globals["lineup_card_payload"] = nba_hupu.card_payload
    app.jinja_env.globals["lineup_choices"] = nba_hupu.lineup_choices
    app.jinja_env.globals["lineup_signature"] = nba_hupu.lineup_signature

    @app.template_filter("cn_name")
    def _cn_name_filter(val: str | None) -> str:
        return get_player_cn_name(str(val or ""))

    @app.template_filter("slot_cn")
    def _slot_cn_filter(val: str | None) -> str:
        k = str(val or "").upper()
        return SLOT_CN_LABEL.get(k, k)

    @app.route("/")
    def overview():
        queue_type = request.args.get("queue", "all")
        stats = db.get_overview_stats(mode="street_3v3", queue_type=queue_type)
        return render_template("overview.html", active="overview", queue_type=queue_type, stats=stats)

    @app.route("/matches")
    def matches():
        queue_type = request.args.get("queue", "all")
        only_review = request.args.get("review") == "1"
        rows = db.list_matches(mode="street_3v3", queue_type=queue_type, only_review=only_review, limit=200)
        selected_id = request.args.get("id", type=int)
        detail = db.get_match_detail(selected_id) if selected_id else (db.get_match_detail(rows[0]["match_id"]) if rows else None)
        return render_template(
            "matches.html",
            active="matches",
            queue_type=queue_type,
            only_review=only_review,
            matches=rows,
            detail=detail,
        )

    @app.route("/matches/<int:match_id>/review", methods=["POST"])
    def review_match(match_id: int):
        form = request.form
        updates: dict[str, Any] = {
            "needs_review": 0,
            "review_note": "",
        }
        if form.get("result") in ("W", "L"):
            updates["result"] = form["result"]
        for int_key in ("my_score", "opp_score", "rank_stars", "star_delta"):
            raw = form.get(int_key, "").strip()
            if raw != "":
                try:
                    updates[int_key] = int(raw)
                except ValueError:
                    pass
        if form.get("rank_tier", "").strip():
            updates["rank_tier"] = form["rank_tier"].strip()
        if form.get("rank_division") is not None:
            updates["rank_division"] = form["rank_division"].strip()
        if form.get("my_star", "").strip():
            updates["my_star"] = form["my_star"].strip()
        updates["is_mvp"] = 1 if form.get("is_mvp") == "1" else 0

        db.update_match_review(match_id, updates)
        return redirect(url_for("matches", id=match_id))

    @app.route("/matches/<int:match_id>/delete", methods=["POST"])
    def delete_match(match_id: int):
        db.delete_match(match_id)
        return redirect(url_for("matches"))

    @app.route("/matches/<int:match_id>/share.svg")
    def match_share_svg(match_id: int):
        detail = db.get_match_detail(match_id)
        if not detail:
            return Response("Match not found", status=404)
        svg = render_match_share_svg(detail)
        return Response(svg, mimetype="image/svg+xml")

    @app.route("/matches/<int:match_id>/evidence")
    def match_evidence(match_id: int):
        detail = db.get_match_detail(match_id)
        if not detail or not detail.get("evidence_path"):
            return Response("No evidence image", status=404)
        path = Path(detail["evidence_path"])
        if not path.is_file():
            return Response("Evidence file missing", status=404)
        return send_file(path)

    @app.route("/export/matches.csv")
    def export_csv():
        csv_text = db.export_matches_csv(mode="street_3v3")
        return Response(
            "\ufeff" + csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=evo2k_street_matches.csv"},
        )

    @app.route("/ledger")
    def ledger():
        relation = request.args.get("relation", "all")
        search = request.args.get("q", "").strip()
        tag = request.args.get("tag", "").strip()
        sort = request.args.get("sort", "games")
        players = db.query_ledger(relation=relation, search=search, tag=tag, sort=sort)
        return render_template(
            "ledger.html",
            active="ledger",
            relation=relation,
            search=search,
            tag=tag,
            sort=sort,
            players=players,
        )

    @app.route("/ledger/update", methods=["POST"])
    def update_ledger():
        nickname = request.form.get("nickname", "").strip()
        tags_raw = request.form.get("tags", "")
        note = request.form.get("note", "")
        if nickname:
            db.upsert_player_ledger(nickname=nickname, tags=tags_raw, note=note)
        return redirect(request.form.get("next") or url_for("ledger"))

    @app.route("/api/ledger/lookup")
    def api_ledger_lookup():
        """本地熟人速查 API：?names=玩家A,玩家B,玩家C"""
        raw = request.args.get("names", "")
        names = [n.strip() for n in raw.replace("，", ",").split(",") if n.strip()]
        return jsonify({"matches": db.lookup_known_players(names)})

    @app.route("/api/overview")
    def api_overview():
        queue_type = request.args.get("queue", "all")
        return jsonify(db.get_overview_stats(mode="street_3v3", queue_type=queue_type))

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        if request.method == "POST":
            action = request.form.get("action", "save")
            if action == "save":
                nick = request.form.get("my_nickname", "").strip()
                aliases = [
                    x.strip()
                    for x in request.form.get("my_aliases", "").replace("，", ",").split(",")
                    if x.strip()
                ]
                backend = request.form.get("backend", "wgc")
                try:
                    poll = max(0.8, float(request.form.get("poll_interval_sec", "1.2")))
                except ValueError:
                    poll = 1.2
                save_settings(
                    {
                        "player": {"my_nickname": nick, "my_aliases": aliases},
                        "capture": {
                            "backend": backend,
                            "poll_interval_sec": poll,
                            "save_all_screenshots": request.form.get("save_all_screenshots") == "1",
                        },
                    }
                )
            elif action == "seed_demo":
                from tools.demo_data import seed_demo_data

                seed_demo_data(db)
            elif action == "clear_all":
                db.clear_all_data()
            return redirect(url_for("settings"))

        cfg = load_settings()
        screen_cfg = load_json_config("screens_street.json")
        box_cfg = load_json_config("box_score_street.json")
        return render_template(
            "settings.html",
            active="settings",
            cfg=cfg,
            calibrated=bool(screen_cfg.get("calibrated") and box_cfg.get("calibrated")),
            db_path=str(db.db_path),
        )

    def _load_walkforward_report() -> dict[str, Any] | None:
        report_path = get_data_dir() / "walkforward_report.json"
        if not report_path.is_file():
            return None
        try:
            with report_path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def _is_same_origin_write() -> bool:
        """轻量本地同源防护：若浏览器带了 Origin / Referer，必须与当前 Host 一致，防止跨站请求伪造。"""
        host = (request.host or "").lower()
        for hdr in ("Origin", "Referer"):
            val = request.headers.get(hdr)
            if val:
                parsed = urlparse(val)
                if (parsed.netloc or "").lower() != host:
                    return False
        return True

    @app.route("/nba-operators", methods=["GET", "POST"])
    def nba_operators():
        if request.method == "POST":
            if not _is_same_origin_write():
                return Response("Forbidden: cross-origin request rejected", status=403)
            form = request.form
            raw_ops: dict[str, dict[str, Any]] = {}
            for spec in OPERATOR_SPECS:
                k = spec.key
                enabled = form.get(f"op__{k}__enabled") == "1"
                if spec.kind == "bool":
                    val: Any = form.get(f"op__{k}__value") == "1"
                    raw_ops[k] = {
                        "enabled": enabled,
                        "value": val,
                        "range_min": 0.0,
                        "range_max": 1.0,
                        "step": 1.0,
                    }
                else:
                    raw_ops[k] = {
                        "enabled": enabled,
                        "value": form.get(f"op__{k}__value", spec.default),
                        "range_min": form.get(f"op__{k}__range_min", spec.range_min),
                        "range_max": form.get(f"op__{k}__range_max", spec.range_max),
                        "step": form.get(f"op__{k}__step", spec.step),
                    }
            normalized = normalize_operators_config(raw_ops)
            save_nba_daily_config(
                {
                    "operators": normalized,
                    "injury_policy": {
                        "returning_minute_factor": normalized["returning_minute_factor"]["value"],
                        "questionable_risk_factor": normalized["questionable_risk_factor"]["value"],
                    },
                }
            )
            return redirect(url_for("nba_operators", saved="1"))

        cfg = load_nba_daily_config()
        wf_report = _load_walkforward_report()
        cur_fp = config_fingerprint(cfg)
        report_is_stale = bool(
            wf_report and wf_report.get("config_fingerprint") and wf_report.get("config_fingerprint") != cur_fp
        )
        return render_template(
            "nba_operators.html",
            active="nba_operators",
            operator_groups=build_operator_view_models(cfg),
            wf_report=wf_report,
            report_is_stale=report_is_stale,
            config_fp=cur_fp,
            saved=request.args.get("saved") == "1",
            reset_done=request.args.get("reset") == "1",
        )

    @app.route("/nba-operators/reset", methods=["POST"])
    def nba_operators_reset():
        if not _is_same_origin_write():
            return Response("Forbidden: cross-origin request rejected", status=403)
        defaults = default_operators_config()
        save_nba_daily_config(
            {
                "operators": defaults,
                "injury_policy": {
                    "returning_minute_factor": defaults["returning_minute_factor"]["value"],
                    "questionable_risk_factor": defaults["questionable_risk_factor"]["value"],
                },
            }
        )
        return redirect(url_for("nba_operators", reset="1"))

    @app.route("/api/nba/operators", methods=["GET", "POST"])
    def api_nba_operators():
        if request.method == "POST":
            if not _is_same_origin_write():
                return jsonify({"ok": False, "error": "跨站请求被拒绝"}), 403
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                return jsonify({"ok": False, "error": "请求体必须为合法 JSON 对象"}), 400
            patch = payload.get("operators", payload)
            if not isinstance(patch, dict) or not patch:
                return jsonify({"ok": False, "error": "缺少待更新的 operators 对象"}), 400
            try:
                existing = load_nba_daily_config().get("operators")
                normalized = merge_operators_config(existing, patch, strict=True)
            except ValueError as e:
                return jsonify({"ok": False, "error": str(e)}), 400
            save_nba_daily_config(
                {
                    "operators": normalized,
                    "injury_policy": {
                        "returning_minute_factor": normalized["returning_minute_factor"]["value"],
                        "questionable_risk_factor": normalized["questionable_risk_factor"]["value"],
                    },
                }
            )
            return jsonify({"ok": True, "operators": normalized, "config_fingerprint": config_fingerprint(load_nba_daily_config())})
        cfg = load_nba_daily_config()
        return jsonify(
            {
                "operators": normalize_operators_config(cfg.get("operators")),
                "groups": build_operator_view_models(cfg),
                "config_fingerprint": config_fingerprint(cfg),
            }
        )

    # =====================================================================
    # 2KOL2「今日NBA」每日阵容选择推荐页面与 API
    # =====================================================================

    @app.route("/nba-daily")
    def nba_daily():
        default_pred_date = nba_service.default_predict_date()
        slate_date = (request.args.get("date") or "").strip() or default_pred_date
        notice = (request.args.get("notice") or "").strip()
        error = (request.args.get("error") or "").strip()

        cfg = nba_service.get_config()
        all_games = nba_service.list_games_for_display(slate_date)
        official_status = nba_service.get_official_status()
        official_date_meta = (official_status.get("matches_by_date") or {}).get(slate_date) or {}
        plans = db.submit_plans(slate_date)
        plan_deadline = nba_service.plan_deadline(slate_date)
        for g in all_games:
            g["official_meta"] = official_date_meta.get(g["game_key"]) or {}
            g["submit_plan"] = plans.get(g["game_key"], {})
            g["plan_until"] = plan_deadline.strftime("%m-%d %H:%M")
            g["can_plan"] = (datetime.now(BJT) < plan_deadline and not g["locked"]
                             and g["game_state"] == "pre" and not g.get("submitted_at")
                             and not g["official_meta"].get("already_submitted"))
            if g.get("review"):
                g["model_hupu"] = build_model_review_hupu_summary(g)

        official_only_cfg = bool(cfg.get("schedule", {}).get("official_games_only", False))
        show_all_games = (request.args.get("all_games") or "").strip() == "1"
        if official_only_cfg and not show_all_games:
            if official_date_meta:
                games = [g for g in all_games if g["game_key"] in official_date_meta]
            else:
                sel_only = [g for g in all_games if g["selected"]]
                games = sel_only if sel_only else all_games
        else:
            games = all_games

        selected_games = [g for g in games if g["selected"]]
        available_dates = db.list_nba_dates(limit=14)
        for d_must in (default_pred_date, today_bjt_str(), slate_date):
            if d_must and d_must not in available_dates:
                available_dates = [d_must, *available_dates]
        available_dates = sorted(set(available_dates), reverse=True)
        samples = db.list_nba_salary_samples(limit=50)
        run_log = db.get_nba_scheduler_run(slate_date, task_type="predict")
        review_run_log = db.get_nba_scheduler_run(slate_date, task_type="review")
        recent_runs = db.list_nba_scheduler_runs(limit=6)
        profit_summary = db.get_nba_profit_summary(slate_date=slate_date, limit=100)
        backtest_report = nba_service.run_backtest(limit=200)

        return render_template(
            "nba_daily.html",
            active="nba_daily",
            slate_date=slate_date,
            today_bjt=today_bjt_str(),
            tomorrow_bjt=default_pred_date,
            available_dates=available_dates,
            games=games,
            all_games_count=len(all_games),
            selected_games=selected_games,
            prediction=nba_hupu.build_prediction_post(slate_date, selected_games),
            hupu_record=db.hupu_post_status(slate_date),
            hupu_configured=bool(nba_hupu.api.credentials()),
            can_post=all(g["game_state"] == "pre" and not g["locked"] and g["deadline"]
                         and not g.get("review") for g in selected_games),
            official_status=official_status,
            official_date_meta=official_date_meta,
            show_all_games=show_all_games,
            nba_cfg=cfg,
            salary_samples=samples,
            run_log=run_log,
            review_run_log=review_run_log,
            recent_runs=recent_runs,
            profit_summary=profit_summary,
            backtest_report=backtest_report,
            performance=nba_service.performance(),
            comparison_summary=comparison_summary(db),
            reward_tiers=REWARD_TIERS,
            notice=notice,
            error=error,
        )

    @app.post("/nba-daily/hupu")
    def nba_daily_hupu():
        if (not _is_same_origin_write() or request.remote_addr not in {"127.0.0.1", "::1"}
                or request.host.split(":")[0] not in {"localhost", "127.0.0.1"}
                or not request.is_json):
            return jsonify(message="仅允许本机同源操作"), 403
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(message="参数错误"), 400
        action = payload.get("action")
        if action == "schedule" and isinstance(payload.get("enabled"), bool):
            enabled = payload["enabled"]
            nba_service.update_config({"schedule": {"hupu_enabled": enabled}})
            message = "已关闭自动发帖"
            if enabled:
                message = ("已开启每天 10:00 接口发帖" if nba_hupu.api.credentials()
                           else "已开启每天 10:00 生成图文稿，配置接口授权后将自动发布。")
            return jsonify(status="saved", message=message)
        if action == "check":
            status, message = nba_hupu.api.check_access(nba_hupu.api.credentials())
        elif action == "publish" and payload.get("digest"):
            try:
                day = date.fromisoformat(str(payload.get("date"))).isoformat()
            except ValueError:
                return jsonify(message="比赛日期无效"), 400
            status, message = nba_hupu.publish_prediction(
                nba_service, day, datetime.now(BJT), digest=payload["digest"],
                show_all=payload.get("show_all") is True,
            )
        else:
            return jsonify(message="操作无效"), 400
        return jsonify(status=status, message=message)

    @app.route("/api/nba/headshot/<player_id>.png")
    def api_nba_headshot(player_id: str):
        path = fetch_or_get_headshot_path(player_id)
        if path and path.is_file():
            res = send_file(path, mimetype="image/png")
            res.headers["Cache-Control"] = "public, max-age=604800"
            return res
        # ESPN 无照片时返回风格统一的 Arena 球员剪影 SVG，确保绝不出现裂图
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
            '<rect width="120" height="120" rx="14" fill="#181c28"/>'
            '<circle cx="60" cy="44" r="21" fill="#3a4156"/>'
            '<path d="M22 114c4-24 18-38 38-38s34 14 38 38" fill="#3a4156"/>'
            "</svg>"
        )
        return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.route("/nba-daily/review", methods=["POST"])
    def nba_daily_review():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        game_key = (request.form.get("game_key") or "").strip()
        next_url = (request.form.get("next_url") or "").strip()
        target_endpoint = "nba_review" if next_url.startswith("/nba-review") else "nba_daily"
        try:
            if game_key:
                res = nba_service.review_game(slate_date, game_key)
                if res["status"] == "ok":
                    return redirect(url_for(target_endpoint, date=slate_date, notice=f"复盘完成：{res['message']}"))
                return redirect(url_for(target_endpoint, date=slate_date, error=res["message"]))
            out = nba_service.review_date(slate_date, only_selected=True, trigger_type="manual_review")
            if out["reviewed"] == 0 and out["pending"] > 0:
                return redirect(url_for("nba_daily", date=slate_date, error=f"当日 {out['pending']} 场比赛尚未结束，请完赛后（或等 15:00 自动复盘）再试"))
            if out["errors"]:
                return redirect(url_for("nba_daily", date=slate_date, error=f"复盘 {out['reviewed']} 场成功，部分异常：{'; '.join(out['errors'])}"))
            return redirect(url_for("nba_daily", date=slate_date, notice=f"已完成 {out['reviewed']} 场完赛数据复盘"))
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=f"复盘失败：{exc}"))

    @app.route("/nba-daily/sync", methods=["POST"])
    def nba_daily_sync():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        try:
            games = nba_service.sync_schedule(slate_date)
            return redirect(url_for("nba_daily", date=slate_date, notice=f"已同步 {slate_date} 共 {len(games)} 场 NBA 赛程"))
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=f"同步赛程失败：{exc}"))

    @app.route("/nba-daily/set-games", methods=["POST"])
    def nba_daily_set_games():
        slate_date = (request.form.get("slate_date") or "").strip() or nba_service.default_predict_date()
        mode = request.form.get("mode", "checkbox")
        if mode == "checkbox":
            selected_keys = request.form.getlist("game_keys")
            refresh_now = request.form.get("refresh_now") == "1"
            if refresh_now and not selected_keys:
                return redirect(url_for("nba_daily", date=slate_date, error="请先勾选至少 1 场比赛后再点击「设定并预测」"))
            db.set_nba_slate_selection(slate_date, selected_keys)
            if refresh_now:
                try:
                    out = nba_service.refresh_date(slate_date, only_selected=True, trigger_type="manual_select")
                    if out["errors"]:
                        return redirect(
                            url_for(
                                "nba_daily",
                                date=slate_date,
                                error=f"已选定 {len(selected_keys)} 场，预测成功 {out['refreshed']} 场，部分失败：{'; '.join(out['errors'])}",
                            )
                        )
                    return redirect(
                        url_for(
                            "nba_daily",
                            date=slate_date,
                            notice=f"已选定 {len(selected_keys)} 场比赛，并完成 {out['refreshed']} 场阵容预测",
                        )
                    )
                except Exception as exc:
                    return redirect(url_for("nba_daily", date=slate_date, error=f"设定成功但预测失败：{exc}"))
            return redirect(url_for("nba_daily", date=slate_date, notice=f"已保存待预测队列（已勾选 {len(selected_keys)} 场）"))

        raw_text = request.form.get("matchups_text", "")
        replace = request.form.get("replace_selection", "1") == "1"
        res = nba_service.add_matchups_from_text(slate_date, raw_text, replace_selection=replace)
        added_cnt = len(res["added"])
        if added_cnt == 0:
            return redirect(url_for("nba_daily", date=slate_date, error="未能识别对阵，请先同步赛程后直接勾选比赛"))
        msg = f"已加入 {added_cnt} 场待预测比赛"
        if res["unrecognized"]:
            msg += f"（未识别：{', '.join(res['unrecognized'])}）"
        if request.form.get("refresh_now") == "1":
            out = nba_service.refresh_date(slate_date, only_selected=True, trigger_type="manual_add")
            msg += f"，已立即生成 {out['refreshed']} 场阵容推荐"
        return redirect(url_for("nba_daily", date=slate_date, notice=msg))

    @app.route("/nba-daily/refresh", methods=["POST"])
    def nba_daily_refresh():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        game_key = (request.form.get("game_key") or "").strip()
        try:
            if game_key:
                nba_service.refresh_game(slate_date, game_key)
                return redirect(url_for("nba_daily", date=slate_date, notice=f"已刷新 {game_key} 伤病名单与最优阵容"))
            out = nba_service.refresh_date(slate_date, only_selected=True, trigger_type="manual")
            if out["errors"]:
                return redirect(url_for("nba_daily", date=slate_date, error=f"刷新 {out['refreshed']} 场成功，部分失败：{'; '.join(out['errors'])}"))
            return redirect(url_for("nba_daily", date=slate_date, notice=f"已刷新 {out['refreshed']} 场比赛的伤病与推荐阵容"))
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=f"刷新失败：{exc}"))

    @app.route("/nba-daily/delete-game", methods=["POST"])
    def nba_daily_delete_game():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        game_key = (request.form.get("game_key") or "").strip()
        if game_key:
            db.delete_nba_slate_game(slate_date, game_key)
        return redirect(url_for("nba_daily", date=slate_date, notice=f"已移除比赛 {game_key}"))

    @app.route("/nba-daily/override", methods=["POST"])
    def nba_daily_override():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        game_key = (request.form.get("game_key") or "").strip()
        player_id = (request.form.get("player_id") or "").strip()
        player_name = (request.form.get("player_name") or "").strip()
        team = (request.form.get("team") or "").strip()
        raw_sal = (request.form.get("override_salary") or "").strip()
        raw_pos = (request.form.get("override_positions") or "").strip()
        raw_status = (request.form.get("override_status") or "").strip()
        raw_l10 = (request.form.get("l10_avg_power") or "").strip()

        ov_sal: int | None = None
        if raw_sal:
            try:
                ov_sal = int(float(raw_sal))
            except ValueError:
                ov_sal = None
        l10_val: float | None = None
        if raw_l10:
            try:
                l10_val = float(raw_l10)
            except ValueError:
                l10_val = None

        if player_id and game_key:
            nba_service.save_player_override_and_reoptimize(
                slate_date=slate_date,
                game_key=game_key,
                player_id=player_id,
                player_name=player_name,
                team=team,
                l10_avg_power=l10_val,
                override_salary=ov_sal,
                override_positions=raw_pos,
                override_status=raw_status,
                record_salary_sample=True,
            )
            return redirect(url_for("nba_daily", date=slate_date, notice=f"已更新 {player_name} 覆盖设置并即时重算 {game_key}"))
        return redirect(url_for("nba_daily", date=slate_date))

    @app.route("/nba-daily/salary-model", methods=["POST"])
    def nba_daily_salary_model():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        action = request.form.get("action", "")
        try:
            if action == "add_sample":
                pname = (request.form.get("player_name") or "").strip()
                l10_p = float(request.form.get("l10_avg_power") or 0)
                act_s = int(float(request.form.get("actual_salary") or 0))
                if not pname or l10_p <= 0 or act_s <= 0:
                    raise ValueError("请填写球员名、近 10 场战力值和游戏内真实工资")
                db.add_nba_salary_sample(slate_date, pname, l10_p, act_s)
                return redirect(url_for("nba_daily", date=slate_date, notice=f"已记录实盘工资样本：{pname}（{l10_p} → {act_s:,}）"))
            if action == "delete_sample":
                sid = int(request.form.get("sample_id") or 0)
                db.delete_nba_salary_sample(sid)
                return redirect(url_for("nba_daily", date=slate_date, notice="已删除该工资样本"))
            if action == "calibrate":
                model = nba_service.calibrate_salary_from_samples(slate_date=slate_date)
                if model.get("note"):
                    return redirect(url_for("nba_daily", date=slate_date, notice=model["note"]))
                return redirect(
                    url_for(
                        "nba_daily",
                        date=slate_date,
                        notice=(
                            f"反推校准完成：工资 ≈ {model['slope']} × 队近10场战力 + {model['intercept']}"
                            f"（步长 {model['step']}，R²={model['r_squared']}，平均误差 {model['mae']}）"
                        ),
                    )
                )
            if action == "reset_model":
                nba_service.update_config({"salary_model": dict(DEFAULT_SALARY_MODEL)})
                nba_service.reoptimize_date_from_cache(slate_date)
                return redirect(url_for("nba_daily", date=slate_date, notice="已恢复默认推算公式并重算今日缓存阵容"))
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=str(exc)))
        return redirect(url_for("nba_daily", date=slate_date))

    @app.route("/nba-daily/schedule", methods=["POST"])
    def nba_daily_schedule():
        slate_date = (request.form.get("slate_date") or "").strip() or nba_service.default_predict_date()
        enabled = request.form.get("enabled") == "1"
        daily_time = (request.form.get("daily_time") or "09:30").strip()
        predict_day_offset = int(request.form.get("predict_day_offset") or 1)
        review_enabled = request.form.get("review_enabled") == "1"
        review_time = (request.form.get("review_time") or "15:00").strip()
        exclude_q = request.form.get("exclude_questionable_default") == "1"
        raw_ret_factor = (request.form.get("returning_minute_factor") or "0.78").strip()
        try:
            ret_factor = max(0.5, min(1.0, float(raw_ret_factor)))
        except ValueError:
            ret_factor = 0.78
        try:
            reserve = int(request.form.get("salary_reserve", 0))
            lock_minutes = int(request.form.get("lock_minutes", 0))
            if not 0 <= reserve <= 85000 or not 0 <= lock_minutes <= 180:
                raise ValueError
        except ValueError:
            return redirect(url_for("nba_daily", date=slate_date, error="请检查预留工资与截止时间"))
        official_games_only = request.form.get("official_games_only") == "1"
        auto_submit_enabled = request.form.get("auto_submit_enabled") == "1"
        auto_submit_time = (request.form.get("auto_submit_time") or "10:00").strip()
        nba_service.update_config(
            {
                "rules": {"salary_reserve": reserve},
                "schedule": {
                    "live_enabled": request.form.get("live_enabled") == "1",
                    "lock_minutes": lock_minutes,
                    "enabled": enabled,
                    "daily_time": daily_time,
                    "official_games_only": official_games_only,
                    "auto_submit_enabled": auto_submit_enabled,
                    "auto_submit_time": auto_submit_time,
                    "predict_day_offset": predict_day_offset,
                    "review_enabled": review_enabled,
                    "review_time": review_time,
                },
                "injury_policy": {
                    "exclude_questionable_default": exclude_q,
                    "returning_minute_factor": ret_factor,
                },
            }
        )
        nba_service.reoptimize_date_from_cache(slate_date)
        day_lbl = "次日(T+1)" if predict_day_offset == 1 else "当日(T)"
        submit_lbl = f" / 每日 {auto_submit_time} 按各场设置自动提交" if auto_submit_enabled else ""
        return redirect(
            url_for(
                "nba_daily",
                date=slate_date,
                notice=f"已保存策略（每日 {daily_time} 预测{day_lbl}{submit_lbl} / 每日 {review_time} 复盘 / 复出限时 ×{ret_factor:.2f}）",
            )
        )

    @app.route("/nba-daily/sync-official", methods=["POST"])
    def nba_daily_sync_official():
        slate_date = (request.form.get("slate_date") or "").strip() or nba_service.default_predict_date()
        try:
            res = nba_service.sync_official_games(slate_date=slate_date, refresh_now=True)
            g_cnt = len(res.get("official_games") or [])
            return redirect(
                url_for(
                    "nba_daily",
                    date=res.get("slate_date") or slate_date,
                    notice=f"已同步官方今日NBA活动赛程（{g_cnt} 场官方比赛，剩余竞猜券 {res.get('tickets', 0)} 张）并完成最优阵容重算",
                )
            )
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=str(exc)))

    def official_review_rows(slate_date, history, games):
        games_by_key = {g["game_key"]: g for g in games}
        # 构建 中文名 -> ESPN player_id/team_cn/salary 映射，用于给官方实盘复盘卡片配真实头像
        player_lookup: dict[str, dict[str, Any]] = {}
        for g in games:
            rec = g.get("recommendation") or {}
            for grp_key in ("available_players", "excluded_players"):
                for p in rec.get(grp_key) or []:
                    cn = normalize_cn_name(str(p.get("name_cn") or get_player_cn_name(p.get("name", ""))))
                    if cn and cn not in player_lookup:
                        player_lookup[cn] = {
                            "player_id": str(p.get("player_id") or ""),
                            "team_cn": str(p.get("team_cn") or ""),
                            "salary": p.get("salary"),
                        }
            for p in g.get("raw_players") or []:
                cn = normalize_cn_name(str(p.get("name_cn") or get_player_cn_name(p.get("name", ""))))
                if cn and cn not in player_lookup:
                    player_lookup[cn] = {
                        "player_id": str(p.get("player_id") or ""),
                        "team_cn": str(p.get("team_cn") or ""),
                        "salary": p.get("salary"),
                    }
        # 兜底：从历史技术统计库补齐更早场次（10/11月）的球员头像 ID
        try:
            with db._connect() as conn:
                for r in conn.execute(
                    "SELECT DISTINCT player_id, player_name, team FROM nba_hist_player_stats"
                ).fetchall():
                    cn = normalize_cn_name(get_player_cn_name(str(r["player_name"] or "")))
                    if cn and cn not in player_lookup:
                        player_lookup[cn] = {
                            "player_id": str(r["player_id"] or ""),
                            "team_cn": "",
                            "salary": None,
                        }
        except Exception:
            pass

        comparisons = db.comparison_groups(slate_date)
        rows = []
        for h in history:
            if h.get("slate_date") != slate_date:
                continue
            key = h["game_key"]
            game = dict(games_by_key.get(key) or {})
            official = (comparisons.get((slate_date, key)) or {}).get("官方实盘") or {}
            if official.get("verified"):
                game["official_review_ids"] = {s["slot"]: s for s in official["slots"]}
            frozen = db.pregame(slate_date, key)
            if frozen and str(frozen["snapshot"].get("event")) == str(game.get("espn_event_id")):
                game["official_pregame"] = frozen["snapshot"].get("rec")
            rows.append({
                **h, "hupu": build_match_review_hupu_summary(
                    h, player_lookup=player_lookup, game=game,
                    boxscore=db.get_nba_review_boxscore(slate_date, key),
                ),
            })
        return rows

    @app.route("/api/nba/official/review")
    def api_nba_official_review():
        slate_date = (request.args.get("date") or "").strip() or today_bjt_str()
        games = nba_service.list_games_for_display(slate_date)
        rows = official_review_rows(slate_date, db.list_nba_official_history(limit=500), games)
        return jsonify({"slate_date": slate_date, "entries": rows})

    @app.route("/nba-review")
    def nba_review():
        all_history = db.list_nba_official_history(limit=500)
        hist_dates = sorted({h["slate_date"] for h in all_history if h.get("slate_date")}, reverse=True)
        settled_hist_dates = sorted({h["slate_date"] for h in all_history if h.get("settled") and h.get("slate_date")}, reverse=True)
        slate_dates = db.list_nba_dates(limit=30)
        available_dates = sorted(set(hist_dates + slate_dates + [today_bjt_str()]), reverse=True)
        # 默认落到最近一个“已有完赛复盘或已结算记录”的日期，避免落到明日未开赛日期
        default_date = ""
        for cand_d in available_dates:
            if cand_d > today_bjt_str():
                continue
            cand_games = db.list_nba_slate_games(cand_d)
            if any(g.get("review") for g in cand_games):
                default_date = cand_d
                break
        if not default_date:
            default_date = settled_hist_dates[0] if settled_hist_dates else (hist_dates[0] if hist_dates else today_bjt_str())
        slate_date = (request.args.get("date") or "").strip() or default_date
        if slate_date not in available_dates:
            available_dates = sorted(set([slate_date, *available_dates]), reverse=True)

        games = nba_service.list_games_for_display(slate_date)
        games_by_key = {g["game_key"]: g for g in games}
        day_official_history = official_review_rows(slate_date, all_history, games)
        day_entries = [{**entry, "review": games_by_key.get(entry.get("game_key"), {}).get("review")}
                       for entry in day_official_history]
        official_keys = {entry.get("game_key") for entry in day_entries}
        day_entries.extend(g for g in games if g["game_key"] not in official_keys
                           and (g.get("review") or {}).get("completed"))
        day_hupu_text = build_day_review_hupu_text(slate_date, day_entries)
        reviewed_games = []
        for g in games:
            if g.get("review"):
                g["model_hupu"] = build_model_review_hupu_summary(g)
                reviewed_games.append(g)
        backtest_report = nba_service.run_backtest(limit=200)
        return render_template(
            "nba_review.html",
            active="nba_review",
            slate_date=slate_date,
            available_dates=available_dates,
            day_official_history=day_official_history,
            day_hupu_text=day_hupu_text,
            reviewed_games=reviewed_games,
            backtest_report=backtest_report,
            notice=(request.args.get("notice") or "").strip(),
            error=(request.args.get("error") or "").strip(),
        )

    @app.route("/nba-profit")
    def nba_profit():
        report = nba_service.get_profit_period_report()
        report["overall_hupu"] = build_profit_hupu_summary("全赛季累计", report["overall"])
        for pkey in ("daily", "weekly", "monthly"):
            for r in report.get(pkey) or []:
                r["hupu"] = build_profit_hupu_summary(r["label"], r)
        official_status = nba_service.get_official_status()
        return render_template(
            "nba_profit.html",
            active="nba_profit",
            report=report,
            official_status=official_status,
            notice=(request.args.get("notice") or "").strip(),
            error=(request.args.get("error") or "").strip(),
        )

    @app.route("/nba-backtest")
    @app.route("/nba-backtest/")
    @app.route("/nba-backtest/<path:filename>")
    def nba_backtest(filename: str = "index.html"):
        """回测工作台：直接托管 backtest/ 下的静态页面与数据包。"""
        if not (BACKTEST_DIR / filename).is_file():
            return ("Not Found", 404)
        return send_from_directory(str(BACKTEST_DIR), filename)

    @app.route("/study_roll/README.md")
    @app.route("/study_reopt/README.md")
    def study_readme():
        """回测工作台里「打开研究报告」指向的专题说明。"""
        study = request.path.strip("/").split("/")[0]
        target = BACKTEST_DIR.parent / study / "README.md"
        if not target.is_file():
            return ("Not Found", 404)
        return Response(target.read_text(encoding="utf-8"), mimetype="text/plain")

    @app.route("/nba-profit/sync-history", methods=["POST"])
    def nba_profit_sync_history():
        incremental = request.form.get("incremental") == "1"
        try:
            res = nba_service.sync_all_official_history(with_ranks=False, incremental=incremental)
            mode_lbl = "增量" if incremental else "全量"
            return redirect(
                url_for(
                    "nba_profit",
                    notice=f"已完成官方{mode_lbl}历史同步：共读取 {res['total_synced']} 场参与记录（其中已结算 {res['settled_synced']} 场）",
                )
            )
        except Exception as exc:
            return redirect(url_for("nba_profit", error=str(exc)))

    @app.post("/nba-daily/submit-plan")
    def nba_submit_plan():
        day = request.form.get("slate_date", "")
        key = request.form.get("game_key", "")
        try:
            title = nba_service.set_submit_plan(day, key, request.form.get("choice", ""))
            result = {"notice": f"{key} 已保存本场自动提交设置 · {title}"}
        except ValueError as exc:
            result = {"error": str(exc)}
        return redirect(url_for("nba_daily", date=day, _anchor="match-" + key, **result))

    @app.route("/nba-daily/submit-official", methods=["POST"])
    def nba_daily_submit_official():
        slate_date = (request.form.get("slate_date") or "").strip() or nba_service.default_predict_date()
        game_key = (request.form.get("game_key") or "").strip().upper()
        draft_only = request.form.get("draft_only") == "1"
        try:
            index = request.form.get("lineup_index", "")
            signature = request.form.get("lineup_signature")
            if not index.isdecimal() or not signature:
                raise ValueError("缺少有效的阵容选择，请刷新页面后重试")
            res = nba_service.submit_game_lineup(
                slate_date=slate_date,
                game_key=game_key,
                lineup_index=int(index),
                expected_signature=signature,
                draft_only=draft_only,
            )
            action_lbl = "暂存草稿" if draft_only else "正式提交"
            if res.get("skipped"):
                msg = res.get("message") or f"{game_key} 已参与，跳过重复提交"
            else:
                msg = (
                    f"{game_key} {action_lbl}成功（{res.get('label', '')} · 队长 {res.get('captain', '')} · "
                    f"官方工资 {res.get('official_total_salary', 0):,}）：{res.get('message', '')}"
                )
            return redirect(url_for("nba_daily", date=slate_date, notice=msg))
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=str(exc)))

    @app.get("/api/nba/live-status")
    def nba_live_status():
        return jsonify(db.nba_live_status(request.args.get("date") or today_bjt_str()))

    @app.route("/api/nba/daily")
    def api_nba_daily():
        slate_date = (request.args.get("date") or "").strip() or today_bjt_str()
        only_sel = request.args.get("all") != "1"
        return jsonify(
            {
                "slate_date": slate_date,
                "games": nba_service.list_games_for_display(slate_date, only_selected=only_sel),
                "performance": nba_service.performance(),
                "salary_model": nba_service.get_config().get("salary_model", {}),
                "schedule": nba_service.get_config().get("schedule", {}),
                "scheduler_run": db.get_nba_scheduler_run(slate_date, task_type="predict"),
                "review_run": db.get_nba_scheduler_run(slate_date, task_type="review"),
            }
        )

    @app.route("/nba-daily/profit", methods=["POST"])
    def nba_daily_profit():
        slate_date = (request.form.get("slate_date") or "").strip() or today_bjt_str()
        game_key = (request.form.get("game_key") or "").strip()
        action = (request.form.get("action") or "save").strip()
        next_url = (request.form.get("next_url") or "").strip()
        target_endpoint = "nba_profit" if next_url.startswith("/nba-profit") else "nba_daily"
        try:
            if action == "delete" and game_key:
                db.delete_nba_profit_entry(slate_date, game_key)
                return redirect(url_for(target_endpoint, date=slate_date, notice=f"已删除 {game_key} 收益记录"))

            tickets = max(1, int(request.form.get("tickets") or 1))
            tier = (request.form.get("tier") or "").strip().upper()
            rank_raw = (request.form.get("rank_num") or "").strip()
            ent_raw = (request.form.get("total_entrants") or "").strip()
            payout_raw = (request.form.get("actual_payout_w") or "").strip()
            note = (request.form.get("note") or "").strip()

            rank_num = int(rank_raw) if rank_raw else None
            total_entrants = int(ent_raw) if ent_raw else None
            actual_payout_w = float(payout_raw) if payout_raw else None

            entry = nba_service.record_game_profit(
                slate_date=slate_date,
                game_key=game_key,
                tickets=tickets,
                tier=tier,
                rank_num=rank_num,
                total_entrants=total_entrants,
                actual_payout_w=actual_payout_w,
                note=note,
            )
            return redirect(
                url_for(
                    "nba_daily",
                    date=slate_date,
                    notice=(
                        f"已结算 {entry['matchup_cn']}：{entry['tier']} 档，投入 {entry['cost_w']:.1f}W / "
                        f"回收 {entry['payout_w']:.2f}W / 净收益 {entry['net_profit_w']:+.2f}W（ROI {entry['roi_pct']:+.1f}%）"
                    ),
                )
            )
        except Exception as exc:
            return redirect(url_for("nba_daily", date=slate_date, error=f"记录收益失败：{exc}"))

    @app.route("/api/nba/profit", methods=["GET", "POST"])
    def api_nba_profit():
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            entry = nba_service.record_game_profit(
                slate_date=str(body.get("date") or today_bjt_str()).strip(),
                game_key=str(body.get("game_key") or "").strip(),
                tickets=int(body.get("tickets") or 1),
                tier=str(body.get("tier") or ""),
                rank_num=int(body["rank_num"]) if body.get("rank_num") else None,
                total_entrants=int(body["total_entrants"]) if body.get("total_entrants") else None,
                actual_payout_w=float(body["actual_payout_w"]) if body.get("actual_payout_w") is not None else None,
                note=str(body.get("note") or ""),
            )
            return jsonify({"ok": True, "entry": entry})
        slate_date = (request.args.get("date") or "").strip() or None
        summary = db.get_nba_profit_summary(slate_date=slate_date)
        return jsonify({"overall": summary["overall"], "day": summary["day"], "entries": summary["entries"]})

    @app.route("/api/nba/backtest")
    def api_nba_backtest():
        limit = request.args.get("limit", default=200, type=int)
        return jsonify(nba_service.run_backtest(limit=max(1, min(500, limit))))

    @app.route("/api/nba/review", methods=["POST"])
    def api_nba_review():
        body = request.get_json(silent=True) or {}
        slate_date = str(body.get("date") or today_bjt_str()).strip()
        game_key = str(body.get("game_key") or "").strip()
        if game_key:
            return jsonify(nba_service.review_game(slate_date, game_key))
        return jsonify(nba_service.review_date(slate_date, only_selected=not bool(body.get("all")), trigger_type="api_review"))

    @app.route("/api/nba/slate", methods=["POST"])
    def api_nba_slate():
        body = request.get_json(silent=True) or {}
        slate_date = str(body.get("date") or today_bjt_str()).strip()
        matchups = body.get("matchups") or []
        if isinstance(matchups, str):
            raw_text = matchups
        else:
            raw_text = "\n".join(str(x) for x in matchups)
        replace = bool(body.get("replace", True))
        res = nba_service.add_matchups_from_text(slate_date, raw_text, replace_selection=replace)
        refresh_out = None
        if body.get("refresh"):
            refresh_out = nba_service.refresh_date(slate_date, only_selected=True, trigger_type="api_slate")
        return jsonify({"slate_date": slate_date, **res, "refresh": refresh_out})

    @app.route("/api/nba/refresh", methods=["POST"])
    def api_nba_refresh():
        body = request.get_json(silent=True) or {}
        slate_date = str(body.get("date") or today_bjt_str()).strip()
        game_key = str(body.get("game_key") or "").strip()
        if game_key:
            game = nba_service.refresh_game(slate_date, game_key)
            return jsonify({"slate_date": slate_date, "game": game})
        out = nba_service.refresh_date(slate_date, only_selected=not bool(body.get("all")), trigger_type="api_refresh")
        return jsonify(out)

    @app.route("/api/nba/calibrate", methods=["POST"])
    def api_nba_calibrate():
        body = request.get_json(silent=True) or {}
        slate_date = str(body.get("date") or today_bjt_str()).strip()
        try:
            model = nba_service.calibrate_salary_from_samples(slate_date=slate_date)
            return jsonify({"ok": True, "salary_model": model})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    return app


def main() -> None:
    cfg = load_settings().get("server", {})
    host = cfg.get("host", "127.0.0.1")
    port = int(cfg.get("port", 18202))
    app = create_app(start_scheduler=True)
    print(f"Evo-2K 本地战绩面板已启动：http://{host}:{port}")
    print(f"2KOL2 今日NBA 推荐页：http://{host}:{port}/nba-daily（每日 09:30 自动刷新）")
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
