"""配置覆盖值的读写与"三态值"解析。

## 三态模型

前端要能看出"这个开关是**代码默认**、还是**有人在控制台改过**"：

* ``default``   —— 源码里的默认值（由 :mod:`app.config_catalog` 抽取）
* ``override``  —— 控制台写进 ``.console/overrides.env`` 的值（``None`` = 没有覆盖）
* ``effective`` —— 实际生效值：override > 进程环境变量 > default

## 为什么用文件而不是改各服务的 ``.env``

各服务的环境变量是**进程启动时**读的，控制台不重启就改不了它们。
把覆盖值单独存在 ``.console/overrides.env`` 里有两个好处：

1. **可审计**：一眼看出"哪些是控制台改的"，不污染部署时的 ``.env``；
2. **可回滚**：删掉一个键就等于回到默认，不用记得原值。

受管服务由 :mod:`app.services` 启动时会**先读这个文件再读环境**，从而让覆盖生效。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config_catalog import build_catalog
from .settings import OVERRIDES_FILE

_HEADER = (
    "# 由 console-service 生成 —— **不要手工维护**。\n"
    "# 控制台写在这里的键会覆盖进程环境变量（重启受管服务后生效）。\n"
    "# 删除某个键（或在前端点「重置」）= 回到源码默认值。\n"
)


# --------------------------------------------------------------------------- #
# 文件读写
# --------------------------------------------------------------------------- #
def read_overrides_raw() -> dict[str, str]:
    """读原始覆盖（字符串值）。文件不存在返回空 dict。"""
    path = Path(OVERRIDES_FILE)
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        result[key.strip()] = value.strip()
    return result


def write_overrides_raw(values: dict[str, str]) -> None:
    """整体重写覆盖文件（按 key 排序，稳定可 diff）。"""
    path = Path(OVERRIDES_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{key}={values[key]}\n" for key in sorted(values))
    path.write_text(_HEADER + body, encoding="utf-8")


# --------------------------------------------------------------------------- #
# 类型转换
# --------------------------------------------------------------------------- #
_TRUTHY = {"1", "true", "yes", "y", "t", "on"}


def to_text(value: Any) -> str:
    """Python 值 → 环境变量文本。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return str(value)


def from_text(kind: str, raw: str) -> Any:
    """环境变量文本 → Python 值（按声明的类型）。解析失败时返回原文。"""
    text = (raw or "").strip()
    if kind == "bool":
        return text.lower() in _TRUTHY
    if kind == "int":
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return text
    if kind == "float":
        try:
            return float(text)
        except (TypeError, ValueError):
            return text
    if kind == "list":
        if text in {"", "-"}:
            return []
        return [item.strip() for item in text.split(",") if item.strip()]
    return text


# --------------------------------------------------------------------------- #
# 三态解析
# --------------------------------------------------------------------------- #
def build_values_view() -> dict[str, Any]:
    """返回 ``GET /config/values`` 的 ``values`` 部分。"""
    catalog = build_catalog()
    overrides = read_overrides_raw()
    result: dict[str, Any] = {}

    for group in catalog["groups"]:
        for item in group["items"]:
            name = item["name"]
            kind = item["kind"]
            default = item["default"]
            if name in overrides:
                override: Any = from_text(kind, overrides[name])
                effective, source = override, "override"
            else:
                env_raw = os.environ.get(name)
                if env_raw is not None:
                    override = None
                    effective, source = from_text(kind, env_raw), "env"
                else:
                    override = None
                    effective, source = default, "default"
            result[name] = {
                "default": default,
                "override": override,
                "override_raw": overrides.get(name),
                "effective": effective,
                "source": source,
                "kind": kind,
                "service": group["service"],
                "restart_required": group.get("restart_required"),
            }
    # 覆盖文件里有、但配置目录里没有的项（用户自己加的自定义配置）。
    # Setting 页要把它们列出来并可删除 —— 否则用户加了以后在界面上就"看不见"了。
    external = [
        {"name": name, "raw": '********' if name.endswith('_API_KEY') else value,
         "value": '********' if name.endswith('_API_KEY') else value}
        for name, value in sorted(overrides.items())
        if name not in result
    ]
    for name, item in result.items():
        if name.endswith('_API_KEY'):
            for field in ('default', 'override', 'override_raw', 'effective'):
                if item.get(field):
                    item[field] = '********'
    return {
        "overrides_file": str(OVERRIDES_FILE),
        "overrides_count": len(overrides),
        "values": result,
        "external": external,
    }


