# backend/tests/test_captura_pendientes.py

from decimal import Decimal
from datetime import date

import pytest

from applications.finanzas.models import Movimiento, MovimientoPendiente, NotificacionUsuario
from applications.finanzas.services.captura import (
    CapturaError,
    confirmar_pendiente,
    crear_pendiente,
    descartar_pendiente,
)
from applications.finanzas.captura_bot.parser_mensaje import parsear_mensaje_heuristico
from applications.finanzas.services.captura.parsers import parse_bci, parse_email
from applications.finanzas.captura_bot.flujo_conversacion import manejar_texto


@pytest.mark.django_db
class TestCapturaServicio:

    def test_crear_y_confirmar_pendiente(
        self, usuario, espacio_familiar, categoria_egreso, metodo_efectivo,
    ):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_MANUAL,
            monto='12500.00',
            fecha=date(2026, 7, 10),
            comercio='Lider',
            categoria_sugerida=categoria_egreso,
            ambito_sugerido='COMUN',
            metodo_pago_sugerido=metodo_efectivo,
            confianza=0.9,
        )
        assert pendiente.estado == MovimientoPendiente.ESTADO_PENDIENTE
        mov = confirmar_pendiente(pendiente)
        pendiente.refresh_from_db()
        assert pendiente.estado == MovimientoPendiente.ESTADO_CONFIRMADO
        assert mov.monto == Decimal('12500.00')
        assert mov.ambito == 'COMUN'
        assert mov.comentario == 'Lider'
        assert Movimiento.objects.filter(pk=mov.pk).exists()

    def test_confirmar_requiere_campos(
        self, usuario, espacio_familiar, metodo_efectivo,
    ):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_TELEGRAM,
            monto='1000',
            metodo_pago_sugerido=metodo_efectivo,
        )
        with pytest.raises(CapturaError) as exc:
            confirmar_pendiente(pendiente)
        assert exc.value.code == 'campos_requeridos'

    def test_descartar(self, usuario, espacio_familiar):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_MANUAL,
            monto='500',
        )
        descartar_pendiente(pendiente)
        pendiente.refresh_from_db()
        assert pendiente.estado == MovimientoPendiente.ESTADO_DESCARTADO

    def test_dedup_con_movimiento_existente(
        self, usuario, espacio_familiar, movimiento_efectivo,
    ):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_EMAIL_BANCO,
            monto=movimiento_efectivo.monto,
            fecha=movimiento_efectivo.fecha,
            comercio='Bencina dup',
        )
        assert pendiente.estado == MovimientoPendiente.ESTADO_DUPLICADO
        assert pendiente.movimiento_id == movimiento_efectivo.id

    def test_notificar(self, usuario, espacio_familiar):
        from applications.usuarios.formato_moneda import formatear_monto_codigo

        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_EMAIL_BANCO,
            monto='8990',
            comercio='Falabella',
            notificar=True,
        )
        notif = NotificacionUsuario.objects.get(
            usuario=usuario,
            tipo=NotificacionUsuario.TIPO_MOVIMIENTO_PENDIENTE,
            payload__pendiente_id=pendiente.id,
        )
        esperado = formatear_monto_codigo(Decimal('8990'), getattr(usuario, 'moneda_display', None) or 'CLP')
        assert notif.mensaje.startswith(esperado)
        assert 'Falabella' in notif.mensaje
        assert '$8990.00' not in notif.mensaje
        assert '8990.00' not in notif.mensaje

    def test_confirmar_marca_notificacion_leida(
        self, usuario, espacio_familiar, categoria_egreso, metodo_efectivo,
    ):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_EMAIL_BANCO,
            monto='4500',
            comercio='Bip',
            categoria_sugerida=categoria_egreso,
            ambito_sugerido='COMUN',
            metodo_pago_sugerido=metodo_efectivo,
            notificar=True,
        )
        notif = NotificacionUsuario.objects.get(
            usuario=usuario,
            tipo=NotificacionUsuario.TIPO_MOVIMIENTO_PENDIENTE,
            payload__pendiente_id=pendiente.id,
        )
        assert notif.leida_at is None
        confirmar_pendiente(pendiente)
        notif.refresh_from_db()
        assert notif.leida_at is not None

    def test_descartar_marca_notificacion_leida(self, usuario, espacio_familiar):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_EMAIL_BANCO,
            monto='1200',
            comercio='Test',
            notificar=True,
        )
        notif = NotificacionUsuario.objects.get(
            usuario=usuario,
            tipo=NotificacionUsuario.TIPO_MOVIMIENTO_PENDIENTE,
            payload__pendiente_id=pendiente.id,
        )
        assert notif.leida_at is None
        descartar_pendiente(pendiente)
        notif.refresh_from_db()
        assert notif.leida_at is not None


