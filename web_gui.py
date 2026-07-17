#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""grok-build-auth Web GUI — 本地可视化操作面板。

启动:
    .venv\\Scripts\\activate
    python web_gui.py
    # 浏览器打开 http://127.0.0.1:8787
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from flask import Flask, Response, jsonify, render_template, request, send_from_directory

_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env")
except Exception:
    pass

import run as run_mod
from xconsole_client.xai_oauth import CLIPROXYAPI_GROK_BASE_URL, default_cliproxyapi_auth_dir

try:
    import xai_build_quota_probe as quota_mod
except Exception:
    quota_mod = None  # type: ignore

app = Flask(
    __name__,
    template_folder=str(_ROOT / "web_gui" / "templates"),
    static_folder=str(_ROOT / "web_gui" / "static"),
)

ENV_PATH = _ROOT / ".env"
ENV_KEYS = [
    "YESCAPTCHA_API_KEY",
    "TEMPMAIL_API_KEY",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "CLOUDFLARE_D1_DB_ID",
    "ALIAS_MAIL_DOMAINS",
    "ALIAS_EXTRA_DOMAINS",
    "CLIPROXYAPI_AUTH_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    # Sub2API 远程导入
    "SUB2API_BASE_URL",
    "SUB2API_ADMIN_API_KEY",
    "SUB2API_GROUP_NAME",
]
SECRET_KEYS = {
    "YESCAPTCHA_API_KEY",
    "TEMPMAIL_API_KEY",
    "CLOUDFLARE_API_TOKEN",
    "SUB2API_ADMIN_API_KEY",
}

# ---------------------------------------------------------------------------
# 任务状态
# ---------------------------------------------------------------------------
_job_lock = threading.Lock()
_job: dict[str, Any] = {
    "id": None,
    "status": "idle",  # idle | running | done | error
    "started_at": None,
    "finished_at": None,
    "params": None,
    "results": [],
    "summary": None,
    "error": None,
}
_logs: list[dict[str, str]] = []
_logs_lock = threading.Lock()
_log_seq = 0
_stop_flag = threading.Event()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _append_log(line: str, level: str = "info") -> None:
    global _log_seq
    text = (line or "").rstrip("\n")
    if not text:
        return
    with _logs_lock:
        _log_seq += 1
        _logs.append(
            {
                "id": _log_seq,
                "ts": _now_iso(),
                "level": level,
                "msg": text,
            }
        )
        # 保留最近 5000 条
        if len(_logs) > 5000:
            del _logs[: len(_logs) - 5000]


