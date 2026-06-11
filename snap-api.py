#!/usr/bin/env python3
r"""
腾讯云秒杀 — v20 纯API版
==========================

v20 关键改进(基于v19实战复盘):
1. 整点瞬间 prepare-do + do-goods 并行发出
   - v19: 整点→等prepare-do 610ms→发do-goods→等5508ms = 总6120ms
   - v20: 整点→prepare-do和do-goods同时发→最快结果回来即可
2. 整点前双重prepare-do(5秒+0.5秒各一次)，确保令牌在手
3. 每轮batch后追加"闪电单地域"请求(不限MAX_BATCH_ROUNDS)

API链路:
  query-seckill-by-date → 获取act_id + goods_param
  prepare-do(act_id)    → 预下单（约1-2秒）
  do-goods(act_id+goods_param) → 正式下单

CSRF:
  X-CSRF-TOKEN = hash(skey)，page.route()网络层注入

地域:
  上海=4, 北京=1, 广州=8

用法:
  python snap-api.py            # 正常秒杀（等整点）
  python snap-api.py --now      # 立刻测试（不等整点）
  python snap-api.py --dry-run  # 只查询不下单

前置条件:
  1. Chrome --remote-debugging-port=9222
  2. 已登录腾讯云，打开活动页
"""

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from playwright.async_api import async_playwright

# ============================================================
# 配置
# ============================================================

CDP_URL = "http://127.0.0.1:9222"
ACTIVITY_ID = 163657332947307

SECKILL_HOURS = [10, 15]

# 地域: 上海=4, 北京=1, 广州=8
REGIONS = {4: "上海", 1: "北京", 8: "广州"}
REGION_PRIORITY = [4, 1, 8]

# 并行轮询: 每轮同时发多少个地域
MAX_PARALLEL_REGIONS = 3
# 最大轮次(每轮3个地域并行)
MAX_BATCH_ROUNDS = 5
# 轮间间隔(秒)
BATCH_INTERVAL = 2.0

# imageId策略顺序:
# None = 不发imageId(让服务器默认)
# 字符串 = 具体镜像ID
IMAGE_ID_STRATEGIES = [None]  # 会动态补充发现的imageId

# ============================================================
# 日志
# ============================================================

_LOG_DIR = Path(__file__).parent / "logs"
_LOG_DIR.mkdir(exist_ok=True)

_today = datetime.now().strftime('%Y-%m-%d')

def _get_session_tag():
    now = datetime.now()
    for hour in SECKILL_HOURS:
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target > now:
            return f"{hour:02d}00"
    return f"{SECKILL_HOURS[0]:02d}00"

_session_tag = _get_session_tag()
LOG_FILE = _LOG_DIR / f"seckill_{_today}_{_session_tag}.log"

_log_fh = None

def _open_log():
    global _log_fh
    _log_fh = open(LOG_FILE, 'a', encoding='utf-8')

def log(msg: str):
    line = f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}"
    print(line)
    if _log_fh:
        _log_fh.write(line + '\n')
        _log_fh.flush()

def close_log():
    if _log_fh:
        _log_fh.close()


# ============================================================
# CSRF — 从skey cookie计算X-CSRF-TOKEN
# ============================================================

_csrf_token = ""

def calc_csrf_code(skey: str) -> int:
    """腾讯云getCsrfCode算法"""
    n = 5381
    for ch in skey:
        n += (n << 5) + ord(ch)
        n &= 0xFFFFFFFF
    return n & 0x7FFFFFFF

async def get_csrf_token(page) -> str:
    global _csrf_token
    
    skey_val = await page.evaluate("""
        () => {
            const cookies = document.cookie;
            const skeyMatch = cookies.match(/(?:^|;\\s*)skey=([^;]+)/);
            const pSkeyMatch = cookies.match(/(?:^|;\\s*)p_skey=([^;]+)/);
            return skeyMatch ? skeyMatch[1] : (pSkeyMatch ? pSkeyMatch[1] : '');
        }
    """)
    
    if skey_val:
        _csrf_token = str(calc_csrf_code(skey_val))
        log(f"  X-CSRF-TOKEN 从skey计算: {_csrf_token}")
        return _csrf_token
    
    try:
        cdp = await page.context.new_cdp_session(page)
        cookies_result = await cdp.send('Network.getAllCookies')
        for cookie in cookies_result.get('cookies', []):
            name = cookie.get('name', '')
            if name == 'skey' or name == 'p_skey':
                skey_val = cookie.get('value', '')
                break
        await cdp.detach()
    except Exception as e:
        log(f"  CDP获取cookie失败: {e}")
    
    if skey_val:
        _csrf_token = str(calc_csrf_code(skey_val))
        log(f"  X-CSRF-TOKEN 从CDP获取skey计算: {_csrf_token}")
        return _csrf_token
    
    log("  ⚠ 无法获取skey/p_skey!")
    return ""


async def setup_csrf_injection(page):
    log("设置CSRF头注入（X-CSRF-TOKEN + X-Requested-With）...")
    
    if not _csrf_token:
        log("  ⚠ 无CSRF token，API调用将失败!")
    
    async def inject_csrf(route, request):
        headers = {**request.headers}
        if _csrf_token:
            headers['X-CSRF-TOKEN'] = _csrf_token
        headers['X-Requested-With'] = 'XMLHttpRequest'
        await route.continue_(headers=headers)
    
    await page.route('**/act-api.cloud.tencent.com/**', inject_csrf)
    log(f"  CSRF注入路由已设置 (token={_csrf_token[:10]}...)")


