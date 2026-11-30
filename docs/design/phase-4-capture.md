# Diseño Fase 4 — Captura desde iPhone

Estado: **implementado** (2026-11-29), sin desplegar.

Alcance: API keys con scopes, autenticación unificada (JWT o API key), alias de cuenta, `POST /v1/quick-entries` con parser determinístico e idempotencia, y la guía de Atajos de iPhone. Fuera de alcance: MCP y reportes con IA (Fase 6).

## 1. API keys

| Columna | Notas |
|---|---|
| `user_id` | Dueño. La key actúa con los datos de ese usuario y nunca con permisos de administrador |
| `name` | Para qué es ("Atajos de iPhone"). 1–60 caracteres |
| `prefix` | 8 caracteres `[a-z0-9]`, único y visible en la lista |
| `key_hash` | SHA-256 de la key completa, único. **El texto plano nunca se guarda** |
| `scopes` | Lista separada por espacios |
| `expires_at` | Opcional |
| `revoked_at`, `last_used_at`, `created_at` | |

- **Formato:** `ftk_<prefix>_<secreto>`, con un secreto de 32 bytes aleatorios (`secrets.token_urlsafe`). El prefijo `ftk_` la hace reconocible (escáneres de secretos, logs) y la distingue de un JWT.
- **Se muestra una sola vez**, en la respuesta de `POST /v1/api-keys`. Después solo se ve `ftk_<prefix>`.
- **SHA-256 y no bcrypt:** el secreto tiene 256 bits de entropía, así que un hash rápido basta y la verificación no penaliza cada request.
- **Revocar** marca `revoked_at` (la fila se conserva). Una key revocada o vencida responde 401.
- Máximo 20 keys activas por usuario.

**Scopes**

| Scope | Permite |
|---|---|
| `transactions:write` | Crear, editar y borrar movimientos; `POST /v1/quick-entries` y su `preview` |
| `transactions:read` | `GET /v1/transactions` |
| `accounts:read` | `GET /v1/accounts` |
| `reports:read` | Patrimonio y reportes |

- Categorías, tasas de cambio y `GET /v1/me` solo exigen estar autenticado: se necesitan para interpretar cualquier respuesta y no exponen saldos.
- **Solo una sesión (JWT)** puede gestionar API keys, crear o editar cuentas y categorías, y usar los endpoints de administrador. Así una key filtrada no puede crear otras keys ni escalar permisos.
- Un JWT conserva acceso completo (scope `*`).

**Endpoints** (solo sesión): `POST /v1/api-keys` (`name`, `scopes`, `expires_at?`) → la key en texto plano una vez · `GET /v1/api-keys` (las no revocadas, incluidas las vencidas) · `DELETE /v1/api-keys/{id}` → 204.

## 2. Autenticación unificada

- **Encabezado elegido: `Authorization: Bearer ftk_...`**, el mismo que usa el JWT. Un token que empieza por `ftk_` se valida como API key; cualquier otro, como JWT. No se acepta `X-API-Key`: un solo encabezado simplifica CORS, la documentación de `/docs` y los Atajos.
- Las dos rutas construyen el mismo `Principal` (`user_id`, `role`, `scopes`, `auth_method`, `api_key_id`); los routers solo dependen de él. Los scopes se exigen con dependencias (`require_scope`, `require_session`).
- **401** con un mensaje uniforme para key desconocida, revocada, vencida o de un usuario inactivo. **403** cuando la key no tiene el scope.
- `last_used_at` se actualiza como máximo una vez por minuto (para no escribir en cada request) y en una transacción propia: el uso cuenta aunque el request falle después por un scope faltante o el rate limit.
- Los movimientos creados con una API key quedan con `source=api`; los de quick entries, con `source=quick_entry`.

## 3. Rate limiting

- **60 requests por minuto por key** (ventana deslizante), configurable con `API_KEY_RATE_LIMIT_PER_MINUTE`. Al superarlo: **429** con `Retry-After`. Los JWT no se limitan.
- **En memoria del proceso.** En un hosting serverless cada instancia lleva su propia cuenta y la pierde al reiniciarse: el límite real puede ser mayor y no es una garantía, solo un freno contra un Atajo en bucle o una key filtrada. Un límite global necesitaría un almacén compartido (Redis/Upstash o un contador en la base); se deja para cuando haga falta.

## 4. Alias de cuenta

- `accounts.aliases`: lista opcional (máximo 10, de 1 a 40 caracteres) para reconocer la cuenta en el texto ("visa", "bdb", "1234") y en el nombre de la tarjeta que entrega Apple Pay ("Visa Banco A").
- Se guardan **normalizados**: minúsculas, sin tildes y con espacios simples. Un alias no puede repetirse entre las cuentas del usuario (409) ni ser solo números de menos de 4 dígitos (se confundiría con un monto).

