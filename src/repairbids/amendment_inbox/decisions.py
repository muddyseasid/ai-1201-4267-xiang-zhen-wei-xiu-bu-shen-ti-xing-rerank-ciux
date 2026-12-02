"""同一对话内的工程线索接续。

联络员在同一个 ``thread`` 里先选定一项工程，之后只追问一个维修部位时，
沿用上一轮持久化的工程线索作为一条**有界权重**的秩融合通道，把单凭部位
词召不回的相邻卡补进来。两种特殊情形由这里判定：

* 本轮明确点了另一项工程（查询里出现只属于另一工程的名称片段，或
  ``facts.repair_scope`` 明确指向另一工程簇）→ 切换线索，旧工程卡整体
  退出候选，不再进入待办；
* 本轮只改审批条件、工程指向不变 → 继续沿原工程线索重查，条件仍由
  各业务模块按本轮 ``facts`` 重新筛选。

经办人（actor）、工作台/辖区（scope）与查询时刻（at）的边界由
``journal.AmendmentRegister.remembered`` 的 WHERE 条件先行隔离，本模块
只消费那一条已隔离的历史线索；线索通道也只遍历当前时刻可见、未撤回的
候选卡。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re

from ..schema import encode, phrase

CLUE_KIND = 'repair_project_clue'
CLUE_VERSION = 1

#: 对话线索通道的 RRF 权重。刻意取小值（约为词语通道的 1/22、业务域
#: 通道的 1/13）：旧线索只负责把部位词单独命中不了的相关卡补进召回，
#: 并提供微弱名次信号；当两个工程共有同一部位、本轮直接通道已同时命中
#: 两边时，这个权重不足以翻转本轮相关性给出的顺序，避免旧工程线索把
#: 排序带失真。
THREAD_WEIGHT = 0.05
THREAD_LANE_LIMIT = 120

MIN_NAME_FRAGMENT = 2
MAX_NAME_FRAGMENT = 6
_CJK_RUN = re.compile(r'[一-鿿]+')


@dataclass(frozen=True, slots=True)
class ThreadResolution:
    state: str  # 'empty' | 'carry' | 'switch'
    lane: tuple[str, ...] = ()
    weight: float = 0.0
    clue: dict | None = None
    anchor_keys: tuple[str, ...] = ()
    switch_keys: tuple[str, ...] = ()
    evidence: dict = field(default_factory=dict)


def project_key(row) -> str:
    """一张卡所属工程簇的稳定键。

    ``location_code`` 是台账里的工程/片区编码，优先作为工程身份；缺失时
    退化为工程标签集合；再缺失才按记录本身成簇，避免把不同工程误并。
    """
    facts = getattr(row, 'budget_facts', {}) or {}
    location = facts.get('location_code')
    if location:
        return f'loc:{location}'
    topics = tuple(facts.get('topics', ()) or ())
    if topics:
        return 'tags:' + '+'.join(sorted(phrase(topic) for topic in topics))
    return f'card:{row.ref}'


def encode_clue(payload: dict) -> str:
    return encode({'kind': CLUE_KIND, 'v': CLUE_VERSION, **payload})


def decode_clue(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get('kind') != CLUE_KIND:
        return None
    version = data.get('v')
    if version not in (CLUE_VERSION,):
        return None
    return data


def _cjk_runs(text) -> list[str]:
    if not isinstance(text, str):
        return []
    return _CJK_RUN.findall(phrase(text))


def _name_fragments(run: str) -> set[str]:
    fragments = set()
    length = len(run)
    upper = min(MAX_NAME_FRAGMENT, length)
    for size in range(MIN_NAME_FRAGMENT, upper + 1):
        for start in range(0, length - size + 1):
            fragments.add(run[start:start + size])
    return fragments


def build_distinctive_names(visible: dict) -> dict[str, str]:
    """返回“只出现在一个工程簇里”的中文名称片段 → 工程键。

    两个工程共有的部位词（如“屋面维修”）会在多个簇出现，因此不会成为
    切换依据；只有“清河风”“石湾”这类专名片段才锚定唯一工程。
    """
    owners: dict[str, set[str]] = {}
    for row in visible.values():
        key = project_key(row)
        runs = _cjk_runs(getattr(row, 'label', ''))
        for keyword in getattr(row, 'keywords', ()) or ():
            runs.extend(_cjk_runs(keyword))
        runs.extend(_cjk_runs(getattr(row, 'field', '')))
        emitted = set()
        for run in runs:
            for fragment in _name_fragments(run):
                if fragment in emitted:
                    continue
                emitted.add(fragment)
                owners.setdefault(fragment, set()).add(key)
    return {fragment: next(iter(keys)) for fragment, keys in owners.items() if len(keys) == 1}


def query_name_anchor(query: str, distinctive: dict[str, str]):
    """用本轮查询里命中的工程专名判定显式工程指向。

    若查询同时命中两个不同工程的专名，视为歧义，不做切换判定。
    """
    normalized = phrase(query or '')
    votes: dict[str, int] = {}
    matched: list[str] = []
    for fragment, key in distinctive.items():
        if fragment in normalized:
            votes[key] = votes.get(key, 0) + len(fragment)
            matched.append(fragment)
    if len(votes) == 1:
        return next(iter(votes)), sorted(matched)
    return None, sorted(matched)


def tag_anchor(tags, visible: dict):
    """按 ``facts.repair_scope`` 工程标签对各工程簇的最强命中。"""
    wanted = {phrase(tag) for tag in (tags or ()) if isinstance(tag, str) and phrase(tag)}
    if not wanted:
        return None, {}
    scores: dict[str, int] = {}
    for row in visible.values():
        topics = {phrase(topic) for topic in (row.budget_facts.get('topics', ()) or ())}
        overlap = len(wanted & topics)
        if overlap:
            key = project_key(row)
            scores[key] = max(scores.get(key, 0), overlap)
    if not scores:
        return None, scores
    best = max(scores.values())
    winners = sorted(key for key, value in scores.items() if value == best)
    return (winners[0] if len(winners) == 1 else None), scores


def thread_ranking(visible: dict, clue: dict) -> tuple[str, ...]:
    """沿用上一轮工程线索时，对可见卡按线索亲和度排序（仅名次进入 RRF）。"""
    prior_keys = set(clue.get('projects') or ())
    prior_tags = {phrase(tag) for tag in clue.get('tags') or () if isinstance(tag, str)}
    prior_terms = {term for term in clue.get('terms') or () if isinstance(term, str)}
    scored = []
    for ref, row in visible.items():
        key = project_key(row)
        topics = {phrase(topic) for topic in (row.budget_facts.get('topics', ()) or ())}
        indexed_terms = set(row.token_weights())
        in_project = key in prior_keys
        tag_hits = len(prior_tags & topics)
        # 线索通道只沿“上一轮工程簇 / 工程标签”召回；仅有共有部位词命中的
        # 其他工程卡不进通道，避免切换工程后被部位词又带回旧工程。
        if not in_project and tag_hits == 0:
            continue
        affinity = (3.0 if in_project else 0.0) + 1.5 * tag_hits
        term_hits = len(prior_terms & indexed_terms)
        if term_hits:
            affinity += 0.5 * min(term_hits, 4)
        scored.append((affinity, ref))
    return tuple(ref for _, ref in sorted(scored, key=lambda item: (-item[0], item[1]))[:THREAD_LANE_LIMIT])


def _prior_clue(frame):
    previous = getattr(frame, 'previous_amendment', None)
    if not isinstance(previous, dict) or not previous:
        return None, None
    clue = decode_clue(previous.get('clue'))
    if clue is not None:
        return clue, previous
    # 允许直接把线索载荷放进 previous_amendment（单元测试/引擎直连场景）。
    if previous.get('kind') == CLUE_KIND and decode_clue(encode(previous)) is not None:
        return previous, previous
    return None, previous


def _fallback_anchor(visible, term_ranking, domain_ranking) -> tuple[str, ...]:
    ordered = list(term_ranking or ())
    ordered.extend(ref for ref in (domain_ranking or ()) if ref not in ordered)
    keys: list[str] = []
    for ref in ordered[:3]:
        row = visible.get(ref)
        if row is None:
            continue
        key = project_key(row)
        if key not in keys:
            keys.append(key)
    return tuple(keys)


def resolve_thread(frame, visible: dict, term_ranking=(), domain_ranking=()) -> ThreadResolution:
    clue, prior_row = _prior_clue(frame)

    distinctive = build_distinctive_names(visible)
    query = frame.filing_trace.get('rewritten') or frame.demand.query
    name_key, name_matches = query_name_anchor(query, distinctive)
    tags = frame.demand.budget_facts.get('repair_scope', ()) or ()
    tag_key, tag_scores = tag_anchor(tags, visible)

    explicit = []
    if name_key is not None:
        explicit.append(('query_name', name_key))
    if tag_key is not None:
        explicit.append(('repair_scope', tag_key))
    explicit_keys = {key for _, key in explicit}
    evidence = {'query_name_matches': name_matches, 'tag_cluster_scores': tag_scores}

    if clue is None:
        anchor = tuple(sorted(explicit_keys)) or _fallback_anchor(visible, term_ranking, domain_ranking)
        return ThreadResolution('empty', anchor_keys=anchor, evidence=evidence)

    # 防御性时间边界：journal 已按 search_at <= at 过滤，这里再校验线索自身时刻。
    prior_at = prior_row.get('search_at') if isinstance(prior_row, dict) else None
    clue_at = clue.get('at')
    future = (isinstance(prior_at, int) and prior_at > frame.demand.at) or \
             (isinstance(clue_at, int) and clue_at > frame.demand.at)
    if future:
        evidence['boundary'] = 'future_clue_excluded'
        return ThreadResolution('empty', clue=clue, evidence=evidence)

    prior_keys = tuple(clue.get('projects') or ())
    if explicit_keys and not (explicit_keys & set(prior_keys)):
        # 明确改查另一项工程：旧线索不再作为召回通道，候选收窄到新工程簇。
        switch_keys = tuple(sorted(explicit_keys))
        evidence['explicit'] = explicit
        return ThreadResolution('switch', clue=clue, switch_keys=switch_keys,
                                 anchor_keys=switch_keys, evidence=evidence)

    lane = thread_ranking(visible, clue)
    anchor = tuple(dict.fromkeys([*prior_keys, *sorted(explicit_keys)])) or prior_keys
    evidence['explicit'] = explicit
    return ThreadResolution('carry', lane=lane, weight=THREAD_WEIGHT, clue=clue,
                            anchor_keys=anchor, evidence=evidence)


def build_clue_payload(frame, resolution: ThreadResolution) -> dict:
    tags: list[str] = []
    for tag in frame.demand.budget_facts.get('repair_scope', ()) or ():
        if isinstance(tag, str):
            normalized = phrase(tag)
            if normalized and normalized not in tags:
                tags.append(normalized)
    terms = tuple(dict.fromkeys(term for term in frame.fund_terms if isinstance(term, str)))[:40]
    prior = resolution.clue if resolution.state == 'carry' and resolution.clue else None
    if prior is not None:
        # 部位-only 追问不得冲掉上一轮确立的工程标签与词线索：沿同一工程累积。
        for tag in prior.get('tags') or ():
            normalized = phrase(tag) if isinstance(tag, str) else ''
            if normalized and normalized not in tags:
                tags.append(normalized)
        merged_terms = list(terms)
        for term in prior.get('terms') or ():
            if isinstance(term, str) and term not in merged_terms:
                merged_terms.append(term)
        terms = tuple(merged_terms)[:40]
    return {
        'kind': CLUE_KIND,
        'v': CLUE_VERSION,
        'at': frame.demand.at,
        'query': frame.demand.query,
        'tags': tags,
        'terms': list(terms),
        'projects': list(resolution.anchor_keys),
        'state': resolution.state,
    }


def remember_thread_clue(frame, visible: dict, resolution: ThreadResolution) -> None:
    """把本轮工程线索写入 ``filing_trace['remember']``，由 desk 持久化到 lookups.clue。"""
    frame.filing_trace['remember'] = encode_clue(build_clue_payload(frame, resolution))
    if not frame.demand.thread:
        return
    frame.filing_trace['thread'] = {
        'state': resolution.state,
        'weight': resolution.weight if resolution.state == 'carry' else 0.0,
        'lane': list(resolution.lane),
        'projects': list(resolution.anchor_keys),
        'switch_projects': list(resolution.switch_keys),
        'evidence': resolution.evidence,
    }
