#!/usr/bin/env python3
"""
Shopify 店铺订单抓取脚本
- 用 client_credentials 换取 24h access token（同事提供的 client_id/secret）
- GraphQL 抓 5 店订单：销售额 / 订单数，金额统一换算 USD
- 全球站按收货国家拆 US / EU / CA / AU
- 落盘 data/monitor/shopify_orders.json，格式 {records:[...]}，按订单 id 去重
用法:
  python shopify_fetch.py                       # 抓昨天 + 今天(部分)
  python shopify_fetch.py 2026-11-01 2026-11-18 # 指定日期范围回填
"""
import subprocess, json, sys, os, datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "shopify_config.json")
ENV_FILE = os.environ.get("SHOPIFY_ENV_FILE") or os.path.join(SCRIPT_DIR, "shopify_token.env")
if not os.path.exists(ENV_FILE):   # 兼容旧路径（企业微信缓存）
    ENV_FILE = r"D:\Users\Documents\WXWork\1688854635747960\Cache\File\2026-11\shopify_token.env"
DATA_DIR = os.path.join(SCRIPT_DIR, "data", "monitor")
OUT_FILE = os.path.join(DATA_DIR, "shopify_orders.json")
FX_CACHE = os.path.join(DATA_DIR, "shopify_fx_cache.json")
PROXY = os.environ.get("MONITOR_PROXY", "http://127.0.0.1:7897")
PAGE_SIZE = 100  # GraphQL orders 每页条数（含少量字段，成本远低于 1000 上限）

with open(CONFIG_FILE, encoding="utf-8") as f:
    CONFIG = json.load(f)
SHOPS = CONFIG["stores"]
API_VER = CONFIG.get("api_version", "2026-07")

# 凭证：优先 env 文件（同事发的），config 里若也写了则覆盖
cred = {}
if os.path.exists(ENV_FILE):
    for line in open(ENV_FILE, encoding="utf-8"):
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            cred[k.strip()] = v.strip()
CLIENT_ID = CONFIG.get("client_id") or cred.get("client_id", "")
CLIENT_SECRET = CONFIG.get("client_secret") or cred.get("client_secret", "")


def curl(url, method="GET", headers=None, data=None, timeout=40):
    cmd = ["curl", "-skL", "--proxy", PROXY, "-X", method, url,
           "--connect-timeout", "15", "--max-time", str(timeout)]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if data is not None:
        cmd += ["-d", data]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 20)
    try:
        return json.loads(r.stdout)
    except Exception:
        return {"_raw": r.stdout[:300], "_err": r.stderr[:200]}


