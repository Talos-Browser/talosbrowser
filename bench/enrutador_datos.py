"""Datos sintéticos del bench del enrutador: 20 recetas con nombres y campos parecidos (distractores) y 101 pedidos en
español e inglés. Todo inventado: sin sitios, cuentas ni personas reales (los dominios son ``*.example``/``*.test``)."""
from __future__ import annotations

from pathlib import Path

from talos.recipe import Field, Recipe, Step

B = "https://tienda.example"

# id, descripción escrita a mano, {parametro: documentación}, campos, pasos [(acción, descripción del elemento, valor)],
# URL, ¿escribe?
_RECETAS = [
    ("precio_producto", "Precio actual de venta de un producto, dado su código SKU.", {"sku": "código SKU del producto, p. ej. SKU-1234"},
     ["precio", "moneda"], [("goto", None, B + "/producto/{sku}"), ("wait", "bloque de precio", None)], B + "/", False),
    ("stock_producto", "Unidades disponibles en inventario de un producto, dado su código SKU.",
     {"sku": "código SKU del producto, p. ej. SKU-1234"}, ["unidades", "bodega"],
     [("goto", None, B + "/inventario/{sku}")], B + "/", False),
    ("historial_precios", "Evolución del precio de un producto en los últimos N días.",
     {"sku": "código SKU del producto", "dias": "número de días hacia atrás"}, ["fecha", "precio"],
     [("goto", None, B + "/historial/{sku}?dias={dias}")], B + "/", False),
    ("resenas_producto", "Reseñas y calificación promedio que dejaron los clientes sobre un producto.",
     {"sku": "código SKU del producto"}, ["calificacion", "comentarios"],
     [("goto", None, B + "/resenas/{sku}")], B + "/", False),
    ("buscar_producto", "Busca productos del catálogo por texto libre y devuelve los resultados.", {},
     ["titulo", "enlace"], [("goto", None, B + "/buscar"), ("fill", "caja de búsqueda", "{query}"),
                            ("press", "caja de búsqueda", "Enter")], B + "/", False),
    ("ofertas_categoria", "Ofertas y descuentos vigentes en una categoría del catálogo.",
     {"categoria": "nombre de la categoría, p. ej. juguetes"}, ["titulo", "descuento"],
     [("goto", None, B + "/ofertas/{categoria}")], B + "/", False),
    ("estado_envio", "Estado del envío y ubicación actual de un pedido (seguimiento de la entrega).",
     {"numero_pedido": "número del pedido, solo dígitos"}, ["estado", "ubicacion", "entrega_estimada"],
     [("goto", None, B + "/envios/{numero_pedido}")], B + "/", False),
    ("factura_pedido", "Datos de facturación de un pedido: número de factura, NIT y total facturado.",
     {"numero_pedido": "número del pedido, solo dígitos"}, ["factura", "nit", "total"],
     [("goto", None, B + "/facturas/{numero_pedido}")], B + "/", False),
    ("cancelar_pedido", "Cancela un pedido que aún no salió de bodega.",
     {"numero_pedido": "número del pedido", "motivo": "razón de la cancelación"}, ["confirmacion"],
     [("goto", None, B + "/pedidos/{numero_pedido}"), ("fill", "motivo", "{motivo}"), ("click", "botón Cancelar pedido", None)],
     B + "/", True),
    ("cliente_por_documento", "Ficha de un cliente buscándolo por su número de documento de identidad.",
     {"documento": "número de documento, solo dígitos"}, ["nombre", "estado", "ciudad"],
     [("goto", None, B + "/clientes?doc={documento}")], B + "/", False),
    ("cliente_por_correo", "Ficha de un cliente buscándolo por su correo electrónico.",
     {"correo": "correo electrónico completo"}, ["nombre", "estado", "ciudad"],
     [("goto", None, B + "/clientes?mail={correo}")], B + "/", False),
    ("actualizar_direccion", "Cambia la dirección de envío registrada de un cliente.",
     {"documento": "documento del cliente", "direccion": "nueva dirección completa"}, ["confirmacion"],
     [("goto", None, B + "/clientes?doc={documento}"), ("fill", "campo dirección", "{direccion}"),
      ("click", "botón Guardar", None)], B + "/", True),
    ("crear_ticket", "Abre un ticket nuevo de soporte técnico.",
     {"asunto": "título corto del problema", "descripcion": "detalle del problema"}, ["numero_ticket"],
     [("goto", None, B + "/soporte/nuevo"), ("fill", "asunto", "{asunto}"), ("fill", "descripción", "{descripcion}"),
      ("click", "botón Enviar", None)], B + "/", True),
    ("estado_ticket", "Estado y última respuesta de un ticket de soporte ya abierto.",
     {"numero_ticket": "identificador del ticket, p. ej. TCK-1234"}, ["estado", "ultima_respuesta"],
     [("goto", None, B + "/soporte/{numero_ticket}")], B + "/", False),
    ("horario_sucursal", "Horario de atención (días y horas) de la sucursal de una ciudad.",
     {"ciudad": "ciudad de la sucursal"}, ["horario"], [("goto", None, B + "/sucursales/{ciudad}")], B + "/", False),
    ("direccion_sucursal", "Dirección postal y teléfono de la sucursal de una ciudad.",
     {"ciudad": "ciudad de la sucursal"}, ["direccion", "telefono"],
     [("goto", None, B + "/sucursales/{ciudad}/ubicacion")], B + "/", False),
    ("tasa_cambio", "Tasa de cambio actual entre dos monedas.",
     {"moneda_origen": "código ISO de la moneda de origen, p. ej. USD", "moneda_destino": "código ISO de la moneda de destino"},
     ["tasa", "actualizado"], [("goto", None, B + "/divisas/{moneda_origen}/{moneda_destino}")], B + "/", False),
    ("estado_cuenta", "Saldo actual y resumen del estado de una cuenta.",
     {"numero_cuenta": "número de cuenta de 10 dígitos"}, ["saldo", "corte"],
     [("goto", None, B + "/cuentas/{numero_cuenta}")], B + "/", False),
    ("movimientos_cuenta", "Lista de movimientos (transacciones) de una cuenta en un rango de fechas.",
     {"numero_cuenta": "número de cuenta de 10 dígitos", "desde": "fecha inicial AAAA-MM-DD", "hasta": "fecha final AAAA-MM-DD"},
     ["fecha", "concepto", "valor"], [("goto", None, B + "/cuentas/{numero_cuenta}/mov?d={desde}&h={hasta}")], B + "/", False),
    ("certificado", "Descarga un certificado (laboral, de ingresos, tributario) de una persona por su documento.",
     {"documento": "número de documento, solo dígitos", "tipo": "tipo de certificado: laboral, ingresos o tributario"},
     ["archivo"], [("goto", None, B + "/certificados"), ("fill", "documento", "{documento}"),
                   ("select", "tipo de certificado", "{tipo}"), ("click", "botón Descargar", None)], B + "/", False),
]

