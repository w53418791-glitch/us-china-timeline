#!/usr/bin/env python3
"""
中美出口管制时间线自动更新 - GitHub Actions 云端版
完全在 GitHub 服务器上运行，不需要电脑开机
- 检索：官方源直抓（白宫/OFAC/ITC/商务部/外交部 官网）+ Federal Register API
- 公众号素材：合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday（仅分析引用）
- LLM：DeepSeek V3 API（官方动作核实+结构化+分析）
- 推送：GitHub Contents API PUT
"""

import os, json, re, base64, urllib.request, urllib.parse, urllib.error, time, html as _html
from datetime import datetime, date

# ========== 配置 ==========
DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN', '')
REPO = 'w53418791-glitch/us-china-timeline'
TODAY = datetime.now().strftime('%Y-%m-%d')
# 兼容 Windows(%-m不支持)与Linux：手动去前导零
_now = datetime.now()
TODAY_CN = f'{_now.year}年{_now.month}月{_now.day}日'

# 2026-12-24 维护修复：可观测性 + 防止「全绿空转」
# FETCH_STATS 记录所有官网抓取的成功/失败次数；CHANNEL_HEALTH 记录每通道候选数与耗时，
# 在 main() 汇总。任何核心通道「零成功抓取」或 DeepSeek 核实失败时，本轮不得推进 last_date。
FETCH_STATS = {'ok': 0, 'fail': 0, 'failed_urls': []}
CHANNEL_HEALTH = {}

# ========== 1. 读 state.json ==========
def read_state():
    url = f'https://raw.githubusercontent.com/{REPO}/main/.workbuddy/state.json'
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())

# ========== 2. 信息源直抓（信源即检索对象） ==========

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'}

MONTHS = {'January':1,'February':2,'March':3,'April':4,'May':5,'June':6,'July':7,
          'August':8,'September':9,'October':10,'November':11,'December':12}

def fetch_url(url, timeout=20):
    """带 UA 抓取网页文本"""
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode('utf-8', errors='ignore')
        FETCH_STATS['ok'] += 1
        return text
    except Exception as e:
        FETCH_STATS['fail'] += 1
        FETCH_STATS['failed_urls'].append(url)
        print(f'  抓取失败 [{url[:60]}]: {str(e)[:80]}')
        return ''

def _strip_html(html):
    """去标签取纯文本（用于正文关键词核验）"""
    if not html:
        return ''
    t = re.sub(r'<script[\s\S]*?</script>', ' ', html, flags=re.I)
    t = re.sub(r'<style[\s\S]*?</style>', ' ', t, flags=re.I)
    t = re.sub(r'<[^>]+>', ' ', t)
    for a, b in [('&nbsp;', ' '), ('&#8217;', "'"), ('&#8211;', '-'),
                 ('&#8220;', '"'), ('&#8221;', '"'), ('&amp;', '&'), ('&#xa0;', ' ')]:
        t = t.replace(a, b)
    t = _html.unescape(t)
    return re.sub(r'\s+', ' ', t).strip()

def whitehouse_search(last_date):
    """白宫 presidential-actions 页直抓（proclamation/行政令/备忘录一手源）"""
    html = fetch_url('https://www.whitehouse.gov/presidential-actions/')
    if not html:
        return []
    results = []
    seen = set()
    months = {'January':1,'February':2,'March':3,'April':4,'May':5,'June':6,'July':7,'August':8,'September':9,'October':10,'November':11,'December':12}
    # 白宫列表: 每条 <li>…<time>August 26, 2026</time>…<h2><a href>标题</a></h2>
    # 按 li 分块解析
    for li in re.findall(r'<li[^>]*data-wp-key[^>]*>(.*?)</li>', html, re.DOTALL):
        tm = re.search(r'<time[^>]*>([^<]+)</time>', li)
        am = re.search(r'<h[234][^>]*>\s*<a href="(https://www\.whitehouse\.gov/presidential-actions/[^"]+)"[^>]*>(.*?)</a>', li, re.DOTALL)
        if not am:
            continue
        url = am.group(1)
        title = re.sub(r'<[^>]+>', '', am.group(2)).strip()
        title = title.replace('&#8217;', "'").replace('&#8211;', '-').replace('&#038;', '&')
        if not title or url in seen or len(title) < 10:
            continue
        seen.add(url)
        date_fmt = ''
        if tm:
            dt = tm.group(1).strip()
            dm = re.search(r'(\w+) (\d{1,2}), (\d{4})', dt)
            if dm:
                date_fmt = f'{dm.group(3)}-{months.get(dm.group(1),0):02d}-{int(dm.group(2)):02d}'
        results.append({'title': title, 'url': url, 'date': date_fmt, 'snippet': '', 'agency': '白宫(White House)', 'source': 'whitehouse.gov(直抓)'})
    # 仅保留 last_date 之后（白宫列表含历史），并预筛涉华/涉贸易技术管制关键词
    wh_keys = ['china', 'tariff', 'sanction', 'export', 'semiconductor', 'chip', 'entity', '232',
               '301', 'trade', 'drone', 'uav', 'critical', 'mineral', 'bulk-power', 'electric',
               'energy', 'grid', 'battery', 'national emergency', 'import', 'foreign', 'supply chain',
               'rare earth', 'military', 'entity list', 'export control', 'investment']
    filtered = []
    for r in results:
        if not r['date'] or r['date'] >= last_date:
            tl = (r['title'] + ' ' + r['url']).lower()
            if any(k in tl for k in wh_keys):
                filtered.append(r)
    print(f'  白宫 actions: {len(filtered)}/{len(results)} 条涉华/涉管制候选 (last_date={last_date} 后)')
    return filtered[:15]

def whitehouse_bills_search(last_date):
    """白宫 Briefings & Statements 直抓（法案签署 'Signed into Law' 专用通道）

    9/23 新增。背景：白宫"法案签署"声明发布在 /briefing-room/statements-releases/
    （正文页落在 /briefings-statements/YYYY/MM/...），**不在 /presidential-actions/ 下**，
    原 whitehouse_search 完全不覆盖该栏目；且标题形如
    'Congressional Bill H.R. 5334 Signed into Law' 不含任何涉华/涉管制关键词，
    即便抓到也会被 wh_keys 过滤掉。双重盲区导致 9/18 签署的
    《2026年林赛·O·格雷厄姆制裁俄罗斯与伊朗法案》(H.R. 5334) 漏收——
    该法案第113条授权对俄原油/天然气前五大进口国（含中国）加征最高100%次级关税。

    过滤逻辑：法案标题普遍不含"中国"，故对候选回源抓正文，用"涉华"或
    "对俄/伊次级制裁"组合词判定相关性（后者正是中国被间接波及的路径）。
    """
    html = fetch_url('https://www.whitehouse.gov/briefing-room/statements-releases/')
    if not html:
        return []
    results = []
    seen = set()
    for li in re.findall(r'<li[^>]*data-wp-key[^>]*>(.*?)</li>', html, re.DOTALL):
        am = re.search(
            r'<a href="(https://www\.whitehouse\.gov/briefings-statements/(\d{4})/(\d{2})/[^"]+?)"[^>]*>(.*?)</a>',
            li, re.DOTALL)
        if not am:
            continue
        url, yr, mo, raw = am.group(1), am.group(2), am.group(3), am.group(4)
        title = _strip_html(raw)
        if 'signed into law' not in title.lower():
            continue  # 本通道只收法案签署
        if url in seen:
            continue
        # 日期：优先 <time>，缺失则退到 URL 年-月（交由 DeepSeek 按规则0b处理）
        date_fmt = ''
        tm = re.search(r'<time[^>]*>([^<]+)</time>', li)
        if tm:
            dm = re.search(r'(\w+) (\d{1,2}), (\d{4})', tm.group(1))
            if dm:
                date_fmt = f'{dm.group(3)}-{MONTHS.get(dm.group(1), 0):02d}-{int(dm.group(2)):02d}'
        if not date_fmt:
            date_fmt = f'{yr}-{mo}-01'
        if date_fmt < last_date:
            continue
        seen.add(url)
        # 正文核验相关性（标题不含中国，必须读正文）
        body = _strip_html(fetch_url(url))
        low = body.lower()
        rel = ('china' in low or 'chinese' in low
               or ('tariff' in low and ('russia' in low or 'iran' in low))
               or ('sanction' in low and ('russia' in low or 'iran' in low)))
        if not rel:
            continue
        results.append({'title': title, 'url': url, 'date': date_fmt,
                        'snippet': body[:400], 'agency': '白宫（法案签署）',
                        'source': 'whitehouse.gov/statements-releases(直抓)'})
    print(f'  白宫法案签署: {len(results)} 条 (last_date={last_date} 后)')
    return results[:10]

# 10/8新增：涉华主体线索词——用于 OFAC 公告正文核验（OFAC 标题为通用类别名，
# 不含 China，必须回源正文才能判断名单中是否有中国主体）
CN_HINT = ['china', 'chinese', 'hong kong', 'macao', 'macau', 'beijing', 'shanghai',
           'shenzhen', 'guangzhou', 'guangdong', 'fujian', 'zhejiang', 'jiangsu',
           'shandong', 'tianjin', 'chongqing', 'dalian', 'liaoning', 'henan',
           'hebei', 'sichuan', 'hunan', 'hubei', 'anhui', 'xiamen', 'qingdao',
           'zhoushan', 'foshan', 'xian', 'nanjing', 'hangzhou']


