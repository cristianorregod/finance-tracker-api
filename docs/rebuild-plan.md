# Plan de reconstrucción — Finance Tracker

Plan de implementación para reconstruir `finance-tracker-api` y `finance-tracker-app` sobre un modelo de dominio que soporte deuda, tarjetas de crédito, metas de ahorro, presupuestos por categoría, análisis con IA y captura externa (Atajos de iOS / MCP), migrando los datos existentes.

Orden: **proteger → base → núcleo → migrar → capturar → planificar → analizar**.

## Estado

| Fase | Descripción | Estado |
|---|---|---|
| 0 | Estabilizar el sistema actual | Código listo (sin desplegar) |
| 1 | Base del nuevo backend | Completa |
| 2 | Núcleo contable + nuevo frontend | Completa: backend y frontend reescritos ([diseño](design/phase-2-ledger.md)), sin desplegar |
| 3 | Migración de datos y corte | Migración lista y aprobada ([diseño](design/phase-3-migration.md)); el corte se hace al final de la reconstrucción |
| 4 | Captura desde iPhone (API keys) | Completa: backend y app ([diseño](design/phase-4-capture.md)), sin desplegar |
| 5 | Planificación (budgets, metas, deudas, recurrentes) | Completa: backend y app ([diseño](design/phase-5-planning.md)), sin desplegar |
| 6 | Análisis con IA y MCP | Pendiente |

## Diagnóstico del sistema actual (resumen)

- **Modelo de dominio**: el campo `type` de la transacción intenta representar gasto, ahorro, transferencia y pago de deuda, pero el backend solo distingue `INCOME` del resto.
- **Saldos no negativos** (`services/transaction.py`, schema `ge=0`): las tarjetas de crédito solo pueden representarse como "cupo disponible", lo que infla el patrimonio.
- **Budgets como candado**: un gasto que supera el budget se rechaza en lugar de registrarse y señalarse.
- **Ahorros sin destino**: un `SAVING` sin cuenta destino descuenta el origen y el dinero desaparece.
- **Contadores incrementales** (`current_balance`, `spent_amount`, `remaining_amount`) que se descuadran con el tiempo.
- **Seguridad**: registro de usuarios público, endpoints sin JWT y secretos en logs (corregido en la Fase 0).
- **Frontend**: datos del servidor en Redux sin invalidación (react-query montado pero sin uso), vistas sin URL, fechas desplazadas un día por parseo UTC, sin PWA y sin tests.

## Modelo de dominio objetivo

- **Cuentas**: `kind` = `asset` | `liability`, con subtipos (corriente, ahorro, efectivo, billetera, inversión, fondo | tarjeta de crédito). Saldo con signo y **calculado** a partir de los movimientos. Las tarjetas guardan cupo, día de corte y día de pago. El disponible de una tarjeta es cupo + saldo.
- **Movimientos**: `income` | `expense` | `transfer`, con `group_id` para operaciones de varias partes (por ejemplo, una compra dividida entre categorías). Categoría obligatoria en ingresos y gastos.
- **Pago de tarjeta** = transferencia de un activo a la tarjeta (el gasto ya se contó al comprar).
- **Cuota de crédito** = un gasto en la categoría Créditos por el valor total debitado, sin separar capital, intereses ni seguro. Los créditos no son cuentas.
- **Ahorro** = transferencia a una cuenta de ahorro, con **metas** asociadas (objetivo, fecha, aportes).
- **Fondo** = bolsillo de dinero apartado para un fin (cuenta `fund`). Aportar es una transferencia al fondo; pagar la tarjeta con el fondo es una transferencia fondo → tarjeta. Los rendimientos no se registran: una conciliación periódica (`adjustment`, que no cuenta como ingreso ni gasto) iguala el saldo real.
- **Categorías** en árbol (grupo → categoría), tipadas como ingreso o gasto.
- **Budgets**: plan por periodo compuesto por líneas por categoría o grupo. El gasto se calcula; superar una línea se señala y nunca se bloquea. Lo no presupuestado cae en "Sin presupuestar". Los pagos de tarjeta no llevan categoría para no contar doble.
- **Recurrentes**: reglas que generan movimientos pendientes de confirmar y una vista de próximos pagos.