class _LogWriter(io.TextIOBase):
    """把 print 输出接到内存日志。"""

    def __init__(self, level: str = "info"):
        self.level = level
        self._buf = ""

    def write(self, s: str) -> int:  # type: ignore[override]
        if not isinstance(s, str):
            s = str(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                _append_log(line, self.level)
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            _append_log(self._buf, self.level)
            self._buf = ""


# ---------------------------------------------------------------------------
# .env 读写
# ---------------------------------------------------------------------------
def _parse_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            data[key] = val
    return data


def _write_env_file(path: Path, updates: dict[str, str]) -> None:
    """合并写入 .env，保留原有注释与未知键。"""
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    else:
        example = _ROOT / ".env.example"
        if example.exists():
            existing_lines = example.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    out: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(raw)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(raw)

    for key, val in updates.items():
        if key not in seen:
            out.append(f"{key}={val}")

    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return value[:4] + "*" * (len(value) - 8) + value[-4:]


def _apply_env_to_process(cfg: dict[str, str]) -> None:
    """同步到 os.environ 与 run 模块缓存变量。"""
    for key in ENV_KEYS:
        if key in cfg:
            os.environ[key] = cfg[key]
    # 清理空代理
    for k in ("HTTPS_PROXY", "HTTP_PROXY"):
        if not os.environ.get(k):
            os.environ.pop(k, None)

    run_mod.YESCAPTCHA_KEY = os.environ.get("YESCAPTCHA_API_KEY", "")
    run_mod.TEMPMAIL_KEY = os.environ.get("TEMPMAIL_API_KEY", "")
    run_mod.PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""

    try:
        from dotenv import load_dotenv

        load_dotenv(ENV_PATH, override=True)
    except Exception:
        pass


def _public_config() -> dict[str, Any]:
    raw = _parse_env_file(ENV_PATH)
    # 也合并当前环境变量（若 .env 缺项）
    for k in ENV_KEYS:
        if not raw.get(k) and os.environ.get(k):
            raw[k] = os.environ[k]

    public: dict[str, Any] = {}
    for k in ENV_KEYS:
        v = raw.get(k, "")
        if k in SECRET_KEYS:
            public[k] = {
                "set": bool(v),
                "masked": _mask_secret(v) if v else "",
            }
        else:
            public[k] = v

    auth_dir = raw.get("CLIPROXYAPI_AUTH_DIR") or str(default_cliproxyapi_auth_dir())
    public["_meta"] = {
        "env_path": str(ENV_PATH),
        "auth_dir": auth_dir,
        "root": str(_ROOT),
        "default_base_url": CLIPROXYAPI_GROK_BASE_URL,
    }
    return public


# ---------------------------------------------------------------------------
# 任务执行
# ---------------------------------------------------------------------------
def _reset_run_module_state() -> None:
    run_mod._results = []
    run_mod._done = 0
    run_mod._total = 0
    run_mod._t0 = 0.0


def _run_job(params: dict[str, Any]) -> None:
    global _job
    job_id = params.get("job_id") or f"job-{int(time.time())}"

    with _job_lock:
        _job = {
            "id": job_id,
            "status": "running",
            "started_at": _now_iso(),
            "finished_at": None,
            "params": params,
            "results": [],
            "summary": None,
            "error": None,
        }

    with _logs_lock:
        _logs.clear()
    _stop_flag.clear()
    _append_log(f"任务启动: {job_id}", "info")
    _append_log(f"参数: {json.dumps(params, ensure_ascii=False)}", "info")

    # 应用配置（每次任务启动都从 .env 重载，避免 GUI 常驻进程用旧环境）
    try:
        from dotenv import load_dotenv

        load_dotenv(ENV_PATH, override=True)
    except Exception:
        pass
    cfg = _parse_env_file(ENV_PATH)
    _apply_env_to_process(cfg)

    # 强制刷新 alias_mail 模块级缓存（其默认在 import 时读一次 env）
    try:
        alias_dir = str(_ROOT / "alias_mail")
        if alias_dir not in sys.path:
            sys.path.insert(0, alias_dir)
        import alias_mail as _alias_mail  # type: ignore

        if hasattr(_alias_mail, "refresh_config"):
            _alias_mail.refresh_config()
    except Exception:
        pass

    if not run_mod.YESCAPTCHA_KEY:
        _finish_error("YESCAPTCHA_API_KEY 未设置，请先在「配置」页填写并保存")
        return
    if params.get("email_backend", "tempmail") == "tempmail" and not run_mod.TEMPMAIL_KEY:
        _finish_error("TEMPMAIL_API_KEY 未设置（当前邮箱后端为 tempmail）")
        return
    if params.get("email_backend") == "cloudflare":
        missing_cf = [
            k
            for k in (
                "CLOUDFLARE_API_TOKEN",
                "CLOUDFLARE_ACCOUNT_ID",
                "CLOUDFLARE_D1_DB_ID",
                "ALIAS_MAIL_DOMAINS",
            )
            if not (os.environ.get(k) or cfg.get(k) or "").strip()
        ]
        if missing_cf:
            _finish_error(
                "Cloudflare 邮箱配置不完整，缺少: "
                + ", ".join(missing_cf)
                + "。请在「环境配置」填写或检查 .env 后重试"
            )
            return

    stdout_prev, stderr_prev = sys.stdout, sys.stderr
    sys.stdout = _LogWriter("info")  # type: ignore[assignment]
    sys.stderr = _LogWriter("error")  # type: ignore[assignment]

    try:
        _reset_run_module_state()
        count = max(1, int(params.get("count", 1)))
        threads = max(1, min(int(params.get("threads", 1)), count))
        email_backend = params.get("email_backend", "tempmail")
        do_oauth = bool(params.get("do_oauth", True))
        auth_dir = params.get("cliproxyapi_auth_dir") or str(default_cliproxyapi_auth_dir())
        base_url = params.get("cliproxyapi_base_url") or CLIPROXYAPI_GROK_BASE_URL
        accounts_dir = params.get("accounts_output_dir") or str(_ROOT / "accounts_output")

        run_mod._total = count
        run_mod._t0 = time.time()

        common_kwargs = dict(
            do_oauth=do_oauth,
            oauth_headless=not bool(params.get("oauth_headed", False)),
            oauth_timeout=float(params.get("oauth_timeout", 180.0)),
            oauth_interactive_fallback=bool(params.get("oauth_interactive_fallback", False)),
            oauth_protocol=not bool(params.get("no_oauth_protocol", False)),
            oauth_debug=bool(params.get("oauth_debug", False)),
            cliproxyapi_auth_dir=auth_dir,
            cliproxyapi_base_url=base_url,
            accounts_output_dir=accounts_dir,
        )

        _append_log(
            f"grok-build-auth: {count} 账号, {threads} 线程, email={email_backend}, "
            f"oauth={'on' if do_oauth else 'off'}",
            "info",
        )
        if do_oauth:
            _append_log(f"cliproxyapi-auth-dir: {auth_dir}", "info")
            _append_log(f"build-base-url: {base_url}", "info")

        results: list[dict] = []
        if count == 1:
            if _stop_flag.is_set():
                raise RuntimeError("任务已被用户停止")
            results.append(run_mod.register_one(1, email_backend=email_backend, **common_kwargs))
        else:
            with ThreadPoolExecutor(max_workers=threads) as ex:
                futures = [
                    ex.submit(run_mod.register_one, i, email_backend, **common_kwargs)
                    for i in range(1, count + 1)
                ]
                for f in as_completed(futures):
                    if _stop_flag.is_set():
                        _append_log("收到停止信号，等待已提交任务结束…", "warn")
                    results.append(f.result())

        # 脱敏结果给前端
        safe_results = [_sanitize_result(r) for r in results]
        ok_sso = [r for r in results if r.get("sso")]
        ok_build = [r for r in results if r.get("cliproxyapi_auth")]
        fail = [r for r in results if r.get("error")]
        elapsed = time.time() - run_mod._t0
        summary = {
            "elapsed_s": round(elapsed, 1),
            "sso_ok": len(ok_sso),
            "build_ok": len(ok_build),
            "fail": len(fail),
            "total": len(results),
        }
        _append_log(
            f"完成 {elapsed:.0f}s | SSO OK: {summary['sso_ok']}  "
            f"BUILD OK: {summary['build_ok']}  FAIL: {summary['fail']}",
            "success" if summary["fail"] == 0 else "warn",
        )
        for r in results:
            email = r.get("email") or "?"
            if r.get("cliproxyapi_auth"):
                _append_log(f"  {email}  BUILD  {r['cliproxyapi_auth']}", "success")
            elif r.get("sso") and not do_oauth:
                _append_log(f"  {email}  SSO  OK", "success")
            elif r.get("error"):
                _append_log(f"  {email}  FAIL: {r.get('error')}", "error")

        with _job_lock:
            _job["status"] = "done"
            _job["finished_at"] = _now_iso()
            _job["results"] = safe_results
            _job["summary"] = summary
            _job["error"] = None

    except Exception as exc:
        _append_log(f"任务异常: {exc}", "error")
        _append_log(traceback.format_exc(), "error")
        with _job_lock:
            _job["status"] = "error"
            _job["finished_at"] = _now_iso()
            _job["error"] = str(exc)
    finally:
        sys.stdout = stdout_prev
        sys.stderr = stderr_prev


def _finish_error(msg: str) -> None:
    _append_log(msg, "error")
    with _job_lock:
        _job["status"] = "error"
        _job["finished_at"] = _now_iso()
        _job["error"] = msg


def _sanitize_result(r: dict) -> dict:
    """前端展示用：隐藏完整 token / 密码。"""
    out = {
        "email": r.get("email") or "",
        "has_password": bool(r.get("password")),
        "has_sso": bool(r.get("sso")),
        "sso_preview": (str(r.get("sso"))[:20] + "…") if r.get("sso") else None,
        "has_oauth": bool(r.get("oauth_access_token")),
        "oauth_access_preview": (
            str(r.get("oauth_access_token"))[:16] + "…"
            if r.get("oauth_access_token")
            else None
        ),
        "cliproxyapi_auth": r.get("cliproxyapi_auth"),
        "oauth_record": r.get("oauth_record"),
        "account_bundle": r.get("account_bundle"),
        "error": r.get("error"),
        "build_base_url": r.get("build_base_url"),
    }
    return out


def _list_auth_files(auth_dir: Optional[str] = None) -> list[dict[str, Any]]:
    d = Path(auth_dir) if auth_dir else Path(
        _parse_env_file(ENV_PATH).get("CLIPROXYAPI_AUTH_DIR")
        or default_cliproxyapi_auth_dir()
    )
    if not d.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        email = data.get("email") or data.get("account") or ""
        if not email and path.name.startswith("xai-"):
            email = path.stem[4:]  # xai-xxx
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "size": path.stat().st_size,
                "mtime": datetime.fromtimestamp(path.stat().st_mtime).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "type": data.get("type"),
                "auth_kind": data.get("auth_kind"),
                "email": email,
                "disabled": bool(data.get("disabled")),
                "base_url": data.get("base_url"),
                "has_access_token": bool(data.get("access_token")),
                "has_refresh_token": bool(data.get("refresh_token")),
            }
        )
    return items


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "time": _now_iso()})