def _ofac_search_legacy_html(last_date):
    """旧版 OFAC recent-actions 静态 HTML 解析（仅作 index.json 不可用时的回退）。

    2026-12-24 维护事故：OFAC 把 recent-actions 列表改为 JS 渲染（静态 HTML 只剩
    "Loading actions..."，无 <a href="/recent-actions/...">），本函数在现网恒返回 0。
    新版入口见 ofac_search()：/recent-actions/index.json。
    """
    html = fetch_url('https://ofac.treasury.gov/recent-actions')
    if not html:
        return []
    results = []
    seen = set()
    # 条目形如 <a href="/recent-actions/20260828">Iran-related and Counter Terrorism Designations</a>
    for m in re.finditer(r'<a href="(/recent-actions/\d{8})"[^>]*>(.*?)</a>', html, re.DOTALL):
        url = 'https://ofac.treasury.gov' + m.group(1)
        title = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        title = title.replace('&#039;', "'")
        if not title or url in seen:
            continue
        seen.add(url)
        datestr = m.group(1)[-8:]
        date_fmt = f'{datestr[:4]}-{datestr[4:6]}-{datestr[6:]}'
        # 仅取 last_date 之后的（OFAC 列表含历史）
        if date_fmt >= last_date:
            # 10/8修正：抓正文检出涉华主体并写入 snippet。
            # 事故：OFAC 公告标题多为通用类别名（如 "Iran-related Designations and
            # Designations Updates"），**不含 China**。此前 snippet 恒为空，候选只有
            # 一个不带涉华信息的标题，DeepSeek 无从判断名单中是否躺着中国主体，
            # 连续多轮一律误判"不相关"剔除——9/29、10/1 两批涉伊朗次级制裁
            # （含北京润达森、赫世浦上海、上海睿弥、香港多实体及中国籍个人）
            # 即因此全部漏收，实测候选进得去、结论却是 0 条。
            #
            # 10/9再修正 ★：仅抓"第一处命中词的 ±80/220 字"仍不够——实测 10/08
            # 那批公告的第一处命中是香港尖沙咀地址，DeepSeek 看到"仅一个香港地址"
            # 便判"暂不收，建议下轮回源核验"，而正文里其实还躺着**青岛的和創國際
            # 集團、深圳的順航船舶管理、China flag 的 AVA 6 油轮**等大陆主体。
            # 现改为：列出**全部** CN_HINT 命中（去重、限量）+ 分节归属 + 中文名，
            # 并显式标注是否含中国大陆主体，让 LLM 拿到可判定的完整证据。
            snip = ''
            try:
                body = _strip_html(fetch_url(url))
                low = body.lower()
                # 3a. 分节归属（added / changes / deletions）
                secs = re.findall(r'(The following [^.\n]{0,130}\.)', body)
                sec_txt = ' | '.join(re.sub(r'\s+', ' ', s).strip()[:80] for s in secs[:3])
                # 3b. 全部命中上下文（去重、限量 6 处）
                frags = []
                taken = []
                for k in CN_HINT:
                    for m in re.finditer(re.escape(k), low):
                        p = m.start()
                        if any(abs(p - q) < 120 for q in taken):
                            continue
                        taken.append(p)
                        frags.append(re.sub(r'\s+', ' ', body[max(0, p - 70): p + 130]).strip())
                        if len(frags) >= 6:
                            break
                    if len(frags) >= 6:
                        break
                # 3c. 注册地类型判定（区分大陆 / 港 / 澳）
                mainland = [k for k in CN_HINT
                            if k not in ('china', 'chinese', 'hong kong', 'macao', 'macau')
                            and k in low]
                has_hk = ('hong kong' in low)
                has_mo = ('macao' in low or 'macau' in low)
                # 3d. 中文名（OFAC 对新列实体附中文繁体/简体名）
                zh = re.findall(r'Chinese (?:Traditional|Simplified):\s*([\u4e00-\u9fff·]{2,30})', body)
                zh = list(dict.fromkeys(zh))[:8]
                # 3e. 人员条目：形如 "XXX, Li (a.k.a. ...)" 的中国籍个人
                persons = re.findall(r'([A-Z][A-Z\s\-]{2,30}),\s*(?:Li|Wang|Zhang|Chen|Liu|Yang|Huang|Zhao|Wu|Zhou|Xu|Sun|Ma|Zhu|Hu|Guo|He|Gao|Lin|Luo|Zheng|Liang|Xie|Tang|Han|Cao|Feng|Deng|Peng|Jiang|Cai|Pan|Tian|Dong|Xiao|Ye|Yu|Lu|Du|Wei|Jia|Fu|Shen|Zhong|Lai|Qin|Xue|Yin|Bai|Duan|Zou|Shi|Qiu|Meng|Xiong|Hou|Long|Wan|Gu|Yan|Qian|Tan|Kong|Shao|Hong|Cheng|Wen|Xiong)\b', body)
                persons = list(dict.fromkeys(persons))[:6]

                parts = [f'[OFAC公告正文核验] 分节: {sec_txt}' if sec_txt else '[OFAC公告正文核验]']
                parts.append(f'涉华主体线索: ' +
                             f'中国大陆地域词={mainland or "无"}；Hong Kong={"有" if has_hk else "无"}；'
                             f'Macao={"有" if has_mo else "无"}')
                if zh:
                    parts.append('中文名: ' + ' / '.join(zh))
                if persons:
                    parts.append('中国籍个人(疑似): ' + ' / '.join(persons))
                if frags:
                    parts.append('正文片段: ' + ' ‖ '.join(frags))
                snip = ' '.join(parts)
            except Exception:
                pass
            results.append({'title': title, 'url': url, 'date': date_fmt, 'snippet': snip, 'agency': '美国财政部OFAC', 'source': 'ofac.treasury.gov(直抓)'})
    print(f'  OFAC recent-actions: {len(results)} 条 (last_date={last_date} 后)')
    return results

OFAC_BASE = 'https://ofac.treasury.gov'
OFAC_INDEX_URL = OFAC_BASE + '/recent-actions/index.json'


def _ofac_build_snippet(url):
    """回源抓 OFAC action 正文，生成含五类证据的 snippet（E22 硬性要求）：
    ①分节归属 ②中国大陆地域词命中（区分大陆/港/澳）③中文名 ④中国籍个人 ⑤多处正文片段。
    """
    snip = ''
    try:
        body = _strip_html(fetch_url(url))
        if not body:
            return '[OFAC公告正文核验失败] 正文为空'
        low = body.lower()
        # ① 分节归属（added / changes / deletions）：必须完整列出所有分节，
        #    否则 LLM 可能把「含 deletions 的混合批次」误判为纯除名而丢失新增的涉华主体。
        secs = re.findall(r"The following [^.:]{0,170}?(?:SDN List|SDN list|list|List)\s*[:.]", body)
        sec_txt = ' | '.join(re.sub(r'\s+', ' ', s).strip()[:110] for s in secs[:8])
        # ② 地域词（区分大陆 / 港 / 澳）
        mainland_kw = [k for k in CN_HINT if k not in ('china', 'chinese', 'hong kong', 'macao', 'macau')]
        mainland = [k for k in mainland_kw if k in low]
        has_hk = ('hong kong' in low)
        has_mo = ('macao' in low or 'macau' in low)
        # ③ 中文名（OFAC 对新列实体附 Chinese Traditional/Simplified: xxx，最强证据）
        zh = re.findall(r'Chinese (?:Traditional|Simplified):\s*([\u4e00-\u9fff·（）()A-Za-z0-9]{2,40})', body)
        zh = list(dict.fromkeys(zh))[:12]
        # ④ 中国籍个人：出现 "nationality China"（含 alt. nationality China）即记存在性；
        #    具体姓名由下文正文片段携带（旧版姓名启发式会把公司名误当人名，已删除）。
        nat_hits = re.findall(r'(?:alt\.\s*)?nationality China\b', body)
        # ⑤ 多处正文片段：按出现位置排序、去重，优先大陆地域词/中文名/国籍，避免只截首处（首处常是香港地址）
        pri = mainland_kw + ['chinese traditional', 'chinese simplified', 'nationality china',
                             'alternate nationality china', 'alt. nationality china',
                             'hong kong', 'macao', 'macau', 'china', 'chinese']
        hits = []
        for k in pri:
            for m in re.finditer(re.escape(k), low):
                hits.append((m.start(), k))
        hits.sort(key=lambda x: x[0])
        frags, taken = [], []
        for p, _k in hits:
            if any(abs(p - q) < 160 for q in taken):
                continue
            taken.append(p)
            frags.append(re.sub(r'\s+', ' ', body[max(0, p - 90): p + 180]).strip())
            if len(frags) >= 8:
                break
        parts = [f'[OFAC公告正文核验] 分节: {sec_txt}' if sec_txt else '[OFAC公告正文核验]']
        parts.append(f'涉华线索: 中国大陆地域词={mainland or "无"}；Hong Kong={"有" if has_hk else "无"}；Macao={"有" if has_mo else "无"}')
        if zh:
            parts.append('中文名: ' + ' / '.join(zh))
        if nat_hits:
            parts.append(f'中国籍个人: 存在 nationality China 条目（{len(nat_hits)} 处，含 alt. nationality China）')
        if frags:
            parts.append('正文片段: ' + ' ‖ '.join(frags))
        parts.append('判定提示: 含 added/changes 且出现任一涉华/涉港/涉澳主体即收；仅通篇 deletions（纯除名）不收；混合批次不得整批丢。')
        snip = ' '.join(parts)
    except Exception as e:
        snip = f'[OFAC公告正文核验失败: {str(e)[:100]}]'
    return snip


def ofac_search(last_date):
    """OFAC recent-actions 一手源直抓（2026-12-24 修复：改走 index.json）。

    事故：OFAC 将列表页改为 JS 渲染（/js/recent-actions-list.js 拉取
    /recent-actions/index.json），旧版静态 <a href="/recent-actions/YYYYMMDD"> 消失，
    旧解析恒返回 0 → 2026-11-04 之后所有 OFAC 动作（至少 11/05、11/19、11/23、
    12/08、12/18 五波涉华/涉港）全部漏收且 Actions 仍显示 success。
    现改为：读取 index.json（date/title/url/category）→ 取 date >= last_date 的条目
    → 逐条回源 action 正文生成 E22 snippet。静态 HTML 解析仅作回退。
    """
    actions, seen = [], set()
    try:
        req = urllib.request.Request(OFAC_INDEX_URL, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode('utf-8'))
        if not isinstance(data, list):
            raise ValueError('index.json 返回非列表')
        FETCH_STATS['ok'] += 1
        for item in data:
            d = (item.get('date') or '').strip()
            rel = (item.get('url') or '').strip()
            if not re.match(r'^\d{4}-\d{2}-\d{2}$', d) or not rel:
                continue
            if d < last_date:
                continue
            url = urllib.parse.urljoin(OFAC_BASE + '/', rel.lstrip('/'))
            if not url.rstrip('/').startswith(OFAC_BASE + '/recent-actions/'):
                continue
            key = url.rstrip('/')
            if key in seen:
                continue
            seen.add(key)
            title = re.sub(r'<[^>]+>', '', item.get('title') or '').strip()
            title = title.replace('&#039;', "'").replace('&amp;', '&')
            actions.append({'title': title, 'url': url if url.endswith('/') else url + '/',
                            'date': d, 'category': item.get('category_label') or item.get('category') or ''})
        actions.sort(key=lambda x: x['date'], reverse=True)
        print(f'  OFAC recent-actions(index.json): 索引 {len(data)} 条，last_date={last_date} 后 {len(actions)} 条')
    except Exception as e:
        FETCH_STATS['fail'] += 1
        FETCH_STATS['failed_urls'].append(OFAC_INDEX_URL)
        print(f'  OFAC index.json 读取失败: {str(e)[:100]} → 回退旧版静态 HTML 解析')
        legacy = _ofac_search_legacy_html(last_date)
        if legacy:
            return legacy
        return []
    results = []
    for a in actions[:30]:
        results.append({'title': a['title'], 'url': a['url'], 'date': a['date'],
                        'snippet': _ofac_build_snippet(a['url']),
                        'agency': '美国财政部OFAC', 'source': 'ofac.treasury.gov(直抓/index.json)'})
    return results


def itc_search(last_date):
    """ITC 新闻发布页直抓（337终裁/排除令/双反终裁一手源）
    注: usitc.gov 有 Akamai 反爬(403)，此处失败时由 Federal Register API
    的 international-trade-commission 机构覆盖（ITC裁定均发布于FR）"""
    html = fetch_url('https://www.usitc.gov/press_room/news_release')
    if not html:
        print('  ITC news: 站点反爬(403)，由 FR API international-trade-commission 覆盖')
        return []
    results = []
    seen = set()
    # ITC 新闻标题列表，含日期
    for m in re.finditer(r'<a href="(https://www\.usitc\.gov/press_room/news_release/[^"]+)"[^>]*>(.*?)</a>', html, re.DOTALL):
        url = m.group(1)
        title = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        if not title or url in seen or len(title) < 10:
            continue
        seen.add(url)
        # 从URL提取日期 (usitc.gov/press_room/news_release/2026/xxxx)
        dm = re.search(r'/(20\d{2})/(\d{2})/', url)
        date_fmt = f'{dm.group(1)}-{dm.group(2)}-01' if dm else ''
        results.append({'title': title, 'url': url, 'date': date_fmt, 'snippet': '', 'agency': '美国国际贸易委员会ITC', 'source': 'usitc.gov(直抓)'})
    print(f'  ITC news: {len(results)} 条候选')
    return results

