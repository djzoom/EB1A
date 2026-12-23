#!/usr/bin/env python3
"""
Check USCIS and DOS websites for new data files and download them.

Usage:
    python scripts/check_data_updates.py              # check + download
    python scripts/check_data_updates.py --dry-run    # check only, no download
"""
import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
USCIS_DIR = REPO_ROOT / "data" / "raw" / "uscis"
DOS_DIR = REPO_ROOT / "data" / "raw" / "dos"
INDEX_HTML = REPO_ROOT / "index.html"
# 递交用表宽限期(天):USCIS 承诺公告后一周内指定用表,实测多为当天(2026-10 期 9/29 当天)。
# 超过宽限仍是 '?' 就说明自动补判没跑通,必须有人去看一眼。
CHART_GRACE_DAYS = 3

MONTHS = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]

USCIS_BASE = "https://www.uscis.gov/sites/default/files/document/data"
DOS_BASE = "https://travel.state.gov/content/dam/visas/Statistics/Immigrant-Statistics/MonthlyIVIssuances/Excel"
# travel.state.gov 的 Akamai 规则挂在主机名上:对托管 runner 一律 403,而同一 /content/dam/ 路径
# 在 adoption.state.gov / childabduction.state.gov 两个镜像上实测 200(sniff_visa_bulletin.py 的
# 公告抓取就是这么活下来的)。文件与列表页都按主机顺序逐个试,主机对了路径一个字不用改。
DOS_HOSTS = ["travel.state.gov", "adoption.state.gov", "childabduction.state.gov"]


def dos_host_variants(url: str) -> list[str]:
    """把 travel.state.gov 的 URL 展开成三个主机的候选,主站在前。"""
    out = []
    for h in DOS_HOSTS:
        u = re.sub(r"^https://[^/]+/", f"https://{h}/", url)
        if u not in out:
            out.append(u)
    return out


def emit_env(key: str, val: str):
    """写 $GITHUB_ENV，供 workflow 后续步骤(Bark 通知)读取。"""
    p = os.environ.get("GITHUB_ENV")
    if not p:
        return
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"{key}<<__EOF__\n{val}\n__EOF__\n")


# travel.state.gov(Akamai)对非浏览器 UA 返回 403(2026-07 起连 Actions runner 也被挡),
# 用完整浏览器头提高通过率;仍被挡时靠锚点文件兜底(见 _dos_anchor)。
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _request(url: str, method: str = "GET") -> urllib.request.Request:
    req = urllib.request.Request(url, method=method)
    for k, v in BROWSER_HEADERS.items():
        req.add_header(k, v)
    return req


def _get_text(url: str) -> str:
    """GET 页面文本(失败返回空串并打印 HTTP 状态,便于区分 403被挡/404没发)。
    仅 runner 能真正访问官网,容器/沙箱会被挡。"""
    try:
        resp = urllib.request.urlopen(_request(url), timeout=30)
        return resp.read().decode("utf-8", "ignore")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        print(f"  无法获取页面 {url}: {e}")
        return ""


DOS_LIST_PAGE = ("https://travel.state.gov/content/travel/en/legal/visa-law0/visa-statistics/"
                 "immigrant-visa-statistics/monthly-immigrant-visa-issuances.html")


def _wayback_recent_text(url, max_age_days=35):
    """官网屏蔽 runner 时的兜底：取该页 Wayback 新近(≤max_age_days 天)快照的文本。
    过旧快照会低估『官方最新』造成假阴性（官方恢复发布却报"没发"），故宁可弃用，
    并请求主动存档刷新（Save Page Now，匿名 GET 实测会真实触发抓取），下次巡检再读。"""
    snap = None
    try:
        body = _get_text("https://archive.org/wayback/available?url="
                         + urllib.parse.quote(url, safe=""))
        if body:
            snap = json.loads(body).get("archived_snapshots", {}).get("closest")
    except ValueError:
        snap = None
    if snap and snap.get("available") and str(snap.get("status")) == "200":
        try:
            ts = datetime.strptime(snap["timestamp"], "%Y%m%d%H%M%S")
        except (ValueError, KeyError):
            ts = None
        if ts and (datetime.utcnow() - ts).days <= max_age_days:
            print(f"  [wayback] 官网不可达，改用 {ts:%Y-%m-%d} 的列表页快照核对官方最新")
            return _get_text(snap["url"])
        print("  [wayback] 列表页快照过旧，弃用并请求刷新存档（下次巡检读取）")
    else:
        print("  [wayback] 列表页暂无可用快照，请求主动存档（下次巡检读取）")
    try:
        urllib.request.urlopen(_request("https://web.archive.org/save/" + url), timeout=15)
    except (urllib.error.URLError, OSError, TimeoutError):
        pass
    return ""


