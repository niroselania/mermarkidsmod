# MerMarKids Ventas

App web para cargar pedidos y gastos de MerMarKids, con panel de resumen, tablero por etapas y acceso con clave.

El archivo principal de la app es `index.html` y los datos se guardan en SQLite mediante `server.py`.

## Funciones

- **Panel**: indicadores animados (pedidos, total vendido, cobrado, resta cobrar, gastos, caja, ganancia estimada y ticket promedio), ventas por semana, pedidos por estado, saldos pendientes y cobrado por cuenta.
- **Pedidos**: tabla con barra de cobro, estado con color y acciones rapidas (WhatsApp, comprobante, editar, borrar). En el celular se ve como tarjetas.
- **Tablero**: columnas por etapa (`GRAFICA`, `EN PAÑO`, `PENDIENTE DE ENTREGA`, `ENTREGA`). Se arrastra cada pedido para cambiarlo de etapa.
- **Gastos** y **Cuentas** (`MARIAN MP`, `MARIAN EF`, `MER MP`, `MER EF`) con saldo por cuenta y por persona.
- Buscador general (cliente, producto, orden o telefono; atajo `/`) y filtros por mes, estado y "con saldo". Los totales respetan los filtros.
- Alta y edicion en panel lateral, con historial de cobros del pedido.
- Boton de WhatsApp con mensaje armado segun la etapa y el saldo.
- Comprobante con logo listo para imprimir o guardar como PDF.
- Avisos flotantes, borrado con opcion "Deshacer" y validacion de datos.
- Exportacion de pedidos y gastos a CSV (respeta los filtros) y descarga de respaldo completo.

## Ejecutar con Docker

```bash
APP_PASSWORD=tu-clave docker compose up -d --build
```

Luego abrir `http://localhost:8015`.

Variables disponibles:

| Variable | Para que sirve | Valor por defecto |
|---|---|---|
| `APP_PASSWORD` | Clave para entrar. Si queda vacia, la app queda abierta y muestra un aviso. | vacia |
| `APP_PORT` | Puerto expuesto | `8015` |
| `TZ_OFFSET_HOURS` | Diferencia horaria para calcular la fecha del dia | `-3` (Argentina) |
| `BACKUP_KEEP` | Respaldos diarios automaticos que se conservan | `14` |

## Portainer

1. Subir este proyecto a GitHub.
2. En Portainer ir a `Stacks` y actualizar el stack (o crear uno nuevo eligiendo `Repository`).
3. Usar `docker-compose.yml` como compose path.
4. En **Environment variables** agregar `APP_PASSWORD` con la clave elegida.
5. Deploy / Update the stack (marcar "Re-pull image and redeploy" si aparece).

## Persistencia y respaldos

Los datos viven en el volumen `mermarkids_data`. No lo borres desde Portainer si queres conservar pedidos y gastos.

- Todos los dias se guarda un respaldo automatico en `/data/backups` (dentro del mismo volumen).
- Desde el menu `···` > **Descargar respaldo completo** se baja una copia de la base para guardarla fuera del servidor.
- Para restaurar un respaldo, reemplazar `/data/mermarkids.sqlite3` por el archivo descargado y reiniciar el contenedor.
