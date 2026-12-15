"""Admin endpoints for building and reading back the product catalog: products, their
questions, and their rules. Building is the "new product/rule = data change, not a code
change" path from a UI instead of hand-writing a SQL seed file - same tables, same
constraints, just via HTTP.

Unlike the rest of this API (public, unauthenticated, applicant-facing - see app/quotes.py's
X-Quote-Token model), these endpoints mutate the shared catalog every applicant reads from,
so anyone who could call them could deface the product list. There's exactly one admin (you),
not one caller per resource, so a single static key is enough - no need for the per-row
ownership model the quote endpoints use.

Every route also carries a per-IP @limiter.limit("20/minute") (see app/limiter.py) tighter
than the app-wide 60/minute default - the admin key is a static shared secret with no
lockout, so the rate limit is what actually keeps guessing it expensive. Each route takes
`request`/`response` params for the same reason app/quotes.py's POST routes do: slowapi
needs a real Request to key the limiter off, and a real Response to attach
X-RateLimit-*/Retry-After headers to, since these endpoints return Pydantic models rather
than a Response for FastAPI's response_model to serialize.
"""

import os
import secrets

import asyncpg
from fastapi import APIRouter, Header, HTTPException, Request, Response

from app import db
from app.limiter import limiter
from app.models import (
    AdminQuestionOut,
    ProductCreate,
    ProductOut,
    QuestionCreate,
    RuleConditionIn,
    RuleCreate,
    RuleOut,
)

router = APIRouter()


def _require_admin(x_admin_key: str = Header(..., alias="X-Admin-Key")) -> None:
    # os.environ[...], not .get() with a fallback - a missing ADMIN_API_KEY should fail
    # loudly (500) rather than silently compare against "" and let an empty header through.
    # compare_digest instead of != - a plain string comparison short-circuits on the first
    # mismatched byte, which leaks (very slightly, but measurably over enough requests) how
    # many leading characters of a guess were correct.
    if not secrets.compare_digest(x_admin_key, os.environ["ADMIN_API_KEY"]):
        raise HTTPException(status_code=401, detail="Invalid admin key")


async def _question_ids_for(pool: asyncpg.Pool, conditions: list[RuleConditionIn]) -> dict[str, int]:
    # resolve question_code -> question_id up front, same reasoning as
    # app/quotes.py's submit_answers: a bad code should fail clearly, not as an opaque
    # FK violation mid-transaction. Shared by add + update rule.
    codes = [c.question_code for c in conditions]
    rows = await pool.fetch("SELECT id, code FROM uw_question WHERE code = ANY($1::text[])", codes)
    question_id_by_code = {row["code"]: row["id"] for row in rows}
    missing = sorted(set(codes) - question_id_by_code.keys())
    if missing:
        raise HTTPException(status_code=404, detail=f"Unknown question_code(s): {missing}")
    return question_id_by_code


