#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_auto.py —— 云端 runner 执行的每日自动化：签到领积分，结果推 Telegram。

推送内容只有三行：
    签到本次拿到多少积分 / 有没有真的连续 / 账户可用积分还剩多少

设计要点：
  1. 先查状态再决定是否领取，已签不重领（接口幂等）；
  2. 签到结论与推送结论分开，推送失败不影响签到判定；
  3. 只做签到，不含猫猫旅行等其它玩法。

凭证来自 GitHub Secret（由本机 refresh_token.py 注入），只读环境变量，不落盘、不打日志。

【接口来源】均从客户端 app.asar 中核对：
  POST /v2/billing/meter/checkin-activity-status   今日签到状态（含连续天数）
  POST /v2/billing/meter/daily-checkin             领取签到积分
  POST /v2/billing/meter/get-user-resource-summary 账户积分汇总（可用积分）
  POST /v2/billing/meter/get-enterprise-user-usage 企业账号额度（需 X-Enterprise-Id）
"""

import html
import json
import math
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

TZ_CN = timezone(timedelta(hours=8))

# 诊断用：把关键接口的原始返回攒起来，最后写进 step summary。
# 数字对不上时，看这里就能知道服务端到底给了什么字段名。
DIAG = {}

DEFAULT_ENDPOINT = "https://copilot.tencent.com"
REQUEST_TIMEOUT = 20
MAX_RETRY = 3

CODE_NO_NETWORK = -1

TELEGRAM_API = "https://api.telegram.org"

# 账户积分汇总接口。客户端里 billingPrefix 是 /v2，但 resourcePrefix 是空串，
# 两处都可能，按顺序试，哪个通就用哪个（一次运行只探一次）。
SUMMARY_PATHS = (
    "/v2/billing/meter/get-user-resource-summary",
    "/billing/meter/get-user-resource-summary",
)


def log(msg):
    print(msg, flush=True)


def masked(text):
    """把返回体里的 token 类字段脱敏后再落日志。"""
    if isinstance(text, dict):
        out = {}
        for k, v in text.items():
            if isinstance(v, (dict, list)):
                out[k] = masked(v)
            elif isinstance(v, str) and len(v) > 24:
                out[k] = v[:6] + "***" + v[-4:]
            else:
                out[k] = v
        return out
    if isinstance(text, list):
        return [masked(x) for x in text]
    if isinstance(text, str) and len(text) > 200:
        return text[:200] + "..."
    return text


def dig(obj, *keys):
    """逐层取值，任一层缺失返回 None。"""
    for k in keys:
        if isinstance(obj, dict) and k in obj:
            obj = obj[k]
        else:
            return None
    return obj


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def fmt_num(value):
    """整数加千分位：1280 → 1,280。非数字原样返回。"""
    try:
        return "{:,}".format(int(value))
    except (TypeError, ValueError):
        return str(value)


def request(url, headers, method="GET", payload=None, retry=True):
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    ctx = ssl.create_default_context()
    attempt = 0
    while True:
        attempt += 1
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT, context=ctx) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, {"raw": raw[:300]}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"raw": raw[:300]}
            # 偶发 3xx（快速轮询时网关会短暂跳转）不是业务结论，退避后重试
            if 300 <= e.code < 400 and attempt < MAX_RETRY:
                log("  · 收到 %d 跳转，%.1fs 后重试（%d/%d）"
                    % (e.code, 2.0 * attempt, attempt, MAX_RETRY))
                time.sleep(2.0 * attempt)
                continue
            return e.code, body
        except Exception as e:
            # 只对网络抖动与 5xx 重试；写操作靠接口幂等
            if not retry or attempt >= MAX_RETRY:
                return CODE_NO_NETWORK, {"error": "%s: %s" % (type(e).__name__, e)}
            log("  · 请求异常，%.1fs 后重试（%d/%d）" % (2.0, attempt, MAX_RETRY))
            time.sleep(2.0)


def get(url, headers):
    return request(url, headers, method="GET")


def post(url, headers, payload=None, retry=True):
    return request(url, headers, method="POST", payload=payload, retry=retry)


def api_ok(code, body):
    return 200 <= code < 300 and (not isinstance(body, dict) or body.get("code", 0) == 0)


def unwrap(body):
    """真实返回统一是 {code,msg,data} 信封，业务字段都在 data 里。"""
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        return body["data"]
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------- 账户可用积分

def to_int(value):
    """宽松取整：兼容 int / float / 数字字符串；取不到返回 None。

    后端把 int64 容量字段序列化成字符串很常见（避免 JS 精度丢失），
    客户端解析时也是先 Number() 再判断，这里必须同样宽松，否则整排 0。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number)


