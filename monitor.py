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
from urllib.parse import unquote, urljoin

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CFG_TEXT = (ROOT / "config.yaml").read_text(encoding="utf-8")
CFG = yaml.safe_load(CFG_TEXT)
CONFIG_WARNINGS = []
if "config_end" not in CFG:
    CONFIG_WARNINGS.append("config.yaml 末尾缺少 config_end 标记，文件可能没有上传完整，已对缺失的设置使用默认值")
_DEFAULTS = {"max_detail_fetches": 150, "grade_min": 6, "grade_max": 8, "salary_fallback_min": 31000,
             "salary_fallback_max": 62000, "employer_filter": True, "title_exclude": [], "title_keywords": [],
             "lecturer_title_keywords": ["lecturer", "lectureship", "assistant professor"]}
for _k, _v in _DEFAULTS.items():
    if _k not in CFG:
        CFG[_k] = _v
        CONFIG_WARNINGS.append(f"config.yaml 缺少设置 {_k}，已使用默认值")
CFG.setdefault("notify", {})
for _k, _v in {"github_issue": True, "email": True, "every_run": True, "channel": "auto", "warn_after_failures": 2,
               "deadline_urgent_days": 3, "deadline_warn_days": 10, "skip_expired": True}.items():
    CFG["notify"].setdefault(_k, _v)
DATA, DOCS = ROOT / "data", ROOT / "docs"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal job-alert script; low frequency)",
           "Accept-Language": "en-GB,en;q=0.9"}
JOBSAC_RE = re.compile(r"https?://(?:www\.)?jobs\.ac\.uk/job/([A-Z]{3}\d{3})", re.I)
LINKEDIN_RE = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*?-)?(\d{6,})", re.I)
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date().isoformat()
STAMP = NOW.strftime("%Y-%m-%d %H:%M UTC")
DRY = "--dry-run" in sys.argv
_browser = None


# ================================================================ utils
INVISIBLE = re.compile("[\u034f\u200b\u200c\u200d\u2060\ufeff\u00ad]")


def norm(s):
    s = INVISIBLE.sub("", (s or "")).replace("\u2019", "'").replace("\u2018", "'").replace("\xa0", " ")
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
        pw = sync_playwright().start()
        try:
            _browser = pw.chromium.launch(channel="chrome")      # GitHub 服务器自带 Chrome，省去下载浏览器的 1–2 分钟
        except Exception:
            import subprocess
            subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"], check=False)
            _browser = pw.chromium.launch()
    page = _browser.new_page(user_agent=HEADERS["User-Agent"])
    page.route("**/*", lambda route: route.abort()
               if route.request.resource_type in ("image", "media", "font", "stylesheet") else route.continue_())
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass                                    # 有些网站一直有后台请求，等不到 networkidle 也继续
        page.wait_for_timeout(1500)
        return page.content()
    finally:
        page.close()


def fetch_click(url, text):
    """打开网页并点击某个按钮/链接（如 CoreHR 系统的 "Search"），返回点击后的页面"""
    fetch("about:blank", True) if _browser is None else None
    page = _browser.new_page(user_agent=HEADERS["User-Agent"])
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        texts = text if isinstance(text, list) else [text]
        page.wait_for_timeout(1500)
        for t in texts:                                   # 先看按钮在不在（立即返回），在才点，避免每个按钮空等 8 秒
            loc = page.get_by_text(t, exact=True)
            if loc.count() == 0:
                loc = page.get_by_role("button", name=t, exact=True)
            if loc.count() == 0:
                continue
            try:
                loc.first.click(timeout=5000, force=True)
                break
            except Exception:
                continue
        page.wait_for_load_state("domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)
        return page.content()
    finally:
        page.close()


def _click_next(page, n, next_text):
    """翻到第 n 页：先找页码 "n"，再找 "Next"/箭头按钮（箭头通常只有图标，文字是隐藏的）"""
    cands = [
        page.get_by_role("link", name=str(n), exact=True),
        page.get_by_role("button", name=str(n), exact=True),
        page.locator(f"a:text-is('{n}'), button:text-is('{n}')"),
        page.locator(f"a:has-text('{next_text}'), button:has-text('{next_text}')"),
        page.get_by_role("link", name=re.compile(r"next|›|»|→", re.I)),
        page.get_by_role("button", name=re.compile(r"next|›|»|→", re.I)),
        page.locator("a[rel=next], a[aria-label*='ext' i], button[aria-label*='ext' i], li.next a, "
                     "[class*='next' i] a, a[class*='next' i], button[class*='next' i], "
                     "a:has(svg[class*='right' i]), button:has(svg[class*='right' i]), "
                     "a:has([class*='arrow-right' i]), button:has([class*='arrow-right' i])"),
    ]
    for loc in cands:
        try:
            if loc.count():
                loc.first.scroll_into_view_if_needed(timeout=3000)
                loc.first.click(timeout=5000, force=True)
                return True
        except Exception:
            continue
    return False


def browse_pages(url, next_text="Next", max_pages=10):
    """用浏览器打开列表页，逐页点击页码或"下一页"箭头，返回每一页的 HTML"""
    fetch("about:blank", True) if _browser is None else None
    page = _browser.new_page(user_agent=HEADERS["User-Agent"])
    pages = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        for n in range(2, max_pages + 2):
            pages.append(page.content())
            if not _click_next(page, n, next_text):
                break
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(1500)
            if page.content() == pages[-1]:
                break
    finally:
        page.close()
    print(f"  [info] {url} 翻了 {len(pages)} 页")
    return pages


def canonical(url):
    m = JOBSAC_RE.search(url or "")
    if m:
        return f"https://www.jobs.ac.uk/job/{m.group(1).upper()}"
    m = LINKEDIN_RE.search(url or "")
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    return unquote((url or "").split("#")[0].strip())


def dedup_key(title, employer):
    t = re.sub(r"\(.*?\)|\[.*?\]|[^a-z0-9 ]", " ", low(title))
    t = re.sub(r"\b(fixed term|part time|full time|maternity cover|x ?\d)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip() + "|" + low(employer.split("（")[0])


# ================================================================ filters
STOP = set("""in of the and for with to a an at on by post posts role roles position positions vacancy vacancies
fixed term part time full month months year years maternity paternity parental cover grade level temporary permanent
fte hours hourly sessional paid two three multiple various x ref job jobs new uk based""".split())


def title_subject(title):
    """判断标题里的学科：A=核心对口 B=综合生命科学 C=边缘 bare=没写学科 other=其他学科"""
    P = CFG["profile"]
    t = low(title)
    off = _hits(t, P["off_field_title"])
    if off:
        return "other", off
    for tier, key in (("A", "subject_tier_a"), ("B", "subject_tier_b"), ("C", "subject_tier_c")):
        hits = _hits(t, P[key])
        if hits:
            return tier, hits
    rest = t
    for w in sorted(P["role_words"], key=len, reverse=True):
        rest = rest.replace(w, " ")
    words = [w for w in re.sub(r"[^a-z ]", " ", rest).split() if w not in STOP and len(w) > 2]
    return ("bare", []) if not words else ("other", words)


def classify_title(title):
    """返回 "teaching"（教学为主）/ "research"（教学+科研 Lecturer）/ None（不要）"""
    t = low(title)
    if not t or any(x in t for x in CFG["title_exclude"]):
        return None
    if "professor" in t and not any(x in t for x in ("assistant professor", "assistant teaching professor")):
        return None
    if title_subject(title)[0] == "other":             # 标题写了别的学科：直接不要
        return None
    if any(k in t for k in CFG["title_keywords"]):
        return "teaching"
    if CFG.get("include_lecturer_roles") and any(k in t for k in CFG["lecturer_title_keywords"]):
        return "research"
    return None


def title_ok(title):
    return classify_title(title) is not None


_RX = {}


def _has(t, w):
    """词首边界匹配：biochem 能匹配 biochemistry，但 rna 不会匹配 internal、sport 不会匹配 transport"""
    if w not in _RX:
        _RX[w] = re.compile(r"(?<![a-z])" + re.escape(w))
    return bool(_RX[w].search(t))


def _hits(text, words):
    t = low(text)
    return [w for w in words if _has(t, w)]


DEPT_RE = re.compile(r"\b(?:school|department|faculty|division|institute|centre|center|college)\s+(?:of|for)\s+([A-Za-z][A-Za-z&,' -]{2,60})", re.I)
PHD_RE = re.compile(r"\bph\.?\s?d\.?\b[^.;:]{0,60}?\bin\s+([a-z][a-z ,&/()-]{2,90})", re.I)


def departments(head):
    out = []
    for m in DEPT_RE.finditer(head[:1500]):
        d = re.split(r"\s(?:Location|Salary|Hours|Contract|Closes|Placed|Job|Ref|Reference|Grade|Based|Campus|We|The|This|Are|Is)\b", m.group(1))[0]
        keep = []
        for w in d.split():
            if w[:1].isupper() or w.lower() in ("and", "&", "of", "for"):
                keep.append(w)
            else:
                break
        while keep and keep[-1].lower() in ("and", "&", "of", "for"):
            keep.pop()
        if keep:
            out.append(" ".join(keep))
    return out


def explain(phrases):
    ex = CFG.get("phrase_explanations", {})
    return [f"{p}：{ex[p]}" if p in ex else p for p in phrases]


def score_job(title, head, body, from_email=False, role="teaching"):
    """按你的背景打分。返回 (分数, 理由, 注意事项, 否决原因)"""
    P = CFG["profile"]
    score, reasons, flags = 0, [], []
    tier, hits = title_subject(title)
    if tier == "other":
        return 0, [], [], "标题学科不对口：" + " ".join(hits[:4])
    score += {"A": 6, "B": 3, "C": 1, "bare": 0}[tier]
    if hits:
        reasons.append(f"标题学科：{', '.join(hits[:3])}")

    if from_email:                                     # LinkedIn 邮件只有标题，没写学科的不报
        if tier in ("bare", "C"):
            return score, reasons, flags, "LinkedIn 标题未写对口学科"
        return score + (1 if role == "teaching" else 0), reasons, flags, ""

    # 院系
    depts = departments(head)
    bio_dept = [d for d in depts if _hits(d, P["bio_department_words"])]
    if bio_dept:
        score += 2
        reasons.append("院系：" + bio_dept[0][:50])
    elif depts and tier in ("bare", "C"):
        return score, reasons, flags, "院系不对口：" + depts[0][:50]

    # 博士学位要求的学科
    for m in PHD_RE.finditer(body[:8000]):
        field = low(m.group(1))
        if _hits(field, P["bio_department_words"]) or _hits(field, P["phd_flexible_words"]):
            break
        return score, reasons, flags, "要求非生物方向博士：" + field[:50]

    # 职位描述中的对口内容
    core_terms = _hits(body, P["subject_tier_a"])
    mentions = sum(len(re.findall(r"(?<![a-z])" + re.escape(w), low(body))) for w in core_terms)
    if tier == "bare" and not bio_dept and not (len(core_terms) >= 2 and mentions >= 3):
        return score, reasons, flags, "描述中对口内容太少"
    if core_terms:
        score += min(len(core_terms), 3)
        reasons.append("描述涉及：" + ", ".join(core_terms[:4]))
    skills = _hits(body, P["skill_keywords"])
    if skills:
        score += min(len(skills), 3)
        reasons.append("与你技能相关：" + ", ".join(skills[:4]))
    if _hits(body, P["lab_keywords"]):
        score += 1
        reasons.append("含实验教学")
    early = _hits(body, P["early_career_phrases"])
    if early:
        score += 2
        reasons.append("对应届博士友好：" + early[0])
    if role == "teaching":
        score += 1

    # 减分项
    if tier != "A":
        offb = _hits(body, P["off_profile_body"])
        if offb:
            score -= min(2 * len(offb), 4)
            flags.append("偏医学/整体动物/野外方向（与你的分子/生化背景距离较远）：" + ", ".join(offb[:3]))
    senior = _hits(body, P["senior_requirement_phrases"])
    if senior:
        score -= min(2 * len(senior), 6)
        flags.append("要求较资深的教学经历（你目前是 2 年 TA）")
        flags += ["　· " + x for x in explain(senior[:4])]
    if role == "research":
        heavy = _hits(body, P["research_heavy_phrases"])
        if heavy:
            score -= min(2 * len(heavy), 4)
            if len(heavy) >= 2:
                flags.append("这是标准的科研型讲师岗：通常默认你已有博士后经历、独立课题和经费来源，"
                             "应届博士竞争力很低；除非广告明确写欢迎应届博士，否则投入产出比不高")
            else:
                flags.append("有科研方面的要求：")
            flags += ["　· " + x for x in explain(heavy[:4])]
        teach = _hits(body, P["teaching_emphasis_phrases"])
        if teach:
            score += 1
            reasons.append("侧重教学：" + teach[0])
    return score, reasons, flags, ""


def _employer_patterns():
    """由 target_universities 生成：(匹配用的名字, 规范名称)，只含 include: true 的学校"""
    pats = []
    for name, info in CFG.get("target_universities", {}).items():
        if not info.get("include", True):
            continue
        for alias in [name] + list(info.get("aliases", [])):
            pats.append((alias, name))
            short = alias.split(",")[0]                      # "Royal Holloway, University of London" -> "Royal Holloway"
            if short != alias:
                pats.append((short, name))
    return pats


EMPLOYER_PATS = None


def find_employer(text, hint=""):
    global EMPLOYER_PATS
    if hint:
        return hint
    if EMPLOYER_PATS is None:
        EMPLOYER_PATS = _employer_patterns()
    t = norm(text)[:1200]
    best = None
    for alias, name in EMPLOYER_PATS:
        m = re.search(r"\b" + re.escape(alias) + r"\b", t, re.I)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), name)
    return best[1] if best else ""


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


