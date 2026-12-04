#!/usr/bin/env python3
"""
广告监测智能体 - 数据抓取脚本
按天抓取 5 类原始数据（广告类型消耗由 campaign 日数据推导）：
  daily      : campaign × 日期（含 advertising_channel_type）→ 总消耗/类型消耗数据源
  final_url  : ad_group_ad × Final URL
  asset_url  : asset_group × Final URL（PMax 专用，无广告组）
  keyword    : ad_group_criterion(KEYWORD, 仅 SEARCH)
  search_term: search_term_view Top 500/天
  geo        : user_location_view 国家消耗
存储格式统一 {records:[...]}，按唯一键去重合并，存 data/monitor/
用法:
  python3 monitor_fetch.py                     # 抓取昨天 + 今天(部分)
  python3 monitor_fetch.py 2026-11-01 2026-11-18  # 指定日期范围(回填)
"""
import subprocess, json, sys, os, time, datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "google_ads_config.json")
ACCOUNTS_FILE = os.path.join(SCRIPT_DIR, "accounts.json")
DATA_DIR = os.path.join(SCRIPT_DIR, "data", "monitor")
GEO_CACHE_FILE = os.path.join(DATA_DIR, "geo_names.json")
PROXY = os.environ.get("MONITOR_PROXY", "http://127.0.0.1:7897")
SEARCH_TERM_TOP_N = 500

os.makedirs(DATA_DIR, exist_ok=True)

with open(CONFIG_FILE, "r") as f:
    CONFIG = json.load(f)
with open(ACCOUNTS_FILE, "r") as f:
    ACCOUNTS = json.load(f)["accounts"]

DEVELOPER_TOKEN = CONFIG["developer_token"]
CLIENT_ID = CONFIG["client_id"]
CLIENT_SECRET = CONFIG["client_secret"]


def curl_request(method, url, headers=None, data=None):
    cmd = ["curl", "-sk", "--proxy", PROXY, "-X", method, url,
           "--connect-timeout", "15", "--max-time", "120"]
    if headers:
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
    if data:
        cmd.extend(["-d", json.dumps(data)])
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
    return result.stdout


def get_access_token():
    body = (f"client_id={CLIENT_ID}&client_secret={CLIENT_SECRET}"
            f"&refresh_token={CONFIG['refresh_token']}&grant_type=refresh_token")
    cmd = ["curl", "-sk", "--proxy", PROXY, "-X", "POST",
           "https://oauth2.googleapis.com/token", "-d", body,
           "--connect-timeout", "15", "--max-time", "30"]
    for attempt in range(5):
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        try:
            resp = json.loads(result.stdout)
            if "access_token" in resp:
                return resp["access_token"]
        except json.JSONDecodeError:
            pass
        print(f"   Token 重试 {attempt+1}/5: {result.stdout[:150]}")
        time.sleep(2)
    raise Exception("获取 access_token 失败")


class QuotaExhausted(Exception):
    """Google Ads API 每日操作配额耗尽（explorer access），需等待 retryDelay 后恢复"""
    def __init__(self, retry_seconds):
        self.retry_seconds = retry_seconds
        super().__init__(f"API 每日操作配额耗尽，约 {retry_seconds // 60} 分钟后恢复")