@app.get("/api/config")
def get_config():
    return jsonify({"ok": True, "config": _public_config()})


@app.post("/api/config")
def save_config():
    body = request.get_json(force=True, silent=True) or {}
    updates: dict[str, str] = {}
    current = _parse_env_file(ENV_PATH)

    for key in ENV_KEYS:
        if key not in body:
            continue
        val = body[key]
        if val is None:
            continue
        val = str(val).strip()
        # 密钥字段：空字符串且已有值 → 保留原值；特殊标记 __CLEAR__ 清空
        if key in SECRET_KEYS:
            if val == "" or val.startswith("****") or val == current.get(key, "") and "****" in str(body.get(key, "")):
                # 前端可能回传 masked，忽略
                if val == "" and body.get(f"{key}__clear"):
                    updates[key] = ""
                elif val == "" or "*" in val:
                    continue
                else:
                    updates[key] = val
            else:
                updates[key] = val
        else:
            updates[key] = val

    # 显式清空密钥
    for key in SECRET_KEYS:
        if body.get(f"{key}__clear"):
            updates[key] = ""

    if not updates:
        return jsonify({"ok": True, "message": "无变更", "config": _public_config()})

    merged = {**current, **updates}
    _write_env_file(ENV_PATH, {k: merged.get(k, "") for k in ENV_KEYS if k in merged or k in updates})
    # 只写 updates 不够，确保 ENV_KEYS 都在
    final = _parse_env_file(ENV_PATH)
    for k, v in updates.items():
        final[k] = v
    _write_env_file(ENV_PATH, {k: final.get(k, "") for k in set(list(final.keys()) + list(updates.keys()))})
    _apply_env_to_process(_parse_env_file(ENV_PATH))
    _append_log(f"配置已保存: {', '.join(updates.keys())}", "success")
    return jsonify({"ok": True, "message": "配置已保存", "config": _public_config()})


