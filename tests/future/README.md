# tests/future/ — 未来验证骨架（不进 CI）

本目录存放**尚未满足执行前提**的验证骨架：代码与步骤是完整文档，但依赖的环境
（真实 GPU / h.265 硬件解码、可登录的 backend+frontend 实例）还不具备，因此
**不进入 CI 门禁**。

不被收集的原因（三重保证）：

1. 文件名一律不匹配 pytest 默认的 `python_files = test_*.py / *_test.py`；
2. 文件内没有任何 `def test_…` 函数，即使被改名/强制指定也不会产出用例；
3. CI 只跑 `pytest tests/unit`、`pytest tests/architecture`、`pytest -m postgres`；
   `-m postgres` 全量收集时本目录贡献 0 个 item，**不会以任何 SKIPPED 形式计入
   「no silent skip」门禁**（门禁统计的是 collected 用例的 skip，见
   `.github/workflows/ci.yml` 的 SKIPPED grep）。

当前条目：

| 文件 | 对应 TODO | 前提 | owner |
|---|---|---|---|
| `hls_index_only_playback_check.py` | docs/todo.md「已知问题」→ `hls_index_only` 重新作为默认回放的验证 | 真实 GPU 环境（h.265 硬件解码）+ 运行中的 backend/frontend | 前端回放 |

环境就绪后的启用方式：按骨架内 STEPS 补全 Playwright 断言，把文件改名为
`test_hls_index_only_playback.py` 并放到 `frontend/e2e-live/`（Playwright spec）
或标记为手动 e2e，不改变 CI 的 pytest 门禁。
