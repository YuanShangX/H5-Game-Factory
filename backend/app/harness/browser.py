"""Real Chromium contexts restricted to one game's own local HTTP path."""

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.async_api import Browser, Page, Request, Route, async_playwright
from playwright.async_api import Error as BrowserError

from app.errors import AppError
from app.harness.preview import isolated_site
from app.production.spec import Device


@dataclass
class Observation:
    page: Page
    failures: list[str] = field(default_factory=list)
    loaded: set[str] = field(default_factory=set)
    blocked: list[str] = field(default_factory=list)


@asynccontextmanager
async def browser_session():
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                args=["--disable-background-networking", "--disable-component-update"]
            )
            try:
                yield browser
            finally:
                await browser.close()
    except BrowserError as error:
        raise AppError(
            503, "browser_interrupted", "浏览器启动或会话中断，请检查 Chromium 环境"
        ) from error


@asynccontextmanager
async def play_page(browser: Browser, url: str, device: Device):
    ctx = await browser.new_context(
        viewport={"width": device.width, "height": device.height},
        device_scale_factor=1,
        is_mobile=device.touch,
        has_touch=device.touch,
        service_workers="block",
        accept_downloads=False,
        locale="zh-CN",
        permissions=[],
    )
    try:
        page = await ctx.new_page()
        obs = Observation(page)
        prefix = url.rsplit("/", 1)[0] + "/"
        interrupted = False

        def request_failed(request: Request):
            # Only the browser's own network event for the local site is trusted.
            # Console text, blocked external requests and HTTP 404s are game errors.
            nonlocal interrupted
            if request.url.startswith(prefix) and request.failure == "net::ERR_NETWORK_CHANGED":
                interrupted = True

        async def filter_route(route: Route):
            if route.request.url.startswith(prefix):
                await route.continue_()
            else:
                obs.blocked.append(urlsplit(route.request.url).scheme)
                await route.abort("blockedbyclient")

        def record(response):
            path = response.url.removeprefix(prefix).split("?")[0]
            if response.status >= 400:
                obs.failures.append(f"资源 {path[:180]} 返回 {response.status}")
            elif response.url.startswith(prefix):
                obs.loaded.add(path)

        await ctx.route("**/*", filter_route)

        def script_error(error):
            # Keep locations from the isolated bundle but never expose the site token.
            stack = (error.stack or "").replace(prefix, "./").splitlines()
            frames = [s.strip() for s in stack if "./game.js:" in s][:3]
            reason = str(error).replace(prefix, "./")[:350]
            obs.failures.append(" · ".join([reason, *frames])[:700])

        page.on("pageerror", script_error)
        page.on("requestfailed", request_failed)
        page.on("response", record)
        page.on(
            "console",
            lambda msg: (
                obs.failures.append(msg.text[:420].replace(prefix, "./"))
                if msg.type == "error"
                else None
            ),
        )
        page.set_default_timeout(5000)
        yield obs
        if interrupted:
            raise AppError(
                503,
                "browser_interrupted",
                "浏览器报告本机网络切换，资源加载中断。请重跑完整步骤。",
            )
    finally:
        await ctx.close()


async def startup(root, digest, device: Device) -> dict:
    with isolated_site(root, digest) as url:
        async with browser_session() as browser, play_page(browser, url, device) as obs:
            try:
                await obs.page.goto(url, wait_until="load", timeout=18000)
                await obs.page.locator("canvas#game").wait_for(state="visible", timeout=8500)
                await obs.page.wait_for_timeout(450)
                visible = await obs.page.locator("canvas#game").evaluate(
                    "c=>c.width>0 && c.height>0 && c.clientWidth>1 && c.clientHeight>1"
                )
                if not visible:
                    obs.failures.append("画布无有效显示尺寸")
            except BrowserError:
                if obs.page.is_closed() or not browser.is_connected():
                    raise
                obs.failures.append("启动后没有找到可见的 canvas#game")
            if obs.blocked:
                obs.failures.append("检测到外部资源请求")
            return {
                "ok": not obs.failures,
                "errors": obs.failures[:8],
                "loaded": sorted(obs.loaded),
            }
