# -*- coding: utf-8 -*-
"""dsh-convergence-tuner 的 Python 桥。

进程模型：每次调用启动一个进程，处理一个 JSON 请求并返回一个 JSON 响应。
Node 侧（DSH 宿主进程中的插件）用 spawn 调起本脚本，把调整请求转成
project-convergence 约束层（core.constraints.ConstraintLayer / core.ports.ConstraintPort）
中的 slider 事件；读取走同一入口的 policy_snapshot()。
运行时消费侧是仓库中的 runtime/tuning.py：tiered.py 在每个入口调用
tuning.refresh(globals())，从同一份 constraints.jsonl 读回策略值。

用法：
  python bridge.py --repo <project-convergence 目录> [--data <AGENT_DATA_DIR>] version
  python bridge.py --repo <project-convergence 目录> [--data <AGENT_DATA_DIR>] state
  python bridge.py ... apply   < {"key": "...", "value": 12000, "reason": "...", "actor": "..."}
  python bridge.py ... reset   < {"key": "可选，只恢复某一个"} 
"""
from __future__ import print_function

import argparse
import json
import math
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def _fail(msg):
    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
    sys.exit(0)


# ---------- 兼容性检查（服务端写入前检查，不能只依赖 Node 侧） ----------
# 期望值的唯一来源是仓库根 compat.json：本桥、lib/index.js 与
# dsh-convergence-memory 都按精确匹配判定（字段值全等；registrySchema 缺字段
# 拒绝、显式 null 放行、有值必须等于 storeSchema）。compat.json 缺失或损坏时
# 按不兼容处理（fail closed：报错拒绝写入），不使用默认值。

COMPAT_JSON_FIELDS = ("schema", "runtimeVersion", "serviceVersion", "admissionPolicy")


def load_compat_json(repo):
    """读取并校验 <repo>/compat.json 的四个必需字段，返回解析结果。
    文件缺失、损坏或字段非法时抛 ValueError，由调用方拒绝写入。"""
    path = os.path.join(repo, "compat.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:
        raise ValueError("compat.json 读取失败（fail closed）：%s: %s" % (path, str(exc)[:160]))
    if not isinstance(raw, dict):
        raise ValueError("compat.json 顶层必须是 JSON 对象：%s" % path)
    for key in COMPAT_JSON_FIELDS:
        v = raw.get(key)
        if key == "schema":
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValueError("compat.json 缺少合法字段 schema（数字）：%s" % path)
        elif not isinstance(v, str) or not v.strip():
            raise ValueError("compat.json 缺少合法字段 %s（非空字符串）：%s" % (key, path))
    return raw


def _plugin_version():
    try:
        pj = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "package.json")
        with open(pj, "r", encoding="utf-8") as f:
            return str(json.load(f).get("version") or "")
    except Exception:
        return ""


_MEMORY_ROOT_OVERRIDE = ""


def _memory_root():
    """返回登记表所在的记忆根目录：优先 --memory-root 覆盖值，否则与
    dsh-convergence-memory 插件的缺省一致（DSH_HOME 优先，缺省 ~/.dsh）。
    version 检查、写入检查与所有读取 registry 的路径都调用本函数，不并存其它默认值。"""
    if _MEMORY_ROOT_OVERRIDE:
        return _MEMORY_ROOT_OVERRIDE
    home = os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")
    return os.path.join(home, "convergence-memory")


def _registry_schema(ms):
    """返回磁盘 registry.json 的 schema，形式为 (schema, error)。
    registry.json 不存在时返回 (None, None)，视为全新安装并放行；
    runtime 未提供 memory_stores.read_registry_schema、读取抛错或读不出 schema
    （文件损坏或缺 schema 键）时返回 (None, 原因)，调用方必须拒绝写入。
    不使用 ms.SCHEMA_VERSION 常量代替实际值。"""
    reg_path = os.path.join(_memory_root(), "registry.json")
    if not os.path.isfile(reg_path):
        return None, None
    fn = getattr(ms, "read_registry_schema", None)
    if fn is None:
        return None, ("登记表已存在，但 runtime 没有提供 memory_stores.read_registry_schema 接口，"
                      "无法核对登记表 schema，拒绝写入")
    try:
        val = fn(_memory_root())
    except Exception as exc:
        return None, "读取登记表 registry.json 失败（可能已损坏）：%s: %s" % (type(exc).__name__, exc)
    if val is None:
        return None, "登记表 registry.json 存在但读不出 schema（文件损坏或缺 schema 键），拒绝写入"
    return val, None


