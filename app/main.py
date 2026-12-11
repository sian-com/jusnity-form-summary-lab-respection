"""教材用の架空イベント申込フォーム（main：脆弱性のある構成）。

実在のフォームサービスを再現したものではない。公表された構造（回答の概要を回答者に見せる設定が有効で、
送信完了画面のリンクから他の申込者の回答概要が見えた）を、教材用に最小構成で作り直している。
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
VARIANT = "vulnerable-main"
DATABASE_URL = os.environ["DATABASE_URL"]
MAX_ANSWER_LEN = 500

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


def render_summary(conn: psycopg.Connection, form: dict) -> str:
    """回答の概要（項目別の集計画面）。行ごとの名簿ではなく、項目ごとの枠に並べる。"""
    fields = load_fields(conn, form["form_id"])
    rows = conn.execute(
        "SELECT answers FROM lab_responses WHERE form_id = %s ORDER BY response_id", (form["form_id"],)
    ).fetchall()
    parts = [
        f"<h1>{esc(form['title'])}：回答の概要</h1>",
        f"<p id=\"total\" data-total=\"{len(rows)}\">回答数：{len(rows)}件</p>",
    ]
    for f in fields:
        values = [r["answers"].get(f["field_key"], "") for r in rows]
        if f["field_type"] == "choice":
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
        else:
            texts = [v for v in values if v]
            lis = "".join(f"<li>{esc(t)}</li>" for t in texts)
            parts.append(
                f"<section class=\"text-list\" data-field=\"{esc(f['field_key'])}\"><h2>{esc(f['label'])}</h2>"
                f"<p>{len(texts)}件の回答</p><ul>{lis}</ul></section>"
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
def summary(form_id: int, authorization: str | None = Header(default=None)) -> str:
    with db() as conn:
        form = load_form(conn, form_id)
        if form is None:
            raise HTTPException(status_code=404, detail="not_found")
        # 設定が有効なら誰でも集計画面を開ける（送信完了画面のリンクの先）
        if not form["show_summary_to_respondents"]:
            require_form_admin(conn, form_id, authorization)
        return render_summary(conn, form)


@app.get("/admin/api/forms/{form_id}/responses")
def admin_responses(form_id: int, authorization: str | None = Header(default=None)) -> dict:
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
    return {"form_id": form_id, "count": len(items), "responses": items}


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
def patch_settings(form_id: int, payload: SettingsIn, authorization: str | None = Header(default=None)) -> dict:
    with db() as conn:
        _, form = require_form_admin(conn, form_id, authorization)
        title = payload.title if payload.title is not None else form["title"]
        flag = (
            payload.show_summary_to_respondents
            if payload.show_summary_to_respondents is not None
            else form["show_summary_to_respondents"]
        )
        conn.execute(
            "UPDATE lab_forms SET title = %s, show_summary_to_respondents = %s WHERE form_id = %s",
            (title, flag, form_id),
        )
        form = load_form(conn, form_id)
    return settings_view(form)


@app.post("/admin/api/forms/{form_id}/approve")
def approve(form_id: int, authorization: str | None = Header(default=None)) -> dict:
    with db() as conn:
        admin, _ = require_form_admin(conn, form_id, authorization)
        conn.execute(
            "UPDATE lab_forms SET approved_by = %s, approved_at = now() WHERE form_id = %s",
            (admin["admin_id"], form_id),
        )
        form = load_form(conn, form_id)
    return settings_view(form)


@app.post("/admin/api/forms/{form_id}/publish")
def publish(form_id: int, authorization: str | None = Header(default=None)) -> JSONResponse:
    with db() as conn:
        require_form_admin(conn, form_id, authorization)
        # 公開前の確認なしに、そのまま公開する
        conn.execute(
            "UPDATE lab_forms SET status = 'published', published_at = now() WHERE form_id = %s", (form_id,)
        )
        form = load_form(conn, form_id)
    return JSONResponse(settings_view(form))
