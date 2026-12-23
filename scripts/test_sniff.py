#!/usr/bin/env python3
"""签证公告探测的回归测试。

覆盖三处历史上出过错或最易出错的地方：
  1. 财年目录边界（9 月 vs 10 月）——URL 拼错会导致 100% 漏抓
  2. 命中校验能否拒绝「CDN 返回上一期缓存页」
  3. 表结构被裁剪时解析器必须抛异常，而非静默返回半张表

跑法：python scripts/test_sniff.py
"""
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sniff_visa_bulletin as S

FAILED = []


def check(name, got, want):
    if got == want:
        print(f"  ✅ {name}")
    else:
        print(f"  ❌ {name}\n     期望: {want}\n     实得: {got}")
        FAILED.append(name)


def parse_strict(text):
    """解析并额外报告是否走了位置兜底。
    只比对数值测不出锚定失效——兜底按位置猜，很容易把值蒙对（表B 的老毛病就是
    这样藏了两个月）。锚定是否真的成功，只能看有没有打出那条兜底告警。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fad, dff = S.parse_eb1_china(text)
    return fad, dff, ("锚定失败" in buf.getvalue())


def expect_raises(name, fn):
    try:
        fn()
    except Exception:
        print(f"  ✅ {name}")
        return
    print(f"  ❌ {name} —— 未抛异常")
    FAILED.append(name)


print("## 1. 财年目录边界")
# 1-9 月归当年财年目录；10-12 月归次年。这条边界写错会让整期漏抓。
check("september 2026 → /2026/ 目录",
      "/visa-bulletin/2026/visa-bulletin-for-september-2026.html" in S.bulletin_url(2026, 9), True)
check("october 2026 → /2027/ 目录",
      "/visa-bulletin/2027/visa-bulletin-for-october-2026.html" in S.bulletin_url(2026, 10), True)
check("december 2026 → /2027/ 目录",
      "/visa-bulletin/2027/visa-bulletin-for-december-2026.html" in S.bulletin_url(2026, 12), True)
check("january 2027 → /2027/ 目录",
      "/visa-bulletin/2027/visa-bulletin-for-january-2027.html" in S.bulletin_url(2027, 1), True)

print("\n## 2. 多主机冗余")
hosts = set(S.HOSTS)
check("三个镜像主机齐备", hosts,
      {"travel.state.gov", "adoption.state.gov", "childabduction.state.gov"})
check("各主机路径一致（仅 host 不同）",
      len({S.bulletin_url(2026, 9, h).split("/", 3)[3] for h in S.HOSTS}), 1)
check("PDF 两种大小写变体都试",
      [u.rsplit("/", 1)[-1] for u in S.pdf_urls(2026, 9)],
      ["visabulletin_September2026.pdf", "visabulletin_september2026.pdf"])

print("\n## 3. 命中校验（防 CDN 缓存串月）")
GOOD = ("<h1>Visa Bulletin For September 2026</h1>"
        "<table>FINAL ACTION DATES FOR EMPLOYMENT-BASED PREFERENCE CASES</table>")
# 上一期缓存页：导航里含 September 字样，但正文仍是 8 月、且无正表字样
STALE = ("<h1>Visa Bulletin For August 2026</h1><nav>September 2026</nav>"
         "<table>FINAL ACTION DATES</table>")
SOFT404 = "<h1>Page Not Found</h1><p>Visa Bulletin For September 2026</p>"
check("正常 9 月页 → 命中", S.looks_like_bulletin(GOOD, 2026, 9), True)
check("上一期缓存页 → 拒绝", S.looks_like_bulletin(STALE, 2026, 9), False)
check("软 404（无正表字样）→ 拒绝", S.looks_like_bulletin(SOFT404, 2026, 9), False)

print("\n## 4. 解析器结构守卫")
FULL = ("Final Action Dates for Employment-Based Preference Cases "
        "1st C 01JUL23 15OCT22 C C 2nd C 01SEP21 U C C 3rd 01SEP24 01JAN22 01JAN14 01SEP24 01AUG23 "
        "Other Workers 01APR22 01MAY19 01JAN14 01APR22 01DEC21 4th 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
        "Certain Religious Workers 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
        "5th Unreserved C 01DEC16 U C C 5th Set Aside: Rural C C C C C "
        "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C "
        "Dates for Filing for Employment-Based Preference Cases "
        "1st C 01DEC23 01APR23 C C 2nd C 01OCT21 U C C 3rd 01FEB25 01JUN22 01JUL14 01FEB25 01JAN24 "
        "Other Workers 01JUN22 01JUL19 01JUL14 01JUN22 01MAY22 4th 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
        "Certain Religious Workers 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
        "5th Unreserved C 01JAN17 U C C 5th Set Aside: Rural C C C C C "
        "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C")
fad, dff = S.parse_eb1_china(FULL)
check("完整表 → 解析出表A EB-1 中国", fad, "2023-07-01")
check("完整表 → 解析出表B EB-1 中国", dff, "2023-12-01")

# 真实页面里，表B 的表头与 '1st' 行之间隔着一大段说明文字（实测 >700 字符），
# 而表A 没有。旧实现用固定 700 字符窗口找行，于是表B 每次都落进「全文第 N 个 1st 行」
# 的位置兜底——2026-09 期恰好猜对，掩盖了锚定已失效的事实。
# 这里再放一行会被位置兜底优先选中的诱饵：若 grab() 锚定失效，表A/表B 都会取错。
PREAMBLE = ("This chart is used to determine when an applicant may assemble and submit "
            "required documentation to the National Visa Center. " * 12)
# 诱饵与表A 之间必须隔开 >160 字符：位置兜底的正则一次吞 160 字符，
# 诱饵贴太近会把表A 那行 '1st' 一并吞掉，反而让兜底又蒙对，测不出问题。
DECOY = ("Applicants in the 1st 01JAN99 01JAN99 01JAN99 01JAN99 01JAN99 category should note. "
         + "Consult an attorney regarding your individual circumstances before filing. " * 4)
LONG_PREAMBLE = (DECOY
                 + "Final Action Dates for Employment-Based Preference Cases "
                 + "1st C 01JUL23 15OCT22 C C 2nd C 01SEP21 U C C "
                   "3rd 01SEP24 01JAN22 01JAN14 01SEP24 01AUG23 "
                   "Other Workers 01APR22 01MAY19 01JAN14 01APR22 01DEC21 4th 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
                   "Certain Religious Workers 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
                   "5th Unreserved C 01DEC16 U C C 5th Set Aside: Rural C C C C C "
                   "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C "
                 + "Dates for Filing for Employment-Based Preference Cases "
                 + PREAMBLE
                 + "1st C 01DEC23 01APR23 C C 2nd C 01OCT21 U C C "
                   "3rd 01FEB25 01JUN22 01JUL14 01FEB25 01JAN24 "
                   "Other Workers 01JUN22 01JUL19 01JUL14 01JUN22 01MAY22 4th 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
                   "Certain Religious Workers 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
                   "5th Unreserved C 01JAN17 U C C 5th Set Aside: Rural C C C C C "
                   "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C")
fad2, dff2, fb2 = parse_strict(LONG_PREAMBLE)
check("表B 表头后隔长段说明 → 表B 值正确", dff2, "2023-12-01")
check("同一页里有诱饵 1st 行 → 表A 值正确", fad2, "2023-07-01")
check("  ↑ 且两张表都靠锚定拿到，没走位置兜底", fb2, False)

# 第二种失败模式（由第一次修复引入、被 CI 上的告警当场抓到）：
# 表A 的说明文字里会再次出现「Final Action Dates ... Employment」这个短语。
# 若把窗口截到「下一个任意表头」，表A 的窗口会被自己的说明文字切到几乎为零，
# 于是变成表A 走兜底、表B 正常——与修复前恰好对称。正解是截到【对方】的锚点。
SELF_ECHO = ("Final Action Dates for Employment-Based Preference Cases "
             "The table below lists the Final Action Dates for Employment-Based preference "
             "cases; applicants may not file until their priority date is earlier than the "
             "date listed. "
             "1st C 01JUL23 15OCT22 C C 2nd C 01SEP21 U C C "
             "3rd 01SEP24 01JAN22 01JAN14 01SEP24 01AUG23 "
             "Other Workers 01APR22 01MAY19 01JAN14 01APR22 01DEC21 4th 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
             "Certain Religious Workers 15DEC22 15DEC22 15DEC22 15DEC22 15DEC22 "
             "5th Unreserved C 01DEC16 U C C 5th Set Aside: Rural C C C C C "
             "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C "
             "Dates for Filing for Employment-Based Preference Cases "
             "This chart may be used to determine when to assemble documents. "
             "1st C 01DEC23 01APR23 C C 2nd C 01OCT21 U C C "
             "3rd 01FEB25 01JUN22 01JUL14 01FEB25 01JAN24 "
             "Other Workers 01JUN22 01JUL19 01JUL14 01JUN22 01MAY22 4th 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
             "Certain Religious Workers 15JAN23 15JAN23 15JAN23 15JAN23 15JAN23 "
             "5th Unreserved C 01JAN17 U C C 5th Set Aside: Rural C C C C C "
             "5th Set Aside: High Unemployment C C C C C 5th Set Aside: Infrastructure C C C C C")
fad3, dff3, fb3 = parse_strict(SELF_ECHO)
check("表A 说明里重复出现自己的标题 → 表A 值正确", fad3, "2023-07-01")
check("同一页表B 仍然正确", dff3, "2023-12-01")
check("  ↑ 且窗口没被自我截断，没走位置兜底", fb3, False)

TRUNCATED = ("Final Action Dates for Employment-Based Preference Cases "
             "1st C 01JUL23 15OCT22 C C 2nd C 01SEP21 U C C "
             "3rd 01SEP24 01JAN22 01JAN14 01SEP24 01AUG23")
expect_raises("表被裁剪至 3 行 → 抛异常（不返回半张表）",
              lambda: S.parse_eb1_china(TRUNCATED))

print("\n## 5. shell 脚本:变量后紧跟中文必须加花括号")
# 2026-09-18 真实事故:uscis_chart_watch.sh 里的 "...递交用 $label。已自动上线。"
# 在 macOS 自带的 bash 3.2 上,全角句号被吞进变量名 → 查 `label。` 这个不存在的
# 变量 → 撞上 set -u → 脚本当场退出。数据已推送但 Bark 没发出去。
# 这类写法在 Linux/新 bash 上正常,只在用户的机器上炸——本地跑测试也测不出来,
# 只能靠静态扫描。
import glob as _glob  # noqa: E402
import os as _os  # noqa: E402
import re as _re  # noqa: E402
_bad = []
_pat = _re.compile(r'\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7F]')
_root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _f in sorted(_glob.glob(_os.path.join(_root, "scripts", "*.sh"))):
    for _i, _line in enumerate(open(_f, encoding="utf-8"), 1):
        if _pat.search(_line):
            _bad.append(f"{_os.path.basename(_f)}:{_i}")
check(f"scripts/*.sh 无裸 $VAR 紧跟多字节字符{'（命中: ' + ', '.join(_bad) + '）' if _bad else ''}",
      _bad, [])

print("\n## 6. 探测窗口")
# GitHub 一天只兑现几班,跑起来的每一班都必须真去探;发布日(含推断)必须都在窗内。
import json as _json  # noqa: E402
from datetime import datetime  # noqa: E402
_log = _json.load(open(_os.path.join(_root, "data", "release_log.json"), encoding="utf-8"))
_days = sorted(r["day"] for r in _log if r.get("day") is not None)
check(f"历史发布日 {_days} 全在探测窗 {S.DEFAULT_DAY_LO}-{S.DEFAULT_DAY_HI} 内",
      all(S.DEFAULT_DAY_LO <= d <= S.DEFAULT_DAY_HI for d in _days), True)
_now = S.now_et
try:
    for _t, _want in ((datetime(2026, 12, 22, 14, 44), True), (datetime(2026, 12, 25, 3, 0), True),
                      (datetime(2026, 12, 27, 23, 0), True), (datetime(2026, 12, 3, 10, 0), False)):
        S.now_et = lambda _t=_t: _t
        check(f"{_t:%m-%d %a %H:%M} → {'探' if _want else '不探'}", S.gate([])[0], _want)
finally:
    S.now_et = _now

print("\n## 7. 兜底分支不得谎报「已发布」")
# 2026-09 的真实 bug:fetch_filing_chart 改成返回 (chart, fetched_ok) 后,
# probe_target 里的 Wayback 兜底分支漏改,接成了单值 → 拿到元组 → 元组恒为真
# → 无条件走进「USCIS AOS 页已出现该月 → 公告已发布！」。
# 更糟的是它返回 pending,而 run() 的逾期告警条件是 status not in ("hit","pending"),
# 于是「过 20 号仍未命中推 critical 告警」这道防线被一并抑制。
import types  # noqa: E402

_saved = {k: getattr(S, k) for k in
          ("probe_published", "wayback_check", "wayback_last_capture", "wayback_save",
           "fetch_filing_chart", "published_signals", "save_log", "_emit_env")}
_args = types.SimpleNamespace(dry_run=False, force=True)
try:
    S.probe_published = lambda ty, tm: (None, "travel.state.gov HTTP 403", None)
    S.wayback_check = S.wayback_last_capture = S.wayback_save = lambda url: None
    _writes, _env = [], {}
    S.save_log = lambda rows: _writes.append(len(rows))
    S._emit_env = _env.__setitem__
    S.published_signals = lambda ty, tm: []
    st, detail = S.probe_target(2027, 2, "2027-02", [], _args, S.now_et())
    check("没有证据 → 不得判为已发布", ("已发布" in detail, st), (False, "error"))
    check("  ↑ 不写文件、不发通知", (_writes, _env), ([], {}))

    S.published_signals = lambda ty, tm: ["律所快讯已上线"]
    _rows = []
    st, _ = S.probe_target(2027, 2, "2027-02", _rows, _args, S.now_et())
    check("有证据但取不到数字 → 记 partial 并通知", (st, _rows[0]["partial"], "待录入" in _env["BARK_TITLE"]),
          ("pending", True, True))
    check("  ↑ 占位记录不含编造的日期和数字",
          (_rows[0]["detected_et"], _rows[0].get("fad"), _rows[0].get("dff")), (None, None, None))
    _env.clear()
    S.probe_target(2027, 2, "2027-02", _rows, _args, S.now_et())
    check("  ↑ 下一班不重复通知", (_env, len(_rows)), ({}, 1))
finally:
    for k, v in _saved.items():
        setattr(S, k, v)

print("\n## 7b. USCIS 用表：用表与月份必须同一句")
_AOS = ("<p>For Family-Sponsored Filings: you must use the Final Action Dates chart in the Department of State "
        "Visa Bulletin for {m}.</p><p>For Employment-Based Preference Filings: For all employment-based preference "
        "categories, you must use the&nbsp;<strong>{c}</strong> chart in the Department of State Visa Bulletin for "
        "{m}.</p><h2>USCIS {m} Adjustment of Status Filing Charts</h2><h2>Next Month's Adjustment of Status Filing "
        "Charts</h2>{nxt}<h2>Previous</h2> 2026 November 2026")
_page = _AOS.format(m="December 2026", c="Dates for Filing", nxt="<a>January 2027</a>")
check("本月 → B(不受家庭类段落的表A 干扰)", S.parse_filing_chart(_page, 2026, 12), "B")
check("下月只有链接、还没结论 → None(不得套用本月结论)", S.parse_filing_chart(_page, 2027, 1), None)
check("表A 措辞", S.parse_filing_chart(_AOS.format(m="August 2026", c="Final Action Dates", nxt="Coming soon"),
                                    2026, 8), "A")

print("\n## 8. 递交用表：人工一键录入 + 逾期未录入告警")
# 2026-10 期:USCIS 9/29 当天公布用表B。自动补判只在 self-hosted 跑(托管被 403)而自建 runner
# 不存在,本机值守 9/18 后停了,唯一的人工路径又要整期重录 → 线上挂了 17 天「逾期未公布」。
# 两道补丁:--set-chart 只改用表;check_data_updates 在用表超宽限仍为 '?' 时每日告警。
import re  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
import check_data_updates as C  # noqa: E402

_tmp = tempfile.mkdtemp()
_idx = os.path.join(_tmp, "index.html")
shutil.copy(S.INDEX, _idx)
_s = open(_idx, encoding="utf-8").read()
_s = re.sub(r"(var FILING_CHART = ')[^']*(')", r"\g<1>?\g<2>", _s, count=1)
_s = re.sub(r"(var FILING_CHART_STATE = ')[^']*(')", r"\g<1>pending\g<2>", _s, count=1)
_s = re.sub(r"var VB_RELEASED = [^;]*;", "var VB_RELEASED = '2026-09-29';", _s, count=1)
open(_idx, "w", encoding="utf-8").write(_s)
_saved_idx, _saved_c = S.INDEX, C.INDEX_HTML
try:
    S.INDEX, C.INDEX_HTML = _idx, Path(_idx)
    check("发布 2 天内用表为 ? → 不告警(USCIS 正常滞后)", C.chart_pending_note(datetime(2026, 10, 1)), None)
    _note = C.chart_pending_note(datetime(2026, 10, 9))
    check("发布 10 天仍为 ? → 告警", bool(_note and "仍未录入" in _note), True)
    _st, _ = S.set_chart("B")
    check("--set-chart B 写回", _st, "hit")
    check("  ↑ FILING_CHART 变为 B", S.read_vb_state()[2], "B")
    check("  ↑ STATE 变为 ok", "var FILING_CHART_STATE = 'ok'" in open(_idx, encoding="utf-8").read(), True)
    check("录入后不再告警", C.chart_pending_note(datetime(2026, 10, 9)), None)
    check("重复录入同值 → skip(不产生空 PR)", S.set_chart("B")[0], "skip")
    check("非法值 → error", S.set_chart("C")[0], "error")
finally:
    S.INDEX, C.INDEX_HTML = _saved_idx, _saved_c
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n## 8b. 录入替换占位、抓取失败不改状态、每日提醒")
_tmp = tempfile.mkdtemp()
_saved8 = (S.INDEX, S.LOG, S.fetch_filing_chart)
try:
    S.INDEX, S.LOG = os.path.join(_tmp, "index.html"), os.path.join(_tmp, "log.json")
    shutil.copy(_saved8[0], S.INDEX)
    _vy, _vm, _ = S.read_vb_state()
    _ny, _nm = S.next_month(_vy, _vm)
    _tag, _a, _b = f"{_ny}-{_nm:02d}", *S.read_current_ab()
    S.save_log([{"bulletin": _tag, "partial": True, "via": "signal"}])
    _st, _ = S.manual(types.SimpleNamespace(bulletin=_tag, fad=_a, dff=_b, released="", chart="?",
                                            exact=False, dry_run=False))
    _rows = S.load_log()
    check("人工录入替换掉 partial 占位", (_st, len(_rows), _rows[0].get("partial"), _rows[0]["fad"]),
          ("hit", 1, None, _a))
    _before = open(S.INDEX, encoding="utf-8").read()
    S.fetch_filing_chart = lambda ty, tm: (None, False)
    S.resolve_filing_chart()
    check("USCIS 抓取失败 → index.html 不变(不产生 PR)", open(S.INDEX, encoding="utf-8").read() == _before, True)
finally:
    S.INDEX, S.LOG, S.fetch_filing_chart = _saved8
    shutil.rmtree(_tmp, ignore_errors=True)
_N = C.bulletin_pending_note
_done = [{"bulletin": "2026-12"}]
check("24 号还没消息 → 不提醒", _N(datetime(2026, 12, 24), _done), None)
check("25 号还没消息 → 提醒", "2027-01" in (_N(datetime(2026, 12, 25), _done) or ""), True)
check("已知发布未录入 → 当天就提醒",
      "已发布" in (_N(datetime(2026, 12, 22), _done + [{"bulletin": "2027-01", "partial": True}]) or ""), True)
check("两期都已录入 → 不提醒", _N(datetime(2026, 12, 28), _done + [{"bulletin": "2027-01"}]), None)
check("当月期缺失 → 提醒", "本月已生效" in (_N(datetime(2027, 1, 2), _done) or ""), True)

print("\n## 9. I-485 库存：候选命名展开")
# 2026-05 起官方文件命名变了(既有模式对 5–10 月全部 404),改为按候选列表逐个试。
_c = C.i485_candidate_urls("october", 2026)
check("既有模式仍在首位(老文件不受影响)", _c[0].endswith("/eb_inventory_october_2026.xlsx"), True)
check("候选无重复", len(_c) == len(set(_c)), True)
check("含 年_月 数字变体", any(u.endswith("/eb_inventory_2026_10.xlsx") for u in _c), True)
# 2026-11-07 官方数据页实际链接:eb_inventory_october_2026_v1.xlsx(带 _v1 后缀)
check("含官方新命名 _v1 变体", _c[1].endswith("/eb_inventory_october_2026_v1.xlsx"), True)
check("全部指向 USCIS 数据目录", all(u.startswith(C.USCIS_BASE + "/") for u in _c), True)

print("\n## 10. DOS 签发:主机镜像展开")
# travel.state.gov 对托管 runner 403,同路径在 adoption/childabduction 镜像上 200。
_u = C.dos_host_variants(C.DOS_BASE + "/FY2026/OCTOBER%202025%20-%20x.xlsx")
check("主站在前", _u[0].startswith("https://travel.state.gov/"), True)
check("三个主机", [x.split('/')[2] for x in _u], C.DOS_HOSTS)
check("路径不变", len({x.split('/', 3)[3] for x in _u}), 1)

print("\n## 11. DOS 签发:人工补录月份算作本地已有")
check("补录文件最新月份 = 2026-02", C._dos_supplement_latest(), (2026, 2))

print()
if FAILED:
    print(f"❌ {len(FAILED)} 项失败: {FAILED}")
    sys.exit(1)
print("✅ 全部通过")