def _compat_info():
    """返回版本信息：runtime / service / storeSchema / registrySchema /
    admissionPolicy / portsSchema / pluginVersion。取值只用 runtime 的公开常量与公开接口，
    不调用 memory 插件的私有函数；registrySchema 从磁盘 registry.json 实际读取。"""
    out = {
        "runtimeVersion": "", "serviceVersion": "",
        "storeSchema": None, "expectedStoreSchema": None,
        "registrySchema": None, "admissionPolicy": "",
        "portsSchema": None,
        "pluginVersion": _plugin_version(),
    }
    try:
        from runtime import memory_stores as ms
        out["runtimeVersion"] = getattr(ms, "RUNTIME_VERSION", "")
        out["storeSchema"] = getattr(ms, "SCHEMA_VERSION", None)
        out["expectedStoreSchema"] = getattr(ms, "SCHEMA_VERSION", None)
        reg_val, reg_err = _registry_schema(ms)
        out["registrySchema"] = reg_val
        if reg_err:
            out["registryError"] = reg_err
    except Exception as exc:
        out["error"] = "读 runtime 存储版本失败：%s: %s" % (type(exc).__name__, exc)
    try:
        from runtime import memory_service as msvc
        out["serviceVersion"] = getattr(msvc, "SERVICE_VERSION", "")
    except Exception as exc:
        out.setdefault("error", "读 runtime 记忆服务版本失败：%s: %s" % (type(exc).__name__, exc))
    try:
        from runtime import memory_admission as ma
        out["admissionPolicy"] = getattr(ma, "POLICY_VERSION", "")
    except Exception as exc:
        out.setdefault("error", "读 runtime 准入策略版本失败：%s: %s" % (type(exc).__name__, exc))
    try:
        from core.ports import PORTS_SCHEMA_VERSION
        out["portsSchema"] = PORTS_SCHEMA_VERSION
    except Exception:
        pass
    return out


def _compat_check(errors, name, actual, expected):
    """核对单个版本字段：字段缺失或取值不等都记为错误，错误文本包含实际值与期望值，
    判定与 Node 侧 compatCheck 一致。"""
    if actual is None or actual == "":
        errors.append("runtime 缺少字段 %s（期望 %s）" % (name, json.dumps(expected, ensure_ascii=False)))
        return
    if actual != expected:
        errors.append("%s 不匹配：实际 %s，期望 %s" % (
            name,
            json.dumps(actual, ensure_ascii=False),
            json.dumps(expected, ensure_ascii=False)))


def compat_errors(info, expected=None, compat_load_error=""):
    """返回版本不兼容的原因列表，空列表表示兼容。判定与 lib/index.js 逐条对齐：
    五个版本字段精确相等；registrySchema 缺少 key 时拒绝、显式 null 时放行、
    有值时必须等于 storeSchema。expected 为 None（compat.json 缺失或损坏）时视为不兼容，
    返回明确的错误文本。"""
    errors = []
    if expected is None:
        return [compat_load_error
                or "兼容契约 compat.json 缺失或损坏（fail closed），拒绝判定为兼容；请确认仓库根存在 compat.json"]
    _compat_check(errors, "storeSchema", info.get("storeSchema"), expected["schema"])
    _compat_check(errors, "expectedStoreSchema", info.get("expectedStoreSchema"), expected["schema"])
    _compat_check(errors, "runtimeVersion", info.get("runtimeVersion"), expected["runtimeVersion"])
    _compat_check(errors, "serviceVersion", info.get("serviceVersion"), expected["serviceVersion"])
    _compat_check(errors, "admissionPolicy", info.get("admissionPolicy"), expected["admissionPolicy"])
    if "registrySchema" not in info:
        errors.append("runtime 缺少字段 registrySchema")
    elif info.get("registryError"):
        errors.append(str(info["registryError"]))
    elif info["registrySchema"] is None:
        pass  # 显式 null 且没有错误 = 登记表还不存在（全新安装），放行
    elif info["registrySchema"] != info.get("storeSchema"):
        errors.append("registry schema 与存储 schema 不一致：实际 registrySchema=%s，storeSchema=%s" % (
            json.dumps(info["registrySchema"], ensure_ascii=False),
            json.dumps(info.get("storeSchema"), ensure_ascii=False)))
    return errors


