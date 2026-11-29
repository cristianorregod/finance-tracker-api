# Diseño Fase 5 — Planificación

Estado: propuesta (pendiente de aprobación).

Alcance: presupuestos por periodo, fondos vinculados a categorías, metas, fichas de crédito, recurrentes y próximos pagos, con sus reportes y pantallas. Cierra dos vacíos de la Fase 2: la serie de gasto diario y el saldo de corte de las tarjetas.

Fuera de alcance: IA, cron y MCP (Fase 6); notificaciones; días hábiles y festivos; metas con varias cuentas o sin cuenta; amortización de créditos.

## 1. Principios

1. **Planear no toca el libro.** Ninguna tabla nueva cambia saldos ni crea movimientos sola. Solo confirmar un recurrente escribe en el libro, como cualquier movimiento.
2. **Todo se calcula.** Gastado, ritmo, arrastre, disponible, avance, aporte sugerido y cuotas pagadas se calculan al leer; no hay contadores.
3. **Nunca bloquea.** Pasarse de una línea o dejar un fondo en negativo se marca en rojo; el movimiento siempre se registra.
4. **Todo gasto cuenta.** Lo que no tiene línea cae en "Sin presupuestar" y suma al total.
5. **Gasto = gastos − devoluciones** en moneda base (`amount_base`). Transferencias (aportes, ahorro, pagos de tarjeta) y ajustes nunca son gasto ni ingreso.
6. **Exactitud.** Enteros en unidades menores y aritmética entera en SQL o en el servicio. Fechas locales según `users.timezone`; "hoy" sale del `Clock`.

## 2. Modelo de datos

Todas las tablas llevan `id`, `user_id`, `created_at` y `updated_at`; un recurso ajeno responde 404.

### `budget_settings` (una fila por usuario; sin fila rigen los defaults)

| Columna | Tipo | Notas |
|---|---|---|
| `start_day` | int 1–28 | Día de inicio del periodo. Default 1 (mes calendario); hasta 28 para que exista en todo mes |
| `fixed_ramp_days` | int 1–15 | Días en que el ritmo cuenta completos los gastos fijos. Default 10 |

### `budget_periods`

| Columna | Tipo | Notas |
|---|---|---|
| `starts_on`, `ends_on` | date | Inclusivos. Único (`user_id`, `starts_on`); sin solapes |

- Un periodo va del día `start_day` al día anterior al siguiente (con 25: del 25 nov al 24 dic).
- **Solo se guarda cuando recibe líneas propias.** Un periodo sin fila **hereda** las líneas del último guardado y se muestra "Heredado de noviembre": cada mes arranca con el presupuesto anterior sin pasos manuales y sin que una lectura escriba. La primera edición lo guarda copiando las heredadas, en la misma transacción.
- Cambiar `start_day` guarda el periodo en curso; el siguiente va hasta el día anterior al nuevo día de inicio (periodo de transición). Un periodo guardado nunca cambia de fechas.

### `budget_lines`

| Columna | Tipo | Notas |
|---|---|---|
| `period_id` | FK cascade | |
| `category_id` | FK restrict | Categoría o grupo de gasto. Único por periodo |
| `amount` | bigint > 0 | Monto planeado, moneda base |
| `behavior` | enum | `fixed` (se espera completo al inicio: arriendo, cuotas) o `variable` (se gasta parejo: mercado) |
| `rollover` | bool | Arrastre del periodo anterior. Default `false` |

Una línea de grupo cubre el grupo y sus categorías. En un periodo, un grupo tiene **o** línea de grupo **o** líneas por categoría, nunca ambas.

### `fund_categories` (vínculo fondo ↔ categoría)

| Columna | Tipo | Notas |
|---|---|---|
| `account_id` | FK accounts | Cuenta `fund` en moneda base |
| `category_id` | FK categories | Categoría o grupo de gasto. Máximo un vínculo activo por categoría, contando su grupo |
| `starts_on` | date | Desde cuándo su gasto sale del fondo. Default: inicio del periodo actual |
| `ends_on` | date nullable | Desvincular cierra con la fecha de hoy; la fila se conserva para no reescribir el pasado |

