#!/usr/bin/env python3
"""
英国研究型大学 Bioscience Teaching Fellow (Grade 6-8) 监控
来源：jobs.ac.uk 搜索页 / 大学官网 RSS / 大学官网招聘页 / LinkedIn 职位提醒邮件（IMAP）
用法:
    python monitor.py            正式运行
    python monitor.py --dry-run  只打印，不写文件、不发通知
"""
import datetime as dt
import email
import email.header
import html
import imaplib
import json
import os
import re
import smtplib
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
DATA, DOCS = ROOT / "data", ROOT / "docs"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal job-alert script; low frequency)",
           "Accept-Language": "en-GB,en;q=0.9"}
JOBSAC_RE = re.compile(r"https?://(?:www\.)?jobs\.ac\.uk/job/([A-Z]{3}\d{3})", re.I)
LINKEDIN_RE = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.I)
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date().isoformat()
STAMP = NOW.strftime("%Y-%m-%d %H:%M UTC")
DRY = "--dry-run" in sys.argv
_browser = None


# ================================================================ utils
def norm(s):
    s = (s or "").replace("\u2019", "'").replace("\u2018", "'").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def low(s):
    return norm(s).lower()


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def fetch(url, render=False):
    """render=True 时用无头浏览器（应对 JavaScript 渲染的招聘系统）"""
    if not render:
        r = requests.get(url, headers=HEADERS, timeout=40)
        r.raise_for_status()
        return r.text
    global _browser
    if _browser is None:
        from playwright.sync_api import sync_playwright
        _browser = sync_playwright().start().chromium.launch()
    page = _browser.new_page(user_agent=HEADERS["User-Agent"])
    try:
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2000)
        return page.content()
    finally:
        page.close()


def canonical(url):
    m = JOBSAC_RE.search(url or "")
    if m:
        return f"https://www.jobs.ac.uk/job/{m.group(1).upper()}"
    m = LINKEDIN_RE.search(url or "")
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    return (url or "").split("#")[0].strip()


def dedup_key(title, employer):
    t = re.sub(r"\(.*?\)|\[.*?\]|[^a-z0-9 ]", " ", low(title))
    t = re.sub(r"\b(fixed term|part time|full time|maternity cover|x ?\d)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip() + "|" + low(employer)


# ================================================================ filters
def classify_title(title):
    """返回 "teaching"（教学为主）/ "research"（教学+科研 Lecturer）/ None（不要）"""
    t = low(title)
    if not t or any(x in t for x in CFG["title_exclude"]):
        return None
    if "professor" in t and "assistant professor" not in t:      # 只要入门级 Assistant Professor
        return None
    if any(k in t for k in CFG["title_keywords"]):
        return "teaching"
    if CFG.get("include_lecturer_roles") and any(k in t for k in CFG["lecturer_title_keywords"]):
        P = CFG["profile"]
        has_subject = any(k in t for k in P["core_keywords"] + P["generic_keywords"])
        bare = not re.search(r"\b(in|of)\b", t)                  # 只写 "Lecturer"，没写学科
        if has_subject or bare:
            return "research"
    return None


def title_ok(title):
    return classify_title(title) is not None


def _hits(text, words):
    t = low(text)
    return [w for w in words if w in t]


def score_job(title, body, from_email=False, role="teaching"):
    """按你的背景给职位打分，返回 (分数, 匹配理由, 需注意事项)"""
    P = CFG["profile"]
    score, reasons, flags = 0, [], []
    core_t = _hits(title, P["core_keywords"])
    gen_t = _hits(title, P["generic_keywords"])
    off_t = _hits(title, P["off_field_title"])
    if core_t:
        score += 5
        reasons.append("标题对口：" + ", ".join(core_t[:3]))
    elif gen_t:
        score += 2
        reasons.append("标题为综合生命科学")
    elif not off_t:
        score += 2                                   # 标题只写 "Teaching Fellow"，看描述
    if off_t:
        score -= 4 * len(off_t)
        flags.append("标题偏其他方向：" + ", ".join(off_t))
    if not from_email:
        core_b = [w for w in _hits(body, P["core_keywords"]) if w not in core_t]
        if core_b:
            score += min(len(core_b) + 1, 5)
            reasons.append("职位描述涉及：" + ", ".join(core_b[:5]))
        elif not core_t and _hits(body, P["generic_keywords"]):
            score += 1
        if _hits(body, P["lab_keywords"]):
            score += 1
            reasons.append("含实验/实践教学")
        early = _hits(body, P["early_career_phrases"])
        if early:
            score += 2
            reasons.append("对应届博士友好：" + early[0])
        senior = _hits(body, P["senior_requirement_phrases"])
        if senior:
            score -= min(2 * len(senior), 6)
            flags.append("可能要求较资深经验：" + ", ".join(senior[:3]))
        if role == "teaching":
            score += 1
        if role == "research":
            heavy = _hits(body, P["research_heavy_phrases"])
            if heavy:
                score -= min(2 * len(heavy), 4)
                flags.append("科研要求较高：" + ", ".join(heavy[:3]))
            teach = _hits(body, P["teaching_emphasis_phrases"])
            if teach:
                score += 1
                reasons.append("侧重教学：" + teach[0])
    return score, reasons, flags


def find_employer(text, hint=""):
    if hint:
        return hint
    t = norm(text)[:1200]
    best = None
    for u in CFG["universities"]:
        m = re.search(r"\b" + re.escape(u) + r"\b", t, re.I)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), u)
    if not best:
        return ""
    return "University College London" if best[1] == "UCL" else best[1]