def federal_register_search(last_date):
    """Federal Register API 免费 - 搜美方对华动作（官方源 API 保留）"""
    url = f'https://www.federalregister.gov/api/v1/documents.json'
    params = {
        'conditions[term]': 'China',
        'conditions[publication_date][gte]': last_date,
        # 9/11新增 federal-communications-commission：FCC 规则（如 FCC 26-50 设备授权零部件漏洞，FR Doc 2026-18535）
        # 此前遗漏 FCC 机构，导致该类最终规则无法进入候选池
        'conditions[agencies][]': ['commerce-department', 'international-trade-commission', 'international-trade-administration', 'defense-department', 'foreign-assets-control-office', 'trade-representative-office-of-united-states', 'treasury-department', 'homeland-security-department', 'federal-communications-commission'],
        'per_page': 100,
        'order': 'newest'
    }
    url = url + '?' + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={'User-Agent': 'timeline-agent/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        FETCH_STATS['ok'] += 1
        results = []
        # 9/7修正: 源头剔除个别商品AD/CVD程序性文件(日落复审/反规避/立案/初裁延期/令延续/复审终裁/301排除)
        # 保留: BIS实体清单/EAR规则/OFAC/行政令/232/337终裁/行业级
        # 2026-12-24 修复：原 skip_patterns 无差别套用到所有机构，其中 `exclusion` 会把
        # ITC 337 终裁标题里的 "General/Limited Exclusion Order" 一并剔除（如 12/15 TYVEK GEO、
        # 12/14 LCD 玻璃基板 LEO），`preliminary`/`extension of` 也可能误杀 BIS/USTR 规则。
        # 现按机构分类：AD/CVD 个别商品剔除只用于 ITA 与 ITC 双反；ITC 337 终裁/排除令保留。
        skip_patterns = [
            r'sunset review', r'five-year', r'circumvention inquiry', r'anticircumvention',
            r'institution of antidumping', r'initiation of antidumping', r'preliminary',
            r'final results of antidumping', r'administrative review', r'continuation of',
            r'order, finding', r'petroleum wax candles', r'from the people\'s republic of china(?:;|:| and|,|$)',
            r'antidumping or countervailing duty order, finding', r'notice of conformance',
            r'extension of', r'tolling', r'exclusion', r'product exclusion',
            r'aluminum containers', r'alkyl phosphate', r'choline salts', r'tris', r'hand trucks',
            r'steel grating', r'rectangular pipe', r'polyethylene retail', r'polyethylene terephthalate',
            r'van-type trailers', r'pure magnesium', r'ammonium sulfate', r'light-walled',
        ]
        skip_re = re.compile('|'.join(skip_patterns), re.IGNORECASE)
        PROCEDURAL_337 = ['notice of institution', 'institution of investigation', 'notice of receipt',
                          'scheduling of', 'revised schedule', 'notice of investigation']
        for doc in data.get('results', [])[:100]:
            title = doc.get('title', '')
            ags = doc.get('agencies') or []
            ag_names = ' '.join(a.get('name', '') for a in ags)
            tl = title.lower()
            is_ita = 'International Trade Administration' in ag_names
            is_itc = 'International Trade Commission' in ag_names
            if is_ita:
                # 美方个别商品 AD/CVD 全流程（含日落复审/反规避/令延续/行政复审）→ 剔除
                if skip_re.search(title):
                    continue
            elif is_itc:
                is_337 = ('337' in tl or 'exclusion order' in tl or 'cease and desist' in tl)
                # 337 立案/投诉受理/排期等程序性通知一律不进入候选（不论标题是否写 337）
                if any(p in tl for p in PROCEDURAL_337):
                    continue
                if is_337:
                    # 337 仅收终裁/排除令/禁止令；程序性通知已在上面剔除
                    pass
                else:
                    # ITC 双反个别商品裁决/日落复审等仍剔除
                    if skip_re.search(title) or 'from china' in tl or "people's republic of china" in tl or "impact on u.s. industry of china" in tl:
                        continue
            else:
                # 其他机构（BIS/DOD/OFAC/USTR/Treasury/DHS/FCC）：仅剔除标题明确为个别商品贸易救济的文件
                if skip_re.search(title) and any(k in tl for k in ['from the people', 'antidumping', 'countervailing', 'sunset', 'circumvention', 'administrative review']):
                    continue
            results.append({
                'title': title,
                'url': doc.get('html_url', ''),
                'date': doc.get('publication_date', ''),
                'snippet': (doc.get('abstract') or '')[:300],
                'agency': ags[0].get('name', '') if ags else '',
                'source': 'federalregister.gov(API)'
            })
        # 2026-12-24 修复（结构性盲区）：主查询条件 term=China 只能捞到全文出现 "China" 的文件。
        # BIS 2026-12-15 量子/半导体临时最终规则（FR Doc 2026-25447，91 FR 82664）通篇无 "China"，
        # 而是「全球许可 + Country Group D:1/D:5 除外」，对华影响重大却永远进不了候选池；
        # 12/22 实体清单被捞到只是巧合（摘要含 China）。现增加 BIS 专项查询（官方机构 slug
        # industry-and-security-bureau，不带 term），覆盖所有 BIS 规则/公告，交 LLM 按实质判断。
        # 同时 12/21 太空改革、DPAS 关键矿产修订等通用标题规则也不再依赖标题是否写中国。
        extra_note = ''
        try:
            extra_params = {
                'conditions[publication_date][gte]': last_date,
                'conditions[agencies][]': ['industry-and-security-bureau'],
                'per_page': 100,
                'order': 'newest',
            }
            extra_url = 'https://www.federalregister.gov/api/v1/documents.json?' + urllib.parse.urlencode(extra_params, doseq=True)
            req2 = urllib.request.Request(extra_url, headers={'User-Agent': 'timeline-agent/1.0'})
            with urllib.request.urlopen(req2, timeout=20) as r2:
                data2 = json.loads(r2.read().decode())
            FETCH_STATS['ok'] += 1
            seen_fr = {r['url'] for r in results}
            added = 0
            for doc in data2.get('results', []):
                title = doc.get('title', '') or ''
                url_d = doc.get('html_url', '') or ''
                tl = title.lower()
                if not url_d or url_d in seen_fr:
                    continue
                # 纯文书负担/信息收集类公告不进候选（非政策动作）
                if 'agency information collection activities' in tl:
                    continue
                ags = doc.get('agencies') or []
                seen_fr.add(url_d)
                results.append({
                    'title': title,
                    'url': url_d,
                    'date': doc.get('publication_date', ''),
                    'snippet': '【BIS专项查询命中（标题未必含China，须按全球适用/对华影响路径判断）】' + (doc.get('abstract') or '')[:500],
                    'agency': ags[0].get('name', '') if ags else '',
                    'source': 'federalregister.gov(API/BIS专项)'
                })
                added += 1
            extra_note = f'；BIS专项(不带term) {added} 条'
        except Exception as e2:
            print(f'  ⚠️ FR BIS专项查询失败(主查询结果仍有效): {str(e2)[:100]}')
            extra_note = '；BIS专项查询失败'
        results.sort(key=lambda x: x.get('date', ''), reverse=True)
        print(f'  FR过滤后: {len(results)} 条（主查询term=China命中总数 {data.get("count", "?")}，保留 {len(results)} 条含程序性过滤；{extra_note}；剔除AD/CVD个别商品程序性文件，保留337终裁/排除令与BIS通用规则）')
        return results
    except Exception as e:
        FETCH_STATS['fail'] += 1
        FETCH_STATS['failed_urls'].append(url[:180])
        print(f'  Federal Register 搜索失败: {e}')
        return []

def gzh_crosscheck_search(last_date):
    """公众号 crosscheck 检索（合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday）
    用公众号名+关键词在 Google News 检索，命中结果仅作分析引用素材，不作事件收录源。

    2026-12-24 修复：旧版把 Google News 按关键词返回的前3条一律标成
    `公众号:{name}`——实测返回的是中华网/国际船舶网/美中報導/solarzoom 等
    其他媒体，LLM 据此写「合规观澜指出…」= 凭空伪造观点、违反 H 节。
    现严格校验 RSS 标题尾部 ` - 来源`，只有来源确为该公众号才保留；
    若真实命中为 0，则明确告知 LLM 无公众号素材，让其规范写「公众号暂无专题」。
    采样条数写入 FETCH_STATS，便于健康度审计。
    """
    gzh_names = ['合规观澜', '贸易夜航', '合规视点', '聆听美讯', 'USA yesterday']
    results = []
    raw_count = 0
    for name in gzh_names:
        for kw in ['出口管制', '制裁', '关税', '反制', '实体清单']:
            q = f'"{name}" {kw}'
            try:
                base = 'https://news.google.com/rss/search'
                params = {'q': q, 'hl': 'zh-CN', 'gl': 'CN', 'ceid': 'CN:zh-Hans'}
                url = base + '?' + urllib.parse.urlencode(params)
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=12) as r:
                    data = r.read().decode('utf-8', errors='ignore')
                FETCH_STATS['ok'] += 1
                items = re.findall(r'<item>(.*?)</item>', data, re.DOTALL)
                for item in items[:8]:
                    raw_count += 1
                    t = re.search(r'<title>(.*?)</title>', item, re.DOTALL)
                    link = re.search(r'<link>(.*?)</link>', item, re.DOTALL)
                    title = _html.unescape(t.group(1).strip()) if t else ''
                    # Google News 标题形如「文章标题 - 来源媒体」；只收来源确为该公众号的条目
                    src_media = title.rsplit(' - ', 1)[1].strip() if ' - ' in title else ''
                    if not src_media or name.lower() not in src_media.lower():
                        continue
                    results.append({
                        'title': title,
                        'url': link.group(1) if link else '',
                        'date': '',
                        'snippet': '',
                        'agency': f'公众号:{name}',
                        'source': f'gzh-crosscheck({name})'
                    })
            except Exception as e:
                FETCH_STATS['fail'] += 1
                FETCH_STATS['failed_urls'].append('news.google.com/rss/search')
                print(f'  公众号crosscheck 抓取失败({name}/{kw}): {str(e)[:60]}')
    # 同一文章可能因多个关键词重复命中
    dedup, seen_t = [], set()
    for r in results:
        k = (r['title'], r['url'])
        if k not in seen_t:
            seen_t.add(k)
            dedup.append(r)
    results = dedup
    print(f'  公众号crosscheck: 原始 {raw_count} 条 → 来源校验后 {len(results)} 条（仅保留确属五个公众号的报道）')
    return results

def _fetch_auto_encode(url, timeout=20):
    """抓取并自动处理 GBK/UTF-8 编码（中方官网多为 GBK），SSL 失败降级不验证"""
    contexts = []
    try:
        import ssl
        contexts.append(ssl.create_default_context())
        contexts.append(ssl._create_unverified_context())  # 部分官网证书链问题
    except Exception:
        pass
    for ctx in contexts:
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                raw = r.read()
            charset = (r.headers.get_content_charset() or '').lower()
            for enc in ([charset] if charset else []) + ['utf-8', 'gb18030']:
                try:
                    text = raw.decode(enc)
                    FETCH_STATS['ok'] += 1
                    return text
                except Exception:
                    continue
            FETCH_STATS['ok'] += 1
            return raw.decode('utf-8', errors='ignore')
        except Exception as e:
            last_err = str(e)[:80]
            if 'certificate' not in last_err.lower() and 'ssl' not in last_err.lower():
                # 非SSL错误直接放弃（404/超时等）
                FETCH_STATS['fail'] += 1
                FETCH_STATS['failed_urls'].append(url)
                print(f'  抓取失败 [{url[:60]}]: {last_err}')
                return ''
    FETCH_STATS['fail'] += 1
    FETCH_STATS['failed_urls'].append(url)
    print(f'  抓取失败 [{url[:60]}]: {last_err}')
    return ''