def _capacity(pkg, *keys):
    """取一个积分包的容量字段，兼容驼峰/下划线两种命名。"""
    for key in keys:
        number = to_int(pkg.get(key))
        if number is not None and number > 0:
            return number
    return 0


def _sum_packages(packages):
    """对应客户端的 sumSummaryCapacity：逐个包累加总量与剩余量。"""
    total = left = 0
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        total += _capacity(pkg, "CycleTotalCapacity", "cycle_total_capacity")
        left += _capacity(pkg, "CycleRemainCapacity", "cycle_remain_capacity")
    return left, total


def fetch_balance(headers, endpoint):
    """取账户「可用积分」。返回 {"left":int, "total":int, "unlimited":bool} 或 None。

    个人账号：get-user-resource-summary → data.Packages[].CycleRemainCapacity 求和
    企业账号：get-enterprise-user-usage（要 X-Enterprise-Id）→ limit_num - used_num
    拿不到就返回 None，由上层显示「—」，绝不猜数字。
    """
    try:
        for path in SUMMARY_PATHS:
            code, body = post(endpoint + path, headers, {}, retry=False)
            log("  [积分-汇总] %s HTTP %s %s"
                % (path, code, json.dumps(masked(body), ensure_ascii=False)))
            if not api_ok(code, body):
                continue
            data = unwrap(body)
            DIAG["resource_summary"] = masked(body)
            packages = data.get("Packages") or data.get("packages")
            if not isinstance(packages, list):
                continue
            if not packages:
                # 有积分就必然有包，空列表说明这个接口没给到本账号的数据
                log("  · 包列表为空，视为未取到（不当作 0 积分）")
                continue
            left, total = _sum_packages(packages)
            log("  [积分-解析] 包数=%d 可用=%s 总额度=%s；首个包的字段=%s"
                % (len(packages), fmt_num(left), fmt_num(total),
                   json.dumps(packages[0], ensure_ascii=False)[:300]))
            return {"left": left, "total": total, "unlimited": False,
                    "paid": bool(data.get("IsPaidUser") or data.get("is_paid_user"))}

        # 企业账号兜底：先拿 enterprise_id，再查额度
        code, body = get(endpoint + "/v2/console/accounts", headers)
        log("  [积分-账号] HTTP %s %s" % (code, json.dumps(masked(body), ensure_ascii=False)))
        DIAG["accounts"] = masked(body)
        accounts = dig(unwrap(body), "accounts")
        for acc in accounts if isinstance(accounts, list) else []:
            eid = dig(acc, "enterprise_id") or dig(acc, "enterpriseId")
            if not eid:
                continue
            h = dict(headers)
            h["X-Enterprise-Id"] = str(eid)
            code, body = post(endpoint + "/v2/billing/meter/get-enterprise-user-usage",
                              h, {}, retry=False)
            log("  [积分-企业] HTTP %s %s" % (code, json.dumps(masked(body), ensure_ascii=False)))
            if not api_ok(code, body):
                continue
            data = unwrap(body)
            DIAG["enterprise_usage"] = masked(body)
            limit = to_int(dig(data, "limit_num"))
            used = to_int(dig(data, "used_num")) or 0
            if limit == -1:
                return {"left": -1, "total": -1, "unlimited": True, "paid": True}
            if limit is not None:
                return {"left": limit - used, "total": limit,
                        "unlimited": False, "paid": True}
    except Exception as e:
        log("  [积分] 取数异常（不影响签到结论）：%s: %s" % (type(e).__name__, e))
    return None


# ---------------------------------------------------------------- 签到

