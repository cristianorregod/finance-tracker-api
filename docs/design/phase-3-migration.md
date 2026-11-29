# Diseño Fase 3 — Migración de datos (ETL)

Estado: **implementado** (2026-11-29). El corte está pendiente.

Alcance: el ETL que copia la base vieja (SQLite, solo lectura) a la base nueva, el reporte de simulación, la conciliación de saldos y los pasos del corte. No se migran `budgets`, `budget_cycles` ni `recurring_expenses`: se rediseñan en la Fase 5.

## 1. Principios

1. **Origen en solo lectura.** La base vieja se abre con `mode=ro`. El destino es la base configurada en `DATABASE_URL`.
2. **Todo pasa por los servicios del dominio.** Cada movimiento se crea con `TransactionService` (`source=migration`, `source_ref` = id viejo), así que las reglas del ledger aplican igual que en la API.
3. **Nada personal en el repositorio.** Los nombres y saldos de las cuentas, las palabras clave ligadas a personas o fondos y los overrides por id viven en un archivo de configuración externo (modo 600). En el código solo hay reglas genéricas.
4. **Sin adivinar.** Lo que no se puede clasificar con certeza se importa con una categoría de respaldo o se excluye, y siempre aparece en el reporte.
5. **Simulación primero.** `--dry-run` ejecuta todo dentro de una transacción que se revierte al final.

```bash
uv run python -m app.cli migrate-legacy --source vieja.sqlite --config config.json \
  --report reporte.md [--dry-run]
```

El reporte debe quedar fuera del repositorio: el comando rechaza una ruta dentro de él.

## 2. Reglas de mapeo

**Usuario.** Se copia el único usuario de la base vieja (email, nombre, rol y hash bcrypt tal cual) y recibe el árbol de categorías por defecto. Si el email ya existe en el destino, se reutiliza.

**Cuentas.** Cada cuenta vieja debe estar en la configuración, que define su nombre nuevo, su moneda y su saldo real. El tipo se deriva del viejo, salvo que la configuración lo cambie:

| `account_type` viejo | Tipo nuevo |
|---|---|
| Ahorros | `savings` |
| Tarjeta de credito | `credit_card` (cupo, día de corte y día de pago desde la configuración) |
| Billetera Digital | `digital_wallet` |
| Efectivo | `cash` |
| Inversiones | `investment` |

La base vieja no tiene fondos: una cuenta `fund` (bolsillo de dinero apartado) se declara con `"type": "fund"` en la configuración.

El `initial_balance` viejo de las cuentas que no son tarjetas se migra como un "Saldo inicial" en la fecha de creación de la cuenta (o la de su primer movimiento, si es anterior). En las tarjetas era el cupo y se ignora.

La configuración también declara cuentas nuevas (sin `legacy_id`). Una cuenta con saldo real cero puede marcarse `archive: true` y se archiva al final.

**Movimientos.**

| Viejo | Condición | Nuevo |
|---|---|---|
| `INCOME` | | `income` en `to_account` |
| `EXPENSE` | sin destino | `expense` desde `from_account` |
| `EXPENSE` | destino = tarjeta | `transfer` (pago de tarjeta) |
| `EXPENSE` | destino = otra cuenta | `transfer` |
| `EXPENSE` | sin destino, categoría de pagos de deuda | ver *Pagos de deuda* |
| `EXPENSE` | sin destino, categoría de ahorro | ver *Ahorros sin destino* |
| `TRANSFER` | | `transfer` |
| `SAVING` | con destino | `transfer` |
| `SAVING` | sin destino | ver *Ahorros sin destino* |

El título pasa a `description` y la descripción vieja a `notes`.

**Ahorros sin destino.** Se aplican, en orden, las reglas por palabras clave de la configuración: cada una convierte el movimiento en una transferencia a una cuenta (`transfer_to`) o en un gasto con una categoría (`category`). Si ninguna aplica, es un gasto en la categoría de respaldo. Todos aparecen en el reporte.

**Bolsillos históricos.** Cuando los aportes viejos a bolsillos (fondos de un banco) se gastaron con tarjeta, ese gasto ya está registrado en la tarjeta: importar el aporte como gasto lo contaría dos veces. Para esos casos:

1. La configuración declara una cuenta nueva de tipo `fund` con saldo real cero y `archive: true` (por ejemplo, "Bolsillos (histórico)").
2. Las reglas de ahorros convierten esos aportes en transferencias a esa cuenta (`transfer_to`).
3. Los pagos de tarjeta sin cuenta origen que se hicieron desde los bolsillos se fijan con overrides `transfer` desde esa cuenta (`from_account`).
4. El ajuste de conciliación de la cuenta absorbe la diferencia (lo que salió del bolsillo por otras vías) y la cuenta se archiva.