## 5. Contrato de `POST /v1/quick-entries`

Scope `transactions:write`. Dos formas (una u otra, nunca las dos):

```json
{ "text": "45k almuerzo visa" }
{ "amount": "$45.000,00", "merchant": "Restaurante Ejemplo", "card": "Tarjeta Visa", "date": "2026-11-29" }
```

- `text`: lo que se dicta o escribe. Registra un gasto, un ingreso o una transferencia ("20 mil de nómina a ahorros"). `date` es opcional en ambas formas (por defecto, hoy en la zona horaria del usuario).
- La forma estructurada es la de la automatización de Wallet: `amount` acepta el formato con símbolo y separadores que entrega Atajos; `merchant` y `card` son opcionales. Siempre es un gasto.

Respuesta **201**:

```json
{
  "confirmation": "Listo: 45.000 pesos en Restaurantes con Tarjeta Visa.",
  "transaction": { "id": 1, "kind": "expense", "source": "quick_entry", "...": "..." },
  "parsed": {
    "kind": "expense", "amount": "45000", "currency": "COP", "occurred_on": "2026-11-29",
    "description": "Almuerzo", "payee": null,
    "account_id": 4, "account_name": "Tarjeta Visa", "account_match": "alias",
    "category_id": 32, "category_name": "Restaurantes", "category_match": "keyword",
    "to_account_id": null, "to_account_name": null, "to_amount": null, "to_currency": null,
    "amount_estimated": false, "to_amount_estimated": false,
    "low_confidence": false
  }
}
```

En una transferencia (`kind: "transfer"`), `account_*` y `amount`/`currency` son la cuenta de origen y lo que sale de ella; `to_account_id`, `to_account_name`, `to_amount` y `to_currency` son el destino y lo que recibe (igual a `amount` si las dos cuentas usan la misma moneda); `category_*` es `null`; `amount_estimated` o `to_amount_estimated` es `true` si lo enviado o lo recibido se estimó con la TRM. Fuera de las transferencias, los campos `to_*` son `null` y los dos indicadores, `false`.

`POST /v1/quick-entries/preview` recibe lo mismo, responde `parsed` y `confirmation` (200) y no crea nada.

Errores: sin monto, sin cuentas activas, un monto en otra moneda que la de la cuenta, una transferencia sin sus dos cuentas o sin TRM para estimarla → **422** con un mensaje en español, pensado para que Siri lo lea ("No encontré el monto. Prueba con algo como «45k almuerzo visa»."). El resto de errores usa los mensajes habituales de la API.

## 6. Reglas del parser

Determinístico (sin IA) y en el servidor, que es la **fuente de verdad**. Las tablas de palabras clave son las mismas del parser de texto rápido de la app (`src/features/quick-entry/model/quick-text.ts`); un cambio en una se replica en la otra.

1. **Normalización:** minúsculas y sin tildes.
2. **Monto:** el primer número del texto, con los formatos de la app: `45k`, `12 mil`, `2,5 millones`, `1.250.000`, `12,99`, `$ 80.000`. Puntos en grupos de tres son miles; si no, la coma o el punto es el decimal. COP se redondea a pesos y USD a centavos. En la forma estructurada también se acepta `45,000.00` (iPhone en inglés).
   - **Moneda escrita:** si junto al monto aparece una moneda ("100 dólares", "45 mil pesos", "2 millones de pesos", "US$ 12", "USD 9.99", "COP 45.000"; un `$` solo no cuenta), orienta la cuenta por defecto y debe coincidir con la de la cuenta elegida, nombrada o por defecto. Si no coincide → 422 "La cuenta Efectivo es en pesos; dime el monto en pesos." (o "en dólares"). Nunca se convierte ni se reinterpreta. Vale también para `amount` en la forma estructurada.
3. **Cuenta** (de las activas), en orden:
   1. un alias del usuario, de una o varias palabras (el más largo gana);
   2. el nombre completo de la cuenta ("tarjeta visa", "banco a");
   3. alias genéricos de la app (`visa`, `master`/`mc`, `efectivo`/`cash`, `nomina`, `ahorro(s)`);
   4. una palabra del nombre (mínimo 3 letras, sin palabras genéricas como "tarjeta" o "banco");
   5. **por defecto**: entre las cuentas en la moneda base del usuario (en dólares si el texto dice `dólar(es)`, `usd` o `us$`; entre todas si no hay ninguna en esa moneda), la del último movimiento del mismo tipo; si no hay, la primera. Un ingreso nunca cae por defecto en una tarjeta. Así "45 mil almuerzo" no termina en una cuenta en dólares. En la forma estructurada la moneda se deduce de `amount` y `card` ("US$12,99").

   Una coincidencia ambigua (dos cuentas) no cuenta. Una cuenta nombrada siempre gana, aunque el texto hable de otra moneda. Las palabras que nombran la cuenta se quitan antes de buscar el monto y la categoría. En la forma estructurada se busca con `card`.
