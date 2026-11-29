"""Markdown report of a migration run, written for the owner's review before the cutover.

The report holds personal data (titles, amounts, account names), so it is written with
mode 600 and never inside the repository. Headings are in Spanish, like the owner.
"""

import os
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.accounts.domain import AccountType
from app.currencies.domain import Money, format_rate
from app.migration.errors import MigrationError
from app.migration.rules import DEBT_RULES, LEGACY_CURRENCY, SAVING_RULES, Issue, Rule
from app.migration.service import (
    AdjustmentAction,
    MigrationResult,
    RecordOutcome,
    Status,
)
from app.transactions.domain import TransactionKind

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Zero-balance legacy accounts without movements in this many days are suggested for archiving.
IDLE_DAYS = 90

RULE_LABELS = {
    Rule.INCOME: "Ingreso",
    Rule.EXPENSE: "Gasto",
    Rule.EXPENSE_TRANSFER: "Gasto con destino → transferencia",
    Rule.CARD_PAYMENT: "Gasto con destino tarjeta → pago de tarjeta",
    Rule.TRANSFER: "Transferencia",
    Rule.SAVING_TRANSFER: "Ahorro con destino → transferencia",
    Rule.SAVING_RULE_TRANSFER: "Ahorro sin destino → transferencia (regla)",
    Rule.SAVING_RULE_EXPENSE: "Ahorro sin destino → gasto (regla)",
    Rule.SAVING_FALLBACK: "Ahorro sin destino → gasto (respaldo)",
    Rule.DEBT_FINANCIAL_COST: "Pago de deuda → costo financiero",
    Rule.DEBT_LOAN: "Pago de deuda → cuota de crédito",
    Rule.DEBT_RECLASSIFIED: "Pago de deuda → otra categoría (regla por título)",
    Rule.DEBT_FALLBACK: "Pago de deuda → sin clasificar (respaldo)",
    Rule.OVERRIDE: "Override por id",
    Rule.EXCLUDED: "Excluido por anomalía",
}

ISSUE_LABELS = {
    Issue.NON_POSITIVE_AMOUNT: "Monto cero o negativo",
    Issue.INVALID_DATE: "Fecha inválida",
    Issue.FUTURE_DATE: "Fecha posterior al corte",
    Issue.UNKNOWN_TYPE: "Tipo desconocido",
    Issue.MISSING_ACCOUNT: "Falta la cuenta origen o destino",
    Issue.SAME_ACCOUNT: "Transferencia a la misma cuenta",
    Issue.ZERO_AFTER_CONVERSION: "Monto cero al convertir a la moneda de la cuenta",
    Issue.MISSING_CATEGORY: "Sin categoría",
    Issue.CATEGORY_KIND_MISMATCH: "Categoría del tipo contrario (ingreso/gasto)",
    Issue.INCOME_TO_CREDIT_CARD: "Ingreso que entra a una tarjeta",
}

KIND_LABELS = {
    TransactionKind.INCOME: "Ingreso",
    TransactionKind.EXPENSE: "Gasto",
    TransactionKind.REFUND: "Devolución",
    TransactionKind.TRANSFER: "Transferencia",
    TransactionKind.ADJUSTMENT: "Ajuste",
}

ACCOUNT_TYPE_LABELS = {
    AccountType.CHECKING: "corriente",
    AccountType.SAVINGS: "ahorros",
    AccountType.CASH: "efectivo",
    AccountType.DIGITAL_WALLET: "billetera",
    AccountType.INVESTMENT: "inversión",
    AccountType.FUND: "fondo",
    AccountType.CREDIT_CARD: "tarjeta de crédito",
}

ACTION_LABELS = {
    AdjustmentAction.CREATED: "creado",
    AdjustmentAction.UPDATED: "actualizado",
    AdjustmentAction.UNCHANGED: "sin cambios",
    AdjustmentAction.REMOVED: "eliminado",
    AdjustmentAction.NOT_NEEDED: "no hace falta",
}

STATUS_LABELS = {
    Status.CREATED: "creado",
    Status.EXISTING: "ya existía",
    Status.EXCLUDED: "excluido (monto cero al convertir)",
}

CURRENCY_SYMBOLS = {"COP": "$", "USD": "US$"}


# --- Formatting ------------------------------------------------------------------------------