## Fases

### Fase 0 · Estabilizar el sistema actual

- [x] Respaldo completo de la base de datos, verificado (SQLite restaurable, dump SQL y manifiesto con conteos y checksums), guardado fuera del repositorio en `../finance-tracker-backups/`.
- [x] Proteger `POST /users` (solo administradores) y exigir JWT en `/accounts`, `/budgets` y `/categories`.
- [x] Eliminar secretos y datos financieros de los logs (`print`, eco de SQL, `console.log` de la contraseña en el login).
- [x] Respuestas de error genéricas (sin `str(e)` interno) y mensaje de login uniforme. Los errores de validación de negocio al crear transacciones responden 400 con el detalle.
- [x] CORS configurable por variable de entorno (`CORS_ORIGINS`) y `LOCAL_DATABASE_URL` opcional para correr el API contra una copia local.
- [x] Verificado con 23 pruebas contra una copia del respaldo, usando la misma versión de FastAPI de producción (0.111.0).
- [ ] Desplegar los cambios y definir `CORS_ORIGINS` con el dominio del frontend en el hosting.
- [ ] Rotar `JWT_SECRET_KEY` por un valor aleatorio de al menos 32 bytes (la clave actual es corta); las sesiones activas deberán iniciar sesión de nuevo.

**Listo cuando:** ningún endpoint de datos responda sin autenticación y no queden secretos en los logs.

### Fase 1 · Base del nuevo backend

- Organización por dominio: `ledger/`, `budgeting/`, `goals/`, `debts/`, `insights/`, `integrations/`, `identity/`. Reglas de negocio en Python puro y repositorios con SQLAlchemy 2 (tipado con `Mapped`).
- Alembic, pytest, ruff, pydantic-settings, sesión por request vía `Depends` y errores de dominio mapeados a 4xx.
- **Base de datos nueva en Turso.** La actual queda intacta como respaldo y como origen de la migración.
- `user_id` en todas las tablas; tokens de acceso más refresh.
- Montos como enteros; zona horaria `America/Bogota` configurada.
- CI con lint y tests en cada PR.

**Resultado (implementado):**

- El código nuevo vive en `app/` y convive con el código viejo hasta la Fase 2. Se ejecuta con `uv run uvicorn app.main:app` (ver `README.md`).
- **Python 3.13** fijado con uv: el driver de Turso (`sqlalchemy-libsql` → `libsql-experimental`) solo publica binarios hasta cp313.
- **Variables propias** (`DATABASE_URL`, `DATABASE_AUTH_TOKEN`, `AUTH_JWT_SECRET`): el API nuevo nunca lee las `TURSO_*` del API viejo, para que no pueda escribir en la base de producción actual. `AUTH_JWT_SECRET` exige al menos 32 caracteres.
- **Autenticación**: access token JWT de 15 minutos más refresh token opaco de 30 días guardado como hash, con rotación en cada uso y revocación de toda la sesión si se reutiliza un token ya rotado. Login con respuesta y tiempo uniformes ante email desconocido, contraseña incorrecta o usuario inactivo. Hashes bcrypt compatibles con el usuario existente.
- **`Principal`** como abstracción de quien llama (`auth_method` = `jwt` | `api_key`), para agregar API keys en la Fase 4 sin tocar los routers.
- Rutas bajo `/v1`; errores con formato único `{"error": {"code", "message"}}`; 500 sin detalles internos.
- Alembic con modo batch para SQLite; una prueba verifica que las migraciones coincidan con los modelos.
- 50 pruebas sobre SQLite local; CI en GitHub Actions con ruff y pytest.
- **Pendiente de validar contra una base Turso real (Fase 3):** el `PRAGMA foreign_keys=ON` que se activa en cada conexión y la conversión de URLs `libsql://` (probada solo sin conexión).

### Fase 2 · Núcleo contable + nuevo frontend

