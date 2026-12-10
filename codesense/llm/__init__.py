"""LLM adapters.

Implements the `codesense.ql.judge.Judge` port. The dependency runs llm to
ql -- the reverse would break QL's standard-library-only contract.
"""

from codesense.llm.brief import RetrievalBriefExtractor
from codesense.llm.codegen import OPERATOR_SPEC, ScriptGenerator
from codesense.llm.compiler import QueryUnderstanding
from codesense.llm.config import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    INHERIT_THINKING,
    LlmConfig,
    ThinkingStage,
    find_api_key,
    validate_enable_thinking,
)
from codesense.llm.judge import OpenAICompatibleJudge
from codesense.llm.rerank import (
    RerankCandidate,
    RerankOutcome,
    RerankSelection,
    SnippetReranker,
    rerank_response_format,
)
from codesense.llm.schema import (
    BriefConcept,
    BriefTerm,
    ConceptRole,
    EndpointKind,
    IntentKind,
    QueryRelation,
    QueryUnderstandingResult,
    RelationEndpoint,
    RelationKind,
    RetrievalBrief,
    SemanticTerm,
    SemanticUnit,
    TargetKind,
    TermSource,
    query_understanding_response_format,
    retrieval_brief_response_format,
)
from codesense.llm.usage import (
    TokenUsageRecord,
    UsageTracker,
    effective_token_count,
    extract_token_usage,
    normalize_anthropic_usage,
    normalize_openai_usage,
    record_active_openai_usage,
    track_usage,
    zero_token_usage,
)

__all__ = [
    "INHERIT_THINKING",
    "ThinkingStage",
    "validate_enable_thinking",
    "TokenUsageRecord",
    "UsageTracker",
    "effective_token_count",
    "extract_token_usage",
    "normalize_anthropic_usage",
    "normalize_openai_usage",
    "record_active_openai_usage",
    "track_usage",
    "zero_token_usage",
    "BriefConcept",
    "BriefTerm",
    "ConceptRole",
    "IntentKind",
    "RetrievalBrief",
    "RetrievalBriefExtractor",
    "retrieval_brief_response_format",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "EndpointKind",
    "LlmConfig",
    "OpenAICompatibleJudge",
    "OPERATOR_SPEC",
    "RerankCandidate",
    "RerankOutcome",
    "RerankSelection",
    "SnippetReranker",
    "rerank_response_format",
    "QueryRelation",
    "QueryUnderstanding",
    "QueryUnderstandingResult",
    "RelationEndpoint",
    "RelationKind",
    "ScriptGenerator",
    "SemanticTerm",
    "SemanticUnit",
    "TargetKind",
    "TermSource",
    "find_api_key",
    "query_understanding_response_format",
]