@app.get("/api/job")
def get_job():
    with _job_lock:
        job = dict(_job)
    with _logs_lock:
        after = int(request.args.get("after", 0) or 0)
        logs = [x for x in _logs if x["id"] > after]
    return jsonify({"ok": True, "job": job, "logs": logs})


@app.get("/api/logs")
def get_logs():
    after = int(request.args.get("after", 0) or 0)
    with _logs_lock:
        logs = [x for x in _logs if x["id"] > after]
    return jsonify({"ok": True, "logs": logs})


@app.get("/api/logs/stream")
def stream_logs():
    """SSE 实时日志。"""

    def gen():
        last = 0
        while True:
            with _logs_lock:
                batch = [x for x in _logs if x["id"] > last]
            for item in batch:
                last = item["id"]
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
            with _job_lock:
                status = _job.get("status")
            if status in ("done", "error", "idle") and not batch:
                # 任务结束后再多推一轮空心跳后结束可由客户端重连
                yield f"data: {json.dumps({'id': last, 'ts': _now_iso(), 'level': 'sys', 'msg': f'__status__:{status}'}, ensure_ascii=False)}\n\n"
                time.sleep(1.0)
            else:
                time.sleep(0.4)

    return Response(
        gen(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.post("/api/job/start")
def start_job():
    with _job_lock:
        if _job.get("status") == "running":
            return jsonify({"ok": False, "error": "已有任务在运行中"}), 409

    body = request.get_json(force=True, silent=True) or {}
    try:
        count = int(body.get("count", 1))
        threads = int(body.get("threads", 1))
        if count < 1 or count > 50:
            return jsonify({"ok": False, "error": "count 范围 1–50"}), 400
        if threads < 1 or threads > 20:
            return jsonify({"ok": False, "error": "threads 范围 1–20"}), 400
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "count/threads 必须是整数"}), 400

    email_backend = body.get("email_backend", "tempmail")
    if email_backend not in ("tempmail", "cloudflare"):
        return jsonify({"ok": False, "error": "email_backend 无效"}), 400

    params = {
        "job_id": f"job-{int(time.time())}",
        "count": count,
        "threads": threads,
        "email_backend": email_backend,
        "do_oauth": bool(body.get("do_oauth", True)),
        "oauth_debug": bool(body.get("oauth_debug", False)),
        "oauth_headed": bool(body.get("oauth_headed", False)),
        "oauth_interactive_fallback": bool(body.get("oauth_interactive_fallback", False)),
        "no_oauth_protocol": bool(body.get("no_oauth_protocol", False)),
        "oauth_timeout": float(body.get("oauth_timeout", 180)),
        "cliproxyapi_auth_dir": (body.get("cliproxyapi_auth_dir") or "").strip() or None,
        "cliproxyapi_base_url": (body.get("cliproxyapi_base_url") or "").strip() or None,
        "accounts_output_dir": (body.get("accounts_output_dir") or "").strip() or None,
    }

    t = threading.Thread(target=_run_job, args=(params,), daemon=True)
    t.start()
    return jsonify({"ok": True, "job_id": params["job_id"], "message": "任务已启动"})


@app.post("/api/job/stop")
def stop_job():
    with _job_lock:
        if _job.get("status") != "running":
            return jsonify({"ok": False, "error": "当前没有运行中的任务"}), 400
    _stop_flag.set()
    _append_log("用户请求停止任务（正在运行的账号会跑完）", "warn")
    return jsonify({"ok": True, "message": "已发送停止信号"})


@app.get("/api/auth-files")
def auth_files():
    auth_dir = request.args.get("dir")
    files = _list_auth_files(auth_dir)
    return jsonify({"ok": True, "files": files, "count": len(files)})


@app.get("/api/auth-files/<path:name>")
def auth_file_detail(name: str):
    # 禁止路径穿越
    name = Path(name).name
    auth_dir = Path(
        request.args.get("dir")
        or _parse_env_file(ENV_PATH).get("CLIPROXYAPI_AUTH_DIR")
        or default_cliproxyapi_auth_dir()
    )
    path = auth_dir / name
    if not path.exists() or not path.is_file():
        return jsonify({"ok": False, "error": "文件不存在"}), 404
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

    # 脱敏
    safe = dict(data)
    for k in ("access_token", "refresh_token", "id_token", "sso"):
        if k in safe and safe[k]:
            v = str(safe[k])
            safe[k] = v[:12] + "…" + f"（len={len(v)}）" if len(v) > 12 else "***"
    return jsonify({"ok": True, "name": name, "path": str(path), "data": safe})


