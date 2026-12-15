"""Read-only endpoints for products and their questions.

`expected_answer` is deliberately never selected here - leaking it to a public,
applicant-facing client would hand them the answer key.
"""

from fastapi import APIRouter, Header, HTTPException, Request, Response

from app import db
from app.admin import _require_admin
from app.limiter import limiter
from app.models import AdminQuestionOut, ProductOut, QuestionOut

router = APIRouter()


@router.get("/products", response_model=list[ProductOut])
async def list_products() -> list[ProductOut]:
    pool = db.get_pool()
    rows = await pool.fetch("SELECT code, name, description, flow_mode FROM insurance_product ORDER BY code")
    return [ProductOut(**row) for row in rows]


# AdminQuestionOut first: a valid admin key gets the gate fields too, everyone else gets
# plain QuestionOut objects, which don't match it (no on_fail_outcome) and so never carry them
@router.get("/products/{code}/questions", response_model=list[AdminQuestionOut | QuestionOut])
# same ceiling as the admin endpoints (20/minute, see app/admin.py) instead of the app-wide
# 60/minute: this route also takes an optional X-Admin-Key, so it's another place someone
# could try guessing the key, and it shouldn't be an easier one. An applicant loads this
# once per product they pick, so 20/minute is plenty.
@limiter.limit("20/minute")
async def list_product_questions(
    request: Request,
    response: Response,
    code: str,
    x_admin_key: str | None = Header(None, alias="X-Admin-Key"),
) -> list[AdminQuestionOut] | list[QuestionOut]:
    pool = db.get_pool()
    # the header is optional here - applicants never send it. If it IS sent it has to be
    # right (401 otherwise), and then sequential products show their whole question list
    # instead of just the first one, so the admin screens can see everything.
    is_admin = x_admin_key is not None
    if is_admin:
        _require_admin(x_admin_key)

    product = await pool.fetchrow(
        "SELECT id, flow_mode FROM insurance_product WHERE code = $1", code
    )
    if product is None:
        raise HTTPException(status_code=404, detail=f"Unknown product code: {code}")

    # gate columns are only selected for admins - the public query never touches them
    gate_columns = ", pq.expected_answer, pq.on_fail_outcome" if is_admin else ""
    rows = await pool.fetch(
        f"""
        SELECT q.code AS question_code, q.text, q.answer_type, q.enum_options,
               pq.sequence, pq.is_mandatory{gate_columns}
        FROM product_question pq
        JOIN uw_question q ON q.id = pq.question_id
        WHERE pq.product_id = $1
        ORDER BY pq.sequence
        """,
        product["id"],
    )
    # sequential products only hand out the first question here - the rest get revealed
    # one at a time through the answers response, so the full list never leaks the flow
    if product["flow_mode"] == "sequential" and not is_admin:
        rows = rows[:1]
    if is_admin:
        return [AdminQuestionOut(**row) for row in rows]
    return [QuestionOut(**row) for row in rows]
