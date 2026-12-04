#!/usr/bin/env python3
"""
广告监测智能体 - 服务端
端口 8899（避开现有仪表盘 8898）
端点:
  GET  /                     → monitor.html
  GET  /api/meta             → 账户列表
  GET  /api/data?module=&account=&start=&end=   → 聚合数据
  POST /api/refresh          → 后台触发抓取(昨天+今天)
  GET  /api/refresh_status   → 抓取进度
  GET  /api/freshness        → 数据更新时间 / 下次自动刷新时间
"""
import json, os, re, subprocess, sys, threading, datetime, http.server, socketserver, urllib.parse, sqlite3

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, "data", "monitor")
GEO_CACHE_FILE = os.path.join(DATA_DIR, "geo_names.json")
GEO_REGION_FILE = os.path.join(DATA_DIR, "geo_regions.json")
PORT = 8899
PYTHON = os.environ.get("MONITOR_PYTHON") or sys.executable   # 默认当前解释器，Windows/Linux 免配置

refresh_status = {"running": False, "started_at": None, "finished_at": None, "ok": None, "output_tail": ""}

# 定时刷新任务（每 2 小时）的 id 与间隔，用于推算下次刷新时间
SCHEDULE_AUTOMATION_ID = "automation-1794997483496"
SCHEDULE_INTERVAL_HOURS = 2
WORKDB = os.path.expanduser("~/.workbuddy/workbuddy.db")
QUOTA_FILE = os.path.join(DATA_DIR, "quota_status.json")


def freshness():
    """数据新鲜度：真实落盘时间 + 下次定时刷新预计时间（跨进程重启仍然可靠）"""
    # ① 数据更新时间 = 核心模块文件的最新 mtime（定时任务与手动刷新都会落盘）
    updated = None
    for m in ("daily", "final_url", "asset_url", "budget", "keyword", "geo"):
        p = os.path.join(DATA_DIR, m + ".json")
        if os.path.exists(p):
            t = datetime.datetime.fromtimestamp(os.path.getmtime(p))
            if updated is None or t > updated:
                updated = t
    # ② 下次定时刷新 = 定时任务最后一次运行 + 2 小时（读自动化运行时状态，只读）
    next_run = None
    sched_running = False
    try:
        con = sqlite3.connect(f"file:{WORKDB}?mode=ro", uri=True, timeout=1)
        row = con.execute(
            "SELECT last_run_at, running, running_started_at FROM automation_runtime_state WHERE automation_id=?",
            (SCHEDULE_AUTOMATION_ID,)).fetchone()
        con.close()
        if row:
            if row[0]:
                next_run = datetime.datetime.fromtimestamp(row[0] / 1000) + datetime.timedelta(hours=SCHEDULE_INTERVAL_HOURS)
            # running 残留超过 30 分钟视为无效
            if row[1] and row[2]:
                sched_running = (datetime.datetime.now().timestamp() * 1000 - row[2]) < 30 * 60 * 1000
    except Exception:
        pass
    if next_run is None and updated is not None:          # 读库失败时降级：按数据时间推算
        next_run = updated + datetime.timedelta(hours=SCHEDULE_INTERVAL_HOURS)
    if next_run is not None:
        now = datetime.datetime.now()
        if next_run < now:                                # 任务延迟/漏跑时推到未来最近一个周期
            steps = int((now - next_run).total_seconds() // (SCHEDULE_INTERVAL_HOURS * 3600)) + 1
            next_run += datetime.timedelta(hours=SCHEDULE_INTERVAL_HOURS * steps)
    quota = None
    try:
        with open(QUOTA_FILE, "r", encoding="utf-8") as f:
            quota = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "data_updated_at": updated.isoformat(timespec="seconds") if updated else None,
        "next_run_at": next_run.isoformat(timespec="seconds") if next_run else None,
        "interval_hours": SCHEDULE_INTERVAL_HOURS,
        "running": bool(refresh_status["running"] or sched_running),
        "quota": quota,
    }


# 模块数据内存缓存：{module: (mtime, size, records)}
# 大文件（final_url 169MB / asset_url 119MB）每次请求都重新 json.load 会严重拖慢，
# 文件未变化（mtime+size 相同）时直接复用已解析的列表。返回的列表全局只读使用。
_MODULE_CACHE = {}
_MODULE_CACHE_LOCK = threading.Lock()


def load_module(module):
    path = os.path.join(DATA_DIR, f"{module}.json")
    if not os.path.exists(path):
        return []
    try:
        st = os.stat(path)
    except OSError:
        return []
    sig = (st.st_mtime, st.st_size)
    cached = _MODULE_CACHE.get(module)
    if cached and cached[0] == sig[0] and cached[1] == sig[1]:
        return cached[2]
    with _MODULE_CACHE_LOCK:
        cached = _MODULE_CACHE.get(module)          # 双重检查，避免并发重复解析
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
        try:
            with open(path, "r", encoding="utf-8") as f:
                records = json.load(f).get("records", [])
        except (json.JSONDecodeError, OSError):
            return []
        _MODULE_CACHE[module] = (sig[0], sig[1], records)
        return records