Las alcancías físicas y los ahorros sin destino identificable siguen como gasto.

**Pagos de deuda** (gastos sin destino en la categoría vieja "Debt Payments"), por título y en este orden:

1. Costos financieros → gasto en Costos financieros: `interes` → Intereses; `deudor`, `seguro de vida`, `seguro tc`, `seguro tarjeta` → Seguros deudores; `manejo` → Cuota de manejo; `4x1000`, `gmf` → 4x1000; `comision` → Comisiones.
2. Cuotas y abonos de créditos → gasto en Créditos. Las reglas de la configuración eligen la subcategoría (por ejemplo, Vehículo); si no, `cuota`, `abono`, `credito` o `prestamo` llevan a Créditos > Otros créditos.
3. Las reglas de categoría por título de la configuración.
4. La categoría de respaldo.

Las palabras clave se comparan sin mayúsculas ni tildes. Las genéricas viven en el código. Las que nombran personas, bienes o créditos concretos, en la configuración.

**Categorías.** Una tabla en el código asigna las categorías viejas al árbol nuevo. La configuración puede agregar o reemplazar entradas (`category_map`) y refinar por título (`category_rules`, que solo aplican si el tipo de la categoría coincide con el del movimiento).

| Vieja | Nueva | Vieja | Nueva |
|---|---|---|---|
| Earnings | Ingresos | Personal Care | Personal > Cuidado personal |
| Groceries | Alimentación > Mercado | Subscriptions | Entretenimiento > Suscripciones |
| Dining Out | Alimentación > Restaurantes | Entertainment | Entretenimiento > Salidas |
| Transportation | Transporte | Travel | Entretenimiento > Viajes |
| Housing | Vivienda | Hobbies | Entretenimiento > Hobbies |
| Utilities | Vivienda > Servicios públicos | Fitness | Personal > Gimnasio |
| Healthcare | Salud | Clothing | Personal > Ropa |
| Education | Educación | Gifts | Regalos y donaciones |
| Childcare | Familia e hijos > Cuidado | | |

Una categoría sin mapeo usa la de respaldo (Otros gastos u Otros ingresos) y se lista en el reporte.

**Montos.** Los floats se convierten a unidades menores (centavos). Un monto que no es un peso entero se importa redondeado a centavos y se lista.

**Monedas.** Los montos viejos están en COP. En una cuenta en otra moneda (por ejemplo, una cuenta en USD cuyo historial se registró en pesos), el monto se convierte con la TRM del día: una entrada en COP en la cuenta origen y `COP / TRM` en la cuenta USD, como transferencia entre monedas. Antes de importar se sincroniza la TRM del rango necesario con el mismo código de `fx sync-trm`.

**Overrides por id.** Para casos puntuales, la configuración fija el resultado de un registro: `skip`, `income`, `expense`, `refund`, `transfer` o `adjustment`, con cuentas y categoría opcionales. Tienen prioridad sobre todas las reglas.

## 3. Configuración

Archivo JSON fuera del repositorio, con permisos 600. Ejemplo ficticio:

```json
{
  "version": 1,
  "cutoff_date": "2030-01-31",
  "accounts": [
    {"key": "banco", "legacy_id": 1, "name": "Banco Uno", "currency": "COP", "balance": "1250000"},
    {"key": "billetera", "legacy_id": 2, "name": "Billetera Dos", "currency": "COP",
     "balance": "0", "archive": true},
    {"key": "tarjeta", "legacy_id": 3, "name": "Tarjeta Azul", "currency": "COP",
     "debt": "480000", "credit_limit": "6000000", "statement_day": 20, "payment_due_day": 5},
    {"key": "broker", "legacy_id": 4, "name": "Bróker USD", "currency": "USD", "balance": "0"},
    {"key": "viaje", "name": "Fondo Viaje", "type": "savings", "currency": "COP",
     "balance": "900000"},
    {"key": "bolsillos", "name": "Bolsillos (histórico)", "type": "fund", "currency": "COP",
     "balance": "0", "archive": true}
  ],
  "category_map": {"Insurance": "Salud"},
  "category_rules": [{"keywords": ["nomina", "quincena"], "category": "Ingresos > Salario"}],
  "fallback_categories": {"expense": "Otros gastos", "income": "Ingresos > Otros ingresos"},
  "savings": {
    "rules": [
      {"keywords": ["viaje"], "transfer_to": "viaje"},
      {"keywords": ["bolsillo"], "transfer_to": "bolsillos"},
      {"keywords": ["regalo"], "category": "Regalos y donaciones"}
    ],
    "fallback_category": "Otros gastos"
  },
  "debt_payments": {
    "loan_rules": [{"keywords": ["moto"], "category": "Créditos > Vehículo"}]
  },
  "overrides": {
    "1234": {"kind": "expense", "category": "Educación > Cursos", "note": "No era ahorro"},
    "1300": {"kind": "skip", "note": "Duplicado"},
    "1410": {"kind": "transfer", "from_account": "bolsillos", "note": "Pago de tarjeta sin origen"}
  }
}
```