def get_token(shop):
    body = f"grant_type=client_credentials&client_id={CLIENT_ID}&client_secret={CLIENT_SECRET}"
    d = curl(f"https://{shop}/admin/oauth/access_token", "POST",
             {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if "access_token" not in d:
        raise RuntimeError(f"{shop} 换取 token 失败: {str(d)[:200]}")
    return d["access_token"]


def get_fx(currencies):
    """取 EUR/GBP→USD 汇率，带本地缓存（失败时用上次成功值）"""
    rates = {"USD": 1.0}
    cache = {}
    if os.path.exists(FX_CACHE):
        try:
            cache = json.load(open(FX_CACHE, encoding="utf-8"))
        except Exception:
            pass
    for cur in currencies:
        if cur == "USD":
            continue
        d = curl(f"https://api.frankfurter.dev/v1/latest?base={cur}&symbols=USD")
        rate = (d.get("rates") or {}).get("USD") if isinstance(d, dict) else None
        if rate:
            rates[cur] = float(rate)
        else:
            rates[cur] = cache.get(cur, 1.0)
            print(f"   ⚠️ {cur} 汇率获取失败，用缓存 {rates[cur]}")
    cache.update(rates)
    json.dump(cache, open(FX_CACHE, "w", encoding="utf-8"), ensure_ascii=False)
    return rates


ORDER_QUERY = """
query Orders($after: String, $query: String) {
  orders(first: %d, after: $after, query: $query, sortKey: CREATED_AT) {
    edges { node {
      id name createdAt currencyCode displayFinancialStatus
      currentTotalPriceSet { shopMoney { amount currencyCode } }
      totalRefundedSet { shopMoney { amount currencyCode } }
      shippingAddress { countryCodeV2 }
    } }
    pageInfo { hasNextPage endCursor }
  }
}
""" % PAGE_SIZE


def region_of(country):
    c = (country or "").upper()
    if c == "US":
        return "US"
    if c == "CA":
        return "CA"
    if c == "AU" or c == "NZ":
        return "AU"
    eu = {"AT","BE","BG","HR","CY","CZ","DK","EE","FI","FR","DE","GR","HU","IE","IT",
          "LV","LT","LU","MT","NL","PL","PT","RO","SK","SI","ES","SE","GB","CH","NO","IS"}
    if c in eu:
        return "EU"
    return "OTHER"


def fetch_shop_orders(store, start_d, end_d, fx, records):
    shop = store["domain"]
    key = store["key"]
    tok = get_token(shop)
    url = f"https://{shop}/admin/api/{API_VER}/graphql.json"
    # Shopify 查询语法日期用 UTC；覆盖当天边界（多取一天再由本地 date 过滤）
    q = f"created_at:>='{start_d}T00:00:00Z' created_at:<='{end_d}T23:59:59Z'"
    after = None
    page = 0
    n_new = 0
    while True:
        variables = {"query": q}
        if after:
            variables["after"] = after
        d = curl(url, "POST", {"X-Shopify-Access-Token": tok, "Content-Type": "application/json"},
                 json.dumps({"query": ORDER_QUERY, "variables": variables}))
        if "errors" in d:
            print(f"   ❌ GraphQL 错误: {str(d['errors'])[:200]}")
            break
        conn = (d.get("data") or {}).get("orders") or {}
        edges = conn.get("edges") or []
        for e in edges:
            o = e["node"]
            created = o["createdAt"]
            date = created[:10]
            if not (start_d <= date <= end_d):
                continue
            cur = o.get("currencyCode") or "USD"
            amt = float(((o.get("currentTotalPriceSet") or {}).get("shopMoney") or {}).get("amount") or 0)
            refund = float(((o.get("totalRefundedSet") or {}).get("shopMoney") or {}).get("amount") or 0)
            rate = fx.get(cur, 1.0)
            country = ((o.get("shippingAddress") or {}).get("countryCodeV2") or "").upper()
            # 全球站是多市场店：按国家拆 US/EU/CA/AU；欧洲站保留站点名
            site = key
            if key == "全球站":
                site = "全球站-" + region_of(country)
            rec = {
                "order_id": o["id"],
                "order_name": o.get("name", ""),
                "date": date,
                "site": site,
                "store": key,
                "country": country,
                "currency": cur,
                "amount": round(amt, 2),
                "amount_usd": round(amt * rate, 2),
                "refund": round(refund, 2),
                "refund_usd": round(refund * rate, 2),
                "status": o.get("displayFinancialStatus", ""),
            }
            records[o["id"]] = rec
            n_new += 1
        page += 1
        pi = conn.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            break
        after = pi.get("endCursor")
        if page > 200:  # 安全闸：单店 2 万单以上才可能触发
            print("   ⚠️ 达到分页上限，提前结束")
            break
    print(f"   {key}: {n_new} 条订单（{page} 页）")
    return n_new


def main():
    today = datetime.date.today()
    if len(sys.argv) == 3:
        start_d, end_d = (datetime.date.fromisoformat(x) for x in sys.argv[1:3])
    else:
        end_d = today
        start_d = today - datetime.timedelta(days=1)
    print("=" * 60)
    print(f"  Shopify 订单抓取: {start_d} ~ {end_d}")
    print("=" * 60)

    os.makedirs(DATA_DIR, exist_ok=True)
    # 读取已有记录，按订单 id 去重合并
    records = {}
    if os.path.exists(OUT_FILE):
        try:
            records = {r["order_id"]: r for r in json.load(open(OUT_FILE, encoding="utf-8"))["records"]}
        except Exception:
            records = {}
    print(f"   已有 {len(records)} 条历史订单\n")

    currencies = {s.get("currency") for s in SHOPS}
    fx = get_fx(currencies)
    print(f"   汇率: {fx}\n")

    for store in SHOPS:
        try:
            fetch_shop_orders(store, str(start_d), str(end_d), fx, records)
        except Exception as e:
            print(f"   ❌ {store['key']} 抓取失败: {e}")

    out = sorted(records.values(), key=lambda r: (r["date"], r["store"]))
    json.dump({"records": out}, open(OUT_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"\n💾 已落盘 {OUT_FILE}: {len(out)} 条订单")


if __name__ == "__main__":
    main()
