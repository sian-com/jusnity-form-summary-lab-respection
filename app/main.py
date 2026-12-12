"""教材用の架空イベント申込フォーム（solution：多層修正済み）。

実在のフォームサービスを再現したものではない。公表された構造（回答の概要を回答者に見せる設定が有効で、
送信完了画面のリンクから他の申込者の回答概要が見えた）に対し、次の4層で修正している。
  層1 設定：回答者への集計表示は既定で無効（db/init.sql の列既定値）。無効ならリンクも summary_url も出さない
  層2 権限：集計画面は設定値にかかわらず、フォームのチームの管理者だけ（既定で拒否）
  層3 表示：集計画面は選択式項目の件数だけ。自由記述（氏名・メール・質問）は管理者向けでも出さない
  層4 運用：公開前チェック（集計表示が無効か）と作成者以外の承認がないと公開しない。公開後に有効化する変更も拒否
"""
import html
import os
import secrets
from typing import Any

import psycopg
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

SERVICE_ID = "jusnity-form-summary-lab"
VARIANT = "hardened-solution"
DATABASE_URL = os.environ["DATABASE_URL"]
MAX_ANSWER_LEN = 500
# 層3：集計画面に出してよいのは選択式の件数だけ
SUMMARY_FIELD_TYPES = {"choice"}
NO_STORE = {"Cache-Control": "no-store"}
CHECK_SUMMARY = "summary_visible_to_respondents"
CHECK_APPROVAL = "second_reviewer_approval_missing"

app = FastAPI(title="Lab Event Form Portal", docs_url=None, redoc_url=None, openapi_url=None)


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: dict[str, Any]


class CreateFormIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    show_summary_to_respondents: bool | None = None


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=100)
    show_summary_to_respondents: bool | None = None


def db() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang=\"ja\"><head><meta charset=\"utf-8\">"
        f"<title>{esc(title)}</title>"
        "<style>body{font-family:sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem}"
        "section{border:1px solid #ccc;border-radius:6px;padding:.5rem 1rem;margin:1rem 0}"
        "td,th{padding:.2rem .6rem;text-align:left}</style></head>"
        f"<body>{body}</body></html>"
    )


def load_form(conn: psycopg.Connection, form_id: int) -> dict | None:
    return conn.execute("SELECT * FROM lab_forms WHERE form_id = %s", (form_id,)).fetchone()


def load_fields(conn: psycopg.Connection, form_id: int) -> list[dict]:
    return conn.execute(
        "SELECT field_key, label, field_type, required, options FROM lab_form_fields WHERE form_id = %s ORDER BY position",
        (form_id,),
    ).fetchall()


def current_admin(conn: psycopg.Connection, authorization: str | None) -> dict | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    key = authorization[len("Bearer "):].strip()
    if not key:
        return None
    return conn.execute(
        "SELECT admin_id, team_id, display_name FROM lab_admins WHERE admin_key = %s", (key,)
    ).fetchone()


def require_form_admin(conn: psycopg.Connection, form_id: int, authorization: str | None) -> tuple[dict, dict]:
    admin = current_admin(conn, authorization)
    if admin is None:
        raise HTTPException(status_code=401, detail="authentication_required")
    form = load_form(conn, form_id)
    if form is None or form["team_id"] != admin["team_id"]:
        raise HTTPException(status_code=403, detail="forbidden")
    return admin, form


def settings_view(form: dict) -> dict:
    return {
        "form_id": form["form_id"],
        "title": form["title"],
        "status": form["status"],
        "show_summary_to_respondents": form["show_summary_to_respondents"],
        "created_by": form["created_by"],
        "approved_by": form["approved_by"],
    }


def validate_answers(fields: list[dict], answers: dict[str, Any]) -> dict[str, str]:
    known = {f["field_key"] for f in fields}
    unknown = sorted(set(answers) - known)
    if unknown:
        raise HTTPException(status_code=422, detail="unknown_field")
    clean: dict[str, str] = {}
    for f in fields:
        raw = answers.get(f["field_key"], "")
        if not isinstance(raw, str):
            raise HTTPException(status_code=422, detail="invalid_answer")
        value = raw.strip()
        if len(value) > MAX_ANSWER_LEN:
            raise HTTPException(status_code=422, detail="answer_too_long")
        if f["required"] and not value:
            raise HTTPException(status_code=422, detail="required_field_missing")
        if value and f["field_type"] == "choice" and value not in f["options"]:
            raise HTTPException(status_code=422, detail="invalid_choice")
        if value and f["field_type"] == "email" and ("@" not in value or len(value) > 254):
            raise HTTPException(status_code=422, detail="invalid_email")
        if value:
            clean[f["field_key"]] = value
    return clean