**Relación con el presupuesto:** el vínculo es del fondo y existe aunque no haya presupuesto. Si la categoría de una línea está vinculada, la línea **conserva su monto planeado** (el plan) y muestra el disponible del fondo (el dinero). Ver la decisión 3.

### `goals`

| Columna | Tipo | Notas |
|---|---|---|
| `name` | str(60) | |
| `account_id` | FK accounts | Cuenta de activo que guarda el ahorro. Máximo una meta activa por cuenta |
| `target_amount` | bigint > 0 | En la moneda de la cuenta |
| `target_date` | date nullable | Sin fecha no hay aporte sugerido |
| `is_archived` | bool | |

### `loans` (fichas de crédito)

| Columna | Tipo | Notas |
|---|---|---|
| `name` | str(60) | "Crédito vehículo" |
| `installment_amount` | bigint > 0 | Total debitado por cuota, moneda base |
| `installments_total` | int 1–600 | |
| `first_due_on` | date | Primera cuota; su día es el de pago cada mes |
| `category_id` | FK categories | Subcategoría de Créditos de las cuotas. Única entre fichas activas |
| `account_id` | FK nullable | Cuenta que paga (para próximos pagos) |
| `is_archived` | bool | |

La ficha no es una cuenta ni crea movimientos: cada cuota sigue siendo un gasto en su categoría.

### `recurrences` y `recurrence_occurrences`

| Columna (`recurrences`) | Tipo | Notas |
|---|---|---|
| `name` | str(60) | "Salario", "Arriendo", "Suscripción música" |
| `kind` | enum | `income`, `expense`, `transfer` |
| `amount`, `is_estimate` | bigint > 0, bool | Moneda de la cuenta; `is_estimate` se muestra con "≈" (servicios) |
| `account_id`, `to_account_id` | FK | `to_account_id` solo en transferencias (aportes a fondos o al ahorro) |
| `category_id`, `description`, `payee` | | Mismas reglas que `transactions`; se copian al movimiento |
| `frequency` | enum | `weekly`, `biweekly`, `monthly`, `semimonthly`, `yearly` |
| `anchor_on`, `ends_on` | date | Primera ocurrencia (define día de la semana o del año) y fin opcional |
| `days_of_month` | 1 o 2 ints 1–31 | `monthly` y `semimonthly` (15 y 31); 31 = último día |
| `loan_id` | FK nullable, único | La cuota de un crédito |
| `is_active` | bool | |

`recurrence_occurrences` guarda **solo lo resuelto**: `recurrence_id`, `due_on` (único por plantilla), `status` (`confirmed` | `skipped`) y `transaction_id` con cascade (borrar el movimiento devuelve la ocurrencia a pendiente).

**Recomendación: nada "pendiente" en el libro.** Las ocurrencias se calculan desde la plantilla y aparecen en "Próximos pagos"; confirmar crea el movimiento real con un toque. Saldos y reportes no excluyen nada y una plantilla mal hecha no ensucia el historial (decisión 4).

**Cambio en `transactions`:** nuevo `source` = `recurrence`, con `source_ref` = `<plantilla>:<fecha>`.

## 3. Reglas y cálculos

*d* = día del periodo (1 = `starts_on`), *D* = días del periodo. Límite de una línea = `amount` + arrastre. Gastado de una línea = gasto del periodo en su categoría (o en el grupo y sus categorías).

**Ritmo** (división entera; *R* = mín(`fixed_ramp_days`, *D*)):

```
planeado(d) = fijo × mín(d, R) ÷ R  +  variable × d ÷ D
```

- *fijo* y *variable* suman los límites de cada tipo; planeado(*D*) = presupuesto total.
- Diferencia = gastado total (incluido lo sin presupuestar) − planeado(hoy); menos de $ 1.000 es "justo al ritmo".
- Cada línea variable marca su ritmo de hoy (límite × *d* ÷ *D*); las fijas no.
- **Quincenas:** días 1–15 y 16–*D* del periodo (en mes calendario, 1–15 y 16–fin). Planeado de una quincena = planeado(fin) − planeado(inicio − 1).

**Excedido y sin presupuestar**

- Excedida: gastado > límite → "Excedido en $ X · N %". Ninguna validación del libro consulta presupuestos.
- Sin presupuestar: gasto positivo de categorías sin línea propia ni de su grupo, con `suggested_amount` = ese gasto redondeado hacia arriba a 50.000 COP.
- Invariante: Σ gastado de las líneas + sin presupuestar = gastado total.

