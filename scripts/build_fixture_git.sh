#!/usr/bin/env bash
# Build the demo_project fixture git history: main branch + 10 planted regression branches.
# Each reg-XX branch contains exactly one breaking change off main.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/../tests/fixtures/demo_project" && pwd)"
cd "$DIR"

export GIT_AUTHOR_NAME="tbs-fixture" GIT_AUTHOR_EMAIL="fixture@tbs.local"
export GIT_COMMITTER_NAME="tbs-fixture" GIT_COMMITTER_EMAIL="fixture@tbs.local"

rm -rf .git
git init -q -b main
cat > .gitignore <<'EOF'
__pycache__/
.pytest_cache/
.coverage
.coverage.*
.tbs/
EOF
git add -A
git commit -qm "baseline: DemoShop app with 45 passing tests"
BASE=$(git rev-parse HEAD)
echo "baseline commit: $BASE"

mkreg() {  # mkreg <branch> <message>
  git checkout -q -b "$1" main
}

# reg-01: direct logic break — discount rate change
mkreg reg-01-discount-rate "break: raise discount rate"
sed -i '' 's/DISCOUNT_RATE = 0.10/DISCOUNT_RATE = 0.15/' app/constants.py
git commit -qam "break: raise discount rate to 15%"

# reg-02: direct logic break — tax rate change
mkreg reg-02-tax-rate "break: raise tax rate"
sed -i '' 's/TAX_RATE = 0.08/TAX_RATE = 0.10/' app/constants.py
git commit -qam "break: raise tax rate to 10%"

# reg-03: direct logic break — lockout comparison flipped
mkreg reg-03-lockout "break: off-by-one in lockout"
sed -i '' 's/attempts >= MAX_LOGIN_ATTEMPTS/attempts > MAX_LOGIN_ATTEMPTS/' app/auth.py
git commit -qam "break: off-by-one in account lockout"

# reg-04: distant dependency — order confirmation subject constant
mkreg reg-04-subject-constant "break: rename order subject"
sed -i '' 's/ORDER_CONFIRMED_SUBJECT = "Your order is confirmed"/ORDER_CONFIRMED_SUBJECT = "Order confirmed!"/' app/constants.py
git commit -qam "break: change order confirmation subject text"

# reg-05: distant dependency — welcome message constant
mkreg reg-05-welcome-constant "break: change welcome message"
sed -i '' 's/WELCOME_MESSAGE = "Welcome to DemoShop!"/WELCOME_MESSAGE = "Hi there!"/' app/constants.py
git commit -qam "break: change welcome message text"

# reg-06: config change — settings.yaml smtp host
mkreg reg-06-config-yaml "break: change smtp host"
sed -i '' 's/smtp_host: localhost/smtp_host: mail.example.com/' config/settings.yaml
git commit -qam "break: change smtp host in settings.yaml"

# reg-07: config change — .env.example (no test reads it)
mkreg reg-07-config-env "change: tweak .env.example"
sed -i '' 's/DEBUG=false/DEBUG=true/' .env.example
git commit -qam "change: enable debug in .env.example"

# reg-08: delete a function
mkreg reg-08-delete-release "break: delete inventory.release"
python3 - <<'PY'
import re
src = open("app/inventory.py").read()
src = re.sub(r'\ndef release\(sku: str, qty: int\) -> None:.*?db\.insert\("inventory", sku, item\)\n', '\n', src, flags=re.S)
open("app/inventory.py", "w").write(src)
PY
git commit -qam "break: delete inventory.release()"

# reg-09: rename a public function without updating callers
mkreg reg-09-rename-send "break: rename notifications.send"
sed -i '' 's/^def send(/def send_message(/' app/notifications.py
git commit -qam "break: rename notifications.send -> send_message (callers not updated)"

# reg-10: wide utility change — break db.update
mkreg reg-10-wide-db-update "break: db.update replaces instead of merges"
python3 - <<'PY'
src = open("app/db.py").read()
src = src.replace(
    '_store.setdefault(table, {}).setdefault(key, {}).update(patch)',
    '_store.setdefault(table, {})[key] = dict(patch)',
)
open("app/db.py", "w").write(src)
PY
git commit -qam "break: db.update replaces row instead of merging"

# reg-11: symbol discrimination — break cart.item_count only
mkreg reg-11-item-count "break: item_count sums price not qty"
sed -i '' 's/return sum(i\["qty"\] for i in cart\["items"\])/return sum(int(i["price"]) for i in cart["items"])/' app/cart.py
git commit -qam "break: item_count returns price sum"

# reg-12: symbol discrimination — break inventory.available only
mkreg reg-12-available "break: available ignores reservations"
# anchor to end-of-line so check_stock's '... >= qty' line is NOT touched
sed -i '' 's/^    return item\["qty"\] - item\["reserved"\]$/    return item["qty"]/' app/inventory.py
git commit -qam "break: available() ignores reserved"

# reg-13: symbol discrimination — break notifications.sent_to only
mkreg reg-13-sent-to "break: sent_to returns all notifications"
sed -i '' 's/if n\["user_id"\] == user_id\]/if True]/' app/notifications.py
git commit -qam "break: sent_to filter removed"

# reg-14: symbol discrimination — break payments.order_history only
mkreg reg-14-order-history "break: order_history returns empty"
python3 - <<'PY'
src = open("app/payments.py").read()
src = src.replace(
    'return [o for o in db.all_rows("orders") if o["user_id"] == user_id]',
    'return []',
)
open("app/payments.py", "w").write(src)
PY
git commit -qam "break: order_history always empty"

# reg-15: no-op change — comment only (must select ~nothing)
mkreg reg-15-comment-only "chore: clarify subtotal docstring"
sed -i '' 's/def subtotal(cart_id: str) -> float:/def subtotal(cart_id: str) -> float:  # sums item prices/' app/cart.py
git commit -qam "chore: comment-only change to cart.subtotal"

git checkout -q main
echo "--- branches ---"
git branch --format='%(refname:short)'