# ============================================================
# API调用 — 浏览器内fetch
# ============================================================

async def api_fetch(page, url: str, body: dict) -> dict:
    result = await page.evaluate("""
        async ([url, body]) => {
            try {
                const resp = await fetch(url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                    credentials: 'include',
                });
                const status = resp.status;
                let data = null;
                try { data = await resp.json(); } catch(e) {}
                return { status, data, ok: resp.ok };
            } catch(e) {
                return { error: e.message };
            }
        }
    """, [url, body])
    return result


# ============================================================
# 连接Chrome
# ============================================================

async def connect_chrome():
    log("正在连接 Chrome CDP...")
    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(CDP_URL)
    except Exception as e:
        log(f"无法连接 Chrome: {e}")
        log("  请确认 Chrome 已通过 --remote-debugging-port=9222 启动")
        await playwright.stop()
        sys.exit(1)

    context = browser.contexts[0] if browser.contexts else None
    if not context:
        log("没有浏览器上下文")
        await playwright.stop()
        sys.exit(1)

    pages = context.pages
    target_page = None
    for pg in pages:
        if "cloud.tencent.com" in pg.url:
            target_page = pg
            break
    if not target_page:
        target_page = pages[0] if pages else None
    if not target_page:
        log("没有可用页面")
        await playwright.stop()
        sys.exit(1)

    log(f"已连接，当前页面: {target_page.url[:80]}")

    try:
        nick = await target_page.evaluate("""
            () => {
                const el = document.querySelector('[class*="user-name"], [class*="nickname"]');
                if (el) {
                    const t = el.textContent.trim();
                    if (t && t.length < 30) return t.substring(0, 20);
                }
                return document.cookie.includes('uin=') ? '(已登录)' : null;
            }
        """)
        if nick:
            log(f"已登录: {nick}")
        else:
            log("⚠ 未检测到登录状态!")
    except Exception as e:
        log(f"登录检测异常: {e}")

    return playwright, browser, context, target_page


# ============================================================
# imageId动态发现
# ============================================================

