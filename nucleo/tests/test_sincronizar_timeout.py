from datetime import date
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from nucleo.management.commands.sincronizar_ventas import Command
from nucleo.services.ventas.api import APIError


class SincronizarTimeoutTests(SimpleTestCase):
    def test_timeout_ampliado_llega_al_cliente_pos(self):
        with patch('nucleo.management.commands.sincronizar_ventas.descargar_ventas', side_effect=APIError('prueba')) as api:
            with self.assertRaises(CommandError):
                Command()._descargar(date(2026, 11, 4), 'SUC019', False, timeout=120)
        api.assert_called_once_with(date(2026, 11, 4), sucursal='SUC019', timeout=120)

    def test_rechaza_timeout_no_positivo_antes_de_consultar_datos(self):
        for timeout in [0, -1]:
            with self.subTest(timeout=timeout), self.assertRaisesMessage(CommandError, '--timeout debe ser mayor que cero'):
                call_command('sincronizar_ventas', timeout=timeout)