def _number(text: str) -> str:
    """Spanish digit grouping: ``1234567.5`` -> ``1.234.567,5``."""
    whole, _, fraction = text.partition(".")
    grouped = f"{int(whole):,}".replace(",", ".")
    return f"{grouped},{fraction}" if fraction else grouped


def money(value: Money) -> str:
    sign = "-" if value.amount < 0 else ""
    digits = Money(abs(value.amount), value.currency).to_decimal_string()
    symbol = CURRENCY_SYMBOLS.get(value.currency.code, f"{value.currency.code} ")
    return f"{sign}{symbol}{_number(digits)}"


def rate(value: Decimal) -> str:
    return _number(format_rate(value))


def _cell(value: object) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text.replace("|", "\\|") or "—"


def _table(headers: Sequence[str], rows: Iterable[Sequence[object]], numeric: set[int]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---:" if i in numeric else "---" for i in range(len(headers))) + "|",
    ]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return "\n".join(lines)


def _amount(outcome: RecordOutcome) -> str:
    return money(Money(outcome.plan.amount, LEGACY_CURRENCY))


def _day(outcome: RecordOutcome) -> str:
    occurred_on = outcome.plan.record.occurred_on
    return occurred_on.isoformat() if occurred_on is not None else "—"


# --- Report ----------------------------------------------------------------------------------