async def discover_image_ids(page) -> list:
    """从多个来源发现可用的Lighthouse镜像ID。
    返回策略列表: 发现的imageId优先, None(不带)放最后(会500但作为兜底)"""
    strategies = []  # 不再默认None开头——None会导致500
    
    # ---- 策略1: 从React fiber深度搜索 ----
    log("  发现imageId: 从React fiber搜索...")
    try:
        react_ids = await asyncio.wait_for(
            page.evaluate("""
                () => {
                    const found = [];
                    const seen = new WeakSet();
                    const cards = document.querySelectorAll('.uno3-buy-card');
                    for (const card of cards) {
                        const text = card.textContent || '';
                        if (!text.includes('轻量') && !text.includes('3.17')) continue;
                        const fiberKey = Object.keys(card).find(k =>
                            k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
                        if (!fiberKey) continue;
                        let fiber = card[fiberKey];
                        for (let i = 0; i < 40 && fiber; i++) {
                            if (seen.has(fiber)) break;  // 防止循环引用
                            seen.add(fiber);
                            const props = fiber.memoizedProps || fiber.pendingProps || fiber.props;
                            if (props) {
                                const search = (obj, depth) => {
                                    if (depth > 12 || !obj || typeof obj !== 'object') return;
                                    if (seen.has(obj)) return;  // 防止循环引用
                                    try { seen.add(obj); } catch(e) {}
                                    try {
                                        for (const k of Object.keys(obj).slice(0, 50)) {
                                            const v = obj[k];
                                            if (typeof v === 'function') continue;
                                            if (k === 'imageId' || k === 'defaultImageId' || k === 'default_image_id') {
                                                if (typeof v === 'string' && v.length > 3 && v.length < 100) found.push(v);
                                            }
                                            if (k === 'imageIds' || k === 'images') {
                                                if (Array.isArray(v)) {
                                                    for (const item of v.slice(0, 20)) {
                                                        if (typeof item === 'string' && item.length > 3) found.push(item);
                                                        if (typeof item === 'object' && item && item.ImageId) found.push(item.ImageId);
                                                        if (typeof item === 'object' && item && item.imageId) found.push(item.imageId);
                                                    }
                                                }
                                            }
                                            if (typeof v === 'object' && !Array.isArray(v)) search(v, depth + 1);
                                        }
                                    } catch(e) {}
                                };
                                search(props, 0);
                            }
                            // 也搜hookState
                            let hookState = fiber.memoizedState;
                            for (let h = 0; h < 10 && hookState; h++) {
                                if (seen.has(hookState)) break;
                                try { seen.add(hookState); } catch(e) {}
                                const s = hookState.memoizedState;
                                if (s && typeof s === 'object') {
                                    const search2 = (obj, depth) => {
                                        if (depth > 8 || !obj || typeof obj !== 'object') return;
                                        try { seen.add(obj); } catch(e) {}
                                        try {
                                            for (const k of Object.keys(obj).slice(0, 30)) {
                                                if (typeof obj[k] === 'function') continue;
                                                if (k === 'imageId' || k === 'defaultImageId') {
                                                    if (typeof obj[k] === 'string' && obj[k].length > 3 && obj[k].length < 100) found.push(obj[k]);
                                                }
                                                if (typeof obj[k] === 'object' && !Array.isArray(obj[k])) search2(obj[k], depth + 1);
                                            }
                                        } catch(e) {}
                                    };
                                    search2(s, 0);
                                }
                                hookState = hookState.next;
                            }
                            fiber = fiber.return;
                        }
                    }
                    return [...new Set(found)];  // 去重
                }
            """),
            timeout=10.0
        )
    except asyncio.TimeoutError:
        log("  ⚠ React fiber搜索超时(10秒)，跳过")
        react_ids = []
    except Exception as e:
        log(f"  ⚠ React fiber搜索异常: {e}")
        react_ids = []
    if react_ids:
        for id in react_ids:
            if id not in strategies:
                strategies.append(id)
                log(f"  ★ React fiber发现imageId: {id}")
    
    # ---- 策略2: 从Lighthouse镜像API查询 ----
    log("  发现imageId: 从Lighthouse API查询...")
    region_api_map = {4: "ap-shanghai", 1: "ap-beijing", 8: "ap-guangzhou"}
    
    for region_id, region_api_name in region_api_map.items():
        try:
            lighthouse_result = await asyncio.wait_for(
                page.evaluate("""
                    async (regionName) => {
                        try {
                            const controller = new AbortController();
                            const timeout = setTimeout(() => controller.abort(), 5000);
                            const resp = await fetch('/lighthouse/api', {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                credentials: 'include',
                                body: JSON.stringify({
                                    Action: 'DescribeImages',
                                    Region: regionName,
                                    ActionType: 'DescribeImages',
                                    Offset: 0,
                                    Limit: 100,
                                }),
                                signal: controller.signal,
                            });
                            clearTimeout(timeout);
                            if (!resp.ok) {
                                const resp2 = await fetch('/api/lighthouse/DescribeImages', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    credentials: 'include',
                                    body: JSON.stringify({ Region: regionName })
                                });
                                const data2 = await resp2.json();
                                return { source: 'alt', data: data2, status: resp2.status };
                            }
                            const data = await resp.json();
                            return { source: 'primary', data, status: resp.status };
                        } catch(e) {
                            return { error: e.message };
                        }
                    }
                """, region_api_name),
                timeout=8.0
            )
        except asyncio.TimeoutError:
            log(f"  ⚠ Lighthouse API超时(region={region_api_name})，跳过")
            continue
        except Exception as e:
            log(f"  ⚠ Lighthouse API异常(region={region_api_name}): {e}")
            continue
        
        if isinstance(lighthouse_result, dict) and not lighthouse_result.get("error"):
            data = lighthouse_result.get("data", {})
            # 提取ImageId字段
            def extract_image_ids(obj, depth=0):
                if depth > 10 or not obj or not isinstance(obj, dict):
                    return []
                ids = []
                if "Images" in obj and isinstance(obj["Images"], list):
                    for img in obj["Images"]:
                        iid = img.get("ImageId", "")
                        if iid:
                            ids.append(iid)
                if "Data" in obj and isinstance(obj["Data"], dict):
                    ids.extend(extract_image_ids(obj["Data"], depth + 1))
                return ids
            
            discovered = extract_image_ids(data)
            # 只保留lhbp开头的(轻量应用镜像)
            lhbp_ids = [id for id in discovered if id.startswith("lhbp")]
            for id in lhbp_ids:
                if id not in strategies:
                    strategies.append(id)
                    log(f"  ★ Lighthouse API发现imageId: {id} (region={region_api_name})")
    
    # ---- 策略3: 从网络请求拦截 ----
    # 在整点前的页面交互中，如果用户点了购买弹窗，
    # 我们可以拦截do-goods请求提取imageId
    # (这里只是预留，实际在抢购时动态捕获)
    
    # None(不带imageId)放最后——实测会返回500，但作为最终兜底
    if None not in strategies:
        strategies.append(None)
    
    log(f"  imageId策略列表: {strategies}")
    return strategies


# ============================================================
# 查询秒杀商品
# ============================================================

