"""中文风险文书的事实抽取与证据校验。

移植自方舟众测 45618 的实际产物（Expert-Task:
`tasks/Ark-Coding/BizAtlas-Evidence/models/talus/solution/bizatlas_evidence_research`），
保留规则抽取内核与证据契约，去掉研究用的数据集与评测脚手架。

边界：这是可解释的有限状态规则实现，不调用外部模型、不推断缺失的主体与时间；
输出的每条事实都带原文偏移，可逐字核对。
"""

from bizatlas.facts.events import RiskFact, extract_facts, extract_with_audit
from bizatlas.facts.extractor import Config
from bizatlas.facts.validation import validate_candidate, validate_document

__all__ = [
    "Config",
    "RiskFact",
    "extract_facts",
    "extract_with_audit",
    "validate_candidate",
    "validate_document",
]
