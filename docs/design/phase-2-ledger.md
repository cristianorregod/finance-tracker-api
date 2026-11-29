# Diseño Fase 2 — Núcleo contable (backend)

Estado: **aprobado** (2026-11-28).

Alcance: cuentas (activos y pasivos), categorías, movimientos multimoneda, tasas de cambio, saldos calculados, patrimonio y reportes básicos. Al final de la fase se elimina el código viejo del API.

Fuera de alcance (fases posteriores): budgets, metas, seguimiento de créditos y recurrentes (Fase 5); API keys y captura rápida (Fase 4); migración de datos (Fase 3); frontend (requiere propuesta de rediseño previa).

## 1. Principios

1. **El saldo nunca se guarda; se calcula.** Saldo de una cuenta = suma de sus movimientos. Editar o borrar un movimiento no requiere "revertir efectos".
2. **Signo contable único.** Los activos tienen saldo positivo; los pasivos (tarjetas de crédito), negativo. Patrimonio = suma de todos los saldos convertidos a la moneda base.
3. **Cada movimiento afecta una o dos cuentas** mediante *entradas* (`entries`) con monto con signo en la moneda de cada cuenta. Una transferencia entre monedas tiene dos montos distintos y la tasa queda implícita.
4. **Pagar la tarjeta es una transferencia**, nunca un gasto: el gasto ya se contó al comprar. Los intereses y la cuota de manejo de la tarjeta sí son gastos.
5. **La cuota de un crédito es un gasto.** Vehículo, libre inversión o vivienda se registran por el valor total debitado en la categoría Créditos, sin separar capital, intereses ni seguro. Los créditos no son cuentas, así que el patrimonio no descuenta su saldo pendiente.
6. **Montos exactos.** Enteros en unidades menores según ISO 4217 (COP y USD con 2 decimales). El API expone montos como strings decimales (`"45000"`, `"12.50"`), nunca como floats.
7. **Todo pertenece a un usuario.** Cada consulta se filtra por el `user_id` del `Principal`; acceder a un recurso de otro usuario responde 404.

## 2. Modelo de datos

### `users` (cambio)

| Columna | Tipo | Notas |
|---|---|---|
| `base_currency` | ISO 4217 | Nuevo. Moneda de reportes, patrimonio y budgets. Default `COP` |

### `accounts`

| Columna | Tipo | Notas |
|---|---|---|
| `id` | int PK | |
| `user_id` | FK users | |
| `name` | str(60) | Único por usuario, sin distinguir mayúsculas |
| `type` | enum | `checking`, `savings`, `cash`, `digital_wallet`, `investment`, `fund` (activos) · `credit_card` (pasivo). El `kind` (`asset`/`liability`) se deriva del tipo. Un `fund` es un bolsillo de dinero apartado para un fin (por ejemplo, viajes o imprevistos) |
| `currency` | ISO 4217 | `COP`, `USD`. No se puede cambiar si la cuenta tiene movimientos |
| `institution` | str nullable | Banco o app |
| `icon`, `color` | str nullable | |
| `include_in_net_worth` | bool | Default `true`. Para cuentas que se quieren seguir pero no sumar al patrimonio |
| `is_archived` | bool | Una cuenta archivada no acepta movimientos nuevos |
| `sort_order` | int | |
| `credit_limit` | int nullable | Solo `credit_card`; unidades menores |
| `statement_day`, `payment_due_day` | int 1–31 nullable | Solo `credit_card` |

Los créditos no se modelan como cuentas (principio 5). En la Fase 5 se podrá agregar una ficha opcional por crédito (cuota, número de cuotas, fecha de inicio) que muestre el avance, sin efecto en los saldos.

### `categories`

| Columna | Tipo | Notas |
|---|---|---|
| `id`, `user_id` | | |
| `parent_id` | FK categories nullable | Máximo dos niveles: grupo → categoría |
| `name` | str(60) | Único por usuario y padre |
| `kind` | enum | `income` o `expense`; un hijo hereda el tipo de su grupo |
| `icon`, `color`, `sort_order`, `is_archived` | | |

### `transactions` (cabecera)

| Columna | Tipo | Notas |
|---|---|---|
| `id`, `user_id` | | |
| `kind` | enum | `income`, `expense`, `refund`, `transfer`, `adjustment` |
| `occurred_on` | date | Fecha local del usuario (no datetime) |
| `description` | str(120) | Requerido |
| `payee` | str(120) nullable | Comercio o contraparte |
| `notes` | text nullable | |
| `category_id` | FK nullable | Requerido en `income`, `expense` y `refund`; prohibido en `transfer` y `adjustment` |
| `group_id` | uuid nullable | Agrupa movimientos relacionados (por ejemplo, una compra dividida) |
| `source` | enum | `manual`, `quick_entry`, `api`, `migration` |
| `source_ref` | str nullable | Trazabilidad (p. ej. id del registro viejo) |

