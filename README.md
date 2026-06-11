# 腾讯云秒杀脚本

腾讯云年中大促轻量应用服务器秒杀自动化脚本。通过 CDP 连接已登录的 Chrome 浏览器，在浏览器环境内发 fetch 请求绕过408限流，整点瞬间多地域并行抢购。

## 目标商品

4核4G 轻量应用服务器 38元/年（3.17元/月）

活动页：https://cloud.tencent.com/act/pro/warmup-202606#MS

场次：每天 10:00 / 15:00

## 原理

```
Chrome --remote-debugging-port=9222
         ↓
Playwright CDP 连接 → page.route() 注入 X-CSRF-TOKEN
         ↓
浏览器内 fetch 发 API 请求（绕 408 限流）
         ↓
整点瞬间：闪电波(3地域裸 do-goods) → 正式轮(prepare-do + do-goods 并行)
```

核心 API 链路：
1. `query-seckill-by-date` — 获取 act_id + 商品参数
2. `prepare-do(act_id)` — 预下单（令牌）
3. `do-goods(act_id+goods_param)` — 正式下单
4. `check-available(act_id, region_id)` — 检查库存

## 前置条件

- Python 3.10+
- Chrome 浏览器
- 已登录腾讯云账号

## 安装

```bash
pip install playwright
# 不需要 playwright install chromium，脚本连接你自己的 Chrome
```

## 使用

### 1. 启动 Chrome 调试端口

```bash
# Windows
Start-Process "chrome.exe" -ArgumentList "--remote-debugging-port=9222"

# macOS
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --remote-debugging-port=9222

# Linux
google-chrome --remote-debugging-port=9222
```

### 2. 在 Chrome 中登录腾讯云，打开活动页

### 3. 试运行（只查询不下单）

```bash
python snap-api.py --dry-run
```

### 4. 正式抢购

```bash
python snap-api.py        # 等整点自动抢购
python snap-api.py --now  # 立刻测试（不等整点）
```

## 关键技术点

| 要点 | 说明 |
|------|------|
| 408 限流 | 纯 HTTP 库无法绕过，必须用浏览器环境发 fetch |
| CSRF | `X-CSRF-TOKEN = hash(skey)`，通过 `page.route()` 网络层注入 |
| imageId | 会过期，运行时从 React fiber + Lighthouse API 动态发现 |
| 多地域并行 | 上海/北京/广州 `Promise.all` 同时发请求 |
| 闪电波 | 整点不等 prepare-do，直接 3 地域裸 do-goods |

## CSRF 算法

```python
def calc_csrf_code(skey: str) -> int:
    n = 5381
    for ch in skey:
        n += (n << 5) + ord(ch)
        n &= 0xFFFFFFFF
    return n & 0x7FFFFFFF
```

值 = `calc_csrf_code(skey)` 或 `calc_csrf_code(p_skey)`

## 错误码

| 错误码 | 含义 | 处理 |
|--------|------|------|
| 0 | 成功 | 去支付 |
| 408 | API 频率限制 | 等待重试 |
| 1100109 | 镜像不存在 | 切换 imageId 策略 |
| 1100110 | 正在执行其他操作 | 正常，其他地域可能已成功 |
| 1100136 | 售罄 | 换地域或结束 |
| 1101001 | 秒杀尚未开始 | 等整点 |

## 项目结构

```
tencent-cloud-seckill/
├── snap-api.py          # 主脚本（v20 纯API版）
├── save-auth.py         # 登录凭证保存工具
├── requirements.txt     # Python 依赖
├── .gitignore
├── README.md
├── logs/                # 运行日志（git 忽略）
└── blog-post.md         # 博客文章
```

## 版本历程

20 个版本迭代，从纯 HTTP 到 UI 自动化到纯 API+CDP，三周踩坑。

详见 [blog-post.md](blog-post.md)

## 免责声明

本项目仅供学习交流，请遵守腾讯云用户协议和相关法律法规。
