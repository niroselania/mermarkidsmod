import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "mermarkids.sqlite3"
BACKUP_DIR = DATA_DIR / "backups"
PORT = int(os.environ.get("PORT", "80"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "-3"))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "14"))
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))

ACCOUNTS = ["MARIAN MP", "MARIAN EF", "MER MP", "MER EF"]
EXPENSE_ACCOUNTS = ["MER", "MARIAN", "COMPARTIDO"]
ORDER_STATUSES = ["GRAFICA", "EN PAÑO", "PENDIENTE DE ENTREGA", "ENTREGA"]
SESSION_COOKIE = "mmk_session"
SESSION_DAYS = 30
SESSION_SECRET = hashlib.sha256(f"mermarkids::{APP_PASSWORD}".encode("utf-8")).digest()
STATIC_FILES = {"/": "index.html", "/index.html": "index.html"}
login_failures = {}
login_lock = threading.Lock()


class ValidationError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def local_now():
    return datetime.now(LOCAL_TZ)


def today_iso():
    return local_now().date().isoformat()


def now_iso():
    return local_now().replace(tzinfo=None).isoformat(timespec="seconds")


def as_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def valid_date(value):
    if not value:
        return today_iso()
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValidationError("La fecha no es válida")


def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              order_number INTEGER NOT NULL UNIQUE,
              date TEXT NOT NULL,
              customer TEXT NOT NULL,
              phone TEXT NOT NULL DEFAULT '',
              product TEXT NOT NULL,
              quantity REAL NOT NULL DEFAULT 0,
              unit_price REAL NOT NULL DEFAULT 0,
              total REAL NOT NULL DEFAULT 0,
              deposit REAL NOT NULL DEFAULT 0,
              account TEXT NOT NULL,
              pending REAL NOT NULL DEFAULT 0,
              paid_status TEXT NOT NULL DEFAULT 'partial',
              order_status TEXT NOT NULL DEFAULT 'PENDIENTE DE ENTREGA',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS expenses (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              date TEXT NOT NULL,
              concept TEXT NOT NULL,
              cash REAL NOT NULL DEFAULT 0,
              mp REAL NOT NULL DEFAULT 0,
              account TEXT NOT NULL,
              mer REAL NOT NULL DEFAULT 0,
              marian REAL NOT NULL DEFAULT 0,
              total REAL NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_payments (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              order_id INTEGER NOT NULL,
              date TEXT NOT NULL,
              account TEXT NOT NULL,
              amount REAL NOT NULL DEFAULT 0,
              note TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
            );
            """
        )
        conn.execute(
            """
            INSERT INTO order_payments (order_id, date, account, amount, note, created_at)
            SELECT id, date, account, deposit, 'Seña inicial', created_at
            FROM orders
            WHERE deposit > 0
              AND NOT EXISTS (
                SELECT 1 FROM order_payments WHERE order_payments.order_id = orders.id
              )
            """
        )
        for row in conn.execute("SELECT id FROM orders").fetchall():
            sync_order_amounts(conn, row["id"])


# ---------------------------------------------------------------- validation

def parse_order_number(payload, existing=None):
    raw = payload.get("orderNumber", payload.get("order_number"))
    if (raw is None or str(raw).strip() == "") and existing:
        return int(existing["order_number"])
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        raise ValidationError("El número de orden tiene que ser un número válido")
    if value <= 0:
        raise ValidationError("El número de orden tiene que ser mayor a cero")
    return value


def normalize_order(payload, existing=None, current_paid=0):
    customer = (payload.get("customer") or "").strip()
    product = (payload.get("product") or "").strip()
    if not customer:
        raise ValidationError("Falta el nombre del cliente")
    if not product:
        raise ValidationError("Falta el producto")
    quantity = as_float(payload.get("quantity"))
    unit_price = as_float(payload.get("unitPrice", payload.get("unit_price")))
    if quantity <= 0:
        raise ValidationError("La cantidad tiene que ser mayor a cero")
    if unit_price < 0:
        raise ValidationError("El precio no puede ser negativo")
    account = payload.get("account") or (existing["account"] if existing else "MARIAN MP")
    if account not in ACCOUNTS:
        raise ValidationError("La cuenta elegida no es válida")
    order_status = payload.get("orderStatus", payload.get("order_status")) or "PENDIENTE DE ENTREGA"
    if order_status not in ORDER_STATUSES:
        raise ValidationError("El estado del pedido no es válido")

    total = round(quantity * unit_price, 2)
    paid_status = payload.get("paidStatus", payload.get("paid_status", "partial"))
    payment = as_float(payload.get("deposit"))
    if paid_status == "paid":
        payment = max(total - current_paid, 0)
    if paid_status == "pending":
        payment = 0
    payment = min(max(payment, 0), max(total - current_paid, 0))
    deposit = round(min(current_paid + payment, total), 2)
    pending = round(max(total - deposit, 0), 2)
    if pending <= 0:
        paid_status = "paid"
    elif deposit <= 0:
        paid_status = "pending"
    else:
        paid_status = "partial"

    return {
        "order_number": parse_order_number(payload, existing),
        "date": valid_date(payload.get("date") or payload.get("orderDate")),
        "customer": customer,
        "phone": (payload.get("phone") or "").strip(),
        "product": product,
        "quantity": quantity,
        "unit_price": unit_price,
        "total": total,
        "deposit": deposit,
        "account": account,
        "payment": payment,
        "pending": pending,
        "paid_status": paid_status,
        "order_status": order_status,
    }


def normalize_expense(payload):
    concept = (payload.get("concept") or "").strip()
    if not concept:
        raise ValidationError("Falta el concepto del gasto")
    cash = as_float(payload.get("cash"))
    mp = as_float(payload.get("mp"))
    if cash < 0 or mp < 0:
        raise ValidationError("Los importes no pueden ser negativos")
    total = round(cash + mp, 2)
    if total <= 0:
        raise ValidationError("Cargá un importe en efectivo o MP")
    account = payload.get("account") or "MER"
    if account not in EXPENSE_ACCOUNTS:
        raise ValidationError("La cuenta elegida no es válida")
    mer = total if account == "MER" else total / 2 if account == "COMPARTIDO" else 0
    marian = total if account == "MARIAN" else total / 2 if account == "COMPARTIDO" else 0
    return {
        "date": valid_date(payload.get("date")),
        "concept": concept,
        "cash": cash,
        "mp": mp,
        "account": account,
        "mer": round(mer, 2),
        "marian": round(marian, 2),
        "total": total,
    }


# ---------------------------------------------------------------- payments

def payment_summary(conn, order_id):
    payments = [
        dict(payment)
        for payment in conn.execute(
            "SELECT id, date, account, amount, note FROM order_payments WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
    ]
    by_account = {account: 0 for account in ACCOUNTS}
    cash = mp = total = 0
    for payment in payments:
        amount = as_float(payment["amount"])
        account = payment["account"]
        by_account[account] = by_account.get(account, 0) + amount
        if "MP" in account:
            mp += amount
        else:
            cash += amount
        total += amount
    return {
        "payments": payments,
        "paymentsByAccount": {key: round(value, 2) for key, value in by_account.items()},
        "depositCash": round(cash, 2),
        "depositMp": round(mp, 2),
        "depositTotal": round(total, 2),
    }


def sync_order_amounts(conn, order_id):
    row = conn.execute("SELECT total FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row:
        return
    summary = payment_summary(conn, order_id)
    deposit = round(min(summary["depositTotal"], as_float(row["total"])), 2)
    pending = round(max(as_float(row["total"]) - deposit, 0), 2)
    paid_status = "paid" if pending <= 0 else "partial" if deposit > 0 else "pending"
    conn.execute(
        "UPDATE orders SET deposit = ?, pending = ?, paid_status = ? WHERE id = ?",
        (deposit, pending, paid_status, order_id),
    )


def add_payment(conn, order_id, account, amount):
    amount = round(as_float(amount), 2)
    if amount <= 0:
        return
    conn.execute(
        """
        INSERT INTO order_payments (order_id, date, account, amount, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (order_id, today_iso(), account, amount, "Seña / cobro", now_iso()),
    )


def order_row(row, conn):
    item = dict(row)
    item["orderNumber"] = item.pop("order_number")
    item["unitPrice"] = item.pop("unit_price")
    item["paidStatus"] = item.pop("paid_status")
    item["orderStatus"] = item.pop("order_status")
    item.update(payment_summary(conn, item["id"]))
    return item


# ---------------------------------------------------------------- backups

def backup_to(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    src = db()
    try:
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def daily_backup_loop():
    while True:
        try:
            target = BACKUP_DIR / f"mermarkids-{today_iso()}.sqlite3"
            if not target.exists():
                backup_to(target)
                files = sorted(BACKUP_DIR.glob("mermarkids-*.sqlite3"))
                for old in files[:-BACKUP_KEEP]:
                    old.unlink(missing_ok=True)
        except Exception as error:  # noqa: BLE001 - keep the loop alive
            print(f"No se pudo crear el respaldo automatico: {error}")
        time.sleep(3600)


# ---------------------------------------------------------------- auth

def make_token():
    expires = int(time.time()) + SESSION_DAYS * 86400
    signature = hmac.new(SESSION_SECRET, str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def token_is_valid(token):
    try:
        expires, signature = token.split(".", 1)
        expected = hmac.new(SESSION_SECRET, expires.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected) and int(expires) > time.time()
    except (AttributeError, ValueError):
        return False


def too_many_failures(ip):
    with login_lock:
        count, first = login_failures.get(ip, (0, time.time()))
        if time.time() - first > 600:
            login_failures.pop(ip, None)
            return False
        return count >= 5


def register_failure(ip):
    with login_lock:
        count, first = login_failures.get(ip, (0, time.time()))
        if time.time() - first > 600:
            count, first = 0, time.time()
        login_failures[ip] = (count + 1, first)


# ---------------------------------------------------------------- http

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, format, *args):
        return

    # --- responses
    def send_json(self, payload, status=200, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValidationError("Los datos enviados no son válidos")
        if not isinstance(data, dict):
            raise ValidationError("Los datos enviados no son válidos")
        return data

    # --- auth
    def session_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE:
                return value
        return ""

    def is_authenticated(self):
        return not APP_PASSWORD or token_is_valid(self.session_token())

    # --- routing
    def dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            if method != "GET":
                return self.send_json({"error": "Ruta no encontrada"}, 404)
            return self.serve_static(path)
        try:
            if path == "/api/session" and method == "GET":
                return self.send_json({"authRequired": bool(APP_PASSWORD), "authenticated": self.is_authenticated(), "today": today_iso()})
            if path == "/api/login" and method == "POST":
                return self.login()
            if path == "/api/logout" and method == "POST":
                return self.send_json({"ok": True}, headers={"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
            if not self.is_authenticated():
                return self.send_json({"error": "Tenés que ingresar con la clave"}, 401)
            handler = getattr(self, f"api_{method.lower()}", None)
            if not handler or handler(path, parsed) is False:
                self.send_json({"error": "Ruta no encontrada"}, 404)
        except ValidationError as error:
            self.send_json({"error": str(error)}, 400)
        except sqlite3.IntegrityError:
            self.send_json({"error": "Ya existe un pedido con ese número de orden"}, 409)
        except Exception as error:  # noqa: BLE001
            print(f"Error en {method} {path}: {error}")
            self.send_json({"error": "Ocurrió un error inesperado. Probá de nuevo."}, 500)

    def serve_static(self, path):
        if path in STATIC_FILES:
            self.path = "/" + STATIC_FILES[path]
            return super().do_GET()
        if path.startswith("/assets/") and ".." not in path:
            return super().do_GET()
        self.send_error(404, "No encontrado")

    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def login(self):
        ip = self.client_address[0]
        if not APP_PASSWORD:
            return self.send_json({"ok": True})
        if too_many_failures(ip):
            return self.send_json({"error": "Demasiados intentos. Esperá unos minutos."}, 429)
        password = str(self.read_json().get("password") or "")
        if not hmac.compare_digest(password.encode("utf-8"), APP_PASSWORD.encode("utf-8")):
            register_failure(ip)
            time.sleep(1)
            return self.send_json({"error": "Clave incorrecta"}, 401)
        cookie = f"{SESSION_COOKIE}={make_token()}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Lax"
        self.send_json({"ok": True}, headers={"Set-Cookie": cookie})

    # --- API
    def api_get(self, path, parsed):
        if path == "/api/data":
            with db() as conn:
                orders = [order_row(row, conn) for row in conn.execute("SELECT * FROM orders ORDER BY order_number DESC").fetchall()]
                expenses = [dict(row) for row in conn.execute("SELECT * FROM expenses ORDER BY date DESC, id DESC")]
            return self.send_json({"orders": orders, "expenses": expenses, "today": today_iso()})

        if path == "/api/orders/next":
            with db() as conn:
                value = conn.execute("SELECT COALESCE(MAX(order_number), 56788) + 1 AS next FROM orders").fetchone()["next"]
            return self.send_json({"next": value})

        if path == "/api/orders/find":
            order_number = parse_qs(parsed.query).get("orderNumber", [""])[0]
            with db() as conn:
                row = conn.execute("SELECT * FROM orders WHERE order_number = ?", (order_number,)).fetchone()
                if not row:
                    return self.send_json({"error": "Pedido no encontrado"}, 404)
                return self.send_json(order_row(row, conn))

        if path == "/api/backup":
            tmp = DATA_DIR / f".backup-{int(time.time() * 1000)}.sqlite3"
            try:
                backup_to(tmp)
                body = tmp.read_bytes()
            finally:
                tmp.unlink(missing_ok=True)
            stamp = local_now().strftime("%Y-%m-%d_%H%M")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="mermarkids-respaldo-{stamp}.sqlite3"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return None
        return False

    def api_post(self, path, parsed):
        if path == "/api/orders":
            payload = normalize_order(self.read_json())
            stamp = now_iso()
            with db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO orders (
                      order_number, date, customer, phone, product, quantity, unit_price, total,
                      deposit, account, pending, paid_status, order_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        payload["order_number"], payload["date"], payload["customer"], payload["phone"],
                        payload["product"], payload["quantity"], payload["unit_price"], payload["total"],
                        payload["account"], payload["total"], payload["order_status"], stamp, stamp,
                    ),
                )
                order_id = cur.lastrowid
                add_payment(conn, order_id, payload["account"], payload["payment"])
                sync_order_amounts(conn, order_id)
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                item = order_row(row, conn)
            return self.send_json(item, 201)

        if path == "/api/expenses":
            payload = normalize_expense(self.read_json())
            with db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO expenses (date, concept, cash, mp, account, mer, marian, total, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["date"], payload["concept"], payload["cash"], payload["mp"], payload["account"],
                        payload["mer"], payload["marian"], payload["total"], now_iso(),
                    ),
                )
                row = conn.execute("SELECT * FROM expenses WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self.send_json(dict(row), 201)
        return False

    def api_put(self, path, parsed):
        if path.startswith("/api/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            data = self.read_json()
            with db() as conn:
                existing = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not existing:
                    return self.send_json({"error": "Pedido no encontrado"}, 404)
                current_paid = payment_summary(conn, order_id)["depositTotal"]
                payload = normalize_order(data, existing, current_paid)
                conn.execute(
                    """
                    UPDATE orders
                    SET order_number = ?, date = ?, customer = ?, phone = ?, product = ?, quantity = ?,
                        unit_price = ?, total = ?, account = ?, order_status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload["order_number"], payload["date"], payload["customer"], payload["phone"],
                        payload["product"], payload["quantity"], payload["unit_price"], payload["total"],
                        payload["account"], payload["order_status"], now_iso(), order_id,
                    ),
                )
                add_payment(conn, order_id, payload["account"], payload["payment"])
                sync_order_amounts(conn, order_id)
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                item = order_row(row, conn)
            return self.send_json(item)
        return False

    def api_patch(self, path, parsed):
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["api", "orders"] and parts[3] == "status":
            status = self.read_json().get("orderStatus")
            if status not in ORDER_STATUSES:
                raise ValidationError("El estado del pedido no es válido")
            with db() as conn:
                cur = conn.execute(
                    "UPDATE orders SET order_status = ?, updated_at = ? WHERE id = ?",
                    (status, now_iso(), parts[2]),
                )
                if cur.rowcount == 0:
                    return self.send_json({"error": "Pedido no encontrado"}, 404)
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (parts[2],)).fetchone()
                item = order_row(row, conn)
            return self.send_json(item)
        return False

    def api_delete(self, path, parsed):
        if path.startswith("/api/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            with db() as conn:
                conn.execute("DELETE FROM order_payments WHERE order_id = ?", (order_id,))
                cur = conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
            if cur.rowcount == 0:
                return self.send_json({"error": "El pedido ya no existe"}, 404)
            return self.send_json({"ok": True})

        if path.startswith("/api/expenses/"):
            expense_id = path.rsplit("/", 1)[-1]
            with db() as conn:
                cur = conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
            if cur.rowcount == 0:
                return self.send_json({"error": "El gasto ya no existe"}, 404)
            return self.send_json({"ok": True})
        return False


if __name__ == "__main__":
    init_db()
    threading.Thread(target=daily_backup_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"MerMarKids escuchando en puerto {PORT}")
    if not APP_PASSWORD:
        print("ATENCION: APP_PASSWORD no esta configurada; la app queda abierta sin clave.")
    server.serve_forever()
