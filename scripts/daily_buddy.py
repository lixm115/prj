#!/usr/bin/env python3
"""WorkBuddy 每日签到 + 猫猫旅行（云端 runner 版，仅用 Python 标准库）。

环境变量：
  WORKBUDDY_TOKEN   必填，由 GitHub Secret 注入；绝不打印到日志
  FEISHU_WEBHOOK    可选，飞书群自定义机器人地址
  TZ_OFFSET_HOURS   可选，展示用时区偏移，默认 8（北京时间）

接口均以 2026-12-31 客户端 5.14.2 实际请求返回为准：
  签到：POST /v2/billing/meter/checkin-activity-status
        POST /v2/billing/meter/daily-checkin
  余额：POST /billing/meter/get-user-resource-summary（需 User-Agent: WorkBuddy）
  旅行：GET  /activity/growth/buddy/travel/status
        GET  /activity/growth/buddy/travel/config
        POST /activity/growth/buddy/travel/claim
        POST /activity/growth/buddy/travel/depart
"""

import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request

BASE = "https://www.workbuddy.cn"
UA = "WorkBuddy"
TIMEOUT = 25

# 脱敏字段：原始返回结构保留，敏感值统一替换
SENSITIVE_KEYS = {
    "requestId", "uid", "buddy_id", "record_id", "instance_id", "phoneNumber",
    "nickname", "uniqueUserId", "oneidAccountId", "letter", "use_deeplink",
    "accessToken", "refreshToken", "token", "Authorization",
}


