# Lectura de correos bancarios en HTML: conversión a texto y extracción del comercio.
#
# Los tests de parsers en test_captura_pendientes.py usan cuerpos ya limpios, línea
# por línea. Los correos reales llegan en HTML minificado; estos tests cubren ese
# paso, que es donde los comercios quedaban en blanco o truncados.

import pytest

from applications.finanzas.services.captura.html_texto import html_a_texto
from applications.finanzas.services.captura.oauth_google_mail import _elegir_cuerpo
from applications.finanzas.services.captura.parsers import parse_email
from applications.finanzas.services.captura.parsers.comunes import limpiar_comercio

BCI_HTML = (
    '<html><body><table>'
    '<tr><td>Te informamos de una compra en comercio nacional con tu tarjeta de d&eacute;bito.</td></tr>'
    '<tr><td>N&uacute;mero tarjeta d&eacute;bito</td><td>****9803</td></tr>'
    '<tr><td>Monto</td><td>$5.990</td></tr>'
    '<tr><td>Fecha</td><td>15/07/2026</td></tr>'
    '<tr><td>Hora</td><td>13:47 horas</td></tr>'
    '<tr><td>Comercio</td><td>{comercio}</td></tr>'
    '</table><div>Si no quieres recibir notificaciones en tu correo electr&oacute;nico '
    'puedes modificar tus preferencias en Bci.cl</div></body></html>'
)


@pytest.mark.parametrize(
    'comercio_html, original, esperado',
    [
        ('ALINER LTDA', 'ALINER LTDA', 'Aliner'),
        ('DL*GOOGLE YOUTUBE', 'DL*GOOGLE YOUTUBE', 'Google YouTube'),
        ('CAF&Eacute; EL MOLINO', 'CAFÉ EL MOLINO', 'Café El Molino'),
        ('PAGO CON QR TIENDA', 'PAGO CON QR TIENDA', 'Pago con QR Tienda'),
        ('MERPAGO*JUMBO 4512', 'MERPAGO*JUMBO 4512', 'Jumbo'),
        ('RAILWAY +14157077675 US', 'RAILWAY +14157077675 US', 'Railway'),
    ],
)
def test_bci_html_minificado_conserva_comercio_completo(comercio_html, original, esperado):
    texto = html_a_texto(BCI_HTML.format(comercio=comercio_html))
    p = parse_email(
        subject='Notificación de uso de tu tarjeta de débito',
        body=texto,
        from_addr='contacto@bci.cl',
    )
    assert p is not None
    assert p.comercio == esperado
    assert ' '.join(p.comercio_original.split()) == original
    assert str(p.monto) == '5990.00'
    assert p.ultimos_4 == '9803'
    assert p.tipo_tarjeta == 'DEBITO'


def test_html_cada_fila_en_su_linea_y_entidades_decodificadas():
    texto = html_a_texto(BCI_HTML.format(comercio='ALINER LTDA'))
    lineas = [' '.join(l.split()) for l in texto.split('\n') if l]
    assert 'Comercio ALINER LTDA' in lineas
    assert 'Número tarjeta débito ****9803' in lineas
    assert '&' not in texto


def test_html_celdas_con_div_anidado_quedan_en_una_linea():
    html = (
        '<table><tr><td><table>'
        '<tr><td><div>Monto</div></td><td><div><b>$12.990</b></div></td></tr>'
        '<tr><td><div>Comercio</div></td><td><div>SQ *CAF&Eacute; EL MOLINO</div></td></tr>'
        '</table></td></tr></table>'
    )
    lineas = [' '.join(l.split()) for l in html_a_texto(html).split('\n') if l]
    assert lineas == ['Monto $12.990', 'Comercio SQ *CAFÉ EL MOLINO']


def test_html_ignora_estilos_scripts_y_comentarios():
    html = (
        '<head><style>.x{color:red}</style></head><!-- tracking -->'
        '<script>var a=1;</script><p>Monto&nbsp;$1.000</p>'
    )
    assert ' '.join(html_a_texto(html).split()) == 'Monto $1.000'


def test_bancoestado_prosa_html_no_corta_en_el():
    html = (
        '<p>Estimado cliente:</p><p>Se ha realizado compra por $&nbsp;5.500 en '
        'CAFE EL MOLINO SPA RANCAGUA CL asociado a su tarjeta de D&eacute;bito terminada '
        'en **** 2569 el d&iacute;a 10/12/2026 a las 14:32 hrs.</p>'
    )
    p = parse_email(
        subject='Notificación de compra',
        body=html_a_texto(html),
        from_addr='notificaciones@correo.bancoestado.cl',
    )
    assert p is not None
    assert p.comercio == 'Cafe El Molino'
    assert p.ultimos_4 == '2569'