@app.post("/api/quota-probe")
def quota_probe():
    if quota_mod is None:
        return jsonify({"ok": False, "error": "quota 模块不可用"}), 500
    body = request.get_json(force=True, silent=True) or {}
    auth_dir = Path(
        body.get("auth_dir")
        or _parse_env_file(ENV_PATH).get("CLIPROXYAPI_AUTH_DIR")
        or default_cliproxyapi_auth_dir()
    )
    if not auth_dir.exists():
        return jsonify({"ok": False, "error": f"目录不存在: {auth_dir}"}), 400

    include_disabled = bool(body.get("include_disabled", False))
    files = quota_mod.load_auth_files(auth_dir, include_disabled)
    if not files:
        return jsonify({"ok": True, "results": [], "message": "未找到 auth 文件"})

    results = []
    timeout = float(body.get("timeout", 30))
    use_auth_base = bool(body.get("use_auth_base_url", False))
    for path in files:
        try:
            row = quota_mod.probe(path, timeout=timeout, use_auth_base_url=use_auth_base)
            results.append(row)
            label = row.get("email_masked") or path.name
            if row.get("error"):
                _append_log(f"额度探测 {label}: {row['error']}", "error")
            else:
                rem = row.get("remaining_tokens", "--")
                lim = row.get("limit_tokens", "--")
                _append_log(f"额度探测 {label}: status={row.get('status')} tokens={rem}/{lim}", "info")
        except Exception as exc:
            results.append({"file": path.name, "error": str(exc)})
            _append_log(f"额度探测失败 {path.name}: {exc}", "error")

    return jsonify({"ok": True, "results": results})

def _default_auth_dir() -> Path:
    return Path(
        _parse_env_file(ENV_PATH).get("CLIPROXYAPI_AUTH_DIR")
        or default_cliproxyapi_auth_dir()
    )


@app.get("/api/convert/presets")
def convert_presets():
    """常用输入/输出目录预设。"""
    auth = _default_auth_dir()
    return jsonify(
        {
            "ok": True,
            "presets": [
                {
                    "id": "cliproxyapi_auth",
                    "label": "默认 cliproxyapi_auth",
                    "path": str(auth),
                },
                {
                    "id": "oauth_output",
                    "label": "oauth_output",
                    "path": str(_ROOT / "oauth_output"),
                },
                {
                    "id": "accounts_output",
                    "label": "accounts_output",
                    "path": str(_ROOT / "accounts_output"),
                },
                {
                    "id": "project_root",
                    "label": "项目根目录",
                    "path": str(_ROOT),
                },
            ],
            "default_input": str(auth),
            "default_output": str(_ROOT / "sub2api_accounts_import.json"),
        }
    )


@app.get("/api/convert/scan")
def convert_scan():
    """扫描目录/文件，预览可转换的 CPA JSON。"""
    try:
        from convert_to_sub2api import scan_path
    except Exception as exc:
        return jsonify({"ok": False, "error": f"转换模块不可用: {exc}"}), 500

    raw = (request.args.get("path") or "").strip() or str(_default_auth_dir())
    recursive = request.args.get("recursive", "0") in ("1", "true", "yes")
    result = scan_path(Path(raw), recursive=recursive)
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@app.post("/api/convert/pick-folder")
def convert_pick_folder():
    """弹出系统文件夹选择框（仅本机桌面环境可用）。"""
    initial = (request.get_json(force=True, silent=True) or {}).get("initial") or str(
        _default_auth_dir()
    )
    chosen: dict[str, Any] = {"ok": False, "path": "", "error": ""}

    def _pick() -> None:
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            path = filedialog.askdirectory(
                title="选择 CPA / Auth JSON 目录",
                initialdir=initial if Path(initial).exists() else str(_ROOT),
            )
            root.destroy()
            if path:
                chosen["ok"] = True
                chosen["path"] = str(Path(path).resolve())
            else:
                chosen["ok"] = False
                chosen["error"] = "已取消选择"
        except Exception as exc:
            chosen["ok"] = False
            chosen["error"] = f"无法打开文件夹对话框: {exc}"

    # tkinter 需在独立线程或主线程；Flask 工作线程一般可用
    t = threading.Thread(target=_pick, daemon=True)
    t.start()
    t.join(timeout=300)
    if t.is_alive():
        return jsonify({"ok": False, "error": "选择超时"}), 408
    if not chosen.get("ok"):
        return jsonify(chosen), 400 if chosen.get("error") != "已取消选择" else 200
    return jsonify(chosen)