def redact(value):
    if isinstance(value, dict):
        return {
            k: ("***REDACTED***" if k in SENSITIVE_KEYS else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        # 兜底：JWT / 长十六进制串一律脱敏
        if re.fullmatch(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value):
            return "***REDACTED***"
        if re.fullmatch(r"[0-9a-fA-F_-]{32,}", value):
            return "***REDACTED***"
    return value


def api(method, path, body=None, token=None):
    """返回 (http_status, parsed_json)；任何异常只暴露状态码与脱敏响应体。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": UA}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw[:500]}
        return e.code, parsed
    except Exception as e:
        return 0, {"error": type(e).__name__, "message": str(e)[:200]}


def fmt_time(epoch, tz_hours=8):
    try:
        return (dt.datetime.fromtimestamp(int(epoch), dt.timezone(dt.timedelta(hours=tz_hours)))
                .strftime("%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError, OSError):
        return "未知"


def ts_now(tz_hours=8):
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=tz_hours))).strftime("%Y-%m-%d %H:%M:%S")


def do_checkin(token, raw_log):
    """签到：已签则跳过；成功返回 (ok, result_dict)。"""
    method, path = "POST", "/v2/billing/meter/checkin-activity-status"
    http_code, resp = api(method, path, {}, token)
    raw_log.append({"step": "checkin.status", "request": method + " " + path,
                    "http_status": http_code, "response": redact(resp)})
    if http_code != 200 or resp.get("code") != 0 or not isinstance(resp.get("data"), dict):
        return False, {"status": "failed", "reason": "查询签到状态失败",
                       "http_status": http_code, "code": resp.get("code"), "msg": resp.get("msg")}

    st = resp["data"]
    result = {
        "status": "already_checked_in" if st.get("today_checked_in") else "pending",
        "gained_credits": 0,
        "streak_days": st.get("streak_days"),
        "daily_credit": st.get("daily_credit"),
        "today_credit": st.get("today_credit"),
        "activity_active": st.get("active"),
        "checkin_total_credits": st.get("total_credits"),
    }

    if not st.get("active"):
        result["status"] = "failed"
        result["reason"] = "加油站活动未开启（active=false）"
        return False, result

    if st.get("today_checked_in"):
        result["reason"] = "今日已签到，跳过"
        return True, result

    method, path = "POST", "/v2/billing/meter/daily-checkin"
    http_code, resp = api(method, path, {}, token)
    raw_log.append({"step": "checkin.claim", "request": method + " " + path,
                    "http_status": http_code, "response": redact(resp)})
    if http_code == 200 and resp.get("code") == 0:
        data = resp.get("data") or {}
        result["status"] = "claimed"
        result["gained_credits"] = data.get("credit", 0)
        result["bonus_credit"] = data.get("bonus_credit", 0)
        result["streak_days"] = data.get("streak_days", result["streak_days"])
        return True, result
    if resp.get("code") == 1001:  # AlreadyClaimed
        result["status"] = "already_checked_in"
        result["reason"] = "接口返回 1001（今日已领取）"
        return True, result
    result["status"] = "failed"
    result["reason"] = "领取今日签到礼包失败"
    result["http_status"] = http_code
    result["code"] = resp.get("code")
    result["msg"] = resp.get("msg")
    return False, result


def get_balance(token, raw_log, tz_hours):
    method, path = "POST", "/billing/meter/get-user-resource-summary"
    http_code, resp = api(method, path, {}, token)
    raw_log.append({"step": "balance", "request": method + " " + path,
                    "http_status": http_code, "response": redact(resp)})
    if http_code == 200 and resp.get("code") == 0:
        data = resp.get("data") or {}
        return {"total_credits": data.get("TotalCredits"), "source": "resource-summary"}
    return {"total_credits": None, "source": "unavailable"}


def choose_location(locations):
    """按最高收益选目的地；收益相同按默认排序第一个。"""
    valid = [x for x in locations if isinstance(x, dict) and x.get("id") is not None]
    if not valid:
        return None
    return max(
        valid,
        key=lambda x: (float(x.get("reward_credit_max") or 0),
                       float(x.get("reward_energy_max") or 0),
                       -(int(x.get("sort") or 0))),
    )


def do_cat_travel(token, raw_log, tz_hours):
    """猫猫旅行：先领已到家的奖励，再判断是否可派新的一趟；任何异常不阻断签到。"""
    result = {"status": "unknown", "claimed_credits": 0, "destination": None,
              "depart_at": None, "arrive_at": None, "daily_limit_reached": None}

    def call(method, path, body=None):
        http_code, resp = api(method, path, body, token)
        raw_log.append({"step": "travel." + path.rsplit("/", 1)[-1],
                        "request": method + " " + path,
                        "http_status": http_code, "response": redact(resp)})
        return http_code, resp

    http_code, st_resp = call("GET", "/activity/growth/buddy/travel/status")
    if http_code != 200 or st_resp.get("code") != 0 or not isinstance(st_resp.get("data"), dict):
        result["status"] = "error"
        result["reason"] = "查询旅行状态失败（HTTP %s, code=%s）" % (http_code, st_resp.get("code"))
        return result
    st = st_resp["data"]

    # 1) 先领取已经到家的旅行积分
    if st.get("state") == "arrived":
        _, claim_resp = call("POST", "/activity/growth/buddy/travel/claim", {})
        if claim_resp.get("code") == 0:
            cdata = claim_resp.get("data") or {}
            reward = cdata.get("reward") or {}
            result["claimed_credits"] = reward.get("credit") or cdata.get("credit") or 0
            result["claim_result"] = redact(cdata)
            # 领取后重新拉状态，以服务端最新 daily_limit_reached 为准
            _, st_resp = call("GET", "/activity/growth/buddy/travel/status")
            if st_resp.get("code") == 0 and isinstance(st_resp.get("data"), dict):
                st = st_resp["data"]
        else:
            result["status"] = "claim_failed"
            result["reason"] = "领取到家的旅行奖励失败：%s" % (claim_resp.get("msg"),)
            return result

    # 2) 判断今天还能不能派新的一趟
    state = st.get("state")
    loc = st.get("location") or {}
    result["daily_limit_reached"] = bool(st.get("daily_limit_reached"))
    result["current_state"] = state
    result["destination"] = loc.get("name")
    result["depart_at"] = fmt_time(st.get("depart_at"), tz_hours) if st.get("depart_at") else None
    result["arrive_at"] = fmt_time(st.get("arrive_at"), tz_hours) if st.get("arrive_at") else None
    result["reward_credit"] = st.get("reward_credit")

    if state == "traveling":
        result["status"] = "traveling"
        result["reason"] = "猫猫正在旅行中，未派新趟"
        return result
    if state != "idle":
        result["status"] = "unexpected_state"
        result["reason"] = "旅行状态异常：%s" % state
        return result
    if st.get("daily_limit_reached"):
        result["status"] = "skipped_daily_limit"
        result["reason"] = "今日已派过，跳过"
        return result

    _, cfg_resp = call("GET", "/activity/growth/buddy/travel/config")
    if cfg_resp.get("code") != 0:
        result["status"] = "depart_failed"
        result["reason"] = "读取旅行目的地配置失败"
        return result
    chosen = choose_location((cfg_resp.get("data") or {}).get("locations") or [])
    if not chosen:
        result["status"] = "depart_failed"
        result["reason"] = "无可用目的地"
        return result

    _, dep_resp = call("POST", "/activity/growth/buddy/travel/depart",
                       {"location_id": chosen["id"]})
    if dep_resp.get("code") != 0:
        result["status"] = "depart_failed"
        result["reason"] = "派猫失败：%s" % (dep_resp.get("msg"),)
        return result
    ddata = dep_resp.get("data") or {}
    dloc = ddata.get("location") or chosen
    result["status"] = "departed"
    result["destination"] = dloc.get("name")
    result["depart_at"] = fmt_time(ddata.get("depart_at"), tz_hours)
    result["arrive_at"] = fmt_time(ddata.get("arrive_at"), tz_hours)
    result["reward_credit"] = ddata.get("reward_credit")
    result["reason"] = "已派出"
    return result


def feishu_card(checkin, balance, cat, tz_hours):
    ci = "✅ 签到成功" if checkin["status"] == "claimed" else (
        "ℹ️ 今日已签到" if checkin["status"] == "already_checked_in" else "❌ 签到失败")
    lines1 = [
        "**一、Buddy 加油站签到**",
        "%s" % ci,
        "本次获得积分：%s" % checkin.get("gained_credits", 0),
        "连续签到：%s 天" % checkin.get("streak_days", "-"),
        "当前积分总额：%s%s" % (
            balance.get("total_credits") if balance.get("total_credits") is not None else "-",
            "" if balance.get("source") == "resource-summary" else "（签到累计，余额接口不可用）"),
    ]
    if checkin.get("reason"):
        lines1.append("说明：%s" % checkin["reason"])

    cat_title = {
        "departed": "✅ 已派出新一趟",
        "claim_failed": "❌ 领取奖励失败",
        "depart_failed": "❌ 派猫失败",
        "traveling": "⏳ 旅行进行中",
        "skipped_daily_limit": "ℹ️ 今日已派过，跳过",
        "error": "⚠️ 猫猫部分异常",
    }.get(cat["status"], "ℹ️ 猫猫状态")

    lines2 = [
        "**二、猫猫旅行**",
        cat_title,
        "本次领取旅行积分：%s" % cat.get("claimed_credits", 0),
        "目的地：%s" % (cat.get("destination") or "-"),
        "出发时间：%s" % (cat.get("depart_at") or "-"),
        "预计回来：%s" % (cat.get("arrive_at") or "-"),
        "预估奖励：%s 积分" % (cat.get("reward_credit") if cat.get("reward_credit") is not None else "-"),
        "今日已达上限：%s" % ("是" if cat.get("daily_limit_reached") else "否"),
    ]
    if cat.get("reason"):
        lines2.append("说明：%s" % cat["reason"])

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": "WorkBuddy 每日积分 · %s" % ts_now(tz_hours)[:10]},
                "template": "blue" if checkin["status"] != "failed" else "red",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines1)}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines2)}},
            ],
        },
    }


def main():
    token = (os.environ.get("WORKBUDDY_TOKEN") or "").strip()
    if not token:
        print("ERROR: WORKBUDDY_TOKEN 未设置（从 GitHub Secret 注入）", file=sys.stderr)
        return 1
    tz_hours = int(os.environ.get("TZ_OFFSET_HOURS", "8"))
    raw_log = []

    checkin_ok, checkin = do_checkin(token, raw_log)
    balance = get_balance(token, raw_log, tz_hours)
    try:
        cat = do_cat_travel(token, raw_log, tz_hours)
    except Exception as e:
        # 猫猫部分任何异常都不影响签到结论
        cat = {"status": "error", "reason": "猫猫流程异常：%s: %s" % (type(e).__name__, str(e)[:200])}

    payload = {
        "run_at": ts_now(tz_hours),
        "checkin_ok": checkin_ok,
        "checkin": checkin,
        "balance": balance,
        "cat": cat,
        "raw_responses": raw_log,
    }

    webhook = (os.environ.get("FEISHU_WEBHOOK") or "").strip()
    if webhook:
        body = json.dumps(feishu_card(checkin, balance, cat, tz_hours), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(webhook, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                payload["feishu_push"] = {"http_status": resp.status,
                                          "response": resp.read().decode("utf-8", "ignore")[:300]}
        except Exception as e:
            payload["feishu_push"] = {"error": type(e).__name__, "message": str(e)[:200]}
    else:
        payload["feishu_push"] = {"skipped": "FEISHU_WEBHOOK 未配置"}

    out_path = os.environ.get("REPORT_JSON")
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    # 只输出脱敏摘要与脱敏原始返回，绝不输出 token
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if checkin_ok else 1


if __name__ == "__main__":
    sys.exit(main())