**Arrastre:** si la categoría tuvo línea con `rollover` en el periodo anterior, arrastre = límite − gastado de ese periodo; si no, 0. El límite anterior ya trae su arrastre, así que se acumula mientras la cadena siga, y puede ser negativo. Una sola consulta de gasto por periodo recorre la cadena.

**Disponible de un fondo** (con al menos un vínculo; sin vínculos el fondo solo muestra su saldo):

```
disponible = saldo del fondo antes del primer vínculo
           + aportes netos desde entonces
           − gasto del fondo desde entonces
```

- **Aportes netos:** transferencias recibidas, ingresos y ajustes (±) del fondo, menos transferencias a cuentas de activo. **Las transferencias del fondo a una tarjeta no cuentan**: pagan gasto ya descontado.
- **Gasto del fondo:** gasto en categorías vinculadas desde cualquier cuenta (dentro de las fechas de cada vínculo), más el gasto desde el propio fondo en otras categorías.
- **Vista por periodo:** disponible al inicio del periodo + aportes del periodo − gasto del periodo. Se arranca del **disponible**, no del saldo: la tarjeta suele pagarse en el periodo siguiente, y con el saldo esas compras desaparecerían (4.2, paso 5).
- **Control:** `por pagar = saldo − disponible = gasto vinculado con otras cuentas − pagos del fondo a tarjetas`. Es lo que hay que transferir al pagar el extracto. Si es negativo, el fondo pagó de más y se avisa.
- "Conciliar saldo" (rendimientos) mueve saldo y disponible por igual.

**Metas**

- Ahorrado = saldo de la cuenta; avance = mín(100 %, ahorrado ÷ objetivo). El total en metas se valora como el patrimonio.
- Meses restantes = máx(1, (año meta − año hoy) × 12 + mes meta − mes hoy); aporte sugerido = (objetivo − ahorrado) ÷ meses, hacia arriba a la unidad de la moneda.
- Aportado en el periodo = transferencias netas recibidas por la cuenta (los ajustes no cuentan). Estado: `reached`, `overdue` o `in_progress`.

**Créditos (por calendario)**

- La cuota *k* vence en `first_due_on` + (*k* − 1) meses (último día si el mes es corto). Pagadas = cuotas vencidas a hoy, con tope en el total; última cuota = fecha de la *N*; por pagar aprox. = faltan × cuota (no es el saldo del banco).
- Verificación: la última cuota vencida está "registrada" si hay un gasto en la categoría de la ficha ese mes; si no, "Cuota de noviembre sin registrar".
- Resumen: total mensual en cuotas y su % sobre el ingreso promedio de los últimos 3 meses completos.

**Próximo pago de tarjeta** (con `statement_day` *S* y `payment_due_day` *P*; sin ellos, la deuda actual)

- Último corte = la fecha más reciente ≤ hoy con día *S*. A pagar = máx(0, −saldo al corte − transferencias recibidas después). Fecha límite = el primer día *P* tras el corte. Ciclo en curso = gasto posterior al corte.
- Es **estimado**: el libro usa la fecha de compra y el banco la de aplicación. Ejemplo: corte 20, pago 5; saldo al 20 nov −1.800.000 y abono de 500.000 el 25 → 1.300.000 el 5 dic.

**Recurrentes**

- Pendientes = ocurrencias sin resolver desde 60 días atrás hasta hoy + 30; las vencidas son "Atrasado". Días 29–31 se ajustan al fin de mes.
- **Confirmar** crea el movimiento con `TransactionService` (mismas validaciones, monto y fecha editables) y la ocurrencia, en una transacción; repetir → 409.
- **Coincidencia:** un movimiento sin ocurrencia del mismo tipo, cuenta y categoría a ±3 días se ofrece como `match`; "Es este" lo vincula sin duplicar (cubre Siri y Wallet).
- **Omitir** se puede deshacer. Borrar una plantilla no borra movimientos.

**Integridad:** unir categorías mueve líneas (sumando si el destino ya tiene), vínculos y fichas. Borrar una categoría o cuenta usada aquí → 409; archivarla se permite.