4. **Categoría**, en orden:
   1. tabla de palabras clave (`almuerzo` → Restaurantes, `uber` → Taxi y transporte público, `salario|sueldo|nomina` → Salario, …);
   2. el nombre de una categoría del usuario escrito en el texto ("30k vehículo");
   3. **historial**: la categoría más usada en los últimos 500 movimientos con la misma descripción o comercio (empate: la más reciente);
   4. **respaldo**: "Otros gastos".
5. **Tipo:** transferencia según la regla 8; si no, ingreso si la categoría es de ingreso (por ejemplo, "salario" o "nómina" cuando no es el nombre de una cuenta); si no, gasto. La forma estructurada siempre es gasto.
6. **Descripción:** las palabras que quedan sin el monto ni la cuenta, sin palabras de relleno en los extremos ("almuerzo con la tarjeta" → "Almuerzo") y con mayúscula inicial; si no queda ninguna, el nombre de la categoría. En la forma estructurada, el comercio (también va a `payee`).
7. **Confianza baja:** cuenta por defecto, categoría de respaldo o monto recibido estimado. Coincidencias por historial o nombre se consideran seguras.
8. **Transferencias** (solo en `text`), con palabras comparadas sin tildes:
   - **Palabra fuerte** (`transfer…`: transferí, transfiero, transferencia, transferido…; `traslad…`): con dos cuentas es una transferencia; con menos → 422 "No identifiqué las dos cuentas de la transferencia. Prueba con «20 mil de nómina a ahorros»."
   - **Palabra débil** (`pasé`, `moví`, `envié`): con dos cuentas es una transferencia; con menos se interpreta como hoy ("pasé por el super 20 mil con la visa" es un gasto).
   - **Cuentas:** dos cuentas distintas, con la misma búsqueda de la regla 3 (dos nombres del mismo largo en lugares distintos no son ambiguos). Origen: la cuenta después de `de`/`desde`/`del`; destino: la que sigue a `a`/`al`/`hacia`/`para` (se saltan `mi`, `la`, `cuenta de`…). Sin marcadores, la primera mencionada es el origen.
   - **Monto:** el primer número sale de la cuenta de origen, en su moneda. Con monedas distintas, un segundo número es lo recibido, en la moneda del destino ("…, recibí 480 dólares"); si no hay, se estima con la TRM vigente en la fecha (redondeo a pesos enteros o centavos, mitad hacia arriba) y se marca como estimado. Sin TRM → 422 "No hay TRM para esa fecha. Dime cuánto recibiste, por ejemplo «… recibí 480 dólares»." Con la misma moneda, un segundo número se ignora.
   - **Primer monto en la moneda del destino** ("transferí 100 dólares de nómina a inversión usd"): es lo recibido; lo enviado es el segundo número (en la moneda del origen) o, si no hay, se estima con la TRM igual que arriba (`amount_estimated`). Un monto con una moneda que no corresponde a su lado → el 422 de moneda.
   - **Descripción:** lo que queda sin la palabra de transferencia, los marcadores, las cuentas, los montos ni "recibí"; si no queda nada, "Transferencia a <destino>". Sin `payee` ni categoría.

La app conserva su parser local para llenar el formulario al instante, sin red. `preview` queda disponible para que la app lo use más adelante.

## 7. Idempotencia

- Encabezado opcional `Idempotency-Key` (1–255 caracteres visibles).
- Se guarda por usuario y endpoint con el hash del cuerpo y la respuesta, durante **24 horas**, en la misma transacción que el movimiento.
- Repetir la key con el mismo cuerpo devuelve la misma respuesta (201, con `Idempotent-Replayed: true`) sin crear otro movimiento. Con otro cuerpo → **422**. Dos requests simultáneos con la misma key → el segundo recibe **409** y puede reintentar.
- Los registros vencidos se borran al escribir uno nuevo.

## 8. Respuesta para Siri

Una frase corta, en español de Colombia, con espacio normal (Siri la lee en voz alta):