def dos_official_latest():
    """从 DOS 列表页解析"官方实际已发布"的最新 FSC/出生地 月度签发 (year, month)。
    只有官方比本地新才算真漏抓——消除"按日历落后但官方根本没发"的误报。
    正则不锚定 Excel/FY 路径:xlsx 和 PDF 链接都算"官方已发布",并兼容
    NOVEMBER2021 这类无空格的历史命名变体（Wayback 快照里的改写链接同样匹配）。
    官网被挡(403)时退而读列表页的新近 Wayback 快照——官方恢复发布也能在
    ≤35 天内被发现,不再依赖锚点 120 天过期提醒;两路都不可得才返回 None。"""
    html = ""
    for u in dos_host_variants(DOS_LIST_PAGE):
        html = _get_text(u)
        if html:
            break
    if not html:
        html = _wayback_recent_text(DOS_LIST_PAGE)
    if not html:
        return None
    best = None
    for mon, yr in re.findall(
            r'([A-Za-z]+)(?:%20|\s)?(\d{4})%20-%20IV%20Issuances%20by%20FSC', html):
        ml = mon.lower()
        if ml in MONTHS:
            ym = (int(yr), MONTHS.index(ml) + 1)
            if best is None or ym > best:
                best = ym
    if best is None:
        print("  DOS 列表页已取回但未解析到任何 FSC 月度链接——页面结构可能已改版,请人工核查")
    return best


def _dos_anchor():
    """读取 data/dos_publication_anchor.json —— 人工核实的"官方实际最新发布"锚点。
    官网对 runner 不可达(403 反爬)时,以锚点代替官网核对:本地 ≥ 锚点即"官方停更,
    非漏抓",不告警;锚点超过 valid_days 未复核则提醒人工确认(防止官方恢复发布后失聪)。
    返回 ((year, month), verified_on: datetime, valid_days) 或 None。"""
    import json
    p = REPO_ROOT / "data" / "dos_publication_anchor.json"
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        m = re.match(r"(\d{4})-(\d{2})$", d["latest"])
        ver = datetime.strptime(d["verified_on"], "%Y-%m-%d")
        return (int(m.group(1)), int(m.group(2))), ver, int(d.get("valid_days", 120))
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        print("  dos_publication_anchor.json 解析失败,忽略锚点")
        return None


def _dos_supplement_latest():
    """data/dos_iv_issuance_china_supplement.json 里最新月份 (year, month)。
    统计目录对 runner 全部 403 后,月度签发由用户下载 PDF、人工抽取补录;补录进了仓库就算"本地已有",
    否则巡检会一直把官方已发而本地缺的月份当漏抓催人。"""
    import json
    p = REPO_ROOT / "data" / "dos_iv_issuance_china_supplement.json"
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            months = json.load(fh).get("months", {})
        ym = [(int(k[:4]), int(k[5:7])) for k in months if re.match(r"^\d{4}-\d{2}$", k)]
        return max(ym) if ym else None
    except (OSError, ValueError, AttributeError):
        print("  dos_iv_issuance_china_supplement.json 解析失败,忽略")
        return None


def _supplement_latest_quarter():
    """data/i140_china_receipts_supplement.json 里最新季度的"季度末" (year, month)。
    社区手工补充的收件数据已进模型,故新鲜度应把它算上(否则误报 xlsx 漏抓)。"""
    import json
    p = REPO_ROOT / "data" / "i140_china_receipts_supplement.json"
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            quarters = json.load(fh).get("quarters", {})
    except (OSError, ValueError):
        return None
    qend = {1: (-1, 12), 2: (0, 3), 3: (0, 6), 4: (0, 9)}
    best = None
    for tag in quarters:
        m = re.match(r"FY(\d+)_Q(\d+)", tag)
        if m:
            fy, q = int(m.group(1)), int(m.group(2))
            dy, mo = qend[q]
            ym = (fy + dy, mo)
            if best is None or ym > best:
                best = ym
    return best


def _newest_month(directory, pattern, regex):
    """目录里匹配 regex(month_name, year) 的最新 (year, month)。"""
    latest = None
    for f in directory.glob(pattern):
        m = re.search(regex, f.name)
        if m and m.group(1) in MONTHS:
            d = (int(m.group(2)), MONTHS.index(m.group(1)) + 1)
            if latest is None or d > latest:
                latest = d
    return latest