def mofcom_search(last_date):
    """商务部直抓（反制公告/不可靠实体清单/贸易救济等一手源）
    数据源: ① 首页(承载"政策发布/公告"列表, 条目为 <li><a href="/zwgk/zcfb/art/2026/art_xxx.html">
                标题</a><p>...<i>09-10</i></p></li>)
            ② xwfb 新闻发布栏目
    注: /zwgk/zcfb/index.html 只是栏目壳(仅 1 条导航链接)，公告列表实际挂在首页——
        9/10 漏收"商务部公告2026年第38号(碧根果反倾销调查期限延长)"的根因
    注: 日期必须从页面真实提取(<i>MM-DD</i>)，绝不默认"今天"——9/3事故(答问全标运行当天)
    """
    home = _fetch_auto_encode('http://www.mofcom.gov.cn/')
    news = _fetch_auto_encode('http://www.mofcom.gov.cn/xwfb/index.html')
    if not (home or news):
        print('  商务部: 抓取失败(跳过)')
        return []
    results = []
    seen = set()
    # 仅收涉美条目：本时间线定位为中美博弈，涉日/涉欧等他国案件不收
    # 2026-12-24 修复：旧 US_KW 漏了「中美」——12/24《中美就吉隆坡经贸磋商联合安排延期
    # 达成共识》标题只含「中美」，在 xwfb 新闻通道被整条过滤；另旧版从不解析 xwfb 文章
    # 日期（date 恒为空），即使进了候选也会被 4b0 空日期拦截。现两处一并修复。
    US_KW = ['美国', '美方', '对美', '涉美', '美企', '美产', '中美']
    BAD_KW = ['答记者问', '答问', '例行记者会', '答中外记者', '发表谈话', '发言人谈话']  # 纯表态/同事件谈话稿不另收
    ACT_KW = ['反制', '不可靠实体', '出口管制', '反倾销', '反补贴', '暂停进口', '两用物项',
              '管控名单', '初裁', '终裁', '贸易救济', '关税措施', '立案调查', '公告', '决定', '令',
              # 新闻稿类的实质双边/高层动作（2026-12-24 新增；纯谈话/答问已被 BAD_KW 剔除）
              '达成共识', '延期', '联合安排', '磋商', '会谈', '会晤', '通话', '会见', '访问', '出席', '晚宴', '会议',
              '协议', '协定', '备忘录', '成果']

    # --- A. 首页"政策发布"公告（正式公告/决定，最高价值）---
    for m in re.finditer(r'<li[^>]*>(.*?)</li>', home or '', re.DOTALL):
        blk = m.group(1)
        am = re.search(r'<a[^>]+href="([^"]*?/zwgk/zcfb/art/\d{4}/art_[^"]+\.html)"[^>]*>(.*?)</a>', blk, re.DOTALL)
        if not am:
            continue
        rel = am.group(1)
        url = rel if rel.startswith('http') else 'http://www.mofcom.gov.cn' + rel
        title = re.sub(r'<[^>]+>', '', am.group(2))
        title = re.sub(r'\s+', ' ', title).strip()
        if not title or url in seen or len(title) < 8:
            continue
        if any(k in title for k in BAD_KW):
            continue
        snip = ''
        if not any(k in title for k in US_KW):
            # 9/23修正：标题不含"美国"≠不涉美——公告的涉美内容常只写在正文里。
            # 事故：商务部公告2026年第40号《关于调整〈向特定国家（地区）出口易制毒化学品
            # 管理目录〉的公告》(9/22) 标题无"美国"，正文却明定"向美国、墨西哥、加拿大出口
            # ……应申请许可"，被本条标题级过滤挡掉，漏收。
            # 修正：对疑似出口管制/管制清单/贸易救济类公告，回源抓正文核验涉美后才收。
            CTRL_KW = ['出口管制', '两用物项', '易制毒', '管制名单', '管控名单', '管制清单',
                       '出口许可', '反制', '不可靠实体', '贸易救济', '反倾销', '反补贴',
                       '进口管理', '出口管理', '配额']
            if not any(k in title for k in CTRL_KW):
                continue  # 非涉美案件不收
            body = _strip_html(_fetch_auto_encode(url))
            hit = next((k for k in US_KW if k in body), '')
            if not hit:
                continue  # 正文亦无涉美表述 → 确非涉美，不收
            # 9/23：正文已抓取，顺手截取涉美上下文写入 snippet——
            # 否则下游 LLM 只看到一条不含"美国"的标题，既难判相关性也写不出据实的"分析"
            i = body.find(hit)
            snip = '…' + body[max(0, i - 60): i + 140] + '…'
        if not any(k in title for k in ACT_KW):
            continue
        # 日期：<i>MM-DD</i>（无年份，按 2026 处理）
        dt = re.search(r'<i>\s*(\d{1,2})-(\d{1,2})\s*</i>', blk)
        if not dt:
            print(f'  商务部公告跳过(列表未解析到日期，不臆断): {title[:50]}')
            continue
        date_fmt = f'2026-{int(dt.group(1)):02d}-{int(dt.group(2)):02d}'
        seen.add(url)
        results.append({'title': title, 'url': url, 'date': date_fmt,
                        'snippet': snip, 'agency': '商务部(公告)', 'source': 'mofcom.gov.cn/首页公告(直抓)'})

    # --- B. xwfb 新闻发布栏目（新闻稿/双边磋商成果/高层外交转载，非公告）---
    # 2026-12-24 修复：旧版对所有新闻稿 date 恒为空，main 4b0 对空日期直接拒收，
    # 且 US_KW 不含「中美」→ 12/24《中美就吉隆坡经贸磋商联合安排延期达成共识》
    # 与 12/16《习近平出席美国总统特朗普举行的晚宴》等新闻稿全部抓不到。
    # 现对通过预筛的新闻稿回源抓正文，从 <meta name="PubDate"> 等提取真实发布日期；
    # 提取不到日期的候选直接丢弃（E17：宁可漏收不可臆断为运行日）。
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>([^<]{10,120})</a>', news or ''):
        url, title = m.group(1), re.sub(r'\s+', ' ', m.group(2)).strip()
        if not title or url in seen or len(title) < 10:
            continue
        if 'article' not in url and 'index' in url:
            continue
        if not url.startswith('http'):
            url = 'http://www.mofcom.gov.cn' + (url if url.startswith('/') else '/' + url)
        if any(k in title for k in BAD_KW):
            continue  # 纯表态，不收录
        if not any(k in title for k in US_KW):
            continue
        if not any(k in title for k in ACT_KW):
            continue
        seen.add(url)
        page = _fetch_auto_encode(url) if 'mofcom.gov.cn' in url else fetch_url(url)
        date_fmt = ''
        plain = ''
        if page:
            md = re.search(r'name=["\']?PubDate["\']?\s+content=["\']?(\d{4}-\d{2}-\d{2})', page, re.I)
            if not md:
                md = re.search(r'content=["\']?(\d{4}-\d{2}-\d{2})[^"\']*["\']?[^>]*name=["\']?PubDate', page, re.I)
            if md:
                date_fmt = md.group(1)
            else:
                plain = _strip_html(page)
                m2 = re.search(r'(20\d{2})年(\d{1,2})月(\d{1,2})日', plain)
                m3 = re.search(r'(20\d{2}-\d{2}-\d{2})\s+\d{1,2}:\d{2}', plain)
                if m2:
                    date_fmt = f'{m2.group(1)}-{int(m2.group(2)):02d}-{int(m2.group(3)):02d}'
                elif m3:
                    date_fmt = m3.group(1)
            if not plain:
                plain = _strip_html(page)
        if not date_fmt:
            print(f'  商务部新闻跳过(正文未提取到发布日期，不臆断): {title[:55]}')
            continue
        if date_fmt < last_date:
            continue
        # snippet 取正文开头（去除导航后通常含导语/关键事实），供 LLM 判断是否实质双边动作
        snippet = plain[:900]
        results.append({'title': title, 'url': url, 'date': date_fmt,
                        'snippet': snippet, 'agency': '商务部(新闻发布)', 'source': 'mofcom.gov.cn/xwfb(直抓+正文日期)'})

    # 仅保留 last_date 之后（所有候选均须有真实解析日期）
    kept = [r for r in results if r.get('date') and r['date'] >= last_date]
    print(f'  商务部公告/新闻: {len(results)} 条候选 → last_date后 {len(kept)} 条')
    return kept[:20]

def mfa_search(last_date):
    """外交部发言人答记者问/例行记者会页直抓
    9/3修正: fyrbt 栏目本质是表态渠道(例行记者会/答记者问)，不作为事件候选源。
    仅当标题含实质性动作宣布(反制/列入/实施/暂停/启动)才保留；纯表态全部剔除。"""
    html = _fetch_auto_encode('https://www.mfa.gov.cn/web/wjdt_674879/fyrbt_674889/')
    if not html:
        print('  外交部: 抓取失败(跳过)')
        return []
    results = []
    seen = set()
    # 正文条目: <li><a href="./202608/t2026xxxx.shtml" target="_blank">2026年8月X日外交部发言人...答记者问（2026-08-XX）</a>
    for m in re.finditer(r'<a href="\./(20260?\d/t\d+_\d+\.shtml)"[^>]*>(2026年[^<]{5,100})</a>', html):
        url = 'https://www.mfa.gov.cn/web/wjdt_674879/fyrbt_674889/' + m.group(1)
        title = m.group(2).strip()
        title = re.sub(r'\s+', ' ', title)
        # 例行记者会/答记者问 = 纯表态渠道，非实质动作 → 剔除（9/3事故修正）
        if any(k in title for k in ['例行记者会', '答记者问', '答问', '记者会']):
            continue
        # 从标题提取日期 2026年8月17日
        dm = re.search(r'2026年(\d+)月(\d+)日', title)
        date_fmt = ''
        if dm:
            date_fmt = f'2026-{int(dm.group(1)):02d}-{int(dm.group(2)):02d}'
        if not date_fmt or date_fmt < last_date:
            continue
        if url in seen:
            continue
        seen.add(url)
        results.append({'title': title, 'url': url, 'date': date_fmt,
                       'snippet': '', 'agency': '外交部', 'source': 'mfa.gov.cn(直抓)'})
    print(f'  外交部发言人: {len(results)} 条候选 (last_date={last_date} 后)')
    return results[:20]


def mfa_zyxw_search(last_date):
    """外交部「重要新闻」栏目直抓——元首/高层涉美外交（一轨对话）一手源
    10/8新增（重大盲区修复）：白宫 statements-releases 栏目只承载行政令/公告/
    法案签署/总统致辞，**元首会晤类通稿不在其中**（美方未就习近平访美发布声明），
    而外交部「重要新闻」完整承载元首会谈/访问/通话通稿。此前该通道完全缺失，
    导致 2026-09-23~25 习近平对美国国事访问（含白宫元首会谈、八点成果共识，
    属时间线"一轨对话"最高价值事件）在 9/24—10/7 约 42 轮自动检索中零命中，
    最终须人工补录。
    注：元首会谈/访问/通话属**实质外交动作**，不受 E15「表态类不收录」约束
    （E15 针对的是"答记者问/例行记者会/发言人回应"等口头表态）。
    条目形态: <a href="./202609/t20260925_12031134.shtml">标题（2026-09-25）</a>
    """
    html = _fetch_auto_encode('https://www.mfa.gov.cn/web/zyxw/')
    if not html:
        print('  外交部重要新闻(zyxw): 抓取失败(跳过)')
        return []
    results = []
    seen = set()
    HEAD_KW = ['习近平', '李强', '韩正', '王毅', '何立峰', '丁薛祥', '赵乐际']
    US_KW = ['美国', '中美', '特朗普', '美方']
    ACT_KW = ['会谈', '会晤', '通话', '访问', '会见', '磋商', '茶叙', '国宴',
              '欢迎仪式', '成果共识', '联合声明']
    for m in re.finditer(r'<a[^>]+href="\./(2026\d\d/t\d+_\d+\.shtml)"[^>]*>([^<]{6,140})</a>', html):
        rel, raw = m.group(1), m.group(2)
        title = re.sub(r'\s+', ' ', raw).strip()
        url = 'https://www.mfa.gov.cn/web/zyxw/' + rel
        if url in seen:
            continue
        # 日期：标题末尾的（2026-MM-DD）
        dm = re.search(r'（(2026-\d{2}-\d{2})）', title)
        if not dm:
            continue
        date_fmt = dm.group(1)
        if date_fmt < last_date:
            continue
        clean = re.sub(r'（2026-\d{2}-\d{2}）\s*$', '', title).strip()
        # 元首/高层外交 + 涉美 + 实质动作（三条件）
        if not any(k in clean for k in HEAD_KW):
            continue
        if not any(k in clean for k in US_KW):
            continue
        if not any(k in clean for k in ACT_KW):
            continue
        seen.add(url)
        results.append({'title': clean, 'url': url, 'date': date_fmt,
                        'snippet': '', 'agency': '外交部重要新闻',
                        'source': 'mfa.gov.cn/web/zyxw(直抓)',
                        'kind': 'dialog'})
    print(f'  外交部重要新闻(zyxw): {len(results)} 条元首/高层涉美外交候选 (last_date={last_date} 后)')
    return results[:15]