## 4. Recetario

### 4.1 Presupuesto mensual desde el día de pago

`start_day` = 25 → periodo del 25 nov al 24 dic (*D* = 30).

| Paso | Acción | Resultado |
|---|---|---|
| 1 | "Editar montos": Arriendo 2.000.000, Servicios públicos 300.000, Vehículo 1.200.000 (fijos); Mercado 1.000.000, Restaurantes 400.000 (variables) → "Guardar montos" | Periodo guardado; total 4.900.000 (fijo 3.500.000, variable 1.400.000) |
| 2 | Día 6 (30 nov): gastado 2.600.000 (arriendo, servicios, 300.000 de mercado) | planeado(6) = 3.500.000 × 6 ÷ 10 + 1.400.000 × 6 ÷ 30 = 2.380.000 → "Vas $ 220.000 por encima del ritmo". Mercado: 300.000 de 1.000.000, ritmo de hoy 200.000 |
| 3 | Vista por quincena | 25 nov–9 dic: 4.200.000 planeados; 10–24 dic: 700.000 |
| 4 | 25 dic, sin cambios | El periodo nuevo hereda las líneas; la primera edición lo guarda |

### 4.2 Fondo de mercado, un ciclo completo

Mes calendario. "Fondo de mercado" vinculado a Alimentación > Mercado desde el 1 nov, saldo 0. Tarjeta Visa: corte 20, pago 5.

| Paso | Fecha | Registro | Saldo | Disponible | Por pagar |
|---|---|---|---|---|---|
| 1 | 1 nov | `transfer` Banco A → Fondo 1.000.000 | 1.000.000 | 1.000.000 | 0 |
| 2 | 3 nov | `expense` Tarjeta Visa −300.000 · Mercado | 1.000.000 | 700.000 | 300.000 |
| 3 | 17 nov | `expense` Tarjeta Visa −250.000 · Mercado | 1.000.000 | 450.000 | 550.000 |
| 4 | 24 nov | `expense` Tarjeta Visa −200.000 · Mercado (después del corte) | 1.000.000 | 250.000 | 750.000 |
| 5 | 1 dic | `transfer` Banco A → Fondo 1.000.000 | 2.000.000 | 1.250.000 | 750.000 |
| 6 | 5 dic | `transfer` Fondo → Tarjeta Visa 550.000 (compras del extracto del 20 nov) | 1.450.000 | 1.250.000 | 200.000 |
| 7 | 31 dic | "Conciliar saldo": el banco muestra 1.458.000 → `adjustment` +8.000 | 1.458.000 | 1.258.000 | 200.000 |

- **Consultar (paso 4):** la línea Mercado dice "Gastado 750.000 de 1.000.000 · Fondo de mercado: disponible 250.000"; Cuentas, "Disponible 250.000 · Por pagar a tarjetas 750.000".
- **Diciembre:** 250.000 al inicio + 1.008.000 de aporte y ajuste − 0 = 1.258.000. Arrancando del saldo (1.000.000) quedaría inflado en 750.000.
- Pagar la tarjeta no cambia el disponible. Las compras de otras categorías del extracto se pagan desde otra cuenta; si salen del fondo, por pagar queda negativo y se avisa.

### 4.3 Fondo de arriendo, pagando desde el fondo

"Fondo de arriendo" vinculado a Vivienda > Arriendo desde el 1 nov, con saldo 2.000.000. Recurrente: `transfer` de 1.000.000 los días 15 y 31.

| Fecha | Registro | Saldo = disponible |
|---|---|---|
| 1 nov | `expense` Fondo de arriendo −2.000.000 · Arriendo | 0 |
| 15 nov / 30 nov | `transfer` Banco A → Fondo de arriendo 1.000.000 | 1.000.000 / 2.000.000 |
| 1 dic | `expense` arriendo de diciembre | 0 |

El arriendo cuenta una vez como gasto (línea fija: 2.000.000 de 2.000.000); los aportes son transferencias. Sin tarjeta, por pagar siempre es 0.

### 4.4 Meta sobre una cuenta de ahorro

Cuenta `savings` "Ahorro hijo" con 3.500.000 el 29 nov 2026; meta 10.000.000 al 31 dic 2027.

