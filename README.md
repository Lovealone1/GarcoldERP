

## Reglas de negocio y errores HTTP

Las reglas de cada operación se documentan en los módulos de [servicios](app/v1_0/services).
Los tipos y límites por campo se definen en los [esquemas](app/v1_0/schemas) y en las rutas.
El [catálogo de errores](app/core/error_rules.py) vincula cada rechazo con un código estable
y un mensaje público. Al añadir una regla, documenta la condición donde se comprueba,
usa `raise Rule.CODIGO.error(...)` y prueba el límite permitido y el caso rechazado.

Ejemplo de respuesta HTTP 400 al intentar vender por debajo del costo:

```json
{
  "code": "SALE_BELOW_COST",
  "message": "Producto #8 (ref. 2025): el precio de venta es inferior al costo de compra.",
  "detail": "Producto #8 (ref. 2025): el precio de venta es inferior al costo de compra.",
  "error_id": "8fc498a478bd416598e3bcc3f24a328e"
}
```

- La UI muestra `message` y usa `code` para distinguir reglas. No debe comparar textos.
- `detail` conserva el detalle compatible cuando es seguro. Para `REQUEST_INVALID`,
  cada elemento identifica el campo mediante `loc`, la validación mediante `type`
  y el mensaje mediante `msg`. Se omiten el valor de entrada y el contexto interno.
- `error_id` coincide con la cabecera `X-Error-ID`. Busca ese valor en los registros
  para ver ruta, estado, regla y cadena de excepciones. No registres tokens,
  cuerpos de solicitudes ni respuestas completas de proveedores.
- Si se desconoce el resultado de una escritura, comprueba si se guardó antes de repetirla.
  Los errores de red o de un proxy pueden carecer del formato de la API.