### `transaction_entries`

| Columna | Tipo | Notas |
|---|---|---|
| `id` | int PK | |
| `transaction_id` | FK cascade | |
| `account_id` | FK restrict | |
| `amount` | bigint | Con signo, unidades menores, moneda de la cuenta. Nunca 0 |
| `amount_base` | bigint | Con signo, unidades menores, moneda base del usuario. Se congela al escribir |

### `exchange_rates`

| Columna | Tipo | Notas |
|---|---|---|
| `currency` | ISO 4217 | Moneda extranjera (p. ej. `USD`) |
| `rate_date` | date | |
| `rate` | decimal exacto | Unidades de moneda base por 1 unidad de `currency` (p. ej. COP por USD) |
| `source` | enum | `manual`, `trm` |

Única por (`currency`, `rate_date`). Es un dato público, no pertenece a un usuario.

## 3. Reglas por tipo de movimiento

| Tipo | Entradas | Signo | Categoría |
|---|---|---|---|
| `income` | 1 | + | de ingreso |
| `expense` | 1 | − | de gasto |
| `refund` | 1 | + | de gasto (resta del gasto de esa categoría) |
| `transfer` | 2, cuentas distintas | una −, una + | ninguna |
| `adjustment` | 1 | cualquiera, ≠ 0 | ninguna |

Además:
- En una transferencia entre cuentas de la misma moneda, ambos montos son iguales en valor absoluto. Entre monedas distintas se exigen los dos montos.
- Todas las cuentas deben pertenecer al usuario y no estar archivadas.
- **`amount_base`**: si la cuenta está en la moneda base, es igual a `amount`. Si no, se usa la tasa de `occurred_on` o la más reciente anterior; si no existe ninguna, se rechaza con un error que pide registrar la tasa. En una transferencia entre monedas, la entrada en moneda extranjera toma como base el monto de la entrada en moneda base (la tasa realmente pagada).
- El saldo inicial de una cuenta se registra como un `adjustment` con descripción "Saldo inicial" al crearla (campo opcional `opening_balance` en el alta).

## 4. Recetario: cómo se registra cada caso real

| Caso | Registro |
|---|---|
| Compra de mercado con tarjeta, 200.000 | `expense` · TC −200.000 · Alimentación > Mercado |
| Pago de la tarjeta, 1.500.000 | `transfer` · Banco A −1.500.000 / TC +1.500.000 |
| Intereses o cuota de manejo de la tarjeta | `expense` · TC −monto · Costos financieros > Intereses |
| Cuota del crédito del vehículo, 1.200.000 | `expense` · Banco A −1.200.000 · Créditos > Vehículo |
| Compra de dólares en Billetera USD | `transfer` · Banco A −4.100.000 COP / Billetera USD +1.000,00 USD (tasa 4.100 implícita) |
| Rendimientos de Billetera USD o Inversión USD | `income` · Billetera USD +3,25 USD · Ingresos > Rendimientos |
| Gasto pagado en USD desde Inversión USD | `expense` · Inversión USD −25,00 USD · categoría; `amount_base` con la TRM del día |
| Devolución de una compra | `refund` · TC +80.000 · Personal > Ropa |
| Retiro en cajero | `transfer` · Banco A → Efectivo |
| Ahorro a una cuenta de ahorros | `transfer` · Nómina → Cuenta de ahorros (las metas se asocian en la Fase 5) |
| Aporte a un fondo | `transfer` · Nómina → Fondo Viaje |
| Compra con tarjeta que se paga con un fondo | `expense` en la TC al comprar; al pagar, `transfer` · Fondo Viaje → TC (no cuenta doble) |
| Rendimientos de un fondo | No se registran: al conciliar, un `adjustment` absorbe la diferencia y no cuenta como ingreso |
| El saldo real no coincide con el calculado | `adjustment` por la diferencia ("Ajuste de conciliación") |

## 5. Tasas de cambio

- Registro manual: `PUT /v1/exchange-rates/{currency}/{date}`.
- Sincronización de la **TRM oficial** (datos abiertos del gobierno de Colombia) con `python -m app.cli fx sync-trm --from --to`. En la Fase 6 se programa junto con los demás jobs.
- **Valoración:** el patrimonio convierte los saldos en moneda extranjera con la tasa más reciente (refleja la ganancia o pérdida cambiaria). Los reportes de gastos e ingresos usan `amount_base` (la tasa del día del movimiento).
- `amount_base` queda congelado al escribir. Si se corrige una tasa pasada, un comando CLI recalcula los movimientos afectados.

## 6. API (`/v1`, requiere autenticación)

**Cuentas**
- `GET /accounts` (`?include_archived`) → cada cuenta con `balance`, `balance_base` y, en tarjetas, `available_credit` (= cupo + saldo).
- `POST /accounts` (con `opening_balance` opcional), `GET/PATCH /accounts/{id}`.
- `POST /accounts/{id}/archive` y `/unarchive`; `DELETE /accounts/{id}` solo si no tiene movimientos.