def _newest_quarter(pattern, regex):
    """USCIS 季度文件最新的"季度末" (year, month)。FY 季度→日历月：
    Q1=上一日历年12月, Q2=3月, Q3=6月, Q4=9月。"""
    qend = {1: (-1, 12), 2: (0, 3), 3: (0, 6), 4: (0, 9)}
    latest = None
    for f in USCIS_DIR.glob(pattern):
        m = re.search(regex, f.name)
        if m:
            fy, q = int(m.group(1)), int(m.group(2))
            dy, mo = qend[q]
            ym = (fy + dy, mo)
            if latest is None or ym > latest:
                latest = ym
    return latest


def newest_inventory_month():
    """本地已有的最新 I-485 Inventory 月份 (year, month)。"""
    return _newest_month(USCIS_DIR, "I485_Pending_Inventory_*.xlsx",
                         r"I485_Pending_Inventory_([a-z]+)_(\d{4})")


def freshness_report():
    """逐源新鲜度巡检。返回 (report_lines, stale_notes)。
    核心原则：对照"实际可得/已在模型里的数据",而非死板的日历——
    官方自己慢(还没发)不算漏抓,只有"官方已发/数据存在但我们没拿到"才告警。
    report_lines 永远打印(被动存活证明,不推 Bark);stale_notes 非空才告警。"""
    now = datetime.now()
    def behind(ym):
        return (now.year - ym[0]) * 12 + (now.month - ym[1])
    lines, stale = ["## 数据源新鲜度巡检"], []

    def calendar(name, ym, budget, extra="", src=None):
        """USCIS 列表页不可抓 → 退回日历预算判定。

        关键:日历超预算 ≠ 漏抓。若本轮该源的探测是 403(被反爬挡),我们根本看不到官方
        发没发,此时喊"疑似漏抓/改名,请核查 URL"是误导——URL 多半没问题,是通道被封。
        故 403 时只做被动记录、不进 stale(不推 Bark),避免重演 DOS 那轮天天误报。"""
        if ym is None:
            lines.append(f"  {name}: ❓ 本地无文件"); stale.append(f"{name} 本地无任何文件"); return
        b = behind(ym)
        # 403=被反爬挡；None=连不上。两者都意味着"我们是瞎的",不能据此断言漏抓。
        st = _probe_state.get(src) if src is not None else 200
        blind = src is not None and src in _probe_state and st != 404
        if b <= budget:
            lines.append(f"  {name}: 最新 {ym[0]}-{ym[1]:02d}（落后 {b} 月，预算 {budget}）✅{extra}")
        elif blind:
            why = "被反爬挡(403)" if st == 403 else f"探测失败(HTTP {st})"
            lines.append(f"  {name}: 最新 {ym[0]}-{ym[1]:02d}（落后 {b} 月）🔒 {why}"
                         "——无法判定官方是否已发，不计漏抓" + extra)
        else:
            lines.append(f"  {name}: 最新 {ym[0]}-{ym[1]:02d}（落后 {b} 月，预算 {budget}）⚠️漏抓?{extra}")
            stale.append(f"{name} 仅到 {ym[0]}-{ym[1]:02d}（落后 {b} 月，疑似漏抓/改名，请核查 URL）")

    # I-485 库存：USCIS 列表页不可抓 → 日历预算。
    # 预算 3→5：官方自身有过 2025-06~09 连续 4 个月未发(回填逐月扫过、均未命中),
    # 且快照"as of 月初"到实际可下载约滞后 2 个月余，3 个月预算必然周期性误报。
    calendar("I-485 库存(月)", newest_inventory_month(), 5, src="I-485库存")

    # DOS：对照官网列表页"实际已发布最新"。官方比本地新才算真漏抓(消除日历误报)。
    # 官网不可达(403 反爬)时退而对照人工锚点;两者都没有才落到日历预算。
    def fmt(ym):
        return f"{ym[0]}-{ym[1]:02d}"
    dos_local = max([x for x in (
        _newest_month(DOS_DIR, "iv_issuance_*.xlsx", r"iv_issuance_([a-z]+)_(\d{4})"),
        _dos_supplement_latest(),           # 人工补录(PDF 抽取)的月份也算"已有"
    ) if x], default=None)
    dos_official = dos_official_latest()
    anchor = _dos_anchor()
    if dos_official is None and anchor:
        aym, ver, valid = anchor
        age = (now - ver).days
        if dos_local and dos_local >= aym:
            if age <= valid:
                lines.append(f"  DOS 签发量(月): 本地 {fmt(dos_local)} = 锚点官方最新 {fmt(aym)} ✅"
                             f"（官网不可达；{ver:%Y-%m-%d} 人工核实官方最新至 {fmt(aym)}，非漏抓）")
            else:
                lines.append(f"  DOS 签发量(月): 本地 {fmt(dos_local)}；锚点已 {age} 天未复核 ⚠️")
                stale.append(f"DOS 官网持续不可达且锚点已 {age} 天(>{valid})未复核"
                             f"（{ver:%Y-%m-%d} 核实官方仅发至 {fmt(aym)}）——"
                             "请人工确认官方是否恢复发布并更新 data/dos_publication_anchor.json")
        else:
            loc = fmt(dos_local) if dos_local else "无"
            blocked = _probe_state.get("DOS签发") == 403
            lines.append(f"  DOS 签发量(月): 本地 {loc} < 锚点官方 {fmt(aym)} ⚠️真漏抓"
                         + ("（runner 被 403 挡，需手动下载）" if blocked else ""))
            if blocked:
                # 通道被封时自动抓取修不了,天天催没有意义:每周一提醒一次手动下载。
                # 2026-12-02 实测三主机统计目录全 403,而官方已恢复发布到 ≥2026-02。
                if now.weekday() == 0:
                    stale.append(f"DOS 官方已发布 {fmt(aym)} 但本地仅 {loc}；runner 被 403 挡住——"
                                 "请从住宅 IP 下载缺失月份放入 data/raw/dos/"
                                 "（命名 iv_issuance_<month>_<year>.xlsx）")
            else:
                stale.append(f"DOS 官方(人工锚点)已发布 {fmt(aym)} 但本地仅 {loc}，请修抓取/URL")
    elif dos_official is None:
        calendar("DOS 签发量(月)", dos_local, 5, "（官网不可达，按日历预算）")
    elif dos_local is None or dos_official > dos_local:
        loc = f"{dos_local[0]}-{dos_local[1]:02d}" if dos_local else "无"
        lines.append(f"  DOS 签发量(月): 官方已发 {dos_official[0]}-{dos_official[1]:02d}，本地 {loc} ⚠️真漏抓")
        stale.append(f"DOS 官方已发布 {dos_official[0]}-{dos_official[1]:02d} 但本地缺，请修抓取/URL")
    else:
        lines.append(f"  DOS 签发量(月): 本地 {dos_local[0]}-{dos_local[1]:02d} = 官方最新 ✅（官方暂未发更新）")

    # I-140 收件：自动抓取(xlsx 或 *_rec_cob.csv)与 supplement 取较新——衡量"数据是否已在模型里"
    i140_auto = max([x for x in (
        _newest_quarter("I140_FY*_Q*.xlsx", r"I140_FY(\d+)_Q(\d+)"),
        _newest_quarter("I140_FY*_Q*_rec_cob.csv", r"I140_FY(\d+)_Q(\d+)"),
    ) if x], default=None)
    i140_sup = _supplement_latest_quarter()
    i140_latest = max([x for x in (i140_auto, i140_sup) if x], default=None)
    calendar("I-140 季度收件", i140_latest, 9, src="I-140收件")
    if i140_auto and i140_sup and i140_sup > i140_auto:
        lines.append(f"    (注:已自动抓到 {i140_auto[0]}-{i140_auto[1]:02d}(xlsx/CSV 均支持)；"
                     f"更新的 {i140_sup[0]}-{i140_sup[1]:02d} 暂由 supplement.json 提供，"
                     "待 USCIS 发布该季文件后自动接替)")

    # I-140 待签(季)：USCIS 列表页不可抓 → 日历预算(当前 ✅)
    calendar("I-140 待签(季)", _newest_quarter("I140_I360_I526_Approved_FY*_Q*.xlsx",
                                               r"Approved_FY(\d+)_Q(\d+)"), 9, src="I-140待签")

    # 通道健康度：被封锁不该静默。这里只写进报告(每轮打印,不推 Bark)——
    # 免得像 DOS 那轮天天误报，但也不至于几个月后才发现自己早就瞎了。
    blocked = sorted(s for s, st in _probe_state.items() if st == 403)
    if blocked:
        lines.append(f"  🔒 通道状态：{len(blocked)} 个源探测返回 403(被反爬挡)——"
                     f"{'、'.join(blocked)}；抓取已失效，新数据需人工补录或换出口 IP")
    return lines, stale


