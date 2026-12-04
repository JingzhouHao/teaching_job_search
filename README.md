# 英国研究型大学 Bioscience Teaching Fellow（Grade 6–8）监控

每天检查两次（波士顿时间约早 7 点、晚 7 点；夏令时各晚 1 小时），按你的背景给职位打分，只通知值得申请的：

| 来源 | 方式 |
|---|---|
| jobs.ac.uk | 10 组关键词搜索 |
| 大学官网 | RSS 或招聘列表页（JavaScript 页面用无头浏览器打开），默认约 27 所，可自行增加 |
| LinkedIn | 读取你邮箱里 LinkedIn 发来的职位提醒邮件 |

同一职位在多个来源出现只通知一次（以最先发现的为准）。某个来源连续抓取失败时也会提醒你，避免"静默漏报"。

## 匹配规则（都在 config.yaml 里，可随时调）

- **职位类型**：教学为主的入门岗位（Teaching Fellow / Teaching Associate / University Teacher / Assistant Professor (Teaching) 等）；标题含 Senior、Principal、Lead、Associate Professor 等资深岗位直接排除。
- **打分**：标题是生化/生物物理/分子生物等对口方向 +5；描述提到 protein、biophysics 等 +2～5；有实验教学 +1；写明接受即将毕业的博士 +2；标题偏生态、生理、药理等 −4；要求 substantial teaching experience、SFHEA、module leadership 等 −2/项。
- **教学+科研的 Lecturer / Assistant Professor 岗**也会通知，并单独标注"教学+科研 Lecturer 岗"。只收标题是对口或生命科学学科的。描述要求独立课题组、科研经费、博士后经历的会扣分，并提示"科研要求较高"；明显侧重教学的加分。不想要这类岗位，把 `include_lecturer_roles` 改成 `false`。
- **≥7 分**高度匹配，**4–6 分**可以考虑，**<4 分**不通知。每条通知都附匹配理由和需注意事项。
- 改了规则后把 `filter_version` 加 1，下次运行会按新规则重新筛选所有在招职位。

## 一、基础设置（约 10 分钟）

1. GitHub 新建仓库（建议 **Public**：Actions 分钟数不限、可免费开网页；只有职位信息，没有隐私数据。密码都存在 Secrets 里，公开仓库也看不到）。
2. **Add file → Upload files**，把解压后的全部内容拖进去（包括 `.github` 文件夹）→ Commit。
3. **Settings → Actions → General → Workflow permissions** 选 **Read and write permissions** → Save。
4. 编辑 `config.yaml`，把 `github_mention: ""` 改成你的 GitHub 用户名。
5. **Settings → Pages → Deploy from a branch → main / docs**（得到一个网页版职位表 + 来源状态表）。
6. **Actions → Teaching Fellow Monitor → Run workflow** 手动跑第一次。

## 二、接入 LinkedIn（约 5 分钟）

LinkedIn 禁止程序抓取、会封锁云服务器的访问，所以这里用**官方提醒邮件**：

1. 在 LinkedIn 搜索职位，关键词如 `"teaching fellow" biochemistry`、`"teaching fellow" biosciences`、`"university teacher" biology`，地点 United Kingdom，打开 **Job alert**，频率选 **Daily**，通知方式勾选 **Email**。可以建多个提醒。
2. 用一个 Gmail 接收这些邮件（推荐；其他邮箱支持 IMAP 也可以）。Gmail 设置里开启 IMAP，并在 Google 账户 → 安全 → **应用专用密码** 生成一个 16 位密码。
3. 仓库 **Settings → Secrets and variables → Actions** 添加：

| Secret | 值 |
|---|---|
| `IMAP_HOST` | `imap.gmail.com` |
| `IMAP_USER` | 你的 Gmail 地址 |
| `IMAP_PASS` | 应用专用密码 |

程序只**读取**邮件（只读模式），不会删除或标记已读。

## 三、直接邮件通知（可选，推荐）

默认通过 GitHub Issue 通知（GitHub 会给你发邮件）。想直接收邮件，再加：

| Secret | 值 |
|---|---|
| `SMTP_HOST` | `smtp.gmail.com` |
| `SMTP_PORT` | `465` |
| `SMTP_USER` | Gmail 地址 |
| `SMTP_PASS` | 应用专用密码 |
| `ALERT_TO` | 收件地址 |

手机上装 GitHub 或 Gmail App 并开推送，就能在职位出现后几小时内收到提醒。

## 四、第一次运行后：修正大学官网地址

`config.yaml` 里标"未验证"的大学官网地址是按常见路径填的，各校招聘系统五花八门（CoreHR、Oracle、Jobtrain、Stonefish……）。第一次运行后打开网页版底部的**来源状态**表：

- **正常**且条数 > 0：没问题。
- **异常 / 返回 0 条**：去该校官网找到"所有职位列表"页（最好是能看到职位标题的那一页），把网址替换进 `config.yaml`。很多学校有 RSS（页面上找 RSS 图标），有的话改成 `type: rss` 最稳。
- 不想自己找：把 Actions 日志或来源状态表发给 Claude。

## 五、关于"第一天就通知"

- 每天检查两次，职位**出现在被监控的来源上之后**，最迟约 12 小时内通知你。英国白天发布的职位，你通常在波士顿当天晚上或第二天早上收到。
- 不能 100% 保证，原因：GitHub 定时任务高峰期可能延迟或偶尔跳过一次；某些学校只在内网或学院网站发布；网站改版会导致抓取失效（会触发来源异常提醒）；LinkedIn 提醒邮件本身每天只发一次；职位名称用了列表外的说法（可在 `title_keywords` 里补充）。
- 级别各校体系不同（Edinburgh 用 UE06–08，Cambridge 的 Grade 7–9 约等于他校 6–8，Oxford 含地区补贴），程序宁可多报不漏报，拿不准的会标"请人工核对"。

## 本地试运行

```bash
pip install -r requirements.txt
python -m playwright install chromium
python monitor.py --dry-run
```
