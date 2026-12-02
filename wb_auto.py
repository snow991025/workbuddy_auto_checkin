#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_auto.py —— 云端 runner 执行的每日自动化：签到 + 派猫猫旅行，结果推 Telegram。

设计要点：
  1. 一次运行把签到与派猫都做掉；
  2. 先领已到家的旅行积分，再判断能否派新一趟；今日名额已用则不派；
  3. 签到与猫猫状态分开汇报；
  4. 猫猫失败不污染签到结论 —— 签到成功即整体成功。

凭证来自 GitHub Secret（由本机 refresh_token.py 注入），只读环境变量，不落盘、不打日志。

【本版相对飞书版的改动】
  - push_feishu() → push_telegram()，改为调用 Telegram Bot API 的 sendMessage
  - 环境变量 FEISHU_WEBHOOK → TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
  - bot token 在 URL 路径里，因此日志与错误文案统一过 _scrub() 抹掉 token
  - 通知新增「💰 总积分」一行，取自签到状态接口（pick_credits 按多个候选字段名探测）
"""

import html
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

DEFAULT_ENDPOINT = "https://copilot.tencent.com"
REQUEST_TIMEOUT = 20
MAX_RETRY = 3

CODE_NO_NETWORK = -1

# 抽成常量便于自测时指向本地 mock 服务
TELEGRAM_API = "https://api.telegram.org"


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
                import time
                time.sleep(2.0 * attempt)
                continue
            return e.code, body
        except Exception as e:
            # 只对网络抖动与 5xx 重试；写操作靠接口幂等，最多重试一次
            if not retry or attempt >= MAX_RETRY:
                return CODE_NO_NETWORK, {"error": "%s: %s" % (type(e).__name__, e)}
            log("  · 请求异常，%.1fs 后重试（%d/%d）" % (2.0, attempt, MAX_RETRY))
            import time
            time.sleep(2.0)


def get(url, headers):
    return request(url, headers, method="GET")


def post(url, headers, payload=None):
    return request(url, headers, method="POST", payload=payload)


def api_ok(code, body):
    return 200 <= code < 300 and (not isinstance(body, dict) or body.get("code", 0) == 0)


def unwrap(body):
    """真实返回统一是 {code,msg,data} 信封，业务字段都在 data 里。"""
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        return body["data"]
    return body if isinstance(body, dict) else {}


# 总积分在不同客户端版本里字段名可能不一样，按优先级逐个探。
# total_credits 是当前版本实测在用的；其余是兜底，探不到就显示「—」而不是瞎猜。
CREDIT_KEYS = ("total_credits", "total_credit", "total_points", "credits",
               "balance", "remain_credits", "score")


def pick_credits(status):
    """从签到状态里挑出总积分。只接受标量，遇到 dict/list 跳过（那是别的结构）。"""
    for key in CREDIT_KEYS:
        value = dig(status, key)
        if value is None or isinstance(value, (dict, list, bool)):
            continue
        return value
    return None


def snapshot(status):
    """把要在通知里展示的状态字段抽出来，合并进 run_checkin 的返回。

    这样不管走哪个分支（已签 / 新领 / 活动未开），只要拿到过状态就有总积分，
    不必依赖 report 文案里是否恰好带了这个数字。
    """
    total = pick_credits(status)
    return {"total_credits": total} if total is not None else {}


# ---------------------------------------------------------------- 签到

def run_checkin(headers, endpoint):
    """查状态 → 未签才领。返回 (ok, 汇报 dict)。"""
    scode, sbody = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
    log("  [签到-状态] HTTP %s %s" % (scode, json.dumps(masked(sbody), ensure_ascii=False)))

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
                      **snapshot(status)}

    if dig(status, "today_checked_in") in (True, 1):
        return True, {"result": "ALREADY", "report": _fmt_already(status), **snapshot(status)}

    ccode, cbody = post(endpoint + "/v2/billing/meter/daily-checkin", headers)
    log("  [签到-领取] HTTP %s %s" % (ccode, json.dumps(masked(cbody), ensure_ascii=False)))

    if ccode == CODE_NO_NETWORK:
        return False, {"result": "NETWORK", "report": "领取请求未送达，签到未完成"}
    if ccode in (401, 403):
        return False, {"result": "AUTH", "report": "认证被拒（HTTP %s）" % ccode}

    if _already_checked_in(ccode, cbody):
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        s = unwrap(fresh)
        return True, {"result": "ALREADY",
                      "report": _fmt_already(s, via="今日已签过（服务端判定已领取）"),
                      **snapshot(s)}

    credit = dig(unwrap(cbody), "credit")
    if credit is not None:
        _, fresh = post(endpoint + "/v2/billing/meter/checkin-activity-status", headers)
        s = unwrap(fresh)
        bonus = "，且为连签奖励日" if dig(s, "is_streak_day") else ""
        streak = dig(s, "streak_days")
        tail = "（连续 %s 天）" % streak if streak is not None else ""
        return True, {"result": "CLAIMED", "credit": credit,
                      "report": "成功领取 %s 积分%s%s" % (credit, bonus, tail),
                      **snapshot(s)}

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


def _fmt_eta(arrive_at, server_now):
    """把秒级时间戳差格式化成人类可读文案；数据缺失时不编造。"""
    if arrive_at is None or server_now is None:
        return ""
    try:
        left = int(arrive_at) - int(server_now)
    except (TypeError, ValueError):
        return ""
    if left <= 0:
        return "，已到家待领"
    if left < 3600:
        return "，约 %d 分钟后到家" % max(1, left // 60)
    return "，约 %.1f 小时后到家" % (left / 3600)


def _fmt_already(status, via="今日已签过"):
    """已签到的汇报文案。总积分不写在这里 —— 它由通知里独立的「总积分」一行负责，
    避免同一个数字在一屏里出现两次。"""
    parts = []
    if dig(status, "today_credit") is not None:
        parts.append("今日 +%s" % dig(status, "today_credit"))
    if dig(status, "streak_days") is not None:
        parts.append("连续 %s 天" % dig(status, "streak_days"))
    return "%s（%s）" % (via, "，".join(parts)) if parts else via


# ---------------------------------------------------------------- 猫猫

def run_buddy(headers, endpoint):
    """先领已到家的旅行积分，再判断能否派新一趟。猫猫失败不影响签到结论。"""
    base = endpoint + "/v2/activity/growth"
    notes = []
    try:
        scode, sbody = get(base + "/buddy/travel/status", headers)
        log("  [猫猫-状态] HTTP %s %s" % (scode, json.dumps(masked(sbody), ensure_ascii=False)))

        if scode == CODE_NO_NETWORK:
            return {"result": "NETWORK", "report": "网络不可达，猫猫未处理", "notes": notes}
        if scode in (401, 403):
            return {"result": "AUTH", "report": "猫猫认证被拒（HTTP %s）" % scode, "notes": notes}
        if not (200 <= scode < 300):
            return {"result": "ERROR", "report": "旅行状态接口异常（HTTP %s）" % scode, "notes": notes}

        raw_state = dig(unwrap(sbody), "state")
        travel = raw_state
        daily_limit = bool(dig(unwrap(sbody), "daily_limit_reached"))
        travel_body = unwrap(sbody)

        # 1) 已到家 → 先领积分
        if travel == "arrived":
            ccode, cbody = post(base + "/buddy/travel/claim", headers,
                                {"record_id": dig(travel_body, "record_id")})
            log("  [猫猫-领礼物] HTTP %s %s" % (ccode, json.dumps(masked(cbody), ensure_ascii=False)))
            got = dig(unwrap(cbody), "reward_credit")
            if api_ok(ccode, cbody) and got is not None:
                notes.append("领旅行礼物 +%s 积分" % got)
                travel = "idle"
            else:
                return {"result": "ERROR",
                        "report": "领旅行礼物失败：%s（HTTP %s）" % (dig(cbody, "msg") or "未知", ccode),
                        "notes": notes}
        elif travel == "traveling":
            loc = dig(travel_body, "location", "name") or "?"
            notes.append("旅行中（%s%s）" % (loc, _fmt_eta(dig(travel_body, "arrive_at"),
                                                          dig(travel_body, "server_now"))))

        # 2) 判断能否派新一趟
        if travel == "traveling":
            return {"result": "IN_TRIP", "notes": notes,
                    "report": "；".join(notes) if notes else "猫猫在旅行中，无需派出"}

        if travel == "idle":
            if daily_limit:
                return {"result": "LIMIT_REACHED",
                        "report": "；".join(notes + ["今日旅行名额已用完，不再派出"])}
            kcode, kbody = get(base + "/buddy/travel/config", headers)
            log("  [猫猫-目的地] HTTP %s %s" % (kcode, json.dumps(masked(kbody), ensure_ascii=False)))
            locs = dig(unwrap(kbody), "locations") if 200 <= kcode < 300 else None
            if not locs or not isinstance(locs[0], dict):
                return {"result": "ERROR", "report": "未取到可派目的地", "notes": notes}
            loc = locs[0]
            dcode, dbody = post(base + "/buddy/travel/depart", headers,
                                {"location_id": loc.get("id")})
            log("  [猫猫-派出] HTTP %s %s" % (dcode, json.dumps(masked(dbody), ensure_ascii=False)))
            if 200 <= dcode < 300:
                depart = unwrap(dbody)
                name = dig(depart, "location", "name") or loc.get("name") or "?"
                dur = dig(depart, "duration_hours") or dig(depart, "location", "duration_hours")
                notes.append("已派猫猫去%s%s" % (name, "（约 %s 小时后回）" % dur if dur else ""))
                return {"result": "DEPARTED", "notes": notes, "report": "；".join(notes)}
            msg = dig(unwrap(dbody), "msg") or dig(dbody, "msg") or ""
            # 名额已用完属于正常幂等结果，不算失败
            if "limit" in str(msg).lower() or dcode == 429:
                notes.append("今日旅行名额已用完，不再派出")
                return {"result": "LIMIT_REACHED", "notes": notes, "report": "；".join(notes)}
            return {"result": "ERROR",
                    "report": "派出失败：%s（HTTP %s）" % (msg or "未知", dcode), "notes": notes}

        # 兜底：state 不是已知取值。原样汇报、不做写操作，避免误派或误领。
        return {"result": "UNKNOWN_STATE",
                "report": "；".join(notes) if notes else "未识别的旅行状态：%s" % raw_state,
                "notes": notes}
    except Exception as e:
        return {"result": "ERROR", "report": "猫猫模块异常（%s: %s）" % (type(e).__name__, e), "notes": notes}


# ---------------------------------------------------------------- Telegram

def _esc(text):
    """Telegram HTML 模式只要求转义 & < >；quote=False 免得引号变成实体更难读。"""
    return html.escape(str(text), quote=False)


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


def push_telegram(bot_token, chat_id, title, credit_line, checkin_line, buddy_line, overall_ok):
    """推送到 Telegram Bot。返回 (ok, reason)。

    与飞书版的重试策略保持一致：
      - 网络异常 / HTTP 5xx → 自动重试（最多 MAX_RETRY 次，退避），瞬时故障自愈
      - 429 限流 → 按返回的 retry_after 等待后重试
      - 400/401/403/404 属配置问题 → 不重试（重试无用），原因带改法返回，写入 step summary
    兜底：脚本幂等，当天 cron 有多个时段时，下一次运行会自动再推一遍当天结果。
    """
    url = "%s/bot%s/sendMessage" % (TELEGRAM_API, bot_token)
    lines = [
        "<b>%s · %s</b>" % (_esc(title), "成功" if overall_ok else "部分失败"),
        credit_line,
        "",
        "<b>签到</b>",
        _esc(checkin_line),
        "",
        "<b>猫猫旅行</b>",
        _esc(buddy_line),
    ]
    payload = {
        "chat_id": chat_id,
        "text": "\n".join(lines),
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

    # 猫猫独立 try：任何异常都不影响签到结论
    log("=== 2/2 猫猫旅行 ===")
    try:
        buddy = run_buddy(headers, endpoint)
    except Exception as e:
        buddy = {"result": "ERROR", "report": "猫猫模块异常（%s: %s）" % (type(e).__name__, e)}
    log("  结论：%s" % buddy.get("report", ""))

    # 整体成败只看签到：签到成功即成功
    overall_ok = checkin_ok
    checkin_line = ("✅ " if checkin_ok else "❌ ") + checkin["report"]
    buddy_line = ("🐱 " + buddy.get("report", "")) if buddy.get("report") else "🐱 无结论"

    # 总积分单独一行，且放在标题正下方 —— Telegram 的推送预览只显示开头两行，
    # 这样锁屏/通知栏就能直接看到积分。拿不到就显示「—」，不编造。
    total = checkin.get("total_credits")
    credit_line = ("💰 总积分 <b>%s</b>" % _esc(total)) if total is not None else "💰 总积分 <b>—</b>"

    # 推送状态与业务结论分开呈现：失败原因可诊断，但不污染签到结论
    push_ok, push_reason = None, "未配置（缺少 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，本次不推送）"
    if bot_token and chat_id:
        push_ok, push_reason = push_telegram(bot_token, chat_id, "每日自动化",
                                             credit_line, checkin_line, buddy_line, overall_ok)
    elif bot_token or chat_id:
        push_ok, push_reason = False, "TELEGRAM_BOT_TOKEN 与 TELEGRAM_CHAT_ID 必须同时配置"

    result = {
        "checkin": {"ok": checkin_ok, **checkin},
        "buddy": {k: v for k, v in buddy.items() if k != "notes"},
        "push": {"ok": push_ok, "reason": push_reason},
        "overall_ok": overall_ok,
    }
    print("RESULT_JSON " + json.dumps(result, ensure_ascii=False))

    # 结果文件只含结论文案，不含 token，供 Actions 写入 step summary
    result_file = os.environ.get("WB_RESULT_FILE")
    if result_file:
        try:
            push_line = ("✅ 已推送到 Telegram" if push_ok
                         else "❌ 推送失败：%s" % push_reason)
            with open(result_file, "w", encoding="utf-8") as f:
                f.write("| 项目 | 结论 |\n| --- | --- |\n")
                f.write("| 签到 | %s |\n" % checkin_line)
                f.write("| 总积分 | %s |\n" % (total if total is not None else "—"))
                f.write("| 猫猫旅行 | %s |\n" % buddy_line)
                f.write("| Telegram 推送 | %s |\n" % push_line)
                f.write("| 整体 | %s |\n" % ("成功（签到已达成）" if overall_ok else "失败（签到未达成）"))
        except OSError as e:
            log("结果文件写入失败：%s" % e)

    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