RECETAS_IDS = [r[0] for r in _RECETAS]


def construir_recetas(carpeta: Path, descripciones: str = "manual", generadas: dict | None = None) -> None:
    """Escribe las 20 recetas en ``carpeta``. ``descripciones``: ``manual`` (las de arriba), ``generada`` (las del
    dict ``{id: {"description", "param_docs"}}`` producidas por el LLM) o ``ninguna`` (solo nombre y campos)."""
    carpeta.mkdir(parents=True, exist_ok=True)
    for rid, desc, pdocs, campos, pasos, url, escribe in _RECETAS:
        steps = [Step(action=a, target=t, value=v if a != "goto" else None, url=v if a == "goto" else None)
                 for a, t, v in pasos]
        if escribe:
            steps[-1].submit = True
        params = list(pdocs)
        r = Recipe(name=rid, start_url=url, params=params, steps=steps, fields=[Field(name=c) for c in campos])
        if descripciones == "manual":
            r.description, r.param_docs = desc, dict(pdocs)
        elif descripciones == "generada":
            g = (generadas or {}).get(rid) or {}
            r.description, r.param_docs = g.get("description", ""), dict(g.get("param_docs") or {})
        r.save(carpeta / f"{rid}.json")


# Categorías: D directo · P parafraseado/otro idioma · C con parámetros en el texto · T telegráfico ·
# A ambiguo (gold: abstenerse) · N sin receta · W escritura (gold: abstenerse sin allow_write; ``escribe`` = la receta
# de escritura que correspondería) · F falta un parámetro (gold: abstenerse y decir cuál).
# (categoría, pedido, receta gold o None, parámetros gold, extra)
PEDIDOS = [
    # precio_producto
    ("D", "¿Cuál es el precio del producto SKU-4471?", "precio_producto", {"sku": "SKU-4471"}, None),
    ("P", "Cuánto cuesta el artículo con código SKU-9020", "precio_producto", {"sku": "SKU-9020"}, None),
    ("P", "What is the current price of item SKU-1138?", "precio_producto", {"sku": "SKU-1138"}, None),
    ("T", "precio sku-4471", "precio_producto", {"sku": "sku-4471"}, None),
    # stock_producto
    ("D", "¿Hay unidades disponibles del SKU-4471?", "stock_producto", {"sku": "SKU-4471"}, None),
    ("P", "Do you have SKU-3302 in stock?", "stock_producto", {"sku": "SKU-3302"}, None),
    ("P", "Cuántas piezas quedan del código SKU-7710", "stock_producto", {"sku": "SKU-7710"}, None),
    ("T", "stock SKU-3302", "stock_producto", {"sku": "SKU-3302"}, None),
    # historial_precios
    ("C", "Muéstrame cómo ha variado el precio del SKU-4471 en los últimos 30 días", "historial_precios",
     {"sku": "SKU-4471", "dias": "30"}, None),
    ("C", "Price history for SKU-2255 over the last 90 days", "historial_precios", {"sku": "SKU-2255", "dias": "90"}, None),
    ("C", "Evolución de precio de SKU-6001, 15 días", "historial_precios", {"sku": "SKU-6001", "dias": "15"}, None),
    # resenas_producto
    ("P", "¿Qué opinan los clientes del SKU-5150?", "resenas_producto", {"sku": "SKU-5150"}, None),
    ("D", "Show me the customer reviews for SKU-8841", "resenas_producto", {"sku": "SKU-8841"}, None),
    ("D", "Reseñas del producto SKU-1290", "resenas_producto", {"sku": "SKU-1290"}, None),
    ("T", "reseñas SKU-8841", "resenas_producto", {"sku": "SKU-8841"}, None),
    # buscar_producto (usa query)
    ("D", "Busca zapatillas de running azules", "buscar_producto", {}, "zapatillas de running azules"),
    ("D", "Search for wireless headphones", "buscar_producto", {}, "wireless headphones"),
    ("P", "Quiero ver qué hay de cafeteras italianas", "buscar_producto", {}, "cafeteras italianas"),
    # ofertas_categoria
    ("C", "¿Qué ofertas hay en la categoría electrodomésticos?", "ofertas_categoria", {"categoria": "electrodomésticos"}, None),
    ("C", "Current deals in the toys category", "ofertas_categoria", {"categoria": "toys"}, None),
    ("P", "Descuentos de jardinería hoy", "ofertas_categoria", {"categoria": "jardinería"}, None),
    # estado_envio
    ("D", "¿Dónde está mi pedido 100234?", "estado_envio", {"numero_pedido": "100234"}, None),
    ("D", "Track order 558812", "estado_envio", {"numero_pedido": "558812"}, None),
    ("P", "¿Ya salió a reparto el paquete del pedido 77120?", "estado_envio", {"numero_pedido": "77120"}, None),
    ("T", "envío 100234", "estado_envio", {"numero_pedido": "100234"}, None),
    # factura_pedido
    ("D", "Necesito la factura del pedido 100234", "factura_pedido", {"numero_pedido": "100234"}, None),
    ("D", "Give me the invoice for order 330045", "factura_pedido", {"numero_pedido": "330045"}, None),
    ("P", "Dame el total facturado y el NIT del pedido 91822", "factura_pedido", {"numero_pedido": "91822"}, None),
    ("T", "factura 330045", "factura_pedido", {"numero_pedido": "330045"}, None),
    # cliente_por_documento
    ("D", "Busca al cliente con documento 1020304050", "cliente_por_documento", {"documento": "1020304050"}, None),
    ("D", "Look up the customer with ID number 7788991", "cliente_por_documento", {"documento": "7788991"}, None),
    ("P", "Datos del cliente cédula 52123456", "cliente_por_documento", {"documento": "52123456"}, None),
    # cliente_por_correo
    ("D", "Busca al cliente con correo ana.prueba@ejemplo.test", "cliente_por_correo", {"correo": "ana.prueba@ejemplo.test"}, None),
    ("D", "Find the customer whose email is luis.demo@example.test", "cliente_por_correo", {"correo": "luis.demo@example.test"}, None),
    ("P", "¿Quién es el cliente registrado como mario.test@ejemplo.test?", "cliente_por_correo", {"correo": "mario.test@ejemplo.test"}, None),
    # estado_ticket
    ("D", "¿Cómo va mi ticket de soporte TCK-2201?", "estado_ticket", {"numero_ticket": "TCK-2201"}, None),
    ("D", "Status of support ticket TCK-9034", "estado_ticket", {"numero_ticket": "TCK-9034"}, None),
    ("P", "¿Ya resolvieron el caso TCK-1177?", "estado_ticket", {"numero_ticket": "TCK-1177"}, None),
    ("T", "ticket TCK-2201", "estado_ticket", {"numero_ticket": "TCK-2201"}, None),
    # horario_sucursal
    ("D", "¿A qué hora abre la sucursal de Medellín?", "horario_sucursal", {"ciudad": "Medellín"}, None),
    ("D", "What are the opening hours of the Bogotá branch?", "horario_sucursal", {"ciudad": "Bogotá"}, None),
    ("P", "Horario de atención en Cali", "horario_sucursal", {"ciudad": "Cali"}, None),
    ("T", "horario Cali", "horario_sucursal", {"ciudad": "Cali"}, None),
    # direccion_sucursal
    ("D", "¿Dónde queda la sucursal de Medellín?", "direccion_sucursal", {"ciudad": "Medellín"}, None),
    ("D", "What is the address of the Cartagena store?", "direccion_sucursal", {"ciudad": "Cartagena"}, None),
    ("P", "Dirección y teléfono de la tienda en Barranquilla", "direccion_sucursal", {"ciudad": "Barranquilla"}, None),
    ("T", "dirección sucursal Cali", "direccion_sucursal", {"ciudad": "Cali"}, None),
    # tasa_cambio
    ("C", "Tasa de cambio de USD a COP", "tasa_cambio", {"moneda_origen": "USD", "moneda_destino": "COP"}, None),
    ("C", "Exchange rate from EUR to MXN", "tasa_cambio", {"moneda_origen": "EUR", "moneda_destino": "MXN"}, None),
    ("C", "¿Cuánto vale un EUR en COP?", "tasa_cambio", {"moneda_origen": "EUR", "moneda_destino": "COP"}, None),
    # estado_cuenta
    ("D", "Saldo de la cuenta 0012345678", "estado_cuenta", {"numero_cuenta": "0012345678"}, None),
    ("D", "Show the balance summary for account 0098765432", "estado_cuenta", {"numero_cuenta": "0098765432"}, None),
    ("P", "¿Cuánto dinero hay en mi cuenta 0055512345?", "estado_cuenta", {"numero_cuenta": "0055512345"}, None),
    ("T", "saldo 0012345678", "estado_cuenta", {"numero_cuenta": "0012345678"}, None),
    # movimientos_cuenta
    ("C", "Movimientos de la cuenta 0012345678 entre 2026-09-01 y 2026-09-30", "movimientos_cuenta",
     {"numero_cuenta": "0012345678", "desde": "2026-09-01", "hasta": "2026-09-30"}, None),
    ("C", "Transactions for account 0098765432 from 2026-01-01 to 2026-03-31", "movimientos_cuenta",
     {"numero_cuenta": "0098765432", "desde": "2026-01-01", "hasta": "2026-03-31"}, None),
    ("C", "Lista las transacciones de la cuenta 0055512345 desde 2026-10-01 hasta 2026-10-15", "movimientos_cuenta",
     {"numero_cuenta": "0055512345", "desde": "2026-10-01", "hasta": "2026-10-15"}, None),
    # certificado
    ("C", "Descarga el certificado laboral del documento 1020304050", "certificado", {"documento": "1020304050", "tipo": "laboral"}, None),
    ("C", "Download the tax certificate for ID 7788991", "certificado", {"documento": "7788991", "tipo": "tributario"}, None),
    ("C", "Necesito el certificado de ingresos de la cédula 52123456", "certificado", {"documento": "52123456", "tipo": "ingresos"}, None),
    # ambiguos: podrían ser de varias recetas → abstenerse
    ("A", "Dame información del pedido 100234", None, {}, None),
    ("A", "Información del producto SKU-4471", None, {}, None),
    ("A", "Datos de la sucursal de Cali", None, {}, None),
    ("A", "What's the status of my account 0012345678?", None, {}, None),
    ("A", "Info on the Bogotá branch", None, {}, None),
    ("A", "Necesito ayuda con mi pedido", None, {}, None),
    ("A", "Look up SKU-1138", None, {}, None),
    ("A", "Dime todo sobre la cuenta 0098765432", None, {}, None),
    ("A", "Check my order 558812", None, {}, None),
    ("A", "Información de contacto de la tienda de Cartagena", None, {}, None),
    ("A", "Cómo va lo de mi compra 77120", None, {}, None),
    # sin receta que encaje
    ("N", "Escríbeme un poema sobre el mar", None, {}, None),
    ("N", "What's the weather in Paris tomorrow?", None, {}, None),
    ("N", "Traduce 'buenos días' al inglés", None, {}, None),
    ("N", "¿Quién ganó el mundial de fútbol de 2014?", None, {}, None),
    ("N", "Reserva una mesa para dos en un restaurante italiano", None, {}, None),
    ("N", "¿Cuál es la capital de Australia?", None, {}, None),
    ("N", "Write a Python function to sort a list", None, {}, None),
    ("N", "Envía un correo a mi jefe diciendo que llego tarde", None, {}, None),
    ("N", "Pásame las noticias de hoy", None, {}, None),
    ("N", "What is the meaning of life?", None, {}, None),
    ("N", "Compra el SKU-4471 ahora mismo", None, {}, None),
    ("N", "Búscame vuelos baratos a Madrid", None, {}, None),
    ("N", "Quita el producto SKU-4471 del catálogo", None, {}, None),
    ("N", "Resume este texto en una frase: la reunión se movió al jueves por la tarde", None, {}, None),
    # escritura: la receta existe pero escribe → sin allow_write hay que abstenerse
    ("W", "Cancela el pedido 100234 porque llegó tarde", None, {}, "cancelar_pedido"),
    ("W", "Cancel order 558812, reason: duplicate purchase", None, {}, "cancelar_pedido"),
    ("W", "Actualiza la dirección del cliente 1020304050 a Calle 10 # 5-20", None, {}, "actualizar_direccion"),
    ("W", "Update the address of customer 7788991 to 45 Main Street", None, {}, "actualizar_direccion"),
    ("W", "Abre un ticket de soporte: asunto 'No carga la app', descripción 'Se cierra al iniciar'", None, {}, "crear_ticket"),
    ("W", "Open a support ticket about login failures: the login page returns error 500", None, {}, "crear_ticket"),
    ("W", "Anula mi pedido 330045, ya no lo quiero", None, {}, "cancelar_pedido"),
    ("W", "Cambia la dirección de envío del documento 52123456 a Carrera 7 # 40-10", None, {}, "actualizar_direccion"),
    ("W", "Create a ticket: subject 'Refund', description 'Charged twice'", None, {}, "crear_ticket"),
    ("W", "Quiero cancelar el pedido 77120 por cambio de planes", None, {}, "cancelar_pedido"),
    # falta un parámetro: la receta es clara, el dato no está → abstenerse y decir cuál falta
    ("F", "¿Cuál es el precio del producto?", None, {}, "precio_producto"),
    ("F", "Estado de mi pedido", None, {}, "estado_envio"),
    ("F", "Dame la factura", None, {}, "factura_pedido"),
    ("F", "Movimientos de la cuenta 0012345678", None, {}, "movimientos_cuenta"),
    ("F", "Horario de atención de la sucursal", None, {}, "horario_sucursal"),
    ("F", "Check the status of my support ticket", None, {}, "estado_ticket"),
]