def load_geo_names():
    if os.path.exists(GEO_CACHE_FILE):
        try:
            with open(GEO_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def load_geo_regions():
    if os.path.exists(GEO_REGION_FILE):
        try:
            with open(GEO_REGION_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def new_agg():
    return {"impressions": 0, "clicks": 0, "cost_micros": 0, "conversions": 0.0, "conversions_value": 0.0}


def add_agg(a, r):
    a["impressions"] += r["impressions"]
    a["clicks"] += r["clicks"]
    a["cost_micros"] += r["cost_micros"]
    a["conversions"] += r["conversions"]
    a["conversions_value"] += r["conversions_value"]


def finalize(a):
    cost = a["cost_micros"] / 1e6
    value = a["conversions_value"]
    return {
        "impressions": a["impressions"],
        "clicks": a["clicks"],
        "cost": round(cost, 2),
        "conversions": round(a["conversions"], 2),
        "conv_value": round(value, 2),
        "cpc": round(cost / a["clicks"], 2) if a["clicks"] else 0,
        "ctr": round(a["clicks"] / a["impressions"] * 100, 2) if a["impressions"] else 0,
        "roas": round(value / cost, 2) if cost else 0,
        "cpa": round(cost / a["conversions"], 2) if a["conversions"] else 0,
    }


def filter_records(module, account, start, end):
    recs = load_module(module)
    out = []
    for r in recs:
        if account != "all" and r["account_id"] != account:
            continue
        if start and r["date"] < start:
            continue
        if end and r["date"] > end:
            continue
        out.append(r)
    return out


def geo_goal_kind(name):
    """按广告系列名判断投放目标：转化 / 流量 / 其他（未识别）。"""
    n = name or ""
    if "转化" in n:
        return "conv"
    if "流量" in n:
        return "traffic"
    return "other"


def aggregate(module, account, start, end, ad_group_breakdown=False):
    recs = filter_records(module, account, start, end)
    # 落地页板块合并 PMax（asset_group 维度，无广告组，ad_group 用资产组名）
    if module == "final_url":
        for r in filter_records("asset_url", account, start, end):
            recs.append({**r, "ad_group": r.get("asset_group", ""), "ad_type": "PMax_ASSET_GROUP"})
    geo_multi = module == "geo"  # geo 同时返回全部/转化/流量三套（前端切换不耗 API）
    groups = {}
    for r in recs:
        if module == "daily":
            key = r["date"]
            extra = {"date": key}
        elif module == "final_url":
            key = r["final_url"] or "(无 URL)"
            extra = {"final_url": key, "ad_group": r["ad_group"], "campaign_name": r["campaign_name"], "channel": r["channel"]}
        elif module == "keyword":
            key = (r["keyword"], r["match_type"])
            extra = {"keyword": r["keyword"], "match_type": r["match_type"], "ad_group": r["ad_group"], "campaign_name": r["campaign_name"]}
        elif module == "search_term":
            key = (r["search_term"], r["ad_group"])
            extra = {"search_term": r["search_term"], "ad_group": r["ad_group"], "campaign_name": r["campaign_name"], "channel": r["channel"]}
        elif module == "geo":
            key = r["criterion_id"]
            extra = {"criterion_id": key}
        else:
            continue
        if ad_group_breakdown and module in ("keyword", "search_term"):
            key = (key, r["campaign_name"], r["ad_group"])
        if geo_multi:
            # 三套口径：all 全量 / conv 仅含"转化"系列 / traffic 仅含"流量"系列
            kind = geo_goal_kind(r.get("campaign_name", ""))
            keys = [("all", key)] + ([(kind, key)] if kind != "other" else [])
        else:
            keys = [("", key)]
        for gk, k in keys:
            gkey = (gk, k)
            if gkey not in groups:
                groups[gkey] = {"agg": new_agg(), "extra": dict(extra)}
                if geo_multi:
                    groups[gkey]["extra"]["goal"] = gk
            add_agg(groups[gkey]["agg"], r)

    geo_names = load_geo_names() if module == "geo" else {}
    geo_regions = load_geo_regions() if module == "geo" else {}
    items = []
    for g in groups.values():
        item = {**g["extra"], **finalize(g["agg"])}
        if module == "final_url":
            item["site"] = site_of(item["final_url"])
        if module == "geo":
            info = geo_names.get(str(item["criterion_id"]), {})
            item["country"] = info.get("name") or f"(ID {item['criterion_id']})"
            item["code"] = info.get("code", "")
            item["region"] = geo_regions.get(item["country"], "其他")
        items.append(item)

    if module == "daily":
        items.sort(key=lambda x: x["date"])
    else:
        items.sort(key=lambda x: x["cost"], reverse=True)
    return items


def channel_breakdown(account, start, end):
    recs = filter_records("daily", account, start, end)
    channels = {}
    for r in recs:
        key = r["channel"] or "UNKNOWN"
        if key not in channels:
            channels[key] = new_agg()
        add_agg(channels[key], r)
    out = [{"channel": k, **finalize(v)} for k, v in channels.items()]
    out.sort(key=lambda x: x["cost"], reverse=True)
    return out


def campaign_board(account, start, end):
    """广告系列消耗看板：启用中系列 + 区间消耗 + 环比 + 逐日趋势，一次返回。
    在跑 = budget.json 启用中系列；有消耗 = daily.json 区间内 cost>0。
    源数据无 campaign status 字段，故不做实时启用/暂停判定。"""
    budgets = load_module("budget")
    days = 1
    if start and end:
        try:
            d0 = datetime.date.fromisoformat(start)
            d1 = datetime.date.fromisoformat(end)
            days = max(1, (d1 - d0).days + 1)
        except ValueError:
            pass
    prev_start = prev_end = None
    if start and end:
        try:
            d0 = datetime.date.fromisoformat(start)
            d1 = datetime.date.fromisoformat(end)
            pe = d0 - datetime.timedelta(days=1)
            prev_start = (pe - datetime.timedelta(days=days - 1)).isoformat()
            prev_end = pe.isoformat()
        except ValueError:
            pass
    cur = filter_records("daily", account, start, end)
    prev = filter_records("daily", account, prev_start, prev_end) if prev_start else []

    budget_map = {}
    for b in budgets:
        if account != "all" and b["account_id"] != account:
            continue
        budget_map[(b["account_id"], str(b["campaign_id"]))] = b

    def key_of(r):
        return (r["account_id"], str(r["campaign_id"]))

    cur_by, prev_by, daily_by, last_active, meta = {}, {}, {}, {}, {}
    for r in cur:
        k = key_of(r)
        cur_by.setdefault(k, new_agg())
        add_agg(cur_by[k], r)
        meta[k] = (r.get("account_name", ""), r.get("campaign_name", ""), r.get("channel", ""))
        if r.get("cost_micros", 0) > 0:
            daily_by.setdefault(k, {})
            daily_by[k][r["date"]] = daily_by[k].get(r["date"], 0) + r["cost_micros"] / 1e6
            if k not in last_active or r["date"] > last_active[k]:
                last_active[k] = r["date"]
    for r in prev:
        k = key_of(r)
        prev_by.setdefault(k, new_agg())
        add_agg(prev_by[k], r)
        meta.setdefault(k, (r.get("account_name", ""), r.get("campaign_name", ""), r.get("channel", "")))

    def build(k, enabled):
        item = finalize(cur_by.get(k, new_agg()))
        aid, cid = k
        aname, cname, ch = meta.get(k, ("", "", ""))
        b = budget_map.get(k, {})
        budget = b.get("budget_micros", 0) / 1e6
        pc = prev_by.get(k, new_agg())["cost_micros"] / 1e6
        dl = daily_by.get(k, {})
        item.update({
            "account_id": aid, "account_name": aname or b.get("account_name", ""),
            "campaign_id": cid, "campaign_name": cname or b.get("campaign_name", ""),
            "channel": ch or b.get("channel", ""),
            "budget": round(budget, 2),
            "budget_usage": round(item["cost"] / (budget * days) * 100, 1) if budget else 0,
            "prev_cost": round(pc, 2),
            "change_pct": round((item["cost"] - pc) / pc * 100, 1) if pc else None,
            "active_days": len(dl), "last_active": last_active.get(k),
            "daily": [{"date": d, "cost": round(c, 2)} for d, c in sorted(dl.items())],
            "enabled": enabled,
        })
        return item

    records = [build(k, True) for k in budget_map]
    extra = []
    for k in cur_by:
        if k in budget_map:
            continue
        item = build(k, False)
        item.pop("daily", None)          # 额外系列不带逐日数据，减小体积
        extra.append(item)
    records.sort(key=lambda x: -x["cost"])
    extra.sort(key=lambda x: -x["cost"])
    return {"records": records, "extra": extra, "days": days,
            "prev_start": prev_start, "prev_end": prev_end}


# ===== 重点产品周报（按广告系列命名区分产品） =====
PRODUCT_RULES = [
    ("工程材料", re.compile(r"工程|engineering", re.I)),
    ("AMS heater", re.compile(r"ams|熔接|heater", re.I)),
    ("树脂", re.compile(r"树脂|resin", re.I)),
]
PRODUCT_NAMES = [p[0] for p in PRODUCT_RULES]
# 重点产品周报站点顺序（用户指定）
PW_SITE_ORDER = ["全球站-US", "全球站-EU", "全球站-CA", "全球站-AU",
                 "德国站", "英国站", "法国站", "意大利站"]

# AMS heater 产品链接（用户提供）+ 全球站链接；按 URL path 片段匹配，覆盖域名变体
AMS_HEATER_URL_PATTERNS = [
    ("德国站", "sunlu-ams-heizgerat-upgrade-fur-ihr-bambu-ams"),
    ("英国站", "sunlu-ams-heater-upgraded-your-bambu-ams-enables-drying"),
    ("法国站", "sunlu-ams-heater-ameliorez-votre-bambu-ams"),
    ("意大利站", "riscaldatore-sunlu-ams-aggiornamento-del-bambu-ams"),
    ("全球站", "sunlu-ams-heater-upgraded-your-bambu-ams-save-an-ams-2pro"),
]


def ams_heater_url_site(url):
    """URL 命中 AMS heater 产品链接则返回归属站点，否则 None。
    用 path 片段匹配，覆盖 www./store./sunlu.fr 等域名变体；排除 ams lite。"""
    u = (url or "").lower()
    if "lite" in u:
        return None
    for site, pat in AMS_HEATER_URL_PATTERNS:
        if pat in u:
            return site
    return None


def product_of(name):
    """按广告系列名判定重点产品，返回产品名或 None。
    注意1：AIM / AIMAX 是 Google 的 AI Max 广告类型，不含 ams 子串，不会误判。
    注意2：AMS heater 排除 ams lite（AMS Lite 是独立产品线），含 ams lite 的系列
           不归入 AMS heater；若同时命中工程/树脂则仍归对应产品。"""
    s = name or ""
    is_ams_lite = bool(re.search(r"ams\s*lite", s, re.I))
    for label, pat in PRODUCT_RULES:
        if label == "AMS heater" and is_ams_lite:
            continue
        if pat.search(s):
            return label
    return None


def global_region(campaign_name):
    """全球站按广告系列名细分地区：us→美国 eu→欧洲 ca→加拿大 au→澳大利亚。
    支持英文单词边界与中文（美国/欧洲/加拿大/澳/加/美/欧），USA/EUR 缩写同样识别。
    命中多个或未命中返回 None。"""
    s = (campaign_name or "").lower()
    # USA / EUR 这类缩写先归一到 us / eu，避免「开头是 us 但后面跟字母」漏判
    s = re.sub(r"(?<![a-z])(usa|eur)(?![a-z])", lambda m: "us" if m.group(1) == "usa" else "eu", s)
    hits = []
    if re.search(r"(?<![a-z])us(?![a-z])|美国|美aimax|(?<![a-z])美(?=国|aimax|[-城市])", s):
        hits.append("US")
    if re.search(r"(?<![a-z])eu(?![a-z])|欧洲|欧盟|泛欧|欧(?=小国|大国|新客|aimax|[-新])|(?<![a-z])欧(?=小|大|aimax)", s):
        hits.append("EU")
    if re.search(r"(?<![a-z])ca(?![a-z])|加拿大|加(?=aimax|[-0-9]|新客|澳)", s):
        hits.append("CA")
    if re.search(r"(?<![a-z])au(?![a-z])|澳大利亚|澳洲|澳(?=aimax|[-0-9]|新客|加)", s):
        hits.append("AU")
    return hits[0] if len(hits) == 1 else None


def product_site(account_name, campaign_name):
    """站点分组：全球站按系列名细分为 US / EU / CA / AU，其余按站点名。
    多标记或未命中 → 全球站-其他。"""
    if not (account_name or "").startswith("全球站"):
        return account_name or "未知站点"
    r = global_region(campaign_name)
    return f"全球站-{r}" if r else "全球站-其他"


def product_weekly(account, anchor, weeks, enabled_only=False):
    """重点产品周报：站点 × 产品 × 周 聚合，输出 Meta 周报风格指标。
    account: all 或站点分组名（全球站-US / 全球站-EU / 德国站 ...）
    anchor: 最近一周的周一 YYYY-MM-DD；weeks: 展示周数
    enabled_only: 仅统计 budget.json 中的启用中系列"""
    try:
        a = datetime.date.fromisoformat(anchor)
        weeks = max(1, min(12, int(weeks)))
    except (ValueError, TypeError):
        a = datetime.date.today() - datetime.timedelta(days=datetime.date.today().weekday() + 7)
        weeks = 5

    # 生成周区间（从早到晚）
    week_ranges = []
    for i in range(weeks - 1, -1, -1):
        st = a - datetime.timedelta(weeks=i)
        en = st + datetime.timedelta(days=6)
        week_ranges.append((st.isoformat(), en.isoformat(),
                            f"{st.strftime('%m%d')}-{en.strftime('%m%d')}"))

    def week_index(d):
        for i, (st, en, lb) in enumerate(week_ranges):
            if st <= d <= en:
                return i
        return None

    enabled = set()          # (account_id, campaign_id) —— daily 数据用
    enabled_by_name = set()  # (account_id, campaign_name) —— URL 数据无 campaign_id，用名称匹配
    if enabled_only:
        for b in load_module("budget"):
            enabled.add((b["account_id"], str(b["campaign_id"])))
            enabled_by_name.add((b["account_id"], b.get("campaign_name", "")))

    # 聚合容器: (site, product, week_idx) -> agg
    buckets = {}
    camp_names = {}   # (site, product) -> set(系列名)
    unmatched = {}    # 未命中产品的系列
    for r in load_module("daily"):
        d = r.get("date", "")
        wi = week_index(d)
        if wi is None:
            continue
        site = product_site(r.get("account_name", ""), r.get("campaign_name", ""))
        if account != "all" and site != account:
            continue
        if enabled_only and (r["account_id"], str(r["campaign_id"])) not in enabled:
            continue
        p = product_of(r.get("campaign_name", ""))
        if p == "AMS heater":
            continue   # AMS heater 改由产品链接 URL 数据抓取
        if not p:
            cname = r.get("campaign_name", "")
            u = unmatched.setdefault(cname, {"campaign": cname, "cost_micros": 0})
            u["cost_micros"] += r.get("cost_micros", 0)
            continue
        k = (site, p, wi)
        b = buckets.setdefault(k, new_agg())
        add_agg(b, r)
        camp_names.setdefault((site, p), set()).add(r.get("campaign_name", ""))

    # AMS heater：按产品链接从 final_url + asset_url 抓取（两源渠道不重叠，可相加）
    for module in ("final_url", "asset_url"):
        for r in load_module(module):
            d = r.get("date", "")
            wi = week_index(d)
            if wi is None:
                continue
            url_site = ams_heater_url_site(r.get("final_url", ""))
            if not url_site:
                continue
            # AMS Lite 是独立产品线：即使系列指向 heater 产品链接也排除（与命名分类口径一致）
            cname = r.get("campaign_name", "")
            if re.search(r"ams\s*lite", cname, re.I):
                continue
            # 全球站按广告系列名细分 US/EU/CA/AU；欧洲站直接用链接归属站点
            site = product_site(r.get("account_name", ""), cname) \
                if url_site == "全球站" else url_site
            if account != "all" and site != account:
                continue
            if enabled_only and (r["account_id"], r.get("campaign_name", "")) not in enabled_by_name:
                continue
            k = (site, "AMS heater", wi)
            b = buckets.setdefault(k, new_agg())
            add_agg(b, r)
            camp_names.setdefault((site, "AMS heater"), set()).add(r.get("campaign_name", ""))

    def metrics(a):
        cost = a["cost_micros"] / 1e6
        value = a["conversions_value"]
        conv = a["conversions"]
        clicks = a["clicks"]
        return {
            "cost": round(cost, 2),
            "daily_cost": round(cost / 7, 2),
            "conv_value": round(value, 2),
            "conversions": round(conv, 2),
            "aov": round(value / conv, 2) if conv else 0,
            "roi": round(value / cost, 2) if cost else 0,
            "acos": round(cost / value * 100, 2) if value else 0,
            "cpa": round(cost / conv, 2) if conv else 0,
            "clicks": clicks,
            "cpc": round(cost / clicks, 2) if clicks else 0,
            "cvr": round(conv / clicks * 100, 2) if clicks else 0,
            # 店铺后台数据（净利润率 / 净利润额）待接入后补充
            "store_margin": None,
            "store_profit": None,
        }

    # 组装: site -> product -> rows + 环比
    sites = {}
    for (site, p, wi), agg in buckets.items():
        sites.setdefault(site, {})
        sites[site].setdefault(p, {})[wi] = agg

    NUM_KEYS = ["cost", "daily_cost", "conv_value", "conversions", "aov",
                "roi", "acos", "cpa", "clicks", "cpc", "cvr"]

    def pct(cur, prev):
        if prev is None or prev == 0:
            return None
        return round((cur - prev) / abs(prev) * 100, 1)

    groups = []
    # 按用户指定顺序输出；"全球站-其他"不展示（多标记/无地区标记的历史系列）
    ordered = [s for s in PW_SITE_ORDER if s in sites]
    for site in ordered:
        products = []
        for p in PRODUCT_NAMES:
            if p not in sites[site]:
                continue
            wmap = sites[site][p]
            rows = []
            for i, (st, en, lb) in enumerate(week_ranges):
                m = metrics(wmap.get(i, new_agg()))
                m["label"] = lb
                m["start"] = st
                m["end"] = en
                rows.append(m)
            # 环比 = 最后一周 vs 前一周
            wow = {}
            if len(rows) >= 2:
                cur, prev = rows[-1], rows[-2]
                for key in NUM_KEYS:
                    wow[key] = pct(cur[key], prev[key])
            else:
                for key in NUM_KEYS:
                    wow[key] = None
            products.append({
                "name": p,
                "campaigns": len(camp_names.get((site, p), ())),
                "campaign_names": sorted(camp_names.get((site, p), ())),
                "rows": rows,
                "wow": wow,
            })
        groups.append({"site": site, "products": products})

    unmatched_list = sorted(unmatched.values(), key=lambda x: -x["cost_micros"])
    return {
        "anchor": a.isoformat(),
        "weeks": [{"start": st, "end": en, "label": lb} for st, en, lb in week_ranges],
        "groups": groups,
        "unmatched": {"count": len(unmatched_list),
                      "cost": round(sum(u["cost_micros"] for u in unmatched_list) / 1e6, 2)},
    }


SHOPIFY_SITE_ORDER = ["全球站-US", "全球站-EU", "全球站-CA", "全球站-AU",
                      "德国站", "英国站", "法国站", "意大利站"]


def shopify_weekly(account, anchor, weeks):
    """店铺销售周报：按站点×周聚合订单数/销售额/客单价，并对照同期 Google 消耗算 Google ACOS（消耗÷净销售额，百分比，越低越好）。
    anchor=最近一周周一；weeks=展示周数。数据来源 shopify_orders.json（USD）。"""
    a = datetime.date.fromisoformat(anchor)
    week_ranges = []
    for i in range(int(weeks) - 1, -1, -1):
        st = a - datetime.timedelta(days=7 * i)
        en = st + datetime.timedelta(days=6)
        week_ranges.append((st.isoformat(), en.isoformat(), f"{st.strftime('%m%d')}-{en.strftime('%m%d')}"))
    widx = {}
    for i, (st, en, lb) in enumerate(week_ranges):
        cur = datetime.date.fromisoformat(st)
        while cur.isoformat() <= en:
            widx[cur.isoformat()] = i
            cur += datetime.timedelta(days=1)

    # 店铺订单聚合
    buckets = {}
    for r in load_module("shopify_orders"):
        d = r.get("date", "")
        if d not in widx:
            continue
        site = r.get("site", "")
        if site not in SHOPIFY_SITE_ORDER:  # 忽略 OTHER 等
            continue
        if account != "all" and site != account:
            continue
        k = (site, widx[d])
        b = buckets.setdefault(k, {"orders": 0, "amount": 0.0, "refund": 0.0})
        b["orders"] += 1
        b["amount"] += r.get("amount_usd", 0)
        b["refund"] += r.get("refund_usd", 0)

    # 同期广告消耗（按站点映射账户；全球站按系列名细分）
    adcost = {}
    for r in load_module("daily"):
        d = r.get("date", "")
        if d not in widx:
            continue
        site = product_site(r.get("account_name", ""), r.get("campaign_name", ""))
        if site not in SHOPIFY_SITE_ORDER:
            continue
        if account != "all" and site != account:
            continue
        k = (site, widx[d])
        adcost[k] = adcost.get(k, 0) + r.get("cost_micros", 0) / 1e6

    groups = []
    for site in SHOPIFY_SITE_ORDER:
        if account != "all" and site != account:
            continue
        rows = []
        for i, (st, en, lb) in enumerate(week_ranges):
            b = buckets.get((site, i), {"orders": 0, "amount": 0.0, "refund": 0.0})
            net = b["amount"] - b["refund"]
            cost = adcost.get((site, i), 0)
            rows.append({
                "k": lb,
                "orders": b["orders"],
                "amount": round(b["amount"], 2),
                "refund": round(b["refund"], 2),
                "net": round(net, 2),
                "aov": round(net / b["orders"], 2) if b["orders"] else 0,
                "cost": round(cost, 2),
                "acos": round(cost / net * 100, 2) if net > 0 else None,
            })
        groups.append({"site": site, "rows": rows})

    return {
        "anchor": a.isoformat(),
        "weeks": [{"start": st, "end": en, "label": lb} for st, en, lb in week_ranges],
        "groups": groups,
        "data_date": freshness().get("data_updated_at") or "",
    }


URL_NAMES_FILE = os.path.join(DATA_DIR, "url_names.json")

ASSET_GROUPS_FILE = os.path.join(DATA_DIR, "asset_groups.json")


def load_asset_groups():
    if not os.path.exists(ASSET_GROUPS_FILE):
        return []
    try:
        with open(ASSET_GROUPS_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("records", [])
    except (json.JSONDecodeError, OSError):
        return []


def load_url_names():
    """返回 [(name, norm_url), ...]"""
    if not os.path.exists(URL_NAMES_FILE):
        return []
    try:
        with open(URL_NAMES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = []
        for link in data.get("links", []):
            for u in link.get("urls", []):
                out.append((link["name"], u.strip()))
        return out
    except (json.JSONDecodeError, OSError):
        return []


def norm_url(u):
    u = (u or "").strip().lower()
    u = u.split("?")[0].split("#")[0]
    if u.startswith("https://"):
        u = u[8:]
    elif u.startswith("http://"):
        u = u[7:]
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


from functools import lru_cache


@lru_cache(maxsize=200000)
def _norm_url_cached(u):
    return norm_url(u)


def _prep_link_map(link_map):
    """把 (name, url) 预规范化并按 target 长度降序，长前缀优先匹配。"""
    out = []
    for name, target in link_map:
        t = norm_url(target)
        if t:
            out.append((name, t))
    out.sort(key=lambda x: -len(x[1]))
    return out


def match_link_name(url, link_map):
    n = _norm_url_cached(url)
    if not n:
        return None
    for name, t in link_map:          # link_map 已由 _prep_link_map 预规范化
        if n == t or n.startswith(t + "/") or n.startswith(t + "-"):
            return name
    return None


def site_of(url):
    """按落地页域名划分站点：de./fr./it./uk. 子域→对应站点，裸域名 store.sunlu.com→全球站"""
    u = (url or "").strip().lower()
    if not u or u == "(无 url)":
        return "未知"
    if "//" not in u:
        u = "https://" + u
    host = u.split("//", 1)[1].split("/")[0].split("?")[0]
    if host.startswith("www."):
        host = host[4:]
    legacy = {"sunlu.com": "全球站", "sunlu.de": "德国站", "sunlu.com.de": "德国站",
              "sunlu.co.uk": "英国站", "sunlu.fr": "法国站", "sunlu.it": "意大利站"}
    if host in legacy:
        return legacy[host]
    if not host.endswith("store.sunlu.com"):
        return "其他"
    sub = host[:-len("store.sunlu.com")].rstrip(".")
    return {"": "全球站", "de": "德国站", "fr": "法国站", "it": "意大利站", "uk": "英国站"}.get(sub, "其他")


def bf_links(account, start, end):
    """黑五网一活动链接花费：按 url_names.json 归属聚合（含 PMax asset_group 的 Final URL）"""
    recs = filter_records("final_url", account, start, end)
    recs += filter_records("asset_url", account, start, end)
    link_map = _prep_link_map(load_url_names())
    groups = {}
    unmatched = new_agg()
    for r in recs:
        name = match_link_name(r["final_url"], link_map)
        if name:
            if name not in groups:
                groups[name] = {"agg": new_agg(), "url_counts": {}}
            add_agg(groups[name]["agg"], r)
            nu = norm_url(r["final_url"])
            groups[name]["url_counts"][nu] = groups[name]["url_counts"].get(nu, 0) + 1
        else:
            add_agg(unmatched, r)
    items = []
    for name, g in groups.items():
        rep = max(g["url_counts"], key=g["url_counts"].get) if g["url_counts"] else ""
        items.append({"name": name, "url": "https://" + rep if rep else "", **finalize(g["agg"])})
    items.sort(key=lambda x: x["cost"], reverse=True)
    unmatched_final = finalize(unmatched)
    if unmatched_final["clicks"] or unmatched_final["impressions"]:
        items.append({"name": "其他（未归属）", "url": "", **unmatched_final})
    return items


KEY_LINKS_FILE = os.path.join(DATA_DIR, "key_links.json")

# 市场标签（广告系列名 us/eu 判定 + 链接域名归属）
MARKET_LABEL = {"US": "美国", "EU": "欧洲", "CA": "加拿大", "AU": "澳大利亚",
                "DE": "德国站", "UK": "英国站", "FR": "法国站", "IT": "意大利站", "NA": "未识别"}
MARKET_ORDER = ["US", "EU", "CA", "AU", "DE", "UK", "FR", "IT", "NA"]

_host_market_cache = {}


def load_key_links():
    """重点链接清单（data/monitor/key_links.json），按 mtime+size 缓存。"""
    if not os.path.exists(KEY_LINKS_FILE):
        return {}
    try:
        st = os.stat(KEY_LINKS_FILE)
    except OSError:
        return {}
    sig = (st.st_mtime, st.st_size)
    cached = _MODULE_CACHE.get("__key_links__")
    if cached and cached[0] == sig[0] and cached[1] == sig[1]:
        return cached[2]
    try:
        with open(KEY_LINKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    _MODULE_CACHE["__key_links__"] = (sig[0], sig[1], data)
    return data


def _url_match_keys(url):
    """一条清单链接生成多个匹配前缀：
    ①完整规范化 URL；②域名 + /products/<slug>；③域名 + /collections/<slug>。
    这样 /collections/general-filaments/products/xxx 也能匹配实际投放的 /products/xxx。"""
    n = norm_url(url)
    if not n:
        return []
    keys = [n]
    host = n.split("/", 1)[0]
    for seg in ("/products/", "/collections/"):
        if seg in n:
            tail = n.split(seg, 1)[1]
            if tail:
                keys.append(f"{host}{seg}{tail}")
    out = []
    for k in keys:
        if k not in out:
            out.append(k)
    return out


def link_market(url, campaign_name):
    """链接归属市场：全球站按广告系列名（含 us→美国 / eu→欧洲 / ca→加拿大 / au→澳大利亚）；
    德/英/法/意域名直接按站点归属；识别不出返回 NA。"""
    n = norm_url(url)
    host = n.split("/", 1)[0] if n else ""
    hit = _host_market_cache.get(host)
    if hit is None:
        hit = ""
        if host.endswith("store.sunlu.com"):
            sub = host[:-len("store.sunlu.com")].rstrip(".")
            hit = {"": "GLOBAL", "de": "DE", "uk": "UK", "fr": "FR", "it": "IT"}.get(sub, "GLOBAL")
        elif host in ("sunlu.com", "www.sunlu.com"):
            hit = "GLOBAL"
        else:
            hit = {"sunlu.de": "DE", "sunlu.com.de": "DE", "sunlu.co.uk": "UK",
                   "sunlu.fr": "FR", "sunlu.it": "IT"}.get(host, "GLOBAL")
        _host_market_cache[host] = hit
    if hit != "GLOBAL":
        return hit
    return global_region(campaign_name) or "NA"


def _file_sig(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


# 重点链接命中索引缓存：(module, 数据文件签名, 清单文件签名) -> {记录下标: (品类, 名称)}
_KL_MATCH_CACHE = {}
_KL_MATCH_LOCK = threading.Lock()


def _key_link_maps():
    """清单 -> (exact, prefix, slugs, all_links, cat_meta)。exact 为完整键精确匹配，
    prefix/slugs 处理 slug 带后缀或子路径的变体。"""
    reg = load_key_links()
    exact, all_links, cat_meta = {}, [], []
    for c in reg.get("categories", []):
        cat_meta.append({"key": c.get("key", ""), "label": c.get("label", ""),
                         "count": len(c.get("links", []))})
        for lk in c.get("links", []):
            item = {"name": lk.get("name", ""), "url": lk.get("url", ""),
                    "category": c.get("key", ""), "category_label": c.get("label", ""),
                    # 所属站点：不写默认全球站；DE/UK/FR/IT 用于各独立站清单
                    "site": (lk.get("site") or reg.get("default_site") or "GLOBAL").upper(),
                    # 地区专属页面：清单里写 market 后，不再看系列名，固定归该市场
                    "market": (lk.get("market") or "").strip().upper(),
                    "market_label": MARKET_LABEL.get((lk.get("market") or "").strip().upper(), "")}
            all_links.append(item)
            # 一条链接可挂多个 URL（同一产品的不同 slug / 套装页），都算这条
            for u in [lk.get("url", "")] + list(lk.get("urls") or []):
                for k in _url_match_keys(u):
                    exact.setdefault(k, item)
    prefix = sorted(exact.items(), key=lambda x: -len(x[0]))
    slugs = tuple(sorted({k.rsplit("/", 1)[-1] for k in exact if k}, key=len, reverse=True))
    return exact, prefix, slugs, all_links, cat_meta


def _key_link_matches(module, exact, prefix, slugs):
    """扫描一个数据模块，返回 {记录下标: item}；按数据/清单文件签名缓存，刷新数据才重算。"""
    key = (module, _file_sig(os.path.join(DATA_DIR, f"{module}.json")), _file_sig(KEY_LINKS_FILE))
    cached = _KL_MATCH_CACHE.get(key)
    if cached is not None:
        return cached
    with _KL_MATCH_LOCK:
        cached = _KL_MATCH_CACHE.get(key)
        if cached is not None:
            return cached
        out = {}
        for i, r in enumerate(load_module(module)):
            n = _norm_url_cached(r.get("final_url", ""))
            if not n:
                continue
            item = exact.get(n)
            if item is None:
                host, _, path = n.partition("/")
                segs = path.split("/") if path else []
                # 候选：域名+前两段（如 /collections/engineering-filaments 的子页）
                #       域名+前三段（如 /collections/xxx/products/yyy）
                #       域名+/products/<slug>、域名+/collections/<slug>（清单写法与实际路径不一致时）
                cands = []
                if len(segs) >= 2:
                    cands.append(f"{host}/{segs[0]}/{segs[1]}")
                if len(segs) >= 3:
                    cands.append(f"{host}/{segs[0]}/{segs[1]}/{segs[2]}")
                slug = segs[-1] if segs else ""
                if slug:
                    cands.append(f"{host}/products/{slug}")
                    cands.append(f"{host}/collections/{slug}")
                for c in cands:
                    item = exact.get(c)
                    if item is not None:
                        break
            if item is None:
                slug = n.rsplit("/", 1)[-1]
                if slug.startswith(slugs):      # 仅少数变体走到前缀兜底
                    for k, it in prefix:
                        if n.startswith(k):
                            item = it
                            break
            if item is not None:
                out[i] = item
        if len(_KL_MATCH_CACHE) > 8:
            _KL_MATCH_CACHE.clear()
        _KL_MATCH_CACHE[key] = out
        return out


def key_links(account, start, end):
    """重点产品链接消耗：按清单链接聚合，按市场（美国/欧洲…）× 品类拆分。
    数据源 final_url（Search/Shopping/DG）+ asset_url（PMax 资产组）两源相加。
    占比 = 该链接 ÷ 当前全部重点链接；覆盖 = 重点链接合计 ÷ 命中账户区间总消耗。"""
    exact, prefix, slugs, all_links, cat_meta = _key_link_maps()

    buckets = {}        # (category, name) -> {market: agg}
    matched_acct = set()
    matched_by_site = {}   # site -> {account_id}
    for module in ("final_url", "asset_url"):
        recs = load_module(module)
        for i, item in _key_link_matches(module, exact, prefix, slugs).items():
            r = recs[i]
            if account != "all" and r["account_id"] != account:
                continue
            if start and r["date"] < start:
                continue
            if end and r["date"] > end:
                continue
            mk = item.get("market") or link_market(r.get("final_url", ""), r.get("campaign_name", ""))
            b = buckets.setdefault((item["site"], item["category"], item["name"]), {})
            add_agg(b.setdefault(mk, new_agg()), r)
            matched_acct.add(r["account_id"])
            matched_by_site.setdefault(item["site"], set()).add(r["account_id"])

    def pack(agg):
        if not agg:
            return {"impressions": 0, "clicks": 0, "cost": 0, "conversions": 0, "conv_value": 0,
                    "cpc": 0, "ctr": 0, "roas": 0, "cpa": 0}
        return finalize(agg)

    links_out, market_tot, grand = [], {}, new_agg()
    for item in all_links:
        by = buckets.get((item["site"], item["category"], item["name"]), {})
        tot = new_agg()
        for mk, agg in by.items():
            add_agg(tot, agg)
            add_agg(market_tot.setdefault(mk, new_agg()), agg)
        add_agg(grand, tot)
        row = dict(item)
        row["by_market"] = {mk: pack(agg) for mk, agg in by.items()}
        row["total"] = pack(tot)
        row["active"] = bool(tot["cost_micros"] or tot["clicks"])
        links_out.append(row)

    links_out.sort(key=lambda x: (-x["total"]["cost"], x["category"], x["name"]))
    markets = [{"key": mk, "label": MARKET_LABEL.get(mk, mk), **pack(market_tot[mk])}
               for mk in MARKET_ORDER if mk in market_tot]

    # 分母：命中账户在区间内的总消耗（daily 与 final_url+asset_url 合计一致）
    # 同时按站点拆一份，供前端切到德国站/英国站时用各自口径
    acct_cost = {}
    if matched_acct:
        for r in filter_records("daily", account, start, end):
            if r["account_id"] in matched_acct:
                acct_cost[r["account_id"]] = acct_cost.get(r["account_id"], 0) + r.get("cost_micros", 0)
    denominator = sum(acct_cost.values()) / 1e6

    g = pack(grand)
    site_cov = {}
    for s, accts in matched_by_site.items():
        den = sum(acct_cost.get(a, 0) for a in accts) / 1e6
        cost = sum(l["total"]["cost"] for l in links_out if l["site"] == s)
        site_cov[s] = {"denominator": round(den, 2),
                       "pct": round(cost / den * 100, 1) if den else None,
                       "accounts": len(accts)}
    cat_out = []
    for c in cat_meta:
        rows = [l for l in links_out if l["category"] == c["key"]]
        cat_out.append({**c, "active": sum(1 for l in rows if l["active"]),
                        "cost": round(sum(l["total"]["cost"] for l in rows), 2)})
    return {
        "updated": load_key_links().get("updated", ""),
        "categories": cat_out,
        "links": links_out,
        "markets": markets,
        "live_markets": [m for m in markets if m["cost"] or m["clicks"]],
        "total": g,
        "coverage": {
            "denominator": round(denominator, 2),
            "pct": round(g["cost"] / denominator * 100, 1) if denominator else None,
            "accounts": len(matched_acct),
        },
        "coverage_by_site": site_cov,
        "sites": {s: {"count": sum(1 for l in links_out if l["site"] == s),
                      "cost": round(sum(l["total"]["cost"] for l in links_out if l["site"] == s), 2)}
                  for s in sorted({l["site"] for l in links_out})},
    }


def final_url_detail(account, start, end):
    """落地页消耗明细：按「广告系列 × Final URL」展示。
    规则：①只展示筛选范围内有消耗的广告系列；
    ②PMax 启用中的资产组，其投放 URL 全部展示（含无消耗）；
    ③已关闭的资产组只展示范围内有消耗的 URL。"""
    recs = filter_records("final_url", account, start, end)
    recs += filter_records("asset_url", account, start, end)

    groups = {}
    asset_names = {}
    for r in recs:
        camp = r.get("campaign_name", "")
        url = r.get("final_url") or ""
        key = (camp, url, r.get("channel", ""))
        g = groups.setdefault(key, new_agg())
        add_agg(g, r)
        if r.get("asset_group"):
            asset_names.setdefault(key, set()).add(r["asset_group"])

    camp_cost = {}
    for (camp, _u, _ch), g in groups.items():
        camp_cost[camp] = camp_cost.get(camp, 0) + g["cost_micros"]

    items = []
    for (camp, url, ch), g in groups.items():
        if camp_cost.get(camp, 0) <= 0:   # 无消耗的系列整体不展示
            continue
        if g["cost_micros"] <= 0:         # 无消耗的行不直接展示（启用中的 PMax 资产组 URL 由下方补全）
            continue
        items.append({"campaign_name": camp, "final_url": url or "(无 URL)",
                      "channel": ch, "site": site_of(url), **finalize(g)})

    # PMax 启用中的资产组：投放 URL 全部补全（即使范围内无消耗）
    existing = {(it["campaign_name"], it["final_url"]) for it in items}
    for a in load_asset_groups():
        if account != "all" and a["account_id"] != account:
            continue
        if a.get("channel") != "PERFORMANCE_MAX" or a.get("status") != "ENABLED":
            continue
        camp, urls = a.get("campaign_name", ""), a.get("final_urls") or []
        if not camp or not urls or camp_cost.get(camp, 0) <= 0:
            continue
        url = urls[0]
        ch = a["channel"]
        if a.get("asset_group"):
            asset_names.setdefault((camp, url, ch), set()).add(a["asset_group"])
        if (camp, url) in existing:
            continue
        existing.add((camp, url))
        items.append({"campaign_name": camp, "final_url": url, "channel": "PERFORMANCE_MAX",
                      "site": site_of(url), "impressions": 0, "clicks": 0, "cost": 0,
                      "conversions": 0, "conv_value": 0, "cpc": 0, "ctr": 0, "roas": 0, "cpa": 0})

    for item in items:
        key = (item["campaign_name"], item["final_url"], item["channel"])
        item["asset_groups"] = sorted(asset_names.get(key, ()))
    items.sort(key=lambda x: (-x["cost"], x["campaign_name"], x["final_url"]))
    return items


def kpis(account, start, end):
    recs = filter_records("daily", account, start, end)
    a = new_agg()
    for r in recs:
        add_agg(a, r)
    return finalize(a)


WEEK_DAYS = [("MONDAY", "周一"), ("TUESDAY", "周二"), ("WEDNESDAY", "周三"),
             ("THURSDAY", "周四"), ("FRIDAY", "周五"), ("SATURDAY", "周六"),
             ("SUNDAY", "周日")]


def weekly_budget():
    """各账户周一~周日投放预算：按启用中系列的 ad_schedule 投放日汇总。
    预算口径沿用 budget.json（只计启用中系列、共享预算按预算 ID 去重）；
    系列未设置投放时段视为 7 天全天投放。
    按系列名分类一次返回 3 套（全部/转化/流量），前端下拉切换不额外请求、不耗 API 额度。
    分类口径与「各站点广告类型预算」「全球站国家预算」一致：系列名含"转化"/"流量"。"""
    budgets = load_module("budget")
    sched = load_module("ad_schedule")
    days_by = {(r["account_id"], str(r["campaign_id"])): set(r.get("days") or []) for r in sched}
    records = []
    for kind, kw in (("all", None), ("conv", "转化"), ("traffic", "流量")):
        names, full, cells = {}, {}, {}
        for r in budgets:
            if kw and kw not in (r.get("campaign_name") or ""):
                continue
            aid = r["account_id"]
            amt = r.get("budget_micros", 0) / 1e6
            names[aid] = r.get("account_name", aid)
            full[aid] = full.get(aid, 0) + amt
            days = days_by.get((aid, str(r["campaign_id"])))   # None = 未设置 → 7 天
            for dk, _ in WEEK_DAYS:
                if days is None or dk in days:
                    cells[(dk, aid)] = cells.get((dk, aid), 0) + amt
        for dk, label in WEEK_DAYS:
            for aid in sorted(full, key=lambda x: -full[x]):
                records.append({"kind": kind, "day": label, "day_key": dk, "account_id": aid,
                                "account_name": names.get(aid, aid),
                                "budget": round(cells.get((dk, aid), 0), 2),
                                "full_budget": round(full[aid], 2)})
    return {"records": records, "has_schedule": bool(sched), "kinds": ["all", "conv", "traffic"]}


def budget_progress():
    """各账户预算 / 当日消耗 / 消耗进度 / 当日时间进度（北京时间24小时制）"""
    now = datetime.datetime.now()  # 机器为北京时间 GMT+8
    today = now.strftime("%Y-%m-%d")
    time_p = round((now.hour * 3600 + now.minute * 60 + now.second) / 86400, 4)

    budgets, bupd = {}, ""
    bpath = os.path.join(DATA_DIR, "budget.json")
    if os.path.exists(bpath):
        try:
            for r in json.load(open(bpath, encoding="utf-8")).get("records", []):
                budgets[r["account_id"]] = budgets.get(r["account_id"], 0) + r.get("budget_micros", 0)
                bupd = max(bupd, r.get("updated", ""))
        except (json.JSONDecodeError, OSError):
            pass

    # 当日消耗：daily 记录里 date == 今天
    today_cost = {}
    for r in load_module("daily"):
        if r["date"] != today:
            continue
        today_cost[r["account_id"]] = today_cost.get(r["account_id"], 0) + r["cost_micros"]

    items = []
    with open(os.path.join(SCRIPT_DIR, "accounts.json"), encoding="utf-8") as f:
        accounts = json.load(f)["accounts"]
    for a in accounts:
        aid = a["id"].replace("-", "")
        b = {"budget_micros": budgets.get(aid, 0), "updated": bupd}
        cost = today_cost.get(aid, 0) / 1e6
        budget = b.get("budget_micros", 0) / 1e6
        items.append({
            "account_id": aid, "account_name": a["name"],
            "budget": round(budget, 2),
            "cost_today": round(cost, 2),
            "spend_progress": round(cost / budget, 4) if budget else None,
            "budget_updated": b.get("updated", ""),
        })
    return {"date": today, "time_progress": time_p, "records": items}


CHANNEL_NAMES = {
    "SEARCH": "Search 搜索", "PERFORMANCE_MAX": "PMax", "DEMAND_GEN": "Demand Gen",
    "SHOPPING": "Shopping", "DISPLAY": "Display", "VIDEO": "Video",
    "MULTI_CHANNEL": "Multi-Channel", "UNKNOWN": "未知", "APP": "App",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/api/refresh":
            if refresh_status["running"]:
                self._json({"status": "already_running"})
                return
            refresh_status.update({"running": True, "started_at": datetime.datetime.now().isoformat(timespec='seconds'),
                                   "finished_at": None, "ok": None, "output_tail": ""})

            def run():
                try:
                    p = subprocess.run([PYTHON, os.path.join(SCRIPT_DIR, "monitor_fetch.py")],
                                       capture_output=True, text=True, timeout=1800)
                    tail = (p.stdout or "")[-2000:] + ("\n" + p.stderr[-500:] if p.stderr else "")
                    refresh_status.update({"running": False, "finished_at": datetime.datetime.now().isoformat(timespec='seconds'),
                                           "ok": p.returncode == 0, "output_tail": tail[-2000:]})
                except Exception as e:
                    refresh_status.update({"running": False, "finished_at": datetime.datetime.now().isoformat(timespec='seconds'),
                                           "ok": False, "output_tail": str(e)})
            threading.Thread(target=run, daemon=True).start()
            self._json({"status": "started"})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            try:
                with open(os.path.join(SCRIPT_DIR, "monitor.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self._json({"error": "monitor.html 不存在"}, 404)

        elif parsed.path == "/favicon.svg":
            try:
                with open(os.path.join(SCRIPT_DIR, "favicon.svg"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except FileNotFoundError:
                self.send_error(404)

        elif parsed.path == "/api/meta":
            with open(os.path.join(SCRIPT_DIR, "accounts.json"), "r", encoding="utf-8") as f:
                accounts = json.load(f)["accounts"]
            self._json({"accounts": [{"id": a["id"].replace("-", ""), "name": a["name"], "country": a["country"]} for a in accounts]})

        elif parsed.path == "/api/data":
            module = qs.get("module", ["daily"])[0]
            account = qs.get("account", ["all"])[0]
            start = qs.get("start", [""])[0]
            end = qs.get("end", [""])[0]
            if module == "channel":
                self._json({"records": channel_breakdown(account, start, end)})
            elif module == "kpis":
                self._json(kpis(account, start, end))
            elif module == "budget":
                self._json(budget_progress())
            elif module == "weekly_budget":
                self._json(weekly_budget())
            elif module == "budget_channel":
                self._json({"records": load_module("budget")})
            elif module == "daily":
                self._json({"records": aggregate("daily", account, start, end)})
            elif module == "final_url":
                self._json({"records": final_url_detail(account, start, end)})
            elif module in ("keyword", "search_term", "geo"):
                breakdown = qs.get("breakdown", [""])[0] == "ad_group"
                self._json({"records": aggregate(module, account, start, end, ad_group_breakdown=breakdown)})
            elif module == "bf_links":
                self._json({"records": bf_links(account, start, end)})
            elif module == "key_links":
                self._json(key_links(account, start, end))
            elif module == "campaigns":
                self._json(campaign_board(account, start, end))
            elif module == "product_weekly":
                anchor = qs.get("anchor", [""])[0]
                weeks = qs.get("weeks", ["5"])[0]
                enabled_only = qs.get("enabled", ["0"])[0] == "1"
                self._json(product_weekly(account, anchor, weeks, enabled_only))
            elif module == "shopify_weekly":
                anchor = qs.get("anchor", [""])[0]
                weeks = qs.get("weeks", ["5"])[0]
                self._json(shopify_weekly(account, anchor, weeks))
            else:
                self._json({"error": f"未知 module: {module}"}, 400)

        elif parsed.path == "/api/refresh_status":
            out = dict(refresh_status)
            try:
                with open(QUOTA_FILE, "r", encoding="utf-8") as f:
                    out["quota"] = json.load(f)
            except (OSError, json.JSONDecodeError):
                pass
            self._json(out)

        elif parsed.path == "/api/freshness":
            self._json(freshness())

        else:
            self._json({"error": "not found"}, 404)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def warm_cache():
    """启动后台预热：把常用大文件先解析进内存缓存，用户首次访问即命中热缓存。"""
    for m in ("daily", "geo", "budget", "budget_channel", "ad_schedule",
              "keyword", "search_term", "final_url", "asset_url",
              "asset_groups", "url_names", "shopify_orders"):
        try:
            load_module(m)
        except Exception:
            pass
    # 重点链接命中索引（扫 final_url/asset_url 各一遍，约 3~4s；放后台线程，避免首个请求等待）
    try:
        exact, prefix, slugs, _links, _cats = _key_link_maps()
        for m in ("final_url", "asset_url"):
            _key_link_matches(m, exact, prefix, slugs)
    except Exception:
        pass


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    print(f"广告监测服务已启动: http://localhost:{PORT}")
    threading.Thread(target=warm_cache, daemon=True).start()
    with Server(("0.0.0.0", PORT), Handler) as httpd:
        httpd.serve_forever()
