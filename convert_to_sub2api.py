#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""将 cliproxyapi_auth（CPA/xAI）JSON 转为 Sub2API 可导入格式。

Sub2API 项目: https://github.com/Wei-Shaw/sub2api
本项目导出的是 CLIProxyAPI 扁平单文件；Sub2API 需要带 accounts[] 的导入包，
且 Grok 平台标识必须是 platform=grok（不是 openai）。

用法:
    python convert_to_sub2api.py
    python convert_to_sub2api.py --input ./cliproxyapi_auth -o ./sub2api_accounts_import.json
    python convert_to_sub2api.py --input one.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parent

# Sub2API Grok OAuth 默认 client / Build 上游
DEFAULT_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
DEFAULT_BASE_URL = "https://cli-chat-proxy.grok.com/v1"
DEFAULT_HEADERS = {
    "X-XAI-Token-Auth": "xai-grok-cli",
    "x-grok-client-version": "0.2.93",
    "x-grok-client-identifier": "grok-shell",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_expired(value: Any) -> Optional[str]:
    """统一为 RFC3339 字符串（Sub2API Grok credentials.expires_at 常用此格式）。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except Exception:
            return None
    s = str(value).strip()
    if not s:
        return None
    # 已经是 ISO
    if "T" in s:
        return s.replace("+00:00", "Z")
    # 纯数字时间戳
    if re.fullmatch(r"\d{10,13}", s):
        ts = int(s)
        if ts > 10_000_000_000:  # ms
            ts //= 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return s


def _team_id_from_jwt(access_token: str) -> str:
    try:
        import base64

        parts = access_token.split(".")
        if len(parts) < 2:
            return ""
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad))
        return str(payload.get("team_id") or "")
    except Exception:
        return ""


def cpa_xai_to_sub2api_account(
    cpa: dict[str, Any],
    *,
    name: Optional[str] = None,
    concurrency: int = 3,
    priority: int = 50,
    group_ids: Optional[list[int]] = None,
) -> dict[str, Any]:
    """单个 CPA type=xai 文件 → Sub2API account 对象。"""
    email = str(cpa.get("email") or "").strip()
    access = str(cpa.get("access_token") or "").strip()
    refresh = str(cpa.get("refresh_token") or "").strip()
    if not access and not refresh:
        raise ValueError("缺少 access_token / refresh_token")

    expires_at = _parse_expired(cpa.get("expired") or cpa.get("expires_at"))
    sub = str(cpa.get("sub") or "").strip()
    team_id = str(cpa.get("team_id") or "").strip() or _team_id_from_jwt(access)
    base_url = str(cpa.get("base_url") or DEFAULT_BASE_URL).strip()
    # 强制 Build 通道，避免误用 api.x.ai
    if "api.x.ai" in base_url:
        base_url = DEFAULT_BASE_URL

    headers = cpa.get("headers")
    if not isinstance(headers, dict) or not headers:
        headers = dict(DEFAULT_HEADERS)

    credentials: dict[str, Any] = {
        "access_token": access,
        "base_url": base_url,
    }
    if refresh:
        credentials["refresh_token"] = refresh
    if cpa.get("id_token"):
        credentials["id_token"] = cpa["id_token"]
    if cpa.get("token_type"):
        credentials["token_type"] = cpa["token_type"]
    else:
        credentials["token_type"] = "Bearer"
    if expires_at:
        credentials["expires_at"] = expires_at
    if email:
        credentials["email"] = email
    if sub:
        credentials["sub"] = sub
    if team_id:
        credentials["team_id"] = team_id
    credentials["client_id"] = str(
        cpa.get("client_id") or DEFAULT_CLIENT_ID
    ).strip() or DEFAULT_CLIENT_ID

    extra: dict[str, Any] = {
        "source": "grok-build-auth",
        "auth_kind": cpa.get("auth_kind") or "oauth",
        "cpa_type": cpa.get("type") or "xai",
        "headers": headers,
    }
    if cpa.get("disabled") is not None:
        extra["disabled"] = bool(cpa.get("disabled"))
    if cpa.get("last_refresh"):
        extra["last_refresh"] = cpa["last_refresh"]
    if cpa.get("redirect_uri"):
        extra["redirect_uri"] = cpa["redirect_uri"]
    if cpa.get("token_endpoint"):
        extra["token_endpoint"] = cpa["token_endpoint"]
    if cpa.get("expires_in") is not None:
        extra["expires_in"] = cpa["expires_in"]

    account_name = name or email or sub or "grok-account"
    account: dict[str, Any] = {
        "name": account_name,
        "platform": "grok",
        "type": "oauth",
        "credentials": credentials,
        "extra": extra,
        "concurrency": concurrency,
        "priority": priority,
        "rate_multiplier": 1,
        "auto_pause_on_expired": True,
    }
    if group_ids:
        account["group_ids"] = [int(x) for x in group_ids]
    return account


def load_cpa_files(
    path: Path,
    *,
    recursive: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    items: list[tuple[Path, dict[str, Any]]] = []
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"不是 JSON 对象: {path}")
        items.append((path, data))
        return items

    if not path.is_dir():
        raise FileNotFoundError(str(path))

    iterator = path.rglob("*.json") if recursive else path.glob("*.json")
    for f in sorted(iterator):
        # 跳过已是 sub2api 导入包的文件
        if f.name.startswith("sub2api_"):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        # 已是 sub2api 包
        if isinstance(data.get("accounts"), list):
            continue
        if not (data.get("access_token") or data.get("refresh_token")):
            continue
        items.append((f, data))
    return items


def scan_path(path: Path, *, recursive: bool = False) -> dict[str, Any]:
    """扫描目录/文件，返回可转换文件预览（不含 token）。"""
    path = Path(path)
    if not path.exists():
        return {
            "ok": False,
            "error": f"路径不存在: {path}",
            "path": str(path),
            "files": [],
            "count": 0,
        }
    try:
        pairs = load_cpa_files(path, recursive=recursive)
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "path": str(path),
            "files": [],
            "count": 0,
        }

    files = []
    for p, data in pairs:
        email = str(data.get("email") or "")
        files.append(
            {
                "name": p.name,
                "path": str(p),
                "email": email,
                "type": data.get("type"),
                "has_access_token": bool(data.get("access_token")),
                "has_refresh_token": bool(data.get("refresh_token")),
                "disabled": bool(data.get("disabled")),
                "base_url": data.get("base_url"),
            }
        )
    return {
        "ok": True,
        "path": str(path.resolve()),
        "is_dir": path.is_dir(),
        "is_file": path.is_file(),
        "recursive": recursive,
        "files": files,
        "count": len(files),
    }


def convert(
    input_path: Path,
    output_path: Optional[Path] = None,
    *,
    concurrency: int = 3,
    priority: int = 50,
    recursive: bool = False,
    group_ids: Optional[list[int]] = None,
    write_file: bool = True,
) -> dict[str, Any]:
    """转换 CPA → Sub2API accounts。

    write_file=False 时仅返回内存结果（供远程导入使用）。
    """
    files = load_cpa_files(input_path, recursive=recursive)
    if not files:
        raise RuntimeError(f"未找到可转换的 CPA/xAI JSON: {input_path}")

    accounts: list[dict[str, Any]] = []
    errors: list[str] = []
    for path, data in files:
        try:
            # 非 xai 也尝试转（字段够就能用）
            acc = cpa_xai_to_sub2api_account(
                data,
                name=str(data.get("email") or path.stem),
                concurrency=concurrency,
                priority=priority,
                group_ids=group_ids,
            )
            accounts.append(acc)
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")

    if not accounts:
        raise RuntimeError("全部转换失败: " + "; ".join(errors))

    payload = {
        "exported_at": _now_iso(),
        "source": "grok-build-auth",
        "note": "Import into Sub2API (platform=grok). Wei-Shaw/sub2api",
        "proxies": [],
        "accounts": accounts,
    }
    out_str = ""
    if write_file:
        if output_path is None:
            raise ValueError("write_file=True 时需要 output_path")
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        out_str = str(output_path)
    return {
        "ok": True,
        "output": out_str,
        "count": len(accounts),
        "errors": errors,
        "payload": payload,
        "full_accounts": accounts,
        "accounts": [
            {
                "name": a["name"],
                "platform": a["platform"],
                "email": a["credentials"].get("email"),
                "has_refresh": bool(a["credentials"].get("refresh_token")),
                "group_ids": a.get("group_ids"),
            }
            for a in accounts
        ],
    }


def main() -> int:
    p = argparse.ArgumentParser(description="CPA/xAI JSON → Sub2API 导入包")
    p.add_argument(
        "--input",
        "-i",
        default=str(_ROOT / "cliproxyapi_auth"),
        help="输入文件或目录（默认 cliproxyapi_auth）",
    )
    p.add_argument(
        "--output",
        "-o",
        default=str(_ROOT / "sub2api_accounts_import.json"),
        help="输出 Sub2API 导入 JSON",
    )
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--priority", type=int, default=50)
    args = p.parse_args()

    try:
        result = convert(
            Path(args.input),
            Path(args.output),
            concurrency=args.concurrency,
            priority=args.priority,
        )
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    print(f"已转换 {result['count']} 个账号 → {result['output']}")
    for a in result["accounts"]:
        print(f"  - [{a['platform']}] {a['name']}  refresh={'yes' if a['has_refresh'] else 'no'}")
    if result["errors"]:
        print("部分失败:")
        for e in result["errors"]:
            print(f"  ! {e}")
    print("\n下一步: 在 Sub2API 管理后台「账号导入」选择该 JSON（platform=grok）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