def _read_payload():
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        _fail("请求体不是合法 JSON：%s" % exc)
    if not isinstance(obj, dict):
        _fail("请求体必须是 JSON 对象")
    return obj


def _value_ok(meta, value):
    if isinstance(value, bool):
        return False, "值不能是布尔"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False, "值必须是数值"
    if not math.isfinite(num):
        return False, "值必须是有限数"
    if num < meta["min"] or num > meta["max"]:
        return False, "值超出范围 [%s, %s]" % (meta["min"], meta["max"])
    if meta["type"] == "int":
        if num != int(num):
            return False, "该滑杆只接受整数"
        return True, int(num)
    return True, num


def _log_view(rec):
    meta = rec.get("meta") or {}
    return {
        "id": rec.get("id"),
        "ts": rec.get("ts"),
        "actor": rec.get("actor"),
        "key": meta.get("key"),
        "value": meta.get("value"),
        "oldValue": meta.get("old_value"),
        "reason": meta.get("reason") or "",
        "hash": rec.get("hash"),
        "prevHash": rec.get("prev_hash"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--data", default="")
    ap.add_argument("--memory-root", dest="memory_root", default="",
                    help="可选：自定义记忆库根（覆盖缺省的 DSH_HOME/~/.dsh 下的 convergence-memory）")
    ap.add_argument("command", choices=["version", "state", "apply", "reset"])
    args = ap.parse_args()

    repo = os.path.abspath(args.repo)
    if not os.path.isfile(os.path.join(repo, "runtime", "tuning.py")):
        _fail("repo 目录里找不到 runtime/tuning.py：%s" % repo)

    if args.data:
        os.environ["AGENT_DATA_DIR"] = os.path.abspath(args.data)

    # 自定义记忆库根：在任何读 registry 的地方生效（_memory_root 统一消费）
    globals()["_MEMORY_ROOT_OVERRIDE"] = (args.memory_root or "").strip()

    if repo not in sys.path:
        sys.path.insert(0, repo)

    if args.command == "version":
        # 版本/兼容信息：Node 侧写入口先调这个做检查；只读公开常量，不建库不写文件。
        # 期望值从仓库根 compat.json 读；缺失或损坏时按不兼容处理。
        info = _compat_info()
        try:
            expected = load_compat_json(repo)
        except ValueError as exc:
            errors = compat_errors(info, None, str(exc))
        else:
            errors = compat_errors(info, expected)
        print(json.dumps({"ok": True, "plugin": "convergence-tuner", "compat": info,
                          "compatible": not errors, "compatErrors": errors},
                         ensure_ascii=False))
        return

    try:
        from runtime import tuning
        from runtime import config as rt_config
        from core.constraints import ConstraintLayer, ConstraintError
        from core.ports import Ports, PORTS_SCHEMA_VERSION
    except Exception as exc:  # 导入失败要明确报出，不静默
        _fail("导入仓库模块失败：%s: %s" % (type(exc).__name__, exc))

    try:
        data_root = rt_config.DATA_ROOT
        constraints_path = tuning.CONSTRAINTS_PATH
        layer = ConstraintLayer(constraints_path)
        ports = Ports(layer.eventlog, constraints=layer)

        def build_state():
            snap = ports.constraints.policy_snapshot()
            policies = snap.get("policies") or {}
            broken = layer.verify()
            knobs = []
            for key, meta in tuning.KNOBS.items():
                entry = policies.get(key) or {}
                knobs.append({
                    "key": key,
                    "group": meta["group"],
                    "type": meta["type"],
                    "min": meta["min"],
                    "max": meta["max"],
                    "step": meta["step"],
                    "default": meta["default"],
                    "label": meta["label"],
                    "desc": meta["desc"],
                    "value": tuning.get(key),
                    "source": tuning.source(key),
                    "ledgerValue": entry.get("value"),
                    "ts": entry.get("ts"),
                    "actor": entry.get("actor"),
                })
            events = [_log_view(r) for r in layer.entries(kind="slider")][-20:]
            events.reverse()
            return {
                "ok": True,
                "repoDir": repo,
                "dataRoot": data_root,
                "constraintsPath": constraints_path,
                "fileExists": os.path.exists(constraints_path),
                "schemaVersion": PORTS_SCHEMA_VERSION,
                "engine": {"name": "project-convergence", "constraintPort": "ConstraintPort",
                           "consumer": "runtime/tuning.py"},
                "chain": {"ok": broken is None, "brokenAt": broken},
                "groups": list(tuning.GROUPS),
                "knobs": knobs,
                "events": events,
                "now": tuning_now(),
                "versions": _compat_info(),
            }

        if args.command == "state":
            out = build_state()
            print(json.dumps(out, ensure_ascii=False))
            return

        payload = _read_payload()
        actor = str(payload.get("actor") or "dsh-settings")

        # 服务端再查一次兼容：版本不匹配则不写文件，不能只依赖 Node 侧检查
        def _ensure_write_compat():
            info = _compat_info()
            try:
                expected = load_compat_json(repo)
            except ValueError as exc:
                _fail("版本不兼容，已拒绝写入：" + str(exc)
                      + "。请升级 dsh-convergence-tuner 插件或 project-convergence runtime。")
                return None
            errors = compat_errors(info, expected)
            if errors:
                _fail("版本不兼容，已拒绝写入：" + "；".join(errors)
                      + "。请升级 dsh-convergence-tuner 插件或 project-convergence runtime。")
            return info

        if args.command == "apply":
            _ensure_write_compat()
            key = payload.get("key")
            if key not in tuning.KNOBS:
                _fail("未知滑杆 key：%r" % (key,))
            meta = tuning.KNOBS[key]
            ok, value = _value_ok(meta, payload.get("value"))
            if not ok:
                _fail(value)
            reason = str(payload.get("reason") or "设置面板调参")
            before = tuning.get(key)
            rec = ports.constraints.slider(key, value, actor=actor, reason=reason,
                                           old_value=before)
            print(json.dumps({"ok": True, "event": _log_view(rec),
                              "state": build_state()}, ensure_ascii=False))
            return

        if args.command == "reset":
            _ensure_write_compat()
            key = payload.get("key")
            if key is not None and key not in tuning.KNOBS:
                _fail("未知滑杆 key：%r" % (key,))
            keys = [key] if key else list(tuning.KNOBS.keys())
            reason = str(payload.get("reason") or "恢复默认")
            changed = []
            for k in keys:
                meta = tuning.KNOBS[k]
                before = tuning.get(k)
                if before == meta["default"]:
                    continue
                rec = ports.constraints.slider(k, meta["default"], actor=actor,
                                               reason=reason, old_value=before)
                changed.append(_log_view(rec))
            print(json.dumps({"ok": True, "reset": len(changed), "events": changed,
                              "state": build_state()}, ensure_ascii=False))
            return
    except ConstraintError as exc:
        _fail("约束层拒绝：%s" % exc)
    except Exception as exc:
        _fail("%s: %s" % (type(exc).__name__, exc))


def tuning_now():
    import datetime
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


if __name__ == "__main__":
    main()