class _Report:
    def __init__(self, result: MigrationResult, *, dry_run: bool, generated_at: datetime) -> None:
        self.result = result
        self.dry_run = dry_run
        self.generated_at = generated_at
        self.names = {o.spec.key: o.spec.name for o in result.accounts}
        records = result.records
        self.anomalies = [r for r in records if r.issues]
        self.savings = [r for r in records if _is_saving_decision(r)]
        self.debts = sorted(
            (r for r in records if r.plan.rule in DEBT_RULES),
            key=lambda r: (list(Rule).index(r.plan.rule), r.plan.category or "", _day(r)),
        )
        self.unmapped = [r for r in records if r.plan.unmapped_category is not None]
        self.inexact = [r for r in records if not r.plan.exact_amount]
        self.overrides = [r for r in records if r.plan.rule is Rule.OVERRIDE]
        self.conversions = [r for r in records if r.conversion is not None]
        self.retitled = [
            r
            for r in records
            if r.plan.detail is not None
            and r.plan.rule in (Rule.INCOME, Rule.EXPENSE, Rule.DEBT_RECLASSIFIED)
        ]
        self.idle = self._idle_accounts()

    def outcome(self, record: RecordOutcome) -> str:
        plan = record.plan
        if record.status is Status.EXCLUDED or plan.kind is None:
            return "Excluido"
        if plan.kind is TransactionKind.TRANSFER:
            source = self.names.get(plan.from_account or "", plan.from_account)
            target = self.names.get(plan.to_account or "", plan.to_account)
            return f"Transferencia {source} → {target}"
        if plan.kind is TransactionKind.ADJUSTMENT:
            return f"Ajuste en {self.names.get(plan.account or '', plan.account)}"
        return f"{KIND_LABELS[plan.kind]}: {plan.category}"

    def render(self) -> str:
        sections = [
            self._header(),
            self._summary(),
            self._rules(),
            self._balances(),
            self._net_worth(),
            self._savings(),
            self._debts(),
            self._retitled(),
            self._conversions(),
            self._overrides(),
            self._unmapped(),
            self._inexact(),
            self._anomalies(),
            self._idle_section(),
        ]
        return "\n\n".join(section for section in sections if section) + "\n"

    # --- Sections ------------------------------------------------------------------------

    def _header(self) -> str:
        result = self.result
        mode = (
            "**simulación** (`--dry-run`): no se escribió nada en la base destino"
            if self.dry_run
            else "**ejecución**: los cambios quedaron guardados en la base destino"
        )
        title = "simulación" if self.dry_run else "ejecución"
        skipped = ", ".join(f"`{t}` ({n})" for t, n in result.skipped_tables.items()) or "—"
        lines = [
            f"# Reporte de migración — {title}",
            "",
            f"- Generado: {self.generated_at.strftime('%Y-%m-%d %H:%M %Z').strip()}.",
            f"- Modo: {mode}.",
            f"- Fecha de corte: {result.cutoff.isoformat()}.",
            f"- Usuario: {'creado' if result.user_created else 'ya existía'}.",
            f"- Tasas de cambio: {result.rates or 'no hacen falta (todas las cuentas en COP)'}.",
            f"- Tablas que no se migran: {skipped}.",
        ]
        return "\n".join(lines)

    def _summary(self) -> str:
        result = self.result
        created = result.count(Status.CREATED)
        existing = result.count(Status.EXISTING)
        excluded = result.count(Status.EXCLUDED)
        total = len(result.records)
        balanced = "cuadra" if total == created + existing + excluded else "NO CUADRA"
        table = _table(
            ["Registros", "Cantidad"],
            [
                ("En la base vieja", total),
                ("Importados en esta ejecución", created),
                ("Ya importados antes (omitidos)", existing),
                ("Excluidos (ver anomalías y overrides)", excluded),
            ],
            numeric={1},
        )
        checklist = [
            (len(self.anomalies), "anomalías", "#anomalías"),
            (len(self.savings), "decisiones de ahorros sin destino", "#ahorros-sin-destino"),
            (len(self.debts), "pagos de deuda clasificados por título", "#pagos-de-deuda"),
            (len(self.retitled), "recategorizaciones por título", "#recategorizados-por-título"),
            (len(self.unmapped), "registros con categoría sin mapeo", "#categorías-sin-mapeo"),
            (len(self.inexact), "montos que no son pesos enteros", "#montos-no-enteros"),
            (len(self.overrides), "overrides por id", "#overrides-por-id"),
            (result.adjustments, "ajustes de saldo", "#saldos-por-cuenta"),
            (len(self.idle), "cuentas candidatas a archivar", "#cuentas-candidatas-a-archivar"),
        ]
        review = "\n".join(
            f"- [ ] {count} [{label}]({anchor})" for count, label, anchor in checklist if count
        )
        accounts_created = sum(1 for o in result.accounts if o.created)
        return "\n".join(
            [
                "## Resumen",
                "",
                table,
                "",
                f"Control: {total} = {created} + {existing} + {excluded} ({balanced}). "
                f"Cuentas: {len(result.accounts)} ({accounts_created} creadas).",
                "",
                "### Para revisar",
                "",
                review or "Nada pendiente.",
            ]
        )

    def _rules(self) -> str:
        counts = Counter(record.plan.rule for record in self.result.records)
        rows = [(RULE_LABELS[rule], counts[rule]) for rule in Rule if counts[rule]]
        rows.append(("Total", sum(counts.values())))
        return "## Conteo por regla\n\n" + _table(["Regla", "Registros"], rows, numeric={1})

    def _balances(self) -> str:
        rows = []
        for item in self.result.reconciliations:
            spec = item.outcome.spec
            notes = []
            if spec.is_new:
                notes.append("nueva")
            if item.outcome.created:
                notes.append("creada")
            if item.archived:
                notes.append("archivada")
            movement = (
                f"{item.description} ({ACTION_LABELS[item.action]})"
                if item.action is not AdjustmentAction.NOT_NEEDED
                else ACTION_LABELS[item.action]
            )
            rows.append(
                (
                    spec.name,
                    ACCOUNT_TYPE_LABELS[spec.type],
                    money(item.computed),
                    money(item.real),
                    money(item.adjustment),
                    movement,
                    ", ".join(notes),
                )
            )
        table = _table(
            ["Cuenta", "Tipo", "Calculado", "Real", "Ajuste", "Movimiento", "Notas"],
            rows,
            numeric={2, 3, 4},
        )
        lines = [
            "## Saldos por cuenta",
            "",
            "Calculado = suma de los movimientos migrados (incluye el saldo inicial de la base "
            "vieja). Ajuste = real − calculado, en la fecha de corte "
            f"({self.result.cutoff.isoformat()}). El saldo real de una tarjeta es −deuda. "
            "Después del ajuste, todos los saldos son iguales al real.",
            "",
            table,
        ]
        if self.result.openings:
            openings = _table(
                ["Cuenta", "Fecha", "Saldo inicial", "Estado"],
                [
                    (
                        o.opening.spec.name,
                        o.opening.on.isoformat(),
                        money(Money(o.opening.amount, LEGACY_CURRENCY))
                        + ("" if o.opening.exact_amount else " (no entero)"),
                        STATUS_LABELS[o.status],
                    )
                    for o in self.result.openings
                ],
                numeric={2},
            )
            lines += [
                "",
                "### Saldos iniciales de la base vieja",
                "",
                "El `initial_balance` de las cuentas viejas que no son tarjetas (en las tarjetas "
                'era el cupo) se migra como "Saldo inicial" en la fecha de creación de la '
                "cuenta o de su primer movimiento.",
                "",
                openings,
            ]
        return "\n".join(lines)

    def _net_worth(self) -> str:
        net_worth = self.result.net_worth
        if net_worth is None:
            return f"## Patrimonio\n\nNo se pudo calcular: {self.result.net_worth_error}"
        table = _table(
            ["Activos", "Pasivos", "Patrimonio"],
            [(money(net_worth.assets), money(net_worth.liabilities), money(net_worth.net_worth))],
            numeric={0, 1, 2},
        )
        return (
            "## Patrimonio\n\nEn COP; las cuentas en USD se valoran con la TRM más reciente.\n\n"
            + table
        )

    def _savings(self) -> str:
        rows = [
            (
                r.plan.record.id,
                _day(r),
                r.plan.record.title,
                _amount(r),
                RULE_LABELS[r.plan.rule],
                self.outcome(r),
                r.plan.detail,
            )
            for r in self.savings
        ]
        table = _table(
            ["Id", "Fecha", "Título", "Monto", "Decisión", "Resultado", "Clave o nota"],
            rows,
            numeric={0, 3},
        )
        return (
            "## Ahorros sin destino\n\n"
            "`SAVING` sin cuenta destino y gastos en la categoría vieja de ahorros.\n\n" + table
        )

    def _debts(self) -> str:
        totals: dict[tuple[Rule, str], list[int]] = defaultdict(lambda: [0, 0])
        for record in self.debts:
            total = totals[(record.plan.rule, record.plan.category or "")]
            total[0] += 1
            total[1] += record.plan.amount
        summary = _table(
            ["Clasificación", "Categoría", "Registros", "Total"],
            [
                (RULE_LABELS[rule], category, count, money(Money(amount, LEGACY_CURRENCY)))
                for (rule, category), (count, amount) in totals.items()
            ],
            numeric={2, 3},
        )
        detail = _table(
            ["Id", "Fecha", "Título", "Monto", "Clasificación", "Categoría", "Clave"],
            [
                (
                    r.plan.record.id,
                    _day(r),
                    r.plan.record.title,
                    _amount(r),
                    RULE_LABELS[r.plan.rule],
                    r.plan.category,
                    r.plan.detail,
                )
                for r in self.debts
            ],
            numeric={0, 3},
        )
        return "\n\n".join(["## Pagos de deuda", summary, "### Detalle", detail])

    def _retitled(self) -> str:
        if not self.retitled:
            return ""
        counts = Counter((r.plan.detail, r.plan.category) for r in self.retitled)
        table = _table(
            ["Palabra clave", "Categoría", "Registros"],
            [(keyword, category, n) for (keyword, category), n in sorted(counts.items())],
            numeric={2},
        )
        return (
            "## Recategorizados por título\n\n"
            "Ingresos y gastos cuya categoría eligió una regla por título (`category_rules`) "
            "en lugar del mapeo de la categoría vieja.\n\n" + table
        )

    def _conversions(self) -> str:
        if not self.conversions:
            return ""
        rows = []
        for record in self.conversions:
            conversion = record.conversion
            assert conversion is not None
            rows.append(
                (
                    record.plan.record.id,
                    conversion.on.isoformat(),
                    record.plan.record.title,
                    money(conversion.cop),
                    rate(conversion.rate),
                    money(conversion.converted),
                )
            )
        table = _table(["Id", "Fecha", "Título", "COP", "TRM", "Convertido"], rows, {0, 3, 4, 5})
        return (
            "## Conversiones de moneda\n\n"
            "Montos viejos en COP que llegan a cuentas en otra moneda: monto = COP / TRM del "
            "día.\n\n" + table
        )

    def _overrides(self) -> str:
        if not self.overrides:
            return ""
        rows = [
            (
                r.plan.record.id,
                _day(r),
                r.plan.record.title,
                _amount(r),
                self.outcome(r),
                r.plan.detail,
            )
            for r in self.overrides
        ]
        table = _table(["Id", "Fecha", "Título", "Monto", "Resultado", "Nota"], rows, {0, 3})
        return "## Overrides por id\n\n" + table

    def _unmapped(self) -> str:
        if not self.unmapped:
            return "## Categorías sin mapeo\n\nNinguna."
        counts = Counter((r.plan.unmapped_category, r.plan.category) for r in self.unmapped)
        table = _table(
            ["Categoría vieja", "Categoría usada (respaldo)", "Registros"],
            [(old, new, n) for (old, new), n in sorted(counts.items())],
            numeric={2},
        )
        return "## Categorías sin mapeo\n\n" + table

    def _inexact(self) -> str:
        if not self.inexact:
            return "## Montos no enteros\n\nNinguno: todos los montos son pesos enteros."
        rows = [
            (r.plan.record.id, _day(r), r.plan.record.title, repr(r.plan.record.amount), _amount(r))
            for r in self.inexact
        ]
        table = _table(["Id", "Fecha", "Título", "Monto viejo", "Importado"], rows, {0, 3, 4})
        return "## Montos no enteros\n\n" + table

    def _anomalies(self) -> str:
        if not self.anomalies:
            return "## Anomalías\n\nNinguna."
        rows = [
            (
                r.plan.record.id,
                r.plan.record.type,
                _day(r),
                r.plan.record.title,
                _amount(r),
                "; ".join(ISSUE_LABELS[issue] for issue in r.issues),
                self.outcome(r),
            )
            for r in self.anomalies
        ]
        table = _table(
            ["Id", "Tipo viejo", "Fecha", "Título", "Monto", "Problema", "Tratamiento"],
            rows,
            numeric={0, 4},
        )
        return (
            "## Anomalías\n\n"
            "Se listan sin corregir. Lo excluido queda dentro del ajuste de conciliación de su "
            "cuenta; un override por id en la configuración permite decidir cada caso.\n\n" + table
        )

    def _idle_section(self) -> str:
        if not self.idle:
            return ""
        rows = [(name, last.isoformat() if last else "nunca") for name, last in self.idle]
        table = _table(["Cuenta", "Último movimiento"], rows, numeric=set())
        return (
            "## Cuentas candidatas a archivar\n\n"
            f"Saldo real cero y sin movimientos en los {IDLE_DAYS} días anteriores al corte. Se "
            'archivan con `"archive": true` en la configuración.\n\n' + table
        )

    def _idle_accounts(self) -> list[tuple[str, date | None]]:
        last: dict[str, date] = {}
        for record in self.result.records:
            plan = record.plan
            day = plan.record.occurred_on
            if plan.excluded or day is None:
                continue
            for key in (plan.account, plan.from_account, plan.to_account):
                if key is not None and (key not in last or last[key] < day):
                    last[key] = day
        limit = self.result.cutoff - timedelta(days=IDLE_DAYS)
        idle = []
        for item in self.result.reconciliations:
            spec = item.outcome.spec
            day = last.get(spec.key)
            # New accounts are declared on purpose (e.g. a fund that starts empty).
            if spec.is_new or item.real.amount != 0 or item.archived:
                continue
            if day is None or day < limit:
                idle.append((spec.name, day))
        return idle


def _is_saving_decision(record: RecordOutcome) -> bool:
    plan = record.plan
    legacy = plan.record
    without_destination = legacy.type == "SAVING" and legacy.to_account_id is None
    return plan.rule in SAVING_RULES or without_destination


def render_report(result: MigrationResult, *, dry_run: bool, generated_at: datetime) -> str:
    return _Report(result, dry_run=dry_run, generated_at=generated_at).render()


def check_report_path(path: Path) -> Path:
    """The report holds personal data: refuse paths inside the repository."""
    resolved = path.expanduser().resolve()
    if resolved.is_relative_to(PROJECT_ROOT):
        raise MigrationError(
            f"The report contains personal data: write it outside the repository ({PROJECT_ROOT})"
        )
    if not resolved.parent.is_dir():
        raise MigrationError(f"The report directory does not exist: {resolved.parent}")
    return resolved


def write_report(path: Path, content: str) -> None:
    """Write (or overwrite) the report readable by its owner only."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # The mode passed to open only applies to new files.
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