**Categorías**
- `GET /categories` → árbol.
- `POST`, `PATCH`, `POST /{id}/archive`; `DELETE` solo si no se usa y no tiene hijos.
- `POST /{id}/merge {target_id}`: mueve los movimientos a otra categoría y archiva la original.

**Movimientos**
- `GET /transactions`: filtros por rango de fechas, cuenta, categoría (incluye hijos), tipo, texto (descripción, comercio, notas), rango de monto y grupo. Paginación por cursor (fecha desc, id desc; máximo 100).
- `POST /transactions` con forma simple según el tipo:
  - `income` / `expense` / `refund`: `{account_id, amount, category_id, ...}`
  - `transfer`: `{from_account_id, to_account_id, amount, to_amount?}` (`to_amount` obligatorio si las monedas difieren)
  - `adjustment`: `{account_id, amount (con signo)}`
- `POST /transactions/batch`: varios movimientos atómicos con un `group_id` compartido (compras divididas; también lo usará la migración).
- `GET /transactions/{id}`, `PATCH /transactions/{id}` (recalcula las entradas), `DELETE /transactions/{id}` (`?delete_group=true` para borrar el grupo).

**Tasas**: `GET /exchange-rates?currency&from&to`, `PUT /exchange-rates/{currency}/{date}`.

**Reportes**
- `GET /net-worth` → activos, pasivos y neto en moneda base, con el detalle por cuenta.
- `GET /reports/cash-flow?from&to` → ingresos, gastos y neto por mes (devoluciones restan gasto; transferencias y ajustes no cuentan).
- `GET /reports/spending-by-category?from&to` → gasto por grupo y categoría.

## 7. Categorías por defecto (propuesta)

Se crean al dar de alta un usuario y se pueden editar. La migración mapeará las 20 categorías viejas a este árbol.

- **Ingresos**: Salario · Honorarios · Rendimientos · Ventas · Regalos recibidos · Otros ingresos
- **Vivienda**: Arriendo · Administración · Servicios públicos · Internet y telefonía · Mantenimiento
- **Alimentación**: Mercado · Restaurantes · Domicilios
- **Transporte**: Combustible · Taxi y transporte público · Parqueaderos y peajes · Mantenimiento del vehículo · SOAT y seguros del vehículo
- **Salud**: Medicina prepagada y EPS · Medicamentos · Consultas
- **Educación**: Colegio y jardín · Cursos
- **Familia e hijos**: Cuidado · Ropa y artículos
- **Personal**: Ropa · Cuidado personal · Gimnasio
- **Entretenimiento**: Suscripciones · Salidas · Hobbies · Viajes
- **Regalos y donaciones**
- **Créditos**: Vehículo · Libre inversión · Vivienda · Otros créditos
- **Costos financieros**: Intereses · Cuota de manejo · Seguros deudores · 4x1000 · Comisiones
- **Impuestos**
- **Otros gastos**

## 8. Pruebas

- Invariantes por tipo (cantidad de entradas, signos, categorías válidas, cuentas archivadas, monedas).
- Saldos calculados: una compra con tarjeta aumenta la deuda; pagar la tarjeta no cambia el patrimonio; una transferencia entre cuentas propias es neutra; editar o borrar un movimiento recalcula el saldo.
- Multimoneda: conversión con la tasa del día o la anterior; rechazo sin tasa; transferencia COP→USD con tasa implícita; patrimonio valorado con la tasa más reciente.
- Aislamiento entre usuarios (404 al acceder a recursos ajenos).
- Filtros, búsqueda y paginación por cursor; reportes con devoluciones.
- Migraciones sincronizadas con los modelos.

## 9. Entrega

Commits por unidad de trabajo, cada uno con sus pruebas:

1. Monedas, `Money` y tasas de cambio (incluye la TRM).
2. Cuentas.
3. Categorías y árbol por defecto.
4. Movimientos y entradas (incluye el batch).
5. Saldos, patrimonio y reportes.
6. Eliminación del código viejo del API y actualización del README.

## 10. Decisiones confirmadas

1. **Moneda base COP** para patrimonio, reportes y budgets.
2. **Tarjetas en una sola moneda.** Si alguna tarjeta factura aparte en USD (bimoneda), en esta versión las compras en dólares se registran por el valor en pesos que cobra el banco.
3. **Compras divididas** entre varias categorías se registran como un grupo de movimientos, no como un movimiento con varias líneas.
4. **Árbol de categorías** de la sección 7.
5. **Billetera USD y Inversión USD** como cuentas `investment` (o `digital_wallet`) en USD, con sus rendimientos como ingresos en USD.
6. **Cuotas de créditos como gasto** en la categoría Créditos, sin cuenta de crédito (principio 5).