# ========== 2b. 公众号反查（reverse check） ==========
def reverse_check_leads(reverse_leads, last_date):
    """依据公众号 reverse_leads 的 keywords 反向在官方源核实
    命中官方条目才返回（作为补录候选）；公众号本身不能作为收录依据"""
    if not reverse_leads:
        return []
    # 泛词不作为反查匹配依据：防止 "Iran"/"sanctions"/"OFAC" 等通用词命中无关文件
    # （9/10 实测: 线索含关键词 Iran 时误命中 FR Doc 2026-18461「Iranian Transactions and
    #  Sanctions Regulations」——该规则实为伊朗民航许可停用，与中国无关）
    GENERIC_KW = {'iran', 'iranian', 'sanction', 'sanctions', 'designation', 'designations',
                  'ofac', 'china', 'chinese', 'export', 'control', 'controls', 'tariff',
                  'tariffs', 'rule', 'notice', 'order', 'entity', 'entities', 'list',
                  'regulation', 'regulations', 'review', 'action', 'sdn', 'treasury',
                  'commerce', 'department', 'trade', 'import', 'measure', 'measures'}

    def _specific(kws):
        """只保留有区分度的特征词（剔除泛词与短词）"""
        return [k for k in kws if len(k) > 3 and k.lower().strip() not in GENERIC_KW]

    found = []
    print(f'--- 公众号反查: {len(reverse_leads)} 条线索 ---')
    for lead in reverse_leads[:5]:
        keywords = lead.get('keywords') or []
        title_hint = lead.get('动作摘要', '')[:40]
        if not keywords:
            continue
        spec_keywords = _specific(keywords)
        if not spec_keywords:
            print(f'  ⏭ 线索关键词均过于泛化, 无法反查: {title_hint}')
            continue
        hit = None
        # 1) FR API 关键词搜索（美方动作主通道）
        for kw in keywords[:3]:
            try:
                url = 'https://www.federalregister.gov/api/v1/documents.json?' + urllib.parse.urlencode({
                    'conditions[term]': kw,
                    'conditions[publication_date][gte]': last_date,
                    'per_page': 5,
                    'order': 'newest'
                })
                req = urllib.request.Request(url, headers={'User-Agent': 'timeline-agent/1.0'})
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.loads(r.read().decode())
                for doc in data.get('results', [])[:3]:
                    title = doc.get('title', '')
                    if any(k.lower() in title.lower() for k in spec_keywords):
                        hit = {
                            'title': title,
                            'url': doc.get('html_url', ''),
                            'date': doc.get('publication_date', ''),
                            'snippet': (doc.get('abstract') or '')[:200],
                            'agency': 'Federal Register(反查命中)',
                            'source': 'federalregister.gov(公众号反查)',
                            'reverse_hint': title_hint
                        }
                        break
                if hit:
                    break
            except Exception as e:
                print(f'    反查FR失败({kw}): {str(e)[:60]}')
        # 2) OFAC recent-actions 反查（9/10补盲；2026-12-24 修复：改用 index.json + E22 snippet，
        #    不再解析已失效的静态 HTML 锚点）
        if not hit and any(k in title_hint for k in ['制裁', 'SDN', 'OFAC', '财政部', '列入清单', 'sanction', '实体', '船舶']):
            try:
                for o in ofac_search(last_date):
                    snip = o.get('snippet') or ''
                    # 必须确有涉华/涉港/涉澳证据，不能把「大陆=无、港澳=无」的空壳当命中
                    cn_hit = bool(re.search(r'中国大陆地域词=(?!无)', snip)) or any(
                        x in snip for x in ['Hong Kong=有', 'Macao=有', '中文名:', '中国籍个人:'])
                    blob = ((o.get('title') or '') + ' ' + snip).lower()
                    kw_hit = any(k.lower() in blob for k in spec_keywords)
                    if cn_hit and kw_hit:
                        hit = {'title': f"{o.get('title', '')}（涉华/涉港实体）", 'url': o['url'], 'date': o['date'],
                               'snippet': snip[:1200], 'agency': '美国财政部OFAC(反查命中)',
                               'source': 'ofac.treasury.gov(公众号反查/index.json)', 'reverse_hint': title_hint}
                        break
            except Exception as e:
                print(f'    反查OFAC失败: {str(e)[:60]}')
        # 3) 白宫 actions 关键词匹配
        if not hit and any(k in title_hint for k in ['公告', '关税', 'proclamation', 'tariff', '行政令', 'executive']):
            try:
                wh_html = fetch_url('https://www.whitehouse.gov/presidential-actions/')
                if wh_html:
                    for li in re.findall(r'<li[^>]*data-wp-key[^>]*>(.*?)</li>', wh_html, re.DOTALL):
                        am = re.search(r'<h[234][^>]*>\s*<a href="(https://www\.whitehouse\.gov/presidential-actions/[^"]+)"[^>]*>(.*?)</a>', li, re.DOTALL)
                        if not am:
                            continue
                        t = re.sub(r'<[^>]+>', '', am.group(2)).strip()
                        tl = t.lower()
                        if any(k.lower() in tl for k in spec_keywords):
                            hit = {'title': t, 'url': am.group(1), 'date': '',
                                   'snippet': '', 'agency': '白宫(反查命中)',
                                   'source': 'whitehouse.gov(公众号反查)', 'reverse_hint': title_hint}
                            break
            except Exception:
                pass
        if hit:
            print(f'  ✅ 反查命中: {hit["title"][:60]} (线索: {title_hint})')
            found.append(hit)
        else:
            print(f'  ⏭ 反查无官方命中, 不收录: {title_hint}')
    return found

