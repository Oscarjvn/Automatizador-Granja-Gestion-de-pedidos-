from django.test import TestCase

from nucleo.services.inventario import listar_inventario
from nucleo.tests.utils import crear_analisis, crear_inventario, crear_producto, crear_tienda


class FiltroInventarioOKTests(TestCase):
    def test_ok_excluye_reposicion_y_sobrestock_y_respeta_la_tienda(self):
        tienda = crear_tienda()
        otra = crear_tienda()
        esperados = set()
        for stock in [10, 20, 21, 50, 51, 90]:
            inv = crear_inventario(tienda, crear_producto(), stock=stock)
            crear_analisis(inv, ddp=10, ss=10, rop=20, maximo=50)
            if 20 < stock <= 50:
                esperados.add(inv.pk)
        externo = crear_inventario(otra, crear_producto(), stock=30)
        crear_analisis(externo, ddp=10, ss=10, rop=20, maximo=50)
        resultado = listar_inventario(tienda, estado='ok')
        self.assertEqual({item['inventario'].pk for item in resultado['items']}, esperados)
        self.assertEqual(resultado['total'], 2)

    def test_conserva_el_tratamiento_de_productos_sin_ventas(self):
        tienda = crear_tienda()
        inv = crear_inventario(tienda, crear_producto(), stock=100)
        crear_analisis(inv, ddp=0, ss=0, rop=0, maximo=0)
        self.assertEqual(listar_inventario(tienda, estado='ok')['total'], 1)
        self.assertEqual(listar_inventario(tienda, estado='sobrestock')['total'], 0)