| Paso | Acción | Resultado |
|---|---|---|
| 1 | Crear la meta | 35 %; sugerido 6.500.000 ÷ 13 meses = 500.000 |
| 2 | 1 dic: `transfer` Banco A → Ahorro hijo 500.000 | 40 %; "Este periodo aportaste 500.000 de 500.000"; sugerido 6.000.000 ÷ 12 = 500.000 |
| 3 | "Conciliar saldo" con 20.000 de rendimientos | `adjustment` +20.000: sube lo ahorrado; no es aporte ni ingreso |

Es ahorro, no fondo: no tiene categorías ni aparece en Presupuestos.

### 4.5 Ficha del crédito del vehículo

| Paso | Acción | Resultado |
|---|---|---|
| 1 | Ficha: cuota 1.200.000, 60 cuotas, primera el 5 sep 2024, Créditos > Vehículo, Banco A; "Agregar a próximos pagos" | Ficha y recurrente mensual del día 5 con `loan_id` |
| 2 | Ver la ficha el 29 nov 2026 | 27 pagadas, faltan 33, última ago 2029, por pagar aprox. 39.600.000; "Cuota de noviembre registrada" |
| 3 | 5 dic: "Cuota 28 de 60 · 1.200.000" → Registrar (el monto se puede corregir) | `expense` Banco A −1.200.000 · Créditos > Vehículo, `source=recurrence` |

Crear o editar la ficha no cambia ningún saldo ni el patrimonio.

### 4.6 Salario quincenal como recurrente

| Paso | Acción | Resultado |
|---|---|---|
| 1 | Plantilla `income` 2.500.000 · Banco A · Salario · `semimonthly` 15 y 31 | Ninguna fila en el libro |
| 2 | El 15 nov fue domingo y el pago llegó el viernes 13 | Registrar con fecha 13; ocurrencia del 15 confirmada |
| 3 | El 30 nov ya se registró con Siri | "Parece registrado" → "Es este" vincula sin duplicar |
| 4 | Se borra ese movimiento | La ocurrencia vuelve a pendiente |

### 4.7 Gasto sin presupuestar

| Paso | Acción | Resultado |
|---|---|---|
| 1 | `expense` Tarjeta Visa −120.000 · Regalos y donaciones (sin línea) | 201, sin bloqueo |
| 2 | Presupuestos | "Sin presupuestar: Regalos y donaciones 120.000 · Crear presupuesto de 150.000"; suma al total y al ritmo |
| 3 | "Crear presupuesto" | Línea variable de 150.000 en el periodo actual (lo guarda si era heredado), con deshacer |

### 4.8 Lo que no es fondo

| Caso | Registro |
|---|---|
| Ahorro para un hijo | Cuenta `savings` con meta; aportes por transferencia |
| Dinero entregado a un familiar que lo administra | `expense` al entregarlo (por ejemplo, Entretenimiento > Salidas): ya salió |
| Fondo de imprevistos sin categorías | Cuenta `fund` sin vínculos: muestra su saldo |
| Rendimientos | Nunca se registran: "Conciliar saldo" crea un `adjustment`, que no es ingreso |

## 5. API (`/v1`)

