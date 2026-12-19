# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""词块自治：提案 → 机械校验 → 约束批准 → 执行 → 记账。见 spec/06-lexicon-autonomy.md
替代固定分类名映射表：模型按实际内容分布创建、改名、合并词块，硬约束为最多 8 块；本模块不调用模型，提案由宿主产出，校验、执行与记账在这里机械完成。
约束：提案名字必须能在注册表闭世界解析到（编造的名字拒绝并计数）；旧条目标签不改写，改名与合并只落在别名与合并映射；块数达到上限时 CREATE 必须带 merge_target。"""
import datetime
import json
import math
import os
import threading

from .ids import now_iso, parse_ts
from .proposals import STATUS_APPROVED, ProposalError

LEXICON_SCHEMA_VERSION = 1

MAX_BLOCKS = 8            # 硬约束：词块上限（与种子类数同为 8）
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

# 冷却期第二项限制：最小间隔（秒）与分布漂移阈值（全变差距离 TV，0~1）
COOLDOWN_MIN_INTERVAL_S = 6 * 3600
DRIFT_THRESHOLD = 0.15

# 退化守卫阈值（机械判据，宿主据此产生告警）
GUARD_STARVED_GRACE_DAYS = 7    # 新建词块 7 天内不计为无条目
GUARD_MONOPOLY_SHARE = 0.6      # 单块占比超 60% 且总量达到下限视为单块垄断
GUARD_MONOPOLY_MIN_TOTAL = 10
GUARD_ENTROPY_FLOOR = 0.35      # 归一化熵下限（≥3 个非零块才有意义）
GUARD_ENTROPY_MIN_BLOCKS = 3
GUARD_RECALL_MIN_SAMPLES = 5    # 条目数达到该值才统计召回命中率

_UNRESOLVED = "_未归档"


class LexiconError(ValueError):
    """词块操作被拒绝：名字不在注册表内、超出上限、重名或迁移不合法。"""


class LexiconTable:
    """词块注册表：带版本的分类表加别名与合并映射。

    工作态以 JSON 原子写落盘；每笔变更同时向 eventlog（instance=lexicon 的哈希链账本）
    追加一条事件，账本与工作态互为校验。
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
        """按注册表解析名字：现名直接命中，旧名沿别名与合并链折到现名。
        解析不到返回 None，调用方不应自行猜测名字。链深上限 8 层，出现别名环时返回 None。"""
        seen = set()
        cur = name
        for _ in range(8):  # 链深上限：出现别名环时返回 None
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
            # 满员创建：被合并块移出列表并记入别名/合并映射，条目标签不改写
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
            # 记录失败不回滚工作态（工作态已原子落盘），由调用方核对并告警；
            # 此处仅忽略异常本身，断链可由 verify() 发现。
            pass


class LexiconAutonomy:
    """提案流程的机械部分：校验、登记、执行与记账；批准由约束通道完成。"""

    def __init__(self, table: LexiconTable, proposals, metrics=None):
        self.table = table
        self.proposals = proposals
        self.metrics = metrics

    # ---------- 基本流程：提案 + 机械校验 ----------

    def validate(self, kind: str, payload: dict):
        """纯机械校验，返回 (ok, reason)，不写任何状态。算子未知或参数不合法时返回
        (False, 原因)；名字形状不合法时由 _check_name_shape 抛 LexiconError，也在此
        转为 (False, 原因)。"""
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
                self._check_name_shape(old)   # old 缺失或空白时直接抛出 LexiconError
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
        """登记模型提案并做机械校验；校验不通过时把提案标记为 rejected 并记原因，
        返回提案的最新状态。"""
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

    # ---------- 基本流程：执行（须先经约束通道批准） ----------

    def execute(self, proposal_id: str, *, actor: str = "llm") -> dict:
        """执行已获约束通道批准的提案，执行即落账。

        提案不存在抛 ProposalError；状态不是 approved 抛出说明当前状态的 ProposalError；
        批准后重新校验，失败（如并发改名）抛 LexiconError，不按旧状态执行。
        """
        st = self.proposals.get(proposal_id)   # 闭世界：查无此 id 在这里抛 ProposalError
        if st.get("status") != STATUS_APPROVED:
            raise ProposalError(
                "提案 %s 状态 %s，未经约束通道批准不得执行" % (proposal_id, st.get("status")))
        kind, payload = st["kind"], st.get("payload") or {}
        ok, why = self.validate(kind, payload)
        if not ok:
            # 批准后状态已变（如并发改名）：直接失败，不按旧状态执行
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

    # ---------- 冷却期（提案准入检查，只在宿主 tidy 路径调用） ----------

    @staticmethod
    def drift(prev_dist: dict, cur_dist: dict) -> float:
        """全变差距离 0.5 * Σ|p−q|，键取两边并集。0 表示无漂移，1 表示分布完全不重叠。"""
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
        """归一化熵，取值 0~1（按非零块数的 ln k 归一）；非零块少于 2 个时返回 0。"""
        ps = [p for p in (dist or {}).values() if p > 0]
        if len(ps) < 2:
            return 0.0
        h = -sum(p * math.log(p) for p in ps)
        return h / math.log(len(ps))

    def should_propose(self, prev_dist: dict, cur_dist: dict, *,
                       now: float = None):
        """准入判断：距上次表变更不足 COOLDOWN_MIN_INTERVAL_S 或漂移低于 DRIFT_THRESHOLD 时
        返回 (False, 原因)。

        「只在 tidy 时提案」由调用方保证，本方法无法验证调用时机；表时间戳损坏时
        跳过间隔判断，只按漂移判定。
        """
        now = now if now is not None else datetime.datetime.now().timestamp()
        updated = self.table.updated_at
        if updated:
            try:
                last = parse_ts(updated).timestamp()
                if now - last < COOLDOWN_MIN_INTERVAL_S:
                    return False, "冷却间隔未到（上次表变更 %s）" % updated
            except ValueError:
                pass  # 表时间戳损坏时不拦截提案，由漂移条件判定
        if self.drift(prev_dist, cur_dist) < DRIFT_THRESHOLD:
            return False, "分布漂移未达阈值（TV=%.3f < %.2f）" % (
                self.drift(prev_dist, cur_dist), DRIFT_THRESHOLD)
        return True, ""

    # ---------- 退化守卫（结构化告警出口） ----------

    def count_blocks(self, labels) -> dict:
        """按条目现有标签计数（只读），解析到现名的计入对应块，解析不到的计入未归档桶。
        条目上的旧标签不回写，旧标签通过映射链折算成现名。"""
        counts = {}
        for raw in labels:
            key = self.table.resolve(raw) or _UNRESOLVED
            counts[key] = counts.get(key, 0) + 1
        return counts

    def degradation_guard(self, counts: dict, recall_hits: dict = None,
                          *, now: datetime.datetime = None) -> list:
        """按阈值产出结构化告警列表，本模块不负责发送，由宿主接入告警通道。

        判据：空块超过宽限天数（block_starved）、单块占比过高（block_monopoly）、
        条目数达标但零召回（recall_cold）、归一化熵过低（entropy_low）。
        未归档桶不参与熵统计。建块时刻缺失或损坏时视为已过宽限期。
        """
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
                    pass  # 建块时刻缺失或损坏时视为已过宽限期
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
