"""Future verification skeleton: ``hls_index_only`` 回放实测（wave-6 todo 67）.

本文件是**执行文档**，不是 CI 用例：文件名不匹配 ``test_*.py``，且没有任何
``def test_``，pytest / CI 三套门禁（``tests/unit`` / ``tests/architecture`` /
``-m postgres``）均不收集它——详见同目录 ``README.md``。环境就绪前**禁止**以
「未通过」为由移除或降级 ``hls_index_only`` 模式：该模式与
``GET /api/v1/media/sessions/{id}/playback``、``.../hls/index.m3u8`` 端点均
保持受支持、可显式选择（``src/services/media_playback.py`` 的
``_PLAYBACK_MODES``）。

TODO 条目（docs/todo.md「已知问题」）：

- **owner**：前端回放
- **前提**：真实 GPU 环境（h.265 硬件解码已落地）。当初默认切离
  ``hls_index_only`` 是因为旧环境 MSE append 失败；GPU 解码落地后 h.265 已能
  正常解码，需重新评估是否回到默认。
- **退出准则**：本骨架的 e2e 在 GPU 环境下对 h.265 录像**稳定**渲出画面帧
  （3 连跑）、且无 MSE append 报错，方可重新评估把 ``hls_index_only``
  设为默认可放模式；否则保持 ``merged_stream`` 为默认，本条目继续挂起。

启用方式（GPU 环境就绪后）：按 STEPS 补全 TODO 标记处的选择器/种子数据，将
实现迁入 ``frontend/e2e-live/``（Playwright spec，workflow 已有
``Playwright E2E (manual only)`` job）或改名为 ``test_*.py`` 挂手动标记。
"""

from __future__ import annotations

import sys
from typing import Final

EXPECTED_MODE: Final = "hls_index_only"

#: 采样 currentTime 的间隔（秒）与判定播放推进所需的最大停滞容忍。
PROGRESS_SAMPLE_GAP_SECONDS: Final = 3.0
#: 稳定性要求：连续跑通次数。
STABLE_RUN_COUNT: Final = 3

STEPS: Final = (
    "1. 部署：backend 以环境变量 SESSION_PLAYBACK_MODE=hls_index_only 启动，"
    "宿主机具备可用的 h.265 硬件解码；前端用常规构建（含 SessionPlaybackModal / "
    "HlsVideoPlayer，hls.js 走 MSE）。",
    "2. 种子数据：至少 1 个 sealed session，源文件为真实摄像头 h.265 MP4、约 2 分钟、"
    "多段（index manifest 含 >1 个 EXTINF 分片）。",
    "3. API 面断言（可先用 curl / httpx）：GET /api/v1/media/sessions/{id}/playback 返回 "
    "playback_mode == 'hls_index_only' 且 playback_url == hls_url（签名 index.m3u8），"
    "该 URL GET 200、Content-Type 为 application/vnd.apple.mpegurl。",
    "4. Playwright（chromium）登录管理后台 → 事件与回放页 → 打开该 session 的回放弹窗"
    "（SessionPlaybackModal，渲染出 .playback-grid 内的 <video>）。",
    "5. 挂 console / pageerror 监听：捕获 hls.js 的 appendBuffer / bufferStatus / media "
    "报错与任何 MediaError（video.error）。",
    "6. MSE 推进断言（核心，与 docs/todo.md 的『真的渲染出画面帧』同义）："
    "hls.js 已 attachMedia（MANIFEST_PARSED / FRAG_BUFFERED 事件后），"
    "video.videoHeight > 0（真出帧）、video.buffered.length > 0、"
    "两次间隔 PROGRESS_SAMPLE_GAP_SECONDS 采样 video.currentTime 严格递增；"
    "video.error 为 null；步骤 5 监听器零命中。",
    "7. 证据：截图与 console 落盘 .omo/evidence/architecture-refactor-2026-11/todo-67/"
    "playwright/；记录每跑的分片数与解码路径（hw/sw）。连续 STABLE_RUN_COUNT 次全绿。",
)