def chart_pending_note(now=None):
    """本月递交用表(index.html 的 FILING_CHART)仍为 '?' 且公告发布已超宽限期 → 返回告警文案;否则 None。

    自动补判每班都会问 USCIS；这里不管它为什么没填上(USCIS 没发、通道断了、页面改版)，
    只看值有没有填上，填不上就每天提醒人去看一眼。"""
    now = now or datetime.now()
    try:
        s = INDEX_HTML.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"var VB_YEAR = (\d+), VB_MON = (\d+);", s)
    c = re.search(r"var FILING_CHART = '([^']*)'", s)
    if not m or not c or c.group(1) in ("A", "B"):
        return None
    vy, vm = int(m.group(1)), int(m.group(2))
    r = re.search(r"var VB_RELEASED = '(\d{4}-\d{2}-\d{2})'", s)
    # 发布日未知时按公告期月份 1 号起算——到那天 USCIS 必然已公布。
    base = datetime.strptime(r.group(1), "%Y-%m-%d") if r else datetime(vy, vm, 1)
    days = (now - base).days
    if days <= CHART_GRACE_DAYS:
        return None
    return (f"{vy}年{vm}月递交用表仍未录入（公告发布已 {days} 天；USCIS 通常当天至一周内公布，"
            "自动补判未取到）——请打开 USCIS 用表页核对，"
            "再到 Sniff Visa Bulletin 工作流只填 manual_chart 一键录入")