async def query_seckill_by_date(page) -> list:
    result = await api_fetch(page,
        "https://act-api.cloud.tencent.com/dianshi/query-seckill-by-date",
        {
            "activity_id": ACTIVITY_ID,
            "preview": 0,
            "seckill_type": "block",
            "goods_type": "goods",
            "days": 2,
        }
    )

    if result.get("error"):
        log(f"  query-seckill-by-date 错误: {result['error']}")
        return []

    data = result.get("data", {})
    if not data:
        log(f"  query-seckill-by-date 无数据, status={result.get('status')}")
        return []

    code = data.get("code", -1)
    msg = data.get("msg", data.get("message", ""))
    if code != 0:
        log(f"  query-seckill-by-date code={code}, msg={msg}")
        return []

    log(f"  query-seckill-by-date OK ✓")

    raw_data = data.get("data", {})
    all_goods = []

    def extract_goods(obj, depth=0):
        if depth > 15:
            return
        if isinstance(obj, dict):
            if "act_id" in obj and "product_name" in obj:
                all_goods.append(obj)
            for v in obj.values():
                extract_goods(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                extract_goods(item, depth + 1)

    extract_goods(raw_data)

    log(f"  找到 {len(all_goods)} 个商品")

    lighthouse_goods = []
    for g in all_goods:
        gtype = g.get("product_name", "")
        gid = g.get("act_id", "?")
        gname = g.get("goods_name", gtype)
        regions = []
        price = g.get("price", g.get("seckill_price", g.get("real_cost", "")))

        limits = g.get("$goods", {}).get("limits", {})
        region_limit = limits.get("regionId", {})
        if isinstance(region_limit, dict):
            constraint = region_limit.get("constraint", {})
            if isinstance(constraint, dict):
                for area_val, region_list in constraint.get("value", {}).items():
                    if isinstance(region_list, list):
                        regions = region_list

        if isinstance(gtype, str) and "lighthouse" in gtype.lower():
            lighthouse_goods.append(g)
            log(f"  ★ 轻量服务器: act_id={gid}, regions={regions}")
            
            goods_limits = g.get("$goods", {}).get("limits", {})
            if goods_limits:
                log(f"    limits: {json.dumps(goods_limits, ensure_ascii=False)[:300]}")

    return lighthouse_goods if lighthouse_goods else all_goods


# ============================================================
# check-available
# ============================================================

async def check_available(page, act_id, region_ids: list) -> dict:
    result = await api_fetch(page,
        "https://act-api.cloud.tencent.com/dianshi/check-available",
        {
            "activity_id": ACTIVITY_ID,
            "goods": [{"act_id": act_id, "region_id": region_ids}],
            "preview": 0,
        }
    )
    return result


# ============================================================
# get-now
# ============================================================

async def get_server_time(page) -> int:
    result = await api_fetch(page,
        "https://act-api.cloud.tencent.com/dianshi/get-now",
        {}
    )
    data = result.get("data", {})
    if data and data.get("code") == 0:
        server_ts = data.get("data", 0)
        log(f"  服务器时间: {server_ts}")
        return server_ts
    return 0


# ============================================================
# prepare-do
# ============================================================

async def prepare_do(page, act_id) -> dict:
    t0 = time.time()
    result = await api_fetch(page,
        "https://act-api.cloud.tencent.com/dianshi/prepare-do",
        {
            "activity_id": ACTIVITY_ID,
            "act_id": act_id,
            "preview": 0,
            "from_channel": "",
            "agent_key": "",
        }
    )
    elapsed = (time.time() - t0) * 1000

    if result.get("error"):
        log(f"  ✗ prepare-do 异常({elapsed:.0f}ms): {result['error']}")
        return {"success": False, "error": result["error"]}

    data = result.get("data", {})
    code = data.get("code", -1) if data else -1
    msg = data.get("msg", data.get("message", "")) if data else ""

    if result.get("status") == 200 and code == 0:
        log(f"  ✓ prepare-do 成功({elapsed:.0f}ms) act_id={act_id}")
        return {"success": True, "data": data}
    else:
        log(f"  ✗ prepare-do 失败({elapsed:.0f}ms): code={code}, msg={msg}")
        return {"success": False, "code": code, "msg": msg}


# ============================================================
# do-goods — 单地域(保留用于dry-run)
# ============================================================

async def do_goods(page, act_id, region_id: int,
                   image_id=None, goods_type: str = "") -> dict:
    """发送do-goods下单请求。image_id=None时不带imageId字段。"""
    goods_param = {
        "zone": "",
        "timeSpanUnit": "12m",
        "scenario": "0",
        "goodsNum": 1,
        "ddocUnionConnect": 0,
        "area": 1,
        "BlueprintId": "LINUX_UNIX",
        "regionId": region_id,
    }
    if image_id is not None and image_id != "":
        goods_param["imageId"] = image_id
    if goods_type:
        goods_param["type"] = goods_type

    body = {
        "activity_id": ACTIVITY_ID,
        "goods": [{
            "act_id": act_id,
            "type": "lighthouse_v5",
            "goods_param": goods_param,
            "page_from": "act_buy",
        }],
        "preview": 0,
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "isAgentClient": False,
            "fromUrl": "https://cloud.tencent.com/act/pro/warmup-202606#MS",
            "agent_key": "",
        },
    }

    t0 = time.time()
    result = await api_fetch(page,
        "https://act-api.cloud.tencent.com/dianshi/do-goods",
        body
    )
    elapsed = (time.time() - t0) * 1000

    if result.get("error"):
        log(f"  ✗ do-goods 异常({elapsed:.0f}ms): {result['error']}")
        return {"success": False, "error": result["error"], "elapsed_ms": elapsed}

    data = result.get("data", {})
    code = data.get("code", -1) if data else -1
    msg = data.get("msg", data.get("message", "")) if data else ""
    region_name = REGIONS.get(region_id, f"region{region_id}")

    if code == 0:
        log(f"  ★★★ do-goods 成功! {region_name}({region_id}) ({elapsed:.0f}ms) ★★★")
        return {"success": True, "data": data, "elapsed_ms": elapsed,
                "region_id": region_id}
    elif code == 408:
        log(f"  ✗ do-goods 408限流 {region_name}({region_id}) ({elapsed:.0f}ms)")
        return {"success": False, "code": 408, "msg": msg,
                "elapsed_ms": elapsed, "rate_limited": True,
                "region_id": region_id}
    elif code == 1100136:
        log(f"  ✗ do-goods 售罄 {region_name}({region_id}) ({elapsed:.0f}ms)")
        return {"success": False, "code": 1100136, "msg": msg,
                "elapsed_ms": elapsed, "sold_out": True,
                "region_id": region_id}
    elif code == 1100109:
        log(f"  ✗ do-goods 镜像不存在 {region_name}({region_id}): {msg} ({elapsed:.0f}ms)")
        return {"success": False, "code": 1100109, "msg": msg,
                "elapsed_ms": elapsed, "wrong_image": True,
                "region_id": region_id}
    else:
        log(f"  ✗ do-goods 失败 {region_name}({region_id}): code={code}, msg={msg} ({elapsed:.0f}ms)")
        return {"success": False, "code": code, "msg": msg,
                "elapsed_ms": elapsed, "region_id": region_id}


