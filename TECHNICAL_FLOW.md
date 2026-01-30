# Flujo Técnico del Módulo `automated_reconciliation`

## 1. Botón "Ejecutar" → `action_fetch_and_process()`
- Conecta al Odoo remoto vía XML-RPC
- Busca `account.bank.statement.line` con `is_reconciled=False` del diario configurado
- Crea un **Checkpoint** con todas las líneas encontradas
- Crea una **Queue Line** por cada línea de extracto

## 2. Cron cada 2 min → `process_queue()`
- Toma líneas en estado `pending` cuya `scheduled_date` ya pasó
- Procesa en batches de 50

## 3. Por cada Queue Line → `_process_single_line()`
Para cada línea de extracto:

### a) Buscar candidato:
- Busca en `account.move.line` del Odoo remoto
- Filtra por `account_id = account_credit_id` (745 = CT-Credicoop)
- Compara `amount_residual` con el monto del extracto (tolerancia configurable)

### b) Si encuentra candidato:
1. Obtiene el `move_id` del extracto
2. Si move está `posted` → `button_draft`
3. Busca la línea con cuenta **725** (transitoria)
4. Cambia cuenta de **725 → 745** (CT)
5. `action_post` para publicar
6. `reconcile([línea_extracto, línea_recibo])`
7. Marca queue_line como `done`

### c) Si NO encuentra candidato:
- Marca como `skipped`

## 4. Estados de Queue Line

| Estado | Significado |
|--------|-------------|
| `pending` | Esperando procesamiento |
| `processing` | En proceso |
| `done` | Conciliado exitosamente |
| `skipped` | Sin candidato encontrado |
| `failed` | Error (reintenta hasta 5 veces) |

## 5. Configuración clave (ejemplo Credicoop)

```
suspense_account_id: 725  (Cuenta transitoria - detectar)
account_credit_id:   745  (CT-Credicoop - destino)
account_debit_id:    286  (Banco Credicoop)
journal_filter:      43   (Diario Credicoop)
```

## 6. Archivos principales

| Archivo | Función |
|---------|---------|
| `reconciliation_config.py` | Configuración y conexión XML-RPC |
| `queue_processor.py` | Lógica de procesamiento y conciliación |
| `queue_line.py` | Modelo de líneas de cola |
| `checkpoint.py` | Modelo de checkpoints |

## 7. Notas técnicas

- Los métodos `button_draft`, `action_post` y `reconcile` retornan `None` en Odoo 18, lo cual causa errores de serialización XML-RPC. Se manejan con try/catch ignorando el error `"cannot marshal None"`.
- En Odoo 18, `is_reconciled=True` en extractos significa que la cuenta de contrapartida NO es la cuenta transitoria (725).