- **Backend**: cuentas `asset`/`liability`, movimientos `income`/`expense`/`transfer` con `group_id`, categorías en árbol, saldos calculados con SQL, endpoint de patrimonio, CRUD completo (incluye DELETE), filtros, paginación y búsqueda.
- **Tests de invariantes**: una compra con tarjeta aumenta la deuda; pagar la tarjeta no cambia el patrimonio; una transferencia es neutra.
- **Frontend reescrito**: TypeScript, TanStack Query, rutas reales y PWA instalable. Tipos generados desde el OpenAPI del backend. Pantallas de cuentas, movimientos y **captura rápida** (monto con teclado numérico → categoría frecuente → guardar; cuenta y fecha por defecto).

**Listo cuando:** se puede registrar y consultar el día a día en la app nueva.

**Resultado del backend (2026-11-28):** implementado según el diseño aprobado en 6 commits (monedas y TRM, cuentas, categorías, movimientos, saldos y reportes, eliminación del API viejo), con 254 pruebas. Decisiones de implementación relevantes: las tasas solo las carga un administrador; corregir una tasa o sincronizar la TRM recalcula automáticamente `amount_base` de los movimientos afectados; el patrimonio responde error si falta la tasa de una moneda con saldo. El código viejo se eliminó en `5a2aee4` y sigue disponible en el historial de git.

**Resultado del frontend (2026-11-29):** la propuesta de rediseño se aprobó como prototipo funcional y la app se reescribió en `finance-tracker-app` (React 19, TypeScript, React Router 7, TanStack Query, tipos generados del OpenAPI, CSS propio y PWA instalable), con 153 pruebas. Incluye inicio, movimientos, captura rápida (texto rápido, compras divididas, transferencias entre monedas), cuentas con pago de tarjeta y gestión de categorías. Mientras no existan presupuestos, el inicio compara el gasto con el mismo punto del mes anterior. Vacíos del backend a resolver en fases siguientes:

- No hay reporte de gasto diario: la gráfica de ritmo pagina `/v1/transactions`.
- La búsqueda `q` no considera el nombre de la categoría.
- La página de movimientos no devuelve el total de resultados.
- Las tarjetas no tienen saldo de corte: los próximos pagos muestran la deuda actual.
- Las categorías por defecto no traen color: el frontend asigna el color de cada grupo por nombre.

### Fase 3 · Migración de datos y corte

**Viabilidad: sí.** El historial es continuo, sin duplicados y casi todos los ingresos y gastos tienen categoría. Hallazgos del perfilado (solo lectura):

| Hallazgo | Tratamiento |
|---|---|
| Saldos guardados no cuadran con los movimientos en la mayoría de las cuentas | No se migran: se recalculan y se concilian contra saldos reales |
| Gastos con cuenta destino = tarjeta de crédito | Son pagos de tarjeta → transferencias (algunos además contaban en un budget) |
| Gastos "Debt Payments" sin destino | Se separan por título: costos financieros (intereses, seguro deudor, cuota de manejo, 4x1000) → gasto; cuotas o abonos a crédito → gasto en Créditos |
| `SAVING` sin cuenta destino | Por el título corresponden a metas identificables → cuenta o meta destino |
| `budget_id` histórico inconsistente (una categoría repartida en varios budgets) | No se migra tal cual; el histórico se recalcula por categoría y los montos de los budgets actuales sirven de punto de partida |
| `budget_cycles` | Se descarta (es derivable) |
| `recurring_expenses` | Vacía (viene de la rama sin fusionar `feat/recurring-expenses`) |
| Unos pocos registros anómalos | Revisión manual |

**Procedimiento:**

1. **ETL idempotente**: lee la base vieja en solo lectura y reconstruye la nueva desde cero en cada ejecución. La app vieja sigue en uso hasta el corte.
2. **Mapeos versionados (YAML)**: categorías viejas → nuevas; cuentas → nuevo tipo (el `initial_balance` de las tarjetas pasa a ser su cupo); reglas por título (regex) para clasificar; overrides por id para casos puntuales.
3. **Reporte de migración**: conteos por regla, lista de revisión manual y saldos calculados frente a reales.
4. **Conciliación**: un movimiento "Ajuste de conciliación" por cuenta en la fecha de corte, para que el saldo calculado sea igual al real.
5. **Validaciones automáticas**: conteos origen = destino + descartes explícitos; gasto por mes y categoría idéntico antes y después; patrimonio final = suma de saldos reales.
6. **Corte**: congelar la app vieja → ETL final → validar → apuntar el frontend nuevo → archivar la base vieja.

