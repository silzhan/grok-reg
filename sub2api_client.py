#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sub2API 管理端 API 客户端（导入账号 / 分组解析）。

对接 Wei-Shaw/sub2api 管理接口：
  - 鉴权：x-api-key（管理员 API Key）或 Authorization: Bearer <jwt>
  - 基路径：{base_url}/api/v1/admin/...
  - 批量创建：POST /admin/accounts/batch
  - 数据导入：POST /admin/accounts/data
  - 分组列表：GET /admin/groups/all

用法示例:
    from sub2api_client import Sub2APIClient
    client = Sub2APIClient("https://your-host", admin_api_key="sk-xxx")
    groups = client.list_groups()
    result = client.batch_create(accounts)
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


class Sub2APIError(RuntimeError):
    """Sub2API 调用失败。"""

    def __init__(self, message: str, *, status: int = 0, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


def normalize_base_url(url: str) -> str:
    """规范化站点地址：补全 scheme、去掉尾部斜杠与多余路径。"""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        raise Sub2APIError("Sub2API 站点地址不能为空")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if not parsed.netloc:
        raise Sub2APIError(f"无效的 Sub2API 站点地址: {url}")
    # 用户可能填了 https://host/admin 或带 /api/v1，统一回到 origin
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = (parsed.path or "").rstrip("/")
    # 若明确只是 host 或 host + 自定义前缀（反向代理），保留 path（除非是前端路由）
    for drop in ("/admin", "/#", "/login", "/dashboard"):
        if path.endswith(drop):
            path = path[: -len(drop)].rstrip("/")
    if path in ("/api/v1", "/api"):
        path = ""
    return (base + path).rstrip("/")


@dataclass
class Sub2APIClient:
    """Sub2API 管理端客户端。"""

    base_url: str
    admin_api_key: str = ""
    admin_jwt: str = ""
    timeout: float = 120.0

    def __post_init__(self) -> None:
        self.base_url = normalize_base_url(self.base_url)
        self.admin_api_key = (self.admin_api_key or "").strip()
        self.admin_jwt = (self.admin_jwt or "").strip()
        if not self.admin_api_key and not self.admin_jwt:
            raise Sub2APIError("需要管理员 API Key（SUB2API_ADMIN_API_KEY）或 JWT")

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "grok-build-auth-sub2api-client/1.0",
        }
        if self.admin_api_key:
            headers["x-api-key"] = self.admin_api_key
        elif self.admin_jwt:
            headers["Authorization"] = f"Bearer {self.admin_jwt}"
        return headers

    def _admin_url(self, admin_path: str) -> str:
        path = admin_path if admin_path.startswith("/") else f"/{admin_path}"
        if path.startswith("/api/v1/admin"):
            full = path
        elif path.startswith("/admin"):
            full = f"/api/v1{path}"
        else:
            full = f"/api/v1/admin{path if path.startswith('/') else '/' + path}"
        return urljoin(self.base_url + "/", full.lstrip("/"))

    def request(
        self,
        method: str,
        admin_path: str,
        body: Any = None,
    ) -> Any:
        """发起管理端请求，成功时返回响应中的 data 字段（若存在）。"""
        url = self._admin_url(admin_path)
        data_bytes: Optional[bytes] = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        req = Request(url, data=data_bytes, headers=self._headers(), method=method.upper())
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200) or 200
        except HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            detail = err_body
            parsed: Any = None
            try:
                parsed = json.loads(err_body) if err_body else None
                if isinstance(parsed, dict):
                    detail = (
                        parsed.get("message")
                        or parsed.get("error")
                        or parsed.get("code")
                        or err_body
                    )
            except Exception:
                pass
            raise Sub2APIError(
                f"{method.upper()} {admin_path} 失败 (HTTP {exc.code}): {detail}",
                status=exc.code,
                body=parsed if parsed is not None else err_body,
            ) from exc
        except URLError as exc:
            raise Sub2APIError(f"无法连接 Sub2API ({self.base_url}): {exc.reason}") from exc

        if not raw.strip():
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": raw, "status": status}

        # 标准包装: { code: 0, data: ..., message }
        if isinstance(payload, dict) and "code" in payload:
            code = payload.get("code")
            if code not in (0, "0", None):
                raise Sub2APIError(
                    f"{method.upper()} {admin_path} 业务错误: "
                    f"{payload.get('message') or payload.get('code')}",
                    status=status,
                    body=payload,
                )
            return payload.get("data", payload)
        return payload

    def test_connection(self) -> dict[str, Any]:
        """测试连接：拉取分组列表。"""
        groups = self.list_groups()
        return {
            "ok": True,
            "base_url": self.base_url,
            "group_count": len(groups),
            "groups": [
                {
                    "id": g.get("id"),
                    "name": g.get("name"),
                    "platform": g.get("platform"),
                    "status": g.get("status"),
                }
                for g in groups[:50]
            ],
        }

    def list_groups(self) -> list[dict[str, Any]]:
        """GET /admin/groups/all"""
        data = self.request("GET", "/admin/groups/all")
        if data is None:
            return []
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("items", "groups", "list", "data"):
                items = data.get(key)
                if isinstance(items, list):
                    return [x for x in items if isinstance(x, dict)]
        return []

    def find_group(
        self,
        name: str,
        *,
        platform: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """按名称查找分组（精确匹配优先，忽略大小写；可选平台过滤）。"""
        target = (name or "").strip()
        if not target:
            return None
        groups = self.list_groups()
        exact: list[dict[str, Any]] = []
        fuzzy: list[dict[str, Any]] = []
        plat = (platform or "").strip().lower()

        for g in groups:
            gname = str(g.get("name") or "").strip()
            gplat = str(g.get("platform") or "").strip().lower()
            if plat and gplat and gplat != plat:
                continue
            if gname == target:
                exact.append(g)
            elif gname.lower() == target.lower():
                fuzzy.append(g)

        if exact:
            return exact[0]
        if fuzzy:
            return fuzzy[0]
        return None

    def resolve_group_id(
        self,
        group_name: str,
        *,
        platform: Optional[str] = "grok",
    ) -> int:
        """解析分组名称 → group_id，找不到则抛错。"""
        name = (group_name or "").strip()
        if not name:
            raise Sub2APIError("分组名称不能为空")
        # 允许直接填数字 ID
        if name.isdigit():
            return int(name)

        group = self.find_group(name, platform=platform)
        if not group and platform:
            # 放宽：不限平台再试一次
            group = self.find_group(name, platform=None)
        if not group:
            available = [
                f"{g.get('name')}(id={g.get('id')}, platform={g.get('platform')})"
                for g in self.list_groups()[:30]
            ]
            hint = "、".join(available) if available else "(无分组)"
            raise Sub2APIError(
                f"未找到分组「{name}」。当前站点分组示例: {hint}"
            )
        gid = group.get("id")
        if gid is None:
            raise Sub2APIError(f"分组「{name}」缺少 id 字段: {group}")
        return int(gid)

    def batch_create(self, accounts: list[dict[str, Any]]) -> dict[str, Any]:
        """POST /admin/accounts/batch  批量创建账号。"""
        if not accounts:
            raise Sub2APIError("accounts 不能为空")
        data = self.request("POST", "/admin/accounts/batch", {"accounts": accounts})
        if not isinstance(data, dict):
            return {"raw": data, "success": len(accounts), "failed": 0}
        return data

    def import_data(
        self,
        payload: dict[str, Any],
        *,
        skip_default_group_bind: bool = False,
    ) -> dict[str, Any]:
        """POST /admin/accounts/data  通用数据导入（导出包格式）。"""
        body = {
            "data": payload,
            "skip_default_group_bind": bool(skip_default_group_bind),
        }
        data = self.request("POST", "/admin/accounts/data", body)
        if not isinstance(data, dict):
            return {"raw": data}
        return data

    def bulk_update_group(
        self,
        account_ids: list[int],
        group_ids: list[int],
    ) -> dict[str, Any]:
        """POST /admin/accounts/bulk-update  绑定分组。"""
        if not account_ids:
            return {"success": 0, "failed": 0, "results": []}
        data = self.request(
            "POST",
            "/admin/accounts/bulk-update",
            {"account_ids": account_ids, "group_ids": group_ids},
        )
        if not isinstance(data, dict):
            return {"raw": data}
        return data


def inject_group_ids(
    accounts: list[dict[str, Any]],
    group_id: int,
) -> list[dict[str, Any]]:
    """为账号列表注入 group_ids。"""
    out: list[dict[str, Any]] = []
    for acc in accounts:
        item = dict(acc)
        item["group_ids"] = [int(group_id)]
        out.append(item)
    return out


def build_accounts_from_convert(
    convert_result: dict[str, Any],
    *,
    full_accounts: list[dict[str, Any]],
    group_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """从转换结果组装可提交的账号列表。"""
    accounts = [dict(a) for a in full_accounts]
    if group_id is not None:
        accounts = inject_group_ids(accounts, group_id)
    return accounts


def import_accounts(
    client: Sub2APIClient,
    accounts: list[dict[str, Any]],
    *,
    group_name: str = "",
    platform: str = "grok",
    method: str = "batch",
) -> dict[str, Any]:
    """解析分组并导入账号。

    method:
      - batch: POST /admin/accounts/batch（推荐，支持 group_ids）
      - data:  POST /admin/accounts/data（导入包格式）
    """
    group_id: Optional[int] = None
    group_info: Optional[dict[str, Any]] = None
    if (group_name or "").strip():
        group_id = client.resolve_group_id(group_name, platform=platform)
        group_info = {"id": group_id, "name": group_name.strip()}

    prepared = list(accounts)
    if group_id is not None:
        prepared = inject_group_ids(prepared, group_id)

    if method == "data":
        payload = {
            "exported_at": None,
            "source": "grok-build-auth",
            "proxies": [],
            "accounts": prepared,
        }
        result = client.import_data(payload, skip_default_group_bind=bool(group_id))
        # 若 import-data 未绑定分组，尝试从结果提取 id 再 bulk-update
        if group_id is not None:
            ids = _extract_account_ids(result)
            if ids:
                bind = client.bulk_update_group(ids, [group_id])
                result = {"import": result, "group_bind": bind}
        return {
            "ok": True,
            "method": "data",
            "count": len(prepared),
            "group": group_info,
            "result": result,
        }

    result = client.batch_create(prepared)
    # 若 batch 未应用 group_ids，补绑
    if group_id is not None:
        ids = _extract_account_ids(result)
        if ids:
            # 检查是否已有分组；统一再绑一次更稳妥
            try:
                bind = client.bulk_update_group(ids, [group_id])
                result = {"batch": result, "group_bind": bind}
            except Sub2APIError:
                # 批量创建可能已绑定成功，忽略补绑失败
                result = {"batch": result, "group_bind": None}

    success = 0
    failed = 0
    if isinstance(result, dict):
        batch = result.get("batch") if "batch" in result else result
        if isinstance(batch, dict):
            success = int(batch.get("success") or 0)
            failed = int(batch.get("failed") or 0)
            if not success and not failed and isinstance(batch.get("results"), list):
                for r in batch["results"]:
                    if isinstance(r, dict) and r.get("success"):
                        success += 1
                    else:
                        failed += 1
        if not success and not failed:
            success = len(prepared)

    return {
        "ok": True,
        "method": "batch",
        "count": len(prepared),
        "success": success,
        "failed": failed,
        "group": group_info,
        "result": result,
    }


def _extract_account_ids(result: Any) -> list[int]:
    """从 batch/import 响应中提取新建账号 ID。"""
    ids: list[int] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "account" in obj and isinstance(obj["account"], dict):
                aid = obj["account"].get("id")
                if aid is not None:
                    try:
                        ids.append(int(aid))
                    except (TypeError, ValueError):
                        pass
            if "id" in obj and "platform" in obj:
                try:
                    ids.append(int(obj["id"]))
                except (TypeError, ValueError):
                    pass
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(result)
    # 去重保序
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out
