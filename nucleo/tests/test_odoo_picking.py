# -*- coding: utf-8 -*-
"""
Pruebas unitarias y de concurrencia (100 pedidos simultáneos) para `odoo_picking.py`:
- Entrega unidireccional en estado Borrador ('draft').
- Idempotencia estricta (no duplica el PICK si se llama dos veces para el mismo pedido).
- Integridad de datos e integridad de valores (auditoría post-creación y rollback).
- Procesamiento concurrente de 100 pedidos simultáneos (`enviar_lote_picks_a_odoo`).
"""

import threading
from django.test import TestCase, override_settings

from nucleo.models import Usuario
from nucleo.services.odoo_picking import (
    OdooIntegracionError,
    enviar_lote_picks_a_odoo,
    enviar_pick_a_odoo,
    limpiar_cache_odoo,
    resolver_codigo_tienda_odoo,
)
from nucleo.services.pedidos import generar_pedido_sugerido
from nucleo.tests.utils import crear_producto, crear_tienda, crear_usuario


class ServidorOdooMemoriaThreadSafe:
    """
    Simulador thread-safe del ORM de Odoo 17 en memoria para pruebas de idempotencia,
    integridad de valores y ráfagas concurrentes de hasta 100 pedidos simultáneos.
    """

    def __init__(self, alterar_cantidad_post_creacion=False):
        self.lock = threading.RLock()
        self.productos = {}         # {id: dict}
        self.pickings = {}          # {id: dict}
        self.moves = {}             # {id: dict}
        self.next_prod_id = 100
        self.next_pick_id = 1
        self.next_move_id = 1000
        self.alterar_cantidad_post_creacion = alterar_cantidad_post_creacion
        self.metodos_invocados = []

    def crear_cliente(self):
        servidor = self

        class _Cliente:
            def execute(self, modelo, metodo, args=None, kwargs=None):
                return servidor.execute(modelo, metodo, args or [], kwargs or {})

        return _Cliente()

    def execute(self, modelo, metodo, args, kwargs):
        with self.lock:
            self.metodos_invocados.append((modelo, metodo))

            if modelo == "stock.warehouse" and metodo == "search_read":
                return [{"id": 1, "name": "CEDIS", "code": "G2001", "lot_stock_id": [8, "G2001/Stock"]}]

            if modelo == "stock.picking.type" and metodo == "search_read":
                return [{
                    "id": 15,
                    "name": "Recolectar",
                    "default_location_src_id": [8, "G2001/Stock"],
                    "default_location_dest_id": [11, "G2001/Zona de empaquetado"],
                }]

            if modelo == "product.product" and metodo == "search_read":
                dominio = args[0]
                codigos = set(dominio[0][2])
                return [p for p in self.productos.values() if p["default_code"] in codigos]

            if modelo == "product.product" and metodo == "create":
                nuevos = args[0]
                ids = []
                for val in nuevos:
                    pid = self.next_prod_id
                    self.next_prod_id += 1
                    self.productos[pid] = {
                        "id": pid,
                        "default_code": val["default_code"],
                        "display_name": f"[{val['default_code']}] {val['name']}",
                        "uom_id": [1, "Unidades"],
                    }
                    ids.append(pid)
                return ids

            if modelo == "product.product" and metodo == "read":
                ids_buscados = set(args[0])
                return [self.productos[i] for i in ids_buscados if i in self.productos]

            if modelo == "stock.picking" and metodo == "search_read":
                dominio = dict((t[0], t[2]) for t in args[0] if t[1] == "=")
                origin_buscado = dominio.get("origin")
                encontrados = [
                    p for p in self.pickings.values()
                    if p["origin"] == origin_buscado and p["state"] != "cancel"
                ]
                return encontrados[:1]

            if modelo == "stock.picking" and metodo == "create":
                vals = args[0]
                pick_id = self.next_pick_id
                self.next_pick_id += 1
                move_ids = []
                for cmd in vals.get("move_ids", []):
                    m_vals = cmd[2]
                    mid = self.next_move_id
                    self.next_move_id += 1
                    qty = m_vals["product_uom_qty"]
                    if self.alterar_cantidad_post_creacion:
                        qty += 99.0  # Simular corrupción de valores para probar el rollback
                    self.moves[mid] = {
                        "id": mid,
                        "product_id": [m_vals["product_id"], m_vals["name"]],
                        "product_uom_qty": qty,
                        "state": "draft",
                    }
                    move_ids.append(mid)

                self.pickings[pick_id] = {
                    "id": pick_id,
                    "name": f"G2001/PICK/{pick_id:05d}",
                    "origin": vals["origin"],
                    "state": "draft",
                    "move_ids": move_ids,
                }
                return pick_id

            if modelo == "stock.picking" and metodo == "read":
                ids_buscados = set(args[0])
                return [self.pickings[i] for i in ids_buscados if i in self.pickings]

            if modelo == "stock.move" and metodo == "read":
                ids_buscados = set(args[0])
                return [self.moves[i] for i in ids_buscados if i in self.moves]

            if modelo == "stock.picking" and metodo == "unlink":
                for i in args[0]:
                    self.pickings.pop(i, None)
                return True

            raise AssertionError(f"Llamada inesperada al servidor Odoo en memoria: {modelo}.{metodo}")