GRADE_RES = [
    re.compile(r"\bgrade\s*(\d{1,2})(?:\s*(?:-|–|to|/|&|and)\s*(\d{1,2}))?", re.I),
    re.compile(r"\bUE0?(\d)\b"),
]


def grades_in(text):
    found = set()
    for rx in GRADE_RES:
        for m in rx.finditer(text or ""):
            a = int(m.group(1))
            b = int(m.group(2)) if (m.lastindex or 0) >= 2 and m.group(2) else a
            if 1 <= a <= b <= 12:
                found.update(range(a, b + 1))
    return found


def first_salary(text):
    m = re.search(r"£\s?(\d{2,3}),?(\d{3})", text or "")
    return int(m.group(1) + m.group(2)) if m else None


def grade_check(salary_line, head, employer=""):
    g = grades_in(salary_line) or grades_in(head)
    lo, hi = CFG["grade_min"], CFG["grade_max"]
    hi = CFG.get("grade_max_by_employer", {}).get(employer, hi)   # 如 Cambridge 级别整体高一档
    if g:
        label = "Grade " + "/".join(map(str, sorted(g)))
        return any(lo <= x <= hi for x in g), label
    sal = first_salary(salary_line) or first_salary(head)
    if sal:
        ok = CFG["salary_fallback_min"] <= sal <= CFG["salary_fallback_max"]
        return ok, f"起薪 £{sal:,}" + ("（按薪资推断）" if ok else "")
    return True, "未注明级别/薪资，请人工核对"


# ================================================================ detail pages
def parse_detail(url, fallback_title, render=False):
    soup = BeautifulSoup(fetch(url, render), "html.parser")
    for s in soup(["script", "style", "noscript", "nav", "footer"]):
        s.decompose()
    h1 = soup.find("h1")
    title = norm(h1.get_text(" ")) if h1 else ""
    if not title_ok(title) and title_ok(fallback_title):
        title = fallback_title                       # 有些官网 h1 是"Vacancy details"之类
    text = norm(soup.get_text(" "))
    start = text.find(title) if title and title in text else 0
    text = text[start:]
    for marker in ("More jobs like this", "Similar jobs", "Targeted Jobs", "Browser Upgrade"):
        cut = text.find(marker)
        if cut > 0:
            text = text[:cut]
    head = text[:2500]

    def grab(label):
        m = re.search(label + r"\s*:?\s*(.{0,160}?)(?=\s(?:Hours|Contract Type|Placed On|Closes|Closing Date|Job Ref|Reference|Location|Salary|Grade|Date Placed)\b|$)",
                      head, re.I)
        return norm(m.group(1)) if m else ""

    salary = grab("Salary")
    if not salary:
        m = re.search(r"£\s?\d[\d,]{3,}[^.]{0,80}", head)
        salary = norm(m.group(0)) if m else ""
    closes = grab("Closes") or grab("Closing Date")
    m = re.search(r"\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?,?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}", closes)
    closes = m.group(0) if m else closes[:40]
    return {"title": title or fallback_title, "head": head, "body": text[:15000],
            "salary": salary, "closes": closes}


