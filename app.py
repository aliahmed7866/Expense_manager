from __future__ import annotations

import csv
import io
import os
import re
import secrets
import sqlite3
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for


CATEGORY_COLOURS = {
    "Housing": "#8b5cf6",
    "Bills": "#06b6d4",
    "Food": "#f59e0b",
    "Transport": "#3b82f6",
    "Shopping": "#ec4899",
    "Entertainment": "#f97316",
    "Health": "#10b981",
    "Travel": "#6366f1",
    "Debt payment": "#ef476f",
    "Other": "#64748b",
    "Salary": "#22c55e",
}
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# Starting assumptions from the user's September 2026 home-purchase plan. They live
# in app_settings so an existing database gains the plan without inventing bank
# transactions or lender records. Every figure is editable from the Plan screen.
FINANCIAL_PLAN_DEFAULTS = {
    "plan_gross_salary_pence": "6700000",
    "plan_take_home_pence": "400000",
    "plan_normal_expenses_pence": "170000",
    "plan_travel_fund_pence": "30000",
    "plan_expense_reduction_pence": "50000",
    "plan_current_lisa_pence": "1500000",
    "plan_cash_outside_lisa_pence": "0",
    "plan_card_debt_pence": "1000000",
    "plan_deposit_goal_pence": "3000000",
    "plan_bonus_net_pence": "400000",
    "plan_buying_costs_pence": "0",
    "plan_emergency_buffer_pence": "100000",
    "plan_lisa_one_pence": "400000",
    "plan_lisa_two_pence": "400000",
    "plan_lisa_contributed_current_year_pence": "0",
    "plan_start_month": "2026-10",
    "plan_reduction_month": "2026-11",
    "plan_bonus_month": "2027-03",
    "plan_lisa_one_month": "2027-03",
    "plan_lisa_two_month": "2027-04",
    "plan_target_month": "2027-05",
    "plan_property_price_pence": "0",
    "plan_uk_nation": "",
    "plan_travel_in_expenses": "no",
    "plan_pension_student_pence": "0",
}

PLAN_MONEY_FIELDS = {
    "gross_salary", "take_home", "normal_expenses", "travel_fund",
    "expense_reduction", "current_lisa", "cash_outside_lisa", "card_debt",
    "deposit_goal", "bonus_net", "buying_costs", "emergency_buffer",
    "lisa_one", "lisa_two", "lisa_contributed_current_year", "property_price", "pension_student",
}
PLAN_MONTH_FIELDS = {
    "start_month", "reduction_month", "bonus_month", "lisa_one_month",
    "lisa_two_month", "target_month",
}


def money_to_pence(value: str) -> int:
    try:
        amount = Decimal(value.strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, AttributeError):
        raise ValueError("Enter a valid amount.") from None
    if amount <= 0 or amount > Decimal("99999999.99"):
        raise ValueError("Amount must be greater than zero.")
    return int(amount * 100)