DEFAULT_JOB_LINK = r"(?i)(job|vacanc|requisition|/opp/|posting|position|detail).*\d{3,}|/\d{3,}/"


SHARE_RE = re.compile(r"(?i)linkedin\.com/(sharing|shareArticle)|facebook\.com/sharer|twitter\.com/(intent|share)|x\.com/intent|whatsapp:|mailto:|/apply-app/|application-form")
GENERIC_LINK_TEXT = re.compile(r"(?i)^(view( job| details| vacancy)?|more( details| info)?|read more|details|apply( now)?|find out more|see more|job details)$")


def link_title(a, url):
    """职位名：优先用链接文字；如果是 "View Job" 这类通用字样或为空，就从附近标题或网址里找"""
    t = norm(a.get_text(" ")) or norm(a.get("title", "")) or norm(a.get("aria-label", ""))
    if len(t) >= 8 and not GENERIC_LINK_TEXT.match(t):
        return t
    m = re.search(r"/job/([^/]*[A-Za-z][^/]*-[^/]+)/\d", url) or re.search(r"/vacancy/([^/]+?)-\d+\.html", url)
    if m:                                                # 例如 /job/Teaching-Associate-in-Biochemistry/3416-en_GB
        return unquote(m.group(1)).replace("-", " ").strip()
    box = a
    for _ in range(4):                                   # 往上找同一张卡片里的标题（不跨到别的职位卡片）
        box = box.parent
        if box is None or len(box.find_all("a", href=True)) > 3:
            break
        h = box.find(["h1", "h2", "h3", "h4", "strong"])
        if h and len(norm(h.get_text(" "))) >= 8 and not GENERIC_LINK_TEXT.match(norm(h.get_text(" "))):
            return norm(h.get_text(" "))
    return t


def _collect_links(url, html_text, pat, out):
    soup = BeautifulSoup(html_text, "html.parser")
    follow = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith(("mailto:", "javascript:", "#", "tel:")):
            continue
        key = canonical(urljoin(url, href))
        if not key.startswith("http") or SHARE_RE.search(key):
            continue
        follow.append(key)
        if not pat.search(key):
            continue
        t = link_title(a, key)
        if len(t) < 8:
            continue
        if key not in out or len(t) > len(out[key]["title"]):
            out[key] = {"url": key, "title": t}
    return follow