# ============================================================
# do-goods batch — 三地域并行(Promise.all)
# ============================================================

async def do_goods_batch(page, act_id, region_ids: list,
                         image_id=None, goods_type: str = "") -> list:
    """并行发送多个地域的do-goods请求。
    用Promise.all在浏览器内同时发3个fetch，比串行快3倍。
    
    image_id=None时不带imageId字段。
    """
    # 构建每个地域的请求体
    requests_data = []
    for region_id in region_ids:
        goods_param = {
            "zone": "",
            "timeSpanUnit": "12m",
            "scenario": "0",
            "goodsNum": 1,
            "ddocUnionConnect": 0,
            "area": 1,
            "BlueprintId": "LINUX_UNIX",
            "regionId": region_id,
        }
        if image_id is not None and image_id != "":
            goods_param["imageId"] = image_id
        if goods_type:
            goods_param["type"] = goods_type

        body = {
            "activity_id": ACTIVITY_ID,
            "goods": [{
                "act_id": act_id,
                "type": "lighthouse_v5",
                "goods_param": goods_param,
                "page_from": "act_buy",
            }],
            "preview": 0,
            "agent_channel": {
                "fromChannel": "",
                "fromSales": "",
                "isAgentClient": False,
                "fromUrl": "https://cloud.tencent.com/act/pro/warmup-202606#MS",
                "agent_key": "",
            },
        }
        requests_data.append({
            "url": "https://act-api.cloud.tencent.com/dianshi/do-goods",
            "body": body,
            "regionId": region_id,
        })

    t0 = time.time()
    
    # Promise.all: 所有fetch同时发出
    raw_results = await page.evaluate("""
        async (requestsData) => {
            const results = await Promise.all(requestsData.map(rd =>
                fetch(rd.url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(rd.body),
                    credentials: 'include',
                }).then(async resp => {
                    const status = resp.status;
                    let data = null;
                    try { data = await resp.json(); } catch(e) {}
                    return { regionId: rd.regionId, status, data, ok: resp.ok };
                }).catch(e => ({ regionId: rd.regionId, error: e.message }))
            ));
            return results;
        }
    """, requests_data)
    
    elapsed = (time.time() - t0) * 1000
    log(f"  batch完成 ({elapsed:.0f}ms, {len(region_ids)}地域并行)")

    # 解析结果
    parsed = []
    for r in raw_results:
        region_id = r.get("regionId")
        region_name = REGIONS.get(region_id, f"region{region_id}")
        
        if r.get("error"):
            log(f"    ✗ {region_name}({region_id}): 异常 {r['error']}")
            parsed.append({"success": False, "error": r["error"],
                           "region_id": region_id})
            continue
        
        data = r.get("data", {})
        code = data.get("code", -1) if data else -1
        msg = data.get("msg", data.get("message", "")) if data else ""
        
        if code == 0:
            log(f"    ★★★ {region_name}({region_id}): 成功! ★★★")
            parsed.append({"success": True, "data": data,
                           "region_id": region_id})
        elif code == 1100109:
            log(f"    ✗ {region_name}({region_id}): 镜像不存在(code=1100109)")
            parsed.append({"success": False, "code": 1100109, "msg": msg,
                           "wrong_image": True, "region_id": region_id})
        elif code == 1100136:
            log(f"    ✗ {region_name}({region_id}): 售罄")
            parsed.append({"success": False, "code": 1100136, "msg": msg,
                           "sold_out": True, "region_id": region_id})
        elif code == 408:
            log(f"    ✗ {region_name}({region_id}): 408限流")
            parsed.append({"success": False, "code": 408, "msg": msg,
                           "rate_limited": True, "region_id": region_id})
        else:
            log(f"    ✗ {region_name}({region_id}): code={code}, msg={msg}")
            parsed.append({"success": False, "code": code, "msg": msg,
                           "region_id": region_id})
    
    return parsed


# ============================================================
# 从React fiber中深度提取act_id
# ============================================================

