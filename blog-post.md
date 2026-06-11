# 我用20个版本迭代，写了个腾讯云秒杀脚本——最终7秒抢到38元/年轻量服务器

腾讯云年中大促，4核4G轻量应用服务器38元/年。每天10点和15点两场，秒完即止。

手动抢了几天没抢到，决定写脚本。结果一写就是20个版本、历时三周，踩坑无数。最终在v20版本，7秒内抢到广州地域。

## 目标

腾讯云活动页 `warmup-202606` 下的轻量应用服务器，4核4G，38元/年（3.17元/月）。每天10:00和15:00开抢，通常几秒内售罄。

## 踩坑路线图

### 第一阶段：纯API（v1-v3）—— 死于408

最初用 `requests` / `aiohttp` 直接调API。能找到接口，但腾讯云对非浏览器请求一律返回408限流。这条路彻底堵死。

### 第二阶段：UI自动化（v4-v17）—— 死于各种前端玄学

转向 Playwright 操作浏览器页面，模拟点击"立即抢购"按钮。

遇到的坑：
- **弹窗坐标漂移**：购买弹窗是右侧滑入的Drawer，坐标随窗口大小、滚动位置变化，点击经常落到空白处
- **CSS注入破坏页面**：尝试用CSS固定弹窗位置，结果把整个页面布局搞崩
- **按钮是`<div>`不是`<button>`**：`.uno3-buy-card__btn` 是个div，Playwright的click方法需要特殊处理
- **动画/懒加载/SPA路由**：按钮从"添加提醒"变"立即抢购"有时序依赖，点早了没用
- **从点击到API发出至少2-32秒延迟**：UI操作链路太长，根本抢不过手速快的人

17个版本后，UI路线彻底放弃。

### 第三阶段：纯API + CDP（v18-v20）—— 终于通了

核心思路：用CDP连接已登录的Chrome，在浏览器环境内发fetch请求，绕过408限流。但还有两个关键问题要解决：

#### 问题1：CSRF

腾讯云API要求 `X-CSRF-TOKEN` 头。值是 `skey` cookie的哈希：

```python
def calc_csrf_code(skey: str) -> int:
    n = 5381
    for ch in skey:
        n += (n << 5) + ord(ch)
        n &= 0xFFFFFFFF
    return n & 0x7FFFFFFF
```

但浏览器内JS的fetch加自定义头会触发CORS预检被阻止。解决方案：用 `page.route()` 在网络层注入头，绕过CORS。

#### 问题2：imageId动态失效

`do-goods` 接口要求传 `imageId`（镜像ID）。硬编码的 `lhbp-3n3r8stu` 某天突然失效，返回1100109"镜像不存在"。解决方案：运行时从React fiber和Lighthouse API动态发现可用镜像ID。

## 最终方案（v20）

```
Chrome --remote-debugging-port=9222  →  Playwright CDP连接
                ↓
    page.route() 注入 X-CSRF-TOKEN 头
                ↓
    浏览器内 fetch 发API请求（绕408限流）
                ↓
    ┌─────────────────────────────────┐
    │ 整点瞬间：                       │
    │ 1. 闪电波：3地域裸do-goods       │
    │ 2. 正式轮：prepare-do+do-goods   │
    │    并行发出（不等prepare-do返回） │
    │ 3. imageId策略自动切换           │
    └─────────────────────────────────┘
```

关键优化点：
- **整点前双重prepare-do**（5秒+0.5秒各一次），确保令牌在手
- **闪电波**：整点不等prepare-do，直接3地域并行发do-goods（有时服务器不校验令牌）
- **prepare-do和do-goods并行**：不串行等待，省600ms
- **三地域并行（Promise.all）**：上海/北京/广州同时发请求
- **imageId动态发现**：从React fiber + Lighthouse API提取，不再硬编码

## 成功日志

2026年6月11日 15:00场：

```
[15:00:00.005] 🔥🔥🔥 整点到达! 开始抢购! 🔥🔥🔥
[15:00:00.005]   首选imageId策略: lhbp-eqora508
[15:00:00.005] ⚡ 闪电波: 3地域裸do-goods(不等prepare-do)...
[15:00:06.983]   batch完成 (6978ms, 3地域并行)
[15:00:06.983]     ✗ 上海(4): code=1100110, 正在执行其他操作
[15:00:06.983]     ★★★ 广州(8): 成功! ★★★
[15:00:06.983]     ✗ 北京(1): code=1100110, 正在执行其他操作
```

闪电波直接命中广州地域，总耗时6.978秒。上海和北京返回1100110"正在执行其他操作"——说明同时有大量请求涌入，广州先处理到了。

## 技术要点总结

| 要点 | 说明 |
|------|------|
| 408限流 | 纯HTTP库无法绕过，必须用浏览器环境发fetch |
| CSRF | `X-CSRF-TOKEN = hash(skey)`，`page.route()`网络层注入 |
| imageId | 会过期，必须运行时动态发现，不能硬编码 |
| 多地域 | 上海/北京/广州同时发请求，提升命中率 |
| 并行 | `Promise.all` 3地域并行，比串行快3倍 |
| 闪电波 | 不等prepare-do直接发do-goods，有时服务器不校验 |

## 使用方法

```bash
# 1. 启动Chrome调试端口
Start-Process "chrome.exe" -ArgumentList "--remote-debugging-port=9222"

# 2. 在Chrome中登录腾讯云，打开活动页

# 3. 保存登录凭证（可选）
python save-auth.py

# 4. 试运行
python snap-api.py --dry-run

# 5. 正式抢购
python snap-api.py
```

## 版本迭代一览

| 版本 | 方式 | 结果 |
|------|------|------|
| v1-v3 | requests/aiohttp | ❌ 408限流 |
| v4-v14 | CDP+UI点击 | ❌ CSRF/坐标/时序问题 |
| v15-v17 | UI修复各种变体 | ❌ CSS注入/弹窗漂移 |
| v18 | 纯API+CDP+CSRF注入 | ✅ API通但imageId失效 |
| v19 | +imageId动态发现+并行 | ❌ 售罄（时序劣势） |
| **v20** | **+闪电波+prepare并行** | **✅ 7秒抢到** |

三周，20个版本。没有捷径，都是踩出来的。

---

*项目地址：[GitHub](https://github.com/)*