def save_debug(src, html_text):
    """抓不到职位时，把页面概况存到 data/debug/，方便排查（只含公开网页内容）"""
    if DRY:
        return
    try:
        soup = BeautifulSoup(html_text or "", "html.parser")
        title = norm(soup.title.get_text(" ")) if soup.title else ""
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        links = [(norm(a.get_text(" "))[:60], canonical(urljoin(src["url"], a["href"]))[:160])
                 for a in soup.find_all("a", href=True)][:80]
        iframes = [f.get("src", "") for f in soup.find_all("iframe")]
        info = {"source": src["name"], "url": src["url"], "checked": STAMP, "html_length": len(html_text or ""),
                "page_title": title, "iframes": iframes, "text_start": norm(soup.get_text(" "))[:1500], "links": links}
        d = DATA / "debug"
        d.mkdir(parents=True, exist_ok=True)
        fname = (re.sub(r"[^A-Za-z0-9]+", "_", src["name"]).strip("_") or "src") + ".json"
        (d / fname).write_text(
            json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as ex:
        print(f"  [warn] 保存调试信息失败: {ex}")


def src_page(src):
    """大学官网招聘列表页：只收"像职位详情页"的链接（导航、社交媒体链接不算）。
    follow_pattern：列表分在多个分类页时，先打开这些分类页再收集职位链接"""
    out = {}
    pat = re.compile(src.get("link_pattern") or DEFAULT_JOB_LINK)
    render = src.get("render", False)
    if render and src.get("next_text"):                       # 翻页按钮是 JavaScript：用浏览器一页页点 "Next"
        for html_text in browse_pages(src["url"], src["next_text"], src.get("max_pages", 10)):
            _collect_links(src["url"], html_text, pat, out)
        return out
    first = fetch_click(src["url"], src["click"]) if (render and src.get("click")) else fetch(src["url"], render)
    follow = _collect_links(src["url"], first, pat, out)
    last_html = first
    if render and not out and not src.get("click"):            # 什么都没抓到：可能要先点"搜索"
        try:
            last_html = fetch_click(src["url"], SEARCH_BUTTONS)
            _collect_links(src["url"], last_html, pat, out)
        except Exception:
            pass
    if not out:
        save_debug(src, last_html)
    for param in src.get("paginate", []):                      # 翻页：?page=2、?page=3 ……直到没有新职位
        for n in range(2, src.get("max_pages", 10) + 1):
            before = len(out)
            sep = "&" if "?" in src["url"] else "?"
            try:
                _collect_links(src["url"], fetch(f"{src['url']}{sep}{param}={n}", render), pat, out)
            except Exception:
                break
            if len(out) == before:
                break
            time.sleep(0.3)
    if src.get("follow_pattern"):
        fpat = re.compile(src["follow_pattern"])
        for u in list(dict.fromkeys(x for x in follow if fpat.search(x) and x != src["url"]))[:src.get("follow_limit", 20)]:
            try:
                _collect_links(u, fetch(u, render), pat, out)
            except Exception as ex:
                print(f"  [warn] 分类页失败 {u}: {ex}")
            time.sleep(0.3)
    return out


def src_cards(src):
    """标题卡片式列表（如 Oxford 各学院联合招聘页）：每个职位是一个小标题 + 链接 + 截止日期/薪资"""
    out = {}
    soup = BeautifulSoup(fetch(src["url"], src.get("render", False)), "html.parser")
    for h in soup.select(src.get("heading", "h3")):
        full = norm(h.get_text(" "))
        if len(full) < 8:
            continue
        box = h.parent
        a = box.find("a", href=True) if box else None
        if not a or not a.get("href", "").startswith(("http", "/")):
            a = h.find_previous("a", href=True)
        if not a:
            continue
        url = canonical(urljoin(src["url"], a["href"]))
        college, title = (full.split(": ", 1) + [""])[:2] if ": " in full else ("", full)
        ctx = norm(box.get_text(" ")) if box else full
        m = re.search(r"Closing Date:\s*([^|]+)", ctx)
        sal = re.search(r"Salary:\s*(.+)$", ctx)
        key = url + "#" + re.sub(r"[^a-z0-9]+", "-", title.lower())[:60]   # 同一学院页面可能挂多个职位
        out[key] = {"url": url, "title": title, "card_text": ctx, "college": college,
                    "card_closes": norm(m.group(1)) if m else "", "card_salary": norm(sal.group(1))[:120] if sal else ""}
    return out


def src_table(src):
    """表格式列表（如剑桥各学院联合招聘页）：每行 = 职位链接 + 学院名 | 薪资 | 截止日期"""
    out = {}
    soup = BeautifulSoup(fetch(src["url"], src.get("render", False)), "html.parser")
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        a = tr.find("a", href=True)
        if len(tds) < 2 or not a:
            continue
        title = norm(a.get_text(" "))
        first = norm(tds[0].get_text(" "))
        college = norm(first.replace(title, "", 1))
        cells = [norm(td.get_text(" ")) for td in tds]
        url = canonical(urljoin(src["url"], a["href"]))
        key = url + "#" + re.sub(r"[^a-z0-9]+", "-", title.lower())[:60]
        out[key] = {"url": url, "title": title, "college": college, "card_text": " | ".join(cells),
                    "card_salary": cells[1] if len(cells) > 1 else "",
                    "card_closes": cells[-1] if len(cells) > 2 else ""}
    return out


def src_corehr(src):
    """CoreHR 招聘系统（Oxford、Liverpool 等）：结果页每个职位是一个小表格，含 Vacancy ID / 截止时间 / 薪资"""
    html_text, used = None, None
    for u in [src["url"]] + src.get("alt_urls", []):
        try:
            t = fetch(u, False)
            if "Vacancy ID" in t or "jobspec" in t:
                html_text, used = t, u
                break
        except Exception:
            pass
    if html_text is None and src.get("render") and src.get("click"):
        html_text, used = fetch_click(src.get("form_url", src["url"]), src["click"]), src.get("form_url", src["url"])
    if html_text is None:
        return {}
    base = re.match(r"(https?://[^/]+/pls/[^/]+/)", used).group(1)
    soup = BeautifulSoup(html_text, "html.parser")
    out = {}
    for tb in soup.find_all("table"):
        txt = norm(tb.get_text(" "))
        if "Vacancy ID" not in txt or any("Vacancy ID" in norm(x.get_text(" ")) for x in tb.find_all("table")):
            continue                                       # 只要最里层、含 Vacancy ID 的那张表
        m = re.search(r"Vacancy ID\s*:?\s*(\d{4,})", txt)
        if not m:
            continue
        vid = m.group(1)
        rows = tb.find_all("tr")
        title = norm(rows[0].get_text(" ")) if rows else ""
        a = tb.find("a", href=re.compile(r"jobspec", re.I))
        if a and not a["href"].lower().startswith("javascript"):
            url = urljoin(used, a["href"])
        else:                                              # 链接是 javascript:viewTheJobSpec('190193')，自己拼详情页地址
            url = src.get("detail_url", base + "erq_jobspec_version_4.jobspec?p_id={id}").format(id=vid)
        closes = re.search(r"Closing Date[^:]*:\s*(\d{1,2}-[A-Za-z]{3}-\d{4})", txt)
        sal = re.search(r"Salary[^:]*:\s*(.+?)(?=$)", txt)
        grade = re.search(r"Pay Scale\s*:\s*([A-Z0-9 ()/&-]+?)(?=\s+(?:Closing|Salary|$))", txt)
        out[url] = {"url": url, "title": title, "card_text": txt,
                    "card_closes": closes.group(1).replace("-", " ") if closes else "",
                    "card_salary": ((grade.group(1) + "；") if grade else "") + (norm(sal.group(1))[:150] if sal else "")}
    if not out:                                            # 页面格式不同：直接收集所有职位详情链接
        for a in soup.find_all("a", href=re.compile(r"(?i)jobspec|recruitment_id|p_id=")):
            jm = re.search(r"\('?(\d{4,})'?\)", a["href"])
            url = (src.get("detail_url", base + "erq_jobspec_version_4.jobspec?p_id={id}").format(id=jm.group(1))
                   if a["href"].lower().startswith("javascript") and jm else canonical(urljoin(used, a["href"])))
            t = link_title(a, url)
            row = a.find_parent("tr")
            ctx = norm(row.get_text(" ")) if row else t
            if len(t) >= 8:
                out[url] = {"url": url, "title": t, "card_text": ctx, "card_closes": "", "card_salary": ""}
    return out


def src_workday(src):
    """Workday 招聘系统（如 Hull）：调用其公开的职位接口"""
    m = re.match(r"https://([^/]+)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", src["url"])
    host, site = m.group(1), m.group(2)
    tenant = host.split(".")[0]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    out, offset = {}, 0
    while offset < 600:
        for wait in (0, 8):                                   # 被限流（429）时等一会儿再试一次
            time.sleep(wait)
            r = requests.post(api, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": src.get("search", "")},
                              headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json",
                                       "Origin": f"https://{host}", "Referer": src["url"]}, timeout=40)
            if r.status_code != 429:
                break
        r.raise_for_status()
        posts = r.json().get("jobPostings", []) or []
        for p in posts:
            path = p.get("externalPath", "")
            url = f"https://{host}/en-US/{site}{path}"
            out[url] = {"url": url, "title": norm(p.get("title", "")),
                        "workday": {"host": host, "tenant": tenant, "site": site, "path": path}}
        offset += 20
        if len(posts) < 20:
            break
    return out