class OdooPickingTests(TestCase):
    def setUp(self):
        limpiar_cache_odoo()
        self.tienda = crear_tienda(nombre="Paramacay", codigo="G3003")
        self.usuario = crear_usuario(self.tienda, Usuario.Rol.GERENTE)
        self.p1 = crear_producto(sku="4998")
        self.p2 = crear_producto(sku="1874")
        self.pedido = generar_pedido_sugerido(self.tienda, self.usuario, [
            {"producto": self.p1, "cant_sugerida": 20, "cant_ajustada": None},
            {"producto": self.p2, "cant_sugerida": 10, "cant_ajustada": 15},
        ])

    def test_usa_codigo_odoo_directo_de_la_base_de_datos(self):
        self.assertEqual(resolver_codigo_tienda_odoo(self.tienda), "G3003")

    @override_settings(ODOO_HABILITADO=True, ODOO_CEDIS_CODE="G2001")
    def test_entrega_en_borrador_sin_confirmar_ni_validar(self):
        srv = ServidorOdooMemoriaThreadSafe()
        info = enviar_pick_a_odoo(self.pedido, cliente=srv.crear_cliente())

        self.assertEqual(info["state"], "draft")
        self.assertFalse(info["idempotente"])
        self.assertEqual(info["origin"], f"PED-G3003-{self.pedido.pk:04d}")
        # Garantizar que nunca se llamó a action_confirm ni action_assign
        metodos = [m for _, m in srv.metodos_invocados]
        self.assertNotIn("action_confirm", metodos)
        self.assertNotIn("action_assign", metodos)

    @override_settings(ODOO_HABILITADO=True, ODOO_CEDIS_CODE="G2001")
    def test_idempotencia_no_duplica_picking_si_se_llama_dos_veces(self):
        srv = ServidorOdooMemoriaThreadSafe()
        cli = srv.crear_cliente()
        primero = enviar_pick_a_odoo(self.pedido, cliente=cli)
        segundo = enviar_pick_a_odoo(self.pedido, cliente=cli)

        self.assertEqual(primero["id"], segundo["id"])
        self.assertEqual(primero["name"], segundo["name"])
        self.assertFalse(primero["idempotente"])
        self.assertTrue(segundo["idempotente"])
        self.assertEqual(len(srv.pickings), 1)

    @override_settings(ODOO_HABILITADO=True, ODOO_CEDIS_CODE="G2001")
    def test_integridad_de_valores_hace_rollback_si_cantidades_no_cuadran(self):
        srv = ServidorOdooMemoriaThreadSafe(alterar_cantidad_post_creacion=True)
        with self.assertRaises(OdooIntegracionError):
            enviar_pick_a_odoo(self.pedido, cliente=srv.crear_cliente())
        # El borrador corrupto debió ser eliminado por rollback compensatorio
        self.assertEqual(len(srv.pickings), 0)

    @override_settings(ODOO_HABILITADO=True, ODOO_CEDIS_CODE="G2001")
    def test_soporta_100_pedidos_simultaneos_con_integridad_total(self):
        srv = ServidorOdooMemoriaThreadSafe()
        pedidos_100 = [
            generar_pedido_sugerido(self.tienda, self.usuario, [
                {"producto": self.p1, "cant_sugerida": i + 1, "cant_ajustada": None},
                {"producto": self.p2, "cant_sugerida": 5, "cant_ajustada": None},
            ])
            for i in range(100)
        ]

        resultados = enviar_lote_picks_a_odoo(
            pedidos_100,
            max_workers=16,
            cliente_factory=srv.crear_cliente,
        )

        self.assertEqual(len(resultados), 100)
        self.assertTrue(all(r["ok"] for r in resultados.values()))
        self.assertEqual(len(srv.pickings), 100)
        self.assertTrue(all(p["state"] == "draft" for p in srv.pickings.values()))