@pytest.mark.parametrize(
    'crudo, esperado',
    [
        ('PAGO CON QR TIENDA', 'PAGO CON QR TIENDA'),
        ('CAFE EL MOLINO', 'CAFE EL MOLINO'),
        ('Falabella con tarjeta terminada en 1234', 'Falabella'),
        ('Falabella con tu tarjeta de crédito', 'Falabella'),
        ('Unimarc el 10/07/2026 a las 18:45', 'Unimarc'),
        ('Unimarc el día 10/07/2026', 'Unimarc'),
        ('Lider por $12.990', 'Lider'),
        ('Lider a las 18:45 hrs', 'Lider'),
        ('JUMBO monto $5.000', 'JUMBO'),
        ('CAF&Eacute; TORRES', 'CAFÉ TORRES'),
    ],
)
def test_limpiar_comercio_corta_solo_la_cola_de_la_frase(crudo, esperado):
    assert limpiar_comercio(crudo) == esperado


def test_elegir_cuerpo_prefiere_html_si_el_texto_plano_no_trae_monto():
    plano = 'Para ver este correo, habilita la visualización HTML.'
    html_txt = 'Monto $5.990\nComercio ALINER LTDA'
    assert _elegir_cuerpo(plano, html_txt) == html_txt


def test_elegir_cuerpo_prefiere_texto_plano_si_trae_monto():
    plano = 'Monto $5.990\nComercio ALINER LTDA'
    assert _elegir_cuerpo(plano, 'Monto $5.990 Comercio X') == plano


# ── Casos con la estructura real de los correos (datos inventados) ───────────
#
# Calcados de correos reales de BCI y BancoEstado: misma maquetación, mismos
# saltos de línea dentro de las celdas y mismo relleno de espacios en el
# descriptor de la red. Los nombres y números son ficticios.

BCI_TARJETA_REAL = (
    '<table><tbody class="texto-mbl">'
    '<tr>\n  <td class="d-block" style="text-align: right;">\n    N&uacute;mero tarjeta cr&eacute;dito</td>\n'
    '  <td class="d-block">****1111</td>\n</tr>'
    '<tr>\n  <td class="d-block">\n    Monto</td>\n  <td class="d-block">\n    {monto}</td>\n</tr>'
    '<tr>\n  <td class="d-block">Fecha\n  </td>\n  <td class="d-block">\n    09/12/2026\n  </td>\n</tr>'
    '<tr>\n  <td class="d-block">\n    Hora </td>\n  <td class="d-block">\n    19:43 horas\n  </td>\n</tr>'
    '<tr>\n  <td class="d-block">Comercio\n  </td>\n  <td class="d-block">\n    {comercio}\n  </td>\n</tr>'
    '</tbody></table>'
    '<table><tr><td>Si no quieres recibir notificaciones en tu correo electr&oacute;nico '
    'puedes modificar tus preferencias en <b>Bci.cl</b></td></tr></table>'
)


@pytest.mark.parametrize(
    'descriptor, monto, esperado',
    [
        ('PAYU   *UBER EATS     SANTIAGO        CL', '$47.062', 'Uber Eats'),
        ('RAILWAY               +14157077675    US', 'USD 5,00', 'Railway'),
        ('MERPAGO*TIENDAXYZ', '$10.385', 'Tiendaxyz'),
        ('NIU SUSHI MACHAL', '$14.630', 'Niu Sushi Machal'),
        ('FLIXBUS', '$6.598', 'FlixBus'),
    ],
)
def test_bci_tarjeta_estructura_real(descriptor, monto, esperado):
    p = parse_email(
        subject='Notificación de uso de tu tarjeta de crédito',
        body=html_a_texto(BCI_TARJETA_REAL.format(comercio=descriptor, monto=monto)),
        from_addr='contacto@bci.cl',
    )
    assert p is not None
    assert p.comercio == esperado
    assert p.ultimos_4 == '1111'
    assert p.hora is not None and (p.hora.hour, p.hora.minute) == (19, 43)


BCI_TEF_REAL = (
    '<p>Realizaste una <b>transferencia de fondos</b> desde tu cuenta N&deg; <b>12345678</b></p>'
    '<table><tbody>'
    '<tr><td class="d-block">\n\t\t\tMonto transferido</td><td class="d-block">$340.000</td></tr>'
    '<tr><td class="d-block">\n\t\t\tNombre del destinatario</td><td class="d-block">{dest}</td></tr>'
    '<tr><td class="d-block">Banco de destino\n\n\t\t\t</td><td class="d-block">Banco Santander / Banefe</td></tr>'
    '<tr><td class="d-block">Cuenta de destino\n\n\t\t\t</td><td class="d-block">99998888</td></tr>'
    '<tr><td class="d-block">\n\t\t\tFecha de abono\n\t\t\t</td><td class="d-block">04/12/2026</td></tr>'
    '<tr><td class="d-block">Mensaje\n\n\t\t\t</td><td class="d-block">{msg}</td></tr>'
    '<tr><td class="d-block">\n\t\t\tN&uacute;mero de comprobante\n\t\t\t</td><td class="d-block">1270000000</td></tr>'
    '</tbody></table>'
)