- `cutoff_date`: fecha de corte de los saldos reales y de los ajustes.
- `accounts`: `key` es el identificador que usan las reglas; `legacy_id` es nulo en las cuentas nuevas. Las tarjetas llevan `debt` (positiva) en lugar de `balance`. Campos opcionales: `type`, `institution`, `include_in_net_worth`, `archive`.
- `savings.legacy_categories` y `debt_payments.legacy_categories` (por defecto `["Savings"]` y `["Debt Payments"]`) indican qué gastos viejos siguen esas reglas. `debt_payments` admite además `financial_cost_rules`, `loan_category` y `fallback_category`.
- Las rutas de categoría usan `Grupo > Categoría` o solo `Grupo`. El comando valida todas las rutas y cuentas antes de escribir.
- `notes`: texto libre que el ETL ignora.

## 4. Idempotencia

- Usuario por email, cuentas por nombre y movimientos por `source_ref`: lo que ya existe se omite.
- Una segunda ejecución con los mismos insumos no crea nada y deja los mismos saldos.
- Los ajustes de conciliación se identifican por cuenta (`source_ref` = `reconcile:<id de cuenta>`) y se recalculan en cada ejecución: si cambian el historial o el saldo real, el ajuste se actualiza.
- Un registro ya importado no se reclasifica. Para aplicar reglas nuevas a todo el historial se migra de nuevo sobre una base vacía.

## 5. Conciliación

Al final, cada cuenta recibe un `adjustment` en la fecha de corte por la diferencia entre el saldo real y el calculado: "Saldo inicial" en las cuentas nuevas sin movimientos migrados y "Ajuste de conciliación" en las demás (las viejas y las nuevas que reciben registros por reglas u overrides, como un bolsillo histórico). El saldo real de una tarjeta es −deuda. Si la diferencia es cero, no hay ajuste. Después se verifica que cada saldo calculado sea igual al real y que el patrimonio se pueda calcular.

## 6. Anomalías

Se detectan y se listan sin corregirlas por intuición:

| Anomalía | Tratamiento |
|---|---|
| Monto cero o negativo, fecha posterior al corte o inválida | Excluido |
| Falta la cuenta origen (o destino en un ingreso o transferencia) | Excluido |
| Transferencia a la misma cuenta | Excluido |
| Ingreso o gasto sin categoría, o con una categoría del otro tipo | Importado con la categoría de respaldo |
| Ingreso que entra a una tarjeta | Importado como ingreso |

Un problema de categoría se lista aunque una regla por título haya elegido la categoría. Lo excluido no se pierde: su efecto queda dentro del ajuste de conciliación de la cuenta. Un override por id permite decidir cada caso.

## 7. Reporte

Markdown, con encabezados en español, escrito en la ruta de `--report` con permisos 600:

- Resumen: control de conteos (origen = importados + ya importados + excluidos) y una lista de verificación con lo que requiere revisión.
- Conteos por regla.
- Por cuenta: saldo calculado, saldo real, ajuste y si la cuenta es nueva o quedó archivada.
- Patrimonio resultante.
- Decisiones de ahorros sin destino y clasificación de cada pago de deuda (resumen y detalle).
- Recategorizaciones por título, conversiones de moneda con la TRM usada y overrides aplicados.
- Categorías sin mapeo, montos no enteros, anomalías y cuentas candidatas a archivar (cuentas viejas con saldo cero y sin movimientos en 90 días; las cuentas nuevas de la configuración no se sugieren).

## 8. Corte

1. Congelar la app vieja y sacar un respaldo verificado (script de la Fase 0).
2. Actualizar los saldos reales de la configuración a la fecha de corte.
3. Crear la base destino vacía: `alembic upgrade head`.
4. `migrate-legacy --dry-run` y revisar el reporte. Ajustar reglas y overrides hasta que no queden dudas.
5. Ejecutar `migrate-legacy` y repetirlo: la segunda ejecución no debe crear nada.
6. Validar saldos, patrimonio y conteos en la app nueva.
7. Apuntar el frontend nuevo al API nuevo y archivar la base vieja.

## 9. Diferencias con el plan

- **JSON en lugar de YAML** para la configuración: evita una dependencia nueva y se valida con pydantic.
- **Idempotencia por `source_ref`** en lugar de reconstruir desde cero en cada ejecución. El corte final igual se hace sobre una base vacía.
- **Las metas no existen todavía** (Fase 5): un ahorro con destino identificable se migra como transferencia a una cuenta propia.
