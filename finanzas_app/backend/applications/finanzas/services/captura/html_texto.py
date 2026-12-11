"""
Conversión del cuerpo HTML de un correo bancario a texto plano para los parsers.

Los parsers trabajan por líneas: una fila «Comercio  UNIMARC» debe quedar en su
propia línea y con sus dos celdas juntas. Por eso:

- cada fila de tabla y cada bloque (p, div, li, h1…) termina en salto de línea;
- dentro de una celda «hoja» (sin tablas anidadas) los bloques se unen con
  espacio, para que `<td><div>Comercio</div></td><td><div>X</div></td>` quede
  como «Comercio X» en una sola línea;
- las entidades (&aacute;, &#243;, &nbsp;) se decodifican.

Antes las etiquetas se reemplazaban por espacios: un correo minificado quedaba
en una sola línea y los comercios con símbolos (DL*GOOGLE, CAFÉ) se perdían.
"""

from __future__ import annotations

import html as _html
import re

_BLOQUES = (
    r'(?:p|div|tr|table|tbody|thead|tfoot|li|ul|ol|h[1-6]|section|article|'
    r'header|footer|center|blockquote|pre)'
)

#: Celda sin tablas, filas ni celdas anidadas: es una celda de datos, no de
#: maquetación. Solo en estas se aplanan los bloques internos.
_CELDA_HOJA = re.compile(
    r'(<t[dh]\b[^>]*>)((?:(?!<t[dhr]\b|</t[dhr]\s*>|<table\b).)*?)(</t[dh]\s*>)',
    re.IGNORECASE | re.DOTALL,
)


def _aplanar_celda(m: re.Match) -> str:
    interior = re.sub(r'(?i)<br\s*/?>', ' ', m.group(2))
    interior = re.sub(rf'(?i)</?{_BLOQUES}\b[^>]*>', ' ', interior)
    return f'{m.group(1)}{interior}{m.group(3)}'


def html_a_texto(contenido: str) -> str:
    s = contenido or ''
    s = re.sub(r'(?s)<!--.*?-->', ' ', s)
    s = re.sub(r'(?is)<(script|style|head|title)\b.*?</\1\s*>', ' ', s)
    # En HTML un salto de línea dentro del texto vale como un espacio: los
    # saltos reales los dan las etiquetas. Sin esto, «Mensaje\n</td><td>X»
    # deja la etiqueta y su valor en líneas distintas.
    s = re.sub(r'[\r\n]+', ' ', s)
    s = _CELDA_HOJA.sub(_aplanar_celda, s)
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(rf'(?i)</?{_BLOQUES}\b[^>]*>', '\n', s)
    s = re.sub(r'(?i)</t[dh]\s*>', ' ', s)
    s = re.sub(r'<[^>]+>', ' ', s)
    s = _html.unescape(s)
    s = s.replace('\xa0', ' ').replace('\u200b', '').replace('\r', '\n')

    lineas: list[str] = []
    for linea in s.split('\n'):
        # Se conservan los huecos de 2+ espacios: separan los campos del
        # descriptor de la red de tarjetas (NOMBRE  CIUDAD  PAÍS).
        linea = re.sub(r'[\t\f\v]+', ' ', linea).strip()
        if linea:
            lineas.append(linea)
        elif lineas and lineas[-1] != '':
            lineas.append('')
    return '\n'.join(lineas).strip()
