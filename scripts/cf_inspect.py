#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cloudflare-tools 确定性巡检。

为什么不用 LLM 巡检：
  2026-10-22 ~ 10-23 实测，openclaw 的 LLM 巡检连续 7 次失败（上游 provider
  拒绝 schema / 缺 API key / 请求超时），期间 Telegram 投递也失败过一次
  （HttpError: Network request for 'sendMessage' failed!）。结果是：告警通道
  名义存在、实际又瞎又哑。10/22 早上那次它甚至判断对了（"VLESS 终审仅 0 个
  通过"）却没发出去。

  本脚本不依赖任何 LLM、不依赖 openclaw、不依赖 Telegram bot 的 SDK：
  读 /api/status，按固定规则判定，命中才发 Telegram（直连 API，绕开
  openclaw 的投递链路）。provider 挂了、openclaw 挂了，都不影响它。

判定依据（全部取自 /api/status 的真实字段）：
  1. /api/health 不通 / ok != true            -> CRITICAL 服务本身不通
  2. proxyAuto.ips 为空                        -> CRITICAL 没有在位 IP
  3. activeProbe.members[*].consecutiveFailures
     >= failThreshold                           -> WARN 该成员连续探活失败
  4. forward.dialMs > 阈值                     -> WARN 拨号显著变慢
  5. poolSegments 段数 < 2                     -> WARN 抗单点能力弱
  6. sources 全部处于退避期                    -> WARN 无可用供给源
  7. domainFallback 非空                       -> INFO 正在靠兜底撑（不算故障）
  8. proxyAuto.error 非空                       -> 只作 INFO 附注，不单独告警
  9. 7 天滚动基线（scripts/cf_risk.py）
     - 终审通过率跌破历史中位数的 50%，或稳健 z < -3.5 -> WARN 通过率断崖
     - 连续 2 次官方段全测全灭                        -> CRITICAL 官方段全灭
     - 源成功率跌破 40% 而历史 >= 80%                 -> WARN 供给塌方
     - 池内 IP 数跌破历史中位数一半                   -> WARN 池缩水

  第 8 条是刻意的：proxyAuto.error 是**粘滞字段**，换池成功后不一定被清
  （线上实测：池子在 09:28 重建成功、转发正常，而 error 仍留着 08:52 的
  "自动换池被换池闸拦截"）。把它当异常判据会永远误报，故降级为附注。

  2026-11-05 修正：CF 官方段从准入闸降级为标签之后，「池内有官方段外 IP」
  不再是故障（线上 45 个在位成员里 30 个属于此类且转发正常）。原先把这条
  判成 WARN，结果每两小时雷打不动报一次警——真正的事故会被淹没。
  现在改为 INFO，只报「整片成员不可达」这种真信号。

推送可靠性：发不出去不再静默丢弃，而是入队等下一轮补发（见 QUEUE_FILE）。
  2026-11-03 运营商掐断 CF 段时的三次告警就是这样丢的——巡检判断对了，
  结论却只留下一行「推送：失败」。

用法：
  python3 cf_inspect.py            # 巡检 + 有异常才推送
  python3 cf_inspect.py --dry-run  # 只打印判定，不推送
  python3 cf_inspect.py --always   # 无论是否异常都推送一条状态摘要