# 近四期发布于 9/29、10/22、11/27、12/22；25 号起仍无消息才值得每天叫人
BULLETIN_OVERDUE_DAY = 25


def bulletin_pending_note(now=None, log=None):
    """公告还没录入时返回提醒文案，否则 None。随每日巡检跑，天然每天至多一条。

    三种情况要叫人：已知发布但数字没录入；本月的期到了月内还缺；25 号后下月的期仍无消息。"""
    now = now or datetime.now()
    if log is None:
        log = json.loads((REPO_ROOT / "data" / "release_log.json").read_text(encoding="utf-8"))
    cur = (now.year, now.month)
    nxt = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    how = "请核对官网，再到 Sniff Visa Bulletin 工作流填 manual_bulletin / manual_fad / manual_dff 录入"
    for ym in (cur, nxt):
        tag = f"{ym[0]}-{ym[1]:02d}"
        rec = next((r for r in log if r.get("bulletin") == tag), None)
        if rec and not rec.get("partial"):
            continue
        if rec:
            return f"{tag} 期签证公告已发布，但表A/表B 还没录入——{how}"
        if ym == cur:
            return f"{tag} 期签证公告至今没有记录（本月已生效）——{how}"
        if now.day >= BULLETIN_OVERDUE_DAY:
            return f"{tag} 期签证公告到 {now.day} 号仍未探到，可能是探测通道失效——{how}"
    return None


def probe_status(url: str):
    """HEAD 探测,返回 HTTP 状态码(连接失败返回 None)。403=被反爬挡,404=文件不存在。"""
    try:
        resp = urllib.request.urlopen(_request(url, method="HEAD"), timeout=15)
        return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return None


def probe_url(url: str) -> bool:
    return probe_status(url) == 200


_probe_diag_done = set()
# 各数据源"首个缺失项"的探测状态码,供 freshness_report 判别"被封锁"还是"真漏抓"。
# 403 = 通道被反爬挡(我们是瞎的,无从判断官方发没发) → 不能喊"漏抓/改名,请核查 URL"。
_probe_state: dict[str, int | None] = {}


def probe_diag(source: str, url: str):
    """探测并在该数据源首次未命中时打印一行状态码诊断。
    区分 403(被反爬挡)与 404(官方未发布/命名不符)正是 2026-07 DOS 误报的教训——
    USCIS 各源若也被封锁,没有这行日志就会静默失败、几个月后才以误导文案告警。"""
    st = probe_status(url)
    if st != 200 and source not in _probe_diag_done:
        _probe_state.setdefault(source, st)
        _probe_diag_done.add(source)
        name = url.rsplit("/", 1)[-1][:60]
        print(f"  [诊断] {source} 首个缺失项探测 {name} → HTTP {st}"
              "（403=被反爬挡，404=官方未发布/命名不符）")
    return st


def download(url: str, dest: Path) -> bool:
    try:
        resp = urllib.request.urlopen(_request(url), timeout=30)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(resp.read())
        return True
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        print(f"  DOWNLOAD FAILED: {e}")
        return False


