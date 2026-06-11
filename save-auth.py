#!/usr/bin/env python3
r"""
腾讯云登录凭证保存工具 - CDP连接版

通过 CDP 连接到已打开调试端口的 Chrome，保存当前登录凭证。

前置条件：
  1. 关闭所有 Chrome 窗口
  2. 用调试端口启动 Chrome：
     Start-Process "D:\Programs\Chrome\App\chrome.exe" -ArgumentList "--remote-debugging-port=9222"
  3. 在打开的 Chrome 中登录腾讯云
  4. 运行本脚本

依赖：pip install playwright（不需要 playwright install chromium）
"""

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

CDP_URL = "http://127.0.0.1:9222"
AUTH_FILE = Path(__file__).parent / "auth-state.json"


async def main():
    print("正在连接 Chrome (CDP: http://127.0.0.1:9222)...")
    print("请确保 Chrome 已通过 --remote-debugging-port=9222 启动并登录腾讯云")
    print()

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(CDP_URL)
    except Exception as e:
        print(f"✗ 无法连接 Chrome！")
        print(f"  请确认已执行：")
        print(f'  Start-Process "D:\\Programs\\Chrome\\App\\chrome.exe" -ArgumentList "--remote-debugging-port=9222"')
        print(f"  错误详情: {e}")
        await playwright.stop()
        sys.exit(1)

    contexts = browser.contexts
    if not contexts:
        print("✗ Chrome 中没有打开的页面")
        await playwright.stop()
        sys.exit(1)

    context = contexts[0]
    print(f"✓ 已连接 Chrome，发现 {len(context.pages)} 个页面")

    # 保存凭证
    try:
        state = await context.storage_state()
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"✓ 认证状态已保存到 {AUTH_FILE}")
        print(f"  包含 {len(state.get('cookies', []))} 个 cookies")
    except Exception as e:
        print(f"✗ 保存凭证失败: {e}")
        await playwright.stop()
        sys.exit(1)

    # 断开连接（不关闭浏览器）
    await browser.close()
    await playwright.stop()
    print("\n✓ 完成！可以运行 snap-buy.py 开始抢购了")


if __name__ == "__main__":
    asyncio.run(main())