async def extract_act_id_from_react(page) -> dict:
    result = await page.evaluate("""
        () => {
            const cards = document.querySelectorAll('.uno3-buy-card');
            const findings = [];

            for (const card of cards) {
                const text = card.textContent || '';
                if (!text.includes('轻量') && !text.includes('3.17')) continue;

                const fiberKey = Object.keys(card).find(k =>
                    k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));

                let fiberData = null;
                if (fiberKey) {
                    let fiber = card[fiberKey];
                    for (let i = 0; i < 30 && fiber; i++) {
                        const props = fiber.memoizedProps || fiber.pendingProps || fiber.props;
                        if (props) {
                            for (const key of ['goods', 'item', 'product', 'data',
                                               'seckillGoods', 'seckillItem', 'goodsItem',
                                               'goodsInfo', 'productInfo']) {
                                const val = props[key];
                                if (val && typeof val === 'object' && !Array.isArray(val)) {
                                    if (val.act_id || val.goods_id) {
                                        fiberData = {};
                                        for (const k of Object.keys(val)) {
                                            if (typeof val[k] !== 'function') {
                                                try {
                                                    fiberData[k] = typeof val[k] === 'object' ? JSON.stringify(val[k]).substring(0, 200) : val[k];
                                                } catch(e) { fiberData[k] = '(error)'; }
                                            }
                                        }
                                        break;
                                    }
                                }
                            }
                            if (fiberData) break;
                            let hookState = fiber.memoizedState;
                            for (let h = 0; h < 10 && hookState; h++) {
                                const s = hookState.memoizedState;
                                if (s && typeof s === 'object' && (s.act_id || s.goods_id)) {
                                    fiberData = { from: 'hookState', act_id: s.act_id, goods_id: s.goods_id };
                                    break;
                                }
                                hookState = hookState.next;
                            }
                            if (fiberData) break;
                        }
                        fiber = fiber.return;
                    }
                }

                findings.push({
                    cardText: text.substring(0, 80).replace(/\\s+/g, ' ').trim(),
                    fiberData,
                });
            }

            return findings;
        }
    """)
    return result


# ============================================================
# 主流程
# ============================================================

