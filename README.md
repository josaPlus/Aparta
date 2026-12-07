# Aparta · anticipos con CoDi que confirman citas

Barberías, estéticas, consultorios y talleres pierden dinero cuando un cliente no llega.
**Aparta** deja que el cliente elija un horario y pague un anticipo con **CoDi** desde su celular.
El horario solo queda apartado cuando el servidor recibe la confirmación de pago de **Pey**;
si no se paga a tiempo, se libera solo.

Proyecto para **Hackatón México 2026**.

## Cómo usa la API de Pey

| Paso | Qué pasa | API de Pey |
|---|---|---|
| 1 | El cliente elige horario, nombre y celular | — |
| 2 | Se aparta el horario 10 min (índice único en PostgreSQL: nadie más lo puede tomar) | — |
| 3a | **Cobro a celular:** llega la solicitud a la app del banco del cliente | `POST /codi/pn` |
| 3b | **QR:** se muestra un QR CoDi para escanear | `POST /codi/qr` (`generateImage: true`) |
| 4 | El cliente paga en su app bancaria | — |
| 5 | Pey avisa al servidor; se verifica la firma (Standard Webhooks) | webhook `codi.pn.payment_received` / `codi.qr.payment_received` |
| 6 | La cita pasa a **confirmada** y la agenda del negocio se actualiza en vivo (SSE) | — |

Cada cobro lleva `metadata.bookingId` y un `numRef` (1–7 dígitos) igual al folio de la cita,
así el webhook encuentra la cita sin ambigüedad (con respaldo por `codiQrId` / `transactionId`).

### Casos borde que maneja

- **Reintentos del webhook:** `transactionId` es llave primaria de `payments`; la misma entrega
  procesada dos veces no confirma dos veces (`already_processed`).
- **Pago doble:** un QR CoDi se puede pagar varias veces antes de expirar. El segundo pago queda
  como `duplicate` en "Pagos por revisar" para devolverlo.
- **Pago tardío:** si el cliente paga después de que se liberó el horario, la cita se recupera si
  sigue libre (`revived`); si alguien más ya lo tomó, se marca `late` para devolución.
- **Monto incompleto:** no confirma (`underpaid`).
- **Dos personas al mismo tiempo:** el índice único parcial
  `uq_bookings_active_slot (slot_id) WHERE status IN ('pending','confirmed')` lo impide en la base de datos.
- **Firma inválida:** se rechaza con 401.

## Stack

FastAPI · PostgreSQL (SQLAlchemy async + asyncpg) · Jinja2 · Server-Sent Events · Docker.

```
app/
  main.py      rutas: cliente, agenda del negocio, webhook, SSE
  services.py  apartar, confirmar (idempotente), liberar vencidas, generar horarios
  pey.py       cliente de la API de Pey (QR y push)
  models.py    slots, bookings, payments
  events.py    pub/sub en memoria para la agenda en vivo
  templates/   pantallas
tests/         pruebas contra PostgreSQL real
```

## Correr en local

```bash
cp .env.example .env          # pon PEY_DRY_RUN=true para probar sin Pey
docker compose up --build     # app en http://localhost:8000
```

Sin Docker:

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
# necesitas un PostgreSQL corriendo y DATABASE_URL en .env
uvicorn app.main:app --reload
```

- Cliente: `http://localhost:8000/`
- Negocio: `http://localhost:8000/negocio?key=TU_ADMIN_KEY`
- Con `PEY_DRY_RUN=true` aparece un botón **[DEV] Simular pago**. **Desactívalo para la entrega**:
  las reglas piden integración real en producción.

### Pruebas

```bash
createdb aparta_test
TEST_DATABASE_URL=postgresql+asyncpg://USUARIO:PASS@localhost:5432/aparta_test pytest -q
```

## Configurar Pey

1. En **portal.pey.mx → Finanzas**, agrega una cuenta CoDi. Mientras no tengas la tuya, usa la
   cuenta de prueba de la documentación (se activa al instante; lo que se paga ahí no se devuelve,
   por eso el anticipo de la demo es de **$0.01**).
2. En **Desarrollador**, crea una API key ligada a esa cuenta → `PEY_API_KEY`.
3. Despliega la app (abajo) y en el engrane de la API key registra el webhook:
   `https://TU-DOMINIO/webhooks/pey` → guarda el secreto `whsec_...` en `PEY_WEBHOOK_SECRET`.
4. Revisa las entregas en **Webhook Logs** del portal si algo no llega.

## Desplegar (Railway, Render o Fly.io)

1. Sube el repo a GitHub (sin `.env`).
2. Crea un servicio desde el repo (usa el `Dockerfile`) y una base PostgreSQL.
3. Variables: `DATABASE_URL` (la que te da la plataforma; `postgres://` se convierte solo),
   `PEY_API_KEY`, `PEY_WEBHOOK_SECRET`, `ADMIN_KEY`, `PEY_DRY_RUN=false`.
4. Corre **una sola instancia** (la agenda en vivo usa pub/sub en memoria).
5. Las reglas recomiendan mantener demo y video accesibles hasta el 31 de enero de 2027.

## Guion de demo (≤ 3 min)

1. **El problema (20 s):** citas que no llegan = dinero perdido para negocios pequeños.
2. **Cliente (60 s):** en el celular, elegir horario → "Cobro a mi celular" → llega la solicitud CoDi
   a la app del banco → pagar $0.01.
3. **Negocio (40 s):** en la laptop, la agenda en vivo cambia de "Esperando pago" a "Pagado" sin recargar.
4. **Robustez (40 s):** intentar apartar el mismo horario desde otra pestaña → bloqueado; mostrar
   un pago doble en "Pagos por revisar"; mencionar verificación de firma e idempotencia.
5. **Cierre (20 s):** CoDi sin comisión + anticipos = menos inasistencias.

## Declaración de componentes previos

Todo el código de este repositorio se escribió durante Hackatón México 2026.
Componentes de terceros (open source): FastAPI, Uvicorn, SQLAlchemy, asyncpg, Pydantic,
httpx, Jinja2, python-multipart, standardwebhooks, tzdata, PostgreSQL. Se construyó con ayuda de IA.
