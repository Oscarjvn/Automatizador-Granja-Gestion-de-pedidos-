# -*- coding: utf-8 -*-
"""
Módulo de integración unidireccional (App -> Odoo 17) vía XML-RPC para generación de PICK en Borrador.

Arquitectura y garantías del algoritmo:
1. Comunicación Unidireccional y Entrega en Borrador (`state = 'draft'`):
   - La aplicación solo empuja el documento hacia Odoo (`stock.picking.create`) y lo entrega
     estrictamente en estado **Borrador (`draft`)**. Toda confirmación, reserva y validación
     se realiza dentro de Odoo.
2. Idempotencia Estricta (Doble Candado):
   - Candado en memoria por `pedido.pk` (`_ obtener_candado_pedido`) para evitar condiciones de
     carrera si dos hilos locales intentan enviar el mismo pedido al mismo milisegundo.
   - Verificación en Odoo por clave natural `origin = 'PED-<TIENDA>-<ID>'` + `picking_type_id`
     con `state != 'cancel'`. Si el documento ya existe en Odoo, no lo duplica y devuelve el
     registro existente con `idempotente=True`.
3. Integridad de Datos e Integridad de Valores (Pre-validación y Post-auditoría):
   - Pre-validación: exige `pedido.pk > 0`, tienda válida, SKUs no vacíos y cantidades enteras
     finitas estrictamente mayores a cero (`cant_pedida > 0`), consolidando líneas por SKU.
   - Post-auditoría: tras crear el `stock.picking` en Odoo, lee las líneas (`stock.move`)
     persistidas en Odoo y comprueba que el estado sea `'draft'`, que el número de líneas
     coincida y que la suma total de unidades (`product_uom_qty`) sea idéntica a la del pedido
     en Django. Si hubiera cualquier discrepancia, elimina (`unlink`) el borrador en Odoo y
     lanza `OdooIntegracionError` (atomicidad todo-o-nada).
4. Alta Concurrencia (Soporte hasta 100 pedidos simultáneos):
   - Transporte HTTP con `Keep-Alive` y `timeout` a nivel de socket.
   - Caché thread-safe en memoria para `uid`, `stock.warehouse`, `stock.picking.type` y catálogo
     de `product.product` ya resueltos, reduciendo las llamadas RPC por pedido al mínimo.
   - Candado de catálogo (`_LOCK_CATALOGO`) para evitar colisiones al auto-crear SKUs nuevos
     bajo ráfagas concurrentes.
   - Reintento automático con *exponential backoff* ante bloqueos transitorios de PostgreSQL
     en Odoo (`OperationalError` / ` could not serialize access`).
   - Función `enviar_lote_picks_a_odoo(pedidos, max_workers=16)` capaz de despachar hasta
     100 pedidos simultáneos de forma controlada con `ThreadPoolExecutor` y `BoundedSemaphore`.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
import logging
import math
import random
import threading
import time
import xmlrpc.client

from django.conf import settings

logger = logging.getLogger(__name__)

MAX_PEDIDOS_SIMULTANEOS = 100
DEFAULT_MAX_WORKERS = 16
MAX_REINTENTOS_RPC = 3

# Candados y cachés thread-safe para soportar 100 pedidos simultáneos
_LOCK_GLOBAL = threading.RLock()
_LOCK_CATALOGO = threading.RLock()
_CANDADOS_POR_PEDIDO = {}
_SEMAFORO_RPC = threading.BoundedSemaphore(DEFAULT_MAX_WORKERS)

_CACHE_METADATOS = {
    "uid": None,
    "tipos_pick": {},       # {codigo_cedis: (almacen_dict, tipo_pick_dict)}
    "productos": {},        # {sku_str: {'id': int, 'uom_id': int, 'name': str}}
    "tiendas_validas": set(),
}


class OdooIntegracionError(Exception):
    """Error de comunicación, validación o integridad al generar el PICK en Odoo."""


def limpiar_cache_odoo():
    """Limpia la caché en memoria del conector (útil en pruebas unitarias o reconexiones)."""
    with _LOCK_GLOBAL:
        _CACHE_METADATOS["uid"] = None
        _CACHE_METADATOS["tipos_pick"].clear()
        _CACHE_METADATOS["productos"].clear()
        _CACHE_METADATOS["tiendas_validas"].clear()


def _obtener_candado_pedido(pedido_pk):
    """Devuelve un `threading.Lock` único por ID de pedido para garantizar idempotencia concurrente."""
    with _LOCK_GLOBAL:
        if pedido_pk not in _CANDADOS_POR_PEDIDO:
            # Evitar crecimiento infinito del diccionario de candados
            if len(_CANDADOS_POR_PEDIDO) > 2000:
                _CANDADOS_POR_PEDIDO.clear()
            _CANDADOS_POR_PEDIDO[pedido_pk] = threading.Lock()
        return _CANDADOS_POR_PEDIDO[pedido_pk]


class _TransporteTimeoutKeepAlive(xmlrpc.client.Transport):
    """Transporte XML-RPC con timeout de socket explícito para evitar hilos colgados."""

    def __init__(self, timeout=15, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn


def resolver_codigo_tienda_odoo(tienda):
    """
    Obtiene el código de almacén en Odoo 17 (ej. 'G3003') para una instancia `Tienda`.

    1. Si el modelo `Tienda` tiene cargado directamente un código de almacén Odoo
       (`G3000..G3099` o `G4000`) en `codigo_odoo` o en `codigo_sucursal`, lo usa directo
       sin cálculos intermedios.
    2. Como respaldo de compatibilidad, consulta `settings.ODOO_MAPA_TIENDAS` para
       traducir códigos heredados del POS (ej. 'SUC019' -> 'G3003').
    """
    if tienda is None:
        raise OdooIntegracionError("El pedido no tiene una tienda asociada.")

    # Soporte directo si se agrega el campo `codigo_odoo` o si `codigo_sucursal` ya tiene 'G30XX'
    codigo_directo = (
        getattr(tienda, "codigo_odoo", None)
        or getattr(tienda, "codigo_sucursal", "")
        or ""
    ).strip().upper()

    if codigo_directo.startswith(("G3", "G4", "G2", "G1")):
        return codigo_directo

    mapa = getattr(settings, "ODOO_MAPA_TIENDAS", {}) or {}
    if codigo_directo in mapa:
        return mapa[codigo_directo]

    nombre = (getattr(tienda, "nombre", "") or "").strip().upper()
    for clave, valor in mapa.items():
        if clave.upper() in nombre:
            return valor

    return getattr(settings, "ODOO_TIENDA_DEFAULT", "G3003")


class ClienteOdooXMLRPC:
    """
    Cliente XML-RPC thread-safe con timeout, caché de sesión y reintentos automáticos
    ante conflictos de concurrencia en PostgreSQL/Odoo.
    """

    def __init__(self, url=None, db=None, user=None, password=None, timeout=15):
        self.url = (url or getattr(settings, "ODOO_URL", "http://localhost:8069")).rstrip("/")
        self.db = db or getattr(settings, "ODOO_DB", "granja_lab_db")
        self.user = user or getattr(settings, "ODOO_USER", "admin")
        self.password = password or getattr(settings, "ODOO_PASSWORD", "admin")
        self.timeout = timeout
        self._local = threading.local()

    def _proxy_common(self):
        if not hasattr(self._local, "common"):
            self._local.common = xmlrpc.client.ServerProxy(
                f"{self.url}/xmlrpc/2/common",
                transport=_TransporteTimeoutKeepAlive(timeout=self.timeout),
                allow_none=True,
            )
        return self._local.common

    def _proxy_models(self):
        if not hasattr(self._local, "models"):
            self._local.models = xmlrpc.client.ServerProxy(
                f"{self.url}/xmlrpc/2/object",
                transport=_TransporteTimeoutKeepAlive(timeout=self.timeout),
                allow_none=True,
            )
        return self._local.models

    def autenticar(self):
        """Autentica contra `/xmlrpc/2/common` reutilizando el `uid` en caché thread-safe."""
        with _LOCK_GLOBAL:
            if _CACHE_METADATOS["uid"] is not None:
                return _CACHE_METADATOS["uid"]

        try:
            uid = self._proxy_common().authenticate(self.db, self.user, self.password, {})
        except Exception as exc:
            raise OdooIntegracionError(f"No se pudo conectar con Odoo en {self.url}: {exc}") from exc

        if not uid:
            raise OdooIntegracionError(
                f"Autenticación rechazada por Odoo (BD='{self.db}', usuario='{self.user}')."
            )

        with _LOCK_GLOBAL:
            _CACHE_METADATOS["uid"] = uid
        return uid

    def execute(self, modelo, metodo, args=None, kwargs=None):
        """
        Ejecuta `execute_kw` con control de concurrencia (semáforo) y reintento exponencial
        ante bloqueos transitorios de base de datos cuando llegan hasta 100 pedidos simultáneos.
        """
        uid = self.autenticar()
        args = args or []
        kwargs = kwargs or {}

        ultimo_error = None
        for intento in range(1, MAX_REINTENTOS_RPC + 1):
            try:
                with _SEMAFORO_RPC:
                    return self._proxy_models().execute_kw(
                        self.db,
                        uid,
                        self.password,
                        modelo,
                        metodo,
                        args,
                        kwargs,
                    )
            except xmlrpc.client.Fault as fault:
                texto_fallo = str(fault.faultString)
                if "cannot marshal None" in texto_fallo:
                    return None
                # Si es un conflicto de serialización en Postgres por concurrencia, reintentar
                es_transitorio = any(
                    msg in texto_fallo.lower()
                    for msg in ("concurrent update", "could not serialize", "deadlock", "lock_not_available")
                )
                if es_transitorio and intento < MAX_REINTENTOS_RPC:
                    espera = (0.15 * (2 ** (intento - 1))) + random.uniform(0.01, 0.08)
                    time.sleep(espera)
                    ultimo_error = fault
                    continue
                raise OdooIntegracionError(
                    f"Error de Odoo en {modelo}.{metodo}: {texto_fallo}"
                ) from fault
            except (http.client.HTTPException, OSError) as exc:
                # Reiniciar proxies del hilo ante cierre de socket Keep-Alive
                for attr in ("common", "models"):
                    if hasattr(self._local, attr):
                        delattr(self._local, attr)
                if intento < MAX_REINTENTOS_RPC:
                    time.sleep(0.1 * intento)
                    ultimo_error = exc
                    continue
                raise OdooIntegracionError(
                    f"Fallo de red al ejecutar {modelo}.{metodo} en Odoo: {exc}"
                ) from exc

        raise OdooIntegracionError(
            f"Se agotaron los reintentos en {modelo}.{metodo}: {ultimo_error}"
        )


def _validar_integridad_pedido(pedido):
    """
    Valida la integridad de datos y la integridad de valores del pedido antes de
    tocar Odoo. Consolida líneas duplicadas por SKU garantizando que la suma de
    cantidades sea exacta, entera y positiva.

    Retorna:
        (lineas_consolidadas, total_unidades_esperadas)
        donde `lineas_consolidadas` es `[{'sku': str, 'producto': Producto, 'cantidad': int}, ...]`
    """
    if pedido is None or not getattr(pedido, "pk", None) or int(pedido.pk) <= 0:
        raise OdooIntegracionError("Integridad de datos: el pedido debe estar guardado con un ID válido (> 0).")

    # Si las líneas ya vienen pre-cargadas en memoria (_prefetched_objects_cache), no abrir conexión SQL por hilo
    cache_prefetch = getattr(pedido, "_prefetched_objects_cache", {}) or {}
    if "detalles" in cache_prefetch:
        detalles_db = sorted(list(pedido.detalles.all()), key=lambda d: d.pk or 0)
    else:
        with _LOCK_GLOBAL:
            detalles_db = list(pedido.detalles.select_related("producto").order_by("pk"))

    if not detalles_db:
        raise OdooIntegracionError(f"Integridad de datos: el pedido #{pedido.pk} no contiene líneas.")

    consolidado = {}
    total_unidades = 0

    for idx, det in enumerate(detalles_db, start=1):
        if det.producto_id is None or det.producto is None:
            raise OdooIntegracionError(
                f"Integridad de datos: la línea #{idx} del pedido #{pedido.pk} no tiene producto asociado."
            )

        sku = str(det.producto.sku or "").strip()
        if not sku:
            raise OdooIntegracionError(
                f"Integridad de datos: el producto ID {det.producto_id} tiene un SKU vacío."
            )

        cant_bruta = det.cant_pedida
        if cant_bruta is None or isinstance(cant_bruta, bool):
            raise OdooIntegracionError(
                f"Integridad de valores: cantidad nula o inválida en SKU '{sku}' (pedido #{pedido.pk})."
            )
        try:
            cant_float = float(cant_bruta)
        except (TypeError, ValueError) as exc:
            raise OdooIntegracionError(
                f"Integridad de valores: la cantidad '{cant_bruta}' del SKU '{sku}' no es numérica."
            ) from exc

        if not math.isfinite(cant_float) or cant_float <= 0 or cant_float != int(cant_float):
            raise OdooIntegracionError(
                f"Integridad de valores: la cantidad del SKU '{sku}' debe ser un entero mayor a 0 (recibido: {cant_bruta})."
            )

        cantidad = int(cant_float)
        if sku in consolidado:
            consolidado[sku]["cantidad"] += cantidad
        else:
            consolidado[sku] = {
                "sku": sku,
                "producto": det.producto,
                "cantidad": cantidad,
            }
        total_unidades += cantidad

    if total_unidades <= 0:
        raise OdooIntegracionError(
            f"Integridad de valores: la suma total de unidades del pedido #{pedido.pk} debe ser mayor a 0."
        )

    return list(consolidado.values()), total_unidades


def _obtener_tipo_operacion_pick(cliente, codigo_cedis):
    """Obtiene y cachea el almacén CEDIS y su operación activa `PICK`."""
    with _LOCK_GLOBAL:
        if codigo_cedis in _CACHE_METADATOS["tipos_pick"]:
            return _CACHE_METADATOS["tipos_pick"][codigo_cedis]

    almacenes = cliente.execute(
        "stock.warehouse",
        "search_read",
        [[("code", "=", codigo_cedis)]],
        {"fields": ["id", "name", "code", "lot_stock_id"], "limit": 1},
    )
    if not almacenes:
        raise OdooIntegracionError(
            f"Integridad de datos: no existe el almacén CEDIS con código '{codigo_cedis}' en Odoo."
        )
    almacen = almacenes[0]

    tipos_pick = cliente.execute(
        "stock.picking.type",
        "search_read",
        [[
            ("warehouse_id", "=", almacen["id"]),
            ("sequence_code", "=", "PICK"),
            ("active", "=", True),
        ]],
        {
            "fields": ["id", "name", "default_location_src_id", "default_location_dest_id"],
            "limit": 1,
        },
    )
    if not tipos_pick:
        raise OdooIntegracionError(
            f"El almacén {codigo_cedis} no tiene activo el tipo de operación 'PICK' (Recolectar) en Odoo."
        )

    par = (almacen, tipos_pick[0])
    with _LOCK_GLOBAL:
        _CACHE_METADATOS["tipos_pick"][codigo_cedis] = par
    return par


def _asegurar_productos_en_odoo(cliente, lineas_consolidadas):
    """
    Resuelve los IDs de `product.product` en Odoo para los SKUs del pedido usando caché
    thread-safe. Si hay SKUs que aún no existen en Odoo, los crea bajo candado para evitar
    duplicados cuando 100 pedidos concurrentes comparten el mismo SKU nuevo.
    """
    skus_pedido = [item["sku"] for item in lineas_consolidadas]

    with _LOCK_GLOBAL:
        faltantes_en_cache = [s for s in skus_pedido if s not in _CACHE_METADATOS["productos"]]

    if faltantes_en_cache:
        with _LOCK_CATALOGO:
            # Re-verificar dentro del candado por si otro hilo ya los cargó
            with _LOCK_GLOBAL:
                a_consultar = [s for s in skus_pedido if s not in _CACHE_METADATOS["productos"]]

            if a_consultar:
                existentes = cliente.execute(
                    "product.product",
                    "search_read",
                    [[("default_code", "in", a_consultar)]],
                    {"fields": ["id", "default_code", "display_name", "uom_id"]},
                )
                with _LOCK_GLOBAL:
                    for p in existentes:
                        if p.get("default_code"):
                            _CACHE_METADATOS["productos"][str(p["default_code"]).strip()] = {
                                "id": p["id"],
                                "uom_id": p["uom_id"][0],
                                "name": p["display_name"],
                            }

                with _LOCK_GLOBAL:
                    no_creados_aun = [
                        item["producto"]
                        for item in lineas_consolidadas
                        if item["sku"] not in _CACHE_METADATOS["productos"]
                    ]

                if no_creados_aun:
                    valores_nuevos = [
                        {
                            "default_code": str(prod.sku).strip(),
                            "name": prod.nombre,
                            "detailed_type": "product",
                        }
                        for prod in no_creados_aun
                    ]
                    nuevos_ids = cliente.execute("product.product", "create", [valores_nuevos])
                    if isinstance(nuevos_ids, int):
                        nuevos_ids = [nuevos_ids]

                    creados = cliente.execute(
                        "product.product",
                        "read",
                        [nuevos_ids],
                        {"fields": ["id", "default_code", "display_name", "uom_id"]},
                    )
                    with _LOCK_GLOBAL:
                        for p in creados:
                            _CACHE_METADATOS["productos"][str(p["default_code"]).strip()] = {
                                "id": p["id"],
                                "uom_id": p["uom_id"][0],
                                "name": p["display_name"],
                            }

    with _LOCK_GLOBAL:
        return {s: _CACHE_METADATOS["productos"][s] for s in skus_pedido}


def _buscar_pick_existente_idempotente(cliente, documento_origen, tipo_pick_id):
    """
    Garantía de Idempotencia: verifica si ya existe en Odoo un `stock.picking` no cancelado
    para el mismo `origin` (`PED-G30XX-XXXX`) y el mismo `picking_type_id`.
    """
    existentes = cliente.execute(
        "stock.picking",
        "search_read",
        [[
            ("origin", "=", documento_origen),
            ("picking_type_id", "=", tipo_pick_id),
            ("state", "!=", "cancel"),
        ]],
        {"fields": ["id", "name", "origin", "state", "move_ids"], "limit": 1},
    )
    if existentes:
        reg = existentes[0]
        return {
            "id": reg["id"],
            "name": reg["name"],
            "origin": reg["origin"],
            "state": reg["state"],
            "idempotente": True,
        }
    return None


def _verificar_integridad_en_odoo(cliente, picking_id, num_lineas_esperadas, total_unidades_esperadas):
    """
    Auditoría post-creación en Odoo:
    Verifica que el picking creado esté en estado 'draft' (Borrador), que tenga exactamente
    todas las líneas enviadas y que la suma de `product_uom_qty` coincida al 100 %.
    Si hay discrepancia, elimina el borrador en Odoo y lanza `OdooIntegracionError`.
    """
    leidos = cliente.execute(
        "stock.picking",
        "read",
        [[picking_id]],
        {"fields": ["id", "name", "origin", "state", "move_ids"]},
    )
    if not leidos:
        raise OdooIntegracionError(f"Integridad de datos: Odoo no devolvió el picking recién creado ID {picking_id}.")

    info = leidos[0]
    move_ids = info.get("move_ids") or []

    moves_odoo = cliente.execute(
        "stock.move",
        "read",
        [move_ids],
        {"fields": ["product_id", "product_uom_qty", "state"]},
    ) if move_ids else []

    suma_odoo = sum(int(round(float(m.get("product_uom_qty", 0.0)))) for m in moves_odoo)

    if info.get("state") != "draft":
        raise OdooIntegracionError(
            f"Integridad de estado: el picking {info.get('name')} debía quedar en 'draft' (Borrador), "
            f"pero quedó en '{info.get('state')}'."
        )

    if len(moves_odoo) != num_lineas_esperadas or suma_odoo != total_unidades_esperadas:
        # Rollback compensatorio en Odoo para no dejar un borrador corrupto o incompleto
        try:
            cliente.execute("stock.picking", "unlink", [[picking_id]])
        except Exception:
            pass
        raise OdooIntegracionError(
            f"Integridad de valores fallida en Odoo para {info.get('origin')}: "
            f"esperadas {num_lineas_esperadas} líneas / {total_unidades_esperadas} uds, "
            f"persistidas {len(moves_odoo)} líneas / {suma_odoo} uds."
        )

    return {
        "id": info["id"],
        "name": info["name"],
        "origin": info["origin"],
        "state": info["state"],
        "idempotente": False,
    }


def enviar_pick_a_odoo(pedido, cliente=None):
    """
    Envía de forma unidireccional (`App -> Odoo 17`) un `Pedido` de Django para crear
    su orden de recolección (`G2001/PICK/xxxxx`) en estado **Borrador (`draft`)**.

    Garantiza:
    - Idempotencia (no duplica si se invoca varias veces para el mismo pedido).
    - Integridad de datos y de valores (pre-validación + auditoría post-creación).
    - Entrega estricta en estado `draft` para que la validación ocurra desde Odoo.
    """
    if not getattr(settings, "ODOO_HABILITADO", False):
        return None

    # 1. Validar integridad de datos y valores antes de abrir conexión
    lineas_consolidadas, total_unidades = _validar_integridad_pedido(pedido)
    codigo_tienda_odoo = resolver_codigo_tienda_odoo(pedido.tienda)
    codigo_cedis = getattr(settings, "ODOO_CEDIS_CODE", "G2001")
    documento_origen = f"PED-{codigo_tienda_odoo}-{int(pedido.pk):04d}"

    cliente = cliente or ClienteOdooXMLRPC()
    candado_pedido = _obtener_candado_pedido(int(pedido.pk))

    with candado_pedido:
        # 2. Obtener metadatos del CEDIS y su operación PICK
        almacen_cedis, tipo_pick = _obtener_tipo_operacion_pick(cliente, codigo_cedis)

        # 3. Verificación de Idempotencia en Odoo
        existente = _buscar_pick_existente_idempotente(cliente, documento_origen, tipo_pick["id"])
        if existente is not None:
            logger.info(
                "Idempotencia: el pedido #%s ya tenía el PICK %s en Odoo (estado=%s).",
                pedido.pk,
                existente["name"],
                existente["state"],
            )
            return existente

        loc_origen_id = (
            tipo_pick["default_location_src_id"][0]
            if tipo_pick.get("default_location_src_id")
            else almacen_cedis["lot_stock_id"][0]
        )
        loc_destino_id = tipo_pick["default_location_dest_id"][0]

        # 4. Asegurar SKUs en Odoo (con caché y candado concurrente)
        mapa_productos = _asegurar_productos_en_odoo(cliente, lineas_consolidadas)

        # 5. Construir líneas `move_ids` en estado borrador
        move_ids = []
        for item in lineas_consolidadas:
            info_prod = mapa_productos[item["sku"]]
            move_ids.append((0, 0, {
                "name": info_prod["name"],
                "product_id": info_prod["id"],
                "product_uom_qty": float(item["cantidad"]),
                "product_uom": info_prod["uom_id"],
                "location_id": loc_origen_id,
                "location_dest_id": loc_destino_id,
            }))

        # 6. Crear el picking en Odoo SIN llamar a action_confirm ni action_assign (queda en BORRADOR / 'draft')
        picking_id = cliente.execute("stock.picking", "create", [{
            "picking_type_id": tipo_pick["id"],
            "location_id": loc_origen_id,
            "location_dest_id": loc_destino_id,
            "origin": documento_origen,
            "move_ids": move_ids,
        }])

        # 7. Auditoría post-creación de integridad de valores y estado 'draft'
        resultado = _verificar_integridad_en_odoo(
            cliente,
            picking_id,
            num_lineas_esperadas=len(lineas_consolidadas),
            total_unidades_esperadas=total_unidades,
        )

        logger.info(
            "PICK en BORRADOR generado en Odoo para Pedido #%s: %s (origen=%s, estado=%s, unidades=%s)",
            pedido.pk,
            resultado["name"],
            resultado["origin"],
            resultado["state"],
            total_unidades,
        )
        return resultado


def enviar_lote_picks_a_odoo(pedidos, max_workers=DEFAULT_MAX_WORKERS, cliente_factory=None):
    """
    Procesa concurrentemente hasta 100 pedidos simultáneos hacia Odoo 17.

    Parámetros:
        pedidos: iterable de instancias `Pedido` (máximo 100 por ráfaga).
        max_workers: número de hilos concurrentes en el pool (por defecto 16).
        cliente_factory: callable opcional que devuelve una instancia de cliente por tarea.

    Retorna:
        dict `{pedido.pk: {'ok': bool, 'resultado': dict|None, 'error': str|None}}`
    """
    lista_pedidos = list(pedidos)
    if len(lista_pedidos) > MAX_PEDIDOS_SIMULTANEOS:
        raise OdooIntegracionError(
            f"El lote supera el límite máximo permitido de {MAX_PEDIDOS_SIMULTANEOS} pedidos simultáneos "
            f"(recibidos: {len(lista_pedidos)})."
        )

    if not lista_pedidos:
        return {}

    # Pre-cargar en el hilo principal todas las tiendas, líneas y productos en 2 consultas SQL
    # para que los hilos del pool solo hagan E/S de red XML-RPC sin saturar el pool de conexiones de BD
    from nucleo.models import Pedido
    pks = [p.pk for p in lista_pedidos if getattr(p, "pk", None)]
    if pks:
        pedidos_precargados = list(
            Pedido.todos.filter(pk__in=pks)
            .select_related("tienda")
            .prefetch_related("detalles__producto")
        )
        if len(pedidos_precargados) == len(lista_pedidos):
            lista_pedidos = pedidos_precargados

    workers = max(1, min(int(max_workers), MAX_PEDIDOS_SIMULTANEOS, len(lista_pedidos)))
    fabrica = cliente_factory or ClienteOdooXMLRPC
    resultados = {}

    def _procesar_uno(ped):
        cli = fabrica()
        return enviar_pick_a_odoo(ped, cliente=cli)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futuros = {executor.submit(_procesar_uno, ped): ped for ped in lista_pedidos}
        for futuro in as_completed(futuros):
            ped = futuros[futuro]
            try:
                res = futuro.result()
                resultados[ped.pk] = {"ok": True, "resultado": res, "error": None}
            except Exception as exc:
                logger.error("Error al enviar Pedido #%s en lote a Odoo: %s", ped.pk, exc)
                resultados[ped.pk] = {"ok": False, "resultado": None, "error": str(exc)}

    return resultados
