# SUNLU 广告监测智能体

本地运行的 Google Ads + Shopify 多维数据看板。纯 Python 标准库起 HTTP 服务，前端是单个 HTML，不需要数据库、不需要 npm 构建。

浏览器打开 `http://localhost:8899/` 即可使用，局域网内其他电脑用 `http://本机IP:8899/`。

---

## 一、环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 / 11（自带 curl） |
| Python | 3.9 及以上 |
| 网络 | 能访问 Google Ads API 与 Shopify，需要代理 |
| 代理 | 默认 `http://127.0.0.1:7897`（Clash 默认端口） |

代理端口不是 7897 的话，设置环境变量即可，不用改代码：

```bat
set MONITOR_PROXY=http://127.0.0.1:7890
```

---

## 二、首次部署（4 步）

从 GitHub 克隆后，在 PowerShell 中将示例配置复制为本地配置，再填写你获授权使用的账户和凭据。只使用 Google Ads 时，可以跳过 Shopify 的两个配置文件。

```powershell
Copy-Item accounts.example.json accounts.json
Copy-Item google_ads_config.example.json google_ads_config.json
Copy-Item shopify_config.example.json shopify_config.json
Copy-Item shopify_token.env.example shopify_token.env
```

`accounts.json` 里的 `name` 用于看板站点分组。录入真实账户时，请保留项目使用的对应站点名称。抓取后的运营数据和内部落地页清单位于 `data/monitor/`，由本地采集或内部配置提供。

```bat
:: 1. 安装依赖
pip install -r requirements.txt

:: 2. 回填历史数据（示例：11 月整月，可自行改日期）
python monitor_fetch.py 2026-11-01 2026-11-30

:: 3. 抓取店铺订单（可选，不做则「店铺销售」板块为空）
python shopify_fetch.py 2026-11-01 2026-11-30

:: 4. 启动服务
python monitor_server.py
```

然后浏览器打开 `http://localhost:8899/`。也可以直接双击 `启动Windows.bat`。

> 第 2、3 步耗时较长（首次抓 30 天大约 10–20 分钟），会写入 `data/monitor/` 下的 JSON 文件，体积会增长到几百 MB，属正常。

---

## 三、日常使用

- 双击 `刷新数据.bat`：抓「昨天 + 今天」，约 1–3 分钟
- 看板右上角「立即刷新数据」按钮：同效，带进度提示
- 建议用 Windows 计划任务每 2 小时自动跑一次 `monitor_fetch.py`

看板顶部筛选「站点 + 日期」，点「查询」才重新取数；左侧共 7 个板块：账户数据、广告系列消耗、重点产品周报、店铺销售、国家/地区消耗、落地页消耗、关键词消耗。

---

## 四、文件说明

```
monitor_server.py      服务端：HTTP 服务 + 各板块聚合逻辑（端口 8899）
monitor.html           前端单页（改完刷新浏览器即生效，不用重启服务）
monitor_fetch.py       Google Ads 数据抓取（daily / final_url / asset_url / keyword / search_term / geo / budget / ad_schedule）
shopify_fetch.py       Shopify 订单抓取（5 个店铺，全球站按收货国拆 US/EU/CA/AU）
oauth_auth.py          内部 Google Ads OAuth 授权工具（公开仓库未包含）

accounts.json          广告账户 ID、站点名和地区配置
google_ads_config.json Google Ads 采集使用的 OAuth 凭据
shopify_config.json    店铺 domain 配置
shopify_token.env      Shopify 店铺域名 + client_id / client_secret

data/monitor/key_links.json   重点产品链接清单（手工维护，见下）
data/monitor/url_names.json   URL 显示名映射
data/monitor/*.json           抓取生成的数据，首次运行后自动创建
```

> ⚠️ `accounts.json`、`google_ads_config.json`、`shopify_token.env`、`oauth_auth.py` 内含 API 凭据，请只在内部传阅，不要上传公开仓库或外链网盘。

---

## 五、重点产品链接清单（key_links.json）

看板「落地页消耗」页最上方的板块由这个文件驱动，**改完刷新浏览器即生效，不用重启**。

```json
{
  "updated": "2026-12-04",
  "categories": [
    {
      "key": "basic",
      "label": "基础耗材",
      "links": [
        { "name": "无线盘", "url": "https://store.sunlu.com/products/..." },
        { "name": "PETG 2.0", "site": "DE", "url": "https://de.store.sunlu.com/products/..." }
      ]
    }
  ]
}
```

字段说明：

| 字段 | 说明 |
|---|---|
| `key` / `label` | 品类标识 / 显示名，新增品类复制一个块即可，胶囊自动多一颗 |
| `name` | 链接显示名，同一品类内不要重复（不同站点可以同名） |
| `url` | 落地页地址；一个链接有多个 slug 时用 `"urls": ["...", "..."]` |
| `site` | 所属站点：不写=全球站，或 `DE` / `UK` / `FR` / `IT` |
| `market` | 仅全球站用：固定归属市场（如 `EU`），不写则按广告系列名判断（含 us/eu/ca/au） |

站点清单里的链接按 `site` 分到「全球站 / 德国站 / 英国站 / 法国站 / 意大利站」，各站独立统计，不跨站合并。

---

## 六、常见问题

**抓取报错 / 全部账户失败**
1. 代理没开或端口不对（先 `curl -x http://127.0.0.1:7897 https://googleads.googleapis.com` 测试）
2. refresh_token 失效 → 通过获授权的 Google Ads OAuth 流程获取新令牌，更新本地 `google_ads_config.json`。

**看板打开是空的**
还没抓数据，先跑 `monitor_fetch.py`。

**端口 8899 被占用**
改 `monitor_server.py` 顶部的 `PORT`，或结束占用进程。

**店铺销售板块为空**
`shopify_token.env` 里 5 个店铺的域名和 client_id / secret 是否完整，然后跑 `shopify_fetch.py`。

**想让同事的机器也能访问**
Windows 防火墙放行 8899 入站，同事用 `http://你的IP:8899/`。
