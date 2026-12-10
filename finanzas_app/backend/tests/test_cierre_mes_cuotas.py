# Cierre de mes: un mes ya terminado se liquida solo con el gasto real (sin cuotas pendientes).
#
# Las cuotas de crédito entran como gasto real (egreso en efectivo) del mes en que se paga la
# tarjeta. Sumarlas además como "cuotas pendientes" en el mes facturado las contaría dos veces
# una vez cerrado el mes. Mientras el mes está en curso sí se suman, como proyección.

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from applications.finanzas import services_recalculo
from applications.finanzas.models import (
    Cuota,
    LiquidacionComunMensualSnapshot,
    Movimiento,
    ResumenHistoricoMesSnapshot,
)

MARZO = date(2026, 3, 1)
HOY_MARZO = date(2026, 3, 15)
HOY_ABRIL = date(2026, 4, 10)
PATH_HOY = 'applications.finanzas.services_recalculo.timezone.localdate'


@pytest.fixture
def compra_comun_credito_marzo(db, usuario, espacio_familiar, categoria_egreso, metodo_credito, tarjeta):
    """Compra común con crédito en 1 cuota, facturada en marzo y aún sin pagar."""
    mov = Movimiento.objects.create(
        usuario=usuario,
        espacio=espacio_familiar,
        fecha='2026-03-05',
        tipo='EGRESO',
        ambito='COMUN',
        categoria=categoria_egreso,
        monto='50000.00',
        comentario='Compra con tarjeta',
        metodo_pago=metodo_credito,
        tarjeta=tarjeta,
        num_cuotas=1,
    )
    Cuota.objects.filter(movimiento=mov).update(mes_facturacion=MARZO, estado='PENDIENTE', incluir=True)
    return mov


def _gastos_liquidacion(espacio_id):
    snap = services_recalculo.liquidacion_datos_desde_snapshot_o_query(espacio_id, 3, 2026)
    assert snap is not None
    _, gastos = snap
    return sum(Decimal(g['total']) for g in gastos)


@pytest.mark.django_db
class TestCierreMesCuotas:
    def test_mes_en_curso_suma_cuotas_pendientes(
        self, espacio_familiar, ingreso_jaime, ingreso_glori, gasto_comun_jaime,
        compra_comun_credito_marzo,
    ):
        with patch(PATH_HOY, return_value=HOY_MARZO):
            services_recalculo.recalcular_familia_meses(espacio_familiar.id, {MARZO})
            assert _gastos_liquidacion(espacio_familiar.id) == Decimal('370000.00')

    def test_mes_cerrado_solo_gasto_real(
        self, espacio_familiar, ingreso_jaime, ingreso_glori, gasto_comun_jaime,
        compra_comun_credito_marzo,
    ):
        with patch(PATH_HOY, return_value=HOY_ABRIL):
            services_recalculo.recalcular_familia_meses(espacio_familiar.id, {MARZO})
            assert _gastos_liquidacion(espacio_familiar.id) == Decimal('320000.00')

    def test_snapshot_calculado_con_mes_abierto_se_recalcula_al_cerrar(
        self, espacio_familiar, ingreso_jaime, ingreso_glori, gasto_comun_jaime,
        compra_comun_credito_marzo,
    ):
        with patch(PATH_HOY, return_value=HOY_MARZO):
            services_recalculo.recalcular_familia_meses(espacio_familiar.id, {MARZO})
        # Simula que el snapshot se guardó durante marzo.
        en_marzo = timezone.make_aware(datetime(2026, 3, 15, 12, 0))
        LiquidacionComunMensualSnapshot.objects.filter(
            espacio=espacio_familiar, mes=MARZO
        ).update(calculado_at=en_marzo)

        with patch(PATH_HOY, return_value=HOY_ABRIL):
            assert _gastos_liquidacion(espacio_familiar.id) == Decimal('320000.00')

    def test_endpoint_liquidacion_mes_cerrado_sin_snapshot(
        self, client, auth_header, espacio_familiar, ingreso_jaime, ingreso_glori,
        gasto_comun_jaime, compra_comun_credito_marzo,
    ):
        LiquidacionComunMensualSnapshot.objects.filter(espacio=espacio_familiar).delete()
        with patch(PATH_HOY, return_value=HOY_ABRIL):
            resp = client.get('/api/finanzas/liquidacion/?mes=3&anio=2026', **auth_header)
        assert resp.status_code == 200
        total = sum(Decimal(g['total']) for g in resp.json()['gastos_comunes'])
        assert total == Decimal('320000.00')

    def test_resumen_historico_mes_cerrado_compensa_con_gasto_real(
        self, usuario, espacio_familiar, ingreso_jaime, ingreso_glori, gasto_comun_jaime,
        compra_comun_credito_marzo,
    ):
        with patch(PATH_HOY, return_value=HOY_MARZO):
            services_recalculo.refrescar_resumen_historico_mes(
                espacio_familiar.id, MARZO, registrar_cambios=False
            )
        en_marzo = timezone.make_aware(datetime(2026, 3, 15, 12, 0))
        ResumenHistoricoMesSnapshot.objects.filter(
            espacio=espacio_familiar, mes=MARZO
        ).update(calculado_at=en_marzo)

        with patch(PATH_HOY, return_value=HOY_ABRIL):
            payload = services_recalculo._obtener_payload_resumen_mes(espacio_familiar.id, MARZO)
        fila = next(
            r for r in payload['compensacion']['por_usuario'] if r['usuario_id'] == usuario.pk
        )
        assert Decimal(fila['pagado_efectivo']) == Decimal('320000.00')
