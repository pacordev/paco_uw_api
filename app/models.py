"""Pydantic response shapes for the read endpoints - gives FastAPI its request
validation, response filtering, and the /docs page for free.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, model_validator

Strategy = Literal["full", "short_circuit"]
Outcome = Literal["accept", "increase_premium", "refer_to_insurer", "decline"]
# how a product asks its questions: everything at once (the original behavior) or one at a
# time, where each answer has to match expected_answer to unlock the next (sql/phase9)
FlowMode = Literal["all_at_once", "sequential"]
# where a sequential quote is at: still going, got to the end, or a gate stopped it
FlowStatus = Literal["in_progress", "complete", "stopped"]
# 'gate' only ever shows up in responses - callers can't ask for it, it's recorded
# automatically when a failed gate stops a quote
RecordedStrategy = Literal["full", "short_circuit", "gate"]
# matches uw_question.answer_type's implicit contract (see sql/phase5_hardening.sql's
# quote_answer_validate trigger) and uw_rule_condition.operator (see
# sql/phase3_rules_engine.sql) - neither is a DB-level CHECK constraint, so this Literal
# is the only thing stopping a typo'd value from reaching either table.
AnswerType = Literal["boolean", "number", "text", "enum"]
Operator = Literal["=", "<>", ">", ">=", "<", "<="]


class ErrorOut(BaseModel):
    # every error response on this API looks like this - registered in app/main.py as the
    # documented 422 shape so /docs stops advertising FastAPI's default HTTPValidationError
    # (a list under detail), which app/main.py's RequestValidationError handler no longer sends
    detail: str


class ProductOut(BaseModel):
    code: str
    name: str
    description: str | None = None
    flow_mode: FlowMode = "all_at_once"


class QuestionOut(BaseModel):
    question_code: str
    text: str
    answer_type: str
    enum_options: list[str] | None = None
    sequence: int
    is_mandatory: bool


class AdminQuestionOut(QuestionOut):
    # what an admin sees on top of the applicant view: the gate settings. Only ever sent
    # when a valid X-Admin-Key came with the request - expected_answer is the answer key.
    expected_answer: str | None = None
    on_fail_outcome: Outcome


class QuoteCreate(BaseModel):
    product_code: str


class QuoteOut(BaseModel):
    quote_id: int
    access_token: str


class AnswerIn(BaseModel):
    question_code: str
    answer_text: str


class AnswersIn(BaseModel):
    answers: list[AnswerIn]


class AnswerOut(BaseModel):
    question_code: str
    answer_text: str


class AnswersSubmitOut(BaseModel):
    quote_id: int
    answers: list[AnswerOut]
    # the three below are only filled in for sequential products, they stay null for
    # all_at_once ones so the old response shape doesn't change for anybody
    status: FlowStatus | None = None
    next_question: QuestionOut | None = None
    # set when status is 'stopped' - what the failed gate decided
    outcome: Outcome | None = None


class EvaluateIn(BaseModel):
    strategy: Strategy


class TriggerOut(BaseModel):
    # which rule decided the outcome, and which answer(s) drove it - from
    # sql/phase8_evaluation_trigger.sql's uw_evaluation_trigger(), not stored anywhere
    # (quote_evaluation itself is untouched), just computed alongside the outcome
    rule_name: str
    question_codes: list[str]
    stopped_early: bool


class EvaluateOut(BaseModel):
    quote_id: int
    strategy: RecordedStrategy
    outcome: Outcome
    evaluated_at: datetime
    # None when the outcome is the 'accept' default with nothing matched - no rule to
    # point to
    trigger: TriggerOut | None = None


class ProductCreate(BaseModel):
    code: str
    name: str
    description: str | None = None
    flow_mode: FlowMode = "all_at_once"


class QuestionCreate(BaseModel):
    question_code: str
    text: str
    answer_type: AnswerType
    enum_options: list[str] | None = None
    sequence: int
    is_mandatory: bool = True
    expected_answer: str | None = None
    # what the quote ends up as if the applicant fails this question's gate (sequential
    # products only, and only matters when expected_answer is set)
    on_fail_outcome: Outcome = "decline"

    @model_validator(mode="after")
    def _enum_needs_options(self) -> "QuestionCreate":
        if self.answer_type == "enum" and not self.enum_options:
            raise ValueError("enum_options is required when answer_type is 'enum'")
        return self


class RuleConditionIn(BaseModel):
    question_code: str
    operator: Operator
    value: str


class RuleCreate(BaseModel):
    name: str
    priority: int = 1
    outcome: Outcome
    stop_evaluation: bool = False
    conditions: list[RuleConditionIn]

    @model_validator(mode="after")
    def _needs_a_condition(self) -> "RuleCreate":
        if not self.conditions:
            raise ValueError("a rule needs at least one condition")
        return self


class RuleOut(BaseModel):
    id: int
    product_code: str
    name: str
    priority: int
    outcome: Outcome
    stop_evaluation: bool
    conditions: list[RuleConditionIn]