def workday_detail(w, fallback_title):
    r = requests.get(f"https://{w['host']}/wday/cxs/{w['tenant']}/{w['site']}{w['path']}",
                     headers={**HEADERS, "Accept": "application/json"}, timeout=40)
    r.raise_for_status()
    info = r.json().get("jobPostingInfo", {}) or {}
    text = norm(BeautifulSoup(info.get("jobDescription", "") or "", "html.parser").get_text(" "))
    m = re.search(r"£\s?\d[\d,]{3,}[^.]{0,80}", text)
    closes = info.get("endDate") or ""
    if not closes:
        mc = re.search(r"(?i)clos\w*\s*(?:date)?\s*:?\s*(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})", text)
        closes = mc.group(1) if mc else ""
    return {"title": norm(info.get("title") or fallback_title), "head": text[:2500], "body": text[:15000],
            "salary": norm(m.group(0)) if m else "", "closes": closes[:10] if re.match(r"\d{4}-", closes) else closes}


LI_BASE = "https://www.linkedin.com/jobs-guest/jobs/api"


def _li_get(url):
    for wait in (0, 6):
        time.sleep(wait or 1.5)                          # 慢一点，避免给 LinkedIn 造成压力或被拦
        r = requests.get(url, headers={**HEADERS, "User-Agent":
                         "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"},
                         timeout=30)
        if r.status_code not in (429, 999):
            break
    r.raise_for_status()
    return r.text


def src_linkedin(src):
    """LinkedIn 公开职位搜索（不登录、不需要邮箱）。每个关键词只看第一页、最近 N 天发布的职位"""
    from urllib.parse import quote
    out = {}
    days = src.get("days", 7)
    kws = list(src["keywords"])
    r = (NOW.timetuple().tm_yday * 2 + (NOW.hour >= 12)) % len(kws)   # 每次换一个起点，被限流时各关键词轮流有机会
    kws = kws[r:] + kws[:r]
    for i, kw in enumerate(kws):
        if i:
            time.sleep(src.get("delay", 4))
        url = (f"{LI_BASE}/seeMoreJobPostings/search?keywords={quote(kw)}&location={quote(src.get('location', 'United Kingdom'))}"
               f"&f_TPR=r{days * 86400}&start=0")
        try:
            html_text = _li_get(url)
        except Exception as ex:
            if out:                                       # 被限流：保留已拿到的结果，剩下的关键词下次再搜
                EMAIL_STATS["LinkedIn 网页搜索"] = f"搜到第 {i} 个关键词时被 LinkedIn 限流，已保留前面的结果"
                break
            raise
        soup = BeautifulSoup(html_text, "html.parser")
        for card in soup.select("li"):
            a = card.select_one("a.base-card__full-link, a[href*='/jobs/view/']")
            if not a:
                continue
            key = canonical(a["href"])
            if not LINKEDIN_RE.search(key):
                continue
            title = norm((card.select_one(".base-search-card__title") or a).get_text(" "))
            company = norm((card.select_one(".base-search-card__subtitle") or card).get_text(" "))[:120]
            loc = norm(card.select_one(".job-search-card__location").get_text(" ")) if card.select_one(".job-search-card__location") else ""
            out.setdefault(key, {"url": key, "title": title, "company": company, "card_text": f"{company} {loc}",
                                 "card_closes": "", "card_salary": "", "li_id": LINKEDIN_RE.search(key).group(1)})
    return out


def linkedin_detail(c):
    try:
        soup = BeautifulSoup(_li_get(f"{LI_BASE}/jobPosting/{c['li_id']}"), "html.parser")
        body = norm((soup.select_one(".show-more-less-html__markup") or soup).get_text(" "))
    except Exception:
        body = ""
    text = c["card_text"] + " " + body
    m = re.search(r"£\s?\d[\d,]{3,}[^.]{0,80}", text)
    mc = re.search(r"(?i)clos\w*\s*(?:date)?\s*:?\s*(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})", text)
    return {"title": c["title"], "head": text[:2500], "body": text[:15000],
            "salary": norm(m.group(0)) if m else "", "closes": mc.group(1) if mc else ""}


def src_oracle(src):
    """Oracle Recruiting Cloud（Birmingham、Durham 等）：直接调用其公开的职位接口"""
    host, site = src["host"], src["site"]
    api = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
           f"&expand=requisitionList&finder=findReqs;siteNumber={site},limit=200,sortBy=POSTING_DATES_DESC")
    r = requests.get(api, headers=HEADERS, timeout=40)
    r.raise_for_status()
    out = {}
    for item in r.json().get("items", []):
        for j in item.get("requisitionList", []) or []:
            url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j['Id']}"
            out[url] = {"url": url, "title": norm(j.get("Title", "")),
                        "oracle": {"host": host, "site": site, "id": j["Id"]}}
    return out


def oracle_detail(o, fallback_title):
    api = (f"https://{o['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all"
           f"&onlyData=true&finder=ById;Id=%22{o['id']}%22,siteNumber={o['site']}")
    r = requests.get(api, headers=HEADERS, timeout=40)
    r.raise_for_status()
    it = (r.json().get("items") or [{}])[0]
    html_parts = " ".join(str(it.get(k) or "") for k in
                          ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr",
                           "ShortDescriptionStr", "Organization", "PrimaryLocation"))
    text = norm(BeautifulSoup(html_parts, "html.parser").get_text(" "))
    title = norm(it.get("Title") or fallback_title)
    closes = str(it.get("ExternalPostedEndDate") or "")[:10]
    m = re.search(r"£\s?\d[\d,]{3,}[^.]{0,80}", text)
    return {"title": title, "head": (norm(it.get("Organization") or "") + " " + text)[:2500],
            "body": text[:15000], "salary": norm(m.group(0)) if m else "", "closes": closes}


def _decode(s):
    parts = email.header.decode_header(s or "")
    return "".join(p.decode(c or "utf-8", "ignore") if isinstance(p, bytes) else p for p, c in parts)


EMAIL_STATS = {}


def _unwrap(href):
    """解开 Outlook SafeLinks / 转发时被编码的链接，例如 safelinks...?url=https%3A%2F%2Fwww.linkedin.com%2Fcomm%2Fjobs%2Fview%2F123"""
    h = href or ""
    for _ in range(3):
        m = re.search(r"[?&](?:url|u|target|redirect|q)=([^&]+)", h, re.I)
        if m and "linkedin" in unquote(m.group(1)).lower():
            h = unquote(m.group(1))
            continue
        nh = unquote(h)
        if nh == h:
            break
        h = nh
    return h