# ================================================================ sources
def src_jobsac_search(src):
    out = {}
    soup = BeautifulSoup(fetch(src["url"]), "html.parser")
    for a in soup.find_all("a", href=True):
        key = canonical(urljoin(src["url"], a["href"]))
        if JOBSAC_RE.match(key):
            t = norm(a.get_text(" "))
            if key not in out or len(t) > len(out[key]["title"]):
                out[key] = {"url": key, "title": t}
    return out


def src_rss(src):
    feed = feedparser.parse(fetch(src["url"]))
    return {canonical(e.get("link", "")): {"url": canonical(e.get("link", "")), "title": norm(e.get("title", ""))}
            for e in feed.entries if e.get("link")}


def src_page(src):
    """大学官网招聘列表页：收集所有链接，标题过滤放到后面统一做"""
    out = {}
    soup = BeautifulSoup(fetch(src["url"], src.get("render", False)), "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith(("mailto:", "javascript:", "#")):
            continue
        t = norm(a.get_text(" ")) or norm(a.get("title", "")) or norm(a.get("aria-label", ""))
        if len(t) < 8:
            continue
        key = canonical(urljoin(src["url"], href))
        if key not in out or len(t) > len(out[key]["title"]):
            out[key] = {"url": key, "title": t}
    return out


def _decode(s):
    parts = email.header.decode_header(s or "")
    return "".join(p.decode(c or "utf-8", "ignore") if isinstance(p, bytes) else p for p, c in parts)


def src_email_alerts(src):
    """读取你邮箱里的 LinkedIn（或其他网站）职位提醒邮件"""
    host = os.getenv("IMAP_HOST") or "imap.gmail.com"
    user = os.getenv("IMAP_USER") or os.getenv("SMTP_USER")
    pw = os.getenv("IMAP_PASS") or os.getenv("SMTP_PASS")
    if not (user and pw):
        raise RuntimeError("未配置 IMAP_USER/IMAP_PASS（或 SMTP_USER/SMTP_PASS）")
    since = (NOW - dt.timedelta(days=src.get("days_back", 3))).strftime("%d-%b-%Y")
    out = {}
    with imaplib.IMAP4_SSL(host) as M:
        M.login(user, pw)
        M.select(src.get("folder", "INBOX"), readonly=True)
        ids = set()
        for sender in src.get("senders", ["linkedin.com"]):
            _, data = M.search(None, f'(FROM "{sender}" SINCE {since})')
            ids.update(data[0].split())
        for i in ids:
            _, msg_data = M.fetch(i, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode(msg.get("Subject"))
            for part in msg.walk():
                if part.get_content_type() != "text/html":
                    continue
                soup = BeautifulSoup(part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "ignore"),
                                     "html.parser")
                for a in soup.find_all("a", href=True):
                    key = canonical(a["href"])
                    if not LINKEDIN_RE.search(key) and not JOBSAC_RE.match(key):
                        continue
                    # 往上找一层包含整张职位卡片的容器，拿公司名/地点
                    box = a
                    for _ in range(4):
                        if box.parent and len(norm(box.parent.get_text(" "))) < 400:
                            box = box.parent
                    t = norm(a.get_text(" "))
                    rec = out.setdefault(key, {"url": key, "title": "", "context": "", "email_subject": subject})
                    if len(t) > len(rec["title"]) and len(t) < 200:
                        rec["title"] = t
                    ctx = norm(box.get_text(" "))
                    if len(ctx) > len(rec["context"]):
                        rec["context"] = ctx
    return out


SOURCE_FUNCS = {"jobsac_search": src_jobsac_search, "rss": src_rss,
                "page": src_page, "email_alerts": src_email_alerts}


# ================================================================ notify
def render_md(new, warnings):
    lines = []
    if new:
        lines += [f"**{STAMP}** 发现 **{len(new)}** 个新职位：", ""]
        for j in new:
            tag = "✅ 高度匹配" if j["match"] == "strong" else "🔍 可以考虑"
            lines += [f"### {tag}（{j.get('score', '')} 分）[{j['title']}]({j['url']})",
                      f"- 类型：{'教学岗' if j.get('role') != 'research' else '教学+科研 Lecturer 岗'}",
                      f"- 大学：{j['employer'] or '（未识别）'}",
                      f"- 级别/薪资：{j['grade']}；{j['salary']}",
                      f"- 截止：{j['closes'] or '见原文'}",
                      f"- 来源：{j['source']}"]
            if j.get("reasons"):
                lines.append("- 匹配理由：" + "；".join(j["reasons"]))
            if j.get("flags"):
                lines.append("- ⚠️ 注意：" + "；".join(j["flags"]))
            lines.append("")
    else:
        lines.append(f"{STAMP}：没有新的符合条件的职位。")
    if warnings:
        lines += ["", "#### ⚠️ 以下来源连续抓取失败或返回为空，可能漏报，请检查：", *[f"- {w}" for w in warnings]]
    who = CFG["notify"].get("github_mention")
    if who:
        lines += ["", f"cc @{who}"]
    return "\n".join(lines)


def notify_github(title, body):
    token, repo = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY")
    if not (token and repo):
        print("[info] 非 GitHub Actions 环境，跳过 Issue")
        return
    r = requests.post(f"https://api.github.com/repos/{repo}/issues",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"title": title, "body": body, "labels": ["job-alert"]}, timeout=30)
    print(f"[info] GitHub issue -> {r.status_code}")


