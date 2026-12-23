#!/usr/bin/env python3
"""本机值守：每小时从家里的网络问一次公告和递交用表，拿到就提交上线并推 Bark。

为什么要有它：2026-11 起国务院的两个镜像主机对 GitHub 托管 runner 也返回 403，
托管那边只能判断「发了没有」，取不到表A/表B 的数字。家里的网络是否可达要实测，
--install 时会当场探一次并说明结果。

macOS 装成 LaunchAgent 而不是 cron：电脑睡着错过的班次，醒来会补跑；而且它跑在
登录会话里，git 推送能用钥匙串里的凭据。

    python3 scripts/local_watch.py             # 跑一次
    python3 scripts/local_watch.py --install   # 每小时 :17 一次
    python3 scripts/local_watch.py --remove
"""
import os
import platform
import plistlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sniff_visa_bulletin as S  # noqa: E402

ROOT = Path(S.ROOT)
BRANCH = os.environ.get("EB1A_BRANCH", "main")
FILES = ["index.html", "data/release_log.json"]
STATE_DIR = Path.home() / ".eb1a-watchdog"
LOG_FILE = STATE_DIR / "chart.log"
KEY_FILE = Path.home() / ".eb1a_bark_key"
LABEL = "com.eb1a.watch"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
CRON_MARKER = "# eb1a-uscis-chart-watch"
SITE = "https://djzoom.github.io/EB1A/"


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def git(*args, check=True):
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} 失败：{(r.stderr or r.stdout).strip()[:300]}")
    return r


def blocked_reason():
    """本地仓库不适合自动提交时返回原因。绝不替用户切分支、丢改动或推他自己的提交。"""
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != BRANCH:
        return f"当前在 {branch} 分支而非 {BRANCH}"
    if git("diff", "--quiet", "HEAD", "--", *FILES, check=False).returncode != 0:
        return "index.html 或 release_log.json 有未提交的改动"
    if git("rev-list", "--count", f"origin/{BRANCH}..HEAD").stdout.strip() != "0":
        return f"{BRANCH} 上有还没推送的提交"
    return None


def publish(message):
    """提交并推送。推不上去就撤回这次提交，否则以后每次 pull 都会失败、值守从此卡死。"""
    base = git("rev-parse", "HEAD").stdout.strip()
    email = git("config", "user.email", check=False).stdout.strip() or "noreply@localhost"
    git("add", "--", *FILES)
    git("-c", "user.name=eb1a-local-watch", "-c", f"user.email={email}", "commit", "-q", "-m", message)
    r = git("push", "-q", "origin", f"HEAD:{BRANCH}", check=False)
    if r.returncode == 0:
        return True
    log(f"⚠️ 推送失败，已撤回本次提交，下一班重来：{r.stderr.strip()[:300]}")
    git("reset", "-q", "--keep", base)
    return False


def run_once():
    git("fetch", "-q", "origin", BRANCH)
    why = blocked_reason()
    if why:
        log(f"跳过：{why}")
        return 1
    git("merge", "-q", "--ff-only", f"origin/{BRANCH}")

    # 通知要等推送成功再发，所以先把正文截下来
    for k in ("BARK_TITLE", "BARK_BODY", "GITHUB_ENV"):
        os.environ.pop(k, None)
    S._emit_env = lambda k, v: os.environ.__setitem__(k, v)

    class Args:
        force = dry_run = False

    for status, detail in (S.run(Args), S.resolve_filing_chart()):
        log(f"{status}｜{detail}")

    if git("diff", "--quiet", "HEAD", "--", *FILES, check=False).returncode == 0:
        log("无变化")
        return 0
    if not publish("Auto: 签证公告/递交用表更新（本机值守）"):
        return 1
    log("已提交并推送")
    if os.environ.get("BARK_BODY"):
        if not os.environ.get("BARK_KEY") and KEY_FILE.exists():
            os.environ["BARK_KEY"] = KEY_FILE.read_text().strip()
        S.notify_bark(os.environ.get("BARK_TITLE") or "EB1A 更新", os.environ["BARK_BODY"], SITE)
    return 0


def drop_cron():
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    kept = [ln for ln in cur.splitlines() if CRON_MARKER not in ln]
    if len(kept) != len(cur.splitlines()):
        subprocess.run(["crontab", "-"], input="".join(ln + "\n" for ln in kept), text=True, check=True)


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def install():
    STATE_DIR.mkdir(exist_ok=True)
    script = str(Path(__file__).resolve())
    drop_cron()
    if platform.system() == "Darwin":
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        PLIST.write_bytes(plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": [sys.executable, script],
            "StartCalendarInterval": {"Minute": 17},
            "RunAtLoad": True,
            "StandardOutPath": str(LOG_FILE),
            "StandardErrorPath": str(LOG_FILE),
            "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        }))
        domain = f"gui/{os.getuid()}"
        launchctl("bootout", f"{domain}/{LABEL}")
        r = launchctl("bootstrap", domain, str(PLIST))
        if r.returncode != 0:
            log(f"❌ 安装失败：{r.stderr.strip()}")
            return 1
    else:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
        line = f'17 * * * * "{sys.executable}" "{script}" >> "{LOG_FILE}" 2>&1 {CRON_MARKER}\n'
        subprocess.run(["crontab", "-"], input=cur + line, text=True, check=True)
    log(f"✅ 已装好，每小时 :17 跑一次，日志 {LOG_FILE}")

    y, m, _ = S.read_vb_state()
    _, evidence, strength = S.probe_published(y, m)
    if strength:
        log(f"✅ 这条网络能取到公告（{evidence}），新公告会自动录入上线")
    else:
        log(f"⚠️ 这条网络取不到已发布的 {y}-{m:02d} 期公告（{evidence}）："
            "只能自动更新递交用表，表A/表B 仍需人工录入")
    return 0


def remove():
    drop_cron()
    if platform.system() == "Darwin":
        launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        PLIST.unlink(missing_ok=True)
    log("已移除值守")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    actions = {"": run_once, "--install": install, "--remove": remove}
    if cmd not in actions:
        sys.exit(f"未知参数 {cmd}（可用：--install / --remove）")
    try:
        sys.exit(actions[cmd]())
    except RuntimeError as e:
        log(f"❌ {e}")
        sys.exit(1)