def src_email_alerts(src):
    """读取你邮箱里的 LinkedIn 职位提醒邮件（直接收到的或转发来的都可以）"""
    host = os.getenv("IMAP_HOST") or "imap.gmail.com"
    user = os.getenv("IMAP_USER") or os.getenv("SMTP_USER")
    pw = os.getenv("IMAP_PASS") or os.getenv("SMTP_PASS")
    if not (user and pw):
        raise RuntimeError("未配置 IMAP_USER/IMAP_PASS（或 SMTP_USER/SMTP_PASS）")
    days = src.get("days_back", 3)
    since = (NOW - dt.timedelta(days=days)).strftime("%d-%b-%Y")
    out, n_mail = {}, 0
    with imaplib.IMAP4_SSL(host) as M:
        M.login(user, pw)
        ids = set()
        gmail = "gmail" in host
        # Gmail：搜"所有邮件"（含已归档、Promotions/Updates 分类），按 Gmail 自己的搜索语法找含 linkedin 的邮件
        folder = src.get("folder") or "INBOX"
        if gmail and not src.get("folder"):
            try:                                     # 找带 \All 标记的文件夹（中文界面下名字是"所有邮件"）
                _, boxes = M.list()
                for b in boxes or []:
                    line = b.decode("utf-8", "ignore")
                    if "\\All" in line:
                        folder = line.split(' "/" ')[-1].strip()
                        break
            except Exception:
                pass
        typ, _ = M.select(folder, readonly=True)
        if typ != "OK":
            M.select("INBOX", readonly=True)
        if gmail:
            typ, data = M.search(None, "X-GM-RAW",
                                 f'"newer_than:{days}d (from:linkedin.com OR jobalerts-noreply OR linkedin.com/comm/jobs)"')
            if typ == "OK":
                ids.update(data[0].split())
        if not ids:
            for crit in (f'(FROM "linkedin.com" SINCE {since})', f'(BODY "linkedin.com" SINCE {since})'):
                typ, data = M.search(None, crit)
                if typ == "OK":
                    ids.update(data[0].split())
        n_mail, n_with_links, raw_hits = len(ids), 0, 0
        for i in ids:
            before = len(out)
            _, msg_data = M.fetch(i, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode(msg.get("Subject"))
            has_html = any(p.get_content_type() == "text/html" for p in msg.walk())
            for part in msg.walk():
                ctype = part.get_content_type()
                if ctype not in ("text/html", "text/plain") or (ctype == "text/plain" and has_html):
                    continue                              # 有 HTML 版就只读 HTML（职位名和公司名分得清楚）
                raw = part.get_payload(decode=True)
                if not raw:
                    continue
                text = raw.decode(part.get_content_charset() or "utf-8", "ignore")
                raw_hits += len(re.findall(r"jobs(?:/|%2F)view", unquote(text), re.I))
                if ctype == "text/html":
                    soup = BeautifulSoup(text, "html.parser")
                    for a in soup.find_all("a", href=True):
                        key = canonical(_unwrap(a["href"]))
                        if not LINKEDIN_RE.search(key) and not JOBSAC_RE.match(key):
                            continue
                        box = a
                        for _ in range(5):                    # 往上找整张职位卡片，拿公司名/地点（不跨到别的职位）
                            par = box.parent
                            if not par or len(norm(par.get_text(" "))) > 400:
                                break
                            ids_in = {LINKEDIN_RE.search(canonical(_unwrap(x["href"]))).group(1)
                                      for x in par.find_all("a", href=True)
                                      if LINKEDIN_RE.search(canonical(_unwrap(x["href"])))}
                            if len(ids_in) > 1:
                                break
                            box = par
                        t = norm(a.get_text(" "))
                        rec = out.setdefault(key, {"url": key, "title": "", "context": "", "email_subject": subject})
                        if len(t) > len(rec["title"]) and len(t) < 200:
                            rec["title"] = t
                        ctx = norm(box.get_text(" "))
                        if len(ctx) > len(rec["context"]):
                            rec["context"] = ctx
                else:                                        # 纯文本邮件：职位名通常在链接前几行
                    lines = [norm(x) for x in text.splitlines()]
                    for k, line in enumerate(lines):
                        for raw_url in re.findall(r"https?://\S+", line):
                            key = canonical(_unwrap(raw_url))
                            if not LINKEDIN_RE.search(key):
                                continue
                            prev = [x for x in lines[max(0, k - 4):k] if x and not x.lower().startswith(("view job", "http"))]
                            rec = out.setdefault(key, {"url": key, "title": "", "context": "", "email_subject": subject})
                            if prev and not rec["title"]:
                                t0 = re.split(r"\s+·\s+|\s+<https?://", prev[0])[0]
                                emp = find_employer(t0)
                                if emp:                       # "Teaching Fellow University of Leeds" -> "Teaching Fellow"
                                    t0 = re.split(r"\s+(?:The\s+)?(?:University|King's|Imperial|Queen|Royal|Birkbeck)\b", t0)[0] or t0
                                rec["title"] = t0[:200]
                                rec["context"] = " ".join(prev)
            if len(out) > before:
                n_with_links += 1
    msg = f"最近 {days} 天找到 {n_mail} 封 LinkedIn 相关邮件，其中 {n_with_links} 封含职位，共 {len(out)} 个职位链接"
    if n_mail and not out:
        msg += ("；邮件里有职位链接文字但没解析出来，需要调整解析规则" if raw_hits
                else "；这些邮件里没有职位链接（可能是“提醒已创建”等通知邮件，正式的职位提醒还没到）")
    EMAIL_STATS[src["name"]] = msg
    print(f"  [info] {EMAIL_STATS[src['name']]}")
    return out


SOURCE_FUNCS = {"jobsac_search": src_jobsac_search, "rss": src_rss, "page": src_page, "cards": src_cards, "table": src_table, "corehr": src_corehr, "workday": src_workday, "linkedin": src_linkedin,
                "oracle": src_oracle, "email_alerts": src_email_alerts}


def parse_date(txt):
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", norm(txt)).replace(",", " ")
    t = re.sub(r"\s+", " ", t).strip()
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    return None


def deadline_info(closes):
    """返回 (剩余天数或 None, 提示文字)。以英国日期计算。"""
    d = parse_date(closes) if closes else None
    if not d:
        return None, ""
    uk_today = (NOW + dt.timedelta(hours=0)).date()        # 英国冬令时 = UTC；夏令时差 1 小时，影响很小
    left = (d - uk_today).days
    if left < 0:
        return left, "⛔ 已截止"
    if left == 0:
        return left, "⛔ 今天（英国时间）截止，通常当天 23:59 甚至更早关闭，很可能来不及"
    if left <= CFG["notify"].get("deadline_urgent_days", 3):
        return left, f"⏰ 紧急：仅剩 {left} 天截止（{d:%d %b}），需要马上准备材料"
    if left <= CFG["notify"].get("deadline_warn_days", 10):
        return left, f"⏰ 注意：还有 {left} 天截止（{d:%d %b}）"
    return left, ""


# ================================================================ notify
def render_md(new, warnings):
    lines = []
    if new:
        lines += [f"**{STAMP}** 发现 **{len(new)}** 个新职位：", ""]
        for j in new:
            tag = "✅ 高度匹配" if j["match"] == "strong" else "🔍 可以考虑"
            lines.append(f"### {tag}（{j.get('score', '')} 分）[{j['title']}]({j['url']})")
            if j.get("deadline_msg"):
                lines += [f"> **{j['deadline_msg']}**", ""]
            lines += [f"- 类型：{'教学岗' if j.get('role') != 'research' else '教学+科研 Lecturer 岗'}",
                      f"- 大学：{j['employer'] or '（未识别）'}",
                      f"- 级别/薪资：{j['grade']}；{j['salary']}",
                      f"- 截止：{j['closes'] or '见原文'}",
                      f"- 来源：{j['source']}"]
            if j.get("reasons"):
                lines.append("- 匹配理由：" + "；".join(j["reasons"]))
            if j.get("flags"):
                lines.append("- ⚠️ 需要注意：")
                lines += [f"  - {f.strip('　· ')}" if f.startswith("　·") else f"  - **{f}**" for f in j["flags"]]
            lines.append("")
    else:
        lines.append(f"{STAMP}：没有新的符合条件的职位。")
    if warnings:
        lines += ["", "#### ⚠️ 以下来源连续抓取失败或返回为空，可能漏报，请检查：", *[f"- {w}" for w in warnings]]
    who = CFG["notify"].get("github_mention")
    if who:
        lines += ["", f"cc @{who}"]
    return "\n".join(lines)


def coverage_report(all_sources, results):
    """每所目标大学的官网是否抓取成功"""
    ok_emp, bad_emp = set(), {}
    for src in all_sources:
        emp = src.get("employer")
        if not emp or src["type"] in ("jobsac_search", "email_alerts"):
            continue
        cands, err = results.get(src["name"], ({}, "未运行"))
        if cands and not err:
            ok_emp.add(emp)
        else:
            bad_emp.setdefault(emp, err or "没有抓到职位链接")
    T = CFG.get("target_universities", {})
    targets = [u for u, i in T.items() if i.get("include", True) and i.get("official_site") is not False]
    ok = [u for u in targets if u in ok_emp]
    missing = [u for u in targets if u not in ok_emp]
    coverage_report.skipped = [u for u, i in T.items() if i.get("include", True) and i.get("official_site") is False]
    jobsac_ok = any(not results.get(x["name"], ({}, "x"))[1] for x in all_sources if x["type"] == "jobsac_search")
    return ok, missing, jobsac_ok


def render_digest(new, open_jobs, warnings, ok, missing, jobsac_ok, email_note):
    total = len(ok) + len(missing)
    li = getattr(render_digest, "li_note", "")
    lines = [f"**{STAMP} 例行检查**：{total} 所需查官网的目标大学中，**{len(ok)}** 所官网抓取正常；"
             f"jobs.ac.uk {'正常' if jobsac_ok else '⚠️ 异常'}；LinkedIn 网页搜索：{li or '未启用'}"
             + (f"；LinkedIn 邮件：{email_note}" if email_note else "") + "。", ""]
    lines.append(f"## 🆕 新出现的职位（{len(new)}）")
    if new:
        lines.append("\n".join(l for l in render_md(new, []).split("\n")[1:] if not l.startswith("cc @")))
    else:
        lines += ["这次没有新的符合条件的职位。", ""]
    lines.append(f"## 📋 目前仍在招、之前已通知过的职位（{len(open_jobs)}）")
    if open_jobs:
        for j in sorted(open_jobs, key=lambda x: (deadline_info(x["closes"])[0] if deadline_info(x["closes"])[0] is not None else 999)):
            dl = deadline_info(j["closes"])[1]
            lines.append(f"- [{j['title']}]({j['url']}) · {j['employer']} · {j.get('score', '')} 分 · 截止 {j['closes'] or '见原文'}"
                         + (f" · **{dl}**" if dl else ""))
    else:
        lines.append("（无）")
    lines += ["", f"## 🏫 官网未能抓取、只靠 jobs.ac.uk 覆盖的学校（{len(missing)}）",
              "、".join(missing) if missing else "（无）"]
    skipped = getattr(coverage_report, "skipped", [])
    if skipped:
        lines += ["", f"## 📎 按你的要求不查官网、只看 jobs.ac.uk 和 LinkedIn 的学校（{len(skipped)}）", "、".join(skipped)]
    if warnings:
        lines += ["", "## ⚠️ 来源异常", *[f"- {w}" for w in warnings]]
    who = CFG["notify"].get("github_mention")
    if who:
        lines += ["", f"cc @{who}"]
    return "\n".join(lines)


def close_old_issues():
    token, repo = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY")
    if not (token and repo):
        return
    H = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/issues?labels=job-alert&state=open&per_page=50", headers=H, timeout=30)
        for it in r.json():
            requests.patch(it["url"], headers=H, json={"state": "closed"}, timeout=30)
    except Exception as ex:
        print(f"[warn] 关闭旧 Issue 失败: {ex}")


def notify_github_rolling(title, body):
    """只用一条固定的"职位日报" Issue：每次运行在下面加一条评论（= 1 封 GitHub 邮件），不再新建/关闭 Issue"""
    token, repo = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY")
    if not (token and repo):
        print("[info] 非 GitHub Actions 环境，跳过 Issue")
        return
    H = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{repo}"
    try:
        r = requests.get(f"{api}/issues?labels=job-digest&state=open&per_page=5", headers=H, timeout=30)
        items = r.json() if r.ok else []
        if items:
            num = items[0]["number"]
            requests.patch(f"{api}/issues/{num}", headers=H, json={"body": body}, timeout=30)   # 正文 = 最新一份
            c = requests.post(f"{api}/issues/{num}/comments", headers=H, json={"body": f"### {title}\n\n{body}"}, timeout=30)
            print(f"[info] 日报评论 -> {c.status_code}")
        else:
            c = requests.post(f"{api}/issues", headers=H, json={"title": "📮 职位日报（每次运行在下面更新）",
                                                                "body": body, "labels": ["job-digest"]}, timeout=30)
            print(f"[info] 新建日报 Issue -> {c.status_code}")
    except Exception as ex:
        print(f"[warn] 日报 Issue 失败: {ex}")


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
            f"<td>{e(j['closes'])}" + (f"<br><small class=\"bad\">{e(deadline_info(j['closes'])[1])}</small>" if deadline_info(j['closes'])[1] else "") + "</td></tr>")
    hrows = "".join(
        f"<tr><td>{e(n)}</td><td class=\"{'bad' if h['fails'] else 'ok'}\">{'正常' if not h['fails'] else '连续 %d 次异常' % h['fails']}</td>"
        f"<td>{h['last_count']}</td><td>{e(h.get('last_error') or h.get('note') or '')}</td></tr>"
        for n, h in sorted(health.items()))
    tpl = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")
    out = (tpl.replace("{{ROWS}}", "\n".join(rows) or '<tr><td colspan="5">还没有记录，等第一次运行完成。</td></tr>')
              .replace("{{HEALTH}}", hrows).replace("{{UPDATED}}", STAMP).replace("{{COUNT}}", str(len(matches))))
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(out, encoding="utf-8")



