#!/usr/bin/env bash
# main（脆弱性のある構成）で、公表された構造と教材用の関連論点が再現できることを確かめる。
# 期待どおりに再現できなければ終了コード 1 で止まる。
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${LAB_PORT:-21480}"
BASE_URL="http://127.0.0.1:${PORT}"
SERVICE_ID="jusnity-form-summary-lab"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

# req METHOD PATH TOKEN BODY OUTFILE -> HTTP ステータスを表示（接続失敗は 000）
req() {
  if [[ $# -ne 5 ]]; then fail "req needs 5 args (got $#)"; fi
  local method="$1" path="$2" token="$3" body="$4" out="$5"
  local args=(-s -o "$out" -w '%{http_code}' -m 5 -X "$method")
  if [[ -n "$token" ]]; then args+=(-H "Authorization: Bearer ${token}"); fi
  if [[ -n "$body" ]]; then args+=(-H "Content-Type: application/json" --data "$body"); fi
  curl "${args[@]}" "${BASE_URL}${path}" || true
}

expect_code() {
  if [[ $# -ne 3 ]]; then fail "expect_code needs 3 args (got $#)"; fi
  if [[ "$2" != "$3" ]]; then fail "$1: expected HTTP $3, got $2"; fi
}

echo "=== [0] Waiting for ${SERVICE_ID} on ${BASE_URL}/ready ==="
ready_ok=0
for _ in $(seq 1 30); do
  resp="$(curl -fsS -m 2 "${BASE_URL}/ready" 2>/dev/null || true)"
  if printf '%s' "$resp" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("service")=="jusnity-form-summary-lab" else 1)' 2>/dev/null; then
    ready_ok=1
    break
  fi
  sleep 1
done
if [[ "$ready_ok" -ne 1 ]]; then
  fail "${SERVICE_ID} did not become ready on ${BASE_URL} (another service on this port?)"
fi

MARK="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
PROBE_NAME="検査 太郎${MARK}"
PROBE_EMAIL="probe-${MARK}@example.invalid"

echo "=== [1] Config + access: respondent follows the completion-page link and reads other applicants' answers ==="
body="{\"answers\":{\"name\":\"${PROBE_NAME}\",\"email\":\"${PROBE_EMAIL}\",\"gender\":\"女性\",\"age_group\":\"20代\",\"region\":\"東京都\",\"party_size\":\"1名\",\"source\":\"SNS\"}}"
code="$(req POST /forms/1/responses "" "$body" "$TMP_DIR/submit.json")"
expect_code "submit response" "$code" "201"
python3 - "$TMP_DIR/submit.json" "$TMP_DIR/completion_url.txt" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if d.get("summary_url") != "/forms/1/summary":
    sys.exit(f"FAIL: expected summary_url in submit response on main, got {d}")
url = d.get("completion_url", "")
if not url.startswith("/forms/1/complete?receipt="):
    sys.exit(f"FAIL: unexpected completion_url {url!r}")
pathlib.Path(sys.argv[2]).write_text(url, encoding="utf-8")
PY
completion_url="$(cat "$TMP_DIR/completion_url.txt")"
code="$(req GET "$completion_url" "" "" "$TMP_DIR/complete.html")"
expect_code "completion page" "$code" "200"
python3 - "$TMP_DIR/complete.html" "$TMP_DIR/summary_path.txt" <<'PY'
import pathlib, re, sys
h = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
m = re.search(r'<a id="view-summary" href="([^"]+)">前の回答を表示</a>', h)
if not m or "送信が完了しました" not in h:
    sys.exit("FAIL: completion page has no 前の回答を表示 link on main")
pathlib.Path(sys.argv[2]).write_text(m.group(1), encoding="utf-8")
PY
summary_path="$(cat "$TMP_DIR/summary_path.txt")"
# リンク先を未認証（＝送信を終えただけの回答者）で開く
code="$(req GET "$summary_path" "" "" "$TMP_DIR/summary_anon.html")"
expect_code "summary via completion link (no auth)" "$code" "200"
python3 - "$TMP_DIR/summary_anon.html" "$PROBE_NAME" "$PROBE_EMAIL" <<'PY'
import pathlib, sys
h = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
probe_name, probe_email = sys.argv[2], sys.argv[3]
for marker in ("山田 太郎", "taro.yamada@example.invalid", "佐藤 花子", "hanako.sato@example.invalid", "090-0000-0013", probe_name, probe_email):
    if marker not in h:
        sys.exit(f"FAIL: expected other applicants' answer {marker!r} in the summary page on main")
print("REPRODUCED [1]: completion page shows 前の回答を表示, and the linked summary lists other applicants' names/emails without login.")
PY

echo "=== [2] Access layer: the summary URL itself has no access check while the setting is on ==="
for tok in "" "invalid_key_xyz" "tok_admin_charlie"; do
  code="$(req GET /forms/1/summary "$tok" "" "$TMP_DIR/summary_any.html")"
  expect_code "summary with token='${tok}'" "$code" "200"
  if ! grep -q "hanako.sato@example.invalid" "$TMP_DIR/summary_any.html"; then
    fail "expected summary body for token='${tok}' to contain applicant email"
  fi
done
echo "REPRODUCED [2]: /forms/1/summary returns 200 with applicant data for no token, an invalid token, and another team's admin."

echo "=== [3] Display layer: free-text answers are listed item by item (not row-linked, but still personal data) ==="
python3 - "$TMP_DIR/summary_anon.html" <<'PY'
import pathlib, re, sys
h = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
for key in ("name", "email", "question"):
    m = re.search(r'<section class="text-list" data-field="%s">(.*?)</section>' % key, h, re.S)
    if not m or "<li>" not in m.group(1):
        sys.exit(f"FAIL: expected text list for {key} in summary on main")
for key in ("gender", "age_group", "region", "party_size", "source"):
    if f'<section class="chart" data-field="{key}">' not in h:
        sys.exit(f"FAIL: expected chart section for {key}")
print("REPRODUCED [3]: summary shows 3 free-text items as text lists and 5 choice items as counts.")
PY

echo "=== [4] Operations layer: new forms default to showing the summary, and publish has no pre-publish check ==="
body="{\"title\":\"検査用フォーム ${MARK}\"}"
code="$(req POST /admin/api/forms tok_admin_alpha "$body" "$TMP_DIR/created.json")"
expect_code "create form" "$code" "201"
python3 - "$TMP_DIR/created.json" "$TMP_DIR/new_id.txt" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if d.get("status") != "draft" or d.get("show_summary_to_respondents") is not True or d.get("approved_by") is not None:
    sys.exit(f"FAIL: expected new draft form with summary shown by default and no approval, got {d}")
pathlib.Path(sys.argv[2]).write_text(str(d["form_id"]), encoding="utf-8")
PY
new_id="$(cat "$TMP_DIR/new_id.txt")"
code="$(req POST "/admin/api/forms/${new_id}/publish" tok_admin_alpha "" "$TMP_DIR/publish.json")"
expect_code "publish without review" "$code" "200"
code="$(req GET "/forms/${new_id}" "" "" "$TMP_DIR/new_form.html")"
expect_code "newly published form page" "$code" "200"
echo "REPRODUCED [4]: form ${new_id} was published with the summary shown to respondents and no second-person approval."

echo "ALL VULNERABILITY REPRODUCTION CHECKS PASSED"