@router.post("/products", response_model=ProductOut, status_code=201)
@limiter.limit("20/minute")
async def create_product(
    request: Request,
    response: Response,
    body: ProductCreate,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> ProductOut:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    try:
        row = await pool.fetchrow(
            "INSERT INTO insurance_product (code, name, description, flow_mode) "
            "VALUES ($1, $2, $3, $4) RETURNING code, name, description, flow_mode",
            body.code,
            body.name,
            body.description,
            body.flow_mode,
        )
    except asyncpg.exceptions.UniqueViolationError as exc:
        raise HTTPException(status_code=409, detail=f"Product code already exists: {body.code}") from exc

    return ProductOut(**dict(row))


@router.post("/products/{code}/questions", response_model=AdminQuestionOut, status_code=201)
@limiter.limit("20/minute")
async def add_product_question(
    request: Request,
    response: Response,
    code: str,
    body: QuestionCreate,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> AdminQuestionOut:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    product = await pool.fetchrow("SELECT id FROM insurance_product WHERE code = $1", code)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    async with pool.acquire() as conn:
        async with conn.transaction():
            # uw_question is a shared pool across products (see sql/phase1_core_schema.sql) -
            # if question_code already exists, reuse it as-is rather than erroring, so the
            # same question can be linked into more than one product. The provided
            # text/answer_type/enum_options only take effect the first time a code is used.
            question = await conn.fetchrow(
                """
                INSERT INTO uw_question (code, text, answer_type, enum_options)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (code) DO NOTHING
                RETURNING id
                """,
                body.question_code,
                body.text,
                body.answer_type,
                body.enum_options,
            )
            if question is None:
                question = await conn.fetchrow(
                    "SELECT id FROM uw_question WHERE code = $1", body.question_code
                )

            try:
                await conn.execute(
                    """
                    INSERT INTO product_question
                        (product_id, question_id, sequence, is_mandatory, expected_answer,
                         on_fail_outcome)
                    VALUES ($1, $2, $3, $4, $5, $6::uw_outcome)
                    """,
                    product["id"],
                    question["id"],
                    body.sequence,
                    body.is_mandatory,
                    body.expected_answer,
                    body.on_fail_outcome,
                )
            except asyncpg.exceptions.UniqueViolationError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=f"Question {body.question_code} or sequence {body.sequence} "
                    f"already used on product {code}",
                ) from exc

    return AdminQuestionOut(
        question_code=body.question_code,
        text=body.text,
        answer_type=body.answer_type,
        enum_options=body.enum_options,
        sequence=body.sequence,
        is_mandatory=body.is_mandatory,
        expected_answer=body.expected_answer,
        on_fail_outcome=body.on_fail_outcome,
    )


@router.post("/products/{code}/rules", response_model=RuleOut, status_code=201)
@limiter.limit("20/minute")
async def add_product_rule(
    request: Request,
    response: Response,
    code: str,
    body: RuleCreate,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> RuleOut:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    product = await pool.fetchrow("SELECT id FROM insurance_product WHERE code = $1", code)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    question_id_by_code = await _question_ids_for(pool, body.conditions)

    async with pool.acquire() as conn:
        async with conn.transaction():
            rule = await conn.fetchrow(
                """
                INSERT INTO uw_rule (product_id, name, priority, outcome, stop_evaluation)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                product["id"],
                body.name,
                body.priority,
                body.outcome,
                body.stop_evaluation,
            )
            for condition in body.conditions:
                await conn.execute(
                    """
                    INSERT INTO uw_rule_condition (rule_id, question_id, operator, value)
                    VALUES ($1, $2, $3, $4)
                    """,
                    rule["id"],
                    question_id_by_code[condition.question_code],
                    condition.operator,
                    condition.value,
                )

    return RuleOut(
        id=rule["id"],
        product_code=code,
        name=body.name,
        priority=body.priority,
        outcome=body.outcome,
        stop_evaluation=body.stop_evaluation,
        conditions=[RuleConditionIn(**c.model_dump()) for c in body.conditions],
    )


# Admin-only, not on app/products.py's public router, for the same reason
# product_question.expected_answer is never returned there: a rule's conditions are the
# exact thresholds that decide an outcome (e.g. "BMI > 32 -> decline"), so handing them to
# an applicant is effectively handing them the answer key.
@router.get("/products/{code}/rules", response_model=list[RuleOut])
@limiter.limit("20/minute")
async def list_product_rules(
    request: Request,
    response: Response,
    code: str,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> list[RuleOut]:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    product = await pool.fetchrow("SELECT id FROM insurance_product WHERE code = $1", code)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    rules = await pool.fetch(
        "SELECT id, name, priority, outcome, stop_evaluation FROM uw_rule "
        "WHERE product_id = $1 ORDER BY id",
        product["id"],
    )
    conditions = await pool.fetch(
        """
        SELECT rc.rule_id, q.code AS question_code, rc.operator, rc.value
        FROM uw_rule_condition rc
        JOIN uw_question q ON q.id = rc.question_id
        WHERE rc.rule_id = ANY($1::int[])
        ORDER BY rc.id
        """,
        [r["id"] for r in rules],
    )
    conditions_by_rule: dict[int, list[RuleConditionIn]] = {r["id"]: [] for r in rules}
    for c in conditions:
        conditions_by_rule[c["rule_id"]].append(
            RuleConditionIn(question_code=c["question_code"], operator=c["operator"], value=c["value"])
        )

    return [
        RuleOut(
            id=r["id"],
            product_code=code,
            name=r["name"],
            priority=r["priority"],
            outcome=r["outcome"],
            stop_evaluation=r["stop_evaluation"],
            conditions=conditions_by_rule[r["id"]],
        )
        for r in rules
    ]


# In-place edit: same rule id, new name/priority/outcome/stop flag, and the conditions are
# swapped wholesale (old ones deleted, new ones inserted) instead of diffed - much simpler,
# and it all happens in one transaction so a failure part-way leaves the old rule untouched.
# Note: nothing stores which rule decided a past evaluation (quote_evaluation only keeps the
# outcome), so old results keep their outcome but the "which rule" detail is always worked
# out live from the rules as they are now.
@router.put("/products/{code}/rules/{rule_id}", response_model=RuleOut)
@limiter.limit("20/minute")
async def update_product_rule(
    request: Request,
    response: Response,
    code: str,
    rule_id: int,
    body: RuleCreate,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> RuleOut:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    product = await pool.fetchrow("SELECT id FROM insurance_product WHERE code = $1", code)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    question_id_by_code = await _question_ids_for(pool, body.conditions)

    async with pool.acquire() as conn:
        async with conn.transaction():
            # product_id in the WHERE so a rule can only be edited through its own product
            updated = await conn.fetchrow(
                """
                UPDATE uw_rule
                SET name = $3, priority = $4, outcome = $5, stop_evaluation = $6
                WHERE id = $1 AND product_id = $2
                RETURNING id
                """,
                rule_id,
                product["id"],
                body.name,
                body.priority,
                body.outcome,
                body.stop_evaluation,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Unknown rule id {rule_id} on product {code}")

            await conn.execute("DELETE FROM uw_rule_condition WHERE rule_id = $1", rule_id)
            for condition in body.conditions:
                await conn.execute(
                    """
                    INSERT INTO uw_rule_condition (rule_id, question_id, operator, value)
                    VALUES ($1, $2, $3, $4)
                    """,
                    rule_id,
                    question_id_by_code[condition.question_code],
                    condition.operator,
                    condition.value,
                )

    return RuleOut(
        id=rule_id,
        product_code=code,
        name=body.name,
        priority=body.priority,
        outcome=body.outcome,
        stop_evaluation=body.stop_evaluation,
        conditions=[RuleConditionIn(**c.model_dump()) for c in body.conditions],
    )


# The rule's conditions go with it (uw_rule_condition.rule_id is ON DELETE CASCADE) and
# nothing else points at uw_rule, so past quotes/evaluations are untouched.
@router.delete("/products/{code}/rules/{rule_id}", status_code=204)
@limiter.limit("20/minute")
async def delete_product_rule(
    request: Request,
    response: Response,
    code: str,
    rule_id: int,
    x_admin_key: str = Header(..., alias="X-Admin-Key"),
) -> None:
    _require_admin(x_admin_key)
    pool = db.get_pool()

    product = await pool.fetchrow("SELECT id FROM insurance_product WHERE code = $1", code)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    deleted = await pool.fetchrow(
        "DELETE FROM uw_rule WHERE id = $1 AND product_id = $2 RETURNING id", rule_id, product["id"]
    )
    if deleted is None:
        raise HTTPException(status_code=404, detail=f"Unknown rule id {rule_id} on product {code}")