# ================================================================ auto-discovery of university job sites
ATS_RE = re.compile(r"(?i)https?://[^\s\"'<>]*(oraclecloud\.com/hcmUI/CandidateExperience|tal\.net|successfactors|"
                    r"sapsf\.eu|eploy\.net|jobtrain|myworkdayjobs\.com|corehr\.com|tribepad|webrecruit|engageats|"
                    r"ciphr|hireroad|networxrecruitment|stonefish|jobs\.[a-z-]+\.ac\.uk|vacancies\.[a-z-]+\.ac\.uk|"
                    r"recruitment\.[a-z-]+\.ac\.uk|hr-jobs\.[a-z-]+\.ac\.uk)[^\s\"'<>]*")
ORACLE_RE = re.compile(r"https?://([a-z0-9.-]+oraclecloud\.com)/hcmUI/CandidateExperience/[a-z_-]+/sites/([A-Za-z0-9_]+)", re.I)
DISC_PATH = DATA / "discovered_sources.json"


def _count_job_links(url, html_text):
    pat = re.compile(DEFAULT_JOB_LINK)
    soup = BeautifulSoup(html_text, "html.parser")
    jobs, ats = set(), set()
    for a in soup.find_all("a", href=True):
        u = canonical(urljoin(url, a["href"]))
        t = link_title(a, u) if pat.search(u) else ""
        if len(t) >= 8 and pat.search(u) and not re.search(r"(?i)facebook|twitter|instagram|linkedin|youtube|tiktok|JOBDOC|view_blob|apply|login", u):
            jobs.add(u)
        if ATS_RE.match(u):
            ats.add(u)
    for m in ATS_RE.finditer(html_text):                 # 有些链接写在脚本或按钮里
        ats.add(m.group(0))
    return jobs, ats


SEARCH_BUTTONS = ["Search for job", "Search for jobs", "Search jobs", "Search vacancies", "View all vacancies",
                  "View all jobs", "Search", "Go"]


def _probe_page(url):
    """返回 (职位链接数, 外部招聘系统链接, 是否需要浏览器, 需要点击的按钮)。网址打不开就直接放弃"""
    try:
        html_text = fetch(url, False)
    except Exception:
        return 0, set(), False, None
    jobs, ats = _count_job_links(url, html_text)
    if len(jobs) >= 3:
        return len(jobs), ats, False, None
    best = (len(jobs), ats, False, None)
    try:                                                   # 页面存在但职位是 JavaScript 加载的
        html2 = fetch(url, True)
        jobs2, ats2 = _count_job_links(url, html2)
        ats |= ats2
        if len(jobs2) > best[0]:
            best = (len(jobs2), ats, True, None)
        if best[0] < 3 and re.search(r"(?i)WVID|webrecruit|ETREC|search_form|vacancy search", html_text + html2):
            html3 = fetch_click(url, SEARCH_BUTTONS)       # 搜索表单式系统（如 iTrent、CoreHR）：先点"搜索"
            jobs3, _ = _count_job_links(url, html3)
            if len(jobs3) > best[0]:
                best = (len(jobs3), ats, True, SEARCH_BUTTONS)
    except Exception:
        pass
    return best[0], ats | best[1], best[2], best[3]


def discover_university(name, info):
    """依次尝试：已知种子地址 → 常见 RSS 地址 → 常见招聘页 → 招聘页上链接到的外部招聘系统"""
    tried, found = [], []
    domains = info.get("domains", [])
    for u in info.get("seeds", []):                          # 你手动填的网址优先：先当 RSS 试，再当网页试
        try:
            r = requests.get(u, headers=HEADERS, timeout=20)
            if r.ok and "<rss" in r.text[:2000].lower():
                n = len(feedparser.parse(r.text).entries)
                if n:
                    return {"type": "rss", "url": u, "count": n}
        except Exception:
            pass
        m = ORACLE_RE.match(u)
        if m:
            try:
                n = len(src_oracle({"host": m.group(1), "site": m.group(2)}))
                if n:
                    return {"type": "oracle", "host": m.group(1), "site": m.group(2), "count": n}
            except Exception:
                pass
    # 1) RSS（Stonefish 类系统，最稳）
    for d in domains:
        for host in (f"jobs.{d}", f"vacancies.{d}", f"www.{d}/jobs", f"hr-jobs.{d}", f"recruitment.{d}"):
            for path in ("/RSS/rss.aspx", "/rss/rss.aspx"):
                u = f"https://{host}{path}"
                tried.append(u)
                try:
                    r = requests.get(u, headers=HEADERS, timeout=20)
                    if r.ok and "<rss" in r.text[:2000].lower():
                        n = len(feedparser.parse(r.text).entries)
                        if n >= 3:
                            return {"type": "rss", "url": u, "count": n}
                except Exception:
                    pass
                break                                       # 同一主机只试一种大小写，减少请求
    # 2) 招聘页
    pages = list(info.get("seeds", []))
    for d in domains:
        pages += [f"https://jobs.{d}/", f"https://www.{d}/jobs", f"https://www.{d}/jobs/vacancies",
                  f"https://www.{d}/vacancies", f"https://vacancies.{d}/", f"https://www.{d}/about/jobs",
                  f"https://www.{d}/work-with-us", f"https://hr-jobs.{d}/"]
    ats_links = set()
    for u in dict.fromkeys(pages):
        tried.append(u)
        n, ats, render, click = _probe_page(u)
        ats_links |= ats
        if n:
            found.append({"type": "page", "url": u, "render": render, "count": n, **({"click": click} if click else {})})
        if n >= 10:
            break
    # 3) 外部招聘系统
    for u in list(dict.fromkeys(ats_links))[:8]:
        m = ORACLE_RE.match(u)
        if m:
            src = {"type": "oracle", "host": m.group(1), "site": m.group(2)}
            tried.append(u)
            try:
                n = len(src_oracle(src))
                if n:
                    found.append({**src, "count": n})
            except Exception:
                pass
            continue
        if any(f["type"] == "page" and f.get("url") == u for f in found):
            continue
        if re.search(DEFAULT_JOB_LINK, u) or re.search(r"(?i)apply|login|register|cookie|JOBDOC", u):
            continue                                       # 这是单个职位或申请页，不是职位列表
        tried.append(u)
        n, _, render, click = _probe_page(u)
        if n:
            found.append({"type": "page", "url": u, "render": render, "count": n, **({"click": click} if click else {})})
    if found:
        best = max(found, key=lambda f: f["count"])
        if best["count"] >= 3:
            return best
    return {"type": None, "tried": tried[:30], "partial": found}


