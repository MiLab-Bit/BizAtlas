"""Evidence-validated extraction for a deliberately scoped Chinese risk schema.

This is an interpretable, finite-state research implementation, not a general legal
reasoner. It never calls an external model and never invents missing dates/entities.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .timex import find_dates, normalize_publication_date

ORG_SUFFIX = r"(?:股份有限公司|有限责任公司|有限公司)"
ORG_RE = re.compile(rf"[一-龥A-Za-z0-9*·（）()]{{2,70}}?{ORG_SUFFIX}")
ALIAS_RE = re.compile(r"\s*[（(]\s*(?:以下简称|简称)\s*([^）)]*)[）)]")


@dataclass
class Config:
    version: str = "v1.0"
    role_aware: bool = True
    negation_gate: bool = True
    ambiguity_gate: bool = True
    contradiction_gate: bool = True
    evidence_gate: bool = True
    time_semantics: bool = True


@dataclass
class Mention:
    start: int
    end: int
    surface: str
    full: str
    definition_start: int
    definition_end: int
    role: str | None = None
    masked: bool = False

    @property
    def span(self):
        return [self.start, self.end]

    @property
    def definition_span(self):
        return [self.definition_start, self.definition_end]


TRIGGER_PATTERNS = [
    ("enforcement", "terminated_this_execution", re.compile(r"终结本次执行程序")),
    ("enforcement", "resumed", re.compile(r"恢复执行")),
    ("enforcement", "fulfilled", re.compile(r"执行完毕")),
    ("enforcement", "execution_filed", re.compile(r"立案执行|立案受理")),
    ("enforcement", "execution_applied", re.compile(r"申请强制执行")),
    ("enforcement", "execution_filed", re.compile(r"被列为被执行人")),
    ("bankruptcy", "bankruptcy_accepted", re.compile(r"破产清算申请|破产重整申请")),
    ("bankruptcy", "bankruptcy_applied", re.compile(r"申请破产清算|申请破产重整")),
    ("litigation", "claim_dismissed", re.compile(r"驳回[^。；\n]{0,50}?诉讼请求")),
    ("litigation", "partially_dismissed", re.compile(r"驳回[^。；\n]{0,50}?其他请求")),
    ("litigation", "withdrawn", re.compile(r"准许[^。；\n]{0,40}?撤诉")),
    ("litigation", "appealed", re.compile(r"提起上诉")),
    ("judgment", "first_instance_decided", re.compile(r"一审判决(?!书)|被判|判决如下|判决(?!书|公告)")),
    ("litigation", "filed", re.compile(r"提起民事诉讼|提起诉讼|受理|起诉")),
    ("administrative_penalty", "revoked", re.compile(r"撤销(?:原)?行政处罚决定")),
    ("administrative_penalty", "advance_notice", re.compile(r"行政处罚事先告知书|行政处罚告知书|拟作出(?:的)?行政处罚|拟对[^。；\n]{0,70}?行政处罚")),
    ("administrative_penalty", "decided", re.compile(r"处罚款|罚款")),
    ("regulatory_measure", "decided", re.compile(r"责令改正|出具警示函|警示函|监管措施")),
    ("investigation", "under_investigation", re.compile(r"立案调查|被立案调查|进行立案|决定立案")),
    ("share_freeze", "frozen", re.compile(r"司法冻结")),
    ("debt_default", "defaulted", re.compile(r"未能按期兑付|未能兑付|未按期兑付")),
    ("administrative_penalty", "unknown", re.compile(r"涉及处罚|受到处罚|被处罚(?!决定)")),
]

ROLE_BY_EVENT = {
    "investigation": "investigated_party",
    "administrative_penalty": "penalized_party",
    "regulatory_measure": "regulated_party",
    "enforcement": "judgment_debtor",
    "bankruptcy": "bankruptcy_debtor",
    "share_freeze": "account_holder",
    "debt_default": "bond_issuer",
}

ROLE_WORDS = {
    "plaintiff": ["原告", "申请执行人", "申请人"],
    "defendant": ["被告", "被申请人"],
    "judgment_debtor": ["被执行人"],
    "bankruptcy_debtor": ["被申请人"],
}


# 只剥离「角色标签」，不剥连接词：「远大与新材料股份有限公司」里的「与」是名称的一部分，
# 按连接词切分会把官方名称截成另一个主体，进而把事实挂错公司。
ROLE_MARKERS = (
    "当事人",
    "被执行人",
    "被申请人",
    "申请执行人",
    "申请人",
    "原告",
    "被告",
    "本局决定对",
    "我局决定对",
    "本院决定对",
    "决定对",
    "甲为",
    "乙为",
)
# 叙事前缀与开头介词：只处理名称起始处，"我局对远大…" 剥成 "远大…"
_LEADING_NOISE = re.compile(r"^(?:本局|我局|本院|监管局|法院|经查|经查明|近日|于|对|与|诉|及|将)+")


def clean_full_name(raw):
    value = raw
    for marker in ROLE_MARKERS:
        if marker in value:
            value = value.rsplit(marker, 1)[1]
    value = _LEADING_NOISE.sub("", value)
    return value


def role_before(text, start):
    prefix = text[max(0, start - 12):start]
    for role, words in ROLE_WORDS.items():
        if any(re.search(rf"{re.escape(word)}[：:]?$", prefix) for word in words):
            return role
    return None


def extract_mentions(text):
    fulls = []
    for match in ORG_RE.finditer(text):
        full = clean_full_name(match.group())
        if len(full) < 5 or not re.search(ORG_SUFFIX + "$", full):
            continue
        start = match.end() - len(full)
        # Exclude obvious verbal debris left by free-running organization matches.
        if any(full.startswith(x) for x in ["本局", "我局", "本院", "法院", "监管局"]):
            continue
        fulls.append(Mention(start, match.end(), full, full, start, match.end(),
                             role_before(text, start), "*" in full))
    dedup = []
    for mention in fulls:
        if any(mention.start == x.start and mention.end == x.end for x in dedup):
            continue
        dedup.append(mention)
    fulls = dedup
    aliases = {}
    for full in fulls:
        match = ALIAS_RE.match(text, full.end)
        if not match:
            continue
        raw_aliases = match.group(1).replace("“", "").replace("”", "").replace('"', "")
        for alias in re.split(r"或|、|，|,", raw_aliases):
            alias = alias.strip().replace(" ", "")
            if alias:
                aliases.setdefault(alias, set()).add(full.full)
    mentions = list(fulls)
    occupied = [(m.start, m.end) for m in fulls]
    for alias, targets in aliases.items():
        for match in re.finditer(re.escape(alias), text):
            if any(a <= match.start() and match.end() <= b for a, b in occupied):
                continue
            if len(targets) == 1:
                full_name = next(iter(targets))
                definition = next(m for m in fulls if m.full == full_name)
                mentions.append(Mention(match.start(), match.end(), match.group(), full_name,
                                        definition.start, definition.end, role_before(text, match.start()),
                                        "*" in full_name))
            else:
                mentions.append(Mention(match.start(), match.end(), match.group(), "", match.start(), match.end(),
                                        role_before(text, match.start()), False))
    return sorted(mentions, key=lambda m: (m.start, m.end, m.full)), aliases


def sentence_bounds(text, position):
    left = max(text.rfind(mark, 0, position) for mark in ["。", "；", ";", "\n"]) + 1
    rights = [text.find(mark, position) for mark in ["。", "；", ";", "\n"] if text.find(mark, position) >= 0]
    right = min(rights) + 1 if rights else len(text)
    return left, right


def clause_bounds(text, position):
    # Semicolon/period boundaries keep enumerated penalty items separate; commas stay inside.
    return sentence_bounds(text, position)


def unique_mentions(mentions):
    result = []
    seen = set()
    for mention in mentions:
        key = (mention.start, mention.end, mention.full)
        if key not in seen:
            seen.add(key)
            result.append(mention)
    return result


def overlaps(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def target_mentions(text, mentions, start, end):
    return unique_mentions([m for m in mentions if m.full and overlaps(m.start, m.end, start, end)])


def nearest_mention(mentions, trigger_start, trigger_end, allowed_roles=None):
    candidates = [m for m in mentions if m.full]
    if allowed_roles:
        role_matches = [m for m in candidates if m.role in allowed_roles]
        if role_matches:
            candidates = role_matches
    if not candidates:
        return []
    best_distance = min(min(abs(m.end - trigger_start), abs(m.start - trigger_end)) for m in candidates)
    nearest = [m for m in candidates if min(abs(m.end - trigger_start), abs(m.start - trigger_end)) == best_distance]
    # Multiple spans of the same resolved entity are not an ambiguity.
    names = {m.full for m in nearest}
    if len(names) == 1:
        return [nearest[0]]
    return nearest


def bind_subject(text, mentions, event_type, status, trigger_start, trigger_end, role_aware=True):
    left, right = clause_bounds(text, trigger_start)
    clause = text[left:right]
    local = [m for m in mentions if left <= m.start < right and m.full]
    trigger_local = trigger_start - left

    if not role_aware:
        nearest = nearest_mention(mentions, trigger_start, trigger_end)
        return nearest[:1], None, []

    if event_type in {"administrative_penalty", "regulatory_measure", "investigation"}:
        # Explicit action targets dominate distance. Include coordinated enterprise targets.
        before = clause[:trigger_local]
        target_regions = list(re.finditer(r"(?:对|对于)([^。；;\n]{0,140})$", before))
        if target_regions:
            region = target_regions[-1]
            start, end = left + region.start(1), left + region.end(1)
            targets = target_mentions(text, mentions, start, end)
            if targets:
                names = {m.full for m in targets}
                chosen = [next(m for m in targets if m.full == name) for name in sorted(names)]
                return chosen, None, []
            target_text = text[start:end]
            if re.search(r"其|该公司|二者|其中一|当事人|你公司|该企业", target_text):
                prior = [m for m in local if m.end <= start]
                if not prior:
                    prior = [m for m in mentions if m.full]
                names = {m.full for m in prior}
                if len(names) == 1:
                    return [prior[-1]], None, []
                return [], "ambiguous_pronoun", sorted({m.full for m in mentions if m.full})
            # An explicit non-enterprise target must not borrow a company from the preceding item.
            return [], "explicit_non_enterprise_target", []
        if event_type == "investigation":
            near = clause[max(0, trigger_local-15):trigger_local]
            names = sorted({m.full for m in mentions if m.full})
            if re.search(r"该公司|其|二者|其中一", near):
                if len(names) == 1:
                    return [next(m for m in mentions if m.full == names[0])], None, []
                return [], "ambiguous_investigation_pronoun", names
            local_names = sorted({m.full for m in local})
            if len(local_names) == 1:
                return [next(m for m in local if m.full == local_names[0])], None, []
            if len(names) == 1:
                return [next(m for m in mentions if m.full == names[0])], None, []
            return [], "investigation_subject_not_unique", names

    if event_type == "bankruptcy":
        if status == "bankruptcy_accepted":
            before = clause[:trigger_local]
            region = list(re.finditer(r"对([^。；;\n]{0,100})$", before))
            if region:
                targets = target_mentions(text, mentions, left + region[-1].start(1), left + region[-1].end(1))
                if targets:
                    return [targets[-1]], None, []
        debtors = [m for m in mentions if m.full and m.role == "bankruptcy_debtor"]
        names = {m.full for m in debtors}
        if len(names) == 1:
            return [next(m for m in debtors if m.full == next(iter(names)))], None, []
        return [], "bankruptcy_debtor_not_unique", sorted({m.full for m in mentions if m.full})

    if event_type == "enforcement":
        debtors = [m for m in local if m.full and m.role == "judgment_debtor"]
        if not debtors:
            debtors = [m for m in mentions if m.full and m.role == "judgment_debtor"]
        names = {m.full for m in debtors}
        if len(names) == 1:
            return [next(m for m in debtors if m.full == next(iter(names)))], None, []
        if len(names) > 1:
            # Select a debtor explicitly present in the operative clause, if unique.
            if len({m.full for m in debtors if left <= m.start < right}) == 1:
                return [debtors[0]], None, []
            return [], "multiple_execution_debtors", sorted(names)
        return nearest_mention(local or mentions, trigger_start, trigger_end)[:1], None, []

    if event_type in {"judgment", "litigation"}:
        wanted = "plaintiff" if status in {"claim_dismissed", "partially_dismissed", "appealed"} and "原告" in clause else "defendant"
        if status in {"claim_dismissed", "partially_dismissed"}:
            wanted = "plaintiff"
        if status == "filed" and re.search(r"提起(?:民事)?诉讼", clause):
            wanted = "plaintiff"
        role_mentions = [m for m in mentions if m.full and m.role == wanted]
        names = {m.full for m in role_mentions}
        if len(names) == 1:
            name = next(iter(names))
            return [next(m for m in role_mentions if m.full == name)], None, []
        # Alias immediately following the role word in the operative text.
        role_region = re.search(rf"{'原告' if wanted == 'plaintiff' else '被告'}([^，。；;\n]{{0,40}})", clause)
        if role_region:
            targets = target_mentions(text, mentions, left + role_region.start(1), left + role_region.end(1))
            if targets:
                return [targets[0]], None, []
        if len(local) == 1:
            return local[:1], None, []
        return [], f"{wanted}_not_unique", sorted({m.full for m in mentions if m.full})

    # Freeze: an explicit holder phrase dominates the asset/company nearest to the trigger.
    if event_type == "share_freeze":
        holders = [m for m in local if m.full and text[m.end:m.end+3] == "持有的"]
        if len({m.full for m in holders}) == 1:
            return [holders[0]], None, []
    nearest = nearest_mention(local or mentions, trigger_start, trigger_end)
    if len(nearest) == 1:
        return nearest, None, []
    return [], "subject_not_unique", sorted({m.full for m in mentions if m.full})


def normalize_status(event_type, matched_status, context, trigger_text, config):
    if not config.negation_gate:
        return "decided" if event_type == "administrative_penalty" and matched_status == "unknown" else matched_status
    if event_type == "administrative_penalty":
        if "撤销" in trigger_text:
            return "revoked"
        if "更正" in context:
            return "decided"
        if re.search(r"事先告知|拟对|拟作出|拟决定|告知书", context) and not re.search(r"已作出正式|正式处罚决定书", context):
            return "advance_notice"
        if matched_status == "unknown" and not re.search(r"行政处罚决定书|被处罚|作出.*处罚|给予.*处罚", context):
            return "unknown"
        return "decided" if matched_status != "revoked" else "revoked"
    return matched_status


def scope_decision(document, text, trigger_start, trigger_end, event_type, status, config):
    if not config.negation_gate:
        return None, None
    left, right = sentence_bounds(text, trigger_start)
    sentence = text[left:right]
    title = document.get("title", "")
    if re.search(r"逾期不缴纳|可以再次申请|可再次申请", sentence) and event_type == "enforcement":
        return "suppress", "conditional_or_future_remedy"
    if event_type == "investigation" and re.search(r"将被立案|尚未.*立案", sentence):
        return "suppress", "future_event_not_yet_occurred"
    if event_type in {"investigation", "administrative_penalty"}:
        if re.search(r"不属实|不实信息|纯属不实|传闻.*(?:否认|澄清)|报道.*不属实", sentence):
            return "suppress", "explicit_rumor_denial"
        if "澄清" in title and re.search(r"媒体|报道|转载|网传", sentence) and not re.search(r"决定|收到|已处罚", sentence[trigger_start-left:]):
            return "suppress", "unconfirmed_media_current_state"
        if re.search(r"未收到[^。]*(?:行政处罚|立案)|不存在[^。]*(?:被处罚|罚款|立案调查)|未发生上述|未有被", sentence):
            return "suppress", "explicit_negation"
        # 直接否定：「未被处罚」「未立案调查」「尚未受到行政处罚」。
        # 否定词必须紧贴动作（中间只允许「被/遭受/受到/行政」这类词），否则
        # 「因未按规定披露被处罚」这种“有否定词但事实成立”的句子会被误杀。
        if re.search(
            r"(?:尚未|未曾|并未|没有被|未|没有)"
            r"(?:被|遭|遭受|受到|曾)?\s*(?:行政)?\s*"
            r"(?:处罚|罚款|立案|调查|查处|追究|起诉)",
            sentence,
        ):
            return "suppress", "explicit_negation"
    if event_type == "administrative_penalty" and re.search(r"如果|若|可以依法|可依法|仅为法律|法律后果说明", sentence):
        if not re.search(r"本局.*决定|已作出|于\d{4}.*作出", sentence):
            return "suppress", "hypothetical_legal_consequence"
    if event_type == "bankruptcy" and re.search(r"如果|若|可能|未收到相关申请", sentence):
        return "suppress", "hypothetical_future_event"
    if status == "unknown" or ("可能涉及" in sentence and event_type == "administrative_penalty"):
        return "review", "event_or_stage_not_supported"
    if config.contradiction_gate and "拟" in sentence and re.search(r"已作出正式|已作出.*处罚决定", sentence) and not re.search(r"更正|将.*正式", sentence):
        return "review", "procedural_status_conflict"
    return None, None


def date_role(text, date_span, event_type, status, trigger_end):
    before = text[max(0, date_span.start - 25):date_span.start]
    after = text[date_span.end:min(len(text), date_span.end + 45)]
    between = text[date_span.end:trigger_end]
    if "送达" in after[:30]:
        return "service_date"
    if "收到" in after[:25] or ("收到" in between and not re.search(r"作出|决定于|决定日期", between)):
        return "receipt_date"
    if event_type == "share_freeze":
        return "period"
    if event_type == "enforcement" and status == "execution_filed":
        return "filing_date"
    if event_type == "litigation" and status in {"filed", "appealed"}:
        return "filing_date"
    if event_type == "litigation" and re.search(r"判决|裁定|驳回", after[:25]):
        return "decision_date"
    if event_type == "administrative_penalty" and status == "advance_notice":
        return "notice_date"
    if re.match(r"\s*(?:作出|决定|裁定|判决)", after) or re.search(r"(?:作出|决定于|决定)\s*$", before):
        return "decision_date"
    if event_type == "investigation" and "决定" in after[:25]:
        return "decision_date"
    if event_type in {"administrative_penalty", "judgment", "bankruptcy"}:
        return "decision_date"
    if event_type == "litigation":
        return "filing_date" if status == "filed" else "occurrence_date"
    return "occurrence_date"


def relative_time(text, left, right, event_type, status):
    match = re.search(r"近日|近期", text[left:right])
    if not match:
        return None
    start = left + match.start()
    end = left + match.end()
    after = text[end:right]
    if "收到" in after:
        role = "receipt_date"
    elif event_type == "enforcement" and status == "execution_filed":
        role = "filing_date"
    else:
        role = "occurrence_date"
    return {"value": None, "precision": "relative", "role": role,
            "span": [start, end], "text": text[start:end]}


def select_time(document, text, trigger_start, trigger_end, event_type, status, config):
    dates = find_dates(text)
    left, right = sentence_bounds(text, trigger_start)
    if not dates:
        relative = relative_time(text, left, right, event_type, status) if config.time_semantics else None
        return (relative or {"value": None, "precision": "unknown", "role": "relative_or_unknown", "span": None, "text": None}), []
    local = [d for d in dates if left <= d.start < right]
    invalid = [d for d in local if not d.valid]
    reasons = []
    if invalid and config.contradiction_gate:
        reasons.append("invalid_event_date")
    if not config.time_semantics:
        # Initial pipeline: nearest date, explicitly retaining the old failure mode for comparison.
        candidates = [d for d in dates if d.valid]
        if not candidates:
            selected = None
        else:
            selected = min(candidates, key=lambda d: min(abs(d.start-trigger_start), abs(d.end-trigger_end)))
        if not selected:
            return {"value": None, "precision": "unknown", "role": "relative_or_unknown", "span": None, "text": None}, reasons
        return {"value": selected.value, "precision": selected.precision, "role": date_role(text, selected, event_type, status, trigger_end), "span": selected.span, "text": selected.text}, reasons

    correction = re.search(r"更正为\s*", text[max(left, trigger_start-150):right])
    if correction:
        absolute = max(left, trigger_start-150) + correction.end()
        later = [d for d in dates if d.start >= absolute and d.valid]
        if later:
            selected = later[0]
            return {"value": selected.value, "precision": selected.precision, "role": "decision_date", "span": selected.span, "text": selected.text}, reasons

    # A document with an explicit unresolved-conflict cue may put the competing date
    # in the next sentence; do not artificially narrow the check to one sentence.
    if config.contradiction_gate and re.search(r"未说明何者|未标明|却记载|相互矛盾", text):
        decisive = []
        for d in dates:
            if not d.valid or "发布日期" in text[max(0, d.start-12):d.start]:
                continue
            before = text[max(0, d.start-15):d.start]
            after = text[d.end:min(len(text), d.end+12)]
            if re.search(r"(?:作出|决定于|决定)\s*$", before) or re.match(r"\s*(?:作出|决定|裁定|判决)", after):
                decisive.append(d.value)
        if len(set(decisive)) > 1:
            reasons.append("conflicting_decision_dates")

    # Ranges are retained as ranges rather than silently choosing one endpoint.
    if len(local) >= 2 and event_type == "share_freeze":
        ordered = sorted(local, key=lambda d: d.start)
        if all(d.valid for d in ordered[:2]) and re.search(r"至|到|—|-", text[ordered[0].end:ordered[1].start]):
            return {"value": {"start": ordered[0].value, "end": ordered[1].value}, "precision": "range", "role": "period",
                    "span": [ordered[0].start, ordered[1].end], "text": text[ordered[0].start:ordered[1].end]}, reasons

    candidates = local
    if not candidates and document.get("source_type") in {"administrative_penalty", "judicial_decision", "regulatory_decision"}:
        # Official decision footer, but never a company announcement's board footer.
        candidates = [d for d in dates if d.start >= trigger_end and d.valid and "发布日期" not in text[max(0, d.start-12):d.start]]
    candidates = [d for d in candidates if d.valid and "发布日期" not in text[max(0, d.start-12):d.start]]
    if not candidates:
        relative = relative_time(text, left, right, event_type, status)
        return (relative or {"value": None, "precision": "unknown", "role": "relative_or_unknown", "span": None, "text": None}), reasons

    def score(d):
        before = text[max(0, d.start-25):d.start]
        after = text[d.end:min(len(text), d.end+35)]
        decisive = len(re.findall(r"作出|决定|裁定|判决|立案|受理|恢复|履行|兑付|冻结", before + after))
        receipt = "收到" in after[:25]
        distance = min(abs(d.start-trigger_start), abs(d.end-trigger_end))
        return decisive * 8 - receipt * 3 - min(distance, 500) / 500

    scores = [score(d) for d in candidates]
    selected = candidates[max(range(len(candidates)), key=lambda i: scores[i])]
    if config.contradiction_gate and not correction:
        decisive_values = set()
        for d in candidates:
            if re.search(r"(?:作出|决定于|决定)\s*$", text[max(left, d.start-15):d.start]) or re.match(r"\s*(?:作出|决定|裁定|判决)", text[d.end:min(right, d.end+12)]):
                decisive_values.add(d.value)
        if len(decisive_values) > 1 and not re.search(r"此前|原于|撤销|更正|恢复|受理", text[left:right]):
            reasons.append("conflicting_decision_dates")
    role = date_role(text, selected, event_type, status, trigger_end)
    if not local and document.get("source_type") in {"administrative_penalty", "judicial_decision", "regulatory_decision"}:
        role = "notice_date" if event_type == "administrative_penalty" and status == "advance_notice" else "decision_date"
    return {"value": selected.value, "precision": selected.precision, "role": role, "span": selected.span, "text": selected.text}, reasons


def add_candidate(results, text, document, match, event_type, matched_status, config, mentions):
    trigger_start, trigger_end = match.span()
    first_break = text.find("\n")
    if document.get("origin", "").startswith("synthetic") and first_break >= 0 and trigger_start < first_break:
        return  # synthetic case first line is always a bibliographic title
    if re.match(r"[》】]?的公告", text[trigger_end:trigger_end + 5]):
        return  # a referenced announcement title is not itself a new operative act
    left, right = sentence_bounds(text, trigger_start)
    context = text[left:right]
    if event_type == "litigation" and "破产" in context and match.group() == "受理":
        return
    if event_type == "bankruptcy":
        # The same span can look like application and acceptance; the operative verb decides.
        if matched_status == "bankruptcy_accepted" and not re.search(r"受理|裁定批准", context):
            matched_status = "bankruptcy_applied"
        elif matched_status == "bankruptcy_applied" and re.search(r"受理[^。]*$", context[:trigger_end-left]):
            matched_status = "bankruptcy_accepted"
    if event_type == "judgment" and match.group() in {"判决", "判决如下"} and re.search(r"驳回[^。；\n]{0,50}?(?:诉讼请求|其他请求)", context):
        event_type = "litigation"
        matched_status = "partially_dismissed" if "其他请求" in context and "全部诉讼请求" not in context else "claim_dismissed"
    status = normalize_status(event_type, matched_status, context, match.group(), config)
    decision, reason = scope_decision(document, text, trigger_start, trigger_end, event_type, status, config)
    subjects, binding_error, possible = bind_subject(text, mentions, event_type, status,
                                                      trigger_start, trigger_end, config.role_aware)
    if decision is None and binding_error and config.ambiguity_gate:
        decision, reason = "review", binding_error
    if not subjects and not config.ambiguity_gate and binding_error != "explicit_non_enterprise_target":
        subjects = nearest_mention(mentions, trigger_start, trigger_end)[:1]
        binding_error = None
    if decision is None and not subjects:
        decision, reason = ("suppress", "no_enterprise_target") if binding_error == "explicit_non_enterprise_target" else ("review", binding_error or "subject_not_found")
    if decision == "suppress":
        results.append({"trigger_span": [trigger_start, trigger_end], "trigger_text": match.group(),
                        "decision": "suppress", "review_reasons": [reason], "event_type": event_type,
                        "possible_subjects": possible})
        return
    if not subjects:
        results.append({"trigger_span": [trigger_start, trigger_end], "trigger_text": match.group(),
                        "decision": "review", "review_reasons": [reason or "subject_not_found"],
                        "event_type": event_type, "possible_subjects": possible})
        return
    for subject in subjects:
        time_value, time_reasons = select_time(document, text, trigger_start, trigger_end, event_type, status, config)
        time_value["context_span"] = list(sentence_bounds(text, time_value["span"][0])) if time_value.get("span") else None
        reasons = list(time_reasons)
        if decision == "review":
            reasons.append(reason)
        if binding_error and config.ambiguity_gate:
            reasons.append(binding_error)
        identity = "masked_unique" if subject.masked else ("document_alias" if subject.surface != subject.full else "direct_name")
        publication = normalize_publication_date(document)
        subject_context = sentence_bounds(text, subject.definition_start)
        role_evidence = sorted({tuple(subject_context), (left, right)})
        evidence = [subject.definition_span, subject.span, [trigger_start, trigger_end], [left, right], list(subject_context)]
        if time_value["span"]:
            evidence.append(time_value["span"])
            evidence.append(time_value["context_span"])
        evidence.extend([list(x) for x in role_evidence])
        evidence = sorted({tuple(x) for x in evidence})
        fact = {
            "subject": subject.full,
            "identity_resolution": identity,
            "event_type": event_type,
            "subject_role": ROLE_BY_EVENT.get(event_type, "plaintiff" if status in {"claim_dismissed", "partially_dismissed"} or (status == "filed" and "提起" in context) else "defendant"),
            "role_evidence_spans": [list(x) for x in role_evidence],
            "status": status,
            "revision_type": "corrected" if "更正" in context and event_type == "administrative_penalty" else None,
            "event_time": time_value,
            "publication_date": publication,
            "document_date": document.get("document_date"),
            "source_id": document["id"],
            "as_of": document.get("published_at") or document.get("document_date"),
            "field_evidence": {
                "subject": subject.definition_span,
                "subject_mention": subject.span,
                "trigger": [trigger_start, trigger_end],
                "status": [left, right],
                "event_time": time_value["span"],
                "event_time_context": time_value["context_span"],
                "role": [left, right],
                "publication_date": publication["span"],
            },
            "evidence_spans": [list(x) for x in evidence],
        }
        if config.evidence_gate:
            if not subject.full or not subject.definition_span or not fact["subject_role"]:
                reasons.append("insufficient_field_evidence")
            if time_value["value"] is not None and not time_value["span"]:
                reasons.append("time_without_source_span")
            if identity == "masked_unique" and len({m.full for m in mentions if m.full}) > 1:
                reasons.append("masked_identity_not_unique")
        final_decision = "review" if reasons and (config.evidence_gate or config.contradiction_gate) else (decision or "accept")
        results.append({
            "trigger_span": [trigger_start, trigger_end], "trigger_text": match.group(),
            "decision": final_decision, "review_reasons": sorted(set(x for x in reasons if x)),
            "possible_subjects": possible, "fact": fact,
        })


def deduplicate(candidates, text):
    # Prefer operative/specific candidates on the same trigger, but retain coordinated subjects.
    priority = {"accept": 0, "review": 1, "suppress": 2}
    result = []
    for cand in sorted(candidates, key=lambda c: (c["trigger_span"][0], c["trigger_span"][1], priority[c["decision"]])):
        duplicate = False
        for existing in result:
            same_trigger = cand["trigger_span"] == existing["trigger_span"]
            same_subject = cand.get("fact", {}).get("subject") == existing.get("fact", {}).get("subject")
            existing_type = existing.get("event_type") or existing.get("fact", {}).get("event_type")
            cand_type = cand.get("event_type") or cand.get("fact", {}).get("event_type")
            same_type = cand_type == existing_type
            same_family = same_type or {cand_type, existing_type} == {"judgment", "litigation"}
            if same_trigger and same_subject and same_type:
                duplicate = True
                break
            overlap = overlaps(cand["trigger_span"][0], cand["trigger_span"][1], *existing["trigger_span"])
            if overlap and same_subject and same_family:
                existing_len = existing["trigger_span"][1] - existing["trigger_span"][0]
                cand_len = cand["trigger_span"][1] - cand["trigger_span"][0]
                if existing["decision"] == cand["decision"] and existing.get("fact", {}).get("status") == cand.get("fact", {}).get("status"):
                    duplicate = True
                    def specificity(c):
                        token = c.get("trigger_text", "")
                        if token in {"罚款", "处罚款", "被判", "一审判决"}:
                            return 3
                        if token in {"被处罚", "涉及处罚", "判决", "受理"}:
                            return 1
                        return 2
                    if specificity(cand) > specificity(existing) or (specificity(cand) == specificity(existing) and cand_len > existing_len):
                        existing.update(cand)
                    break
            # Multiple lexical mentions of one operative act in a sentence are one candidate.
            same_sentence = sentence_bounds(text, cand["trigger_span"][0]) == sentence_bounds(text, existing["trigger_span"][0])
            if same_sentence and same_subject and same_family and cand["decision"] == existing["decision"]:
                cf = cand.get("fact")
                ef = existing.get("fact")
                if cf and ef:
                    statuses = {cf["status"], ef["status"]}
                    compatible = len(statuses) == 1
                    if {cand_type, existing_type} == {"judgment", "litigation"} or cand_type == existing_type == "judgment":
                        if "claim_dismissed" in statuses and statuses <= {"claim_dismissed", "first_instance_decided"}:
                            compatible = True
                            ef["status"] = "claim_dismissed"
                            ef["subject_role"] = "plaintiff"
                            ef["field_evidence"]["status"] = (cf if cf["status"] == "claim_dismissed" else ef)["field_evidence"]["status"]
                    if compatible:
                        duplicate = True
                        break
                elif cand["decision"] == "suppress" and same_type:
                    duplicate = True
                    break
        if not duplicate:
            result.append(cand)
    return result


def apply_cross_candidate_checks(candidates, text, config):
    if not config.contradiction_gate:
        return candidates
    groups = {}
    for cand in candidates:
        fact = cand.get("fact")
        if not fact or cand["decision"] == "suppress":
            continue
        groups.setdefault((fact["subject"], fact["event_type"], fact["status"]), []).append(cand)
    for (subject, event_type, status), group in groups.items():
        values = set()
        for candidate in group:
            value = candidate["fact"]["event_time"]["value"]
            if value is not None:
                values.add(json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list)) else value)
        if isinstance(values, set) and len(values) > 1 and event_type in {"investigation", "administrative_penalty"}:
            if status in {"under_investigation", "decided"} and not re.search(r"更正|撤销|另一案|另案|案号.*案号", text):
                for cand in group:
                    cand["decision"] = "review"
                    cand["review_reasons"] = sorted(set(cand["review_reasons"] + ["same_event_key_conflicting_times"]))
        for cand in group:
            if event_type == "judgment" and re.search(r"无需承担|不承担任何责任", text):
                other = re.search(r"被判|承担赔偿责任", text)
                if other:
                    cand["decision"] = "review"
                    cand["review_reasons"] = sorted(set(cand["review_reasons"] + ["unresolved_liability_conflict"]))
    return candidates


def extract(document, config=Config()):
    text = document["text"]
    # Mentions are document-local and passed explicitly, so independent calls are safe.
    mentions, aliases = extract_mentions(text)
    candidates = []
    for event_type, matched_status, pattern in TRIGGER_PATTERNS:
        for match in pattern.finditer(text):
            add_candidate(candidates, text, document, match, event_type, matched_status, config, mentions)
    candidates = deduplicate(candidates, text)
    candidates = apply_cross_candidate_checks(candidates, text, config)
    for i, cand in enumerate(candidates):
        cand["candidate_id"] = f"{document['id']}:{cand['trigger_span'][0]}:{i}"
        cand["extractor_version"] = config.version
    return {
        "document_id": document["id"],
        "extractor_version": config.version,
        "publication_date": normalize_publication_date(document),
        "document_date": document.get("document_date"),
        "candidates": candidates,
        "audit": {
            "text_sha256": __import__("hashlib").sha256(text.encode("utf-8")).hexdigest(),
            "organization_aliases": {k: sorted(v) for k, v in aliases.items()},
            "gold_used": False,
            "probability_confidence": None,
            "confidence_note": "规则门禁与证据完整性不是统计概率，未声称经过校准。",
        },
    }