@app.post("/api/convert/sub2api")
def convert_sub2api():
    """将指定目录/文件转为 Sub2API 导入 JSON。"""
    try:
        from convert_to_sub2api import convert as cpa_to_sub
    except Exception as exc:
        return jsonify({"ok": False, "error": f"转换模块不可用: {exc}"}), 500

    body = request.get_json(force=True, silent=True) or {}
    raw_in = (body.get("auth_dir") or body.get("input") or "").strip()
    auth_dir = Path(raw_in) if raw_in else _default_auth_dir()
    raw_out = (body.get("output") or "").strip()
    if raw_out:
        out = Path(raw_out)
    else:
        # 输入是目录时，默认写到该目录旁；否则写到项目根
        if auth_dir.is_dir():
            out = auth_dir / "sub2api_accounts_import.json"
        else:
            out = _ROOT / "sub2api_accounts_import.json"

    if not auth_dir.exists():
        return jsonify({"ok": False, "error": f"输入路径不存在: {auth_dir}"}), 400

    try:
        result = cpa_to_sub(
            auth_dir,
            out,
            concurrency=int(body.get("concurrency", 3)),
            priority=int(body.get("priority", 50)),
            recursive=bool(body.get("recursive", False)),
        )
        _append_log(
            f"已转换 Sub2API 导入包: {result['count']} 个账号 ← {auth_dir} → {result['output']}",
            "success",
        )
        # 不把完整 credentials 回给浏览器
        public = {
            "ok": True,
            "output": result.get("output"),
            "count": result.get("count"),
            "errors": result.get("errors") or [],
            "accounts": result.get("accounts") or [],
        }
        return jsonify(public)
    except Exception as exc:
        _append_log(f"Sub2API 转换失败: {exc}", "error")
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/convert/download")
def convert_download():
    """下载已生成的 Sub2API JSON。"""
    raw = (request.args.get("path") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "缺少 path"}), 400
    path = Path(raw).resolve()
    # 仅允许下载项目目录内或明确存在的 .json
    if not path.exists() or not path.is_file():
        return jsonify({"ok": False, "error": "文件不存在"}), 404
    if path.suffix.lower() != ".json":
        return jsonify({"ok": False, "error": "仅允许下载 .json"}), 400
    return send_from_directory(
        str(path.parent),
        path.name,
        as_attachment=True,
        download_name=path.name,
    )


# ---------------------------------------------------------------------------
# Sub2API 远程导入
# ---------------------------------------------------------------------------
def _sub2api_cfg_from_request(body: Optional[dict] = None) -> dict[str, str]:
    """合并请求体与 .env 中的 Sub2API 配置。"""
    body = body or {}
    env = _parse_env_file(ENV_PATH)
    for k in ("SUB2API_BASE_URL", "SUB2API_ADMIN_API_KEY", "SUB2API_GROUP_NAME"):
        if not env.get(k) and os.environ.get(k):
            env[k] = os.environ[k]

    def pick(key: str, *aliases: str) -> str:
        for name in (key,) + aliases:
            if name in body and body[name] is not None:
                val = str(body[name]).strip()
                # 掩码回传忽略
                if key in SECRET_KEYS and val and "*" in val:
                    continue
                if val:
                    return val
        return str(env.get(key) or "").strip()

    return {
        "base_url": pick("SUB2API_BASE_URL", "base_url", "site", "url"),
        "admin_api_key": pick("SUB2API_ADMIN_API_KEY", "admin_api_key", "api_key", "key"),
        "group_name": pick("SUB2API_GROUP_NAME", "group_name", "group"),
    }


def _make_sub2api_client(cfg: dict[str, str]):
    from sub2api_client import Sub2APIClient, Sub2APIError

    if not cfg.get("base_url"):
        raise Sub2APIError("请填写 Sub2API 站点地址")
    if not cfg.get("admin_api_key"):
        raise Sub2APIError("请填写管理员 API Key")
    return Sub2APIClient(cfg["base_url"], admin_api_key=cfg["admin_api_key"])


@app.get("/api/sub2api/config")
def sub2api_get_config():
    """读取已保存的 Sub2API 连接配置（密钥掩码）。"""
    env = _parse_env_file(ENV_PATH)
    for k in ("SUB2API_BASE_URL", "SUB2API_ADMIN_API_KEY", "SUB2API_GROUP_NAME"):
        if not env.get(k) and os.environ.get(k):
            env[k] = os.environ[k]
    key = env.get("SUB2API_ADMIN_API_KEY") or ""
    return jsonify(
        {
            "ok": True,
            "config": {
                "SUB2API_BASE_URL": env.get("SUB2API_BASE_URL") or "",
                "SUB2API_ADMIN_API_KEY": {
                    "set": bool(key),
                    "masked": _mask_secret(key) if key else "",
                },
                "SUB2API_GROUP_NAME": env.get("SUB2API_GROUP_NAME") or "",
            },
        }
    )