def optional_money_to_pence(value: str | None) -> int:
    if not value or not value.strip():
        return 0
    try:
        amount = Decimal(value.strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError("Enter a valid minimum payment.") from None
    if amount < 0 or amount > Decimal("99999999.99"):
        raise ValueError("Minimum payment cannot be negative.")
    return int(amount * 100)


def nonnegative_money_to_pence(value: str | None, label: str = "Amount") -> int:
    if value is None or not value.strip():
        return 0
    try:
        amount = Decimal(value.strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f"Enter a valid {label.lower()}.") from None
    if amount < 0 or amount > Decimal("99999999.99"):
        raise ValueError(f"{label} cannot be negative.")
    return int(amount * 100)


def apr_to_basis_points(value: str | None) -> int:
    if not value or not value.strip():
        return 0
    try:
        apr = Decimal(value.strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError("Enter a valid APR.") from None
    if apr < 0 or apr > 999:
        raise ValueError("APR must be between 0% and 999%.")
    return int(apr * 100)


def debt_form_values(form) -> dict:
    lender = form.get("lender", "").strip()
    if not lender or len(lender) > 100:
        raise ValueError("Add a lender name (maximum 100 characters).")
    debt_type = form.get("debt_type", "other")
    if debt_type not in {"credit_card", "loan", "overdraft", "bnpl", "priority", "personal", "other"}:
        raise ValueError("Choose a valid debt type.")
    due_raw = form.get("due_day", "").strip()
    due_day = int(due_raw) if due_raw else None
    if due_day is not None and not 1 <= due_day <= 31:
        raise ValueError("Due day must be from 1 to 31.")
    return {
        "lender": lender,
        "debt_type": debt_type,
        "apr_basis_points": apr_to_basis_points(form.get("apr")),
        "minimum_payment_pence": optional_money_to_pence(form.get("minimum_payment")),
        "due_day": due_day,
        "priority": 1 if form.get("priority") == "1" or debt_type == "priority" else 0,
        "notes": form.get("notes", "").strip()[:500],
    }


def valid_month(value: str | None) -> str:
    return value if value and MONTH_RE.fullmatch(value) else date.today().strftime("%Y-%m")


def month_sequence(start: str, end: str) -> list[str]:
    if not MONTH_RE.fullmatch(start or "") or not MONTH_RE.fullmatch(end or "") or start > end:
        raise ValueError("The target month must be the same as or later than the plan start.")
    current = date.fromisoformat(f"{start}-01")
    finish = date.fromisoformat(f"{end}-01")
    result = []
    while current <= finish:
        result.append(current.strftime("%Y-%m"))
        year = current.year + (current.month == 12)
        month = 1 if current.month == 12 else current.month + 1
        current = current.replace(year=year, month=month)
    return result


def build_financial_projection(settings: dict[str, str], tracked_debt_pence: int | None = None) -> dict:
    def amount(name: str) -> int:
        return max(int(settings.get(f"plan_{name}_pence", "0") or 0), 0)

    start = settings["plan_start_month"]
    target = settings["plan_target_month"]
    months = month_sequence(start, target)
    take_home = amount("take_home")
    normal_expenses = amount("normal_expenses")
    travel = 0 if settings.get("plan_travel_in_expenses") == "yes" else amount("travel_fund")
    reduction = amount("expense_reduction")
    debt = max(tracked_debt_pence, 0) if tracked_debt_pence is not None else amount("card_debt")
    used_tracked_debt = tracked_debt_pence is not None
    starting_debt = debt
    lisa = amount("current_lisa")
    cash = amount("cash_outside_lisa")
    total_surplus = 0
    total_debt_paid = 0
    total_lisa_contributed = 0
    timeline = []

    lisa_allowance = 400_000
    first_lisa = min(amount("lisa_one"), max(lisa_allowance - amount("lisa_contributed_current_year"), 0))
    second_lisa = min(amount("lisa_two"), lisa_allowance)
    lisa_events = {
        settings["plan_lisa_one_month"]: first_lisa,
        settings["plan_lisa_two_month"]: second_lisa,
    }
    # If both contributions are assigned to the same month, retain both.
    if settings["plan_lisa_one_month"] == settings["plan_lisa_two_month"]:
        lisa_events[settings["plan_lisa_one_month"]] = first_lisa + second_lisa

    for month in months:
        effective_expenses = max(normal_expenses - (reduction if month >= settings["plan_reduction_month"] else 0), 0)
        surplus = max(take_home - effective_expenses - travel, 0)
        bonus = amount("bonus_net") if month == settings["plan_bonus_month"] else 0
        available = surplus + bonus
        debt_payment = min(debt, available)
        debt -= debt_payment
        available -= debt_payment
        cash += available
        planned_lisa = lisa_events.get(month, 0)
        lisa_contribution = min(planned_lisa, cash)
        cash -= lisa_contribution
        lisa += lisa_contribution + round(lisa_contribution * 0.25)
        total_surplus += surplus
        total_debt_paid += debt_payment
        total_lisa_contributed += lisa_contribution
        timeline.append({
            "month": month,
            "surplus": surplus,
            "bonus": bonus,
            "debt_payment": debt_payment,
            "lisa_contribution": lisa_contribution,
            "house_cash": cash,
            "debt_remaining": debt,
        })

    reserved = amount("buying_costs") + amount("emergency_buffer")
    deposit_pot = lisa + cash
    safe_deposit = lisa + max(cash - reserved, 0)
    goal = amount("deposit_goal")
    warnings = []
    if debt:
        warnings.append("Debt is not projected to be cleared by the target month.")
    if total_lisa_contributed < first_lisa + second_lisa:
        warnings.append("The projected cash flow does not fully fund both planned LISA contributions.")
    if amount("lisa_one") > first_lisa:
        warnings.append("The first planned LISA contribution exceeds the remaining £4,000 working allowance.")
    if amount("buying_costs") == 0:
        warnings.append("Buying costs are still unset, so the safe-deposit figure is incomplete.")
    if safe_deposit < goal:
        warnings.append("The deposit goal is not yet covered after the current safety reserves.")

    debt_free_month = next((row["month"] for row in timeline if row["debt_remaining"] == 0), None)
    return {
        "timeline": timeline,
        "target_month": target,
        "starting_debt": starting_debt,
        "used_tracked_debt": used_tracked_debt,
        "debt_remaining": debt,
        "debt_free_month": debt_free_month,
        "total_surplus": total_surplus,
        "total_debt_paid": total_debt_paid,
        "lisa": lisa,
        "cash": cash,
        "deposit_pot": deposit_pot,
        "safe_deposit": safe_deposit,
        "goal": goal,
        "gap": max(goal - safe_deposit, 0),
        "ahead": max(safe_deposit - goal, 0),
        "reserved": reserved,
        "monthly_surplus_before": max(take_home - normal_expenses - travel, 0),
        "monthly_surplus_after": max(take_home - max(normal_expenses - reduction, 0) - travel, 0),
        "warnings": warnings,
    }


def next_recurring_date(current: date, cadence: str) -> date:
    if cadence == "weekly":
        return current + timedelta(days=7)
    if cadence == "monthly":
        year = current.year + (1 if current.month == 12 else 0)
        month = 1 if current.month == 12 else current.month + 1
        return current.replace(year=year, month=month, day=min(current.day, monthrange(year, month)[1]))
    raise ValueError("Choose a valid repeat frequency.")


def recurring_occurrence_count(first_due: date, cadence: str, start: date, end: date) -> int:
    """Count nominal occurrences in the inclusive window without posting them."""
    if first_due > end or start > end:
        return 0
    if cadence == "weekly":
        first_week = (max(0, (start - first_due).days) + 6) // 7
        last_week = (end - first_due).days // 7
        return max(0, last_week - first_week + 1)

    # Follow the existing month-end clipping until the day is stable, then
    # jump to the current month rather than looping over years of missed dates.
    while first_due < start and first_due.day > 28:
        first_due = next_recurring_date(first_due, cadence)
    if first_due < start:
        first_due = start.replace(day=first_due.day)
        if first_due < start:
            if (first_due.year, first_due.month) == (end.year, end.month):
                return 0
            first_due = next_recurring_date(first_due, cadence)

    count = 0
    while first_due <= end:
        count += 1
        if (first_due.year, first_due.month) == (end.year, end.month):
            break
        first_due = next_recurring_date(first_due, cadence)
    return count


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("EXPENSE_SECRET_KEY") or secrets.token_urlsafe(32),
        DATABASE=os.environ.get(
            "EXPENSE_DB_PATH",
            str(Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "expense-manager" / "expenses.sqlite3"),
        ),
    )
    if test_config:
        app.config.update(test_config)

    def db() -> sqlite3.Connection:
        connection = sqlite3.connect(app.config["DATABASE"])
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    def init_db() -> None:
        path = Path(app.config["DATABASE"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with db() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS categories (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    kind TEXT NOT NULL CHECK (kind IN ('expense', 'income')),
                    colour TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY,
                    occurred_on TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('expense', 'income')),
                    amount_pence INTEGER NOT NULL CHECK (amount_pence > 0),
                    merchant TEXT NOT NULL,
                    category_id INTEGER NOT NULL REFERENCES categories(id),
                    payment_method TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(occurred_on DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category_id);
                CREATE TABLE IF NOT EXISTS budgets (
                    month TEXT NOT NULL,
                    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                    amount_pence INTEGER NOT NULL CHECK (amount_pence > 0),
                    PRIMARY KEY (month, category_id)
                );
                CREATE TABLE IF NOT EXISTS debts (
                    id INTEGER PRIMARY KEY,
                    lender TEXT NOT NULL,
                    starting_balance_pence INTEGER NOT NULL CHECK (starting_balance_pence > 0),
                    notes TEXT NOT NULL DEFAULT '',
                    created_on TEXT NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS debt_payments (
                    id INTEGER PRIMARY KEY,
                    debt_id INTEGER NOT NULL REFERENCES debts(id) ON DELETE CASCADE,
                    transaction_id INTEGER NOT NULL UNIQUE REFERENCES transactions(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_debt_payments_debt ON debt_payments(debt_id);
                CREATE TABLE IF NOT EXISTS recurring_entries (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('expense', 'income')),
                    amount_pence INTEGER NOT NULL CHECK (amount_pence > 0),
                    merchant TEXT NOT NULL,
                    category_id INTEGER NOT NULL REFERENCES categories(id),
                    cadence TEXT NOT NULL CHECK (cadence IN ('weekly', 'monthly')),
                    next_due TEXT NOT NULL,
                    payment_method TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                    last_posted_on TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_recurring_due ON recurring_entries(active, next_due);
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            debt_columns = {row["name"] for row in connection.execute("PRAGMA table_info(debts)")}
            migrations = {
                "debt_type": "TEXT NOT NULL DEFAULT 'other'",
                "apr_basis_points": "INTEGER NOT NULL DEFAULT 0",
                "minimum_payment_pence": "INTEGER NOT NULL DEFAULT 0",
                "due_day": "INTEGER",
                "priority": "INTEGER NOT NULL DEFAULT 0",
            }
            for column, definition in migrations.items():
                if column not in debt_columns:
                    connection.execute(f"ALTER TABLE debts ADD COLUMN {column} {definition}")
            connection.execute(
                "INSERT OR IGNORE INTO app_settings(key, value) VALUES ('debt_strategy', 'avalanche')"
            )
            connection.executemany(
                "INSERT OR IGNORE INTO app_settings(key, value) VALUES (?, ?)",
                FINANCIAL_PLAN_DEFAULTS.items(),
            )
            for name, colour in CATEGORY_COLOURS.items():
                kind = "income" if name == "Salary" else "expense"
                connection.execute(
                    "INSERT OR IGNORE INTO categories(name, kind, colour) VALUES (?, ?, ?)",
                    (name, kind, colour),
                )

    def csrf_token() -> str:
        session.setdefault("csrf_token", secrets.token_urlsafe(24))
        return session["csrf_token"]

    @app.before_request
    def protect_forms():
        if request.method == "POST":
            supplied = request.form.get("csrf_token", "")
            expected = session.get("csrf_token", "")
            if not supplied or not expected or not secrets.compare_digest(supplied, expected):
                abort(400, "Invalid or expired form token. Refresh and try again.")

    @app.context_processor
    def template_helpers():
        return {"csrf_token": csrf_token, "today": date.today().isoformat()}

    @app.template_filter("money")
    def money(value: int | None) -> str:
        return f"£{(value or 0) / 100:,.2f}"

    @app.get("/")
    def dashboard():
        month = valid_month(request.args.get("month"))
        forecast_start = date.today()
        forecast_end = forecast_start + timedelta(days=30)
        upcoming = []
        schedule_count = overdue_count = scheduled_net = 0
        with db() as connection:
            totals = connection.execute(
                """SELECT
                    COALESCE(SUM(CASE WHEN kind='income' THEN amount_pence END), 0) income,
                    COALESCE(SUM(CASE WHEN kind='expense' THEN amount_pence END), 0) expense
                   FROM transactions WHERE substr(occurred_on, 1, 7)=?""",
                (month,),
            ).fetchone()
            categories = connection.execute(
                """SELECT c.name, c.colour, SUM(t.amount_pence) amount_pence
                   FROM transactions t JOIN categories c ON c.id=t.category_id
                   WHERE t.kind='expense' AND substr(t.occurred_on, 1, 7)=?
                   GROUP BY c.id ORDER BY amount_pence DESC""",
                (month,),
            ).fetchall()
            budget = connection.execute(
                "SELECT COALESCE(SUM(amount_pence), 0) total FROM budgets WHERE month=?", (month,)
            ).fetchone()["total"]
            recent = connection.execute(
                """SELECT t.*, c.name category, c.colour FROM transactions t
                   JOIN categories c ON c.id=t.category_id
                   ORDER BY occurred_on DESC, t.id DESC LIMIT 8"""
            ).fetchall()
            days = connection.execute(
                """SELECT occurred_on day, SUM(amount_pence) amount_pence FROM transactions
                   WHERE kind='expense' AND substr(occurred_on, 1, 7)=?
                   GROUP BY occurred_on ORDER BY occurred_on""",
                (month,),
            ).fetchall()
            debt_summary = connection.execute(
                """SELECT COALESCE(SUM(d.starting_balance_pence), 0) starting,
                    COALESCE(SUM((SELECT COALESCE(SUM(t.amount_pence), 0)
                        FROM debt_payments dp JOIN transactions t ON t.id=dp.transaction_id
                        WHERE dp.debt_id=d.id)), 0) paid
                   FROM debts d WHERE d.archived=0"""
            ).fetchone()
            schedules = connection.execute(
                """SELECT r.id, r.kind, r.amount_pence, r.merchant, r.cadence, r.next_due, c.colour
                   FROM recurring_entries r
                   JOIN categories c ON c.id=r.category_id
                   WHERE r.active=1 AND r.next_due<=?
                   ORDER BY r.next_due, r.id""",
                (forecast_end.isoformat(),),
            )
            for row in schedules:
                due = date.fromisoformat(row["next_due"])
                schedule_count += 1
                overdue_count += due < forecast_start
                occurrences = recurring_occurrence_count(due, row["cadence"], forecast_start, forecast_end)
                amount = row["amount_pence"] if row["kind"] == "income" else -row["amount_pence"]
                scheduled_net += amount * occurrences
                if len(upcoming) < 6:
                    upcoming.append(row)
            lifetime_balance = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN kind='income' THEN amount_pence ELSE -amount_pence END), 0)
                   FROM transactions"""
            ).fetchone()[0]
            transaction_count = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            plan_settings = {
                row["key"]: row["value"]
                for row in connection.execute(
                    "SELECT key, value FROM app_settings WHERE key LIKE 'plan_%'"
                )
            }
        for key, value in FINANCIAL_PLAN_DEFAULTS.items():
            plan_settings.setdefault(key, value)
        tracked_debt = (
            max(debt_summary["starting"] - debt_summary["paid"], 0)
            if debt_summary["starting"] > 0 else None
        )
        financial_projection = build_financial_projection(plan_settings, tracked_debt)
        highest = max((row["amount_pence"] for row in days), default=1)
        category_total = sum(row["amount_pence"] for row in categories) or 1
        return render_template(
            "dashboard.html", month=month, totals=totals, budget=budget, recent=recent,
            categories=categories, category_total=category_total, days=days, highest=highest,
            debt_summary=debt_summary,
            upcoming=upcoming,
            schedule_count=schedule_count,
            overdue_count=overdue_count,
            forecast_start_iso=forecast_start.isoformat(),
            forecast_end=forecast_end,
            scheduled_net=scheduled_net,
            projected_balance=lifetime_balance + scheduled_net,
            first_run=transaction_count == 0 and debt_summary["starting"] == 0,
            financial_projection=financial_projection,
        )

    @app.route("/transactions", methods=["GET", "POST"])
    def transactions():
        if request.method == "POST":
            try:
                kind = request.form.get("kind", "expense")
                if kind not in {"expense", "income"}:
                    raise ValueError("Choose a valid transaction type.")
                amount = money_to_pence(request.form.get("amount", ""))
                occurred_on = date.fromisoformat(request.form.get("occurred_on", ""))
                merchant = request.form.get("merchant", "").strip()
                category_id = int(request.form.get("category_id", ""))
                if not merchant or len(merchant) > 100:
                    raise ValueError("Add a merchant or description (maximum 100 characters).")
                with db() as connection:
                    category = connection.execute(
                        "SELECT id FROM categories WHERE id=? AND kind=?", (category_id, kind)
                    ).fetchone()
                    if not category:
                        raise ValueError("Choose a category matching the transaction type.")
                    connection.execute(
                        """INSERT INTO transactions
                           (occurred_on, kind, amount_pence, merchant, category_id, payment_method, notes)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (occurred_on.isoformat(), kind, amount, merchant, category_id,
                         request.form.get("payment_method", "").strip()[:40],
                         request.form.get("notes", "").strip()[:500]),
                    )
                flash("Transaction saved.", "success")
                return redirect(url_for("transactions", month=occurred_on.strftime("%Y-%m")))
            except (ValueError, TypeError) as exc:
                flash(str(exc), "error")

        month = valid_month(request.args.get("month"))
        query = request.args.get("q", "").strip()[:100]
        kind_filter = request.args.get("kind", "")
        add_kind = request.args.get("add_kind", "expense")
        if add_kind not in {"expense", "income"}:
            add_kind = "expense"
        clauses = ["substr(t.occurred_on, 1, 7)=?"]
        params: list[object] = [month]
        if kind_filter in {"expense", "income"}:
            clauses.append("t.kind=?")
            params.append(kind_filter)
        if query:
            clauses.append("(t.merchant LIKE ? OR t.notes LIKE ? OR c.name LIKE ?)")
            params.extend([f"%{query}%"] * 3)
        with db() as connection:
            rows = connection.execute(
                f"""SELECT t.*, c.name category, c.colour FROM transactions t
                    JOIN categories c ON c.id=t.category_id
                    WHERE {' AND '.join(clauses)} ORDER BY t.occurred_on DESC, t.id DESC""",
                params,
            ).fetchall()
            categories = connection.execute("SELECT * FROM categories ORDER BY kind, name").fetchall()
        return render_template(
            "transactions.html", rows=rows, categories=categories, month=month,
            query=query, kind_filter=kind_filter, add_kind=add_kind,
        )

    @app.post("/transactions/<int:transaction_id>/delete")
    def delete_transaction(transaction_id: int):
        with db() as connection:
            connection.execute("DELETE FROM transactions WHERE id=?", (transaction_id,))
        flash("Transaction deleted.", "success")
        return redirect(request.form.get("next") or url_for("transactions"))

    @app.route("/recurring", methods=["GET", "POST"])
    def recurring():
        if request.method == "POST":
            try:
                kind = request.form.get("kind", "expense")
                if kind not in {"expense", "income"}:
                    raise ValueError("Choose a valid entry type.")
                amount = money_to_pence(request.form.get("amount", ""))
                merchant = request.form.get("merchant", "").strip()
                if not merchant or len(merchant) > 100:
                    raise ValueError("Add a name (maximum 100 characters).")
                category_id = int(request.form.get("category_id", ""))
                cadence = request.form.get("cadence", "monthly")
                if cadence not in {"weekly", "monthly"}:
                    raise ValueError("Choose a valid repeat frequency.")
                next_due = date.fromisoformat(request.form.get("next_due", ""))
                with db() as connection:
                    category = connection.execute(
                        "SELECT id FROM categories WHERE id=? AND kind=?",
                        (category_id, kind),
                    ).fetchone()
                    if not category:
                        raise ValueError("Choose a category matching the entry type.")
                    connection.execute(
                        """INSERT INTO recurring_entries
                           (kind,amount_pence,merchant,category_id,cadence,next_due,payment_method,notes)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            kind, amount, merchant, category_id, cadence, next_due.isoformat(),
                            request.form.get("payment_method", "").strip()[:40],
                            request.form.get("notes", "").strip()[:500],
                        ),
                    )
                flash("Recurring entry saved.", "success")
                return redirect(url_for("recurring"))
            except (ValueError, TypeError) as exc:
                flash(str(exc), "error")
        with db() as connection:
            rows = connection.execute(
                """SELECT r.*,c.name category,c.colour FROM recurring_entries r
                   JOIN categories c ON c.id=r.category_id
                   WHERE r.active=1 ORDER BY r.next_due,r.id"""
            ).fetchall()
            categories = connection.execute("SELECT * FROM categories ORDER BY kind,name").fetchall()
        return render_template("recurring.html", rows=rows, categories=categories)

    @app.post("/recurring/<int:entry_id>/post")
    def post_recurring(entry_id: int):
        with db() as connection:
            entry = connection.execute(
                "SELECT * FROM recurring_entries WHERE id=? AND active=1",
                (entry_id,),
            ).fetchone()
            if not entry:
                abort(404)
            scheduled = date.fromisoformat(entry["next_due"])
            occurred_on = min(scheduled, date.today())
            connection.execute(
                """INSERT INTO transactions
                   (occurred_on,kind,amount_pence,merchant,category_id,payment_method,notes)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    occurred_on.isoformat(), entry["kind"], entry["amount_pence"],
                    entry["merchant"], entry["category_id"], entry["payment_method"],
                    entry["notes"],
                ),
            )
            connection.execute(
                "UPDATE recurring_entries SET next_due=?,last_posted_on=? WHERE id=?",
                (next_recurring_date(scheduled, entry["cadence"]).isoformat(),
                 date.today().isoformat(), entry_id),
            )
        flash("Entry recorded and next date scheduled.", "success")
        return redirect(request.form.get("next") or url_for("recurring"))

    @app.post("/recurring/<int:entry_id>/skip")
    def skip_recurring(entry_id: int):
        with db() as connection:
            entry = connection.execute(
                "SELECT next_due,cadence FROM recurring_entries WHERE id=? AND active=1",
                (entry_id,),
            ).fetchone()
            if not entry:
                abort(404)
            next_due = next_recurring_date(date.fromisoformat(entry["next_due"]), entry["cadence"])
            connection.execute(
                "UPDATE recurring_entries SET next_due=? WHERE id=?",
                (next_due.isoformat(), entry_id),
            )
        flash("Occurrence skipped.", "success")
        return redirect(request.form.get("next") or url_for("recurring"))

    @app.post("/recurring/<int:entry_id>/delete")
    def delete_recurring(entry_id: int):
        with db() as connection:
            changed = connection.execute(
                "UPDATE recurring_entries SET active=0 WHERE id=? AND active=1",
                (entry_id,),
            ).rowcount
        if not changed:
            abort(404)
        flash("Recurring entry removed.", "success")
        return redirect(url_for("recurring"))

    @app.route("/budgets", methods=["GET", "POST"])
    def budgets():
        month = valid_month(request.values.get("month"))
        if request.method == "POST":
            try:
                category_id = int(request.form.get("category_id", ""))
                amount = money_to_pence(request.form.get("amount", ""))
                with db() as connection:
                    exists = connection.execute(
                        "SELECT id FROM categories WHERE id=? AND kind='expense'", (category_id,)
                    ).fetchone()
                    if not exists:
                        raise ValueError("Choose a valid expense category.")
                    connection.execute(
                        """INSERT INTO budgets(month, category_id, amount_pence) VALUES (?, ?, ?)
                           ON CONFLICT(month, category_id) DO UPDATE SET amount_pence=excluded.amount_pence""",
                        (month, category_id, amount),
                    )
                flash("Budget updated.", "success")
                return redirect(url_for("budgets", month=month))
            except (ValueError, TypeError) as exc:
                flash(str(exc), "error")
        with db() as connection:
            rows = connection.execute(
                """SELECT c.id, c.name, c.colour, COALESCE(b.amount_pence, 0) budget,
                    COALESCE(SUM(t.amount_pence), 0) spent
                   FROM categories c
                   LEFT JOIN budgets b ON b.category_id=c.id AND b.month=?
                   LEFT JOIN transactions t ON t.category_id=c.id AND t.kind='expense'
                       AND substr(t.occurred_on, 1, 7)=?
                   WHERE c.kind='expense' GROUP BY c.id ORDER BY c.name""",
                (month, month),
            ).fetchall()
        return render_template("budgets.html", rows=rows, month=month)

    @app.post("/budgets/<int:category_id>/delete")
    def delete_budget(category_id: int):
        month = valid_month(request.form.get("month"))
        with db() as connection:
            connection.execute("DELETE FROM budgets WHERE month=? AND category_id=?", (month, category_id))
        flash("Budget removed.", "success")
        return redirect(url_for("budgets", month=month))

    @app.route("/plan", methods=["GET", "POST"])
    def financial_plan():
        if request.method == "POST":
            try:
                updates: dict[str, str] = {}
                for field in PLAN_MONEY_FIELDS:
                    updates[f"plan_{field}_pence"] = str(
                        nonnegative_money_to_pence(request.form.get(field), field.replace("_", " ").title())
                    )
                for field in PLAN_MONTH_FIELDS:
                    value = request.form.get(field, "")
                    if not MONTH_RE.fullmatch(value):
                        raise ValueError(f"Choose a valid {field.replace('_', ' ')}.")
                    updates[f"plan_{field}"] = value
                month_sequence(updates["plan_start_month"], updates["plan_target_month"])
                travel_in_expenses = request.form.get("travel_in_expenses", "no")
                if travel_in_expenses not in {"yes", "no"}:
                    raise ValueError("Choose whether travel is included in normal expenses.")
                updates["plan_travel_in_expenses"] = travel_in_expenses
                updates["plan_uk_nation"] = request.form.get("uk_nation", "").strip()[:40]
                with db() as connection:
                    connection.executemany(
                        """INSERT INTO app_settings(key, value) VALUES (?, ?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                        updates.items(),
                    )
                flash("Home plan updated with your latest figures.", "success")
                return redirect(url_for("financial_plan"))
            except (ValueError, TypeError) as exc:
                flash(str(exc), "error")

        with db() as connection:
            settings = {
                row["key"]: row["value"]
                for row in connection.execute(
                    "SELECT key, value FROM app_settings WHERE key LIKE 'plan_%'"
                )
            }
            tracked_debt_row = connection.execute(
                """SELECT COUNT(*) debt_count, COALESCE(SUM(d.starting_balance_pence - COALESCE((
                       SELECT SUM(t.amount_pence) FROM debt_payments dp
                       JOIN transactions t ON t.id=dp.transaction_id WHERE dp.debt_id=d.id
                   ), 0)), 0) outstanding FROM debts d WHERE d.archived=0"""
            ).fetchone()
        for key, value in FINANCIAL_PLAN_DEFAULTS.items():
            settings.setdefault(key, value)
        tracked_debt = max(tracked_debt_row["outstanding"], 0) if tracked_debt_row["debt_count"] else None
        projection = build_financial_projection(settings, tracked_debt)
        values = {
            field: int(settings[f"plan_{field}_pence"]) / 100
            for field in PLAN_MONEY_FIELDS
        }
        values.update({field: settings[f"plan_{field}"] for field in PLAN_MONTH_FIELDS})
        values["uk_nation"] = settings.get("plan_uk_nation", "")
        values["travel_in_expenses"] = settings.get("plan_travel_in_expenses", "no")
        return render_template("plan.html", values=values, projection=projection)

    @app.route("/debts", methods=["GET", "POST"])
    def debts():
        if request.method == "POST":
            try:
                values = debt_form_values(request.form)
                balance = money_to_pence(request.form.get("balance", ""))
                with db() as connection:
                    connection.execute(
                        """INSERT INTO debts
                           (lender, starting_balance_pence, notes, created_on, debt_type,
                            apr_basis_points, minimum_payment_pence, due_day, priority)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (values["lender"], balance, values["notes"], date.today().isoformat(),
                         values["debt_type"], values["apr_basis_points"], values["minimum_payment_pence"],
                         values["due_day"], values["priority"]),
                    )
                flash("Debt added.", "success")
                return redirect(url_for("debts"))
            except ValueError as exc:
                flash(str(exc), "error")

        current_month = date.today().strftime("%Y-%m")
        with db() as connection:
            raw_rows = connection.execute(
                """SELECT d.*, COALESCE(SUM(t.amount_pence), 0) paid_pence,
                    d.starting_balance_pence - COALESCE(SUM(t.amount_pence), 0) outstanding_pence,
                    COALESCE(SUM(CASE WHEN substr(t.occurred_on, 1, 7)=? THEN t.amount_pence ELSE 0 END), 0) monthly_paid_pence,
                    COUNT(dp.id) payment_count
                   FROM debts d
                   LEFT JOIN debt_payments dp ON dp.debt_id=d.id
                   LEFT JOIN transactions t ON t.id=dp.transaction_id
                   WHERE d.archived=0 GROUP BY d.id""",
                (current_month,),
            ).fetchall()
            cash = connection.execute(
                """SELECT COALESCE(SUM(CASE WHEN kind='income' THEN amount_pence ELSE -amount_pence END), 0)
                   available FROM transactions"""
            ).fetchone()["available"]
            history = connection.execute(
                """SELECT dp.id, d.lender, t.occurred_on, t.amount_pence
                   FROM debt_payments dp JOIN debts d ON d.id=dp.debt_id
                   JOIN transactions t ON t.id=dp.transaction_id
                   ORDER BY t.occurred_on DESC, dp.id DESC LIMIT 12"""
            ).fetchall()
            strategy = connection.execute(
                "SELECT value FROM app_settings WHERE key='debt_strategy'"
            ).fetchone()["value"]
        rows = [dict(row) for row in raw_rows]
        if strategy not in {"avalanche", "snowball"}:
            strategy = "avalanche"
        def strategy_key(row):
            strategy_value = -row["apr_basis_points"] if strategy == "avalanche" else row["outstanding_pence"]
            return (0 if row["priority"] else 1, strategy_value, row["outstanding_pence"], row["id"])
        rows.sort(key=strategy_key)
        today_date = date.today()
        minimum_required = 0
        for row in rows:
            row["minimum_remaining_pence"] = max(
                min(row["minimum_payment_pence"], row["outstanding_pence"]) - row["monthly_paid_pence"], 0
            )
            minimum_required += row["minimum_remaining_pence"]
            row["due_status"] = ""
            row["due_tone"] = ""
            if row["due_day"] and row["minimum_remaining_pence"]:
                last_day = monthrange(today_date.year, today_date.month)[1]
                due_date = date(today_date.year, today_date.month, min(row["due_day"], last_day))
                days_until = (due_date - today_date).days
                if days_until < 0:
                    row["due_status"], row["due_tone"] = "Minimum overdue", "danger"
                elif days_until == 0:
                    row["due_status"], row["due_tone"] = "Minimum due today", "warning"
                elif days_until <= 7:
                    row["due_status"], row["due_tone"] = f"Minimum due in {days_until} days", "warning"
            elif row["minimum_payment_pence"] and not row["minimum_remaining_pence"]:
                row["due_status"], row["due_tone"] = "This month’s minimum covered", "success"
        total_starting = sum(row["starting_balance_pence"] for row in rows)
        total_paid = sum(row["paid_pence"] for row in rows)
        available_income = max(cash, 0)
        target = next((row for row in rows if row["outstanding_pence"] > 0), None)
        return render_template(
            "debts.html", rows=rows, history=history, available_income=available_income,
            total_starting=total_starting, total_paid=total_paid,
            total_outstanding=max(total_starting - total_paid, 0),
            minimum_required=minimum_required, minimum_shortfall=max(minimum_required - available_income, 0),
            strategy=strategy, target=target,
        )

    @app.post("/debts/strategy")
    def set_debt_strategy():
        strategy = request.form.get("strategy", "")
        if strategy not in {"avalanche", "snowball"}:
            abort(400, "Unsupported debt strategy.")
        with db() as connection:
            connection.execute(
                """INSERT INTO app_settings(key, value) VALUES ('debt_strategy', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (strategy,),
            )
        flash("Payoff strategy updated.", "success")
        return redirect(url_for("debts"))

    @app.post("/debts/<int:debt_id>/edit")
    def edit_debt(debt_id: int):
        try:
            values = debt_form_values(request.form)
            current_balance = money_to_pence(request.form.get("balance", ""))
            with db() as connection:
                paid = connection.execute(
                    """SELECT COALESCE(SUM(t.amount_pence), 0) paid FROM debt_payments dp
                       JOIN transactions t ON t.id=dp.transaction_id WHERE dp.debt_id=?""",
                    (debt_id,),
                ).fetchone()["paid"]
                updated = connection.execute(
                    """UPDATE debts SET lender=?, starting_balance_pence=?, notes=?, debt_type=?,
                       apr_basis_points=?, minimum_payment_pence=?, due_day=?, priority=?
                       WHERE id=? AND archived=0""",
                    (values["lender"], current_balance + paid, values["notes"], values["debt_type"],
                     values["apr_basis_points"], values["minimum_payment_pence"], values["due_day"],
                     values["priority"], debt_id),
                )
                if not updated.rowcount:
                    raise ValueError("Debt not found.")
            flash("Debt details updated.", "success")
        except (ValueError, TypeError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("debts"))

    @app.post("/debts/<int:debt_id>/pay")
    def pay_debt(debt_id: int):
        try:
            amount = money_to_pence(request.form.get("amount", ""))
            paid_on = date.fromisoformat(request.form.get("paid_on", ""))
            if paid_on > date.today():
                raise ValueError("Debt payments cannot be dated in the future.")
            with db() as connection:
                connection.execute("BEGIN IMMEDIATE")
                debt = connection.execute(
                    """SELECT d.*, d.starting_balance_pence - COALESCE(SUM(t.amount_pence), 0) outstanding
                       FROM debts d LEFT JOIN debt_payments dp ON dp.debt_id=d.id
                       LEFT JOIN transactions t ON t.id=dp.transaction_id
                       WHERE d.id=? AND d.archived=0 GROUP BY d.id""",
                    (debt_id,),
                ).fetchone()
                if not debt:
                    raise ValueError("Debt not found.")
                available = connection.execute(
                    """SELECT COALESCE(SUM(CASE WHEN kind='income' THEN amount_pence ELSE -amount_pence END), 0)
                       FROM transactions"""
                ).fetchone()[0]
                if amount > debt["outstanding"]:
                    raise ValueError("Payment cannot be more than the outstanding balance.")
                if amount > max(available, 0):
                    raise ValueError("Not enough available income. Add income or reduce the payment.")
                category_id = connection.execute(
                    "SELECT id FROM categories WHERE name='Debt payment' AND kind='expense'"
                ).fetchone()["id"]
                cursor = connection.execute(
                    """INSERT INTO transactions
                       (occurred_on, kind, amount_pence, merchant, category_id, payment_method, notes)
                       VALUES (?, 'expense', ?, ?, ?, ?, ?)""",
                    (paid_on.isoformat(), amount, f'Debt payment · {debt["lender"]}', category_id,
                     request.form.get("payment_method", "").strip()[:40], "Linked debt repayment"),
                )
                connection.execute(
                    "INSERT INTO debt_payments(debt_id, transaction_id) VALUES (?, ?)",
                    (debt_id, cursor.lastrowid),
                )
            flash(f'Payment to {debt["lender"]} recorded.', "success")
        except (ValueError, TypeError) as exc:
            flash(str(exc), "error")
        return redirect(url_for("debts"))

    @app.post("/debt-payments/<int:payment_id>/delete")
    def delete_debt_payment(payment_id: int):
        with db() as connection:
            payment = connection.execute(
                "SELECT transaction_id FROM debt_payments WHERE id=?", (payment_id,)
            ).fetchone()
            if payment:
                connection.execute("DELETE FROM transactions WHERE id=?", (payment["transaction_id"],))
                flash("Debt payment undone and income returned to the available pool.", "success")
        return redirect(url_for("debts"))

    @app.post("/debts/<int:debt_id>/archive")
    def archive_debt(debt_id: int):
        with db() as connection:
            connection.execute("UPDATE debts SET archived=1 WHERE id=?", (debt_id,))
        flash("Debt archived.", "success")
        return redirect(url_for("debts"))

    @app.get("/export.csv")
    def export_csv():
        with db() as connection:
            rows = connection.execute(
                """SELECT t.occurred_on, t.kind, t.amount_pence, t.merchant, c.name category,
                    t.payment_method, t.notes FROM transactions t
                   JOIN categories c ON c.id=t.category_id ORDER BY t.occurred_on DESC, t.id DESC"""
            ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["date", "type", "amount_gbp", "merchant", "category", "payment_method", "notes"])
        for row in rows:
            writer.writerow([row["occurred_on"], row["kind"], f'{row["amount_pence"] / 100:.2f}',
                             row["merchant"], row["category"], row["payment_method"], row["notes"]])
        return Response(
            output.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=expenses-{date.today().isoformat()}.csv"},
        )

    @app.get("/service-worker.js")
    def service_worker():
        response = app.send_static_file("service-worker.js")
        response.headers["Content-Type"] = "application/javascript"
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.get("/health")
    def health():
        try:
            with db() as connection:
                connection.execute("SELECT 1").fetchone()
            return {"ok": True, "service": "expense-manager", "database": "ready"}
        except sqlite3.Error:
            return {"ok": False, "service": "expense-manager", "database": "unavailable"}, 503

    init_db()
    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("EXPENSE_BIND_HOST", "127.0.0.1"),
        port=int(os.environ.get("EXPENSE_PORT", "8082")),
        debug=False,
    )
