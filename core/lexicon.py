# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""词块自治：LLM 提案 → 机械校验 → 约束批准 → 执行 → 记账。见 spec/06-lexicon-autonomy.md

定位：宿主侧替代「分类名映射表」——LLM 按实际内容分布自主
创建/改名/合并词块，硬约束 ≤8，目标是不论用户怎么用都自组织自维持。

铁律：
1. 内核不调 LLM——本模块是骨架的机械半边，提案由宿主的 LLM 调用产出；
   校验/执行/记账全在这里，机械可判、不靠模型自觉。
2. 词块引用走注册表闭世界——提案里出现的每个名字必须能 resolve 到
   注册表，编造的名字一律拒绝并计数（防幻觉编名）。
3. 旧条目零改写——条目身上的旧标签一个字不动，改名/合并全部落在
   别名/合并映射上，按名字解析时才折到现名。
4. 冷却期保缓存——只在宿主 tidy 路径调用提案（调用方纪律）+ 最小间隔
   + 分布漂移阈值，三道闸都不开就不提案，宿主注入前缀的缓存不吃抖动。
5. 第 9 块必须附合并目标——≥8 时 CREATE 不带 merge_target 一律拒绝。
"""
import datetime
import json
import math
import os
import threading

from .ids import now_iso, parse_ts
from .proposals import STATUS_APPROVED, ProposalError

LEXICON_SCHEMA_VERSION = 1

MAX_BLOCKS = 8            # 硬约束：词块上限（缺省 8 类是种子，也同时是上限形状）
MAX_NAME_CHARS = 16       # 词块名单名长度上限（防长句当名字）
SEED_BLOCKS = [           # 冷启动种子=缺省的 8 类（名字, 短码）
    ("认识的人与称呼", "人际"), ("约定与边界", "规矩"), ("身体与作息", "作息"),
    ("项目与代码", "项目"), ("分歧与和解", "分歧"), ("玩笑与逗趣", "玩笑"),
    ("暖心的话", "暖心"), ("自己的判断", "判断"),
]

OPERATOR_CREATE = "block_create"
OPERATOR_RENAME = "block_rename"
OPERATOR_MERGE = "block_merge"
OPERATORS = (OPERATOR_CREATE, OPERATOR_RENAME, OPERATOR_MERGE)

# 冷却期三闸之二：最小间隔（秒）与分布漂移阈值（全变差距离 TV，0~1）
COOLDOWN_MIN_INTERVAL_S = 6 * 3600
DRIFT_THRESHOLD = 0.15

# 退化守卫阈值（P24 式告警的机械判据）
GUARD_STARVED_GRACE_DAYS = 7    # 新建词块 7 天内不算空转
GUARD_MONOPOLY_SHARE = 0.6      # 单块占比超 60% 且总量够 → 一块独大
GUARD_MONOPOLY_MIN_TOTAL = 10
GUARD_ENTROPY_FLOOR = 0.35      # 归一化熵下限（≥3 个非零块才有意义）
GUARD_ENTROPY_MIN_BLOCKS = 3
GUARD_RECALL_MIN_SAMPLES = 5    # 条目数达到它才考召回命中率

_UNRESOLVED = "_未归档"


class LexiconError(ValueError):
    """词块操作被拒绝（闭世界外、超上限、重名、非法迁移）"""


class LexiconTable:
    """词块注册表：带版本的分类表 + 别名/合并映射，变更落账。

    存储是工作态（JSON 原子写）；每一笔变更同时追加一条事件进
    eventlog（instance=lexicon 的哈希链账本），账是另一重真相。
    """

    def __init__(self, path: str, eventlog, *, seed: bool = True):
        self.path = path
        self.eventlog = eventlog
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        data = self._load()
        if data is None and seed:
            data = self._seed_data()
            self._save(data)
        self._data = data or self._seed_data()

    # ---------- 数据形态 ----------

    @staticmethod
    def _seed_data() -> dict:
        return {
            "schema_version": LEXICON_SCHEMA_VERSION,
            "version": 1,
            "updated_at": now_iso(),
            "blocks": [{"name": n, "code": c, "seed": True, "created_at": now_iso()}
                       for n, c in SEED_BLOCKS],
            "alias": {},
            "merged": {},
        }

    def _load(self):
        if not os.path.exists(self.path):
            return None
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else None
        except (json.JSONDecodeError, OSError):
            return None

    def _save(self, data: dict) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---------- 读 ----------

    @property
    def version(self) -> int:
        return self._data.get("version", 0)

    @property
    def updated_at(self):
        return self._data.get("updated_at")

    def blocks(self) -> list:
        return [dict(b) for b in self._data.get("blocks", [])]

    def names(self) -> list:
        return [b["name"] for b in self._data.get("blocks", [])]

    def alias_map(self) -> dict:
        return dict(self._data.get("alias", {}))

    def merged_map(self) -> dict:
        return dict(self._data.get("merged", {}))

    def resolve(self, name: str):
        """闭世界解析：现名直接命中；旧名经别名/合并链折到现名。
        解析不到返回 None——调用方不得自行猜名。"""
        seen = set()
        cur = name
        for _ in range(8):  # 链深护栏：别名环不吊死
            if cur in seen:
                return None
            seen.add(cur)
            blocks = self._data.get("blocks", [])
            if any(b["name"] == cur for b in blocks):
                return cur
            nxt = self._data.get("alias", {}).get(cur) \
                or self._data.get("merged", {}).get(cur)
            if not nxt:
                return None
            cur = nxt
        return None

    # ---------- 变更（机械核心，全部落账） ----------

    def create(self, name: str, *, code: str = None, merge_target: str = None,
               proposal_id: str = None, actor: str = "llm") -> dict:
        name = self._check_new_name(name)
        blocks = self._data.get("blocks", [])
        if merge_target is not None and len(blocks) < MAX_BLOCKS:
            raise LexiconError(
                "未满员（%d/%d）时 merge_target 必须留空（语义唯一，好审计）"
                % (len(blocks), MAX_BLOCKS))
        target = None
        if merge_target is not None:
            target = self.resolve(merge_target)
            if target is None:
                raise LexiconError("merge_target 解析不到现役词块（闭世界）：%r" % (merge_target,))
        elif len(blocks) >= MAX_BLOCKS:
            raise LexiconError(
                "词块已满（%d）：第 %d 块必须附 merge_target" % (MAX_BLOCKS, len(blocks) + 1))
        if target is not None and target == name:
            raise LexiconError("merge_target 不能是新词块自己")

        block = {"name": name, "code": code or name, "seed": False,
                 "created_at": now_iso()}
        merged_note = None
        if target is not None:
            # 满员创建：新块进位，受害者并入新块（映射指过来，条目零改写）
            self._data["blocks"] = [b for b in blocks if b["name"] != target]
            self._data.setdefault("alias", {})[target] = name
            self._data.setdefault("merged", {})[target] = name
            merged_note = target
        self._data["blocks"].append(block)
        self._bump("block_create", "创建词块「%s」%s" % (
            name, "（%s 并入）" % merged_note if merged_note else ""),
            {"name": name, "merged_into_new": merged_note},
            proposal_id=proposal_id, actor=actor)
        return dict(block)

    def rename(self, old: str, new: str, *, proposal_id: str = None,
               actor: str = "llm") -> dict:
        canonical = self.resolve(old)
        if canonical is None or canonical != old:
            raise LexiconError("rename 只接受现役词块现名：%r 解析为 %r" % (old, canonical))
        new = self._check_new_name(new)
        for b in self._data["blocks"]:
            if b["name"] == old:
                b["name"] = new
                break
        self._data.setdefault("alias", {})[old] = new
        self._bump("block_rename", "词块「%s」改名「%s」" % (old, new),
                   {"from": old, "to": new}, proposal_id=proposal_id, actor=actor)
        return {"from": old, "to": new}

    def merge(self, src: str, dst: str, *, proposal_id: str = None,
              actor: str = "llm") -> dict:
        s, d = self.resolve(src), self.resolve(dst)
        if s is None or s != src:
            raise LexiconError("merge 源必须是现役现名：%r" % (src,))
        if d is None or d != dst:
            raise LexiconError("merge 目标必须是现役现名：%r" % (dst,))
        if s == d:
            raise LexiconError("merge 源目标相同")
        self._data["blocks"] = [b for b in self._data["blocks"] if b["name"] != s]
        self._data.setdefault("alias", {})[s] = d
        self._data.setdefault("merged", {})[s] = d
        self._bump("block_merge", "词块「%s」并入「%s」" % (s, d),
                   {"src": s, "dst": d}, proposal_id=proposal_id, actor=actor)
        return {"src": s, "dst": d}

    # ---------- 内部 ----------

    def _check_new_name(self, name) -> str:
        if not isinstance(name, str) or not name.strip():
            raise LexiconError("词块名必须是非空字符串：%r" % (name,))
        name = name.strip()
        if len(name) > MAX_NAME_CHARS:
            raise LexiconError("词块名超长（>%d 字）：%r" % (MAX_NAME_CHARS, name))
        if self.resolve(name) is not None:
            raise LexiconError("词块名已占用（闭世界，含别名/合并史）：%r" % name)
        return name

    def _bump(self, kind: str, content: str, meta: dict, *,
              proposal_id: str = None, actor: str) -> None:
        allowed = getattr(self.eventlog, "allowed_kinds", None)
        if allowed is not None and kind not in allowed:
            self.eventlog.allowed_kinds = tuple(allowed) + (kind,)
        self._data["version"] = self._data.get("version", 0) + 1
        self._data["updated_at"] = now_iso()
        self._save(self._data)
        refs = [proposal_id] if proposal_id else []
        try:
            self.eventlog.append(kind, content, actor=actor, meta=meta, refs=refs)
        except Exception:
            # 账本失败不回滚工作态（工作态已原子落盘），由调用方对账告警；
            # 静默吞掉的是异常本身，不是账——账本断链会被 verify() 抓住。
            pass


class LexiconAutonomy:
    """骨架四步的机械半边：校验 → 登记 → （约束批准）→ 执行 → 记账。"""

    def __init__(self, table: LexiconTable, proposals, metrics=None):
        self.table = table
        self.proposals = proposals
        self.metrics = metrics

    # ---------- 骨架：提案 + 机械校验 ----------

    def validate(self, kind: str, payload: dict):
        """纯机械校验，返回 (ok, reason)。不写任何状态。"""
        if kind not in OPERATORS:
            return False, "未知算子 %r，只允许：%s" % (kind, " / ".join(OPERATORS))
        payload = payload or {}
        try:
            if kind == OPERATOR_CREATE:
                name = payload.get("name")
                self._check_name_shape(name)
                name = name.strip()
                if self.table.resolve(name) is not None:
                    return False, "词块名已占用（闭世界）：%r" % name
                mt = payload.get("merge_target")
                if mt is not None:
                    self._check_name_shape(mt)
                    mt = mt.strip()
                    if len(self.table.names()) < MAX_BLOCKS:
                        return False, "未满员时 merge_target 必须留空（满 %d 才许带）" % MAX_BLOCKS
                    if self.table.resolve(mt) is None:
                        return False, "merge_target 解析不到（闭世界）：%r" % (mt,)
                elif len(self.table.names()) >= MAX_BLOCKS:
                    return False, "词块已满（%d）：第 9 块必须附 merge_target" % MAX_BLOCKS
            elif kind == OPERATOR_RENAME:
                old, new = payload.get("old"), payload.get("new")
                self._check_name_shape(old)   # old 缺失/空白在此响亮失败，不许静默放过
                self._check_name_shape(new)
                new = new.strip()
                if self.table.resolve(old) != old:
                    return False, "old 不是现役现名（闭世界）：%r" % (old,)
                if self.table.resolve(new) is not None:
                    return False, "new 已占用（闭世界）：%r" % new
            else:  # block_merge
                src, dst = payload.get("src"), payload.get("dst")
                if self.table.resolve(src) != src:
                    return False, "src 不是现役现名（闭世界）：%r" % (src,)
                if self.table.resolve(dst) != dst:
                    return False, "dst 不是现役现名（闭世界）：%r" % (dst,)
                if src == dst:
                    return False, "src 与 dst 相同"
        except LexiconError as exc:
            return False, str(exc)
        return True, ""

    def _check_name_shape(self, name):
        if not isinstance(name, str) or not name.strip():
            raise LexiconError("词块名必须是非空字符串：%r" % (name,))
        if len(name.strip()) > MAX_NAME_CHARS:
            raise LexiconError("词块名超长（>%d 字）" % MAX_NAME_CHARS)

    def submit(self, kind: str, payload: dict, *, reason: str = "",
               actor: str = "llm") -> dict:
        """骨架前两步：LLM 提案落地 → 机械校验把门；
        不过校验的提案也留账（rejected + 理由），审计面完整。"""
        proposal = self.proposals.submit(kind, payload, reason=reason, actor=actor)
        ok, why = self.validate(kind, payload)
        if ok:
            if self.metrics:
                self.metrics.incr("lexicon_proposed")
        else:
            self.proposals.mark_rejected(proposal["id"], why)
            if self.metrics:
                self.metrics.incr("lexicon_proposal_rejected")
        return self.proposals.get(proposal["id"])

    # ---------- 骨架：执行（须先经约束通道批准） ----------

    def execute(self, proposal_id: str, *, actor: str = "llm") -> dict:
        """骨架第三四步：约束通道批准过的提案才能执行；执行即落账。"""
        st = self.proposals.get(proposal_id)   # 闭世界：查无此 id 在这里抛 ProposalError
        if st.get("status") != STATUS_APPROVED:
            raise ProposalError(
                "提案 %s 状态 %s，未经约束通道批准不得执行" % (proposal_id, st.get("status")))
        kind, payload = st["kind"], st.get("payload") or {}
        ok, why = self.validate(kind, payload)
        if not ok:
            # 批准后世界变了（并发改名等）：响亮失败，不硬套
            raise LexiconError("提案 %s 执行前校验失败：%s" % (proposal_id, why))
        if kind == OPERATOR_CREATE:
            result = self.table.create(payload["name"], code=payload.get("code"),
                                       merge_target=payload.get("merge_target"),
                                       proposal_id=proposal_id, actor=actor)
        elif kind == OPERATOR_RENAME:
            result = self.table.rename(payload["old"], payload["new"],
                                       proposal_id=proposal_id, actor=actor)
        else:
            result = self.table.merge(payload["src"], payload["dst"],
                                      proposal_id=proposal_id, actor=actor)
        final = self.proposals.mark_executed(proposal_id, result)
        if self.metrics:
            self.metrics.incr("lexicon_executed")
        return final

    # ---------- 冷却期（提案闸门，只在宿主 tidy 路径调用） ----------

    @staticmethod
    def drift(prev_dist: dict, cur_dist: dict) -> float:
        """全变差距离 TV = 0.5 * Σ|p−q|，键取并集。0=没漂，1=完全换血。"""
        keys = set(prev_dist or {}) | set(cur_dist or {})
        return 0.5 * sum(abs(float((prev_dist or {}).get(k, 0.0))
                             - float((cur_dist or {}).get(k, 0.0))) for k in keys)

    @staticmethod
    def distribution(counts: dict) -> dict:
        total = sum(counts.values())
        if total <= 0:
            return {}
        return {k: v / total for k, v in counts.items()}

    @staticmethod
    def entropy(dist: dict) -> float:
        """归一化熵 0~1（按非零块数 ln k 归一）；块数<2 时恒 0。"""
        ps = [p for p in (dist or {}).values() if p > 0]
        if len(ps) < 2:
            return 0.0
        h = -sum(p * math.log(p) for p in ps)
        return h / math.log(len(ps))

    def should_propose(self, prev_dist: dict, cur_dist: dict, *,
                       now: float = None):
        """冷却闸：①距上次表变更不足最小间隔 → 拒；②漂移不足阈值 → 拒。
        「只在 tidy 时提案」是调用方纪律（本方法无从验证调用时机），
        宿主把调用点钉死在 tidy 路径里，P10 前缀才不吃抖动。"""
        now = now if now is not None else datetime.datetime.now().timestamp()
        updated = self.table.updated_at
        if updated:
            try:
                last = parse_ts(updated).timestamp()
                if now - last < COOLDOWN_MIN_INTERVAL_S:
                    return False, "冷却间隔未到（上次表变更 %s）" % updated
            except ValueError:
                pass  # 表时间戳损坏不拦提案，漂移闸兜底
        if self.drift(prev_dist, cur_dist) < DRIFT_THRESHOLD:
            return False, "分布漂移未达阈值（TV=%.3f < %.2f）" % (
                self.drift(prev_dist, cur_dist), DRIFT_THRESHOLD)
        return True, ""

    # ---------- 退化守卫（P24 式告警的结构化出口） ----------

    def count_blocks(self, labels) -> dict:
        """按条目现标签计数（只读不改）：解析得到现名，解析不到进未归档桶。
        旧条目零改写的对偶：旧标签的账挂在映射链上，不回写条目。"""
        counts = {}
        for raw in labels:
            key = self.table.resolve(raw) or _UNRESOLVED
            counts[key] = counts.get(key, 0) + 1
        return counts

    def degradation_guard(self, counts: dict, recall_hits: dict = None,
                          *, now: datetime.datetime = None) -> list:
        """机械判据产出结构化告警；内核不发通道——宿主拿去接 P24 式告警。"""
        now = now or datetime.datetime.now().astimezone()  # aware，与 now_iso 同轨
        recall_hits = recall_hits or {}
        alerts = []
        total = sum(counts.values())

        for b in self.table.blocks():
            name, cnt = b["name"], counts.get(b["name"], 0)
            if cnt == 0:
                aged = True
                try:
                    created = parse_ts(b.get("created_at") or "")
                    aged = (now - created).days >= GUARD_STARVED_GRACE_DAYS
                except ValueError:
                    pass  # 建块时刻缺失/损坏按已过宽限算，宁告警不漏
                if aged:
                    alerts.append({"code": "block_starved", "block": name,
                                   "detail": "条目数为 0 且已过 %d 天宽限" % GUARD_STARVED_GRACE_DAYS})
            if (total >= GUARD_MONOPOLY_MIN_TOTAL
                    and cnt / total > GUARD_MONOPOLY_SHARE):
                alerts.append({"code": "block_monopoly", "block": name,
                               "detail": "占比 %.0f%% 超过 %.0f%%" % (
                                   cnt / total * 100, GUARD_MONOPOLY_SHARE * 100)})
            if cnt >= GUARD_RECALL_MIN_SAMPLES and recall_hits.get(name, 0) == 0:
                alerts.append({"code": "recall_cold", "block": name,
                               "detail": "%d 条零召回命中" % cnt})

        block_counts = {k: v for k, v in counts.items() if k != _UNRESOLVED}
        dist = self.distribution(block_counts)   # 未归档桶不是词块，不进熵统计
        nonzero = [k for k, v in dist.items() if v > 0]
        if len(nonzero) >= GUARD_ENTROPY_MIN_BLOCKS:
            ent = self.entropy(dist)
            if ent < GUARD_ENTROPY_FLOOR:
                alerts.append({"code": "entropy_low", "block": "",
                               "detail": "归一化熵 %.2f 低于 %.2f" % (ent, GUARD_ENTROPY_FLOOR)})

        if self.metrics:
            self.metrics.incr("lexicon_guard_runs")
            for a in alerts:
                self.metrics.incr("lexicon_alert")
        return alerts