def query_ads(query, access_token, customer_id):
    """GAQL 查询，自动翻页（nextPageToken），带重试"""
    url = f"https://googleads.googleapis.com/v23/customers/{customer_id}/googleAds:search"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "developer-token": DEVELOPER_TOKEN,
        "login-customer-id": customer_id,
        "Content-Type": "application/json",
    }
    all_results, page_token = [], None
    for attempt in range(5):
        body = {"query": query}
        if page_token:
            body["pageToken"] = page_token
        stdout = curl_request("POST", url, headers=headers, data=body)
        if not stdout.strip():
            if attempt < 4:
                time.sleep(2)
                continue
            raise Exception("空响应")
        try:
            resp = json.loads(stdout)
        except json.JSONDecodeError:
            if attempt < 4:
                time.sleep(2)
                continue
            raise
        if "error" in resp:
            msg = resp["error"].get("message", "")[:200]
            low = msg.lower()
            # 从 GoogleAdsFailure 里解析 retryDelay（配额耗尽时 Google 会给出恢复等待秒数）
            retry_s = 0
            try:
                for det in resp["error"].get("details", []):
                    for e in det.get("errors", []):
                        qd = e.get("details", {}).get("quotaErrorDetails", {})
                        rd = qd.get("retryDelay", "")
                        if isinstance(rd, str) and rd.endswith("s"):
                            retry_s = max(retry_s, int(float(rd[:-1])))
                        rname = qd.get("rateName", "")
            except (ValueError, AttributeError, TypeError):
                rname = ""
            if ("exhausted" in low or "quota" in low) and retry_s >= 60:
                # 每日操作配额耗尽：等待时间以分钟/小时计，重试无意义，直接快速失败
                raise QuotaExhausted(retry_s)
            if "exhausted" in low or "quota" in low or "rate" in low:
                # 短时突发限流：温和退避重试（不无限等）
                wait = min(20, 3 * (attempt + 1))
                print(f"   ⏳ API 短时限流，{wait}s 后重试 {attempt+1}/5: {msg}")
                if attempt < 4:
                    time.sleep(wait)
                    continue
            if attempt < 4:
                print(f"   ⚠️ 查询重试 {attempt+1}/5: {msg}")
                time.sleep(2)
                continue
            raise Exception(f"GAQL 错误: {msg}")
        all_results.extend(resp.get("results", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            time.sleep(0.5)  # 请求间隔，降低限流概率
            return all_results
    return all_results


# ---------------- GAQL 查询定义 ----------------
M_BASE = ("metrics.impressions, metrics.clicks, metrics.cost_micros, "
          "metrics.conversions, metrics.conversions_value")

QUERIES = {
    "daily": lambda d: f"""
        SELECT campaign.id, campaign.name, campaign.status,
               campaign.advertising_channel_type, {M_BASE}
        FROM campaign
        WHERE segments.date = '{d}'
        ORDER BY metrics.cost_micros DESC""",
    "final_url": lambda d: f"""
        SELECT ad_group_ad.ad.id, ad_group_ad.ad.type, ad_group_ad.ad.final_urls,
               ad_group.name, campaign.name, campaign.advertising_channel_type, {M_BASE}
        FROM ad_group_ad
        WHERE segments.date = '{d}'
          AND campaign.status IN ('ENABLED', 'PAUSED')
        ORDER BY metrics.cost_micros DESC""",
    "keyword": lambda d: f"""
        SELECT ad_group_criterion.criterion_id, ad_group_criterion.keyword.text,
               ad_group_criterion.keyword.match_type, ad_group.name, campaign.name, {M_BASE}
        FROM keyword_view
        WHERE segments.date = '{d}'
          AND campaign.advertising_channel_type = 'SEARCH'
          AND metrics.impressions > 0
        ORDER BY metrics.cost_micros DESC
        LIMIT {SEARCH_TERM_TOP_N}""",
    "search_term": lambda d: f"""
        SELECT search_term_view.search_term, search_term_view.ad_group,
               ad_group.name, campaign.name, campaign.advertising_channel_type, {M_BASE}
        FROM search_term_view
        WHERE segments.date = '{d}'
        ORDER BY metrics.cost_micros DESC
        LIMIT {SEARCH_TERM_TOP_N}""",
    "geo": lambda d: f"""
        SELECT user_location_view.country_criterion_id,
               campaign.id, campaign.name, {M_BASE}
        FROM user_location_view
        WHERE segments.date = '{d}'
        ORDER BY metrics.cost_micros DESC""",
    # PMax 没有广告组/广告，Final URL 从 asset_group（资产组）取
    "asset_url": lambda d: f"""
        SELECT asset_group.id, asset_group.name, asset_group.status, asset_group.final_urls,
               campaign.name, campaign.advertising_channel_type, {M_BASE}
        FROM asset_group
        WHERE segments.date = '{d}'
          AND campaign.advertising_channel_type = 'PERFORMANCE_MAX'
        ORDER BY metrics.cost_micros DESC""",
}

BUDGET_QUERY = """
    SELECT campaign.id, campaign.name, campaign.status,
           campaign.advertising_channel_type,
           campaign_budget.id, campaign_budget.amount_micros
    FROM campaign
    WHERE campaign_budget.amount_micros > 0"""

ASSET_GROUP_QUERY = """
    SELECT asset_group.id, asset_group.name, asset_group.status, asset_group.final_urls,
           campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type
    FROM asset_group
    WHERE campaign.advertising_channel_type = 'PERFORMANCE_MAX'
      AND campaign.status IN ('ENABLED', 'PAUSED')"""

# 投放时间（ad schedule）：同一系列一天可能有多段，只取 day_of_week 汇总成"有投放的星期集合"
# 未出现在此结果里的启用系列 = 未设置投放时段，视为一周 7 天全天投放
AD_SCHEDULE_QUERY = """
    SELECT campaign.id, campaign.name, campaign.status,
           campaign_criterion.ad_schedule.day_of_week
    FROM campaign_criterion
    WHERE campaign_criterion.type = 'AD_SCHEDULE'
      AND campaign.status = 'ENABLED'"""


# ---------------- 存储层 ----------------
def rec_key(module, rec):
    if module == "daily":
        return (rec["account_id"], rec["date"], rec["campaign_id"])
    if module == "final_url":
        return (rec["account_id"], rec["date"], rec["ad_id"], rec["final_url"])
    if module == "asset_url":
        return (rec["account_id"], rec["date"], rec["asset_group_id"], rec["final_url"])
    if module == "keyword":
        return (rec["account_id"], rec["date"], rec["criterion_id"])
    if module == "search_term":
        return (rec["account_id"], rec["date"], rec["search_term"], rec["ad_group"])
    if module == "geo":
        # 保留系列维度，支持按转化/流量拆分；老数据无 campaign_id 时为 ""
        return (rec["account_id"], rec["date"], rec["criterion_id"], str(rec.get("campaign_id", "")))
    return None


def dedupe_sum(module, records):
    """同唯一键的多行先加总再存（user_location_view 会把同一国家拆成多行返回）"""
    agg = {}
    for r in records:
        k = rec_key(module, r)
        if k in agg:
            a = agg[k]
            for f in ("impressions", "clicks", "cost_micros"):
                a[f] += r[f]
            for f in ("conversions", "conversions_value"):
                a[f] = round(a[f] + r[f], 2)
        else:
            agg[k] = dict(r)
    return list(agg.values())


_module_store = {}  # 单轮抓取进程内的文件缓存：每个模块只读一次、只写一次（final_url/asset_url 已超百 MB，逐账户读写太慢）


def save_module(module, new_records):
    """按 {records:[...]} 格式合并去重保存；一轮进程内缓存于 _module_store"""
    path = os.path.join(DATA_DIR, f"{module}.json")
    if module not in _module_store:
        existing = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    existing = json.load(f).get("records", [])
            except (json.JSONDecodeError, OSError):
                existing = []
        _module_store[module] = {rec_key(module, r): r for r in existing}
    merged = _module_store[module]
    for r in new_records:
        merged[rec_key(module, r)] = r
    # 仅更新内存；一轮结束后由 flush_modules 一次性落盘（避免百 MB 文件反复写 48 次）
    return len(new_records), len(merged)


def flush_modules():
    """进程结束时把缓存中的所有模块一次性落盘（main 的 finally 中调用）"""
    for module, merged in _module_store.items():
        path = os.path.join(DATA_DIR, f"{module}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"records": list(merged.values())}, f, ensure_ascii=False)
        print(f"   💾 {module}.json 已落盘: {len(merged)} 条")


def load_geo_names():
    if os.path.exists(GEO_CACHE_FILE):
        try:
            with open(GEO_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_geo_names(names):
    with open(GEO_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(names, f, ensure_ascii=False, indent=2)


def resolve_geo_names(access_token, customer_ids, needed_ids):
    """通过 geo_target_constant 解析国家名，带本地缓存"""
    cache = load_geo_names()
    # 每个账户单独查询它遇到的未知 id
    for cust_id in customer_ids:
        unk = [str(i) for i in needed_ids if str(i) not in cache and int(i) > 0]
        if not unk:
            continue
        rns = ",".join(f"'geoTargetConstants/{i}'" for i in unk)
        q = (f"SELECT geo_target_constant.resource_name, geo_target_constant.name, "
             f"geo_target_constant.country_code FROM geo_target_constant "
             f"WHERE geo_target_constant.resource_name IN ({rns})")
        try:
            for row in query_ads(q, access_token, cust_id):
                rn = row["geoTargetConstant"]["resourceName"].split("/")[-1]
                cache[rn] = {"name": row["geoTargetConstant"].get("name", ""),
                             "code": row["geoTargetConstant"].get("countryCode", "")}
        except Exception as e:
            print(f"   geo 名解析失败({cust_id}): {e}")
        time.sleep(0.3)
    save_geo_names(cache)
    return cache


# ---------------- 主流程 ----------------
def fetch_budgets(token):
    """抓取各账户「启用中系列」的系列级预算明细，共享预算按预算 ID 去重（只记在第一个系列上）"""
    now = datetime.datetime.now().isoformat(timespec="seconds")
    out = []
    for acc in ACCOUNTS:
        cust = acc["id"].replace("-", "")
        name = acc["name"]
        try:
            rows = query_ads(BUDGET_QUERY, token, cust)
            seen_budgets, recs = {}, []
            for r in rows:
                if r["campaign"]["status"] != "ENABLED":
                    continue
                c, cb = r["campaign"], r["campaignBudget"]
                bid = cb["id"]
                if bid in seen_budgets:
                    continue
                seen_budgets[bid] = int(cb.get("amountMicros", 0))
                recs.append({
                    "account_id": cust, "account_name": name,
                    "campaign_id": str(c["id"]), "campaign_name": c.get("name", ""),
                    "channel": c.get("advertisingChannelType", ""),
                    "budget_id": bid, "budget_micros": seen_budgets[bid],
                    "updated": now})
            total = sum(seen_budgets.values())
            out.extend(recs)
            print(f"   💰 {name} 启用中系列预算: ${total/1e6:,.2f} ({len(seen_budgets)} 个预算 / {len(recs)} 个系列)")
        except Exception as e:
            print(f"   ⚠️ 预算查询失败({name}): {str(e)[:100]}")
    if out:
        with open(os.path.join(DATA_DIR, "budget.json"), "w", encoding="utf-8") as f:
            json.dump({"records": out}, f, ensure_ascii=False, indent=1)
    return len(out)


def fetch_asset_groups(token):
    """抓取各账户 PMax 资产组清单快照（含启用状态与投放 URL，无日期过滤，每轮刷新覆盖）"""
    now = datetime.datetime.now().isoformat(timespec="seconds")
    out = []
    for acc in ACCOUNTS:
        cust = acc["id"].replace("-", "")
        name = acc["name"]
        try:
            rows = query_ads(ASSET_GROUP_QUERY, token, cust)
            for r in rows:
                ag, c = r["assetGroup"], r["campaign"]
                out.append({
                    "account_id": cust, "account_name": name,
                    "asset_group_id": str(ag["id"]),
                    "asset_group": ag.get("name", ""),
                    "status": ag.get("status", ""),
                    "final_urls": ag.get("finalUrls", []),
                    "campaign_id": str(c["id"]),
                    "campaign_name": c.get("name", ""),
                    "channel": c.get("advertisingChannelType", ""),
                    "updated": now})
            print(f"   🧩 {name} PMax 资产组: {len(rows)} 个")
        except Exception as e:
            print(f"   ⚠️ 资产组清单查询失败({name}): {str(e)[:100]}")
    if out:
        with open(os.path.join(DATA_DIR, "asset_groups.json"), "w", encoding="utf-8") as f:
            json.dump({"records": out}, f, ensure_ascii=False, indent=1)
    return len(out)


def fetch_ad_schedules(token):
    """抓取启用中系列的投放时段快照：每个系列一周内有投放的星期集合（每轮覆盖）"""
    now = datetime.datetime.now().isoformat(timespec="seconds")
    out = []
    for acc in ACCOUNTS:
        cust = acc["id"].replace("-", "")
        name = acc["name"]
        try:
            rows = query_ads(AD_SCHEDULE_QUERY, token, cust)
        except QuotaExhausted:
            raise                      # 配额耗尽交给 main 整轮快速中止
        except Exception as e:
            print(f"   ⚠️ 投放时段查询失败({name}): {str(e)[:100]}")
            continue
        by_campaign = {}
        for r in rows:
            sched = (r.get("campaignCriterion") or {}).get("adSchedule") or {}
            day = sched.get("dayOfWeek")
            if not day:
                continue
            cid = str(r["campaign"]["id"])
            if cid not in by_campaign:
                by_campaign[cid] = {"account_id": cust, "account_name": name,
                                    "campaign_id": cid,
                                    "campaign_name": r["campaign"].get("name", ""),
                                    "days": set(), "updated": now}
            by_campaign[cid]["days"].add(day)
        for v in by_campaign.values():
            v["days"] = sorted(v["days"])
            out.append(v)
        print(f"   🗓️ {name} 设置投放时段的启用系列: {len(by_campaign)} 个")
    # 无条件覆盖写：本轮确认"无设置"时也要清空旧快照
    with open(os.path.join(DATA_DIR, "ad_schedule.json"), "w", encoding="utf-8") as f:
        json.dump({"records": out}, f, ensure_ascii=False, indent=1)
    return len(out)


def daterange(start_d, end_d):
    d = start_d
    while d <= end_d:
        yield d.isoformat()
        d += datetime.timedelta(days=1)


def main():
    today = datetime.date.today()
    if len(sys.argv) == 3:
        start_d, end_d = (datetime.date.fromisoformat(x) for x in sys.argv[1:3])
    else:
        end_d = today
        start_d = today - datetime.timedelta(days=1)  # 昨天 + 今天(部分)

    dates = list(daterange(start_d, end_d))
    print("=" * 60)
    print(f"  广告监测抓取: {dates[0]} ~ {dates[-1]}  共 {len(dates)} 天")
    print("=" * 60)

    token = get_access_token()
    print("✅ access_token 获取成功\n")

    # 预算快照（每轮刷新都更新）
    print("▶ 抓取各账户每日预算 ...")
    fetch_budgets(token)
    print()

    # PMax 资产组清单快照（每轮刷新都更新）
    print("▶ 抓取各账户 PMax 资产组清单 ...")
    fetch_asset_groups(token)
    print()

    # 投放时段快照（每周预算表用，每轮刷新都更新）
    print("▶ 抓取各账户广告系列投放时段 ...")
    fetch_ad_schedules(token)
    print()

    customer_ids = [a["id"].replace("-", "") for a in ACCOUNTS]
    geo_id_set = set()

    for acc in ACCOUNTS:
        cust = acc["id"].replace("-", "")
        name = acc["name"]
        print(f"▶ 账户 {name} ({cust})")

        # 账户信息（货币以 API 为准）
        try:
            rows = query_ads("SELECT customer.currency_code FROM customer LIMIT 1",
                             token, cust)
            currency = rows[0]["customer"]["currencyCode"] if rows else "?"
        except Exception:
            currency = "?"
        print(f"   货币(API): {currency}")

        for module, qfn in QUERIES.items():
            new_records = []
            for d in dates:
                try:
                    rows = query_ads(qfn(d), token, cust)
                except QuotaExhausted:
                    raise  # 每日配额耗尽：整轮中止，不再做无谓查询
                except Exception as e:
                    print(f"   ⚠️ {module} {d} 查询失败: {str(e)[:100]}")
                    continue
                for row in rows:
                    m = row.get("metrics", {})
                    base = {
                        "account_id": cust,
                        "account_name": name,
                        "date": d,
                        "currency": currency,
                        "impressions": int(m.get("impressions", 0)),
                        "clicks": int(m.get("clicks", 0)),
                        "cost_micros": int(m.get("costMicros", 0)),
                        "conversions": round(float(m.get("conversions", 0)), 2),
                        "conversions_value": round(float(m.get("conversionsValue", 0)), 2),
                    }
                    if module == "daily":
                        c = row["campaign"]
                        rec = {**base, "campaign_id": str(c["id"]),
                               "campaign_name": c.get("name", ""),
                               "channel": c.get("advertisingChannelType", "")}
                    elif module == "final_url":
                        ad = row["adGroupAd"]["ad"]
                        urls = ad.get("finalUrls", [""])
                        rec = {**base, "ad_id": str(ad["id"]),
                               "ad_type": ad.get("type", ""),
                               "final_url": urls[0] if urls else "",
                               "ad_group": row.get("adGroup", {}).get("name", ""),
                               "campaign_name": row.get("campaign", {}).get("name", ""),
                               "channel": row.get("campaign", {}).get("advertisingChannelType", "")}
                    elif module == "asset_url":
                        ag = row["assetGroup"]
                        urls = ag.get("finalUrls", [])
                        rec = {**base, "asset_group_id": str(ag["id"]),
                               "asset_group": ag.get("name", ""),
                               "asset_group_status": ag.get("status", ""),
                               "final_url": urls[0] if urls else "",
                               "campaign_name": row.get("campaign", {}).get("name", ""),
                               "channel": row.get("campaign", {}).get("advertisingChannelType", "")}
                    elif module == "keyword":
                        k = row["adGroupCriterion"]["keyword"]
                        rec = {**base, "criterion_id": str(row["adGroupCriterion"]["criterionId"]),
                               "keyword": k.get("text", ""),
                               "match_type": k.get("matchType", ""),
                               "ad_group": row.get("adGroup", {}).get("name", ""),
                               "campaign_name": row.get("campaign", {}).get("name", "")}
                    elif module == "search_term":
                        rec = {**base, "search_term": row["searchTermView"].get("searchTerm", ""),
                               "ad_group": row.get("adGroup", {}).get("name", ""),
                               "campaign_name": row.get("campaign", {}).get("name", ""),
                               "channel": row.get("campaign", {}).get("advertisingChannelType", "")}
                    elif module == "geo":
                        gid = int(row["userLocationView"].get("countryCriterionId", 0))
                        rec = {**base, "criterion_id": gid,
                               "campaign_id": str(row.get("campaign", {}).get("id", "")),
                               "campaign_name": row.get("campaign", {}).get("name", "")}
                        if gid > 0:
                            geo_id_set.add(gid)
                    new_records.append(rec)
            n_new, n_total = save_module(module, dedupe_sum(module, new_records))
            print(f"   ✅ {module}: 新增/更新 {n_new} 条, 累计 {n_total} 条")
        print()

    # 解析国家名
    if geo_id_set:
        print(f"▶ 解析 {len(geo_id_set)} 个国家 geo_target_constant ...")
        names = resolve_geo_names(token, customer_ids, geo_id_set)
        print(f"   ✅ 国家名缓存共 {len(names)} 条")

    print("\n🎉 抓取完成")


def write_quota_status(retry_s):
    """把配额耗尽状态写到 data/monitor/quota_status.json，供服务端/前端读取展示"""
    path = os.path.join(DATA_DIR, "quota_status.json")
    now = datetime.datetime.now()
    recover = now + datetime.timedelta(seconds=retry_s)
    data = {"exhausted": True, "retry_seconds": retry_s,
            "detected_at": now.strftime("%H:%M"), "recover_at": recover.strftime("%H:%M"),
            "scope": "explorer access 每日操作配额"}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return data


if __name__ == "__main__":
    try:
        main()
        # 成功抓取：清除配额告警
        try:
            with open(os.path.join(DATA_DIR, "quota_status.json"), "w", encoding="utf-8") as _f:
                json.dump({"exhausted": False}, _f)
        except OSError:
            pass
        # 店铺订单抓取（与广告共用一轮刷新；失败不影响广告数据）
        try:
            import shopify_fetch
            print("\n" + "=" * 60)
            if len(sys.argv) == 3:
                shopify_fetch.main(sys.argv[1], sys.argv[2])
            else:
                shopify_fetch.main()
        except SystemExit:
            raise
        except Exception as _e:
            print(f"\n⚠️ Shopify 店铺订单抓取失败（不影响广告数据）: {_e}")
    except QuotaExhausted as e:
        st = write_quota_status(e.retry_seconds)
        print(f"\n⛔ API 每日操作配额已耗尽（explorer access）。")
        print(f"   Google 要求等待 {e.retry_seconds}s（约 {e.retry_seconds//60} 分钟），预计 {st['recover_at']} 恢复。")
        print(f"   本轮抓取已中止，已有历史数据不受影响；配额恢复后数据会自动补上。")
        sys.exit(3)
    finally:
        flush_modules()