**Notas técnicas:** la base vieja es de un solo usuario (sin `user_id`) y guarda montos como float, que se redondean a unidades menores. `INCOME` suma a `to_account`; los demás tipos restan de `from_account` y, si hay `to_account`, son en realidad transferencias. El ETL usa `TransactionService` con `source=migration` y `source_ref` = id viejo; los hashes bcrypt de contraseña se copian tal cual.

**Insumos que debe aportar el usuario:** saldo real de cada cuenta; deuda y cupo actual de cada tarjeta; ubicación física de cada ahorro; decisión sobre los registros anómalos.

**Resultado (2026-11-29):** el ETL `migrate-legacy` se validó contra una copia local de la base vieja: importa todos los registros salvo uno que ya absorbe la conciliación, deja cada cuenta igual a su saldo real con un ajuste por cuenta y es idempotente. El dueño revisó y aprobó el reporte de simulación. Las decisiones personales (saldos, reglas por título, overrides) viven en un archivo de configuración fuera del repositorio. Para el corte hacen falta un respaldo nuevo de la base vieja y los saldos reales de ese día.

### Fase 4 · Captura desde iPhone

- Tabla `api_keys`: hash SHA-256, prefijo visible, scopes (`transactions:write`, `reports:read`, ...), expiración, revocación y último uso. Autenticación unificada JWT o API key, con rate limiting.
- `POST /quick-entries` con texto libre (por ejemplo, `"45k almuerzo nequi"`): parser determinístico de monto, alias de cuenta y categoría según el historial; `Idempotency-Key` para evitar duplicados; respuesta con texto de confirmación para Siri.
- Atajos: registro por dictado y automatización de Apple Pay para compras con tarjeta (si las tarjetas lo soportan).

**Resultado (2026-11-29):** implementado según el [diseño](design/phase-4-capture.md) en el API y en la app. El API queda con 426 pruebas y la app con 178.

- **API keys** `ftk_<prefijo>_<secreto>`: solo se guarda el SHA-256 y el texto plano se muestra una vez. Cuatro scopes (`transactions:write`, `transactions:read`, `accounts:read`, `reports:read`) aplicados en todos los routers; gestionar keys, cuentas, categorías y lo de administrador exige sesión. Autenticación unificada con `Authorization: Bearer` (JWT o key). `last_used_at` se registra como máximo una vez por minuto, aunque el request falle.
- **Rate limiting** de 60 requests por minuto por key, en memoria del proceso (configurable con `API_KEY_RATE_LIMIT_PER_MINUTE`). En serverless es por instancia: un freno, no una garantía.
- **Alias de cuenta** normalizados (minúsculas, sin tildes ni puntuación) y únicos por usuario, editables desde el formulario de cuentas.
- **`POST /v1/quick-entries`** con texto ("45k almuerzo visa") o con los datos de una compra con Apple Pay (monto, comercio, tarjeta). Parser determinístico en el servidor (fuente de verdad): monto con los formatos de la app, cuenta por alias, nombre o la más usada recientemente, categoría por palabra clave, nombre, historial o "Otros gastos". Responde el movimiento (`source=quick_entry`) y una frase para Siri que avisa cuando adivinó la cuenta o la categoría. `Idempotency-Key` guardada 24 horas por usuario. `POST /v1/quick-entries/preview` interpreta sin registrar.
- **App:** pantallas "API keys" (lista, crear con la key visible una sola vez y botón de copiar, revocar con confirmación) y "Atajos de iPhone" (guía paso a paso con los valores para copiar). El parser local de texto rápido se alineó con el del servidor y sigue funcionando sin red; la app no usa `preview` todavía.
- **Verificado en local** contra una base SQLite nueva: login, creación de keys, entradas por texto y estructuradas, repetición con `Idempotency-Key` sin duplicar, 403 sin scope, 401 con una key revocada, 429 en el request 61 y ninguna key en texto plano en la base ni en los logs. En la app, crear y revocar una key y abrir la guía a 390 y 1280 px sin errores de consola.