def notify_email(subject, body):
    host, user, pw, to = (os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "ALERT_TO"))
    if not all([host, user, pw, to]):
        print("[info] 未配置 SMTP，跳过邮件")
        return
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT") or "465"), timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [x.strip() for x in to.split(",")], msg.as_string())
    print("[info] 邮件已发送")


def render_dashboard(matches, health):
    e = html.escape
    rows = []
    for j in sorted(matches, key=lambda x: x.get("first_seen_at", x["first_seen"]), reverse=True):
        srcs = "、".join(j.get("sources", [j.get("source", "")]))
        rows.append(
            f"<tr data-new=\"{'1' if j['first_seen'] == TODAY else '0'}\">"
            f"<td>{e(j['first_seen'])}</td>"
            f"<td><a href=\"{e(j['url'])}\" target=\"_blank\" rel=\"noopener\">{e(j['title'])}</a>"
            f"<span class=\"m {e(j['match'])}\">{'高度匹配' if j['match'] == 'strong' else '可以考虑'}</span>"
            f"<br><small>{'教学+科研 Lecturer 岗' if j.get('role') == 'research' else '教学岗'}；{e('；'.join(j.get('reasons', [])))}</small>"
            + (f"<br><small class=\"bad\">⚠ {e('；'.join(j['flags']))}</small>" if j.get('flags') else "")
            + f"<br><small>来源：{e(srcs)}</small></td>"
            f"<td>{e(j['employer'])}</td><td>{e(j['grade'])}<br><small>{e(j['salary'])}</small></td>"
            f"<td>{e(j['closes'])}</td></tr>")
    hrows = "".join(
        f"<tr><td>{e(n)}</td><td class=\"{'bad' if h['fails'] else 'ok'}\">{'正常' if not h['fails'] else '连续 %d 次异常' % h['fails']}</td>"
        f"<td>{h['last_count']}</td><td>{e(h.get('last_error', ''))}</td></tr>"
        for n, h in sorted(health.items()))
    tpl = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")
    out = (tpl.replace("{{ROWS}}", "\n".join(rows) or '<tr><td colspan="5">还没有记录，等第一次运行完成。</td></tr>')
              .replace("{{HEALTH}}", hrows).replace("{{UPDATED}}", STAMP).replace("{{COUNT}}", str(len(matches))))
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(out, encoding="utf-8")