def run_discovery(health):
    """为没有手动配置来源的学校找招聘页。一次处理完所有需要的学校：
    · 从没探测过 / 你刚改了网址的学校：马上探测
    · 已找到、但连续 2 次抓不到职位的：重新探测
    · 上次没找到的：每周再试一次（避免每次运行都浪费时间）"""
    disc = load_json(DISC_PATH, {})
    targets = CFG.get("target_universities", {})
    manual = {x.get("employer") for x in CFG["sources"]
              if x.get("enabled", True) and x["type"] not in ("jobsac_search", "email_alerts") and not x.get("partial")}
    stale = (NOW - dt.timedelta(days=CFG.get("discovery", {}).get("refresh_days", 7))).isoformat()

    def sig(info):
        return json.dumps([info.get("seeds", []), info.get("domains", [])])

    def need(u, info):
        if not info.get("include", True) or u in manual or info.get("official_site") is False:
            return False
        r = disc.get(u)
        if not r or r.get("sig") != sig(info):
            return True
        if r.get("type"):
            return health.get(f"{u} 官网（自动发现）", {}).get("fails", 0) >= 2
        return r.get("checked", "") < stale

    todo = [u for u, info in targets.items() if need(u, info)]
    for u in todo:
        print(f"[discover] {u} ...")
        try:
            res = discover_university(u, targets[u])
        except Exception as ex:
            res = {"type": None, "error": str(ex)[:200]}
        res["checked"] = NOW.isoformat()
        res["sig"] = sig(targets[u])
        disc[u] = res
        print(f"[discover] {u} -> {res.get('type')} {res.get('url') or res.get('site') or ''} ({res.get('count', 0)})")
    if todo and not DRY:
        DATA.mkdir(exist_ok=True)
        DISC_PATH.write_text(json.dumps(disc, ensure_ascii=False, indent=1), encoding="utf-8")
    return disc


def discovered_sources(disc):
    out = []
    manual = {x.get("employer") for x in CFG["sources"]
              if x.get("enabled", True) and x["type"] not in ("jobsac_search", "email_alerts") and not x.get("partial")}
    for u, r in disc.items():
        if not r.get("type") or u in manual:
            continue
        if not CFG.get("target_universities", {}).get(u, {}).get("include", True):
            continue
        src = {k: v for k, v in r.items() if k in ("type", "url", "host", "site", "render", "click")}
        src.update({"name": f"{u} 官网（自动发现）", "employer": u})
        out.append(src)
    return out



# ================================================================ parallel fetching
from concurrent.futures import ThreadPoolExecutor

WORKERS = 8


def _needs_browser(src):
    return src.get("render") and src["type"] in ("page", "cards", "corehr")


def gather_sources(sources):
    """不需要浏览器的来源并行抓；需要浏览器的先试普通请求，不行再用浏览器（浏览器只能单线程）"""
    results = {}

    def run(src):
        try:
            if _needs_browser(src) and (src.get("next_text") or src.get("click")):
                return src["name"], None                       # 需要点按钮/翻页的，直接交给浏览器
            if _needs_browser(src):
                quick = dict(src, render=False)               # 很多"需要浏览器"的页面其实普通请求就够了
                try:
                    out = SOURCE_FUNCS[src["type"]](quick)
                    if len(out) >= 3:
                        return src["name"], (out, "")
                except Exception:
                    pass
                return src["name"], None                       # 交给浏览器
            return src["name"], (SOURCE_FUNCS[src["type"]](src), "")
        except Exception as ex:
            return src["name"], ({}, str(ex) or type(ex).__name__)

    with ThreadPoolExecutor(WORKERS) as ex:
        for name, res in ex.map(run, sources):
            results[name] = res
    for src in sources:
        if results.get(src["name"]) is None:
            try:
                results[src["name"]] = (SOURCE_FUNCS[src["type"]](src), "")
            except Exception as ex:
                results[src["name"]] = ({}, str(ex) or type(ex).__name__)
    return results


def _detail(src, key, c, render):
    if src["type"] == "email_alerts":
        ctx = c.get("context", "")
        return {"title": c["title"], "head": ctx, "body": ctx, "salary": "", "closes": "", "salary_src": ctx}
    if c.get("oracle"):
        return oracle_detail(c["oracle"], c["title"])
    if c.get("workday"):
        return workday_detail(c["workday"], c["title"])
    if c.get("li_id"):
        return linkedin_detail(c)
    if "card_text" in c:
        try:
            d = parse_detail(c["url"], c["title"], render)
            if not title_ok(d["title"]):
                d["title"] = c["title"]
        except Exception:
            d = {"title": c["title"], "head": "", "body": "", "salary": "", "closes": ""}
        d["head"] = c["card_text"] + " " + d["head"]
        d["body"] = c["card_text"] + " " + d["body"]
        d["salary"] = c["card_salary"] or d["salary"]
        d["closes"] = c["card_closes"] or d["closes"]
        return d
    return parse_detail(key, c["title"], render)


def fetch_details(todo):
    """先用普通请求并行打开详情页；打不开或内容太少的，再用浏览器补"""
    out, retry = {}, []
    limit = CFG["max_detail_fetches"]
    todo = todo[:limit]

    def run(item):
        src, key, c = item
        if c.get("li_id"):
            return key, ("LI", None)                        # LinkedIn 详情页单独、慢慢地打开
        try:
            d = _detail(src, key, c, False)
            if src.get("render") and len(d.get("body", "")) < 300:
                return key, None
            return key, d
        except Exception as ex:
            return key, ("ERR", str(ex))

    with ThreadPoolExecutor(WORKERS) as ex:
        for key, d in ex.map(run, todo):
            if isinstance(d, tuple) and d and d[0] == "LI":
                continue
            if d is None or (isinstance(d, tuple) and d and d[0] == "ERR"):
                retry.append(key)
            else:
                out[key] = d
    for src, key, c in todo:
        if c.get("li_id"):
            out[key] = linkedin_detail(c)
    for src, key, c in todo:
        if key in retry and src.get("render"):
            try:
                out[key] = _detail(src, key, c, True)
            except Exception as ex:
                print(f"  [warn] 详情页失败 {key}: {ex}")
        elif key in retry:
            print(f"  [warn] 详情页失败 {key}")
    return out


# ================================================================ main
_slot_t = NOW + dt.timedelta(hours=1)
SLOT_NAME = "晚" if _slot_t.hour < 6 or _slot_t.hour >= 18 else "早"          # 波士顿时间的早/晚
SLOT_KEY = f"{_slot_t.date()}-{SLOT_NAME}"