Pendiente: desplegar; crear los atajos en el iPhone y confirmar con una compra real que el banco dispara la automatización de Wallet; decidir si el rate limit necesita un almacén compartido cuando haya más de una instancia.

### Fase 5 · Planificación

- **Budgets**: periodo mensual con día de inicio configurable (por ejemplo, día de pago) y vista por quincena; líneas por categoría o grupo; arrastre opcional; "Sin presupuestar"; ritmo de gasto; nunca bloquea.
- **Metas**: objetivo, fecha, aporte mensual sugerido y cuenta asociada.
- **Fondos y presupuesto**: vincular cada fondo a categorías del presupuesto, para que el gasto de esas categorías se compare con lo apartado en el fondo.
- **Deudas**: tarjetas con próximo pago estimado según el ciclo; ficha opcional por crédito (cuota, número de cuotas, fecha de inicio) que muestra cuotas pagadas y restantes, sin tocar saldos.
- **Recurrentes**: salario, arriendo, cuotas y suscripciones generan movimientos pendientes y una vista de próximos pagos.

**Resultado del backend (2026-11-29):** implementado según el [diseño aprobado](design/phase-5-planning.md) en 8 commits (presupuestos; reportes de gasto diario y estado del presupuesto; fondos; metas; créditos; extracto estimado de tarjetas; plantillas y ocurrencias de recurrentes; próximos pagos). El API pasa de 426 a 624 pruebas, con los casos del recetario (4.1 a 4.7) y sus cifras exactas. Cinco migraciones nuevas (`budget_settings`, `budget_periods`, `budget_lines`, `fund_categories`, `goals`, `loans`, `recurrences`, `recurrence_occurrences` y el origen `recurrence` en `transactions`).

- **Endpoints nuevos:** `budget-settings`, `budgets/{starts_on}/lines`, `accounts/{id}/fund-categories`, `goals`, `loans`, `recurrences` (con `confirm`, `skip` y deshacer por ocurrencia) y los reportes `budget-status`, `daily-spending`, `funds`, `card-statements` y `upcoming`. Las lecturas usan `reports:read` (los vínculos, `accounts:read`), las escrituras de planificación exigen sesión y confirmar u omitir exige `transactions:write`.
- **Verificado en local** contra una base SQLite nueva con el servidor corriendo: el ciclo completo del fondo de mercado (4.2, siete pasos con saldo, disponible, por pagar, extracto por tarjeta y vista de diciembre) y el ritmo del presupuesto desde el día de pago (4.1, con quincenas y periodo heredado) dan las cifras del diseño; `card-statements` y `upcoming` responden con el extracto del 20 de noviembre y los próximos pagos ordenados por fecha; confirmar dos veces responde 409.

Decisiones de implementación relevantes:

- **Cambio del día de inicio:** guarda el periodo en curso solo si tiene líneas (propias o heredadas). Sin presupuesto no hay nada que conservar y el nuevo día aplica de inmediato, en línea con "solo se guarda cuando recibe líneas propias".
- **Cobertura de las líneas:** una categoría con línea propia nunca cuenta otra vez en la línea de su grupo. La exclusividad grupo/categoría se valida al escribir; si mover una categoría de grupo deja ambas, el invariante Σ líneas + sin presupuestar = total se mantiene. Al unir categorías, las líneas de categoría se suman a la línea del grupo cuando quedarían las dos.
- **Sin presupuestar:** el total incluye categorías con más devoluciones que gastos (negativas) para conservar el invariante; la lista solo muestra las de gasto positivo. "Justo al ritmo" es una diferencia menor a 1.000 unidades de la moneda base.
- **Reporte de fondos "a una fecha" (`on`):** todas las cifras usan los movimientos hasta ese día. En la vista del periodo los aportes se derivan para que siempre cuadre, incluso en el periodo del primer vínculo. El "por pagar del extracto" de cada tarjeta nunca es negativo; el "por pagar" total sí puede serlo y entonces se marca `overpaid`.
- **Vínculos de fondos:** el `PUT` recibe `category_ids` y un `starts_on` opcional. Un vínculo nuevo nunca se solapa con uno cerrado de otro fondo (empieza al día siguiente); volver a agregar una categoría al mismo fondo reabre su vínculo; los que salen se cierran hoy (o se borran si aún no empezaban). Un grupo y una de sus categorías no se vinculan juntos.
- **Metas:** el aporte del periodo son las transferencias netas recibidas en el periodo de presupuesto actual; el total en metas se valora con la tasa más reciente y es nulo si falta una tasa. Solo existe `archive` (como en el diseño), sin desarchivar.
- **Créditos:** la categoría debe ser una categoría de gasto dentro de un grupo; el total mensual excluye fichas terminadas; el ingreso promedio usa los 3 meses calendario completos anteriores. `POST /loans` acepta `add_to_upcoming`, que crea en la misma transacción un recurrente mensual desde la próxima cuota hasta la última (exige la cuenta que paga, en moneda base). Borrar una ficha conserva su recurrente.
- **Extracto de tarjetas:** se calcula a hoy, en la moneda de la tarjeta; con día de corte pero sin día de pago no hay fecha límite.
- **Recurrentes:** `DELETE …/occurrences/{due_on}` deshace también una confirmación (el movimiento se conserva). Vincular un movimiento exige el mismo tipo. La coincidencia ofrece a cada ocurrencia, de la más antigua a la más nueva, el movimiento sin vínculo más cercano a ±3 días, y cada movimiento a una sola. Próximos pagos lista desde 60 días atrás hasta `days` (1 a 92) e incluye los pagos de tarjetas con día de corte y de pago y saldo a pagar.
- **Integridad:** unir categorías también mueve las plantillas de recurrentes (además de líneas, vínculos y fichas); borrar una categoría o cuenta usada por cualquiera de ellos responde 409.

**Resultado del frontend (2026-11-29):** 19 commits en la app (178 → 258 pruebas). Presupuestos vuelve a la barra inferior, con la marca de ritmo, líneas excedidas en rojo, "Sin presupuestar" y montos editables en el sitio; Inicio abre con el ritmo frente al presupuesto y los próximos pagos; cada fondo muestra su disponible, lo que debe a tarjetas y el "por pagar del extracto" por tarjeta, con su editor de categorías; cada tarjeta muestra su extracto estimado; Metas, Créditos y Próximos pagos (confirmar, "Es este" y omitir, todos con deshacer) y las plantillas de recurrentes viven bajo Más, y los ajustes pasan a `/ajustes`. Verificado en local con el API real, una base nueva y Chromium a 390 px y 1280 px: 100 de 100 comprobaciones con las cifras del recetario, sin errores de consola ni desbordes.

- **Deshacer:** deshacer una confirmación borra el movimiento que creó; deshacer "Es este" u "Omitir" solo quita la ocurrencia.
- **Archivar** metas y créditos no tiene deshacer (el API no permite desarchivar).
- **Plantillas:** el formulario no expone beneficiario, descripción ni el monto recibido en transferencias entre monedas.

Pendiente: desplegar.

### Fase 6 · Análisis con IA y MCP

- Servicio de métricas por periodo en SQL (budget vs. real, ritmo, comparación con el periodo anterior, gasto sin presupuestar, próximos pagos, avance de metas y deudas). El modelo nunca hace aritmética.
- Reportes semanal, quincenal y mensual disparados por un cron externo con una API key de scope `insights:run`.
- Claude con salida estructurada (JSON con esquema fijo) → tabla `insights` → vista en la app + notificación.
- Servidor MCP con `log_expense`, `get_budget_status`, `get_balances`, `search_transactions` y `get_upcoming_payments`, autenticado con API key.

## Forma de trabajo

- PRs pequeños por unidad de trabajo; si un cambio supera ~400 líneas, se divide en PRs encadenados.
- Las fases 2, 3 y 5 tienen decisiones de dominio relevantes: se documentan (propuesta → spec → diseño → tareas) antes de implementarse.