@pytest.mark.django_db
class TestCapturaAPI:

    def test_lista_y_contador(
        self, client, auth_header, usuario, espacio_familiar, categoria_egreso, metodo_efectivo,
    ):
        crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_MANUAL,
            monto='1000',
            categoria_sugerida=categoria_egreso,
            ambito_sugerido='PERSONAL',
            metodo_pago_sugerido=metodo_efectivo,
        )
        res = client.get('/api/finanzas/pendientes/', **auth_header)
        assert res.status_code == 200
        assert len(res.json()) == 1
        res_c = client.get('/api/finanzas/pendientes/contador/', **auth_header)
        assert res_c.status_code == 200
        assert res_c.json()['count'] == 1

    def test_confirmar_via_api(
        self, client, auth_header, usuario, espacio_familiar, categoria_egreso, metodo_efectivo,
    ):
        pendiente = crear_pendiente(
            usuario=usuario,
            espacio=espacio_familiar,
            origen=MovimientoPendiente.ORIGEN_MANUAL,
            monto='2500',
            comercio='Café',
            categoria_sugerida=categoria_egreso,
            ambito_sugerido='PERSONAL',
            metodo_pago_sugerido=metodo_efectivo,
        )
        res = client.post(
            f'/api/finanzas/pendientes/{pendiente.id}/confirmar/',
            data={},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 200
        assert res.json()['movimiento']['monto'] == '2500.00'

    def test_generar_vinculo(self, client, auth_header):
        res = client.post(
            '/api/finanzas/captura/vinculo/',
            data={'canal': 'TELEGRAM'},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 201
        assert 'codigo' in res.json()


@pytest.mark.django_db
class TestCapturaBot:

    def test_parser_heuristico_lucas(self):
        r = parsear_mensaje_heuristico('2 lucas café')
        assert r['monto'] == Decimal('2000.00')
        assert 'café' in r['comercio'].lower() or 'cafe' in r['comercio'].lower()

    def test_parser_bci(self):
        body = (
            'Compra por $8.990 en Falabella con tarjeta terminada en 1234 '
            'el 10/07/2026 a las 18:45 hrs.'
        )
        p = parse_bci('Alerta BCI', body)
        assert p is not None
        assert p.monto == Decimal('8990.00')
        assert p.ultimos_4 == '1234'
        assert 'falabella' in (p.comercio or '').lower()
        assert p.hora is not None
        assert p.hora.hour == 18 and p.hora.minute == 45

    def test_parser_bci_tabla_debito_comercio(self):
        """Formato real BCI: intro genérica + tabla con Comercio / ****digitos."""
        body = (
            'Te informamos de una compra en comercio nacional con tu tarjeta de débito.\n'
            'Número tarjeta débito ****9803\n'
            'Monto $5.990\n'
            'Fecha 15/07/2026\n'
            'Hora 13:47 horas\n'
            'Comercio ALINER LTDA\n'
            'Si no quieres recibir notificaciones en tu correo electrónico '
            'puedes modificar tus preferencias en Bci.cl'
        )
        p = parse_email(
            subject='RV: Notificación de uso de tu tarjeta de débito',
            body=body,
            from_addr='contacto@bci.cl',
        )
        assert p is not None
        assert p.monto == Decimal('5990.00')
        assert p.ultimos_4 == '9803'
        assert p.tipo_tarjeta == 'DEBITO'
        assert p.hora is not None and p.hora.hour == 13 and p.hora.minute == 47
        assert 'aliner' in (p.comercio or '').lower()
        assert 'notificaci' not in (p.comercio or '').lower()
        assert 'nacional' not in (p.comercio or '').lower()

    def test_parser_bci_credito_internacional_usd(self):
        """
        Formato real BCI de compra internacional: el monto viene en USD con
        coma decimal. Antes no se parseaba (el patrón exigía `$`) y el correo
        se descartaba entero.
        """
        body = (
            'Realizaste una compra en comercio internacional con tu tarjeta de crédito.\n'
            'Número tarjeta crédito ****3972\n'
            'Monto USD 5,00\n'
            'Fecha 08/09/2026\n'
            'Hora 17:54 horas\n'
            'Comercio RAILWAY +14157077675 US\n'
            'Si no quieres recibir notificaciones en tu correo electrónico '
            'puedes modificar tus preferencias en Bci.cl'
        )
        p = parse_email(
            subject='Notificación de compra internacional',
            body=body,
            from_addr='contacto@bci.cl',
        )
        assert p is not None
        assert p.moneda == 'USD'
        # El parser no convierte: deja el monto en su moneda de origen.
        assert p.monto == Decimal('5.00')
        assert p.ultimos_4 == '3972'
        assert p.tipo_tarjeta == 'CREDITO'
        assert p.hora is not None and p.hora.hour == 17 and p.hora.minute == 54
        assert p.fecha == date(2026, 9, 8)
        assert 'railway' in (p.comercio or '').lower()

    def test_parser_moneda_por_defecto_es_clp(self):
        """Un correo nacional no debe quedar marcado con moneda extranjera."""
        p = parse_email(
            subject='Notificación de uso de tu tarjeta de débito',
            body='Monto $5.990\nFecha 15/07/2026\nComercio ALINER LTDA',
            from_addr='contacto@bci.cl',
        )
        assert p is not None
        assert p.moneda == 'CLP'
        assert p.monto == Decimal('5990.00')

    @pytest.mark.parametrize(
        'crudo,esperado',
        [
            ('5.990', Decimal('5990.00')),      # miles a la chilena
            ('1.234.567', Decimal('1234567.00')),
            ('5,00', Decimal('5.00')),          # decimal a la chilena
            ('1.234,56', Decimal('1234.56')),
            ('49.99', Decimal('49.99')),        # decimal a la estadounidense
            ('1,234.56', Decimal('1234.56')),
            ('1,234,567.89', Decimal('1234567.89')),
        ],
    )
    def test_normalizar_numero_distingue_formatos(self, crudo, esperado):
        """
        El `.replace('.', '')` incondicional anterior convertía 49.99 en 4999.
        Se decide por el último separador: 1-2 cifras es decimal, 3 es miles.
        """
        from applications.finanzas.services.captura.parsers.comunes import (
            normalizar_numero,
        )

        assert normalizar_numero(crudo) == esperado

    def test_resolver_tarjeta_prefieres_tipo(self, usuario):
        from applications.finanzas.models import Tarjeta
        from applications.finanzas.services.captura import resolver_tarjeta_por_ultimos_4

        credito = Tarjeta.objects.create(
            usuario=usuario, nombre='BCI Visa', banco='BCI',
            tipo='CREDITO', ultimos_4_digitos='9803',
        )
        debito = Tarjeta.objects.create(
            usuario=usuario, nombre='BCI Débito', banco='BCI',
            tipo='DEBITO', ultimos_4_digitos='9803',
        )
        assert resolver_tarjeta_por_ultimos_4(
            usuario=usuario, ultimos_4='9803', tipo='DEBITO',
        ).pk == debito.pk
        assert resolver_tarjeta_por_ultimos_4(
            usuario=usuario, ultimos_4='9803', tipo='CREDITO',
        ).pk == credito.pk

    def test_parser_evita_comercio_nacional_generico(self):
        body = (
            'Se realizó una compra por $9.840 en comercio nacional '
            'con tarjeta terminada en 4321 el 15/07/2026 a las 14:20'
        )
        p = parse_email(
            subject='Compra Unimarc Centro',
            body=body,
            from_addr='notificaciones@correo.bancoestado.cl',
        )
        assert p is not None
        assert p.monto == Decimal('9840.00')
        assert p.ultimos_4 == '4321'
        assert p.hora is not None and p.hora.hour == 14
        # No debe quedarse en el placeholder genérico del banco
        assert 'nacional' not in (p.comercio or '').lower()
        assert 'unimarc' in (p.comercio or '').lower()

    def test_parser_transferencia_destinatario_y_mensaje(self):
        body = (
            'Transferencia realizada\n'
            'Monto: $25.000\n'
            'Fecha: 16/07/2026\n'
            'Destinatario: Juan Pérez\n'
            'Mensaje: Arriendo julio\n'
            'Cuenta de origen: 12.345.678-9\n'
        )
        p = parse_email(
            subject='Aviso de transferencia',
            body=body,
            from_addr='alertas@banco.cl',
        )
        assert p is not None
        assert p.es_transferencia is True
        assert p.monto == Decimal('25000.00')
        assert p.tipo_tarjeta == 'DEBITO'
        assert p.comercio == 'Transferencia a Juan Pérez - Arriendo julio'
        assert p.numero_cuenta == '123456789'

    def test_parser_transferencia_solo_destinatario(self):
        body = (
            'Has transferido $10.500\n'
            'Beneficiario: María López\n'
            'Fecha 15/07/2026\n'
            'Cuenta: 9876543210\n'
        )
        p = parse_email(
            subject='Transferencia TEF',
            body=body,
            from_addr='noreply@banco.cl',
        )
        assert p is not None
        assert p.es_transferencia is True
        assert p.comercio == 'Transferencia a María López'
        assert p.numero_cuenta == '9876543210'

    def test_parser_transferencia_bci_formato_real(self):
        """
        Formato real de transferencias@bci.cl. Cubre tres cosas que fallaban:
        la cuenta de origen no se extraía ("desde tu cuenta N°" no calzaba),
        el banco quedaba GENERICO y el comentario arrastraba el marcador
        "Sin mensaje".
        """
        body = (
            'Realizaste una transferencia de fondos desde tu cuenta N° 79834843\n'
            'Datos de tu transferencia\n'
            'Monto transferido $9.790\n'
            'Nombre del destinatario Jaime Calderón\n'
            'Banco de destino Mercado Pago\n'
            'Cuenta de destino 1089106230\n'
            'Fecha de abono 08/09/2026\n'
            'Mensaje Sin mensaje\n'
            'Número de comprobante 1226294130\n'
            'Te recomendamos no ingresar a tu Banco en'
        )
        p = parse_email(
            subject='Comprobante de transferencia',
            body=body,
            from_addr='transferencias@bci.cl',
        )
        assert p is not None
        assert p.es_transferencia is True
        assert p.monto == Decimal('9790.00')
        assert p.fecha == date(2026, 9, 8)
        assert p.banco == 'BCI'
        assert p.comercio == 'Transferencia a Jaime Calderón'
        assert p.numero_cuenta == '79834843'
        # La cuenta de destino es la del receptor: usarla resolvería la
        # tarjeta equivocada.
        assert p.numero_cuenta != '1089106230'

    def test_parser_transferencia_bci_con_mensaje(self):
        """Con mensaje real, el comentario es "destinatario - mensaje"."""
        body = (
            'Realizaste una transferencia de fondos desde tu cuenta N° 79834843\n'
            'Monto transferido $9.790\n'
            'Nombre del destinatario Jaime Calderón\n'
            'Cuenta de destino 1089106230\n'
            'Fecha de abono 08/09/2026\n'
            'Mensaje Arriendo septiembre\n'
        )
        p = parse_email(
            subject='Comprobante de transferencia',
            body=body,
            from_addr='transferencias@bci.cl',
        )
        assert p is not None
        assert p.comercio == 'Transferencia a Jaime Calderón - Arriendo septiembre'

    def test_parser_transferencia_ignora_cuenta_de_destino(self):
        """Sin cuenta de origen identificable, no se cae en la de destino."""
        body = (
            'Transferiste $5.000\n'
            'Destinatario: Ana Soto\n'
            'Cuenta de destino: 1089106230\n'
            'Fecha 08/09/2026\n'
        )
        p = parse_email(
            subject='Transferencia',
            body=body,
            from_addr='transferencias@bci.cl',
        )
        assert p is not None
        assert p.numero_cuenta == ''

    def test_parser_bancoestado_compra_prosa(self):
        """
        BancoEstado no usa tabla: el comercio va embebido en la frase, entre
        "en" y "asociado", y trae el prefijo del procesador (DL*).
        """
        body = (
            'JAIME OSVALDO HERNANDEZ\n\n'
            'Se ha realizado compra e-commerce por $ 5.500 en '
            'DL*GOOGLE YOUTUBE SANTIAGO CL asociado a su tarjeta de Débito '
            'terminada en **** 2569 el día 05/09/2026 a las 07:08 hrs.'
        )
        p = parse_email(
            subject='Notificación de compra - BancoEstado',
            body=body,
            from_addr='notificaciones@correo.bancoestado.cl',
        )
        assert p is not None
        assert p.monto == Decimal('5500.00')
        assert p.comercio == 'Google YouTube'
        assert p.comercio_original == 'DL*GOOGLE YOUTUBE SANTIAGO CL'
        assert p.ultimos_4 == '2569'
        assert p.tipo_tarjeta == 'DEBITO'
        assert p.fecha == date(2026, 9, 5)
        assert p.hora is not None and p.hora.strftime('%H:%M') == '07:08'
        assert p.banco == 'BANCOESTADO'

    def test_parser_bancoestado_tef_toma_cuenta_de_origen(self):
        """
        El comprobante TEF repite el rótulo "N° de cuenta" en los bloques
        "Desde:" y "Hacia:". Debe quedarse con el primero (el propio) y no con
        el del receptor. El destinatario viene rotulado solo como "Nombre".
        """
        body = (
            'Comprobante de Transferencia Electronica de Fondos (TEF)\n'
            'Acabas de realizar una Transferencia Electronica, con los siguientes datos:\n'
            'Monto transferido: $2.197.935\n'
            'Desde:\n'
            'Producto : Cuenta Pro\n'
            'N° de cuenta : 38171625821\n'
            'N° de TEF : 7048780\n'
            'Fecha y Hora de TEF : 04/09/2026 16:34:08\n'
            'Hacia:\n'
            'Nombre : Jaime Hernandez\n'
            'RUT : 16.494.835-8\n'
            'Banco : Bci/machbank\n'
            'N° de cuenta : 79834843\n'
            'Producto : Cuenta Corriente\n'
            'E-mail : -\n'
            'Comentario :\n'
            'Infórmese sobre la garantía legal de los depósitos en su banco'
        )
        p = parse_email(
            subject='Comprobante de Transferencia Electronica de Fondos (TEF)',
            body=body,
            from_addr='noreply@correo.bancoestado.cl',
        )
        assert p is not None
        assert p.es_transferencia is True
        assert p.monto == Decimal('2197935.00')
        assert p.banco == 'BANCOESTADO'
        assert p.numero_cuenta == '38171625821'
        assert p.numero_cuenta != '79834843'
        # Comentario vacío: no debe arrastrar la línea siguiente del correo.
        assert p.comercio == 'Transferencia a Jaime Hernandez'

    def test_parser_bancoestado_tef_con_comentario(self):
        body = (
            'Acabas de realizar una Transferencia Electronica\n'
            'Monto transferido: $2.197.935\n'
            'Desde:\n'
            'N° de cuenta : 38171625821\n'
            'Fecha y Hora de TEF : 04/09/2026 16:34:08\n'
            'Hacia:\n'
            'Nombre : Jaime Hernandez\n'
            'N° de cuenta : 79834843\n'
            'Comentario : Pago arriendo\n'
        )
        p = parse_email(
            subject='Comprobante TEF',
            body=body,
            from_addr='noreply@correo.bancoestado.cl',
        )
        assert p is not None
        assert p.comercio == 'Transferencia a Jaime Hernandez - Pago arriendo'
        assert p.numero_cuenta == '38171625821'

    def test_resolver_tarjeta_por_cuenta_con_ultimos_4(self, usuario):
        """
        Guardar solo los últimos 4 dígitos de la cuenta basta para el match:
        el resolver cae al sufijo cuando no hay coincidencia exacta. Evita
        almacenar el número completo.
        """
        from applications.finanzas.models import Tarjeta
        from applications.finanzas.services.captura import resolver_tarjeta_por_cuenta

        tarjeta = Tarjeta.objects.create(
            usuario=usuario, nombre='BCI Débito', banco='BCI',
            tipo='DEBITO', ultimos_4_digitos='9803', numero_cuenta='4843',
        )
        assert resolver_tarjeta_por_cuenta(
            usuario=usuario, numero_cuenta='79834843',
        ).pk == tarjeta.pk
        assert resolver_tarjeta_por_cuenta(
            usuario=usuario, numero_cuenta='11112222',
        ) is None

    def test_parser_compra_no_se_trata_como_transferencia(self):
        body = (
            'Te informamos de una compra en comercio nacional con tu tarjeta de débito.\n'
            'Número tarjeta débito ****9803\n'
            'Monto $5.990\n'
            'Comercio ALINER LTDA\n'
        )
        p = parse_email(
            subject='Notificación de uso de tu tarjeta de débito',
            body=body,
            from_addr='contacto@bci.cl',
        )
        assert p is not None
        assert p.es_transferencia is False

    def test_resolver_tarjeta_por_cuenta(self, usuario):
        from applications.finanzas.models import Tarjeta
        from applications.finanzas.services.captura import resolver_tarjeta_por_cuenta

        Tarjeta.objects.create(
            usuario=usuario, nombre='Débito otra', banco='BCI',
            tipo='DEBITO', numero_cuenta='111122223333',
        )
        match = Tarjeta.objects.create(
            usuario=usuario, nombre='Cuenta corriente', banco='BCI',
            tipo='DEBITO', numero_cuenta='12.345.678-90',
        )
        assert resolver_tarjeta_por_cuenta(
            usuario=usuario, numero_cuenta='1234567890',
        ).pk == match.pk
        assert resolver_tarjeta_por_cuenta(
            usuario=usuario, numero_cuenta='xxxx7890',
        ).pk == match.pk
        assert resolver_tarjeta_por_cuenta(
            usuario=usuario, numero_cuenta='00009999',
        ) is None

    def test_ingest_transferencia_sugiere_debito(self, usuario, espacio_familiar, monkeypatch):
        from applications.finanzas.models import MetodoPago, MovimientoPendiente, Tarjeta
        from applications.finanzas.services.captura.mail_ingest import _procesar_mensajes

        MetodoPago.objects.get_or_create(tipo='DEBITO', defaults={'nombre': 'Débito'})
        tarjeta = Tarjeta.objects.create(
            usuario=usuario, nombre='Cuenta RUT', banco='BCI',
            tipo='DEBITO', numero_cuenta='123456789',
        )
        body = (
            'Transferencia realizada\n'
            'Monto $7.500\n'
            'Fecha 16/07/2026\n'
            'Destinatario: Pedro Soto\n'
            'Mensaje: Café\n'
            'Cuenta de origen: 123456789\n'
        )
        stats = _procesar_mensajes(
            usuario=usuario,
            messages=[{
                'id': 'msg-tef-1',
                'from_addr': 'alertas@bci.cl',
                'subject': 'Aviso de transferencia',
                'body': body,
            }],
            remitentes=['@bci.cl'],
            notificar=False,
            dry_run=False,
            mark_read=None,
            espacio=espacio_familiar,
        )
        assert stats.creados == 1
        pendiente = MovimientoPendiente.objects.get(comercio='Transferencia a Pedro Soto - Café')
        assert pendiente.metodo_pago_sugerido is not None
        assert pendiente.metodo_pago_sugerido.tipo == 'DEBITO'
        assert pendiente.tarjeta_sugerida_id == tarjeta.id
        assert (pendiente.payload_original or {}).get('es_transferencia') is True

    def test_flujo_telegram_sin_vinculo(self):
        reply = manejar_texto(canal='TELEGRAM', chat_id='999', texto='2 lucas café')
        assert 'vincul' in reply.text.lower()

    def test_flujo_telegram_vinculado(
        self, usuario, espacio_familiar, metodo_efectivo,
    ):
        usuario.telegram_chat_id = '111'
        usuario.telegram_vinculado = True
        usuario.save()
        # metodo_efectivo fixture ensures MetodoPago exists
        _ = metodo_efectivo
        reply = manejar_texto(canal='TELEGRAM', chat_id='111', texto='2 lucas café')
        assert 'borrador' in reply.text.lower() or 'ámbito' in reply.text.lower()
        assert MovimientoPendiente.objects.filter(usuario=usuario).exists()
        assert reply.buttons


@pytest.mark.django_db
class TestCapturaCorreoConfig:
    def test_get_sanea_conectado_sin_token(self, client, auth_header, usuario):
        from applications.finanzas.models import ConfiguracionCapturaCorreo

        ConfiguracionCapturaCorreo.objects.create(
            usuario=usuario,
            proveedor='GMAIL',
            email='yo@gmail.com',
            refresh_token_enc='',
            conectado=True,
        )
        res = client.get('/api/finanzas/captura/correo/', **auth_header)
        assert res.status_code == 200
        assert res.json()['conectado'] is False
        assert 'OAuth' in (res.json().get('ultimo_error') or '')

    def test_put_intervalo_bajo_minimo(self, client, auth_header, settings):
        settings.CAPTURA_EMAIL_INTERVALO_MIN_MINUTOS = 5
        res = client.put(
            '/api/finanzas/captura/correo/',
            data={'intervalo_minutos': 2, 'remitentes_banco': ['@bci.cl']},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 400

    def test_put_prefs(self, client, auth_header):
        res = client.put(
            '/api/finanzas/captura/correo/',
            data={
                'remitentes_banco': ['alertas@bci.cl', '@santander.cl'],
                'intervalo_minutos': 15,
                'notificaciones_activas': False,
            },
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 200
        body = res.json()
        assert body['notificaciones_activas'] is False
        assert 'alertas@bci.cl' in body['remitentes_banco']
        assert 'password' not in body

    def test_oauth_connect_gmail_url(self, client, auth_header, settings):
        settings.GOOGLE_MAIL_OAUTH_CLIENT_ID = 'cid'
        settings.GOOGLE_MAIL_OAUTH_CLIENT_SECRET = 'csec'
        res = client.post(
            '/api/finanzas/captura/correo/oauth/connect/',
            data={'proveedor': 'GMAIL'},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 200
        assert 'accounts.google.com' in res.json()['auth_url']

    def test_oauth_connect_sin_creds(self, client, auth_header, settings):
        settings.GOOGLE_MAIL_OAUTH_CLIENT_ID = ''
        settings.GOOGLE_MAIL_OAUTH_CLIENT_SECRET = ''
        settings.GOOGLE_DRIVE_OAUTH_CLIENT_ID = ''
        settings.GOOGLE_DRIVE_OAUTH_CLIENT_SECRET = ''
        res = client.post(
            '/api/finanzas/captura/correo/oauth/connect/',
            data={'proveedor': 'GMAIL'},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 500

    def test_desconectar(self, client, auth_header, usuario):
        from applications.espacios.drive_usuario import encrypt_token
        from applications.finanzas.models import ConfiguracionCapturaCorreo

        ConfiguracionCapturaCorreo.objects.create(
            usuario=usuario,
            proveedor='GMAIL',
            email='yo@gmail.com',
            refresh_token_enc=encrypt_token('rt'),
            conectado=True,
            remitentes_banco=['@bci.cl'],
        )
        res = client.post(
            '/api/finanzas/captura/correo/desconectar/',
            data={},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 200
        assert res.json()['conectado'] is False

    def test_sincronizar_sin_conexion(self, client, auth_header):
        res = client.post(
            '/api/finanzas/captura/correo/sincronizar/',
            data={},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 400

    def test_sincronizar_force(self, client, auth_header, usuario, monkeypatch):
        from applications.espacios.drive_usuario import encrypt_token
        from applications.finanzas.models import ConfiguracionCapturaCorreo
        from applications.finanzas.services.captura.mail_ingest import IngestStats

        ConfiguracionCapturaCorreo.objects.create(
            usuario=usuario,
            proveedor='GMAIL',
            email='yo@gmail.com',
            refresh_token_enc=encrypt_token('rt'),
            conectado=True,
            remitentes_banco=['@bci.cl'],
        )

        called = {}

        def fake_ingerir(config, *, dry_run=False, limit=50, force=False, espacio=None):
            called['force'] = force
            called['espacio'] = espacio
            return IngestStats(creados=2, skip_remitente=3)

        monkeypatch.setattr(
            'applications.finanzas.services.captura.mail_ingest.ingerir_config',
            fake_ingerir,
        )
        res = client.post(
            '/api/finanzas/captura/correo/sincronizar/',
            data={},
            content_type='application/json',
            **auth_header,
        )
        assert res.status_code == 200
        body = res.json()
        assert body['ok'] is True
        assert body['creados'] == 2
        assert called.get('force') is True
        assert called.get('espacio') is not None

    def test_ingest_usa_espacio_activo_no_familiar_por_defecto(
        self, usuario, espacio_familiar,
    ):
        """Pendientes deben crearse en el espacio pasado (activo UI), no forzar familiar."""
        from applications.espacios.services import crear_espacio_personal
        from applications.finanzas.models import MetodoPago, MovimientoPendiente
        from applications.finanzas.services.captura.mail_ingest import _procesar_mensajes

        MetodoPago.objects.get_or_create(tipo='DEBITO', defaults={'nombre': 'Débito'})
        personal = crear_espacio_personal(usuario)
        assert personal.pk != espacio_familiar.pk

        body = (
            'Compra por $1.000 en Cafe Test con tarjeta terminada en 1111 '
            'el 16/07/2026 a las 10:00 hrs.'
        )
        stats = _procesar_mensajes(
            usuario=usuario,
            messages=[{
                'id': 'msg-espacio-1',
                'from_addr': 'alertas@bci.cl',
                'subject': 'Alerta BCI',
                'body': body,
            }],
            remitentes=['@bci.cl'],
            notificar=False,
            dry_run=False,
            mark_read=None,
            espacio=personal,
        )
        assert stats.creados == 1
        pendiente = MovimientoPendiente.objects.get(comercio__icontains='Cafe')
        assert pendiente.espacio_id == personal.id
        assert not MovimientoPendiente.objects.filter(
            comercio__icontains='Cafe', espacio=espacio_familiar,
        ).exists()

    def test_ingest_duplicado_no_cuenta_como_creado(
        self, usuario, espacio_familiar, categoria_egreso, metodo_efectivo,
    ):
        from django.utils import timezone

        from applications.finanzas.models import Movimiento, MovimientoPendiente
        from applications.finanzas.services.captura.mail_ingest import _procesar_mensajes

        Movimiento.objects.create(
            usuario=usuario,
            espacio=espacio_familiar,
            tipo='EGRESO',
            monto='1500.00',
            fecha=timezone.localdate(),
            comentario='Cafe',
            categoria=categoria_egreso,
            metodo_pago=metodo_efectivo,
            ambito='PERSONAL',
        )
        body = (
            'Compra por $1.500 en Cafe Dup con tarjeta terminada en 2222 '
            f'el {timezone.localdate().strftime("%d/%m/%Y")} a las 11:00 hrs.'
        )
        stats = _procesar_mensajes(
            usuario=usuario,
            messages=[{
                'id': 'msg-dup-1',
                'from_addr': 'alertas@bci.cl',
                'subject': 'Alerta BCI',
                'body': body,
            }],
            remitentes=['@bci.cl'],
            notificar=False,
            dry_run=False,
            mark_read=None,
            espacio=espacio_familiar,
        )
        assert stats.creados == 0
        assert stats.duplicados == 1
        assert MovimientoPendiente.objects.filter(
            estado=MovimientoPendiente.ESTADO_DUPLICADO,
            comercio__icontains='Cafe Dup',
        ).exists()


@pytest.mark.django_db
class TestMailIngestHelpers:
    def test_from_calza_email_y_dominio(self):
        from applications.finanzas.services.captura.mail_ingest import from_calza_remitentes

        assert from_calza_remitentes('alertas@bci.cl', ['alertas@bci.cl'])
        assert from_calza_remitentes('foo@alertas.bci.cl', ['@bci.cl'])
        assert not from_calza_remitentes('spam@gmail.com', ['@bci.cl'])

    def test_debe_sincronizar_intervalo(self, usuario):
        from datetime import timedelta

        from django.utils import timezone

        from applications.finanzas.models import ConfiguracionCapturaCorreo
        from applications.finanzas.services.captura.mail_ingest import debe_sincronizar

        cfg = ConfiguracionCapturaCorreo.objects.create(
            usuario=usuario,
            email='a@b.cl',
            intervalo_minutos=15,
            ultimo_sync_at=timezone.now() - timedelta(minutes=5),
        )
        assert debe_sincronizar(cfg) is False
        cfg.ultimo_sync_at = timezone.now() - timedelta(minutes=20)
        assert debe_sincronizar(cfg) is True

    def test_ingerir_filtra_remitente_y_notif(
        self, usuario, espacio_familiar, monkeypatch,
    ):
        from applications.espacios.drive_usuario import encrypt_token
        from applications.finanzas.models import (
            ConfiguracionCapturaCorreo,
            NotificacionUsuario,
        )
        from applications.finanzas.services.captura import mail_ingest
        from applications.finanzas.services.captura import oauth_google_mail as gmail

        _ = espacio_familiar

        cfg = ConfiguracionCapturaCorreo.objects.create(
            usuario=usuario,
            proveedor='GMAIL',
            email='yo@gmail.com',
            refresh_token_enc=encrypt_token('rt'),
            conectado=True,
            remitentes_banco=['alertas@bci.cl'],
            notificaciones_activas=False,
            intervalo_minutos=5,
        )

        monkeypatch.setattr(gmail, 'refrescar_access_token', lambda _rt: 'access')
        monkeypatch.setattr(
            gmail,
            'listar_no_leidos',
            lambda _tok, limit=50: [
                {
                    'id': 'm1',
                    'from_addr': 'spam@gmail.com',
                    'subject': 'Hola',
                    'body': 'Compra por $1.000 en X',
                },
                {
                    'id': 'm2',
                    'from_addr': 'alertas@bci.cl',
                    'subject': 'Alerta BCI',
                    'body': (
                        'Compra por $8.990 en Falabella con tarjeta terminada en 1234'
                    ),
                },
            ],
        )
        marked = []
        monkeypatch.setattr(gmail, 'marcar_leido', lambda _t, mid: marked.append(mid))

        stats = mail_ingest.ingerir_config(cfg, force=True)
        assert stats is not None
        assert stats.skip_remitente >= 1
        assert stats.creados == 1
        assert MovimientoPendiente.objects.filter(usuario=usuario).count() == 1
        assert not NotificacionUsuario.objects.filter(
            usuario=usuario,
            tipo=NotificacionUsuario.TIPO_MOVIMIENTO_PENDIENTE,
        ).exists()
        assert 'm2' in marked