def apply_changes(changes: dict[str, Any], *, allow_unknown: bool = False) -> dict[str, Any]:
    """写入/删除覆盖值。

    Args:
        changes: ``{变量名: 新值}``；值为 ``None`` 表示**删除覆盖**（回到默认）。
        allow_unknown: 目录里**没有**的变量名是否也照写。
            默认 ``False``（旧行为：只收进 ``unknown`` 不写）；
            置 ``True`` 供 Setting 页新增"自定义配置项"用。

    Returns:
        ``{changed, unchanged, unknown, added, unknown_changed, restart_required, ...}``
    """
    catalog = build_catalog()
    kinds = {
        item["name"]: item["kind"]
        for group in catalog["groups"]
        for item in group["items"]
    }
    restart = {
        item["name"]: group.get("restart_required")
        for group in catalog["groups"]
        for item in group["items"]
    }

    current = read_overrides_raw()
    before = dict(current)
    changed: list[dict[str, Any]] = []
    unknown: list[str] = []
    # 本次动过的"目录之外的变量"：用来提示"不确定哪个服务会读它"
    external_touched: set[str] = set()

    for name, value in changes.items():
        known = name in kinds
        if not known and not allow_unknown:
            unknown.append(name)
            continue
        if not known:
            external_touched.add(name)
        if value is None:
            if name in current:
                changed.append({"name": name, "from": current[name], "to": None})
                current.pop(name, None)
            continue
        text = to_text(value)
        if current.get(name) != text:
            changed.append({"name": name, "from": current.get(name), "to": text})
        current[name] = text

    write_overrides_raw(current)

    # 只在"值真的变了"时才要求重启（from 与 to 相同的不算）
    really_changed = [c for c in changed if c.get("from") != c.get("to")]
    services: list[str] = []
    for entry in really_changed:
        target = restart.get(entry["name"])
        if target and target not in services:
            services.append(target)

    # `added` = 本次**新写入**的自定义项（之前不存在）；`unknown_changed` = 本次动过的全部自定义项
    added = [
        c["name"]
        for c in really_changed
        if c["name"] in external_touched and c.get("from") is None
    ]
    unknown_changed = [c["name"] for c in really_changed if c["name"] in external_touched]

    return {
        "changed": really_changed,
        "unchanged": [c["name"] for c in changed if c not in really_changed],
        "unknown": unknown,
        "added": added,
        "unknown_changed": unknown_changed,
        "restart_required": services,
        "overrides_file": str(OVERRIDES_FILE),
        "overrides_count": len(current),
        "previous_count": len(before),
    }


def reset_overrides() -> dict[str, Any]:
    """清空全部覆盖。"""
    before = read_overrides_raw()
    write_overrides_raw({})
    return {
        "changed": [{"name": k, "from": v, "to": None} for k, v in sorted(before.items())],
        "restart_required": _services_of(before.keys()),
        "overrides_file": str(OVERRIDES_FILE),
        "overrides_count": 0,
    }


def _services_of(names: Any) -> list[str]:
    catalog = build_catalog()
    restart = {
        item["name"]: group.get("restart_required")
        for group in catalog["groups"]
        for item in group["items"]
    }
    result: list[str] = []
    for name in names:
        target = restart.get(name)
        if target and target not in result:
            result.append(target)
    return result


def preview_text() -> str:
    """将要写入的 .env 文本（含注释头）。"""
    overrides = read_overrides_raw()
    if not overrides:
        return _HEADER + "# （当前没有任何覆盖）\n"
    return _HEADER + "".join(f"{k}={overrides[k]}\n" for k in sorted(overrides))


def env_for_managed_service(base_env: dict[str, str]) -> dict[str, str]:
    """给受管服务的子进程构造环境：**先给 base，再让覆盖值盖上去**。"""
    merged = dict(base_env)
    merged.update(read_overrides_raw())
    from ingest_contracts.model_config import runtime_env
    merged.update(runtime_env())
    return merged


__all__ = [
    "apply_changes",
    "build_values_view",
    "env_for_managed_service",
    "from_text",
    "preview_text",
    "read_overrides_raw",
    "reset_overrides",
    "to_text",
    "write_overrides_raw",
]