# I-485 库存文件的候选命名。2026-05 起 eb_inventory_<month>_<year>.xlsx 对 5–10 月全部 404,
# 而官方数据页已列出 7/6、8/5、9/3、10/5 等快照(2026-11-07 巡检告警),说明命名变了。
# 列表页对托管 runner 常 403,只能逐个试;哪个命中用哪个,并把命中的模式打进日志。
I485_URL_PATTERNS = [
    "eb_inventory_{m}_{y}.xlsx",        # 2024–2026-04 的既有命名,保持首位
    # 2026-11-07 托管 runner 抓到官方数据页实际链接:eb_inventory_october_2026_v1.xlsx、
    # eb_inventory_september_2026_v1.xlsx——新命名带 _v1 版本后缀;留 _v2/_v3 给官方改版。
    "eb_inventory_{m}_{y}_v1.xlsx",
    "eb_inventory_{m}_{y}_v2.xlsx",
    "eb_inventory_{m}_{y}_v3.xlsx",
    "eb_inventory_{M}_{y}.xlsx",
    "EB_inventory_{m}_{y}.xlsx",
    "eb_inventory_{m3}_{y}.xlsx",
    "eb_inventory_{m}{y}.xlsx",
    "eb_inventory_{y}_{mm}.xlsx",
    "eb_i485_inventory_{m}_{y}.xlsx",
    "i485_eb_inventory_{m}_{y}.xlsx",
    "I485_EB_Inventory_{M}_{y}.xlsx",
    "i485_inventory_{m}_{y}.xlsx",
    "eb_inventory_{m}_{y}.csv",
]
USCIS_DATA_PAGE = "https://www.uscis.gov/tools/reports-and-studies/immigration-and-citizenship-data"


def i485_candidate_urls(month_name: str, year: int) -> list[str]:
    """按 I485_URL_PATTERNS 展开某月的候选下载地址,去重、保序。"""
    mm = f"{MONTHS.index(month_name) + 1:02d}"
    seen, out = set(), []
    for p in I485_URL_PATTERNS:
        u = f"{USCIS_BASE}/" + p.format(m=month_name, M=month_name.capitalize(),
                                        m3=month_name[:3], y=year, mm=mm)
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def discover_i485_links() -> list[str]:
    """候选全部未命中时抓官方数据页,把疑似库存文件链接打进日志(不下载)。
    列表页对托管 runner 可能 403——那样也只打一行状态,下一步靠人看日志改 I485_URL_PATTERNS。"""
    html = _get_text(USCIS_DATA_PAGE)
    if not html:
        return []
    links = sorted(set(re.findall(r'href="([^"]*[Ii]nventory[^"]*\.(?:xlsx|xls|csv))"', html)))
    print(f"  [发现] 官方数据页含 {len(links)} 个疑似库存文件链接(请据此更新 I485_URL_PATTERNS):")
    for link in links[:40]:
        print(f"     {link}")
    return links


def check_i485_inventory(dry_run: bool) -> list[str]:
    """Check for new monthly I-485 Pending Inventory snapshots."""
    new_files = []
    now = datetime.now()
    discovered = False

    for year in range(2025, now.year + 1):
        for month_name in MONTHS:
            month_idx = MONTHS.index(month_name) + 1
            if year == now.year and month_idx > now.month:
                break

            local = USCIS_DIR / f"I485_Pending_Inventory_{month_name}_{year}.xlsx"
            if local.exists():
                continue

            urls = i485_candidate_urls(month_name, year)
            hit = None
            for i, url in enumerate(urls):
                st = probe_diag("I-485库存", url) if i == 0 else probe_status(url)
                if st == 200:
                    hit = url
                    break
                if st == 403:
                    break   # 被挡就别再试别的名字,全是 403
            if hit is None:
                if not discovered:
                    discovered = True
                    discover_i485_links()
                continue
            if hit != urls[0]:
                print(f"  [命名] {local.name} 命中非默认模式: {hit.rsplit('/', 1)[-1]}")
            new_files.append(str(local.relative_to(REPO_ROOT)))
            if not dry_run:
                if download(hit, local):
                    print(f"  DOWNLOADED: {local.name}")
                else:
                    new_files.pop()
            else:
                print(f"  AVAILABLE: {local.name}")

    return new_files