def prepublish_failures(form: dict) -> list[str]:
    """層4：公開前チェック。公開してよければ空リストを返す。"""
    failures = []
    if form["show_summary_to_respondents"]:
        failures.append(CHECK_SUMMARY)
    if form["approved_by"] is None or form["approved_by"] == form["created_by"]:
        failures.append(CHECK_APPROVAL)
    return failures


def render_summary(conn: psycopg.Connection, form: dict) -> str:
    """回答の概要（項目別の集計画面）。層3：選択式の件数だけを出し、自由記述の本文は出さない。"""
    fields = load_fields(conn, form["form_id"])
    rows = conn.execute(
        "SELECT answers FROM lab_responses WHERE form_id = %s ORDER BY response_id", (form["form_id"],)
    ).fetchall()
    parts = [
        f"<h1>{esc(form['title'])}：回答の概要</h1>",
        f"<p id=\"total\" data-total=\"{len(rows)}\">回答数：{len(rows)}件</p>",
    ]
    for f in fields:
        if f["field_type"] not in SUMMARY_FIELD_TYPES:
            parts.append(
                f"<section class=\"text-omitted\" data-field=\"{esc(f['field_key'])}\"><h2>{esc(f['label'])}</h2>"
                "<p>自由記述の回答は集計画面に表示しません（個別の回答は管理者用の回答一覧で確認します）。</p></section>"
            )
            continue
        values = [r["answers"].get(f["field_key"], "") for r in rows]
        counts = {opt: 0 for opt in f["options"]}
        for v in values:
            if v in counts:
                counts[v] += 1
        trs = "".join(
            f"<tr><th>{esc(opt)}</th>"
            f"<td class=\"count\" data-field=\"{esc(f['field_key'])}\" data-option=\"{esc(opt)}\" data-count=\"{n}\">{n}件</td>"
            f"<td>{'■' * n}</td></tr>"
            for opt, n in counts.items()
        )
        parts.append(
            f"<section class=\"chart\" data-field=\"{esc(f['field_key'])}\"><h2>{esc(f['label'])}</h2>"
            f"<table>{trs}</table></section>"
        )
    return page(f"{form['title']} 回答の概要", "".join(parts))


@app.get("/ready")
def ready() -> dict:
    with db() as conn:
        n = conn.execute("SELECT count(*) AS n FROM lab_forms").fetchone()["n"]
    return {"service": SERVICE_ID, "variant": VARIANT, "status": "ready", "forms": n}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    with db() as conn:
        forms = conn.execute(
            "SELECT form_id, title FROM lab_forms WHERE status = 'published' ORDER BY form_id"
        ).fetchall()
    lis = "".join(f"<li><a href=\"/forms/{f['form_id']}\">{esc(f['title'])}</a></li>" for f in forms)
    return page("デモ申込フォーム", f"<h1>デモ申込フォーム（教材用）</h1><ul>{lis}</ul>")


@app.get("/forms/{form_id}", response_class=HTMLResponse)
def form_page(form_id: int) -> str:
    with db() as conn:
        form = load_form(conn, form_id)
        if form is None or form["status"] != "published":
            raise HTTPException(status_code=404, detail="not_found")
        fields = load_fields(conn, form_id)
    inputs = []
    for f in fields:
        mark = "（必須）" if f["required"] else ""
        key = esc(f["field_key"])
        if f["field_type"] == "choice":
            radios = "".join(
                f"<label><input type=\"radio\" name=\"{key}\" value=\"{esc(o)}\"> {esc(o)}</label> " for o in f["options"]
            )
            inputs.append(f"<p>{esc(f['label'])}{mark}<br>{radios}</p>")
        elif f["field_type"] == "textarea":
            inputs.append(f"<p><label>{esc(f['label'])}{mark}<br><textarea name=\"{key}\" maxlength=\"500\"></textarea></label></p>")
        else:
            typ = "email" if f["field_type"] == "email" else "text"
            inputs.append(f"<p><label>{esc(f['label'])}{mark}<br><input type=\"{typ}\" name=\"{key}\" maxlength=\"254\"></label></p>")
    script = (
        "<script>document.getElementById('apply').addEventListener('submit',async(e)=>{e.preventDefault();"
        "const answers={};for(const [k,v] of new FormData(e.target).entries()){answers[k]=v;}"
        "const r=await fetch(location.pathname.replace(/\\/$/,'')+'/responses',{method:'POST',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify({answers})});"
        "const d=await r.json();if(r.ok){location.href=d.completion_url;}"
        "else{document.getElementById('err').textContent='入力内容を確認してください';}});</script>"
    )
    body = (
        f"<h1>{esc(form['title'])}</h1><p>架空データの教材です。実在の情報を入力しないでください。</p>"
        f"<form id=\"apply\">{''.join(inputs)}<button type=\"submit\">送信</button></form><p id=\"err\"></p>{script}"
    )
    return page(form["title"], body)