# ========== 3. DeepSeek 核实+结构化 ==========
def deepseek_verify(search_results, last_date, methodology, existing_events=None, gzh_material=None):
    """用 DeepSeek V3 核实搜索结果并输出结构化事件
    gzh_material: 公众号(合规观澜等5个)检索素材，仅作"分析"字段引用参考，不决定是否收录"""
    # 2026-12-24 修复：DeepSeek 调用失败必须显式上抛（_ok=False），由 main() 终止本轮并保持
    # last_date 不变。旧版异常被吞成 {'new_events': []}，main 继续提交 "no new events"，
    # 造成 Actions 全绿、状态却前进、事件静默丢失的「假健康」。
    if not DEEPSEEK_API_KEY:
        print('  ❌ DeepSeek API Key 未配置（DEEPSEEK_API_KEY 为空）')
        return {'new_events': [], 'reverse_leads': [], 'summary': 'API错误: DEEPSEEK_API_KEY 未配置', 'new_count': 0,
                '_ok': False, '_error': 'DEEPSEEK_API_KEY missing'}

    # 构建 prompt
    results_text = '\n'.join([
        f"[{i+1}] {r.get('title','')}\n    URL: {r.get('url','')}\n    日期: {r.get('date','')}\n    摘要: {r.get('snippet','')}\n    来源: {r.get('agency','')}\n    信源类型: {r.get('source','')}"
        for i, r in enumerate(search_results)
    ])
    
    # 已收录事件摘要（用于跨轮次语义查重）
    existing_text = ''
    if existing_events:
        existing_text = '\n'.join([
            f"- [{e.get('date','')}] ({e.get('type','')}) {e.get('agency','')}: {e.get('brief','')[:90]}"
            for e in existing_events[-25:]  # 只给最近25条，省token
        ])

    # 公众号素材（分析引用用）
    gzh_text = ''
    if gzh_material:
        gzh_text = '\n'.join([
            f"- {r.get('agency','')}: {r.get('title','')[:80]}"
            for r in gzh_material[:20]
        ])
    
    # 2026-12-24 修复：旧版 methodology[:3500] 只送入文档前3500字符，而 E 节（全部核实/
    # 过滤硬规则 E1–E23）从约4538字符起 → LLM 从未看到 E 节，导致 EPDM 被误当 sunset 剔除等。
    # 现送入完整方法论（当前约1.56万字符；DeepSeek 上下文足够）。如未来文档过长，至少保证 E 节完整。
    system_prompt = f"""你是中美出口管制博弈时间线的自动更新助手。严格按以下规则工作：

{methodology}

## 输出格式
返回 JSON 对象，格式如下：
{{
  "new_events": [
    {{
      "date": "YYYY-MM-DD",
      "type": "us" 或 "cn" 或 "dialog",
      "cat": "bis/fcc/ofac/dod/dhs/ustr/mofcom/other-cn/trade/337/贸易救济",
      "agency": "机构名",
      "badge": "us" 或 "cn",
      "brief": "时间线一行简述(30字内)",
      "依据": "基于xx规章/清单/调查",
      "行动": "采取xx行动(详细描述)",
      "分析": "逐条AI分析(为何用/逻辑/意义)——必须引用合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday至少一个",
      "原文": "原文引用",
      "来源": "来源",
      "url": "来源URL",
      "_src_hint": "该候选来自哪个检索通道(whitehouse/ofac/fr/itc/mofcom/mfa/gzh/reverse)，用于下游日期校验"
    }}
  ],
  "reverse_leads": [
    {{
      "title": "公众号报道标题",
      "动作摘要": "公众号描述的已落地动作(制裁/反制/关税等)",
      "gzh": "报道公众号名",
      "推测机构": "如 OFAC/BIS/白宫/商务部/外交部",
      "推测日期": "YYYY-MM-DD(如可判断)",
      "keywords": ["英文检索词", "中文检索词"]  
    }}
  ],
  "summary": "本轮检索总结",
  "new_count": 0
}}

reverse_leads 规则：从"公众号检索素材"中识别**公众号明确报道已落地(非吹风)、但本轮候选官方动作中未见对应条目**的新动作线索（最多5条）。每条给2-4个检索词用于反向在官方源核实。若全部对应已有候选/已收录，返回空数组。

## 核实规则（硬性）
0. **候选来源说明**：候选已改为**官方源直抓**（白宫 presidential-actions / OFAC recent-actions / Federal Register / ITC / 商务部 / 外交部官网），信源类型标注在每条"信源类型"字段，默认可信度高。你的任务是**核实该官方动作是否确为对华相关新动作 + 提取结构化字段**，而非再判断来源网站可信度。
0b. **日期准确性（硬性·最高优先级·9/4事故修正）★★★**：事件的 date 必须是**动作真实发布日期**（从候选信息中提取：FR Doc publication_date / OFAC 公告日期 / 白宫 time 标签 / 标题内嵌日期等）。候选 date 为空或无法确定真实发布日期时，**必须返回空字符串 "" 而不是臆断为今天**——宁可漏收，不可把历史动作错标到运行当天。9/3 事故：商务部多条答记者问（实际发布日各异，多为 8 月下旬）被全部标成 9/3（运行日），严重错误。若 date 为空且无法从 URL/正文确定，将该条放入 summary 说明"日期无法确认已跳过"，不要输出到 new_events。
1. 只收录 last_date({last_date}) 之后发布的新正式动作
2. 放风/草案/独家消息一律不收
3. 年份三重验证：URL年份/正文日期/事件上下文，剔除2025年及更早旧闻
4. **个别商品AD/CVD不收（硬性·9/7强化）★★★**：时间线**不收"个别具体商品"的美方贸易救济个案裁定**——反倾销/反补贴的立案、初裁、延期、终裁、行政复审、**日落复审(全部剔除)**、反规避调查、令延续/继续有效通知；ITC双反产业损害裁定；USTR 301产品排除项修订。仅当商品构成**系统性政策信号**(多晶硅232行业关税/整类设备管制)才收。**保留**: ITC 337终裁/排除令/禁止令(知识产权整体排除工具)；中方对美发起的中方贸易救济(如碧根果反倾销初裁,属中方反制)。9/7事故: FR自动轮次误收钢格板/烷基磷酸酯/胆碱盐/薄壁矩形管/手推车/Tris/301排除项/铝容器共9条个别商品裁定,全部删除。
5. 不补录前序遗漏，只收 last_date 之后的新动作
6. 分析部分必须引用合规观澜、贸易夜航、合规视点、聆听美讯、USA yesterday 至少一个公众号（若暂无专题则标注"公众号暂无专题，分析综合其他权威源"）
7. **主体识别**：必须明确涉及中国政府/企业/实体，或美方明确针对中国；泛指"外国"的总统公告（如232/电力行政令）虽未点名中国但影响中国也收录，需在分析中说明影响路径
8. **公众号 crosscheck**：每条事件应在合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday 中至少 crosscheck 1 个，确认该公众号有同步报道或分析；若5个公众号均无任何提及，标注"公众号暂无专题"并在分析中说明信息源局限
9. **跨轮次语义查重（硬性·最高优先级）★★★**：以下"已收录事件清单"是时间线中已有的事件。候选若与清单中任何一条属同一事件——同一诉讼/同一公告/同一制裁行动，仅因不同媒体转载或报道日期差1-2天——**一律判定为重复，不收**。判定标准：主体机构+行动对象+事件类型相同，且brief/标题语义近似（如"长鑫起诉国防部"各媒体转载、同一232公告的不同报道、同一英伟达白名单事件）。重复是时间线最严重缺陷，宁可漏收不可重收。
10. **吹风词硬性拦截（硬性）★★★**：候选标题/内容若含以下"未落地"信号词——weighs/mulls/considers/reportedly/said to be preparing/计划/考虑/酝酿/拟/网传/知情人士/正在研究/可能征收/或对——且**无官方正式公告**（白宫 proclamation/FR Doc/行政令/正式新闻稿）确认已签署生效，**一律不收**。白宫官员回应"除非正式宣布否则视为猜测"的消息尤其不收。判据：必须已发生（signed/filed/issued/finalized/listed），而非"正在考虑"。
11. **解读/评论类文章不得作为事件源（硬性）★★★**：来源为**律所分析、行业研究机构、咨询公司博客**的文章，若其正文是在解读/回顾已发生动作（引用旧日期/旧命令编号作为背景），**即使文章新发布也不收**——这类文章是二手评论，不是官方新动作。9/2 事故：律所文章把8/24 OFAC经济驱逐重述为"启动Operation Economic Outcast扩大次级制裁"、行业机构把8/26行政令重述为"限制BESS进口"，均判重复剔除。
12. **"回顾旧动作"识别（硬性）★★**：候选若正文明确引用 last_date 之前的动作日期（如"8月13日公告""8月24日制裁""8月26日行政令"）或既有命令编号（第14421号/FR Doc 2026-xxx），且其"新意"仅是解读、预测后续影响——**不收为新事件**，判为旧事件解读。只有官方正式发布的新动作（新FR Doc/新名单/新命令/新公告）才收。
13. **白宫/OFAC直抓条目筛选**：白宫 presidential-actions 列表含大量无关条目（纪念日、太空学院等），**仅收录涉华/涉贸易/涉技术管制的条目**（proclamation/行政令/备忘录中涉及 China/tariff/sanction/export/semiconductor/entity/232/301/紧急状态限制等），无关条目剔除。OFAC recent-actions 同理仅收涉中国主体或伊朗次级制裁牵连中企的条目。
14. **中方"表态类"不收录（硬性·9/3事故新增）★★★**：中方**答记者问、例行记者会、发言人表态、使馆回应**等口头表态**不作为独立事件收录**——它们不是实质反制手段，只是对已发生动作（多为已收录的美方动作）的回应。判据：行动字段若仅含"表示不满/坚决反对/将采取必要措施/回应关切"等措辞、无任何**新**实质性措施（新列清单/新出口管制/新调查/新暂停进口），**一律不收**。时间线中方侧只收实质动作本身（"将X列入不可靠实体清单""对X启动反倾销调查"），且该动作已在公告/命令/调查通知正式落地，而非仅在记者会上宣布意向。9/3 事故：商务部答记者问3类+外交部例行记者会1类共6条表态被误收，全部删除。
15. **商务部/外交部直抓条目筛选**：商务部 xwfb/zcfb 与外交部 fyrbt 列表页大量是**答记者问/例行记者会**条目，默认**不收为事件**；仅当标题/正文表明发布了**新的实质动作**（新公告/新令/新清单/新调查/新暂停进口/新管制）才收该动作。外交部例行记者会涉美内容复杂，纯回应表态一律不收，仅在宣布新的实质反制措施时收录该措施。
"""

    user_prompt = f"""今天是{TODAY}。last_date={last_date}。

以下是候选官方动作（{len(search_results)}条），请核实并输出结构化事件：

{results_text}

请严格按规则筛选，只输出确认有效的 2026 年新正式动作。如果全部不符合，返回空数组。"""

    if existing_events:
        user_prompt += f"""

## 时间线已收录事件（近25条，用于跨轮次查重，严禁重复收录）
{existing_text}

请逐条比对：若上面的候选与这些已收录事件属同一事件（同诉讼/同公告/同制裁，仅媒体或日期不同），必须判为重复剔除。"""

    if gzh_text:
        user_prompt += f"""

## 公众号检索素材（合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday）
以下为本轮公众号名检索命中。公众号素材有**双重作用**：
1. **分析引用**：判断某公众号是否有相关专题，供"分析"字段引用（不影响收录）
2. **反查线索（重要）**：若某公众号**明确报道了一个已落地的制裁/反制裁动作**（已签署/已列入/已生效，非吹风非评论），但上面的候选官方动作里**看不到对应条目**——说明该动作可能被官方源直抓遗漏，请填入 reverse_leads，给出检索词供反向核实。

{gzh_text}"""
    else:
        user_prompt += """

## 公众号检索素材
本轮经来源账号校验后，无真实公众号素材可用。所有事件「分析」字段必须写「公众号暂无专题，分析综合其他权威源」并只作基于官方事实的分析；严禁编造或把其他媒体观点写成合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday 的观点；reverse_leads 返回空数组。"""

    # 调用 DeepSeek API
    url = 'https://api.deepseek.com/chat/completions'
    payload = json.dumps({
        'model': 'deepseek-chat',
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt}
        ],
        'temperature': 0.1,
        'max_tokens': 4000
    }).encode()
    req = urllib.request.Request(url, data=payload, headers={
        'Authorization': f'Bearer {DEEPSEEK_API_KEY}',
        'Content-Type': 'application/json'
    })
    
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
        content = data['choices'][0]['message']['content']
        # 提取 JSON
        json_match = re.search(r'\{[\s\S]*\}', content)
        if json_match:
            parsed = json.loads(json_match.group())
            if not isinstance(parsed, dict):
                raise ValueError('DeepSeek 返回的 JSON 不是对象')
            parsed['_ok'] = True
            return parsed
        print('  DeepSeek 返回非JSON格式')
        return {'new_events': [], 'summary': content[:200], 'new_count': 0, '_ok': False, '_error': 'non-JSON response'}
    except Exception as e:
        print(f'  DeepSeek API 调用失败: {e}')
        return {'new_events': [], 'summary': f'API错误: {e}', 'new_count': 0, '_ok': False, '_error': str(e)}

