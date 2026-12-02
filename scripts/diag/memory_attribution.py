"""会话内存归因脚本（开发环境专用，不进生产链路）。

用途：在**真实**的会话生命周期上做归因，而不是靠猜：

- 用 ``LiveService`` 起真实的 botright 会话（headless），按生产口径开满页面、
  跑一轮「导航 + 截图动作」后 ``force_close``；
- 每轮结束 ``gc.collect()`` 后采样：
  - ``/proc/self/smaps_rollup`` 的 Rss（进程真实占用）；
  - ``gc.get_objects()`` 里 Page / Request / Response / AgentV / ActionResult 的实例数；
  - ``tracemalloc`` 当前/峰值与 Top 分配点（显示增长最多的 file:line）。

判定口径（与验收一致）：
1. Rss 每轮结束后应回落到基线附近，不应单调上升；
2. Page / Request / Response / AgentV 数量应与「当前活跃会话数」成正比，会话关闭后归零。

用法：

    uv run python scripts/diag/memory_attribution.py --rounds 5 --pages 10
    uv run python scripts/diag/memory_attribution.py --rounds 3 --close-mode pool-soft

``--close-mode``：
- ``live``（默认）：``live_service.release_browser_session``（生产回收口径，内部 force_close）；
- ``pool-force``：``pool.release_session(force_close=True)``；
- ``pool-soft``：``pool.release_session(force_close=False)``（普通 close 分支）。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import gc
import sys
import threading
import time
import tracemalloc
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

#: 归因用的真实指纹行（本地 BiliRPADB.userbrowserinfo，148.0.7778.215）
DEFAULT_MID = 149416208
DEFAULT_BROWSER_ID = 104660032

#: 单个测试页内嵌的 iframe 数量（制造 document 级 Request/Response）
IFRAME_COUNT = 20


class ObjectCounts(BaseModel):
    """按类型统计的存活实例数（只统计与内存问题相关的类型）。"""

    page_wrapper: int = 0
    page_impl: int = 0
    context_wrapper: int = 0
    context_impl: int = 0
    agent_v: int = 0
    robotic_arm: int = 0
    request_wrapper: int = 0
    response_wrapper: int = 0
    request_impl: int = 0
    response_impl: int = 0
    frame_wrapper: int = 0
    cdp_session: int = 0
    action_result: int = 0


class AllocationLine(BaseModel):
    """tracemalloc 的一条分配点统计。"""

    file: str
    line: int
    size_mb: float
    blocks: int


class MemorySnapshot(BaseModel):
    """一次采样的完整快照。"""

    label: str
    rss_mb: float
    peak_rss_mb: float
    tracemalloc_current_mb: float
    tracemalloc_peak_mb: float
    objects: ObjectCounts
    top_allocations: list[AllocationLine] = Field(default_factory=list)
    allocated_blocks: int = 0
    type_census: dict[str, int] = Field(default_factory=dict)


@dataclass(slots=True)
class CycleOptions:
    """一轮「开满页面 → 跑动作 → 关会话」的参数。"""

    mid: int = DEFAULT_MID
    browser_id: int = DEFAULT_BROWSER_ID
    pages: int = 10
    close_mode: str = "live"
    keep_action_results: bool = False
    #: True 时用真正的 ScreenshotAction（走 ActionResult / output_vars 链路），
    #: False 时直接 page.screenshot（只看浏览器侧）
    use_action: bool = False


# ── 采样 ─────────────────────────────────────────────


def _read_smaps_rollup() -> tuple[float, float]:
    """读进程 Rss / VmHWM（单位 MB）。"""
    rss_kb = 0
    peak_kb = 0
    try:
        with open("/proc/self/smaps_rollup", encoding="utf-8") as fp:
            for line in fp:
                if line.startswith("Rss:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("VmHWM:"):
                    peak_kb = int(line.split()[1])
    except OSError:
        pass
    return rss_kb / 1024, peak_kb / 1024


def _top_mappings(limit: int = 5) -> list[tuple[str, float]]:
    """按**单块映射**列出 Rss（MB），用于判断 RSS 长在堆、匿名 mmap 还是文件映射上。"""
    entries: list[tuple[str, float]] = []
    current = ""
    rss_kb = 0
    try:
        with open("/proc/self/smaps", encoding="utf-8") as fp:
            for line in fp:
                if line[:1].isdigit() and "-" in line:
                    if current and rss_kb:
                        entries.append((current, round(rss_kb / 1024, 1)))
                    parts = line.split()
                    current = f"{parts[0]} {' '.join(parts[5:]) or '[anon]'}"
                    rss_kb = 0
                elif line.startswith("Rss:"):
                    rss_kb = int(line.split()[1])
    except OSError:
        return []
    if current and rss_kb:
        entries.append((current, round(rss_kb / 1024, 1)))
    entries.sort(key=lambda item: item[1], reverse=True)
    return entries[:limit]


def _type_key(obj: object) -> tuple[str, str]:
    cls = type(obj)
    return getattr(cls, "__module__", ""), cls.__qualname__


def _type_census() -> dict[str, int]:
    """按类型统计 gc 可见对象数量：用于在轮次之间做增量，找出"到底谁在涨"。"""
    counts: dict[str, int] = {}
    for obj in gc.get_objects():
        module, name = _type_key(obj)
        key = f"{module}.{name}"
        counts[key] = counts.get(key, 0) + 1
    return counts


#: (模块前缀, 类名) → ObjectCounts 字段名
_COUNT_RULES: tuple[tuple[str, str, str], ...] = (
    ("botright.playwright_mock.page", "Page", "page_wrapper"),
    ("playwright._impl._page", "Page", "page_impl"),
    ("botright.playwright_mock.browser", "BrowserContext", "context_wrapper"),
    (
        "playwright._impl._browser_context",
        "BrowserContext",
        "context_impl",
    ),
    ("hcaptcha_challenger.agent.challenger", "AgentV", "agent_v"),
    ("hcaptcha_challenger.agent.challenger", "RoboticArm", "robotic_arm"),
    ("botright.playwright_mock.routes", "Request", "request_wrapper"),
    ("botright.playwright_mock.routes", "Response", "response_wrapper"),
    ("playwright._impl._network", "Request", "request_impl"),
    ("playwright._impl._network", "Response", "response_impl"),
    ("botright.playwright_mock.frame", "Frame", "frame_wrapper"),
    ("playwright._impl._cdp_session", "CDPSession", "cdp_session"),
    ("app.services.execution.actions.base", "ActionResult", "action_result"),
)


def _count_objects() -> ObjectCounts:
    counts = ObjectCounts()
    for obj in gc.get_objects():
        key = _type_key(obj)
        for module_prefix, class_name, field in _COUNT_RULES:
            if key[1] == class_name and key[0].startswith(module_prefix):
                setattr(counts, field, getattr(counts, field) + 1)
                break
    return counts


def _top_allocations(limit: int = 8) -> list[AllocationLine]:
    snapshot = tracemalloc.take_snapshot()
    lines: list[AllocationLine] = []
    for stat in snapshot.statistics("lineno")[:limit]:
        frame = stat.traceback[0]
        lines.append(
            AllocationLine(
                file=str(frame.filename),
                line=frame.lineno,
                size_mb=round(stat.size / 1024 / 1024, 2),
                blocks=int(stat.count),
            )
        )
    return lines


def _growth_lines(
    prev: tracemalloc.Snapshot, cur: tracemalloc.Snapshot, limit: int = 6
) -> list[AllocationLine]:
    """两次 tracemalloc 快照相减：谁在涨（size_diff 为正的分配点）。"""
    lines: list[AllocationLine] = []
    for stat in cur.compare_to(prev, "lineno"):
        if stat.size_diff <= 0:
            continue
        frame = stat.traceback[0]
        lines.append(
            AllocationLine(
                file=str(frame.filename),
                line=frame.lineno,
                size_mb=round(stat.size_diff / 1024 / 1024, 2),
                blocks=int(stat.count_diff),
            )
        )
        if len(lines) >= limit:
            break
    return lines


def _malloc_trim() -> bool:
    """把 glibc 的空闲页归还给 OS（Linux 专用，失败静默）。

    Python 对象全部释放后 RSS 仍不回落，通常是 pymalloc arena / malloc 缓存
    还没还给内核；trim 一次才能看到「真实存活占用」。
    """
    try:
        libc = ctypes.CDLL("libc.so.6")
        return bool(libc.malloc_trim(0))
    except OSError:
        return False


def _snapshot(label: str) -> MemorySnapshot:
    gc.collect()
    _malloc_trim()
    rss_mb, peak_mb = _read_smaps_rollup()
    current, peak = tracemalloc.get_traced_memory()
    snap = MemorySnapshot(
        label=label,
        rss_mb=round(rss_mb, 1),
        peak_rss_mb=round(peak_mb, 1),
        tracemalloc_current_mb=round(current / 1024 / 1024, 2),
        tracemalloc_peak_mb=round(peak / 1024 / 1024, 2),
        objects=_count_objects(),
        top_allocations=_top_allocations(),
        allocated_blocks=sys.getallocatedblocks(),
        type_census=_type_census(),
    )
    print(
        f"[{label}] RSS={snap.rss_mb}MB(peak {snap.peak_rss_mb}) "
        f"traced={snap.tracemalloc_current_mb}MB "
        f"Page={snap.objects.page_wrapper}/{snap.objects.page_impl} "
        f"AgentV={snap.objects.agent_v} "
        f"Req={snap.objects.request_wrapper}/{snap.objects.request_impl} "
        f"Resp={snap.objects.response_wrapper}/{snap.objects.response_impl} "
        f"Ctx={snap.objects.context_wrapper}/{snap.objects.context_impl} "
        f"ActionResult={snap.objects.action_result} "
        f"threads={threading.active_count()}"
    )
    for line in snap.top_allocations[:5]:
        print(
            f"    {line.size_mb:>7.2f}MB x{line.blocks:<6} "
            f"{line.file}:{line.line}"
        )
    for name, mb in _top_mappings(4):
        print(f"    映射 {mb:>8.1f}MB  {name}")
    return snap


def _describe_ref(obj: object) -> str:
    """对象的简短标识（用于引用链打印）。"""
    name = f"{type(obj).__module__}.{type(obj).__qualname__}"
    if isinstance(obj, dict):
        keys = list(obj.keys())[:4]
        return f"{name}(len={len(obj)}, keys={keys})"
    if isinstance(obj, (list, tuple, set)):
        return f"{name}(len={len(obj)})"
    frame_name = getattr(getattr(obj, "f_code", None), "co_name", None)
    if frame_name:
        return f"{name}<{frame_name}>"
    return name


def _probe_holders(label: str, depth: int = 2) -> None:
    """打印泄漏对象的持有链（谁在引用它），用于定位真正的根引用。

    没有根引用的循环垃圾会被 ``gc.collect()`` 清掉，所以只要还能看到对象，
    就说明至少有一条**可达**引用链；这里逐层打印 referrer 类型，便于对到具体代码。
    """
    gc.collect()
    leaked = [
        obj
        for obj in gc.get_objects()
        if _type_key(obj)
        in {
            ("botright.playwright_mock.page", "Page"),
            ("botright.playwright_mock.browser", "BrowserContext"),
        }
    ]
    print(f"[probe:{label}] 存活包装对象 {len(leaked)} 个")
    for target in leaked[:2]:
        print(f"  ◇ {_describe_ref(target)} 的引用者：")
        for ref in gc.get_referrers(target):
            print(f"    - {_describe_ref(ref)}")
            if depth <= 1:
                continue
            for ref2 in gc.get_referrers(ref):
                print(f"        ↳ {_describe_ref(ref2)}")


# ── 本地测试页（避免依赖外网，但会真的产生 document 请求） ─────────


class _LocalPageHandler(BaseHTTPRequestHandler):
    """返回内嵌 N 个 iframe 的页面；``/frame`` 返回叶子页。"""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        if self.path.startswith("/frame"):
            body = b"<!doctype html><title>frame</title><p>leaf</p>"
        else:
            iframes = "".join(
                f'<iframe src="/frame?i={idx}&t={time.time()}"></iframe>'
                for idx in range(IFRAME_COUNT)
            )
            body = (
                "<!doctype html><title>diag</title><body>"
                f"{iframes}</body>"
            ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - 静默访问日志
        return


def _start_local_server() -> tuple[HTTPServer, str]:
    # 刻意用**单线程**服务器：ThreadingHTTPServer 每个请求起一个线程，
    # 线程栈与 glibc 的 per-arena 缓存会让 RSS 涨得与业务代码无关。
    server = HTTPServer(("127.0.0.1", 0), _LocalPageHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}/"


# ── 单轮生命周期 ─────────────────────────────────────


async def run_cycle(options: CycleOptions, round_no: int, local_url: str) -> None:
    """跑一轮：建会话 → 开满页面 → 导航 + 截图 → 关页面 → 关会话。"""
    # 导入顺序敏感：session 包的 __init__ 必须先于 pool 被加载，
    # 否则 playwright_pool → base_engines → session.page_health 会反向触发
    # session.__init__ → live_service → playwright_pool 的循环导入。
    from app.services.RPA_browser.session import live_service

    from app.services.RPA_browser.session.page_registry import page_registry

    from app.services.RPA_browser.browser_session_pool.playwright_pool import (
        get_default_session_pool,
    )
    from app.models.runtime.session import BrowserSessionRemoveParams
    from app.config import settings

    run_id = f"diag-{round_no}-{int(time.time() * 1000)}"
    key = (options.mid, options.browser_id)
    results: list[str] = []
    # 与 OpenPageAction 一致：容量取自配置（生产 10），不是 open_page 的默认 8
    capacity = int(settings.browser_max_pages_per_context)

    entry = await live_service.get_or_create_browser_session_entry(
        mid=options.mid, browser_id=options.browser_id, headless=True
    )
    page = await entry.browser_session.get_current_page()
    page_registry.bind_main(key, page)
    await page.goto(local_url, wait_until="load")

    opened = [page]
    for idx in range(max(0, options.pages - 1)):
        opened.append(
            await page_registry.open_page(
                key,
                alias=f"aux{idx}",
                opener=page,
                owner_run_id=run_id,
                url=local_url,
                capacity=capacity,
                acquire_timeout=30,
            )
        )

    # 模拟工作流里的截图动作：base64 进 ActionResult.data，随 results 一起活到轮末
    if options.use_action:
        from app.models.execution.action_param_models import ScreenshotParams
        from app.services.execution.actions.screenshot import ScreenshotAction

        for target in opened:
            action = ScreenshotAction.new_action(
                mid=options.mid,
                page=target,
                variables={},
                params=ScreenshotParams(type="jpeg", quality=60),
            )
            result = await action.execute()
            if not result.success:
                raise RuntimeError(f"ScreenshotAction 失败: {result.error}")
            results.append(str(result.data))
    else:
        for target in opened:
            raw = await target.screenshot(type="jpeg", quality=60)
            results.append(base64.b64encode(raw).decode())

    await page_registry.close_owned(key, run_id)

    if options.close_mode == "live":
        await live_service.release_browser_session(options.mid, options.browser_id)
    else:
        await get_default_session_pool().release_session(
            BrowserSessionRemoveParams(
                mid=options.mid,
                browser_id=options.browser_id,
                force_close=options.close_mode == "pool-force",
            )
        )

    if not options.keep_action_results:
        results.clear()
    del opened, page, entry


# ── 主流程 ───────────────────────────────────────────


async def _main(options: CycleOptions, rounds: int, probe: bool = False) -> None:
    # 只用 12 层栈：快照本身会占用可观内存（每个存活块都要存调用栈），
    # 层数太深会让「测量工具自己」成为 RSS 增长的主要来源。
    tracemalloc.start(12)
    snapshots: list[MemorySnapshot] = [_snapshot("baseline")]
    # 只保留前后两份 tracemalloc 快照（相减用），否则快照自身会把 RSS 顶上去
    prev_trace = tracemalloc.take_snapshot()
    # 本地测试站点全程只起一次：ThreadingHTTPServer 每个请求一个线程，
    # 每轮新建会不断产生新线程（每个线程带一份 glibc malloc arena），
    # 那部分 RSS 与业务无关，会把归因结果带偏。
    server, local_url = _start_local_server()

    for round_no in range(1, rounds + 1):
        started = time.time()
        await run_cycle(options, round_no, local_url)
        elapsed = time.time() - started
        print(f"--- round {round_no} 完成，用时 {elapsed:.1f}s")
        snapshots.append(_snapshot(f"round-{round_no}"))
        cur_trace = tracemalloc.take_snapshot()
        print("  ↳ 本轮净增长 Top 分配点：")
        for line in _growth_lines(prev_trace, cur_trace):
            print(
                f"    {line.size_mb:>7.2f}MB x{line.blocks:<6} "
                f"{line.file}:{line.line}"
            )
        del prev_trace
        prev_trace = cur_trace
        if probe:
            _probe_holders(f"round-{round_no}")

    server.shutdown()

    baseline = snapshots[0]
    print("\n=== 每轮相对基线 ===")
    for snap in snapshots[1:]:
        print(
            f"{snap.label}: RSS {snap.rss_mb - baseline.rss_mb:+.1f}MB, "
            f"traced {snap.tracemalloc_current_mb - baseline.tracemalloc_current_mb:+.2f}MB, "
            f"Page {snap.objects.page_wrapper}, AgentV {snap.objects.agent_v}, "
            f"Resp {snap.objects.response_wrapper}, "
            f"ActionResult {snap.objects.action_result}"
        )

    print("\n=== 逐轮增量（第 N 轮 vs 第 N-1 轮，单调上升即为泄漏） ===")
    for prev, snap in zip(snapshots, snapshots[1:]):
        print(
            f"{snap.label}: RSS {snap.rss_mb - prev.rss_mb:+.1f}MB, "
            f"traced {snap.tracemalloc_current_mb - prev.tracemalloc_current_mb:+.2f}MB, "
            f"blocks {snap.allocated_blocks - prev.allocated_blocks:+d}, "
            f"Page {snap.objects.page_wrapper - prev.objects.page_wrapper:+d}, "
            f"PageImpl {snap.objects.page_impl - prev.objects.page_impl:+d}, "
            f"AgentV {snap.objects.agent_v - prev.objects.agent_v:+d}, "
            f"Req {snap.objects.request_wrapper - prev.objects.request_wrapper:+d}, "
            f"Resp {snap.objects.response_wrapper - prev.objects.response_wrapper:+d}, "
            f"Ctx {snap.objects.context_wrapper - prev.objects.context_wrapper:+d}"
        )

    print("\n=== 对象类型增量 Top（第 N 轮 vs 第 N-1 轮） ===")
    for prev, snap in zip(snapshots, snapshots[1:]):
        deltas = {
            name: count - prev.type_census.get(name, 0)
            for name, count in snap.type_census.items()
        }
        grown = sorted(
            ((name, delta) for name, delta in deltas.items() if delta > 0),
            key=lambda item: item[1],
            reverse=True,
        )[:5]
        print(f"{snap.label}: " + ", ".join(f"{name}+{d}" for name, d in grown))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RPA 会话内存归因")
    parser.add_argument("--rounds", type=int, default=5, help="轮数")
    parser.add_argument("--pages", type=int, default=10, help="每轮开满的页面数")
    parser.add_argument("--mid", type=int, default=DEFAULT_MID)
    parser.add_argument("--browser-id", type=int, default=DEFAULT_BROWSER_ID)
    parser.add_argument(
        "--close-mode",
        choices=("live", "pool-force", "pool-soft"),
        default="live",
    )
    parser.add_argument(
        "--keep-action-results",
        action="store_true",
        help="轮末不清空截图结果（用于确认 ActionResult 是否被长生命周期引用）",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="每轮结束打印存活 Page/BrowserContext 包装对象的引用链",
    )
    parser.add_argument(
        "--use-action",
        action="store_true",
        help="用真正的 ScreenshotAction 截图（验证 ActionResult / base64 内联上限链路）",
    )
    return parser


if __name__ == "__main__":
    args = build_parser().parse_args()
    asyncio.run(
        _main(
            CycleOptions(
                mid=args.mid,
                browser_id=args.browser_id,
                pages=args.pages,
                close_mode=args.close_mode,
                keep_action_results=args.keep_action_results,
                use_action=args.use_action,
            ),
            rounds=args.rounds,
            probe=args.probe,
        )
    )