@app.post("/api/sub2api/config")
def sub2api_save_config():
    """保存 Sub2API 站点 / 管理员 Key / 默认分组到 .env。"""
    body = request.get_json(force=True, silent=True) or {}
    current = _parse_env_file(ENV_PATH)
    updates: dict[str, str] = {}

    for key, aliases in (
        ("SUB2API_BASE_URL", ("base_url", "site", "url")),
        ("SUB2API_ADMIN_API_KEY", ("admin_api_key", "api_key", "key")),
        ("SUB2API_GROUP_NAME", ("group_name", "group")),
    ):
        val = None
        if key in body and body[key] is not None:
            val = str(body[key]).strip()
        else:
            for a in aliases:
                if a in body and body[a] is not None:
                    val = str(body[a]).strip()
                    break
        if val is None:
            continue
        if key in SECRET_KEYS:
            if body.get(f"{key}__clear"):
                updates[key] = ""
                continue
            if val == "" or "*" in val:
                continue
            updates[key] = val
        else:
            updates[key] = val

    if body.get("SUB2API_ADMIN_API_KEY__clear"):
        updates["SUB2API_ADMIN_API_KEY"] = ""

    if not updates:
        env = _parse_env_file(ENV_PATH)
        key = env.get("SUB2API_ADMIN_API_KEY") or ""
        return jsonify(
            {
                "ok": True,
                "message": "无变更",
                "config": {
                    "SUB2API_BASE_URL": env.get("SUB2API_BASE_URL") or "",
                    "SUB2API_ADMIN_API_KEY": {
                        "set": bool(key),
                        "masked": _mask_secret(key) if key else "",
                    },
                    "SUB2API_GROUP_NAME": env.get("SUB2API_GROUP_NAME") or "",
                },
            }
        )

    final = {**current, **updates}
    _write_env_file(
        ENV_PATH,
        {k: final.get(k, "") for k in set(list(final.keys()) + list(updates.keys()))},
    )
    for k, v in updates.items():
        if v:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)
    _append_log(f"Sub2API 配置已保存: {', '.join(updates.keys())}", "success")
    key = final.get("SUB2API_ADMIN_API_KEY") or ""
    return jsonify(
        {
            "ok": True,
            "message": "配置已保存",
            "config": {
                "SUB2API_BASE_URL": final.get("SUB2API_BASE_URL") or "",
                "SUB2API_ADMIN_API_KEY": {
                    "set": bool(key),
                    "masked": _mask_secret(key) if key else "",
                },
                "SUB2API_GROUP_NAME": final.get("SUB2API_GROUP_NAME") or "",
            },
        }
    )


@app.post("/api/sub2api/test")
def sub2api_test():
    """测试 Sub2API 连接并返回分组列表。"""
    try:
        from sub2api_client import Sub2APIError
    except Exception as exc:
        return jsonify({"ok": False, "error": f"客户端不可用: {exc}"}), 500

    body = request.get_json(force=True, silent=True) or {}
    cfg = _sub2api_cfg_from_request(body)
    try:
        client = _make_sub2api_client(cfg)
        result = client.test_connection()
        _append_log(
            f"Sub2API 连接成功: {result['base_url']}（{result['group_count']} 个分组）",
            "success",
        )
        return jsonify({**result, "group_name": cfg.get("group_name") or ""})
    except Sub2APIError as exc:
        _append_log(f"Sub2API 连接失败: {exc}", "error")
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        _append_log(f"Sub2API 连接异常: {exc}", "error")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.get("/api/sub2api/groups")
@app.post("/api/sub2api/groups")
def sub2api_groups():
    """列出 Sub2API 全部分组。"""
    try:
        from sub2api_client import Sub2APIError
    except Exception as exc:
        return jsonify({"ok": False, "error": f"客户端不可用: {exc}"}), 500

    body = request.get_json(force=True, silent=True) if request.method == "POST" else {}
    body = body or {}
    # GET 也可带 query
    if request.method == "GET":
        for k in ("base_url", "admin_api_key", "api_key", "SUB2API_BASE_URL", "SUB2API_ADMIN_API_KEY"):
            if request.args.get(k):
                body[k] = request.args.get(k)
    cfg = _sub2api_cfg_from_request(body)
    try:
        client = _make_sub2api_client(cfg)
        groups = client.list_groups()
        slim = [
            {
                "id": g.get("id"),
                "name": g.get("name"),
                "platform": g.get("platform"),
                "status": g.get("status"),
                "description": g.get("description") or g.get("notes") or "",
            }
            for g in groups
        ]
        return jsonify({"ok": True, "count": len(slim), "groups": slim})
    except Sub2APIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/sub2api/import")