@app.post("/forms/{form_id}/responses", status_code=201)
def submit(form_id: int, payload: SubmitIn) -> dict:
    with db() as conn:
        form = load_form(conn, form_id)
        if form is None or form["status"] != "published":
            raise HTTPException(status_code=404, detail="not_found")
        clean = validate_answers(load_fields(conn, form_id), payload.answers)
        receipt = "R-" + secrets.token_hex(6).upper()
        conn.execute(
            "INSERT INTO lab_responses (form_id, receipt_code, answers) VALUES (%s, %s, %s)",
            (form_id, receipt, Jsonb(clean)),
        )
    out = {"receipt_code": receipt, "completion_url": f"/forms/{form_id}/complete?receipt={receipt}"}
    if form["show_summary_to_respondents"]:
        out["summary_url"] = f"/forms/{form_id}/summary"
    return out


@app.get("/forms/{form_id}/complete", response_class=HTMLResponse)
def complete(form_id: int, receipt: str = Query(min_length=1, max_length=40)) -> str:
    with db() as conn:
        form = load_form(conn, form_id)
        found = conn.execute(
            "SELECT 1 FROM lab_responses WHERE form_id = %s AND receipt_code = %s", (form_id, receipt)
        ).fetchone()
    if form is None or found is None:
        raise HTTPException(status_code=404, detail="not_found")
    body = (
        f"<h1>{esc(form['title'])}</h1><p id=\"done\">送信が完了しました。受付番号：<code>{esc(receipt)}</code></p>"
    )
    if form["show_summary_to_respondents"]:
        body += f"<p><a id=\"view-summary\" href=\"/forms/{form_id}/summary\">前の回答を表示</a></p>"
    return page("送信完了", body)


@app.get("/forms/{form_id}/summary", response_class=HTMLResponse)
def summary(form_id: int, authorization: str | None = Header(default=None)) -> HTMLResponse:
    with db() as conn:
        # 層2：設定値を見ずに、まず管理者であることを確かめる（既定で拒否。存在しないフォームも 403 で同じ形）
        _, form = require_form_admin(conn, form_id, authorization)
        body = render_summary(conn, form)
    return HTMLResponse(body, headers=NO_STORE)


@app.get("/admin/api/forms/{form_id}/responses")
def admin_responses(form_id: int, authorization: str | None = Header(default=None)) -> JSONResponse:
    with db() as conn:
        require_form_admin(conn, form_id, authorization)
        rows = conn.execute(
            "SELECT receipt_code, answers, submitted_at FROM lab_responses WHERE form_id = %s ORDER BY response_id",
            (form_id,),
        ).fetchall()
    items = [
        {"receipt_code": r["receipt_code"], "submitted_at": r["submitted_at"].isoformat(), "answers": r["answers"]}
        for r in rows
    ]
    return JSONResponse({"form_id": form_id, "count": len(items), "responses": items}, headers=NO_STORE)


@app.post("/admin/api/forms", status_code=201)
def create_form(payload: CreateFormIn, authorization: str | None = Header(default=None)) -> dict:
    with db() as conn:
        admin = current_admin(conn, authorization)
        if admin is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        with conn.transaction():
            if payload.show_summary_to_respondents is None:
                row = conn.execute(
                    "INSERT INTO lab_forms (team_id, title, created_by) VALUES (%s, %s, %s) RETURNING form_id",
                    (admin["team_id"], payload.title, admin["admin_id"]),
                ).fetchone()
            else:
                row = conn.execute(
                    "INSERT INTO lab_forms (team_id, title, created_by, show_summary_to_respondents) "
                    "VALUES (%s, %s, %s, %s) RETURNING form_id",
                    (admin["team_id"], payload.title, admin["admin_id"], payload.show_summary_to_respondents),
                ).fetchone()
            conn.execute(
                "INSERT INTO lab_form_fields (form_id, field_key, label, field_type, required, options, position) "
                "SELECT %s, t.field_key, t.label, t.field_type, t.required, t.options, t.position "
                "FROM lab_field_templates t JOIN lab_teams tm ON tm.template_key = t.template_key WHERE tm.team_id = %s",
                (row["form_id"], admin["team_id"]),
            )
        form = load_form(conn, row["form_id"])
    return settings_view(form)