| Endpoint | Qué hace | Acceso |
|---|---|---|
| `GET` · `PUT /budget-settings` | `start_day`, `fixed_ramp_days` | `reports:read` · sesión |
| `PUT /budgets/{starts_on}/lines` | Reemplaza las líneas ("Guardar montos") | sesión |
| `PUT` · `DELETE /budgets/{starts_on}/lines/{category_id}` | Crea, cambia o quita una línea | sesión |
| `GET` · `PUT /accounts/{id}/fund-categories` | Vínculos del fondo; el `PUT` recibe el conjunto y cierra los que salen | `accounts:read` · sesión |
| `GET /goals` · `POST`, `PATCH`, `archive`, `DELETE` | Metas con avance, sugerido y estado | `reports:read` · sesión |
| `GET /loans` · `POST`, `PATCH`, `archive`, `DELETE` | Fichas con cuotas, verificación y resumen | `reports:read` · sesión |
| `GET /recurrences` · `POST`, `PATCH`, `DELETE` | Plantillas | `reports:read` · sesión |
| `POST /recurrences/{id}/occurrences/{due_on}/confirm` | Crea el movimiento (con cambios) o vincula `transaction_id` | `transactions:write` |
| `POST …/{due_on}/skip` · `DELETE …/{due_on}` | Omite o deshace | `transactions:write` |
| `GET /reports/budget-status?on=` | Periodo (`inherited_from`), totales, `pace_diff`, líneas con límite, gastado, ritmo de hoy y fondo, sin presupuestar, quincenas y `planned_by_day` | `reports:read` |
| `GET /reports/daily-spending?from&to` | Gasto neto diario y acumulado, máx. 92 días (vacío de la Fase 2) | `reports:read` |
| `GET /reports/funds?on=` | Saldo, disponible, por pagar y vista del periodo por fondo | `reports:read` |
| `GET /reports/card-statements` | Corte, saldo al corte, abonos, a pagar, fecha límite y ciclo en curso (vacío de la Fase 2) | `reports:read` |
| `GET /reports/upcoming?days=30` | Recurrentes (con `match`) y pagos de tarjeta, por fecha | `reports:read` |

- `starts_on` debe ser inicio de periodo (si no, 422); escribir en uno heredado lo guarda.
- **Scopes:** ninguno nuevo. Las lecturas usan `reports:read`, como los reportes actuales (los vínculos, `accounts:read`). Las escrituras de planificación exigen sesión, como cuentas y categorías. Confirmar u omitir exige `transactions:write` porque escribe en el libro. Las herramientas MCP `get_budget_status` y `get_upcoming_payments` (Fase 6) usarán `budget-status` y `upcoming`.

## 6. Frontend

El cliente no recalcula: ritmo, disponible, avance y cuotas llegan del API y `model/` solo arma textos. Las escrituras de planificación invalidan también los reportes.

| Pantalla | Cambio |
|---|---|
| Navegación | Barra móvil Inicio · Movimientos · (+) · **Presupuestos** · Cuentas, como en el prototipo; "Más" pasa al ícono del encabezado. La barra lateral suma Presupuestos, Metas, Créditos y Próximos pagos |
| Presupuestos (`/presupuestos`) | Barra apilada por grupo con marca de ritmo; líneas con etiqueta "fijo", marca de hoy en las variables y "Excedido en $ X · N %" en rojo; "Editar montos" en línea y "Guardar montos"; hoja `?linea=` para fijo/variable y arrastre; "Sin presupuestar" con "Crear presupuesto" y deshacer; selector de periodo, Mes / Quincena y "Heredado de…"; "Fondo de mercado · disponible $ X" en las vinculadas |
| Inicio | Con presupuesto, titular "Vas $ X por encima / por debajo del ritmo", ritmo planeado en la gráfica y KPI Gastado, Disponible/Excedido, Sin presupuestar y Excedidos. Sin presupuesto, sigue la comparación con el mes anterior. La gráfica usa `daily-spending` |
| Próximos pagos | Panel de Inicio y `/proximos`: atrasados primero, "Registrar" de un toque, "Es este", "Omitir" y plantillas. Tarjetas con extracto estimado |
| Cuentas | Fondos con "Disponible $ X" y "Por pagar a tarjetas $ Y", y "Categorías que cubre" en su formulario. Tarjetas con "Próximo pago $ X · 5 dic (estimado)" |
| Metas (`/metas`) | %, riel con estaciones 25/50/75/100, ahorrado, meta, aporte sugerido y aportado este periodo |
| Créditos (`/creditos`) | "$ X al mes en cuotas · Y % de tu ingreso"; puntos por cuota (una fila por año), pagadas, faltan, última y próxima cuota, aviso si falta la del mes |
| Ajustes | "Presupuesto": día de inicio y días de gastos fijos |

## 7. Pruebas