# ========== 4. HTML 追加 ==========
def get_github_file(path):
    encoded = urllib.parse.quote(path, safe='/')
    url = f'https://api.github.com/repos/{REPO}/contents/{encoded}'
    req = urllib.request.Request(url, headers={
        'Authorization': f'token {GITHUB_TOKEN}',
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'timeline-agent'
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode())
    return data

def put_github_file(path, content, sha, message):
    encoded = urllib.parse.quote(path, safe='/')
    url = f'https://api.github.com/repos/{REPO}/contents/{encoded}'
    b64 = base64.b64encode(content.encode('utf-8')).decode()
    payload = json.dumps({
        'message': message,
        'content': b64,
        'sha': sha
    }).encode()
    req = urllib.request.Request(url, method='PUT', data=payload, headers={
        'Authorization': f'token {GITHUB_TOKEN}',
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json',
        'User-Agent': 'timeline-agent'
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status

def trigger_pages_build():
    """主动触发 GitHub Pages 重建。
    9/23新增：改用内置 GITHUB_TOKEN 后必须显式调用——GitHub 限制"由 GITHUB_TOKEN
    产生的 push 不会创建新的 workflow run"，因此内置令牌推送的 commit 不会自动触发
    Pages 构建（本仓库 Pages 为 legacy 分支部署），不补这一刀线上页面就不会更新。"""
    url = f'https://api.github.com/repos/{REPO}/pages/builds'
    req = urllib.request.Request(url, method='POST', data=b'{}', headers={
        'Authorization': f'token {GITHUB_TOKEN}',
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json',
        'User-Agent': 'timeline-agent'
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            print(f'  Pages 重建已触发 (HTTP {r.status})')
            return True
    except Exception as e:
        print(f'  Pages 重建触发失败(内容已推送，可稍后手动重建): {str(e)[:120]}')
        return False

def append_events(html_content, new_events):
    """在 EVENTS 数组末尾追加新事件"""
    # 构建 JS 对象字符串
    events_js = ''
    for e in new_events:
        events_js += ',\n\n' + json.dumps(e, ensure_ascii=False)
    
    # 在 ];\n\nconst MONTH= 前追加
    anchor = '];\n\nconst MONTH='
    if anchor not in html_content:
        # 尝试其他锚点
        anchor = '];'
        # 找最后一个 ];
        last_semicolon = html_content.rfind('];')
        if last_semicolon == -1:
            print('  ERROR: 找不到 EVENTS 数组结尾锚点 ];')
            return html_content
        events_js += '\n];'
        return html_content[:last_semicolon] + events_js + html_content[last_semicolon+2:]
    
    events_js += '\n];\n\nconst MONTH='
    html_content = html_content.replace(anchor, events_js, 1)  # 只替换第一个
    return html_content

def count_events(html_content):
    """从 HTML 的 EVENTS 数组直接统计 (日期节点数, 事件总数)
    9/11修正: 必须兼容两种日期写法 date:"..." 与 "date": "..."（曾漏算4条导致计数错乱）；
    且一律以 HTML 实际内容为准，不依赖 state.json 的累加值（曾因手工补录未同步 state
    导致自动轮次用旧计数覆盖正确计数）"""
    start = html_content.find('const EVENTS')
    if start < 0:
        return 0, 0
    end = html_content.find('\n];', start)
    body = html_content[start:end if end > 0 else len(html_content)]
    d1 = re.findall(r'date:"(20\d\d-\d\d-\d\d)"', body)
    d2 = re.findall(r'"date":\s*"(20\d\d-\d\d-\d\d)"', body)
    all_dates = d1 + d2
    return len(set(all_dates)), len(all_dates)


def count_dialogs(html_content):
    """从 EVENTS 数组统计「一轨对话」(type=dialog) 条数。

    10/8修正：**必须兼容 `type:"dialog"` 与 `"type": "dialog"` 两种写法**——
    与 count_events 的日期字段是同一类陷阱（见 E17 教训）。实测 index.html 中
    4 条 dialog 里 2 条用无引号键、2 条用带引号键，只写一种正则会漏算一半
    （曾因此把 scrollbar 的"一轨对话"从硬编码 3 改成了错误的 2）。
    """
    start = html_content.find('const EVENTS')
    if start < 0:
        return 0
    end = html_content.find('\n];', start)
    body = html_content[start:end if end > 0 else len(html_content)]
    forms = [r'type\s*:\s*"dialog"', r'"type"\s*:\s*"dialog"',
             r"type\s*:\s*'dialog'", r"'type'\s*:\s*'dialog'"]
    return sum(len(re.findall(p, body)) for p in forms)


def update_scrollbar(html_content, nodes, actions):
    """更新 scrollbar-hint 计数"""
    # 10/8修正：一轨对话数原为硬编码 3，与实际 dialog 事件数脱节。
    # 改为从 EVENTS 动态统计（兼容两种引号/键写法，见 count_dialogs）。
    dialogs = count_dialogs(html_content)
    # 匹配 <b>数字</b> 个日期节点
    html_content = re.sub(
        r'共 <b>\d+</b> 个日期节点.*?<b>\d+</b> 项动作[^<]*',
        f'共 <b>{nodes}</b> 个日期节点 · <b>{dialogs}</b> 场一轨对话 · <b>{actions}</b> 项动作（美方个别商品AD/CVD立案·初裁·延期·日落复审·反规避·令延续不收；ITC仅收337终裁/排除令；中方对美贸易救济收录；不收吹风表态）· 数据截至 {TODAY_CN}',
        html_content
    )
    # 更新 header range
    html_content = re.sub(
        r'时间范围：<b>[^<]+</b>.*?数据截至[^<]*',
        f'时间范围：<b>2026年5月13日 — {TODAY_CN}</b>　·　数据截至 {TODAY_CN}',
        html_content
    )
    return html_content

# ========== 5. 主流程 ==========
CORE_CHANNELS = ['whitehouse', 'whitehouse_bills', 'ofac', 'federal_register', 'mofcom']
AUX_CHANNELS = ['itc', 'mfa', 'mfa_zyxw', 'gzh']


def _run_channel(name, fn, last_date):
    """执行单通道并记录候选数/抓取成功失败/耗时；异常不吞，记入 CHANNEL_HEALTH。"""
    b_ok, b_fail = FETCH_STATS['ok'], FETCH_STATS['fail']
    t0 = time.time()
    err = ''
    try:
        res = fn(last_date) or []
    except Exception as e:
        res = []
        err = f'{type(e).__name__}: {str(e)[:140]}'
        print(f'  ❌ 通道异常 {name}: {err}')
    h = {'count': len(res), 'fetch_ok': FETCH_STATS['ok'] - b_ok,
         'fetch_fail': FETCH_STATS['fail'] - b_fail, 'seconds': round(time.time() - t0, 1),
         'error': err, 'degraded': (FETCH_STATS['ok'] - b_ok) == 0 and ((FETCH_STATS['fail'] - b_fail) > 0 or bool(err))}
    CHANNEL_HEALTH[name] = h
    print(f'  [health] {name}: candidates={h["count"]}, fetch_ok={h["fetch_ok"]}, fetch_fail={h["fetch_fail"]}, {h["seconds"]}s' + (f', error={err}' if err else ''))
    return res


def _select_verify_input(official_results, budget=45):
    """按通道轮询取候选，避免旧版 official_results[:35] 因排在前面的通道（如 FR/OFAC）
    在繁忙窗口占满额度，把排在后面的商务部/外交部候选整段截掉（12/19 商务部公告曾因此风险）。"""
    order = ['whitehouse', 'whitehouse_bills', 'ofac', 'mofcom', 'mfa_zyxw', 'mfa', 'federal_register', 'itc']
    buckets = {}
    for r in official_results:
        buckets.setdefault(r.get('_channel', 'other'), []).append(r)
    for k in buckets:
        if k not in order:
            order.append(k)
    out = []
    idx = {k: 0 for k in order}
    while len(out) < budget:
        progressed = False
        for k in order:
            lst = buckets.get(k, [])
            if idx[k] < len(lst):
                out.append(lst[idx[k]])
                idx[k] += 1
                progressed = True
                if len(out) >= budget:
                    break
        if not progressed:
            break
    return out


def main():
    print(f'=== 中美出口管制时间线自动更新 ({TODAY}) ===')
    
    # 1. 读 state
    state = read_state()
    last_date = state.get('last_date', '2026-08-19')
    date_nodes = state.get('date_nodes', 32)
    action_count = state.get('action_count', 56)
    print(f'last_date={last_date}, nodes={date_nodes}, actions={action_count}')
    
    # 2. 读方法论（9/23新增：令牌失效时给出明确诊断，而不是只抛 401 堆栈——
    #    此前 TIMELINE_GITHUB_TOKEN 失效导致连续 11 轮静默失败）
    try:
        methodology_file = get_github_file('检索逻辑与方法论.md')
    except urllib.error.HTTPError as e:
        if e.code == 401:
            print('❌ 致命错误：GITHUB_TOKEN 无效 (HTTP 401 Unauthorized)')
            print('   排查：workflow 是否已设 permissions: contents: write；')
            print('   或仓库 Settings → Secrets → TIMELINE_GITHUB_TOKEN 是否已过期/吊销。')
        else:
            print(f'❌ 致命错误：读取方法论文档失败 HTTP {e.code}')
        raise SystemExit(1)
    methodology = base64.b64decode(methodology_file['content']).decode('utf-8')
    print(f'方法论长度: {len(methodology)} chars')
    
    # 3. 检索（信息源直抓：官方源为收录依据，公众号为分析素材）
    all_results = []

    # 3a. 美方官方源直抓（信源即检索对象，源头权威无需过滤）
    print('--- 美方官方源直抓 ---')
    wh = _run_channel('whitehouse', whitehouse_search, last_date)
    all_results.extend(wh)
    wb = _run_channel('whitehouse_bills', whitehouse_bills_search, last_date)   # 9/23新增：法案签署通道（H.R. 5334 漏收修正）
    all_results.extend(wb)
    of = _run_channel('ofac', ofac_search, last_date)
    all_results.extend(of)
    it = _run_channel('itc', itc_search, last_date)
    all_results.extend(it)

    # 3b. Federal Register API（官方源 API 保留）
    print('--- Federal Register API ---')
    fr_results = _run_channel('federal_register', federal_register_search, last_date)
    all_results.extend(fr_results)
    print(f'  Federal Register → {len(fr_results)} 条')

    # 3c. 中方官方源检索：商务部/外交部官网公告页直抓（可访问时）
    print('--- 中方官方源直抓 ---')
    mof = _run_channel('mofcom', mofcom_search, last_date)
    all_results.extend(mof)
    mfa_r = _run_channel('mfa', mfa_search, last_date)
    all_results.extend(mfa_r)
    # 10/8新增：外交部「重要新闻」= 元首/高层涉美外交（一轨对话）通道
    # 事故：9/23-25 习近平访美全程无通道，42 轮零命中，须人工补录
    mfa_z = _run_channel('mfa_zyxw', mfa_zyxw_search, last_date)
    all_results.extend(mfa_z)

    # 3d. 公众号 crosscheck 检索（5个公众号：合规观澜/贸易夜航/合规视点/聆听美讯/USA yesterday）
    #     结果标记 source=gzh-*，只作分析引用素材，不作事件收录源
    print('--- 公众号 crosscheck 检索 ---')
    gzh_results = _run_channel('gzh', gzh_crosscheck_search, last_date)
    all_results.extend(gzh_results)

    # 3e. 健康门控（2026-12-24 修复）：核心通道全部失败时不得继续，更不得推进 last_date。
    #     ITC 403 已知且由 FR 覆盖，mfa 403 属外部反爬（记降级告警，但暂不阻断），gzh 只作素材。
    unhealthy = [n for n in CORE_CHANNELS if CHANNEL_HEALTH.get(n, {}).get('degraded')]
    if unhealthy:
        print('❌ 核心官方通道抓取失败/异常: ' + ', '.join(f'{n}({CHANNEL_HEALTH[n]["error"] or "fetch failed"})' for n in unhealthy))
        print('   本轮终止：不调用 DeepSeek、不修改 state.last_date、不推送，等待下一轮重试。')
        raise SystemExit(1)
    degraded_aux = [n for n in ['mfa', 'mfa_zyxw'] if CHANNEL_HEALTH.get(n, {}).get('degraded')]
    if degraded_aux:
        print('⚠️ 降级告警：' + ', '.join(degraded_aux) + ' 抓取失败（403/反爬），本轮可能漏收外交部通稿；其余通道继续。')
    
    # 去重
    seen_urls = set()
    unique_results = []
    for r in all_results:
        url = r.get('url', '')
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique_results.append(r)
    # 公众号素材单列（不占 DeepSeek 主核实额度，仅作分析素材库）
    gzh_material = [r for r in unique_results if 'gzh-crosscheck' in r.get('source','')]
    official_results = [r for r in unique_results if 'gzh-crosscheck' not in r.get('source','')]
    print(f'总计: {len(all_results)} 条候选, 去重后 {len(unique_results)} 条 (官方源 {len(official_results)} + 公众号素材 {len(gzh_material)})')
    print('通道健康摘要: ' + ' | '.join(f'{k}: 候选{v["count"]}/成功{v["fetch_ok"]}/失败{v["fetch_fail"]}/{v["seconds"]}s{" [降级]" if v["degraded"] else ""}' for k, v in CHANNEL_HEALTH.items()))
    
    # 4. DeepSeek 核实+结构化
    print('调用 DeepSeek API 核实...')
    # 读现有 index.html 提取已收录事件（供跨轮次查重）
    existing_events = []
    try:
        index_file = get_github_file('index.html')
        index_html = base64.b64decode(index_file['content']).decode('utf-8')
        # 提取近25条事件摘要
        m = re.search(r'const EVENTS=\[([\s\S]*?)\];\s*\n\s*const MONTH', index_html)
        if m:
            import json as _json
            events_str = '[' + m.group(1) + ']'
            # 优先用 Node 解析（兼容 JSON 与手写无引号key两种格式）
            node_ok = False
            try:
                import subprocess, tempfile, os as _os
                node_path = _os.environ.get('NODE_PATH_BIN', r'C:\Users\31044\.workbuddy\binaries\node\versions\22.22.2-2\node.exe')
                if not _os.path.exists(node_path):
                    # GitHub Actions 环境用系统 node
                    node_path = 'node'
                # 把 events_str 写临时 js 文件由 node 解析
                tmp_js = tempfile.mktemp(suffix='.js')
                with open(tmp_js, 'w', encoding='utf-8') as f:
                    f.write('const evs = ' + events_str + '; console.log(JSON.stringify(evs.slice(-30)));')
                r = subprocess.run([node_path, tmp_js], capture_output=True, text=True, encoding='utf-8', timeout=20)
                _os.remove(tmp_js)
                if r.returncode == 0 and r.stdout.strip():
                    parsed = _json.loads(r.stdout.strip())
                    existing_events = parsed
                    node_ok = True
            except Exception:
                pass
            if not node_ok:
                # fallback: json.loads（标准JSON格式）
                try:
                    parsed = _json.loads(events_str)
                    existing_events = parsed[-25:]
                except Exception:
                    # 非标准JSON（手写无引号key），用正则粗提取 date+brief
                    ev_dates = re.findall(r'date\s*:\s*["\']?(\d{4}-\d{2}-\d{2})', m.group(1))
                    ev_briefs = re.findall(r'brief\s*:\s*["\']([^"\']{0,90})', m.group(1))
                    for d, b in zip(ev_dates[-25:], ev_briefs[-25:]):
                        existing_events.append({'date': d, 'brief': b})
    except Exception as e:
        print(f'  读取已有事件失败(不影响本轮): {e}')
    print(f'已收录事件(供查重): {len(existing_events)} 条')
    # 官方源结果送主核实（公众号素材另传作分析参考）
    verify_input = _select_verify_input(official_results, budget=45) if official_results else unique_results[:30]
    if official_results and len(verify_input) < len(official_results):
        print(f'候选额度 {len(verify_input)}/{len(official_results)}：已按通道轮询保留各通道（含中方/OFAC/白宫），未简单截断尾部通道')
    result = deepseek_verify(verify_input, last_date, methodology, existing_events, gzh_material)
    if not result.get('_ok'):
        print('❌ 致命错误：DeepSeek 核实调用失败，本轮不推进 last_date、不修改 state、不推送。')
        print(f'   原因: {str(result.get("_error") or result.get("summary") or "unknown")[:240]}')
        raise SystemExit(1)
    new_events = result.get('new_events', [])
    summary = result.get('summary', '')
    new_count = result.get('new_count', len(new_events))
    reverse_leads = result.get('reverse_leads') or []
    print(f'DeepSeek 返回: {len(new_events)} 条新事件, {len(reverse_leads)} 条反查线索')
    print(f'总结: {summary}')

    # 4a. 公众号反查: reverse_leads 反向在官方源核实命中后补入候选，二次确认
    if reverse_leads:
        reverse_hits = reverse_check_leads(reverse_leads, last_date)
        if reverse_hits:
            # 反查命中项与已有候选/已收录去重后送 DeepSeek 二次确认
            print(f'反查命中 {len(reverse_hits)} 条, 送 DeepSeek 二次确认...')
            result2 = deepseek_verify(reverse_hits, last_date, methodology, existing_events, gzh_material)
            if not result2.get('_ok'):
                print(f'  ⚠️ 反查二次核实 DeepSeek 调用失败，本轮不追加反查项（首轮结果仍有效）: {str(result2.get("_error"))[:160]}')
                new_from_reverse = []
            else:
                new_from_reverse = result2.get('new_events', [])
            if new_from_reverse:
                print(f'  反查确认收录: {len(new_from_reverse)} 条')
                # 标注来源含公众号反查
                for e in new_from_reverse:
                    src = e.get('来源', '')
                    if '反查' not in src:
                        e['来源'] = (src + ' / 公众号反查确认' if src else '公众号反查确认')
                new_events.extend(new_from_reverse)
            else:
                print('  反查命中项经 DeepSeek 核实不符收录规则, 不收录')
    
    # 4b. 二次硬过滤：吹风词 + 与已收录事件语义重复的硬拦截（Python侧兜底）
    WIND_WORDS = ['考虑', '酝酿', '拟', '网传', '知情人士', '正在研究', '可能征收', '或对', 'weighs', 'mulls', 'considers', 'reportedly', 'preparing']
    # 语义查重兜底（2026-12-24 修复）：旧版 DUP_KEYS 把 OFAC/制裁/sanction/伊朗/Iran/
    # 实体清单/半导体/出口管制/反倾销/337/232/301 等「政策类别词」当成事件特征词，
    # 只要 ±10 天内共享任意一个就判重复 → 连续两波 OFAC 制裁、两起不同 BIS 规则、
    # 两起不同 337 终裁都会被 Python 侧误杀（这是「全绿零产出」的另一原因：
    # DeepSeek 即使正确识别多条，4b 也可能只剩 1 条乃至 0 条）。
    # 现改为三道更窄的判重：① 同一 url 直接判重；② brief 归一化后高相似（≥0.80）
    # 且 ±10 天内；③ 仅在 brief 中等相似（≥0.45）时，才参考少量高区分度专名。
    # 语义级（不同措辞/不同渠道同一动作）仍由 DeepSeek 依据「近25条已收录」判定。
    SPECIFIC_DUP_KEYS = ['长鑫', 'CXMT', 'Kameng', '14421', 'H.R. 5334', '林赛·O·格雷厄姆', 'TCL华星', 'LCD玻璃基板']
    from difflib import SequenceMatcher as _SM
    if new_events:
        filtered = []
        for e in new_events:
            # 4b0. 日期硬校验（9/4事故修正）★★★
            #    date 缺失/为空 → 拒收（不得用"运行当天"臆断发布日，宁可漏收不可错标）
            #    date == TODAY 且 _src_hint 是商务部/外交部官网/gzh 列表 → 高度可疑
            ed = e.get('date', '')
            src = e.get('_src_hint', '') or e.get('source', '') or e.get('来源', '')
            if not ed:
                print(f'  拦截空日期: {e.get("brief","")[:50]}')
                continue
            # 2026-12-24 修复：mofcom 现在对公告取列表 <i>MM-DD</i>、对新闻取正文 <meta PubDate>，
            # mfa 取标题内嵌日期，均为真实解析；旧版因 mofcom 新闻稿 date 恒空/LLM 猜测运行日
            # 才一刀切拦截「date==运行日」。保留该拦截会误杀当天真实发布的商务部公告/新闻
            # （12/24 吉隆坡延期即当天 12:24 发布）。现仅拦截无日期来源的 gzh 素材误入。
            if ed == TODAY and 'gzh' in src:
                print(f'  拦截可疑日期(=运行日, 官网列表臆断): [{ed}] {e.get("brief","")[:50]}')
                continue
            # 4b1. 只增不改原则（9/7用户约定）★★★
            #    自动轮次只允许追加 last_date 之后(含当天)的新事件，严禁产生早于 last_date 的历史条目
            #    （即使 DeepSeek 补录/反查给出旧日期也拦截——历史修正只由人工在对话中执行）
            if ed < last_date:
                print(f'  拦截历史日期({ed}<{last_date}, 只增不改): {e.get("brief","")[:50]}')
                continue
            text = (e.get('brief','') + e.get('行动','') + e.get('原文','')).lower()
            # 吹风词拦截
            wind_hit = [w for w in WIND_WORDS if w.lower() in text]
            if wind_hit:
                print(f'  拦截吹风词 {wind_hit}: {e.get("brief","")[:50]}')
                continue
            # 与已收录事件查重（窄口径，避免类别词误杀；语义级交由 DeepSeek）
            dup = False
            new_date = ed
            new_url = (e.get('url') or '').strip()
            new_brief = re.sub(r'\s+', '', e.get('brief', '') or '')
            new_text = new_brief + re.sub(r'\s+', '', e.get('行动', '') or '')
            for oe in existing_events:
                od = oe.get('date', '')
                old_url = (oe.get('url') or '').strip()
                if new_url and old_url and new_url == old_url:
                    print(f'  拦截重复(同URL): [{new_date}]{(e.get("brief","") or "")[:45]} vs [{od}]')
                    dup = True
                    break
                old_brief = re.sub(r'\s+', '', oe.get('brief', '') or '')
                old_text = old_brief + re.sub(r'\s+', '', oe.get('行动', '') or '')
                if len(new_brief) < 8 or len(old_brief) < 8:
                    continue
                in_window = False
                try:
                    from datetime import datetime as _dt
                    nd = _dt.strptime(new_date, '%Y-%m-%d') if new_date else None
                    odt = _dt.strptime(od, '%Y-%m-%d') if od else None
                    if nd and odt:
                        in_window = abs((nd - odt).days) <= 10
                except Exception:
                    pass
                if not in_window:
                    continue
                ratio = _SM(None, new_brief, old_brief).ratio()
                t_ratio = _SM(None, new_text, old_text).ratio()
                shared_specific = [k for k in SPECIFIC_DUP_KEYS if k.lower() in new_text.lower() and k.lower() in old_text.lower()]
                is_dup = ratio >= 0.80 or (shared_specific and max(ratio, t_ratio) >= 0.45)
                if is_dup:
                    print(f'  拦截语义重复(brief相似度{ratio:.2f}/全文{t_ratio:.2f}/专名{shared_specific}, {od}±10天内): [{new_date}]{(e.get("brief","") or "")[:45]} vs [{od}]{(oe.get("brief","") or "")[:45]}')
                    dup = True
                    break
            if not dup:
                filtered.append(e)
        if len(filtered) < len(new_events):
            print(f'二次过滤: {len(new_events)} → {len(filtered)} 条')
        new_events = filtered
    
    # 5. 更新 HTML
    if new_events:
        # 读 index.html
        index_file = get_github_file('index.html')
        html = base64.b64decode(index_file['content']).decode('utf-8')
        
        # 追加新事件
        html = append_events(html, new_events)
        
        # JS 语法自检（防坏数据上线，历史教训：SyntaxError导致白屏）
        # 2026-12-24 修复：旧版硬编码 Windows 路径 C:\Users\31044\...\node.exe，GitHub Actions 上
        # 该路径不存在 → 整段自检被静默跳过（等于生产环境从未做语法校验）。现优先 NODE_PATH_BIN /
        # 系统 PATH 的 node，再退回旧本地路径；找不到 node 时 fail-closed（不推送）。
        import subprocess, tempfile, shutil as _shutil
        node_path = os.environ.get('NODE_PATH_BIN') or _shutil.which('node') or r'C:\Users\31044\.workbuddy\binaries\node\versions\22.22.2-2\node.exe'
        if not node_path or not os.path.exists(node_path):
            print(f'❌ JS 语法自检不可用（找不到 node: {node_path}），为防坏数据上线本轮不推送。')
            raise SystemExit(1)
        m_ev = re.search(r'const EVENTS=\[([\s\S]*?)\];\s*\n\s*const MONTH', html)
        if not m_ev:
            print('❌ JS 语法自检失败：找不到 EVENTS 锚点，本轮不推送。')
            raise SystemExit(1)
        tmp_html = tempfile.mktemp(suffix='.html')
        try:
            with open(tmp_html, 'w', encoding='utf-8') as f:
                f.write(html)
            env = dict(os.environ)
            env['TMP_HTML'] = tmp_html
            js_check = r"const fs=require('fs');const h=fs.readFileSync(process.env.TMP_HTML,'utf-8');const m=h.match(/const EVENTS=\[([\s\S]*?)\];\s*\n\s*const MONTH/);if(!m)process.exit(1);new Function('return ['+m[1]+']')();"
            r = subprocess.run([node_path, '-e', js_check], capture_output=True, text=True, encoding='utf-8', env=env, timeout=30)
            if r.returncode != 0:
                print(f'❌ JS 语法自检失败，跳过推送: {r.stderr[:300]}')
                raise SystemExit(1)
            print(f'✅ JS 语法自检通过 (node: {node_path})')
        finally:
            try:
                if os.path.exists(tmp_html):
                    os.remove(tmp_html)
            except Exception:
                pass
        
        # 更新计数（9/11: 一律从最终 HTML 实际统计，兼容两种日期写法，不再用 state 累加）
        new_nodes, new_actions = count_events(html)
        print(f'重新统计: {new_actions} 条事件 / {new_nodes} 个日期节点')
        
        html = update_scrollbar(html, new_nodes, new_actions)
        
        # 推送 index.html
        status = put_github_file('index.html', html, index_file['sha'], f'auto-update: {len(new_events)} new events ({TODAY})')
        print(f'推送 index.html: {status}')
        trigger_pages_build()
        
        # 更新 state.json
        state['last_date'] = TODAY
        state['date_nodes'] = new_nodes
        state['action_count'] = new_actions
        state['note'] = f'{TODAY} GitHub Actions自动更新: 新增{len(new_events)}条事件'
        
        state_file = get_github_file('.workbuddy/state.json')
        put_github_file('.workbuddy/state.json', json.dumps(state, ensure_ascii=False, indent=2), state_file['sha'], f'update state ({TODAY})')
        print('state.json 已更新')
    else:
        # 无新事件，仍更新 last_date
        state['last_date'] = TODAY
        state['note'] = f'{TODAY} GitHub Actions: 本轮无新正式动作'
        state_file = get_github_file('.workbuddy/state.json')
        put_github_file('.workbuddy/state.json', json.dumps(state, ensure_ascii=False, indent=2), state_file['sha'], f'update state - no new events ({TODAY})')
        print('本轮无新正式动作，state.json last_date 已更新')
        # 9/10修正: 即使无新事件也同步 header/scrollbar 日期，避免"时间范围"与"数据截至"不一致
        # 9/11修正: 计数一律从 HTML 实际统计（不能用 state 累加值，否则会覆盖手工补录后的正确计数）
        try:
            idx_file = get_github_file('index.html')
            cur = base64.b64decode(idx_file['content']).decode('utf-8')
            real_nodes, real_actions = count_events(cur)
            fixed = update_scrollbar(cur, real_nodes, real_actions)
            if fixed != cur:
                put_github_file('index.html', fixed, idx_file['sha'], f'sync header/scrollbar ({TODAY})')
                print(f'index.html header/scrollbar 已同步 ({real_nodes}节点/{real_actions}动作)')
                trigger_pages_build()
            else:
                print(f'index.html header/scrollbar 已是最新 ({real_nodes}节点/{real_actions}动作)')
            # state 计数与 HTML 对齐（防止累加值漂移）
            if state.get('date_nodes') != real_nodes or state.get('action_count') != real_actions:
                state['date_nodes'] = real_nodes
                state['action_count'] = real_actions
                st_file = get_github_file('.workbuddy/state.json')
                put_github_file('.workbuddy/state.json', json.dumps(state, ensure_ascii=False, indent=2), st_file['sha'], f'fix state counts ({TODAY})')
                print(f'state.json 计数已校正为 {real_nodes}/{real_actions}')
        except Exception as e:
            print(f'index.html 日期/计数同步失败(不影响本轮): {e}')
    
    print(f'=== 完成 ({TODAY}) ===')

if __name__ == '__main__':
    main()
