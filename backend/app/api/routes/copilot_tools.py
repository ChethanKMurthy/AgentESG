"""Tool definitions and executors for the Verdant copilot agent.

Each tool wraps an existing backend engine so Claude can decide which
to call based on the user's question.
"""
from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.data_agent import _company_to_dict, _metric_to_dict
from app.analytics.benchmark import BenchmarkService
from app.models.company import Company
from app.models.esg_metrics import ESGMetric
from app.rag import get_rag_service
from app.roadmap.gap_analysis import analyze_gaps
from app.roadmap.generator import generate_roadmap
from app.rule_engine import RuleEvaluator

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "evaluate_rules",
        "description": (
            "Run the CSRD/ESRS rule engine against a company's ESG metrics. "
            "Returns all triggered rule findings with severity, category, message, "
            "and regulatory citations. Use this when the user asks about compliance "
            "gaps, rule violations, or what a company needs to fix."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "company_id": {
                    "type": "integer",
                    "description": "The company ID to evaluate rules for.",
                },
            },
            "required": ["company_id"],
        },
    },
    {
        "name": "benchmark_peers",
        "description": (
            "Compare a company's ESG metrics against sector peers using percentile "
            "math. Returns per-metric percentile ranks, leader/laggard status, and "
            "delta vs median. Use this when the user asks about peer comparison, "
            "how a company ranks, or sector benchmarks."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "company_id": {
                    "type": "integer",
                    "description": "The company ID to benchmark.",
                },
                "peer_scope": {
                    "type": "string",
                    "enum": ["sector", "industry", "country", "sector_country"],
                    "description": "How to define the peer group. Default: sector.",
                },
            },
            "required": ["company_id"],
        },
    },
    {
        "name": "retrieve_context",
        "description": (
            "Search the regulatory corpus (CSRD, ESRS, ESG frameworks) using hybrid "
            "dense+sparse retrieval with reciprocal rank fusion and MMR reranking. "
            "Returns cited chunks from regulatory documents. Use this when the user "
            "asks about regulations, standards, requirements, or needs grounding text."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query for regulatory documents.",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Number of chunks to retrieve (default 5, max 15).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "generate_roadmap",
        "description": (
            "Generate a prioritized remediation roadmap for a company based on rule "
            "findings and peer benchmark gaps. Returns items with severity, horizon, "
            "recommended actions, KPIs, and citations. Use this when the user asks "
            "for a plan, roadmap, next steps, or how to close gaps."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "company_id": {
                    "type": "integer",
                    "description": "The company ID to generate a roadmap for.",
                },
                "horizon_months": {
                    "type": "integer",
                    "description": "Planning horizon in months (default 12).",
                },
            },
            "required": ["company_id"],
        },
    },
]


async def _load_company_and_metrics(
    db: AsyncSession, company_id: int
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    company = await db.get(Company, company_id)
    if company is None:
        return None, None
    stmt = (
        select(ESGMetric)
        .where(ESGMetric.company_id == company_id)
        .order_by(ESGMetric.year.desc())
        .limit(1)
    )
    metric_row = (await db.execute(stmt)).scalars().first()
    return (
        _company_to_dict(company),
        _metric_to_dict(metric_row) if metric_row else None,
    )


async def execute_tool(
    tool_name: str,
    tool_input: Dict[str, Any],
    db: AsyncSession,
) -> str:
    if tool_name == "evaluate_rules":
        company_id = tool_input["company_id"]
        company_dict, metric_dict = await _load_company_and_metrics(db, company_id)
        if company_dict is None:
            return json.dumps({"error": f"Company {company_id} not found"})
        results = RuleEvaluator().evaluate(company_dict, metric_dict)
        triggered = [asdict(r) for r in results if r.triggered]
        summary = RuleEvaluator.summarize(results)
        return json.dumps(
            {"triggered_count": summary["triggered"], "total_rules": summary["total"], "findings": triggered},
            default=str,
        )

    if tool_name == "benchmark_peers":
        company_id = tool_input["company_id"]
        peer_scope = tool_input.get("peer_scope", "sector")
        service = BenchmarkService(db)
        result = await service.compare(company_id, peer_scope=peer_scope)
        benchmarks = {}
        for k, v in result.benchmarks.items():
            benchmarks[k] = {
                "value": v.value,
                "percentile_rank": v.percentile_rank,
                "delta_vs_median": v.delta_vs_median,
                "status": v.status,
                "peer_median": v.peer_stats.get("median"),
            }
        return json.dumps(
            {
                "company_id": result.company_id,
                "peer_scope": result.peer_scope,
                "peer_count": result.peer_count,
                "composite_score": result.composite_score,
                "composite_percentile_rank": result.composite_percentile_rank,
                "benchmarks": benchmarks,
            },
            default=str,
        )

    if tool_name == "retrieve_context":
        query = tool_input["query"]
        top_k = min(tool_input.get("top_k", 5), 15)
        rag = get_rag_service()
        hits = await rag.query(query, top_k=top_k, rerank=True)
        chunks = []
        for i, h in enumerate(hits):
            chunks.append({
                "index": i + 1,
                "source": h.chunk.source,
                "score": round(float(h.score), 4),
                "text": h.chunk.text[:600],
            })
        return json.dumps({"retrieved": len(chunks), "chunks": chunks}, default=str)

    if tool_name == "generate_roadmap":
        company_id = tool_input["company_id"]
        horizon_months = tool_input.get("horizon_months", 12)
        company_dict, metric_dict = await _load_company_and_metrics(db, company_id)
        if company_dict is None:
            return json.dumps({"error": f"Company {company_id} not found"})
        rules = RuleEvaluator().evaluate(company_dict, metric_dict)
        rule_dicts = [asdict(r) for r in rules]
        service = BenchmarkService(db)
        benchmark = await service.compare(company_id)
        gaps = analyze_gaps(rule_dicts, metric_dict, benchmark)
        items = generate_roadmap(gaps, horizon_months=horizon_months)
        return json.dumps(
            {
                "gaps": len(gaps),
                "items": [
                    {
                        "title": it.title,
                        "severity": it.severity,
                        "priority": it.priority,
                        "horizon": it.horizon,
                        "actions": it.actions[:3],
                        "category": it.category,
                    }
                    for it in items[:10]
                ],
            },
            default=str,
        )

    return json.dumps({"error": f"Unknown tool: {tool_name}"})