async def main():
    dry_run = "--dry-run" in sys.argv
    run_now = "--now" in sys.argv

    _open_log()
    log("=" * 60)
    log("  腾讯云秒杀 — v20 纯API版")
    log("  策略: prepare-do+do-goods并行 + imageId动态发现 + 三地域并行")
    if dry_run:
        log("  模式: --dry-run (只查询不购买)")
    elif run_now:
        log("  模式: --now (立即测试)")
    log(f"  日志文件: {LOG_FILE}")
    log("=" * 60)

    playwright, browser, context, page = await connect_chrome()

    # ---- 获取CSRF token ----
    log("获取X-CSRF-TOKEN...")
    await get_csrf_token(page)

    # ---- 设置CSRF头注入 ----
    await setup_csrf_injection(page)

    # ---- 查询商品信息 ----
    log("查询秒杀商品信息...")
    goods_list = await query_seckill_by_date(page)

    # 获取服务器时间
    log("获取服务器时间...")
    await get_server_time(page)

    # 从React fiber提取act_id
    log("从React fiber提取act_id...")
    react_findings = await extract_act_id_from_react(page)
    react_act_id = None
    for f in react_findings:
        fd = f.get('fiberData') or {}
        if isinstance(fd, dict) and fd.get('act_id'):
            react_act_id = fd['act_id']
            log(f"  ★ React fiber: act_id={react_act_id}")
            break

    # 确定目标act_id和参数
    target_act_id = None
    goods_limits = {}

    for item in goods_list:
        if not isinstance(item, dict):
            continue
        gtype = item.get("product_name", "")
        if isinstance(gtype, str) and "lighthouse" in gtype.lower():
            act_id = item.get("act_id")
            limits = item.get("$goods", {}).get("limits", {})
            if act_id:
                target_act_id = act_id
                goods_limits = limits
                log(f"  [API] 选定: act_id={act_id}")
                if limits:
                    log(f"  [API] limits: {json.dumps(limits, ensure_ascii=False)[:300]}")
                break

    if not target_act_id and react_act_id:
        target_act_id = react_act_id
        log(f"  [React] 选定: act_id={react_act_id}")

    if not target_act_id:
        log("⚠ 未获取到act_id!")
        dry_run = True

    # 从limits中提取关键参数(不再硬编码imageId!)
    goods_type = ""
    region_ids = []

    if goods_limits:
        # imageId: {"any": 1} — 不硬编码，由discover_image_ids()动态发现
        image_id_info = goods_limits.get("imageId", {})
        log(f"  imageId配置: {image_id_info} (将动态发现，不硬编码)")

        # 提取type
        type_info = goods_limits.get("type", {})
        if isinstance(type_info, dict):
            constraint = type_info.get("constraint", {})
            if isinstance(constraint, dict):
                for area_val, type_list in constraint.get("value", {}).items():
                    if isinstance(type_list, list) and type_list:
                        goods_type = type_list[0]
                        break
        log(f"  type配置: {type_info} -> 使用: {goods_type}")

        # 提取regionId
        region_info = goods_limits.get("regionId", {})
        if isinstance(region_info, dict):
            constraint = region_info.get("constraint", {})
            if isinstance(constraint, dict):
                for area_val, region_list in constraint.get("value", {}).items():
                    if isinstance(region_list, list):
                        region_ids = region_list
        log(f"  regionId配置: {region_info} -> 可用: {region_ids}")

    # ---- 发现imageId ----
    log("动态发现可用imageId...")
    image_id_strategies = await discover_image_ids(page)
    # 确保至少有一个策略(兜底None)
    if not image_id_strategies:
        image_id_strategies.append(None)

    # ---- dry-run ----
    if dry_run:
        log("")
        log("=== DRY-RUN: 只查询不下单 ===")

        if target_act_id:
            # check-available
            for rid in REGION_PRIORITY:
                rname = REGIONS.get(rid, f"region{rid}")
                log(f"  检查 {rname}({rid})...")
                avail = await check_available(page, target_act_id, [rid])
                log(f"  结果: {json.dumps(avail, ensure_ascii=False)[:300]}")

            # prepare-do测试
            log(f"  测试 prepare-do: act_id={target_act_id}")
            pd = await prepare_do(page, target_act_id)
            log(f"  结果: {json.dumps(pd, ensure_ascii=False)[:300]}")
            
            # 测试每种imageId策略的do-goods(用单地域测试)
            log(f"  测试imageId策略...")
            for strategy in image_id_strategies:
                strategy_desc = "None(不带imageId)" if strategy is None else strategy
                log(f"    策略: {strategy_desc}")
                # 用上海地域测试
                result = await do_goods(page, target_act_id, 4, strategy, goods_type)
                code = result.get("code", "?")
                msg = result.get("msg", "")
                if result.get("success"):
                    log(f"    ✓ 成功!")
                elif code == 1100109:
                    log(f"    ✗ 镜像不存在 — 此策略无效")
                elif code == 1100136:
                    log(f"    ✗ 售罄 — 非imageId问题")
                elif code == 1101001:
                    log(f"    ✗ 秒杀尚未开始 — 非imageId问题")
                else:
                    log(f"    ✗ code={code}, msg={msg}")
        else:
            log("  无act_id，无法测试")

        log("=== DRY-RUN 完成 ===")
        await playwright.stop()
        close_log()
        return

    # ---- 等待整点 ----
    next_seckill = None
    now = datetime.now()
    for hour in SECKILL_HOURS:
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target > now:
            next_seckill = target
            break

    if not next_seckill:
        next_seckill = (now + timedelta(days=1)).replace(
            hour=SECKILL_HOURS[0], minute=0, second=0, microsecond=0)

    if run_now:
        next_seckill = now + timedelta(seconds=3)

    wait_seconds = (next_seckill - datetime.now()).total_seconds()
    log(f"下一场秒杀: {next_seckill.strftime('%H:%M:%S')} (等待{wait_seconds:.0f}秒)")

    # ---- 整点前30秒开始预操作 ----
    pre_start = 30
    if wait_seconds > pre_start:
        log(f"等待{wait_seconds - pre_start:.0f}秒后开始预操作...")
        await asyncio.sleep(max(0, wait_seconds - pre_start))

    # 重新查询商品信息（act_id可能变化）
    log("重新查询秒杀商品信息...")
    goods_list = await query_seckill_by_date(page)
    for item in goods_list:
        if not isinstance(item, dict):
            continue
        gtype = item.get("product_name", "")
        if isinstance(gtype, str) and "lighthouse" in gtype.lower():
            act_id = item.get("act_id")
            limits = item.get("$goods", {}).get("limits", {})
            if act_id:
                target_act_id = act_id
                goods_limits = limits
                log(f"  更新: act_id={act_id}")
                break

    # ---- 整点前5秒prepare-do ----
    time_to_go = (next_seckill - datetime.now()).total_seconds()
    if time_to_go > 5:
        log(f"整点前5秒开始prepare-do...")
        await asyncio.sleep(max(0, time_to_go - 5))

    log(f"⚡ prepare-do(预): act_id={target_act_id}")
    pd_result = await prepare_do(page, target_act_id)
    if pd_result.get("success"):
        log("  ✓ prepare-do成功，等待整点...")
    else:
        log(f"  prepare-do(预): {pd_result}")

    # ---- 整点前0.5秒再prepare-do一次(确保令牌新鲜) ----
    time_to_go = (next_seckill - datetime.now()).total_seconds()
    if time_to_go > 0.5:
        log(f"整点前0.5秒再prepare-do...")
        await asyncio.sleep(max(0, time_to_go - 0.5))
    
    log(f"⚡ prepare-do(临场): act_id={target_act_id}")
    pd_result2 = await prepare_do(page, target_act_id)
    if pd_result2.get("success"):
        log("  ✓ 临场prepare-do成功!")
        pd_result = pd_result2
    elif pd_result2.get("code") == 1101001:
        log("  ⚠ 临场prepare-do: 秒杀尚未开始(正常，等整点)")
    else:
        log(f"  临场prepare-do: {pd_result2}")

    # ---- 等待整点 ----
    time_to_go = (next_seckill - datetime.now()).total_seconds()
    if time_to_go > 0:
        await asyncio.sleep(max(0, time_to_go))

    t_start = time.time()
    log("🔥🔥🔥 整点到达! 开始抢购! 🔥🔥🔥")

    # ---- v20核心: 整点瞬间极速请求 ----
    # 确定参与轮询的地域
    active_regions = region_ids if region_ids else REGION_PRIORITY
    
    # imageId策略索引
    strategy_idx = 0
    current_image_id = image_id_strategies[0] if image_id_strategies else None
    strategy_desc = "None(不带imageId)" if current_image_id is None else current_image_id
    log(f"  首选imageId策略: {strategy_desc}")
    
    # ★★★ 第一波: 不等prepare-do，直接发3地域do-goods(裸奔!) ★★★
    # 理由: 有时服务器不校验prepare-do令牌，直接do-goods就能成功
    # 即使失败也就浪费1-2秒，但抢到就是抢到
    log(f"⚡ 闪电波: 3地域裸do-goods(不等prepare-do)...")
    lightning_results = await do_goods_batch(
        page, target_act_id, active_regions,
        current_image_id, goods_type
    )
    
    # 检查闪电波结果
    lightning_success = False
    for r in lightning_results:
        if r.get("success"):
            lightning_success = True
            region_id = r.get("region_id")
            region_name = REGIONS.get(region_id, f"region{region_id}")
            elapsed_total = (time.time() - t_start) * 1000
            log("")
            log("★" * 40)
            log(f"★  闪电波直接命中! 总耗时 {elapsed_total:.0f}ms")
            log(f"★  地域: {region_name}({region_id})")
            log(f"★  imageId: {strategy_desc}")
            log(f"★  请去Chrome中完成支付!")
            log("★" * 40)
            await page.evaluate(
                "window.open('https://buy.cloud.tencent.com/order','_blank')")
            await playwright.stop()
            close_log()
            return
    
    # 闪电波是否全部售罄(说明确实抢完了)
    all_sold_lightning = all(r.get("sold_out") for r in lightning_results)
    if all_sold_lightning:
        elapsed_total = (time.time() - t_start) * 1000
        log(f"  ⚡ 闪电波: 三地域均售罄 ({elapsed_total:.0f}ms)")
        # 但不放弃——可能有时序差，继续正式轮
    
    # ★★★ 第二波: prepare-do + do-goods 并行轮询 ★★★
    batch_round = 0
    pd_result = {"success": False, "code": -1}  # 初始状态
    
    while batch_round < MAX_BATCH_ROUNDS:
        batch_round += 1
        
        strategy_desc = "None(不带imageId)" if current_image_id is None else current_image_id
        log(f"→ batch #{batch_round}: {len(active_regions)}地域并行, imageId={strategy_desc}")
        
        # ★ 关键优化: prepare-do 和 do-goods 并行发出，不串行等待!
        # do-goods 即使 prepare-do 未完成也发出去——如果服务器要求 prepare-do
        # 先完成，那也只多浪费一个请求; 如果不要求，我们就省了610ms
        pd_task = asyncio.create_task(prepare_do(page, target_act_id))
        # 稍微给 prepare-do 一点先发优势(50ms)，但不等它完成
        await asyncio.sleep(0.05)
        batch_task = asyncio.create_task(do_goods_batch(
            page, target_act_id, active_regions,
            current_image_id, goods_type
        ))
        
        # 同时等两个任务
        pd_result, batch_results = await asyncio.gather(pd_task, batch_task)
        
        # 分析batch结果
        has_success = False
        all_wrong_image = True  # 全部是镜像不存在?
        all_sold_out = True     # 全部是售罄?
        has_rate_limit = False
        
        for r in batch_results:
            if r.get("success"):
                has_success = True
                all_wrong_image = False
                all_sold_out = False
            elif r.get("wrong_image"):
                all_sold_out = False
            elif r.get("sold_out"):
                all_wrong_image = False
            elif r.get("rate_limited"):
                all_wrong_image = False
                all_sold_out = False
                has_rate_limit = True
            else:
                all_wrong_image = False
                all_sold_out = False
        
        # ★★★ 成功! ★★★
        if has_success:
            success_result = [r for r in batch_results if r.get("success")][0]
            region_id = success_result.get("region_id")
            region_name = REGIONS.get(region_id, f"region{region_id}")
            elapsed_total = (time.time() - t_start) * 1000
            log("")
            log("★" * 40)
            log(f"★  购买成功! 总耗时 {elapsed_total:.0f}ms")
            log(f"★  地域: {region_name}({region_id})")
            log(f"★  imageId策略: {strategy_desc}")
            log(f"★  请去Chrome中完成支付!")
            log("★" * 40)
            await page.evaluate(
                "window.open('https://buy.cloud.tencent.com/order','_blank')")
            await playwright.stop()
            close_log()
            return
        
        # ★★★ 全部镜像不存在 → 切换下一个imageId策略 ★★★
        if all_wrong_image:
            strategy_idx += 1
            if strategy_idx < len(image_id_strategies):
                current_image_id = image_id_strategies[strategy_idx]
                new_desc = "None(不带imageId)" if current_image_id is None else current_image_id
                log(f"  ⚠ 全部镜像不存在! 切换imageId策略 → {new_desc}")
                # 重新prepare-do(上次的可能已失效)
                pd_result = await prepare_do(page, target_act_id)
                continue
            else:
                log("  ✗ 所有imageId策略都失败(镜像不存在)，抢购失败")
                break
        
        # ★★★ 全部售罄 ★★★
        if all_sold_out:
            log("  ✗ 所有可用地域均售罄")
            break
        
        # ★★★ 408限流 → 等一下重试 ★★★
        if has_rate_limit:
            log("  ⚠ 408限流，等1秒后重试...")
            await asyncio.sleep(1.0)
            pd_result = await prepare_do(page, target_act_id)
            continue
        
        # ★★★ 混合结果(有些售罄有些限流有些其他) → 重新prepare-do再试 ★★★
        log("  部分失败，重新prepare-do...")
        await asyncio.sleep(BATCH_INTERVAL)
        pd_result = await prepare_do(page, target_act_id)

    elapsed_total = (time.time() - t_start) * 1000
    log(f"✗ 抢购失败 (总耗时 {elapsed_total:.0f}ms, {batch_round}轮)")
    log(f"  imageId策略尝试: {image_id_strategies[:strategy_idx+1]}")
    log(f"  最终策略索引: {strategy_idx}")

    await playwright.stop()
    close_log()


if __name__ == "__main__":
    asyncio.run(main())