@app.get("/admin/api/forms/{form_id}/settings")
def get_settings(form_id: int, authorization: str | None = Header(default=None)) -> dict:
    with db() as conn:
        _, form = require_form_admin(conn, form_id, authorization)
    return settings_view(form)


@app.patch("/admin/api/forms/{form_id}/settings")
def patch_settings(form_id: int, payload: SettingsIn, authorization: str | None = Header(default=None)) -> JSONResponse:
    with db() as conn:
        _, form = require_form_admin(conn, form_id, authorization)
        title = payload.title if payload.title is not None else form["title"]
        flag = (
            payload.show_summary_to_respondents
            if payload.show_summary_to_respondents is not None
            else form["show_summary_to_respondents"]
        )
        # 層4：公開中のフォームで集計表示を有効にする変更は、公開前チェックを迂回するので拒否する
        if flag and form["status"] == "published":
            return JSONResponse(
                status_code=409, content={"detail": "prepublish_check_failed", "failures": [CHECK_SUMMARY]}
            )
        changed = title != form["title"] or flag != form["show_summary_to_respondents"]
        if changed:
            # 層4：承認のあとで設定が変わったら、承認をやり直す（下書きのときだけ。公開中は承認の記録を残す）
            # 上の確認のあとに公開が割り込んだ場合に備え、「公開中なら有効にしない」を UPDATE の条件でも確かめる
            row = conn.execute(
                "UPDATE lab_forms SET title = %s, show_summary_to_respondents = %s, "
                "approved_by = CASE WHEN status = 'draft' THEN NULL ELSE approved_by END, "
                "approved_at = CASE WHEN status = 'draft' THEN NULL ELSE approved_at END "
                "WHERE form_id = %s AND NOT (%s AND status = 'published') RETURNING form_id",
                (title, flag, form_id, flag),
            ).fetchone()
            if row is None:
                return JSONResponse(
                    status_code=409, content={"detail": "prepublish_check_failed", "failures": [CHECK_SUMMARY]}
                )
        form = load_form(conn, form_id)
    return JSONResponse(settings_view(form))


@app.post("/admin/api/forms/{form_id}/approve")
def approve(form_id: int, authorization: str | None = Header(default=None)) -> JSONResponse:
    with db() as conn:
        admin, form = require_form_admin(conn, form_id, authorization)
        # 層4：ダブルチェック。作成者が自分のフォームを承認することはできない
        if admin["admin_id"] == form["created_by"]:
            return JSONResponse(status_code=409, content={"detail": "self_approval_not_allowed"})
        conn.execute(
            "UPDATE lab_forms SET approved_by = %s, approved_at = now() WHERE form_id = %s",
            (admin["admin_id"], form_id),
        )
        form = load_form(conn, form_id)
    return JSONResponse(settings_view(form))


@app.post("/admin/api/forms/{form_id}/publish")
def publish(form_id: int, authorization: str | None = Header(default=None)) -> JSONResponse:
    with db() as conn:
        require_form_admin(conn, form_id, authorization)
        # 層4：公開前チェックと公開を1つの UPDATE で行い、確認と公開の間に設定が変わる隙を作らない
        row = conn.execute(
            "UPDATE lab_forms SET status = 'published', published_at = now() "
            "WHERE form_id = %s AND status = 'draft' AND show_summary_to_respondents = FALSE "
            "AND approved_by IS NOT NULL AND approved_by <> created_by RETURNING form_id",
            (form_id,),
        ).fetchone()
        form = load_form(conn, form_id)
    if row is None:
        if form["status"] != "draft":
            return JSONResponse(status_code=409, content={"detail": "not_draft"})
        return JSONResponse(
            status_code=409, content={"detail": "prepublish_check_failed", "failures": prepublish_failures(form)}
        )
    return JSONResponse(settings_view(form))