退出码：0 = 无异常；1 = 有 WARN/CRITICAL；2 = 脚本自身故障。
"""

import argparse
import calendar
from datetime import datetime
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request

# ---- 配置（可用环境变量覆盖）-------------------------------------------

API_BASE = os.environ.get("CF_API_BASE", "http://127.0.0.1:8080").rstrip("/")
TELEGRAM_TOKEN = os.environ.get("CF_TG_TOKEN", "")
TELEGRAM_CHAT = os.environ.get("CF_TG_CHAT", "")

# Token 兜底来源：openclaw 的配置里已有同一个 bot token。直接从那里读，
# 免得为了巡检再往别处复制一份凭据（多一份 = 多一处泄露面）。
# 该文件通常只有 openclaw 属主可读；读不到就静默跳过（无 token 则不推送）。
OPENCLAW_CONFIG = os.environ.get(
    "CF_OPENCLAW_CONFIG",
    "/vol2/@apphome/trim.openclaw/data/home/.openclaw/openclaw.json")


def _load_token_from_openclaw():
    global TELEGRAM_TOKEN
    if TELEGRAM_TOKEN:
        return
    try:
        with open(OPENCLAW_CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
        token = (cfg.get("channels", {}).get("telegram", {}) or {}).get("botToken", "")
        if token:
            TELEGRAM_TOKEN = token
    except Exception:
        pass


def _load_chat_from_openclaw():
    global TELEGRAM_CHAT
    if TELEGRAM_CHAT:
        return
    try:
        with open(OPENCLAW_CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
        allowed = ((cfg.get("channels", {}).get("telegram", {}) or {})
                   .get("allowFrom") or [])
        if allowed:
            TELEGRAM_CHAT = str(allowed[0])
    except Exception:
        pass

# NAS 上 api.telegram.org 被 DNS 污染到 Meta 的 IP，必须走本地 sing-box 代理。
TELEGRAM_PROXY = os.environ.get("CF_TG_PROXY", "http://127.0.0.1:39281")

# 判定阈值
DIAL_MS_WARN = int(os.environ.get("CF_DIAL_MS_WARN", "3000"))
HTTP_TIMEOUT = float(os.environ.get("CF_HTTP_TIMEOUT", "20"))
# /api/status 带完整池快照也不会超过此值；超限说明对端异常。
MAX_HTTP_JSON_BYTES = 1 << 20
MAX_FORWARD_AGE_SEC = int(os.environ.get("CF_MAX_FORWARD_AGE_SEC", "1800"))

# CF 官方 IPv4 段（与 web/cfranges.go 的 cloudflareIPv4CIDRs 保持一致）。
CF_CIDRS = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
]


def _cidr_nets():
    import ipaddress
    return [ipaddress.ip_network(c) for c in CF_CIDRS]


CF_NETS = _cidr_nets()


def in_cf_segment(ip):
    try:
        import ipaddress
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in CF_NETS)


# ---- HTTP 助手 ----------------------------------------------------------


def http_json(url, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # urlopen 遇到 4xx/5xx 会直接抛 HTTPError；这里再显式校验，
        # 防止 200 伪装的错误页（可解析为 JSON）被当成正常状态。
        if resp.status != 200:
            raise ValueError("unexpected HTTP status %s for %s" % (resp.status, url))
        raw = resp.read(MAX_HTTP_JSON_BYTES + 1)
        if len(raw) > MAX_HTTP_JSON_BYTES:
            raise ValueError("response too large for %s (> %d bytes)"
                             % (url, MAX_HTTP_JSON_BYTES))
        return json.loads(raw.decode("utf-8"))


# ---- 判定 ---------------------------------------------------------------


class Verdict(object):
    """一条判定结果。level: OK / INFO / WARN / CRITICAL"""

    def __init__(self, level, title, detail=""):
        self.level = level
        self.title = title
        self.detail = detail

    def as_text(self):
        if self.detail:
            return "[%s] %s — %s" % (self.level, self.title, self.detail)
        return "[%s] %s" % (self.level, self.title)

    def __repr__(self):
        return "<Verdict %s>" % self.as_text()


def check_health(verdicts):
    try:
        h = http_json(API_BASE + "/api/health")
    except Exception as e:
        verdicts.append(Verdict("CRITICAL", "健康端点不可达",
                                "%s %s" % (type(e).__name__, e)))
        return None
    if not h.get("ok"):
        verdicts.append(Verdict("CRITICAL", "健康端点返回 ok=false",
                                json.dumps(h, ensure_ascii=False)[:200]))
    else:
        v = h.get("version") or {}
        verdicts.append(Verdict("OK", "服务在线",
                                "gitCommit=%s buildTime=%s" %
                                (v.get("gitCommit", "?"), v.get("buildTime", "?"))))
    return h


def check_pool(verdicts, status):
    pa = status.get("proxyAuto") or {}
    ips = pa.get("ips") or []
    domains = pa.get("domains") or []

    if not ips:
        # 2026-11-28 修正：ips 为空但域名单还在时，cfnat 仍会转发到域名，
        # 实际还能上网（线上实测 27 个域名顶着，浏览正常）。原先把这种
        # 「降级运行」判成 CRITICAL，等于每轮都在喊「全挂了」，喊多了就没人
        # 看——这正是主席说「这特么谁能看懂」的一部分。真·全挂由
        # check_cfnat / 成员可达性那几条负责报。
        if domains:
            verdicts.append(Verdict("WARN", "生效池只剩域名兜底",
                                    "IP 池已空，靠 %d 个域名顶着" % len(domains)))
        else:
            verdicts.append(Verdict("CRITICAL", "生效池没有 IP",
                                    "IP 池与域名兜底都空了"))
    else:
        # 2026-11-05 起 CF 官方段从「准入闸」降级为「标签」：反代 IP 可用但
        # 不属官方段是常态，线上实测 45 个在位成员里 30 个属于此类，转发与
        # 延迟都正常。继续按 WARN 报，等于每两小时雷打不动地喊一次狼来了，
        # 真正的事故反而被淹没——这正是「通知失灵」最常见的样子。
        non_cf = [ip for ip in ips if not in_cf_segment(ip)]
        if non_cf:
            verdicts.append(Verdict("INFO", "池内含官方段外地址",
                                    "%d/%d 个（反代常态，不算故障）" %
                                    (len(non_cf), len(ips))))
        verdicts.append(Verdict("OK", "生效池在位",
                                "%d IP + %d 域名" % (len(ips), len(domains))))

    # 段分布：少于 2 段意味着抗单点能力弱（2026-10-22 事故形态）。
    segs = status.get("poolSegments") or {}
    if len(segs) < 2:
        verdicts.append(Verdict("WARN", "池内 CF 段少于 2 个",
                                "段分布=%s，某个段一挂全灭" % json.dumps(segs)))
    else:
        verdicts.append(Verdict("OK", "段分布健康", json.dumps(segs)))

    # domainFallback：降级状态是 INFO，不是故障。
    fb = status.get("domainFallback")
    if fb:
        verdicts.append(Verdict("INFO", "正在靠域名兜底撑",
                                json.dumps(fb, ensure_ascii=False)[:200]))

    # proxyAuto.error：粘滞字段，只作附注；已过放行时间的视为历史残留。
    err = pa.get("error")
    if err:
        expiry = _proxy_auto_expiry(err)
        if expiry is not None and expiry < time.time():
            verdicts.append(Verdict("INFO", "proxyAuto.error 已过期",
                                    "上次拦截 %s 已放行，当前无实际故障" %
                                    time.strftime("%Y-%m-%d %H:%M:%S",
                                                  time.localtime(expiry))))
        else:
            verdicts.append(Verdict("INFO", "proxyAuto.error 附注", err[:200]))

    return ips


def _proxy_auto_expiry(err):
    """从 proxyAuto.error 文本里抠出「下轮放行」时间，转成 epoch 秒。

    文案形如「自动换池被换池闸拦截，下轮放行约 2026-10-24T18:33:04Z」。
    抠不到（换个说法、没有时间）就返回 None——那种情况按当前故障处理。
    """
    m = re.search(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})Z?", err or "")
    if not m:
        return None
    try:
        return calendar.timegm(time.strptime(m.group(1) + "T" + m.group(2),
                                             "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def check_active_probe(verdicts, status):
    ap = status.get("activeProbe") or {}
    if not ap.get("enabled"):
        verdicts.append(Verdict("INFO", "在位探活未启用", "activeProbe.enabled=false"))
        return
    members = ap.get("members") or {}
    threshold = ap.get("failThreshold") or 3
    bad = [(k, v) for k, v in members.items()
           if (v.get("consecutiveFailures") or 0) >= threshold]
    if bad:
        detail = ", ".join("%s(%d 次失败)" % (k, v.get("consecutiveFailures"))
                           for k, v in sorted(bad)[:6])
        verdicts.append(Verdict("WARN", "%d 个在位成员连续探活失败" % len(bad), detail))
    else:
        lat = [(v.get("lastLatencyMs") or 0) for v in members.values()]
        rng = ("%d~%dms" % (min(lat), max(lat))) if lat else "无数据"
        verdicts.append(Verdict("OK", "在位探活正常",
                                "%d 成员全绿，延迟 %s" % (len(members), rng)))


def check_forward(verdicts, status):
    fw = status.get("forward") or {}
    total = fw.get("total") or 0
    dial = fw.get("dialMs") or 0
    at = fw.get("at") or ""

    if not total:
        verdicts.append(Verdict("WARN", "没有转发记录", "forward.total=0"))
        return

    age = None
    if at:
        try:
            # forward.at 是 RFC3339，带容器时区偏移（compose 设 TZ=Asia/Shanghai，
            # 形如 ...+08:00），不是 UTC 带 Z。旧写法 strptime 固定格式在
            # +08:00 上必失败，age 恒为 None，stale 检查悄悄跳过。
            # fromisoformat 同时接受 Z 与 +08:00 两种后缀。
            ts = datetime.fromisoformat(at.replace("Z", "+00:00"))
            age = time.time() - ts.timestamp()
        except Exception:
            age = None
    if age is not None and age > MAX_FORWARD_AGE_SEC:
        verdicts.append(Verdict("WARN", "转发记录陈旧",
                                "最后转发在 %d 秒前（阈值 %d）" % (age, MAX_FORWARD_AGE_SEC)))

    if dial > DIAL_MS_WARN:
        verdicts.append(Verdict("WARN", "拨号延迟过高",
                                "dialMs=%d（阈值 %d）" % (dial, DIAL_MS_WARN)))
    else:
        verdicts.append(Verdict("OK", "转发正常",
                                "total=%d dialMs=%d" % (total, dial)))


def check_sources(verdicts, status):
    srcs = status.get("sources") or {}
    if not srcs:
        verdicts.append(Verdict("WARN", "没有源健康数据", "sources 为空"))
        return
    backed_off = []
    for k, v in srcs.items():
        bu = v.get("backoffUntil") or ""
        if bu and not str(bu).startswith("0001"):
            backed_off.append(k)
    if srcs and len(backed_off) == len(srcs):
        verdicts.append(Verdict("WARN", "所有供给源都在退避期",
                                "无可用供给，自动建池会失败"))
    else:
        verdicts.append(Verdict("OK", "供给源健康",
                                "%d 源，退避 %d" % (len(srcs), len(backed_off))))


def check_cf_segment(verdicts, ips):
    """在位成员可达性抽查。

    2026-10-21 运营商把 CF 段掐了 7 小时，症状是 i/o timeout（静默丢包），
    不是 connection refused。TCP 探测能区分这两者：被丢包的地址会超时。
    用池内成员做抽查，不新增外部依赖。

    2026-11-05 起池里会有官方段外的反代地址，所以这里测的是「成员通不通」，
    不再是「官方段通不通」——但故障信号（整片超时＝被掐）完全一样。
    """
    if not ips:
        return
    sample = ips[:3]
    unreachable = []
    for ip in sample:
        s = socket.socket()
        s.settimeout(5)
        try:
            s.connect((ip, 443))
        except Exception:
            unreachable.append(ip)
        finally:
            s.close()
    if len(unreachable) == len(sample):
        verdicts.append(Verdict("CRITICAL", "在位成员全部不可达",
                                "抽查 %s 全部超时——疑似运营商掐断" %
                                ", ".join(sample)))
    elif unreachable:
        verdicts.append(Verdict("WARN", "部分在位成员不可达",
                                "抽查超时：%s" % ", ".join(unreachable)))
    else:
        verdicts.append(Verdict("OK", "在位成员可达",
                                "抽查 %s 全部连通" % ", ".join(sample)))


def check_cfnat(verdicts, status):
    cn = status.get("cfnat") or {}
    if not cn.get("running"):
        verdicts.append(Verdict("CRITICAL", "cfnat 未运行", json.dumps(cn)[:200]))
    else:
        verdicts.append(Verdict("OK", "cfnat 运行中",
                                "pid=%s startedAt=%s" % (cn.get("pid"), cn.get("startedAt"))))


def inspect(record_samples=True):
    verdicts = []
    health = check_health(verdicts)
    if health is None:
        return verdicts, None

    try:
        status = http_json(API_BASE + "/api/status")
    except Exception as e:
        verdicts.append(Verdict("CRITICAL", "/api/status 读取失败",
                                "%s %s" % (type(e).__name__, e)))
        return verdicts, None

    ips = check_pool(verdicts, status)
    check_active_probe(verdicts, status)
    check_forward(verdicts, status)
    check_sources(verdicts, status)
    check_cfnat(verdicts, status)
    check_cf_segment(verdicts, ips or [])

    # 9. 7 天滚动风控（scripts/cf_risk.py）。它自己落盘、自己算基线；
    #    这里只负责把结论并进报告。单独 try：模型挂了不能拖垮巡检本身。
    try:
        import cf_risk
        for level, title, detail in cf_risk.check(status, record_sample=record_samples):
            verdicts.append(Verdict(level, title, detail))
    except Exception as e:
        verdicts.append(Verdict("INFO", "风控模型不可用",
                                "%s %s" % (type(e).__name__, e)))
    return verdicts, status


# ---- 推送 ---------------------------------------------------------------


def send_telegram(text):
    _load_token_from_openclaw()
    _load_chat_from_openclaw()
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:
        return False, "未配置 TELEGRAM_TOKEN / TELEGRAM_CHAT"
    url = "https://api.telegram.org/bot%s/sendMessage" % TELEGRAM_TOKEN
    payload = json.dumps({"chat_id": TELEGRAM_CHAT, "text": text,
                          "disable_web_page_preview": True}).encode("utf-8")

    # 先走本地 sing-box 代理（NAS 上 api.telegram.org 被 DNS 污染到 Meta 的
    # IP 段，直连必然超时），失败再试直连——将来 DNS 若被修好，兜底这条路
    # 会自己生效，不必回来改脚本。
    #
    # 每条路重试一次：2026-11-03 那三次丢失都是「一次超时就放弃」。
    # 代理端口刚重启时会有十几秒不可用，多打一次就能过去。
    attempts = []
    if TELEGRAM_PROXY:
        attempts.append(("代理 " + TELEGRAM_PROXY, TELEGRAM_PROXY))
    attempts.append(("直连", ""))

    tried = []
    last = ""
    for label, proxy in attempts:
        for attempt in range(2):
            try:
                import urllib.request as u
                handlers = [u.ProxyHandler(
                    {"http": proxy, "https": proxy} if proxy else {})]
                opener = u.build_opener(*handlers)
                req = u.Request(url, data=payload,
                                headers={"Content-Type": "application/json"})
                with opener.open(req, timeout=25) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True, "已推送（%s）" % label
                # API 明确拒绝（chat 不存在、bot 被封）——重试无意义，换下一条路。
                last = "%s 拒绝：%s" % (label, str(body.get("description"))[:120])
                break
            except Exception as e:
                last = "%s 失败：%s %s" % (label, type(e).__name__, e)
                tried.append(label)
                if attempt == 0:
                    time.sleep(3)
    if not TELEGRAM_PROXY:
        last += "（未配置 CF_TG_PROXY，从未尝试代理——NAS 上直连必失败）"
    return False, last


# ---- 未送达告警的补发队列 ------------------------------------------------
#
# 2026-11-03 实测：CF 官方段被掐断的三次告警全部没送达，日志里只留下
# 「推送：失败」四个字，然后就没有然后了。巡检脚本自己判断出了问题，
# 却把结论丢在地上——这比不巡检更糟，因为它会让人以为「没消息=没事」。
#
# 做法与 cfnat-watchdog 一致：发不出去就排队，下一轮先补发，再发新的。
# 队列文件刻意放在项目根目录，不写进 data/——那是生产账本与日志目录，
# 巡检不该往里加文件。

QUEUE_FILE = os.environ.get("CF_TG_QUEUE", "/vol1/1000/Docker/CFNat/cf-inspect-pending.json")
QUEUE_MAX = 20


def _queue_load():
    try:
        with open(QUEUE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _queue_save(items):
    tmp = QUEUE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, QUEUE_FILE)
    except Exception as e:
        print("队列写入失败：%s" % e, file=sys.stderr)


def flush_pending():
    """每轮最多补发一条，避免积压后一次性刷屏。"""
    items = _queue_load()
    if not items:
        return None
    head = items.pop(0)
    age_min = int((time.time() - head.get("t", time.time())) // 60)
    text = "[补发·%d 分钟前]\n%s" % (age_min, head.get("text", ""))
    ok, why = send_telegram(text)
    if ok:
        _queue_save(items)
        return "补发成功（剩 %d 条）" % len(items)
    items.insert(0, head)          # 还是发不出去，原样放回
    _queue_save(items)
    return "补发失败（%s）" % why


def enqueue(text):
    items = _queue_load()
    items.append({"t": int(time.time()), "text": text})
    del items[:-QUEUE_MAX]
    _queue_save(items)
    return len(items)



# ---- 把判定翻译成人话 ----------------------------------------------------
#
# 2026-11-28 主席原话：「这特么谁能看懂」。旧报告是一串
#   ! [CRITICAL] 生效池没有 IP — proxyAuto.ips 为空，域名 27 个
# 读完之后既不知道该不该管，也不知道该做什么。真正要回答的只有三件事：
#   出了什么事 / 现在还能不能上网 / 我要不要动手。
#
# 技术原文一个字都不删，只是压到最下面「技术细节」里，排查时照抄即可。
# 表里每项是 (什么事, 影响, 怎么办)，用标题前缀匹配——动态标题（带数字的）
# 也能命中，最长前缀优先。

HINTS = [
    ("健康端点不可达",
     ("巡检连不上本机的管理接口，程序可能已经挂了", "大概率上不去",
      "上 NAS 看 docker ps -a | grep cloudflare-tools，再看 logs 末尾")),
    ("健康端点返回 ok=false",
     ("程序还在跑，但自检没通过", "可能上不去", "看 /api/status 里的 error 字段")),
    ("生效池没有 IP",
     ("IP 池和域名兜底都空了", "上不去", "等自动换池；两小时不恢复就手动点一次优选")),
    ("生效池只剩域名兜底",
     ("IP 池空了，只有域名在顶着", "能上，但速度打折",
      "先不用管，程序每 5 分钟会自己重试建池")),
    ("池内 CF 段少于 2 个",
     ("池子全挤在一个网段，那段一挂就全灭", "现在没事，出事就是全断", "")),
    ("正在靠域名兜底撑",
     ("IP 池没了，现在靠域名转发", "能上，速度打折", "")),
    ("个在位成员连续探活失败",
     ("池里有 IP 连续探活失败（已经死了）", "流量落到剩下的上，可能变慢", "")),
    ("没有转发记录",
     ("cfnat 还没收到过任何连接", "要么没人用，要么刚重启", "")),
    ("转发记录陈旧",
     ("上一次转发已经过去很久", "要么现在没人用，要么链路断了", "")),
    ("拨号延迟过高",
     ("cfnat 建立连接明显变慢", "上网会卡", "等自动换池；持续变慢就手动点优选")),
    ("没有源健康数据",
     ("拿不到新 IP 的供给情况", "池子只会缩不会长", "看 /api/status 的 sources 字段")),
    ("所有供给源都在退避期",
     ("所有订阅源都在退避，暂时拿不到新 IP", "池子只会缩不会长",
      "等退避结束；一直这样说明订阅源废了")),
    ("在位成员全部不可达",
     ("抽查的池内成员全部连不上", "现在上不去", "等自动换池，同时确认是不是运营商掐段")),
    ("部分在位成员不可达",
     ("抽查有几个成员连不上", "能上，可能变慢", "")),
    ("cfnat 未运行",
     ("转发进程没在跑，1234 端口没人在听", "上不去",
      "在 NAS 执行 docker compose up -d，或看 cf.log")),
    ("/api/status 读取失败",
     ("管理系统接口读不到", "可能上不去", "看 docker logs --tail 100")),
    ("官方 IP 段整体不可达",
     ("运营商把 CF 官方段整段掐了", "换池也没用，只能靠池里现有的非官方段地址",
      "等恢复；要长期可用得备一条非 CF 线路")),
    ("官方段仍被封锁",
     ("运营商还在封 CF 官方段", "官方段的新 IP 补不进来", "")),
    ("官方段可达却没进终审",
     ("官方段能过握手，但最后一步没进池", "池子补不进官方段 IP", "")),
    ("官方段可握手但终审全灭",
     ("CF 官方段能握手，但连续两轮一个都没通过——疑似运营商做应用层干扰",
      "新 IP 补不进来，池子会越用越差",
      "先等自动重试；连续两小时不恢复就手动点一次优选")),
    ("终审通过率断崖",
     ("今天验活通过率明显低于平时", "池子会缩小", "")),
    ("供给源大面积失败",
     ("订阅源大面积抓不到 IP", "池子补不进新血", "查订阅源是不是挂了")),
    ("生效池明显缩水",
     ("在位 IP 比平时少了一半以上", "抗风险变弱，容易卡", "手动点一次优选")),
    ("风控模型不可用",
     ("风控基线算不出来（不影响转发）", "判定会少几条参考", "")),
]

# 这些标题命中，说明「现在就上不去」；其余 CRITICAL 只算「随时可能断」。
_DOWN_PREFIXES = (
    "健康端点不可达", "健康端点返回 ok=false", "cfnat 未运行",
    "/api/status 读取失败", "在位成员全部不可达", "生效池没有 IP",
)

TG_TEXT_LIMIT = 4000        # Telegram 单条上限 4096，留点余量


def _hint(title):
    """标题 -> (什么事, 影响, 怎么办)。最长前缀优先，匹配不到返回空串。"""
    best = None
    for prefix, hint in HINTS:
        if title.startswith(prefix):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, hint)
    return best[1] if best else ("", "", "")


def _usage_state(verdicts):
    """一句话回答「现在还能不能上网」。"""
    for v in verdicts:
        if v.level == "CRITICAL" and v.title.startswith(_DOWN_PREFIXES):
            return "现在上不去"
    if any(v.level == "CRITICAL" for v in verdicts):
        return "能上，但随时可能断"
    if any(v.level == "WARN" for v in verdicts):
        return "能上，但状态不好"
    return "正常"


def _clip(text):
    if len(text) <= TG_TEXT_LIMIT:
        return text
    cut = text[:TG_TEXT_LIMIT].rsplit("\n", 1)[0]
    return cut + "\n…（超长，技术细节已截断）"


def format_report(verdicts):
    bad = [v for v in verdicts if v.level in ("WARN", "CRITICAL")]
    lines = ["cloudflare-tools 巡检 · %s" %
             time.strftime("%Y-%m-%d %H:%M:%S"),
             "结论：%s" % _usage_state(verdicts)]

    if not bad:
        # 正常的时候也要能一眼看出「池子几个人在岗」，否则 --always 发的
        # 日报只剩一句「正常」，等于没说。
        pool = [v for v in verdicts if v.title == "生效池在位"]
        if pool:
            lines.append("池子：%s" % pool[0].detail)

    if bad:
        crit = [v for v in bad if v.level == "CRITICAL"]
        warn = [v for v in bad if v.level == "WARN"]
        lines.append("")
        lines.append("出了什么事：")
        todos = []
        shown = 0
        for v in crit + warn:
            what, _effect, todo = _hint(v.title)
            if not what:
                what = v.title
            if shown >= 6:
                continue
            shown += 1
            lines.append("%d. %s" % (shown, what))
            if todo and todo not in todos:
                todos.append(todo)
        rest = len(crit) + len(warn) - shown
        if rest > 0:
            lines.append("…另有 %d 条，见下面的技术细节" % rest)
        if todos:
            lines.append("")
            lines.append("建议动作：")
            for t in todos[:4]:
                lines.append("· " + t)

    lines.append("")
    lines.append("技术细节（排查用）：")
    for v in verdicts:
        lines.append("  " + v.as_text())
    return _clip("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description="cloudflare-tools 确定性巡检")
    ap.add_argument("--dry-run", action="store_true", help="只判定，不推送")
    ap.add_argument("--always", action="store_true", help="无论是否异常都推送")
    args = ap.parse_args()

    try:
        verdicts, _ = inspect(record_samples=not args.dry_run)
    except Exception as e:
        print("巡检脚本自身故障：%s %s" % (type(e).__name__, e), file=sys.stderr)
        return 2

    report = format_report(verdicts)
    print(report)

    bad = [v for v in verdicts if v.level in ("WARN", "CRITICAL")]

    if args.dry_run:
        print("\n[dry-run] 跳过推送与补发")
        return 1 if bad else 0

    # 补发必须先于「本轮有无告警」的判断，这一点极其要紧。
    #
    # 早先的写法是「无告警就 return 0」，补发排在它后面——于是出现一个
    # 反向的陷阱：断网时告警推送失败入队，几分钟后网络恢复，下一轮巡检
    # 一切正常，脚本直接返回，队列再也不会被碰。故障恢复得越快，那条
    # 告警丢得越彻底。排队补发的意义就在于「没消息≠没事」，而它自己
    # 只在有事的时候才工作，等于没修。
    flushed = flush_pending()
    if flushed:
        print("\n补发：%s" % flushed)

    if not (bad or args.always):
        return 0

    # 再发这一轮的。顺序不能反：先发新的会让补发永远排在后面，
    # 一旦持续有告警，旧的永远发不出去。

    ok, why = send_telegram(report)
    if ok:
        print("\n推送：成功（%s）" % why)
        return 1 if bad else 0

    # 发不出去就把结论存下来。丢在地上的告警等于没有告警，还会让人误以为
    # 「没消息=没事」——2026-11-03 那三次断网告警就是这么消失的。
    pending = enqueue(report)
    print("\n推送：失败（%s）→ 已入队，待下轮补发（队列 %d 条）" % (why, pending))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