def sub2api_import():
    """转换 CPA 账号并一键导入到 Sub2API。

    请求体:
      base_url / admin_api_key / group_name（可空则用 .env）
      input / auth_dir: CPA 目录或文件
      concurrency, priority, recursive
      save_json: 是否同时写出本地 JSON（默认 true）
      method: batch | data（默认 batch）
      save_config: 是否把站点/key/分组写回 .env（默认 true）
    """
    try:
        from convert_to_sub2api import convert as cpa_to_sub
        from sub2api_client import Sub2APIError, import_accounts
    except Exception as exc:
        return jsonify({"ok": False, "error": f"模块不可用: {exc}"}), 500

    body = request.get_json(force=True, silent=True) or {}
    cfg = _sub2api_cfg_from_request(body)

    # 可选：保存配置
    if body.get("save_config", True):
        updates: dict[str, str] = {}
        if cfg.get("base_url"):
            updates["SUB2API_BASE_URL"] = cfg["base_url"]
        if cfg.get("admin_api_key") and "*" not in cfg["admin_api_key"]:
            updates["SUB2API_ADMIN_API_KEY"] = cfg["admin_api_key"]
        if "group_name" in body or body.get("SUB2API_GROUP_NAME") is not None:
            updates["SUB2API_GROUP_NAME"] = cfg.get("group_name") or ""
        elif cfg.get("group_name"):
            updates["SUB2API_GROUP_NAME"] = cfg["group_name"]
        if updates:
            current = _parse_env_file(ENV_PATH)
            final = {**current, **updates}
            _write_env_file(
                ENV_PATH,
                {k: final.get(k, "") for k in set(list(final.keys()) + list(updates.keys()))},
            )
            for k, v in updates.items():
                if v:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)

    raw_in = (body.get("auth_dir") or body.get("input") or "").strip()
    auth_dir = Path(raw_in) if raw_in else _default_auth_dir()
    if not auth_dir.exists():
        return jsonify({"ok": False, "error": f"输入路径不存在: {auth_dir}"}), 400

    save_json = bool(body.get("save_json", True))
    raw_out = (body.get("output") or "").strip()
    if raw_out:
        out_path: Optional[Path] = Path(raw_out)
    elif auth_dir.is_dir():
        out_path = auth_dir / "sub2api_accounts_import.json"
    else:
        out_path = _ROOT / "sub2api_accounts_import.json"

    concurrency = int(body.get("concurrency", 3))
    priority = int(body.get("priority", 50))
    recursive = bool(body.get("recursive", False))
    method = str(body.get("method") or "batch").strip().lower()
    if method not in ("batch", "data"):
        method = "batch"
    group_name = cfg.get("group_name") or ""

    try:
        client = _make_sub2api_client(cfg)
    except Sub2APIError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    group_id: Optional[int] = None
    group_info: Optional[dict[str, Any]] = None
    try:
        if group_name:
            group_id = client.resolve_group_id(group_name, platform="grok")
            group_info = {"id": group_id, "name": group_name}
            _append_log(f"Sub2API 分组解析: {group_name} → id={group_id}", "info")
    except Sub2APIError as exc:
        _append_log(f"Sub2API 分组解析失败: {exc}", "error")
        return jsonify({"ok": False, "error": str(exc)}), 400

    try:
        convert_result = cpa_to_sub(
            auth_dir,
            out_path if save_json else None,
            concurrency=concurrency,
            priority=priority,
            recursive=recursive,
            group_ids=[group_id] if group_id is not None else None,
            write_file=save_json,
        )
    except Exception as exc:
        _append_log(f"Sub2API 转换失败: {exc}", "error")
        return jsonify({"ok": False, "error": f"转换失败: {exc}"}), 400

    full_accounts = convert_result.get("full_accounts") or []
    if not full_accounts:
        return jsonify({"ok": False, "error": "转换结果为空"}), 400

    try:
        import_result = import_accounts(
            client,
            full_accounts,
            group_name=group_name,
            platform="grok",
            method=method,
        )
    except Sub2APIError as exc:
        _append_log(f"Sub2API 导入失败: {exc}", "error")
        return jsonify(
            {
                "ok": False,
                "error": str(exc),
                "converted": convert_result.get("count"),
                "output": convert_result.get("output"),
                "group": group_info,
            }
        ), 400
    except Exception as exc:
        _append_log(f"Sub2API 导入异常: {exc}", "error")
        return jsonify({"ok": False, "error": str(exc)}), 500

    success = import_result.get("success")
    failed = import_result.get("failed")
    msg = (
        f"Sub2API 导入完成: 转换 {convert_result['count']} 个"
        f"，成功 {success}，失败 {failed}"
        f"（分组: {group_name or '未指定'}）→ {cfg['base_url']}"
    )
    _append_log(msg, "success" if not failed else "warn")

    return jsonify(
        {
            "ok": True,
            "message": msg,
            "base_url": cfg["base_url"],
            "group": import_result.get("group") or group_info,
            "method": method,
            "converted": convert_result["count"],
            "success": success,
            "failed": failed,
            "output": convert_result.get("output") or "",
            "accounts": convert_result.get("accounts") or [],
            "convert_errors": convert_result.get("errors") or [],
            "import_result": import_result.get("result"),
        }
    )


@app.get("/api/dirs")
def list_output_dirs():
    dirs = {
        "cliproxyapi_auth": str(
            _parse_env_file(ENV_PATH).get("CLIPROXYAPI_AUTH_DIR")
            or default_cliproxyapi_auth_dir()
        ),
        "oauth_output": str(_ROOT / "oauth_output"),
        "sso_output": str(_ROOT / "sso_output"),
        "accounts_output": str(_ROOT / "accounts_output"),
    }
    stats = {}
    for name, p in dirs.items():
        path = Path(p)
        if path.exists():
            files = list(path.glob("*.json"))
            stats[name] = {"path": p, "exists": True, "json_count": len(files)}
        else:
            stats[name] = {"path": p, "exists": False, "json_count": 0}
    return jsonify({"ok": True, "dirs": stats})


def main():
    host = os.environ.get("WEB_GUI_HOST", "127.0.0.1")
    port = int(os.environ.get("WEB_GUI_PORT", "8787"))
    # 启动时同步一次环境
    _apply_env_to_process(_parse_env_file(ENV_PATH))
    url = f"http://{host}:{port}"
    print(f"\n  grok-build-auth Web GUI")
    print(f"  Open browser: {url}\n")

    # 自动打开浏览器（比 bat 里嵌套 start 更稳妥）
    if os.environ.get("WEB_GUI_NO_BROWSER", "").strip() not in ("1", "true", "yes"):
        def _open_browser() -> None:
            time.sleep(1.2)
            try:
                import webbrowser

                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open_browser, daemon=True).start()

    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