def main():
    seen = load_json(DATA / "seen.json", {})
    matches = load_json(DATA / "matches.json", [])
    health = load_json(DATA / "health.json", {})
    state = load_json(DATA / "state.json", {})
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and state.get("last_slot") == SLOT_KEY:
        print(f"[info] {SLOT_KEY} 这一时段已经检查过（备用定时触发），直接退出")
        return
    rescreen = state.get("filter_version") != CFG.get("filter_version")
    if rescreen and seen:
        print("[info] 筛选规则已更新：清空旧记录，按新规则重新筛选所有在招职位")
        seen, matches = {}, []
    first_run = not seen
    by_dedup = {dedup_key(m["title"], m["employer"]): m for m in matches}
    new, fetched = [], 0

    disc = run_discovery(health) if CFG.get("discovery", {}).get("enabled", True) else load_json(DISC_PATH, {})
    all_sources = [x for x in CFG["sources"] + discovered_sources(disc) if x.get("enabled", True)]

    # ---- 第 1 步：并行抓取所有来源的职位列表（需要浏览器的放到最后依次处理）
    results = gather_sources(all_sources)
    for src in all_sources:
        name, kind = src["name"], src["type"]
        h = health.setdefault(name, {"fails": 0, "last_count": 0})
        cands, err = results.get(name, ({}, "未运行"))
        if err:
            h["fails"] += 1
            h["last_error"] = err[:200]
            print(f"[warn] {name} 失败: {err[:200]}")
            continue
        h["last_count"] = len(cands)
        empty_is_bad = kind in ("page", "rss", "oracle", "cards", "table", "corehr", "workday")
        h["fails"] = h["fails"] + 1 if (not cands and empty_is_bad) else 0
        h["last_error"] = "没有抓到任何职位链接（可能只抓到网站导航，需要换网址）" if (not cands and empty_is_bad) else ""
        h["note"] = EMAIL_STATS.get(name, "")
        print(f"[ok] {name}: {len(cands)} 条")

    # ---- 第 2 步：标题初筛，然后并行打开需要看的职位详情页
    todo = []
    for src in all_sources:
        cands, err = results.get(src["name"], ({}, "x"))
        for key, c in (cands or {}).items():
            if key in seen or any(key == t[1] for t in todo):
                continue
            if not title_ok(c["title"]):
                seen[key] = {"first_seen": TODAY, "kept": False, "why": "title", "title": c["title"][:120]}
                tl = low(c["title"])
                if any(k in tl for k in CFG["title_keywords"] + CFG["lecturer_title_keywords"]):
                    tier, words = title_subject(c["title"])
                    note = f"学科不对口：{' '.join(words[:4])}" if tier == "other" else "资深岗位或不符类型"
                    print(f"  - skip({note}): {c['title']}")
                continue
            todo.append((src, key, c))
    details = fetch_details(todo)

    # ---- 第 3 步：逐个打分
    for src, key, c in todo:
        name, kind = src["name"], src["type"]
        d = details.get(key)
        if d is None:
            continue                                     # 详情页没打开：不记入 seen，下次重试
        if True:
            from_email = kind == "email_alerts"
            role = classify_title(d["title"]) or classify_title(c["title"])
            score, reasons, flags, veto = score_job(d["title"], d["head"], d["body"], from_email, role)
            P = CFG["profile"]
            keep_line = P["threshold_keep_email"] if from_email else P["threshold_keep"]
            employer = find_employer(d["head"], src.get("employer", ""))
            if c.get("college"):
                employer = f"{employer}（{c['college']}）"
            if from_email:
                grade_ok, grade_label = True, "LinkedIn 未显示级别，请点开核对"
                if grades_in(d["salary_src"]):
                    grade_ok, grade_label = grade_check(d["salary_src"], d["salary_src"], employer)
            else:
                grade_ok, grade_label = grade_check(d["salary"], d["head"], employer)
                if src.get("skip_grade_check"):
                    grade_ok, grade_label = True, "学院岗位（薪资常按课时/兼职折算，请看原文）"
            why = ""
            if not role:
                why = "title"
            elif veto:
                why = veto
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

            days_left, deadline_msg = deadline_info(d["closes"])
            if days_left is not None and days_left < 0 and CFG["notify"].get("skip_expired", True):
                seen[key]["kept"], seen[key]["why"] = False, "expired"
                print(f"  - skip(已截止 {d['closes']}): {d['title']}")
                continue

            dk = dedup_key(d["title"], employer)
            if dk in by_dedup:                       # 同一职位已从别的来源报过
                m = by_dedup[dk]
                m.setdefault("sources", [m.get("source", "")])
                if name not in m["sources"]:
                    m["sources"].append(name)
                print(f"  = 重复（已由 {m['sources'][0]} 报告）: {d['title']}")
                continue
            vmin = CFG.get("visa", {}).get("min_salary")                   # STEM 博士路线：£42,080
            vne = CFG.get("visa", {}).get("new_entrant_min", vmin)         # 新入行者（博士后岗位）路线：£36,820
            if vmin:
                sals = [int(a + b) for a, b in re.findall(r"£\s?(\d{2,3}),?(\d{3})", d["salary"] or d["head"][:1500])]
                sals = [x for x in sals if 15000 <= x <= 150000]
                phd_essential = bool(re.search(r"(?i)phd|doctorate|doctoral degree", d["body"][:8000]))
                if sals and max(sals) < vne:
                    flags.append(f"签证风险高：最高薪资 £{max(sals):,} 低于任何一种签证路线的门槛（最低 £{vne:,}），大概率无法担保")
                elif sals and min(sals) < vne:
                    flags.append(f"签证提醒：起薪 £{min(sals):,} 偏低。需对方从 ≥ £{vne:,}（按新入行者/博士后岗位认定）"
                                 f"或 ≥ £{vmin:,}（按 STEM 博士认定）的薪点起薪")
                elif sals and min(sals) < vmin:
                    flags.append(f"签证提醒：起薪 £{min(sals):,} 够“新入行者”门槛 £{vne:,}，但前提是学校把它认定为 SOC 2311 的博士后岗位"
                                 + ("（广告要求博士，有希望）" if phd_essential else "（广告没写要求博士，需确认）")
                                 + f"，且新入行者身份最多 4 年；否则需起薪 ≥ £{vmin:,}")
            if re.search(r"(?i)pro rata|\(\d+(\.\d+)? hours?\)|\bhours per week\b|part[- ]time", d["title"] + " " + d["salary"] + " " + c.get("card_text", "")):
                flags.append("兼职/按课时计薪的岗位：收入可能不足以单独满足英国工作签证的薪资要求，申请前请确认对方是否提供签证担保")
            job = {"url": c.get("url", key), "title": d["title"], "employer": employer, "salary": d["salary"],
                   "grade": grade_label, "closes": d["closes"], "match": level,
                   "score": score, "reasons": reasons, "flags": flags, "role": role,
                   "days_left": days_left, "deadline_msg": deadline_msg,
                   "source": name, "sources": [name], "first_seen": TODAY, "first_seen_at": STAMP}
            by_dedup[dk] = job
            new.append(job)
            print(f"  + KEEP[{score}]: {job['title']} | {employer} | {grade_label} | {name}")

    active = {x["name"] for x in all_sources}
    health = {n: h for n, h in health.items() if n in active}       # 删掉已停用/改名的旧来源

    # 来源健康检查：连续失败 N 次就提醒（每个来源每天最多提醒一次）
    warnings = []
    for n, h in health.items():
        if h["fails"] >= CFG["notify"].get("warn_after_failures", 2) and h.get("warned_on") != TODAY:
            warnings.append(f"{n}：{h.get('last_error', '')}")
            h["warned_on"] = TODAY

    warnings = CONFIG_WARNINGS[:1] + warnings
    new.sort(key=lambda j: (-(j.get("days_left") is not None and 0 <= j["days_left"] <= CFG["notify"].get("deadline_urgent_days", 3)), -j.get("score", 0)))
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

    ok, missing, jobsac_ok = coverage_report(all_sources, results)
    for x in all_sources:
        if x["type"] == "linkedin":
            cands, err = results.get(x["name"], ({}, ""))
            render_digest.li_note = f"⚠️ 失败（{err[:60]}）" if err else f"正常，最近 {x.get('days', 7)} 天共 {len(cands)} 条结果"
    open_jobs = [j for j in matches if j not in new and (deadline_info(j["closes"])[0] is None or deadline_info(j["closes"])[0] >= 0)]
    email_note = next((EMAIL_STATS[k] for k in EMAIL_STATS), "")
    urgent = sum(1 for j in new + open_jobs if j.get("days_left") is not None and 0 <= (deadline_info(j["closes"])[0] or 99) <= CFG["notify"].get("deadline_urgent_days", 3))
    body_digest = render_digest(new, open_jobs, warnings, ok, missing, jobsac_ok, email_note)
    (DATA / "latest.md").write_text(body_digest, encoding="utf-8")
    subject = (f"职位日报 {NOW - dt.timedelta(hours=5):%m/%d} {SLOT_NAME}：新 {len(new)} 个｜在招 {len(open_jobs) + len(new)} 个"
               + (f"｜⏰{urgent} 个即将截止" if urgent else "") + f"｜官网覆盖 {len(ok)}/{len(ok) + len(missing)} 所")
    scheduled = os.getenv("GITHUB_EVENT_NAME", "schedule") == "schedule"
    # 定时运行：每个时段发一份日报；手动运行：只有出现新职位才通知（避免测试时收到一堆邮件）
    if (scheduled and CFG["notify"].get("every_run", True)) or new:
        smtp_ready = all(os.getenv(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "ALERT_TO"))
        channel = CFG["notify"].get("channel", "auto")
        if channel in ("email", "both") or (channel == "auto" and smtp_ready):
            notify_email(subject, body_digest)
        if channel in ("github", "both") or (channel == "auto" and not smtp_ready):
            notify_github_rolling(subject, body_digest)
    if scheduled and not DRY:
        state["last_slot"] = SLOT_KEY
        (DATA / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    finally:
        if _browser:
            _browser.close()