@pytest.mark.parametrize(
    'dest, msg, esperado',
    [
        ('Colegio Ejemplo Spa', 'Diciembre 2026 Ana Pérez', 'Transferencia a Colegio Ejemplo - Diciembre 2026 Ana Pérez'),
        ('Kupo', 'Floid 4a577d7daa0a4b23ad317b1844c2d596 ID', 'Transferencia a Kupo - Floid'),
        ('Pedro Soto', 'Sin mensaje', 'Transferencia a Pedro Soto'),
    ],
)
def test_bci_transferencia_estructura_real_conserva_mensaje(dest, msg, esperado):
    p = parse_email(
        subject='Aviso de Transferencia de Fondos.',
        body=html_a_texto(BCI_TEF_REAL.format(dest=dest, msg=msg)),
        from_addr='transferencias@bci.cl',
    )
    assert p is not None
    assert p.es_transferencia is True
    assert p.comercio == esperado
    assert p.numero_cuenta == '12345678'
    assert str(p.monto) == '340000.00'


BANCOESTADO_COMPRA_REAL = (
    '<table><tr><td><br><p> \nJUAN PEREZ\n<br><br>\n'
    'Se ha realizado compra e-commerce por $\n5.500\n en \n'
    '{descriptor}\n'
    'asociado a su tarjeta de D&eacute;bito terminada en **** 2222\n el d&iacute;a \n05/12/2026\n'
    ' a las \n07:08\nhrs.\n</p></td></tr></table>'
)


@pytest.mark.parametrize(
    'descriptor, esperado',
    [
        ('GOOGLE PLAY YOUTUBE CL GOLAS CONDES   CL', 'Google Play YouTube'),
        ('RED FLORAL SPA           SANTIAGO     CL', 'Red Floral'),
    ],
)
def test_bancoestado_descriptor_de_red(descriptor, esperado):
    p = parse_email(
        subject='Notificación de compra - BancoEstado',
        body=html_a_texto(BANCOESTADO_COMPRA_REAL.format(descriptor=descriptor)),
        from_addr='notificaciones@correo.bancoestado.cl',
    )
    assert p is not None
    assert p.comercio == esperado
    assert p.ultimos_4 == '2222'
    assert str(p.monto) == '5500.00'


def test_bancoestado_cobro_pasaje_qr():
    html = (
        '<td><span>Se ha realizado un cobro por $815 en tu cuenta terminada en ****3333, '
        'asociada a los viajes pagados con Pasaje QR de tu Aplicaci&oacute;n BancoEstado. '
        '<br>Recuerda que los viajes y sus cargos son instruidos por el Sistema RED.</span></td>'
    )
    p = parse_email(
        subject='Notificación de cobro pasaje – BancoEstado',
        body=html_a_texto(html),
        from_addr='notificaciones@correo.bancoestado.cl',
    )
    assert p is not None
    assert p.comercio == 'Pasaje QR'
    assert str(p.monto) == '815.00'
    assert p.tipo_tarjeta == 'DEBITO'
    assert p.fecha is None  # la fecha sale de la recepción del correo (mail_ingest)


@pytest.mark.parametrize(
    'crudo, esperado',
    [
        ('DL*GOOGLE YOUTUBE SANTIAGO CL', 'Google YouTube'),
        ('UNIMARC RANCAGUA', 'Unimarc Rancagua'),
        ('KFC MALL PLAZA', 'KFC Mall Plaza'),
        ('Comercial Pérez', 'Comercial Pérez'),
    ],
)
def test_embellecer_comercio(crudo, esperado):
    from applications.finanzas.services.captura.parsers.comunes import embellecer_comercio

    assert embellecer_comercio(crudo) == esperado


@pytest.mark.django_db
def test_ingest_usa_fecha_y_hora_de_recepcion_si_el_correo_no_las_trae(usuario, espacio_familiar):
    from datetime import date

    from applications.finanzas.models import MetodoPago, MovimientoPendiente
    from applications.finanzas.services.captura.mail_ingest import _procesar_mensajes

    MetodoPago.objects.get_or_create(tipo='DEBITO', defaults={'nombre': 'Débito'})
    html = (
        '<td>Se ha realizado un cobro por $815 en tu cuenta terminada en ****3333, '
        'asociada a los viajes pagados con Pasaje QR de tu Aplicaci&oacute;n BancoEstado.</td>'
    )
    stats = _procesar_mensajes(
        usuario=usuario,
        messages=[{
            'id': 'msg-qr-1',
            'from_addr': 'notificaciones@correo.bancoestado.cl',
            'subject': 'Notificación de cobro pasaje – BancoEstado',
            'body': html_a_texto(html),
            # 06:40 UTC = 03:40 en Santiago (verano, UTC-3)
            'recibido': '2026-12-10T06:40:36Z',
        }],
        remitentes=['@correo.bancoestado.cl'],
        notificar=False,
        dry_run=False,
        mark_read=None,
        espacio=espacio_familiar,
    )
    assert stats.creados == 1
    p = MovimientoPendiente.objects.get(comercio='Pasaje QR')
    assert p.fecha == date(2026, 12, 10)
    assert p.payload_original['hora'] == '03:40'
    assert p.payload_original['hora_desde_recepcion'] is True
    assert p.metodo_pago_sugerido.tipo == 'DEBITO'