def check_i140_quarterly(dry_run: bool) -> list[str]:
    """Check for new I-140 quarterly 收件(Rec-COB) reports.

    USCIS 该系列近年命名多变：旧为多 sheet 的 i140_fyYYYY_qN.xlsx(含 Rec-COB 表)，
    近期改为 CSV i140_fyYY_qN_rec_cob.csv。这里对每个缺失季度按候选清单探测，
    命中即按原扩展名下载(xlsx→I140_FY..._Q..xlsx；csv→..._rec_cob.csv)。
    首次抓到 CSV 时打印表头几行到日志，便于据真实格式补解析器(避免盲解析出错)。"""
    new_files = []
    now = datetime.now()
    current_fy = now.year + 1 if now.month >= 10 else now.year

    for fy in range(2022, current_fy + 2):
        for q in range(1, 5):
            local_xlsx = USCIS_DIR / f"I140_FY{fy}_Q{q}.xlsx"
            local_csv = USCIS_DIR / f"I140_FY{fy}_Q{q}_rec_cob.csv"
            if local_xlsx.exists() or local_csv.exists():
                continue

            yy = fy % 100
            # (远端文件名, 本地落地名)；先 xlsx(各后缀)后 CSV(4位/2位 FY)
            candidates = [
                (f"i140_fy{fy}_q{q}.xlsx", local_xlsx),
                (f"i140_fy{fy}_q{q}_0.xlsx", local_xlsx),
                (f"i140_fy{fy}_q{q}_v1.xlsx", local_xlsx),
                (f"i140_fy{fy}_q{q}_rec_cob.csv", local_csv),
                (f"i140_fy{yy}_q{q}_rec_cob.csv", local_csv),
            ]
            for remote, local in candidates:
                url = f"{USCIS_BASE}/{remote}"
                if probe_diag("I-140收件", url) != 200:
                    continue
                new_files.append(str(local.relative_to(REPO_ROOT)))
                if not dry_run:
                    if download(url, local):
                        print(f"  DOWNLOADED: {local.name}  <- {remote}")
                        if local.suffix == ".csv":
                            _dump_csv_head(local)   # 让 runner 日志暴露真实格式
                    else:
                        new_files.pop()
                else:
                    print(f"  AVAILABLE: {local.name}  <- {remote}")
                break

    return new_files


def _dump_csv_head(path, n=6):
    """打印 CSV 前 n 行到日志/运行摘要——用于据真实列结构补写解析器。"""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            head = [next(fh).rstrip("\n") for _ in range(n)]
    except (OSError, StopIteration) as e:
        head = [f"(读取失败: {e})"]
    msg = [f"## 新 CSV 格式预览: {path.name}"] + [f"  {ln}" for ln in head]
    for ln in msg:
        print(ln)
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if sp:
        try:
            with open(sp, "a", encoding="utf-8") as fh:
                fh.write("\n".join(msg) + "\n")
        except OSError:
            pass


def check_i140_approved(dry_run: bool) -> list[str]:
    """Check for new I-140/I-360/I-526 Approved Awaiting Visa reports."""
    new_files = []
    now = datetime.now()
    current_fy = now.year + 1 if now.month >= 10 else now.year

    for fy in range(2024, current_fy + 2):
        for q in range(1, 5):
            local = USCIS_DIR / f"I140_I360_I526_Approved_FY{fy}_Q{q}.xlsx"
            if local.exists():
                continue

            # USCIS 近期给文件名加了版本后缀(如 ..._q1_v1.xlsx);按 v2→v1→无后缀→_0 顺序探测
            stem = f"eb_i140_i360_i526_performancedata_fy{fy}_q{q}"
            for suffix in ("_v2", "_v1", "", "_0"):
                url = f"{USCIS_BASE}/{stem}{suffix}.xlsx"
                if probe_diag("I-140待签", url) == 200:
                    new_files.append(str(local.relative_to(REPO_ROOT)))
                    if not dry_run:
                        if download(url, local):
                            print(f"  DOWNLOADED: {local.name}  <- {stem}{suffix}.xlsx")
                        else:
                            new_files.pop()
                    else:
                        print(f"  AVAILABLE: {local.name}  <- {stem}{suffix}.xlsx")
                    break

    return new_files


def fy_months(fy: int) -> list[tuple[str, int]]:
    """Return (month_name, calendar_year) for all 12 months of a fiscal year."""
    result = []
    for m in range(10, 13):
        result.append((MONTHS[m - 1], fy - 1))
    for m in range(1, 10):
        result.append((MONTHS[m - 1], fy))
    return result