Los montos van con la moneda en palabras ("45.000 pesos", "12,99 dólares"), porque la voz de Siri en español lee "$" como dólares.

| Caso | `confirmation` |
|---|---|
| Gasto | `Listo: 45.000 pesos en Restaurantes con Tarjeta Visa.` |
| Ingreso | `Listo: ingreso de 2.500.000 pesos en Salario a Banco A.` |
| Cuenta en dólares | `Listo: 12,99 dólares en Suscripciones con Billetera USD.` |
| Transferencia | `Listo: transferencia de 20.000 pesos de Banco A a Ahorros.` |
| Transferencia entre monedas | `Listo: transferencia de 2.000.000 pesos de Banco A a Inversión USD; recibes 480,00 dólares.` |
| Monto recibido estimado | `… Es un estimado con la TRM del día; ajústalo en la app.` |
| Categoría de respaldo | `… No estoy seguro de la categoría; revísala en la app.` |
| Cuenta por defecto | `… No estoy seguro de la cuenta; revísala en la app.` |
| Ambas | `… No estoy seguro de la categoría ni de la cuenta; revísalas en la app.` |

## 9. Guía de Atajos de iPhone

Antes: en la app, **Más → API keys → Crear API key** con el scope `transactions:write`, y copiar la key (se muestra una sola vez). La app tiene la misma guía con los valores para copiar en **Más → Atajos de iPhone**. Los nombres de las acciones van en español con el nombre en inglés entre paréntesis.

**a) "Oye Siri, gasto" (dictado)**

1. Atajos → **+** → nombre del atajo: **Gasto** (es la frase que se le dice a Siri).
2. **Solicitar entrada** (Ask for Input): tipo Texto, pregunta "¿Qué gasto registro?".
3. **Obtener contenido de URL** (Get Contents of URL):
   - URL: `https://<tu-api>/v1/quick-entries`
   - Método: `POST`
   - Encabezados: `Authorization` = `Bearer ftk_...`
   - Cuerpo: JSON, campo `text` (Texto) = *Entrada proporcionada*.
4. **Obtener valor del diccionario** (Get Dictionary Value): clave `confirmation` del *Contenido de la URL*.
5. **Si** (If) el *Valor del diccionario* **tiene algún valor**: **Hablar texto** (Speak Text) con ese valor. **De lo contrario**: **Obtener valor del diccionario** `error.message` y **Hablar texto** "No pude registrarlo:" seguido del mensaje.
6. Probar: "Oye Siri, gasto" → "45 mil almuerzo con la visa".

**b) Automatización de Wallet (compras con Apple Pay)**

1. Atajos → **Automatización** → **+** → **Transacción** (Transaction).
2. Elegir las tarjetas; dejar todas las categorías; **Ejecutar inmediatamente** (Run Immediately) y desactivar "Notificar al ejecutar".
3. **Obtener contenido de URL** con la misma URL, método y encabezado, más `Idempotency-Key` = *Comerciante* + *Importe* + *Fecha actual* (formato `yyyyMMddHHmm`), para que una misma compra no se registre dos veces. Cuerpo JSON (todos los campos de tipo Texto):
   - `amount` = *Entrada del atajo → Importe* (Amount)
   - `merchant` = *Entrada del atajo → Comerciante* (Merchant)
   - `card` = *Entrada del atajo → Tarjeta o pase* (Card or Pass)
4. **Obtener valor del diccionario** `confirmation` → **Mostrar notificación** (Show Notification) con ese valor.
5. Agregar a la cuenta de la tarjeta un alias con el nombre que muestra Wallet (por ejemplo, "visa banco a") para que se reconozca.

**Limitaciones de iOS:** la automatización de Wallet existe desde iOS 17 y solo se dispara con pagos hechos con Apple Pay desde el iPhone o el reloj (no con la tarjeta física ni compras en línea con los datos de la tarjeta), y depende de que el banco envíe la notificación de la transacción. El monto llega en la moneda de la tarjeta. Los Atajos no reintentan si no hay red: el gasto se pierde y hay que registrarlo a mano.

## 10. Pruebas

Hash y formato de la key; el texto plano no aparece en la base; scope faltante (403); key revocada o vencida (401); `last_used_at`; 429 del rate limit; alias (normalización, unicidad, coincidencia); casos de texto y estructurados; categoría por historial; cuenta por defecto en la moneda base o en dólares; montos con moneda distinta a la de la cuenta (texto, Wallet y transferencias); transferencias (con y sin marcadores, entre monedas con monto explícito o estimado, sin TRM, sin dos cuentas, palabras débiles); idempotencia (repetición y cuerpo distinto); texto de confirmación.
