"""Strict schemas for all model-generated structured output."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class IssueRelevance(StrictModel):
    fit: float = Field(ge=0, le=10)
    feasible: bool
    reason: str = Field(max_length=500)


class SearchKeywords(StrictModel):
    keywords: list[str] = Field(min_length=1, max_length=10)


class FileSelection(StrictModel):
    files: list[str] = Field(min_length=1, max_length=4)


class PatchEdit(StrictModel):
    path: str = Field(min_length=1, max_length=500)
    search: str = Field(min_length=1, max_length=20000)
    replace: str = Field(max_length=20000)


class NewFile(StrictModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=100000)


class PatchProposal(StrictModel):
    reasoning: str = Field(default="", max_length=2000)
    edits: list[PatchEdit] = Field(default_factory=list, max_length=20)
    new_files: list[NewFile] = Field(default_factory=list, max_length=20)
    pr_title: str = Field(default="Fix issue", min_length=1, max_length=71)
    summary: str = Field(default="", max_length=2000)
    give_up_reason: str = Field(default="", max_length=1000)


class ReviewDecision(StrictModel):
    action: Literal["fix", "reply", "ignore"]
    reply: str = Field(default="", max_length=2000)


class PatchFinding(StrictModel):
    severity: Literal["blocker", "major", "minor", "info"]
    finding: str = Field(min_length=1, max_length=1000)
    path: str = Field(default="", max_length=500)


class PatchReview(StrictModel):
    approved: bool
    confidence: float = Field(ge=0, le=1)
    findings: list[PatchFinding] = Field(default_factory=list, max_length=10)
