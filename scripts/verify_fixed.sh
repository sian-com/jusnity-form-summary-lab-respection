#!/usr/bin/env bash
# solution（多層修正済み）の4層を1層ずつ独立に確かめる。正常系も確かめ、1件でも違えば終了コード 1 で止まる。
#   層1 設定 / 層2 権限（設定を有効に戻した状態でも拒否されるか）/ 層3 表示 / 層4 運用（公開前チェックと承認）
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${LAB_PORT:-21480}"
BASE_URL="http://127.0.0.1:${PORT}"
SERVICE_ID="jusnity-form-summary-lab"

TMP_DIR="$(mktemp -d)"
FORCED_ON=0
cleanup() {
  # 層2の検査の途中で止まったときは、強制的に有効にした設定を戻しておく（次の実行に残さない）
  if [[ "$FORCED_ON" -eq 1 ]]; then
    docker compose exec -T db psql -U postgres -d form_portal -q -c "UPDATE lab_forms SET show_summary_to_respondents = FALSE WHERE form_id = 1" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

# req METHOD PATH TOKEN BODY OUTFILE -> HTTP ステータスを表示（接続失敗は 000）
req() {
  if [[ $# -ne 5 ]]; then fail "req needs 5 args (got $#)"; fi
  local method="$1" path="$2" token="$3" body="$4" out="$5"
  local args=(-s -o "$out" -D "${out}.hdr" -w '%{http_code}' -m 5 -X "$method")
  if [[ -n "$token" ]]; then args+=(-H "Authorization: Bearer ${token}"); fi
  if [[ -n "$body" ]]; then args+=(-H "Content-Type: application/json" --data "$body"); fi
  curl "${args[@]}" "${BASE_URL}${path}" || true
}

expect_code() {
  if [[ $# -ne 3 ]]; then fail "expect_code needs 3 args (got $#)"; fi
  if [[ "$2" != "$3" ]]; then fail "$1: expected HTTP $3, got $2"; fi
}

# json_expect FILE PYTHON_EXPR LABEL  （d に JSON 本文が入る。assert は使わない）
json_expect() {
  if [[ $# -ne 3 ]]; then fail "json_expect needs 3 args (got $#)"; fi
  python3 - "$1" "$2" "$3" <<'PY'
import json, pathlib, sys
path, expr, label = sys.argv[1:4]
try:
    d = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
except Exception as e:
    sys.exit(f"FAIL: {label}: response is not JSON ({e})")
if not eval(expr, {"d": d}):
    sys.exit(f"FAIL: {label}: unexpected body {d}")
PY
}

expect_no_store() {
  if ! grep -qi '^cache-control: no-store' "$1.hdr"; then fail "$2: missing Cache-Control: no-store"; fi
}

# psql_val SQL -> 1つの値（docker compose exec の失敗は set -e でそのまま止まる）
psql_val() {
  docker compose exec -T db psql -U postgres -d form_portal -v ON_ERROR_STOP=1 -t -A -c "$1"
}

echo "=== [0] Waiting for ${SERVICE_ID} (hardened-solution) on ${BASE_URL}/ready ==="
ready_ok=0
for _ in $(seq 1 30); do
  resp="$(curl -fsS -m 2 "${BASE_URL}/ready" 2>/dev/null || true)"
  if printf '%s' "$resp" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("service")=="jusnity-form-summary-lab" and d.get("variant")=="hardened-solution" else 1)' 2>/dev/null; then
    ready_ok=1
    break
  fi
  sleep 1
done
if [[ "$ready_ok" -ne 1 ]]; then
  fail "${SERVICE_ID} (hardened-solution) did not become ready on ${BASE_URL} (another service on this port?)"
fi

MARK="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
PROBE1_NAME="検査 一郎${MARK}"
PROBE1_EMAIL="probe1-${MARK}@example.invalid"
PROBE1_Q="質問一${MARK}"
PROBE2_NAME="検査 二郎${MARK}"
PROBE2_EMAIL="probe2-${MARK}@example.invalid"

echo "=== [1] Layer 1 (config): summary for respondents is off by default, and the completion page has no summary link ==="
v="$(psql_val "SELECT show_summary_to_respondents FROM lab_forms WHERE form_id = 1")"
[[ "$v" == "f" ]] || fail "form 1 show_summary_to_respondents expected f, got '${v}'"
v="$(psql_val "SELECT column_default FROM information_schema.columns WHERE table_name = 'lab_forms' AND column_name = 'show_summary_to_respondents'")"
[[ "$v" == "false" ]] || fail "column default expected false, got '${v}'"

code="$(req GET /forms/1 "" "" "$TMP_DIR/form1.html")"
expect_code "form page" "$code" "200"
body="{\"answers\":{\"name\":\"${PROBE1_NAME}\",\"email\":\"${PROBE1_EMAIL}\",\"question\":\"${PROBE1_Q}\",\"gender\":\"女性\",\"age_group\":\"20代\",\"region\":\"東京都\",\"party_size\":\"1名\",\"source\":\"SNS\"}}"
code="$(req POST /forms/1/responses "" "$body" "$TMP_DIR/submit1.json")"
expect_code "submit response" "$code" "201"
json_expect "$TMP_DIR/submit1.json" 'set(d) == {"receipt_code", "completion_url"} and d["completion_url"] == "/forms/1/complete?receipt=" + d["receipt_code"]' "submit response without summary_url"
completion_url="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["completion_url"])' "$TMP_DIR/submit1.json")"
receipt="${completion_url##*=}"
code="$(req GET "$completion_url" "" "" "$TMP_DIR/complete1.html")"
expect_code "completion page" "$code" "200"
grep -q "送信が完了しました" "$TMP_DIR/complete1.html" || fail "completion page lacks the done message"
grep -q "$receipt" "$TMP_DIR/complete1.html" || fail "completion page lacks the receipt code"
for bad in "/summary" "前の回答を表示" "view-summary"; do
  if grep -q -- "$bad" "$TMP_DIR/complete1.html"; then fail "completion page still contains '${bad}'"; fi
done
code="$(req GET /admin/api/forms/1/settings tok_admin_alpha "" "$TMP_DIR/settings1.json")"
expect_code "form 1 settings" "$code" "200"
json_expect "$TMP_DIR/settings1.json" 'd["show_summary_to_respondents"] is False' "form 1 setting is off"
body="{\"title\":\"既定値の確認 ${MARK}\"}"
code="$(req POST /admin/api/forms tok_admin_alpha "$body" "$TMP_DIR/created_default.json")"
expect_code "create form (no flag given)" "$code" "201"
json_expect "$TMP_DIR/created_default.json" 'd["status"] == "draft" and d["show_summary_to_respondents"] is False' "new form defaults to off"
echo "PASS [1]: form 1 and the column default are off; completion page/response carry no summary link; a new form starts with the summary off."

echo "=== [2] Layer 2 (access): with the setting forced back ON (simulating a config regression), non-admins are still denied ==="
v="$(psql_val "WITH u AS (UPDATE lab_forms SET show_summary_to_respondents = TRUE WHERE form_id = 1 RETURNING 1) SELECT count(*) FROM u")"
FORCED_ON=1
[[ "$v" == "1" ]] || fail "could not force the setting on (updated ${v})"
# 正の対照：設定が本当に有効になり、完了画面にリンクが出ることを確かめる（リンクの検査が働いている証拠）
body="{\"answers\":{\"name\":\"${PROBE2_NAME}\",\"email\":\"${PROBE2_EMAIL}\",\"gender\":\"男性\",\"age_group\":\"20代\",\"region\":\"千葉県\",\"party_size\":\"2名\",\"source\":\"Webサイト\"}}"
code="$(req POST /forms/1/responses "" "$body" "$TMP_DIR/submit2.json")"
expect_code "submit response (setting forced on)" "$code" "201"
json_expect "$TMP_DIR/submit2.json" 'd.get("summary_url") == "/forms/1/summary"' "positive control: summary_url appears when the setting is on"
completion_url="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["completion_url"])' "$TMP_DIR/submit2.json")"
code="$(req GET "$completion_url" "" "" "$TMP_DIR/complete2.html")"
expect_code "completion page (setting forced on)" "$code" "200"
grep -q 'id="view-summary"' "$TMP_DIR/complete2.html" || fail "positive control: completion page should show the link while the setting is forced on"

for spec in "none:401:authentication_required" "invalid_key_xyz:401:authentication_required" "tok_admin_charlie:403:forbidden"; do
  tok="${spec%%:*}"; rest="${spec#*:}"; want="${rest%%:*}"; detail="${rest#*:}"
  if [[ "$tok" == "none" ]]; then tok=""; fi
  for path in /forms/1/summary /admin/api/forms/1/responses; do
    code="$(req GET "$path" "$tok" "" "$TMP_DIR/deny.json")"
    expect_code "GET ${path} token='${tok}'" "$code" "$want"
    json_expect "$TMP_DIR/deny.json" "d == {\"detail\": \"${detail}\"}" "deny body for ${path} token='${tok}'"
  done
done
code="$(req GET /forms/9999/summary tok_admin_alpha "" "$TMP_DIR/deny9999.json")"
expect_code "summary of a missing form" "$code" "403"
json_expect "$TMP_DIR/deny9999.json" 'd == {"detail": "forbidden"}' "missing form looks the same as another team's form"
for tok in tok_admin_alpha tok_admin_bravo; do
  code="$(req GET /forms/1/summary "$tok" "" "$TMP_DIR/summary_${tok}.html")"
  expect_code "summary for team admin ${tok}" "$code" "200"
  grep -q 'id="total"' "$TMP_DIR/summary_${tok}.html" || fail "summary for ${tok} lacks the total"
  expect_no_store "$TMP_DIR/summary_${tok}.html" "summary for ${tok}"
done
v="$(psql_val "WITH u AS (UPDATE lab_forms SET show_summary_to_respondents = FALSE WHERE form_id = 1 RETURNING 1) SELECT count(*) FROM u")"
[[ "$v" == "1" ]] || fail "could not restore the setting (updated ${v})"
FORCED_ON=0
echo "PASS [2]: even with the setting ON, no-token/invalid-token get 401 and another team's admin gets 403 on summary and responses; team admins get 200 with no-store."

echo "=== [3] Layer 3 (display): the admin summary shows only choice counts, never free-text answers ==="
# 期待する件数は DB の実データから数える（前回の実行の回答が残っていても同じ判定になる）
psql_val "SELECT coalesce(json_agg(answers ORDER BY response_id)::text, '[]') FROM lab_responses WHERE form_id = 1" > "$TMP_DIR/db_answers.json"
psql_val "SELECT coalesce(json_agg(json_build_object('k', field_key, 'o', options) ORDER BY position)::text, '[]') FROM lab_form_fields WHERE form_id = 1 AND field_type = 'choice'" > "$TMP_DIR/db_choices.json"
code="$(req GET /forms/1/summary tok_admin_alpha "" "$TMP_DIR/summary_admin.html")"
expect_code "admin summary" "$code" "200"
python3 - "$TMP_DIR/summary_admin.html" "$TMP_DIR/db_answers.json" "$TMP_DIR/db_choices.json" "$PROBE1_NAME" "$PROBE1_EMAIL" "$PROBE1_Q" "$PROBE2_NAME" "$PROBE2_EMAIL" <<'PY'
import pathlib, re, sys
import json
h = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
rows = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
choices = json.loads(pathlib.Path(sys.argv[3]).read_text(encoding="utf-8"))
probes = sys.argv[4:9]
names = {r.get("name") for r in rows}
if probes[0] not in names or probes[3] not in names:
    sys.exit("FAIL: probe responses were not stored (positive control)")
markers = ["山田 太郎", "佐藤 花子", "鈴木 一郎", "高橋 美咲", "田中 健",
           "taro.yamada@example.invalid", "hanako.sato@example.invalid", "@example.invalid",
           "090-0000-0013", "当日の資料は配布されますか。", "競技と仕事の両立"] + probes
for m in markers:
    if m in h:
        sys.exit(f"FAIL: free-text answer {m!r} appears in the admin summary")
if "<li>" in h or 'class="text-list"' in h:
    sys.exit("FAIL: summary still renders a text list")
total = re.search(r'id="total" data-total="(\d+)"', h)
if not total or int(total.group(1)) != len(rows):
    sys.exit(f"FAIL: expected data-total={len(rows)}, got {total.group(1) if total else None}")
def count(field, opt):
    m = re.search(r'data-field="%s" data-option="%s" data-count="(\d+)"' % (re.escape(field), re.escape(opt)), h)
    return int(m.group(1)) if m else None
if [c["k"] for c in choices] != ["gender", "age_group", "region", "party_size", "source"]:
    sys.exit(f"FAIL: unexpected choice fields {choices}")
checked = 0
for c in choices:
    if f'<section class="chart" data-field="{c["k"]}">' not in h:
        sys.exit(f"FAIL: chart for {c['k']} is missing")
    for opt in c["o"]:
        want = sum(1 for r in rows if r.get(c["k"]) == opt)
        if count(c["k"], opt) != want:
            sys.exit(f"FAIL: expected {c['k']}={opt} count {want}, got {count(c['k'], opt)}")
        checked += 1
print(f"  summary: {len(choices)} charts, {checked} option counts match the DB ({len(rows)} responses), no free-text values")
PY
code="$(req GET /admin/api/forms/1/responses tok_admin_alpha "" "$TMP_DIR/responses.json")"
expect_code "admin responses" "$code" "200"
expect_no_store "$TMP_DIR/responses.json" "admin responses"
n_rows="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$TMP_DIR/db_answers.json")"
json_expect "$TMP_DIR/responses.json" "d['count'] == ${n_rows} and any(r['answers'].get('name') == '${PROBE1_NAME}' and r['answers'].get('question') == '${PROBE1_Q}' for r in d['responses']) and any(r['answers'].get('name') == '山田 太郎' for r in d['responses'])" "admin can still read individual answers"
code="$(req GET /forms/2/summary tok_admin_charlie "" "$TMP_DIR/summary2.html")"
expect_code "form 2 summary by its admin" "$code" "200"
python3 - "$TMP_DIR/summary2.html" <<'PY'
import pathlib, sys
h = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
for m in ("伊藤 彩", "渡辺 翔", "東京都サンプル区から参加しました。"):
    if m in h:
        sys.exit(f"FAIL: free-text answer {m!r} appears in form 2 summary")
if 'data-field="rating" data-option="5" data-count="1"' not in h:
    sys.exit("FAIL: form 2 rating chart is missing")
PY
echo "PASS [3]: summaries carry only choice counts (exact), while admins still read individual answers via the responses API."

echo "=== [4] Layer 4 (operations): pre-publish check + approval by someone other than the creator ==="
body="{\"title\":\"公開前チェック ${MARK}\"}"
code="$(req POST /admin/api/forms tok_admin_alpha "$body" "$TMP_DIR/created.json")"
expect_code "create draft" "$code" "201"
json_expect "$TMP_DIR/created.json" 'd["status"] == "draft" and d["approved_by"] is None and d["created_by"] == 1' "new draft"
fid="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["form_id"])' "$TMP_DIR/created.json")"
code="$(req GET "/forms/${fid}" "" "" "$TMP_DIR/draft.html")"
expect_code "draft form is not public" "$code" "404"

body='{"show_summary_to_respondents":true}'
code="$(req PATCH "/admin/api/forms/${fid}/settings" tok_admin_alpha "$body" "$TMP_DIR/patch_on.json")"
expect_code "turn summary on (draft)" "$code" "200"
json_expect "$TMP_DIR/patch_on.json" 'd["show_summary_to_respondents"] is True' "draft setting on"
code="$(req POST "/admin/api/forms/${fid}/approve" tok_admin_bravo "" "$TMP_DIR/approve_b1.json")"
expect_code "approve by second admin" "$code" "200"
code="$(req POST "/admin/api/forms/${fid}/publish" tok_admin_alpha "" "$TMP_DIR/pub1.json")"
expect_code "publish with summary on" "$code" "409"
json_expect "$TMP_DIR/pub1.json" 'd == {"detail": "prepublish_check_failed", "failures": ["summary_visible_to_respondents"]}' "check flags the summary setting"
code="$(req GET "/forms/${fid}" "" "" "$TMP_DIR/draft2.html")"
expect_code "refused form stays private" "$code" "404"

body='{"show_summary_to_respondents":false}'
code="$(req PATCH "/admin/api/forms/${fid}/settings" tok_admin_alpha "$body" "$TMP_DIR/patch_off.json")"
expect_code "turn summary off" "$code" "200"
json_expect "$TMP_DIR/patch_off.json" 'd["show_summary_to_respondents"] is False and d["approved_by"] is None' "changing settings resets the approval"
code="$(req POST "/admin/api/forms/${fid}/publish" tok_admin_alpha "" "$TMP_DIR/pub2.json")"
expect_code "publish without approval" "$code" "409"
json_expect "$TMP_DIR/pub2.json" 'd == {"detail": "prepublish_check_failed", "failures": ["second_reviewer_approval_missing"]}' "check requires a reviewer"
code="$(req POST "/admin/api/forms/${fid}/approve" tok_admin_alpha "" "$TMP_DIR/self.json")"
expect_code "self approval" "$code" "409"
json_expect "$TMP_DIR/self.json" 'd == {"detail": "self_approval_not_allowed"}' "self approval refused"
code="$(req POST "/admin/api/forms/${fid}/publish" tok_admin_alpha "" "$TMP_DIR/pub3.json")"
expect_code "publish after self approval attempt" "$code" "409"
for action in approve publish; do
  code="$(req POST "/admin/api/forms/${fid}/${action}" tok_admin_charlie "" "$TMP_DIR/other_${action}.json")"
  expect_code "${action} by another team" "$code" "403"
done
v="$(psql_val "SELECT status || ':' || coalesce(approved_by::text, '-') FROM lab_forms WHERE form_id = ${fid}")"
[[ "$v" == "draft:-" ]] || fail "form ${fid} expected draft without approval, got ${v}"

code="$(req POST "/admin/api/forms/${fid}/approve" tok_admin_bravo "" "$TMP_DIR/approve_b2.json")"
expect_code "approve by second admin (again)" "$code" "200"
code="$(req POST "/admin/api/forms/${fid}/publish" tok_admin_alpha "" "$TMP_DIR/pub4.json")"
expect_code "publish after check and approval" "$code" "200"
json_expect "$TMP_DIR/pub4.json" 'd["status"] == "published" and d["approved_by"] == 2 and d["show_summary_to_respondents"] is False' "published"
code="$(req GET "/forms/${fid}" "" "" "$TMP_DIR/published.html")"
expect_code "published form is public" "$code" "200"

body='{"show_summary_to_respondents":true}'
code="$(req PATCH "/admin/api/forms/${fid}/settings" tok_admin_alpha "$body" "$TMP_DIR/patch_live.json")"
expect_code "turn summary on for a live form" "$code" "409"
json_expect "$TMP_DIR/patch_live.json" 'd == {"detail": "prepublish_check_failed", "failures": ["summary_visible_to_respondents"]}' "live form cannot bypass the check"
v="$(psql_val "SELECT status || ':' || show_summary_to_respondents::text FROM lab_forms WHERE form_id = ${fid}")"
[[ "$v" == "published:false" ]] || fail "form ${fid} expected published:false, got ${v}"
echo "PASS [4]: publish is refused while the summary is on or without a non-creator approval; settings changes reset approval; live forms cannot turn it on."

echo "ALL FIXED VERIFICATION CHECKS PASSED"