def check_dos_issuance(dry_run: bool) -> list[str]:
    """Check for new DOS Monthly IV Issuance files.

    每个缺失月按候选命名探测(标准"MONTH%20YYYY"+历史出现过的无空格"MONTHYYYY"变体)。
    对第一个缺失月打印探测 HTTP 状态码:403=整站反爬挡了 runner(修 UA/等解封),
    404=官方确实没发该月(配合锚点判定停更),二者含义完全不同。"""
    new_files = []
    now = datetime.now()
    current_fy = now.year + 1 if now.month >= 10 else now.year

    for fy in range(2024, current_fy + 1):
        for month_name, cal_year in fy_months(fy):
            if cal_year > now.year or (cal_year == now.year and MONTHS.index(month_name) + 1 > now.month):
                continue

            local = DOS_DIR / f"iv_issuance_{month_name}_{cal_year}.xlsx"
            if local.exists():
                continue

            tail = ("%20-%20IV%20Issuances%20by%20FSC%20or%20Place%20of%20Birth"
                    "%20and%20Visa%20Class.xlsx")
            mon_up = month_name.upper()
            paths = [
                f"{DOS_BASE}/FY{fy}/{mon_up}%20{cal_year}{tail}",
                f"{DOS_BASE}/FY{fy}/{mon_up}{cal_year}{tail}",   # NOVEMBER2021 式无空格变体
                f"{DOS_BASE}/{mon_up}%20{cal_year}{tail}",       # 无 FY 子目录(PDF 版就放在根目录)
            ]
            # 每条路径 × 三个主机;首个探测走 probe_diag 记录主站状态,其余静默
            candidates = [u for pth in paths for u in dos_host_variants(pth)]
            for i, url in enumerate(candidates):
                st = probe_diag("DOS签发", url) if i == 0 else probe_status(url)
                if st != 200:
                    continue
                if "travel.state.gov" not in url:
                    print(f"  [镜像] {local.name} 经 {url.split('/')[2]} 取得")
                new_files.append(str(local.relative_to(REPO_ROOT)))
                if not dry_run:
                    if download(url, local):
                        print(f"  DOWNLOADED: {local.name}")
                    else:
                        new_files.pop()
                else:
                    print(f"  AVAILABLE: {local.name}")
                break

    return new_files


def main():
    parser = argparse.ArgumentParser(description="Check for new USCIS/DOS data files")
    parser.add_argument("--dry-run", action="store_true", help="Check only, don't download")
    args = parser.parse_args()

    USCIS_DIR.mkdir(parents=True, exist_ok=True)
    DOS_DIR.mkdir(parents=True, exist_ok=True)

    all_new = []

    print("Checking USCIS I-485 Pending Inventory...")
    all_new.extend(check_i485_inventory(args.dry_run))

    print("Checking USCIS I-140 Quarterly Reports...")
    all_new.extend(check_i140_quarterly(args.dry_run))

    print("Checking USCIS I-140/I-360/I-526 Approved Awaiting Visa...")
    all_new.extend(check_i140_approved(args.dry_run))

    print("Checking DOS Monthly IV Issuance...")
    all_new.extend(check_dos_issuance(args.dry_run))

    print()
    if all_new:
        action = "found" if args.dry_run else "downloaded"
        print(f"=== {len(all_new)} new file(s) {action} ===")
        for f in all_new:
            print(f"  {f}")
    else:
        print("=== All data is up to date ===")

    # 逐源新鲜度巡检：报表永远写运行摘要(被动存活证明，不推 Bark)；
    # 只有"有问题"(漏抓/逾期)或"有新数据"才推 Bark —— 空跑一律静默。
    report, stale = freshness_report()
    bp = bulletin_pending_note()
    if bp:
        report.append("  签证公告: ⚠️ " + bp)
        stale.append(bp)
    cp = chart_pending_note()
    if cp:
        report.append("  递交用表: ⚠️ " + cp)
        stale.append(cp)
    print()
    for ln in report:
        print(ln)
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if sp:
        try:
            with open(sp, "a", encoding="utf-8") as fh:
                fh.write("\n".join(report) + "\n")
        except OSError:
            pass

    notes = []
    if all_new:
        names = "、".join(Path(f).name for f in all_new)
        notes.append(f"新增 {len(all_new)} 个数据文件：{names}")
    if stale:
        notes.append("⚠️ " + "；".join(stale))
    if notes:
        emit_env("BARK_TITLE", "EB1A 数据" + ("（漏抓告警⚠️）" if stale else "更新"))
        emit_env("BARK_BODY", "；".join(notes))
        emit_env("DATA_NOTIFY", "1")

    # Set GitHub Actions output
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write(f"new_files={len(all_new)}\n")

    return 0 if not all_new or not args.dry_run else 0


if __name__ == "__main__":
    sys.exit(main())