# ================================================================ main
def main():
    seen = load_json(DATA / "seen.json", {})
    matches = load_json(DATA / "matches.json", [])
    health = load_json(DATA / "health.json", {})
    state = load_json(DATA / "state.json", {})
    rescreen = state.get("filter_version") != CFG.get("filter_version")
    if rescreen and seen:
        print("[info] 筛选规则已更新：清空旧记录，按新规则重新筛选所有在招职位")
        seen, matches = {}, []
    first_run = not seen
    by_dedup = {dedup_key(m["title"], m["employer"]): m for m in matches}
    new, fetched = [], 0

    for src in CFG["sources"]:
        if not src.get("enabled", True):
            continue
        name, kind = src["name"], src["type"]
        h = health.setdefault(name, {"fails": 0, "last_count": 0})
        try:
            cands = SOURCE_FUNCS[kind](src)
            h["last_count"] = len(cands)
            h["fails"] = h["fails"] + 1 if (not cands and kind != "email_alerts") else 0
            h["last_error"] = "返回 0 条" if (not cands and kind != "email_alerts") else ""
            print(f"[ok] {name}: {len(cands)} 条")
        except Exception as ex:
            h["fails"] += 1
            h["last_error"] = str(ex)[:200]
            print(f"[warn] {name} 失败: {ex}")
            continue
        time.sleep(1)

        for key, c in cands.items():
            if key in seen:
                continue
            if not title_ok(c["title"]):
                seen[key] = {"first_seen": TODAY, "kept": False, "why": "title"}
                continue

            if kind == "email_alerts":
                ctx = c.get("context", "")
                d = {"title": c["title"], "head": ctx, "body": ctx, "salary": "",
                     "closes": "", }
                d["salary_src"] = ctx
            else:
                if fetched >= CFG["max_detail_fetches"]:
                    continue
                fetched += 1
                try:
                    d = parse_detail(key, c["title"], src.get("render", False))
                except Exception as ex:
                    print(f"  [warn] 详情页失败 {key}: {ex}")
                    continue
                time.sleep(1)

            from_email = kind == "email_alerts"
            role = classify_title(d["title"]) or classify_title(c["title"])
            score, reasons, flags = score_job(d["title"], d["body"], from_email, role)
            P = CFG["profile"]
            keep_line = P["threshold_keep_email"] if from_email else P["threshold_keep"]
            employer = find_employer(d["head"], src.get("employer", ""))
            if from_email:
                grade_ok, grade_label = True, "LinkedIn 未显示级别，请点开核对"
                if grades_in(d["salary_src"]):
                    grade_ok, grade_label = grade_check(d["salary_src"], d["salary_src"], employer)
            else:
                grade_ok, grade_label = grade_check(d["salary"], d["head"], employer)
            why = ""
            if not role:
                why = "title"
            elif score < keep_line:
                why = f"score={score}"
            elif CFG["employer_filter"] and not employer:
                why = "employer"
            elif not grade_ok:
                why = "grade"
            seen[key] = {"first_seen": TODAY, "kept": not why, "why": why, "title": d["title"]}
            if why:
                print(f"  - skip({why}): {d['title']}")
                continue
            level = "strong" if (score >= P["threshold_strong"] and not from_email) else "possible"

            dk = dedup_key(d["title"], employer)
            if dk in by_dedup:                       # 同一职位已从别的来源报过
                m = by_dedup[dk]
                m.setdefault("sources", [m.get("source", "")])
                if name not in m["sources"]:
                    m["sources"].append(name)
                print(f"  = 重复（已由 {m['sources'][0]} 报告）: {d['title']}")
                continue
            job = {"url": key, "title": d["title"], "employer": employer, "salary": d["salary"],
                   "grade": grade_label, "closes": d["closes"], "match": level,
                   "score": score, "reasons": reasons, "flags": flags, "role": role,
                   "source": name, "sources": [name], "first_seen": TODAY, "first_seen_at": STAMP}
            by_dedup[dk] = job
            new.append(job)
            print(f"  + KEEP[{score}]: {job['title']} | {employer} | {grade_label} | {name}")

    # 来源健康检查：连续失败 N 次就提醒（每个来源每天最多提醒一次）
    warnings = []
    for n, h in health.items():
        if h["fails"] >= CFG["notify"].get("warn_after_failures", 2) and h.get("warned_on") != TODAY:
            warnings.append(f"{n}：{h.get('last_error', '')}")
            h["warned_on"] = TODAY

    new.sort(key=lambda j: -j.get("score", 0))
    body = render_md(new, warnings)
    print("\n" + body)
    if DRY:
        return

    matches.extend(new)
    DATA.mkdir(exist_ok=True)
    state["filter_version"] = CFG.get("filter_version")
    for fn, obj in (("seen.json", seen), ("matches.json", matches), ("health.json", health), ("state.json", state)):
        (DATA / fn).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    (DATA / "latest.md").write_text(body, encoding="utf-8")
    render_dashboard(matches, health)

    if new or warnings or CFG["notify"].get("notify_when_empty"):
        prefix = ("【新规则重新筛选·当前在招】" if rescreen else "【首次运行·当前在招】") if first_run else ""
        subject = (f"{prefix}Bioscience Teaching Fellow 新职位 {len(new)} 个（{STAMP}）" if new
                   else f"⚠️ 职位监控来源异常（{STAMP}）")
        if CFG["notify"].get("github_issue"):
            notify_github(subject, body)
        if CFG["notify"].get("email"):
            notify_email(subject, body)


if __name__ == "__main__":
    try:
        main()
    finally:
        if _browser:
            _browser.close()
