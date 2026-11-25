"""四类常见错误生产冒烟（2026-11-25 session_1795066602864 事故回归）。

场景（对齐事故原路径，小项目控制成本）：
  轮1: 创建最小项目骨架（tests/ + app/）
  轮2: 给项目补一个测试并运行测试套件（事故原始诉求）

验证四点（对应 A1-A4 修复）：
  ① 无「计划参数无效 / 参数结构疑似崩坏」（A1 schema 注入 + A2 sandbox 别名重写）
  ② 无「ModuleNotFoundError: No module named 'app'」（A3 sandbox file 模式 sys.path）
  ③ 无「operation=* 缺少目标参数」（A2 别名重写后不再缺 code/file）
  ④ 无「提到的文件未生成」假缺失（A4 承诺种子收紧 + 承诺清单注入）

运行（生产）: cd /www/wwwroot/aiagent/AiAgent_backend_langgraph &&
  .venv/bin/python3.12 scripts/smoke/four_errors_e2e.py
"""
import asyncio
import sys
import time

sys.path.insert(0, "/www/wwwroot/aiagent/AiAgent_backend_langgraph")

BASE = "http://127.0.0.1:8009"


async def main():
    import logging
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    from app.core.security import create_access_token
    from app.db.session import AsyncSessionLocal
    from sqlalchemy import text

    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            text("SELECT id, username FROM users ORDER BY id LIMIT 1"))).all()
    token = create_access_token(str(rows[0][0]))
    sid = f"e2e_four_errors_{int(time.time())}"
    print(f"user={rows[0][1]} session={sid}")

    import aiohttp
    hdr = {"Authorization": f"Bearer {token}"}

    async def run_turn(task: str):
        events = []
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"{BASE}/api/v1/agent/execute/stream",
                json={"session_id": sid, "task": task, "title": "四错误冒烟"},
                headers=hdr,
                timeout=aiohttp.ClientTimeout(total=300),
            ) as resp:
                print(f"[turn] HTTP {resp.status}")
                buf = ""
                async for chunk in resp.content.iter_any():
                    buf += chunk.decode("utf-8", "replace")
                    while "\n\n" in buf:
                        block, buf = buf.split("\n\n", 1)
                        etype, data = "", ""
                        for ln in block.split("\n"):
                            if ln.startswith("event:"):
                                etype = ln[6:].strip()
                            elif ln.startswith("data:"):
                                data = ln[5:].strip()
                        if etype:
                            events.append((etype, data))
        return events

    # ---- 轮1：小项目骨架（含 tests/，为轮2「跑测试」铺路）----
    ev1 = await run_turn(
        "创建一个最小 Python 项目：app/__init__.py 提供 greet()，"
        "tests/test_greet.py 用 assert 测 greet，"
        "run_tests.py 用标准库 unittest 发现并运行 tests 目录"
    )
    types1 = [e for e, _ in ev1]
    print(f"[turn1] events={len(types1)} terminal="
          f"{[t for t in types1 if t in ('complete', 'error', 'stopped')]}")

    # ---- 轮2：补测试并运行（事故原始诉求）----
    ev2 = await run_turn("补一个新测试用例，然后运行整个测试套件")
    types2 = [e for e, _ in ev2]
    print(f"[turn2] events={len(types2)} terminal="
          f"{[t for t in types2 if t in ('complete', 'error', 'stopped')]}")

    # ---- 四类错误扫描：轮1+轮2 全量事件文本 ----
    # ④ 注意：「尚未创建」是承诺缺件的**正常观察句**（TC-S4-09 契约）——
    # 真缺失会被拦截并自愈（本脚本 2026-11-25 实测：拦截→write→跑测→3 tests OK）。
    # 只有「提到的文件未生成」旧文案 + 收尾仍失败才算 ④ 失败。
    all_text = "\n".join(d for _, d in ev1 + ev2)
    patterns = {
        "①计划参数无效": ["参数结构疑似崩坏", "计划参数无效", "params_invalid"],
        "②ModuleNotFoundError app": ["ModuleNotFoundError: No module named 'app'"],
        "③缺少目标参数": ["缺少目标参数", "MISSING_PARAM"],
        "④承诺文件假缺失(旧文案)": ["提到的文件未生成"],
    }
    ok = True
    for name, keys in patterns.items():
        hits = [k for k in keys if k in all_text]
        status = "PASS" if not hits else "FAIL"
        if hits:
            ok = False
        print(f"[{status}] {name}" + (f" hits={hits}" if hits else ""))

    # ---- 观察节点复扫（correction 文案可能只进库不进 SSE）----
    from app.db.session import AsyncSessionLocal as S2
    async with S2() as db:
        rows = (await db.execute(text(
            "SELECT COALESCE(content,'') FROM execution_nodes "
            "WHERE session_id = :s ORDER BY id"), {"s": sid})).all()
    db_text = "\n".join(r[0] for r in rows)
    for name, keys in patterns.items():
        hits = [k for k in keys if k in db_text]
        if hits:
            ok = False
            print(f"[FAIL][DB] {name} hits={hits}")
    # ④ 补充：承诺缺件观察允许出现，但最后一条 observation 必须已修复（已完成）
    last_obs = next((r[0] for r in reversed(rows) if "完成状态" in r[0]), "")
    healed = "已完成" in last_obs
    print(f"[{'PASS' if healed else 'FAIL'}] ④缺件自愈（末观察={last_obs[:80]}）")
    if not healed:
        ok = False
    # ②③ 补充：sandbox 跑过 run_tests.py 且无 app 寻址错误 = A3 生效
    ran_tests = "run_tests.py" in db_text
    print(f"[{'PASS' if ran_tests else 'FAIL'}] sandbox 执行过 run_tests.py（A3 sys.path 验证载体）")
    if not ran_tests:
        ok = False
    print(f"[DB] execution_nodes={len(rows)}")
    print(f"[RESULT] {'ALL_PASS' if ok else 'HAS_FAIL'} session={sid}")
    return 0 if ok else 1


sys.exit(asyncio.run(main()))