def run_hls_index_only_playback_check(
    base_url: str,
    session_id: int,
    username: str,
    password: str,
    evidence_dir: str = "/tmp/hls-index-only-check",
) -> None:
    """GPU 环境下运行 Playwright 实测（骨架——步骤完整，实现留 TODO）。

    需要 ``pip install playwright && playwright install chromium``（仅未来
    手动执行环境；仓库依赖不引入）。
    """
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError as exc:  # pragma: no cover - 仓库不装 playwright
        raise RuntimeError(
            "playwright 未安装。本骨架只在 GPU 实测环境手动运行："
            "pip install playwright && playwright install chromium"
        ) from exc

    with sync_playwright() as pw:
        browser = pw.chromium.launch()  # TODO: GPU 机器上按需加硬件解码相关 launch args
        page = browser.new_page()
        console_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: console_errors.append(str(err)))

        # TODO(种子数据): 预先登录拿 storage state 或走 UI 表单登录（选择器以现状为准）。
        page.goto(f"{base_url}/login")
        page.fill('input[name="username"]', username)  # TODO: 对齐登录页实际选择器
        page.fill('input[name="password"]', password)
        page.keyboard.press("Enter")

        # TODO(选择器): 事件与回放页打开指定 session 的回放弹窗（SessionPlaybackModal）。
        page.goto(f"{base_url}/events")
        # e.g. page.get_by_text(f"#{session_id}").get_by_role("button").click()

        video = page.locator(".playback-grid video")
        expect(video).to_have_count(1, timeout=15000)
        video.wait_for(state="visible")

        # 步骤 3 的 API 面断言可直接在页面上下文里 fetch 签名 URL 前先取 playback payload。
        payload = page.evaluate(
            "async (id) => (await fetch(`/api/v1/media/sessions/${id}/playback`,"
            " { headers: { Authorization: `Bearer ${localStorage.getItem('token')}` } }))"
            ".then((r) => r.json())",
            session_id,
        )
        assert payload["data"]["playback_mode"] == EXPECTED_MODE, payload["data"]
        assert payload["data"]["playback_url"] == payload["data"]["hls_url"], payload["data"]

        # 步骤 6：MSE 真的在推进（h.265 渲出画面帧），而非只拿到 manifest。
        video.evaluate("v => v.play()")
        first = video.evaluate("v => v.currentTime")
        page.wait_for_timeout(PROGRESS_SAMPLE_GAP_SECONDS * 1000)
        snapshot = video.evaluate(
            "v => ({ t: v.currentTime, h: v.videoHeight, b: v.buffered.length, e: v.error })"
        )
        assert snapshot["t"] > first, f"currentTime 未推进: {first} -> {snapshot}"
        assert snapshot["h"] > 0, f"videoHeight=0，未渲出画面帧: {snapshot}"
        assert snapshot["b"] > 0, f"buffered 为空: {snapshot}"
        assert snapshot["e"] is None, f"MediaError: {snapshot}"
        mse_errors = [m for m in console_errors if any(k in m.lower() for k in ("append", "mse"))]
        assert not mse_errors, f"控制台 MSE 报错: {mse_errors}"

        page.screenshot(path=f"{evidence_dir}/hls_index_only.png", full_page=True)
        browser.close()


def main() -> int:
    """打印执行清单；骨架阶段运行本文件即完成「文档可达」自检。"""
    print("hls_index_only 回放实测骨架（非 CI；owner: 前端回放）")
    print(f"期望模式: {EXPECTED_MODE}；稳定跑通要求: {STABLE_RUN_COUNT} 次")
    print("前提: 真实 GPU 环境（h.265 硬件解码）+ 运行中的 backend/frontend + h.265 种子 session")
    for step in STEPS:
        print("-", step)
    print(
        "退出准则: e2e 稳定渲出画面帧且无 MSE append 报错 → 重新评估默认模式；"
        "在此之前 hls_index_only 保持受支持、可显式选择（本骨架不构成移除该模式的依据）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