def _parse_date(value):
    """把 checkin_dates 里的单个元素解析成 date；解析不了返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 1e12:          # 毫秒时间戳
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, TZ_CN).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        try:
            return datetime.strptime(text[:10].replace("/", "-"), "%Y-%m-%d").date()
        except ValueError:
            pass
        if len(text) >= 8 and text[:8].isdigit():
            try:
                return datetime.strptime(text[:8], "%Y%m%d").date()
            except ValueError:
                pass
    return None


def streak_from_dates(raw):
    """用签到日期列表反算真实连续天数。数据不可用时返回 None（交给接口值兜底）。

    以北京时间为「今天」：今天已签就从今天往前数，今天未签就从昨天往前数。
    这样「昨天没签、今天签了」会得到 1，而不是把服务端的旧值照搬过来。
    """
    if not isinstance(raw, list) or not raw:
        return None
    days = {d for d in (_parse_date(x) for x in raw) if d}
    if not days:
        return None
    today = datetime.now(TZ_CN).date()
    cursor = today if today in days else today - timedelta(days=1)
    if cursor not in days:
        return 0
    count = 0
    while cursor in days:
        count += 1
        cursor -= timedelta(days=1)
    return count


def activity_snapshot(status):
    """签到活动自身的状态快照。

    注意 total_credits 是「签到活动累计获得的积分」，不是账户可用积分 ——
    两者含义不同，别混用。这里只留作日志/调试，不参与推送文案。

    连续天数优先用 checkin_dates 反算（真实签到记录），接口的 streak_days 只作兜底：
    两个值不一致时说明接口那个数不代表当前连续天数，以签到日期为准。
    """
    snap = {}
    api_streak = to_int(dig(status, "streak_days"))
    dates_streak = streak_from_dates(dig(status, "checkin_dates"))

    if dates_streak is not None:
        snap["streak_days"] = dates_streak
        snap["streak_source"] = "dates"
        if api_streak is not None and api_streak != dates_streak:
            log("  · 连续天数不一致：接口 streak_days=%s，按 checkin_dates 反算=%s（采用后者）"
                % (api_streak, dates_streak))
        if api_streak is not None:
            snap["streak_days_api"] = api_streak
    elif api_streak is not None:
        snap["streak_days"] = api_streak
        snap["streak_source"] = "api"

    total = to_int(dig(status, "total_credits"))
    if total is not None:
        snap["activity_total_credits"] = total
    return snap


def run_checkin(headers, endpoint):
    """查状态 → 未签才领。返回 (ok, 汇报 dict)。"""
    scode, sbody = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
    log("  [签到-状态] HTTP %s %s" % (scode, json.dumps(masked(sbody), ensure_ascii=False)))
    DIAG["checkin_status"] = masked(sbody)

    if scode == CODE_NO_NETWORK:
        return False, {"result": "NETWORK", "report": "网络不可达，签到未完成"}
    if scode in (401, 403):
        return False, {"result": "AUTH", "report": "认证被拒（HTTP %s），请重新运行 refresh_token.py 注入新 token" % scode}
    if not (200 <= scode < 300):
        return False, {"result": "ERROR", "report": "状态接口异常（HTTP %s）" % scode}

    status = unwrap(sbody)
    if dig(status, "active") is False:
        name = dig(status, "activity_name")
        return True, {"result": "INACTIVE",
                      "report": "签到活动未开启" + ("（%s）" % name if name else ""),
                      **activity_snapshot(status)}

    if dig(status, "today_checked_in") in (True, 1):
        return True, {"result": "ALREADY", "report": _fmt_already(status),
                      **activity_snapshot(status)}

    ccode, cbody = post(endpoint + "/v2/billing/meter/daily-checkin", headers)
    log("  [签到-领取] HTTP %s %s" % (ccode, json.dumps(masked(cbody), ensure_ascii=False)))
    DIAG["daily_checkin"] = masked(cbody)

    if ccode == CODE_NO_NETWORK:
        return False, {"result": "NETWORK", "report": "领取请求未送达，签到未完成"}
    if ccode in (401, 403):
        return False, {"result": "AUTH", "report": "认证被拒（HTTP %s）" % ccode}

    if _already_checked_in(ccode, cbody):
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        s = unwrap(fresh)
        return True, {"result": "ALREADY",
                      "report": _fmt_already(s, via="今日已签过（服务端判定已领取）"),
                      **activity_snapshot(s)}

    credit = dig(unwrap(cbody), "credit")
    if credit is None:
        credit = dig(cbody, "credit")  # 有的版本把业务字段放在信封顶层
    if credit is not None:
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        s = unwrap(fresh)
        bonus = "，且为连签奖励日" if dig(s, "is_streak_day") else ""
        streak = dig(s, "streak_days")
        tail = "（连续 %s 天）" % streak if streak is not None else ""
        return True, {"result": "CLAIMED", "credit": credit,
                      "report": "成功领取 %s 积分%s%s" % (credit, bonus, tail),
                      **activity_snapshot(s)}

    if isinstance(cbody, dict) and ("code" in cbody or "msg" in cbody):
        return False, {"result": "ERROR",
                       "report": "领取失败：%s（HTTP %s）" % (cbody.get("msg") or cbody.get("code"), ccode)}
    return False, {"result": "UNKNOWN", "report": "未识别的领取返回"}


def _already_checked_in(code, body):
    if isinstance(body, dict):
        msg = body.get("msg") or ""
        if body.get("code") == 10001 or "已签" in msg:
            return True
    return False


def _fmt_already(status, via="今日已签过"):
    """已签到的汇报文案（用于日志与 step summary，不直接进 Telegram 文案）。"""
    parts = []
    if dig(status, "today_credit") is not None:
        parts.append("今日 +%s" % dig(status, "today_credit"))
    if dig(status, "streak_days") is not None:
        parts.append("连续 %s 天" % dig(status, "streak_days"))
    return "%s（%s）" % (via, "，".join(parts)) if parts else via


# ---------------------------------------------------------------- 文案

def _esc(text):
    """Telegram HTML 模式只要求转义 & < >；quote=False 免得引号变成实体更难读。"""
    return html.escape(str(text), quote=False)


def build_message(checkin, balance):
    """拼推送正文。返回 (text, overall_ok)。

    三行结构：本次签到拿到多少 / 连续情况 / 账户可用积分。
    「有没有真的连续」靠 streak_days 判定：
      >=2 才算真连续；==1 说明今天是从头开始（断签或首签）；0 视为已断。
    """
    result = checkin.get("result")
    overall_ok = bool(checkin.get("ok"))
    streak = checkin.get("streak_days")
    streak = int(streak) if isinstance(streak, (int, float)) else None

    if result == "CLAIMED":
        title = "Buddy 加油站 · 签到成功"
        lines = ["✅ 本次签到 <b>+%s</b> 积分" % _esc(checkin.get("credit", 0))]
    elif result == "ALREADY":
        title = "Buddy 加油站 · 今日已签"
        lines = ["ℹ️ 今天已经签过，本次未重复领取"]
    elif result == "INACTIVE":
        title = "Buddy 加油站 · 活动未开启"
        lines = ["ℹ️ " + _esc(checkin.get("report", "签到活动未开启"))]
    else:
        title = "Buddy 加油站 · 签到失败"
        lines = ["❌ " + _esc(checkin.get("report", "签到未完成"))]

    # 连续情况：只在确实拿到签到状态时才说，避免瞎猜
    if result in ("CLAIMED", "ALREADY"):
        if streak is None:
            lines.append("🔥 连续签到：<b>未知</b>")
        elif streak >= 2:
            lines.append("🔥 已连续签到 <b>%d</b> 天" % streak)
        elif streak == 1:
            lines.append("🆕 连续签到第 <b>1</b> 天（断签后重新开始）")
        else:
            lines.append("⚠️ 连续签到已中断")

    # 账户可用积分（注意不是签到活动累计的那个数）
    if balance is None:
        lines.append("💰 可用积分 <b>—</b>")
    elif balance.get("unlimited"):
        lines.append("💰 可用积分 <b>不限量</b>")
    elif balance.get("total"):
        lines.append("💰 可用积分 <b>%s</b>（总额度 %s）"
                     % (fmt_num(balance["left"]), fmt_num(balance["total"])))
    else:
        lines.append("💰 可用积分 <b>%s</b>" % fmt_num(balance.get("left", 0)))

    return "<b>%s</b>\n\n%s" % (title, "\n".join(lines)), overall_ok


# ---------------------------------------------------------------- Telegram

def _scrub(text, secret):
    """bot token 在 URL 路径里，异常信息可能带出来，落日志/返回值前先抹掉。"""
    s = str(text)
    return s.replace(secret, "<BOT_TOKEN>") if secret else s


def _tg_reason(body, bot_token, http_code=None):
    """把 Telegram 的 error_code / description 翻成能直接照做的中文提示。"""
    body = body if isinstance(body, dict) else {}
    code = body.get("error_code") or http_code
    desc = body.get("description") or ""
    low = desc.lower()

    if "chat not found" in low:
        hint = "chat_id 不对，或你还没主动给这个 bot 发过 /start（私聊必须由你先发起）"
    elif "unauthorized" in low or code == 401:
        hint = "bot token 不对，检查 Secret TELEGRAM_BOT_TOKEN"
    elif "bot was blocked" in low:
        hint = "你把这个 bot 拉黑了，去私聊里解除后再试"
    elif "bot is not a member" in low or "not enough rights" in low:
        hint = "bot 不在这个群里（或没有发言权限），先把 bot 拉进群"
    elif "chat_id is empty" in low or ("chat_id" in low and "integer" in low):
        hint = "TELEGRAM_CHAT_ID 没填或格式不对"
    elif "can't parse entities" in low or "unsupported start tag" in low:
        hint = "消息里的 HTML 实体没转义好（本脚本已自动转义；出现此错多为文案里混入了裸 < > &）"
    elif code == 429:
        hint = "发送太频繁被限流，稍后重试即可"
    elif code == 404:
        hint = "接口地址不对，通常是 token 里混进了空格或换行"
    else:
        hint = ""

    head = "Telegram 返回 %s：%s" % (code if code else "未知", _scrub(desc or "无描述", bot_token))
    return "%s（%s）" % (head, hint) if hint else head


def push_telegram(bot_token, chat_id, text):
    """推送到 Telegram Bot。返回 (ok, reason)。

    重试策略：
      - 网络异常 / HTTP 5xx → 自动重试（最多 MAX_RETRY 次，退避），瞬时故障自愈
      - 429 限流 → 按返回的 retry_after 等待后重试
      - 400/401/403/404 属配置问题 → 不重试（重试无用），原因带改法返回
    兜底：脚本幂等，当天 cron 有多个时段时，下一次运行会自动再推一遍当天结果。
    """
    url = "%s/bot%s/sendMessage" % (TELEGRAM_API, bot_token)
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    attempt = 0
    while True:
        attempt += 1
        try:
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
                log("  [Telegram] HTTP %s %s" % (resp.status, json.dumps(body, ensure_ascii=False)))
                if body.get("ok") is True:
                    return True, ""
                return False, _tg_reason(body, bot_token)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"description": raw[:200]}
            log("  [Telegram] HTTP %s %s" % (e.code, json.dumps(body, ensure_ascii=False)))

            if e.code == 429 and attempt < MAX_RETRY:
                wait = as_int(dig(body, "parameters", "retry_after"), 3) + 1
                log("  [Telegram] 触发限流，%ds 后重试（%d/%d）" % (wait, attempt, MAX_RETRY))
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < MAX_RETRY:
                log("  [Telegram] HTTP %s，退避后重试（%d/%d）" % (e.code, attempt, MAX_RETRY))
                time.sleep(2.0 * attempt)
                continue
            return False, _tg_reason(body, bot_token, e.code)
        except Exception as e:
            detail = _scrub("%s: %s" % (type(e).__name__, e), bot_token)
            if attempt < MAX_RETRY:
                log("  [Telegram] 请求异常，退避后重试（%d/%d）：%s" % (attempt, MAX_RETRY, detail))
                time.sleep(2.0 * attempt)
                continue
            return False, "重试 %d 次后仍异常：%s" % (MAX_RETRY, detail)


# ---------------------------------------------------------------- 主流程

def main():
    token = os.environ.get("WB_ACCESS_TOKEN")
    bot_token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    endpoint = os.environ.get("WB_ENDPOINT") or DEFAULT_ENDPOINT

    if not token:
        log("缺少环境变量 WB_ACCESS_TOKEN（请在本机运行 refresh_token.py 注入 GitHub Secret）")
        return 2
    if not (bot_token and chat_id):
        log("缺少环境变量 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，本次只跑任务、不推送")

    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer %s" % token,
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy",
    }

    log("=== 1/2 签到 ===")
    checkin_ok, checkin = run_checkin(headers, endpoint)
    log("  结论：%s" % checkin["report"])

    # 积分汇总放在签到之后取，这样能反映刚领到的那笔
    log("=== 2/2 账户可用积分 ===")
    balance = fetch_balance(headers, endpoint)
    if balance is None:
        log("  结论：未取到（推送里显示「—」）")
    elif balance.get("unlimited"):
        log("  结论：不限量")
    else:
        log("  结论：可用 %s / 总额度 %s" % (fmt_num(balance["left"]), fmt_num(balance["total"])))

    checkin["ok"] = checkin_ok
    text, overall_ok = build_message(checkin, balance)
    print("MESSAGE_TEXT\n" + text)

    # 推送状态与业务结论分开呈现：失败原因可诊断，但不污染签到结论
    push_ok, push_reason = None, "未配置（缺少 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，本次不推送）"
    if bot_token and chat_id:
        push_ok, push_reason = push_telegram(bot_token, chat_id, text)
    elif bot_token or chat_id:
        push_ok, push_reason = False, "TELEGRAM_BOT_TOKEN 与 TELEGRAM_CHAT_ID 必须同时配置"

    result = {
        "checkin": {k: v for k, v in checkin.items() if k != "ok"},
        "balance": balance,
        "push": {"ok": push_ok, "reason": push_reason},
        "overall_ok": overall_ok,
    }
    print("RESULT_JSON " + json.dumps(result, ensure_ascii=False))

    # 结果文件只含结论文案，不含 token，供 Actions 写入 step summary
    result_file = os.environ.get("WB_RESULT_FILE")
    if result_file:
        try:
            if balance is None:
                balance_cell = "—（未取到，看日志 [积分-汇总] 行）"
            elif balance.get("unlimited"):
                balance_cell = "不限量"
            else:
                balance_cell = "%s（总额度 %s）" % (fmt_num(balance["left"]),
                                                  fmt_num(balance["total"]))
            streak = checkin.get("streak_days")
            if streak is None:
                streak_cell = "未知"
            elif streak >= 2:
                streak_cell = "已连续 %d 天" % streak
            elif streak == 1:
                streak_cell = "第 1 天（断签后重新开始）"
            else:
                streak_cell = "已中断"

            push_line = ("✅ 已推送到 Telegram" if push_ok
                         else "❌ 推送失败：%s" % push_reason)
            streak_src = checkin.get("streak_source")
            with open(result_file, "w", encoding="utf-8") as f:
                f.write("| 项目 | 结论 |\n| --- | --- |\n")
                f.write("| 签到 | %s |\n" % checkin["report"])
                f.write("| 连续签到 | %s（来源：%s） |\n"
                        % (streak_cell, "签到日期反算" if streak_src == "dates" else "接口字段"))
                f.write("| 可用积分 | %s |\n" % balance_cell)
                f.write("| Telegram 推送 | %s |\n" % push_line)
                f.write("| 整体 | %s |\n" % ("成功（签到已达成）" if overall_ok else "失败（签到未达成）"))
                # 数字对不上时，这里就是唯一的真相来源：服务端到底返回了什么
                if DIAG:
                    f.write("\n<details><summary>诊断：接口原始返回（对不上时把这段发我）</summary>\n\n")
                    f.write("```json\n%s\n```\n\n</details>\n"
                            % json.dumps(DIAG, ensure_ascii=False, indent=2))
        except OSError as e:
            log("结果文件写入失败：%s" % e)

    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