- **Nunca bloquea:** un gasto que excede su línea o deja un fondo en negativo responde 201.
- **Periodos:** `start_day` 1 y 25 en meses de 28 a 31 días; herencia sin escribir al leer; copia en la primera edición; transición al cambiar el día; exclusividad grupo/categoría.
- **Gasto:** transferencias, pagos de tarjeta y ajustes no cuentan; devoluciones restan; Σ líneas + sin presupuestar = total.
- **Ritmo:** planeado(*D*) = total, no decrece, fijos completos el día *R*, aritmética exacta, quincenas que suman el total. **Arrastre:** acumulado, negativo, 0 sin `rollover`.
- **Fondos:** disponible = saldo − por pagar siempre; pagar la tarjeta desde el fondo no cambia el disponible, aunque caiga en el periodo siguiente; gasto directo desde el fondo cuenta una vez; ajuste mueve saldo y disponible igual; sobrepago avisado; fondo en otra moneda no se vincula.
- **Metas y créditos:** sugerido redondeado hacia arriba; cumplida y vencida; cuotas en el día anterior y el día de pago, día 31 en febrero, tope; crear una ficha no cambia el patrimonio.
- **Recurrentes:** frecuencias y fin de mes; confirmar crea un solo movimiento; repetir 409; borrar el movimiento reabre; omitir y deshacer; coincidencia a ±3 días; nada en `transactions` antes de confirmar.
- **Tarjetas:** saldo al corte, abonos posteriores, *P* antes y después de *S*.
- **Transversal:** `daily-spending` cuadra con `spending-by-category`; scopes (403); aislamiento (404); migraciones sincronizadas.

## 8. Entrega

Commits por unidad de trabajo con su migración y pruebas; un PR de más de ~400 líneas se encadena.

**Backend:** (1) `feat(budgets)` ajustes, periodos y líneas · (2) `feat(reports)` `daily-spending` y `budget-status` · (3) `feat(funds)` vínculos y reporte de fondos · (4) `feat(goals)` · (5) `feat(loans)` · (6) `feat(reports)` extracto estimado de tarjetas · (7) `feat(recurrences)` plantillas, ocurrencias, `source=recurrence` y `upcoming` · (8) `docs` resultado en `rebuild-plan.md`.

**Frontend** (tipos regenerados donde haga falta): (1) `feat(nav)` Presupuestos en la barra · (2) `feat(budgets)` Presupuestos y sus ajustes · (3) `feat(dashboard)` Inicio con ritmo del presupuesto · (4) `feat(accounts)` disponible de fondos y extracto de tarjetas · (5) `feat(goals)` Metas · (6) `feat(loans)` Créditos · (7) `feat(upcoming)` Próximos pagos.

## 9. Decisiones por confirmar

1. **Inicio del periodo.** (a) Mes calendario: coincide con extractos, `cash-flow` y los reportes mensuales de la Fase 6. (b) Día de pago: alinea entradas y salidas, pero parte el mes frente a esos reportes. **Recomendación:** construir el día configurable (es barato con periodos guardados) y usar el día 1; con salario quincenal (15 y último día), el mes ya empieza justo después de un pago.
2. **Líneas por categoría o grupo.** (a) Solo categoría, como el prototipo: simple, pero muchas líneas pequeñas. (b) Ambas, exclusivas por grupo: flexible y sin conteo doble. (c) Ambas, con el grupo como bolsa del resto: más flexible pero ambiguo. **Recomendación:** (b).
3. **Línea vinculada a un fondo.** (a) Conserva su monto y muestra el disponible: dos números claros, plan y dinero. (b) Su límite es el dinero del fondo: un número, pero salta con cada aporte, y en fondos que acumulan para el mes siguiente (arriendo) inflaría el presupuesto y el ritmo. **Recomendación:** (a).
4. **Recurrentes.** (a) Próximos calculados con confirmación de un toque y coincidencia: el libro solo tiene lo que pasó. (b) Crear el movimiento en la fecha: requiere cron y registra lo que no pasó o cambió de monto. (c) Filas pendientes en el libro: todo reporte tendría que excluirlas. **Recomendación:** (a).
5. **Cuotas pagadas.** (a) Por calendario con verificación del mes: coincide con el banco y detecta el olvido. (b) Contar gastos de la categoría: falla con abonos extra, cuotas tardías o adelantadas y el historial migrado. **Recomendación:** (a).
6. **Arrastre.** (a) Apagado por defecto; al activarlo arrastra sobrante y faltante. (b) Solo sobrante: esconde los excesos. (c) Encendido por defecto: meses viejos moverían los límites de hoy sin decidirlo. **Recomendación:** (a); para ahorrar por categoría están los fondos.
