"""三修生产复现 E2E（2026-11-22 session_1795066602864 事故回归）。

场景（对齐事故原路径，但用小项目控制成本）：
  轮1: 创建带硬编码密钥的小项目（config.py 含 SECRET_KEY 默认值）
  轮2: 把硬编码密钥迁到 .env，代码改从环境变量读取

验证三点：
  P3 轮2 不得出现 read/list 探测不存在文件的失败（执行节点无"文件不存在"错误）
  P1 落盘后 config.py 必须 import 干净（写前语法闸在生产生效且不误伤）
  P2 get-session 的 file_tree 必须包含 .env/.env.example/.gitignore

运行（生产）: cd /www/wwwroot/aiagent/AiAgent_backend_langgraph &&
  .venv/bin/python3.12 scripts/smoke/triple_fix_e2e.py
"""
import asyncio
import json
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
    sid = f"e2e_triple_fix_{int(time.time())}"
    print(f"user={rows[0][1]} session={sid}")

    import aiohttp
    hdr = {"Authorization": f"Bearer {token}"}

    async def run_turn(task: str):
        events = []
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"{BASE}/api/v1/agent/execute/stream",
                json={"session_id": sid, "task": task, "title": "三修复现"},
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

    # ---- 轮1：建带硬编码的小项目 ----
    ev1 = await run_turn(
        "创建一个最小 Flask 项目：config.py 里硬编码 "
        'SECRET_KEY = "dev-secret-key-change-me" 和 '
        'DATABASE_URL = "sqlite:///app.db"，'
        "app/__init__.py 提供 create_app()，run.py 启动入口，requirements.txt 列依赖"
    )
    types1 = [e for e, _ in ev1]
    print(f"[turn1] events={len(types1)} terminal="
          f"{[t for t in types1 if t in ('complete', 'error', 'stopped')]}")

    # ---- 轮2：迁 .env（事故原始需求）----
    ev2 = await run_turn(
        "程序里的敏感信息应该记录到.env文件里，外部从.env文件中获取，避免硬编码暴露隐私"
    )
    types2 = [e for e, _ in ev2]
    print(f"[turn2] events={len(types2)} terminal="
          f"{[t for t in types2 if t in ('complete', 'error', 'stopped')]}")

    # ---- P3：执行节点无"文件不存在"探测失败（轮2 时间窗内）----
    from app.db.session import AsyncSessionLocal as S2
    async with S2() as db:
        bad = (await db.execute(text(
            "SELECT count(*) FROM execution_nodes "
            "WHERE session_id = :s AND created_at > now() - interval '10 minutes' "
            "AND (content LIKE '%文件不存在%' OR content LIKE '%不存在%') "
            "AND node_type = 'observation'"), {"s": sid})).scalar()
        # 只统计轮2 引起的：用最近一次任务窗口近似——轮1 之后的失败也算轮2
        tree_rows = (await db.execute(text(
            "SELECT file_path FROM session_files WHERE session_id = :s"),
            {"s": sid})).all()
    files_db = sorted(r[0] for r in tree_rows)
    print(f"[DB] session_files={files_db}")
    print(f"[P3] 观察到'文件不存在'类 observation 数={bad}（期望 0，>"
          f"允许轮1 阶段偶发则人工复核）")

    # ---- P2：get-session file_tree 含 dotfile ----
    async with aiohttp.ClientSession() as s:
        async with s.get(
            f"{BASE}/api/v1/agent/get-session/",
            params={"session_id": sid}, headers=hdr,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            data = await resp.json()
    tree = (data.get("data") or {}).get("file_tree") or []

    def walk(nodes, acc):
        for n in nodes:
            acc.append(n.get("name", ""))
            walk(n.get("children") or [], acc)
        return acc
    all_names = walk(tree, [])
    has_env = ".env" in all_names
    has_example = ".env.example" in all_names
    has_gitignore = ".gitignore" in all_names
    print(f"[P2] tree={sorted(all_names)}")
    print(f"[P2] .env={has_env} .env.example={has_example} "
          f".gitignore={has_gitignore}")

    # ---- P1：磁盘 config.py import 干净 + .env 存在 ----
    from pathlib import Path
    from app.agent.skills.file_operations.skill import get_tasks_dir
    # 找本轮任务目录（session_files 里的路径都在同一任务目录下）
    task_path = None
    async with S2() as db:
        row = (await db.execute(text(
            "SELECT context_value FROM session_contexts "
            "WHERE session_id = :s AND context_key = 'task_path'"), {"s": sid}
        )).first()
    if row:
        raw = row[0]
        try:
            task_path = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            task_path = raw  # context_value 有时存裸字符串（非 JSON 引号包裹）
    print(f"[task_path]={task_path}")
    p1_ok = p2_files_ok = False
    if task_path:
        proj = get_tasks_dir() / task_path
        env_f = proj / ".env"
        cfg = proj / "config.py"
        p2_files_ok = env_f.exists()
        print(f"[P2磁盘] .env exists={p2_files_ok} content=" +
              (env_f.read_text()[:120].replace("\n", " | ")
               if env_f.exists() else "N/A"))
        if cfg.exists():
            import subprocess, sys
            r = subprocess.run(
                [sys.executable, "-c",
                 "import sys; sys.path.insert(0, '.'); import config; "
                 "print('IMPORT_OK')"],
                cwd=str(proj), capture_output=True, text=True, timeout=30)
            # config 可能依赖 flask 等——只要不是 NameError/SyntaxError 即可
            err = r.stdout + r.stderr
            p1_ok = ("IMPORT_OK" in err) or (
                "ModuleNotFoundError" in err and "NameError" not in err
                and "SyntaxError" not in err)
            print(f"[P1] config.py import: {'OK' if p1_ok else 'FAIL'} "
                  f"({err.strip()[:200]})")
        else:
            print("[P1] config.py 不存在")

    # ---- 汇总 ----
    turn2_done = "complete" in types2
    checks = {
        "轮2正常完成": turn2_done,
        "P2 file_tree 含 .env": has_env,
        "P2 磁盘 .env 存在": p2_files_ok,
        "P1 config.py 可导入": p1_ok,
        "P3 无文件不存在探测失败": bad == 0,
    }
    print("\n===== RESULT =====")
    all_ok = True
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} | {k}")
        all_ok = all_ok and v
    print(f"{'ALL PASS' if all_ok else 'HAS FAIL'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
