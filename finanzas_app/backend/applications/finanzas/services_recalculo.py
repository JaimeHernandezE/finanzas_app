"""
Recálculo incremental de snapshots mensuales (efectivo personal y liquidación común).
"""

from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN
from typing import Iterable

from dateutil.relativedelta import relativedelta
from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, Min, OuterRef, Sum
from django.utils import timezone

from .models import (
    CATEGORIA_INGRESO_DECLARADO_FONDO_COMUN,
    Cuota,
    CuentaPersonal,
    IngresoComun,
    LiquidacionComunMensualSnapshot,
    Movimiento,
    ResumenHistoricoMesSnapshot,
    SaldoMensualSnapshot,
)
from .tenant_helpers import calcular_esperado_prorrateo, miembros_prorrateo, resolver_espacio_id


def _tiene_miembros_espacio(espacio_id: int) -> bool:
    from applications.espacios.models import PertenenciaEspacio

    return PertenenciaEspacio.objects.filter(espacio_id=espacio_id).exists()


def _usuarios_en_espacio(espacio_id: int):
    from applications.espacios.models import PertenenciaEspacio

    User = get_user_model()
    ids = PertenenciaEspacio.objects.filter(espacio_id=espacio_id).values_list(
        'usuario_id', flat=True
    )
    return User.objects.filter(pk__in=ids)


def primer_dia_mes(d: date | str) -> date:
    if isinstance(d, str):
        d = datetime.strptime(d[:10], '%Y-%m-%d').date()
    return date(d.year, d.month, 1)


def _calcular_mes_base_cuotas(fecha_gasto: date, dia_facturacion: int | None) -> date:
    if not dia_facturacion:
        return date(fecha_gasto.year, fecha_gasto.month, 1)
    if fecha_gasto.day <= dia_facturacion:
        return date(fecha_gasto.year, fecha_gasto.month, 1)
    siguiente = date(fecha_gasto.year, fecha_gasto.month, 1) + relativedelta(months=1)
    return date(siguiente.year, siguiente.month, 1)


def _plan_cuotas_esperado(mov: Movimiento) -> list[dict]:
    n = mov.num_cuotas or 0
    if n <= 0:
        return []

    monto_base = Decimal(str(mov.monto))
    if mov.monto_cuota:
        monto_cuota = Decimal(str(mov.monto_cuota))
    else:
        monto_cuota = (monto_base / n).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    diferencia = monto_base - (monto_cuota * n)

    dia_facturacion = mov.tarjeta.dia_facturacion if mov.tarjeta else None
    mes_base = _calcular_mes_base_cuotas(mov.fecha, dia_facturacion)
    plan = []
    for i in range(n):
        plan.append({
            'numero': i + 1,
            'monto': monto_cuota + (diferencia if i == 0 else Decimal('0.00')),
            'mes_facturacion': mes_base + relativedelta(months=i),
        })
    return plan


def reparar_cuotas_credito_familia(espacio_id: int) -> dict:
    """
    Repara cuotas de movimientos CREDITO preservando historia de pagos:
    - Actualiza monto y, si incluir=True, mes_facturacion de cuotas no pagadas.
    - Crea cuotas faltantes.
    - Elimina cuotas sobrantes no pagadas.
    - Nunca modifica ni elimina cuotas con estado PAGADO.
    """
    stats = {
        'movimientos_credito': 0,
        'cuotas_creadas': 0,
        'cuotas_actualizadas': 0,
        'cuotas_eliminadas': 0,
        'cuotas_pagadas_omitidas': 0,
    }

    movimientos = (
        Movimiento.objects.filter(espacio_id=espacio_id, metodo_pago__tipo='CREDITO')
        .select_related('tarjeta')
        .order_by('id')
    )
    stats['movimientos_credito'] = movimientos.count()

    for mov in movimientos:
        esperadas = _plan_cuotas_esperado(mov)
        existentes = list(Cuota.objects.filter(movimiento=mov).order_by('numero', 'id'))

        existentes_por_num: dict[int, list[Cuota]] = {}
        for c in existentes:
            existentes_por_num.setdefault(c.numero, []).append(c)

        numeros_esperados = {e['numero'] for e in esperadas}
        pagadas = [c for c in existentes if c.estado == 'PAGADO']
        stats['cuotas_pagadas_omitidas'] += len(pagadas)

        for e in esperadas:
            num = e['numero']
            candidatos = existentes_por_num.get(num, [])
            base = candidatos[0] if candidatos else None

            if base is None:
                Cuota.objects.create(
                    movimiento=mov,
                    numero=num,
                    monto=e['monto'],
                    mes_facturacion=e['mes_facturacion'],
                    estado='PENDIENTE',
                    incluir=True,
                )
                stats['cuotas_creadas'] += 1
                continue

            if base.estado != 'PAGADO':
                cambios = []
                if base.monto != e['monto']:
                    base.monto = e['monto']
                    cambios.append('monto')
                # Si fue excluida manualmente, se respeta su desplazamiento de mes.
                if base.incluir and base.mes_facturacion != e['mes_facturacion']:
                    base.mes_facturacion = e['mes_facturacion']
                    cambios.append('mes_facturacion')
                if cambios:
                    base.save(update_fields=cambios)
                    stats['cuotas_actualizadas'] += 1

            duplicadas = candidatos[1:] if len(candidatos) > 1 else []
            for dup in duplicadas:
                if dup.estado == 'PAGADO':
                    stats['cuotas_pagadas_omitidas'] += 1
                    continue
                dup.delete()
                stats['cuotas_eliminadas'] += 1

        for c in existentes:
            if c.numero in numeros_esperados:
                continue
            if c.estado == 'PAGADO':
                stats['cuotas_pagadas_omitidas'] += 1
                continue
            c.delete()
            stats['cuotas_eliminadas'] += 1

    return stats


def ultimo_mes_cerrado(hoy: date | None = None) -> date:
    """Primer día del último mes calendario cerrado (excluye el mes en curso)."""
    if hoy is None:
        hoy = timezone.localdate()
    return primer_dia_mes(hoy) - relativedelta(months=1)


def mes_esta_cerrado(mes: date, hoy: date | None = None) -> bool:
    """True si el mes calendario ya terminó (es anterior al mes en curso)."""
    if hoy is None:
        hoy = timezone.localdate()
    return primer_dia_mes(mes) < primer_dia_mes(hoy)


def _snapshot_calculado_con_mes_abierto(calculado_at, mes: date) -> bool:
    """
    True si el snapshot se calculó antes de que terminara su mes: todavía puede incluir
    proyecciones (cuotas de crédito pendientes) que no corresponden al cierre real.
    """
    if calculado_at is None:
        return True
    fin_mes = primer_dia_mes(mes) + relativedelta(months=1)
    return timezone.localtime(calculado_at).date() < fin_mes


def meses_desde_hasta(inicio: date, fin: date) -> list[date]:
    """Lista de primeros días de mes desde inicio hasta fin (inclusive)."""
    cur = primer_dia_mes(inicio)
    fin_m = primer_dia_mes(fin)
    out: list[date] = []
    while cur <= fin_m:
        out.append(cur)
        cur = cur + relativedelta(months=1)
    return out


def miembros_para_prorrateo_fondo_comun(espacio_id: int, mes_pd: date) -> list:
    """
    Miembros que participan en el prorrateo de gastos comunes para ese mes calendario.
    Delega en miembros_activos_espacio (pertenencias al espacio familiar).
    """
    from applications.espacios.models import Espacio
    from applications.espacios.services import miembros_activos_espacio

    espacio = Espacio.objects.filter(pk=espacio_id).first()
    if espacio is None:
        return []
    return miembros_activos_espacio(espacio, mes_pd)


def get_recalculo_estado(espacio_id: int) -> dict:
    return {
        'pendiente': False,
        'dirty_from': None,
    }


def _efectivo_neto_personal_qs(qs):
    """
    Ámbito PERSONAL (efectivo/débito, sin crédito):
    - Ingresos: no incluye sueldos/ingresos declarados al fondo común (Movimiento vinculado a IngresoComun).
    - Egresos: solo gastos corrientes de la cuenta (excluye categorías marcadas como inversión/patrimonio).
    Retorna (efectivo_neto, n_movimientos, ingresos_sum, egresos_sum); egresos como suma positiva.
    """
    base = qs.exclude(metodo_pago__tipo='CREDITO')
    ing_qs = (
        base.filter(tipo='INGRESO')
        .annotate(
            _tiene_ingreso_comun=Exists(
                IngresoComun.objects.filter(movimiento_id=OuterRef('pk'))
            )
        )
        .filter(_tiene_ingreso_comun=False)
        .exclude(categoria__nombre=CATEGORIA_INGRESO_DECLARADO_FONDO_COMUN)
    )
    egr_qs = base.filter(tipo='EGRESO').exclude(categoria__es_inversion=True)
    ing_agg = ing_qs.aggregate(t=Sum('monto'), n=Count('id'))
    egr_agg = egr_qs.aggregate(t=Sum('monto'), n=Count('id'))
    ingresos = ing_agg['t'] if ing_agg['t'] is not None else Decimal('0')
    egresos = egr_agg['t'] if egr_agg['t'] is not None else Decimal('0')
    n = int(ing_agg['n'] or 0) + int(egr_agg['n'] or 0)
    return ingresos - egresos, n, ingresos, egresos


def _ingresos_efectivo_debito_incluyendo_declarado(qs):
    """Ingresos EF/TD incluyendo el sueldo declarado al fondo común."""
    t = (
        qs.exclude(metodo_pago__tipo='CREDITO')
        .filter(tipo='INGRESO')
        .aggregate(t=Sum('monto'))['t']
    )
    return t if t is not None else Decimal('0')


def _meses_con_actividad_espacio(espacio_id: int, desde: date, hasta: date) -> list[date]:
    """Meses (día 1) con movimientos, ingresos comunes o cuotas facturadas en el rango."""
    desde = primer_dia_mes(desde)
    hasta = primer_dia_mes(hasta)
    if desde > hasta:
        return []
    fin_rango = hasta + relativedelta(months=1)
    meses: set[date] = set()
    for d in (
        Movimiento.objects.filter(
            espacio_id=espacio_id,
            fecha__gte=desde,
            fecha__lt=fin_rango,
        )
        .dates('fecha', 'month')
    ):
        meses.add(primer_dia_mes(d))
    for d in (
        IngresoComun.objects.filter(
            espacio_id=espacio_id,
            mes__gte=desde,
            mes__lte=hasta,
        )
        .dates('mes', 'month')
    ):
        meses.add(primer_dia_mes(d))
    for d in (
        Cuota.objects.filter(
            movimiento__espacio_id=espacio_id,
            mes_facturacion__gte=desde,
            mes_facturacion__lt=fin_rango,
        )
        .dates('mes_facturacion', 'month')
    ):
        meses.add(primer_dia_mes(d))
    return sorted(m for m in meses if desde <= m <= hasta)


def recalcular_mes_liquidacion_comun(espacio_id: int, mes_primer_dia: date) -> None:
    LiquidacionComunMensualSnapshot.objects.filter(
        espacio_id=espacio_id,
        mes=mes_primer_dia,
    ).delete()

    ingresos_qs = (
        IngresoComun.objects.filter(
            espacio_id=espacio_id,
            mes__month=mes_primer_dia.month,
            mes__year=mes_primer_dia.year,
        )
        .values('usuario_id')
        .annotate(total=Sum('monto'), cnt=Count('id'))
    )
    for row in ingresos_qs:
        LiquidacionComunMensualSnapshot.objects.create(
            espacio_id=espacio_id,
            mes=mes_primer_dia,
            usuario_id=row['usuario_id'],
            tipo_linea='INGRESO_COMUN',
            total=row['total'] or Decimal('0'),
            items_contados=row['cnt'],
        )

    gastos_qs = (
        Movimiento.objects.filter(
            espacio_id=espacio_id,
            ambito='COMUN',
            tipo='EGRESO',
            fecha__month=mes_primer_dia.month,
            fecha__year=mes_primer_dia.year,
            oculto=False,
        )
        .exclude(metodo_pago__tipo='CREDITO')
        .values('usuario_id')
        .annotate(total=Sum('monto'), cnt=Count('id'))
    )
    # Mes cerrado: se liquida solo con el gasto real (efectivo/débito). Las cuotas de crédito
    # entran como gasto real del mes en que se pagan (pagar tarjeta crea el egreso), así que
    # sumarlas también aquí las contaría dos veces. En el mes en curso se suman como proyección.
    if mes_esta_cerrado(mes_primer_dia):
        cuotas_comunes_pendientes_qs = []
    else:
        cuotas_comunes_pendientes_qs = (
            Cuota.objects.filter(
                movimiento__espacio_id=espacio_id,
                movimiento__ambito='COMUN',
                movimiento__tipo='EGRESO',
                movimiento__oculto=False,
                movimiento__metodo_pago__tipo='CREDITO',
                incluir=True,
                mes_facturacion__month=mes_primer_dia.month,
                mes_facturacion__year=mes_primer_dia.year,
                estado='PENDIENTE',
            )
            .values('movimiento__usuario_id')
            .annotate(total=Sum('monto'), cnt=Count('id'))
        )

    gastos_por_usuario: dict[int, dict[str, Decimal | int]] = {}
    for row in gastos_qs:
        uid = row['usuario_id']
        gastos_por_usuario[uid] = {
            'total': row['total'] or Decimal('0'),
            'cnt': row['cnt'] or 0,
        }
    for row in cuotas_comunes_pendientes_qs:
        uid = row['movimiento__usuario_id']
        previo = gastos_por_usuario.get(uid, {'total': Decimal('0'), 'cnt': 0})
        gastos_por_usuario[uid] = {
            'total': (previo['total'] or Decimal('0')) + (row['total'] or Decimal('0')),
            'cnt': int(previo['cnt']) + int(row['cnt'] or 0),
        }
    for usuario_id, data in gastos_por_usuario.items():
        LiquidacionComunMensualSnapshot.objects.create(
            espacio_id=espacio_id,
            mes=mes_primer_dia,
            usuario_id=usuario_id,
            tipo_linea='GASTO_COMUN_NO_CREDITO',
            total=data['total'] or Decimal('0'),
            items_contados=int(data['cnt']),
        )


def recalcular_mes_saldos_personales_usuario(
    espacio_id: int, usuario_id: int, mes_primer_dia: date
) -> None:
    """Snapshots SaldoMensualSnapshot para un usuario y mes (ámbito PERSONAL)."""
    SaldoMensualSnapshot.objects.filter(
        espacio_id=espacio_id, usuario_id=usuario_id, mes=mes_primer_dia
    ).delete()

    base = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario_id,
        ambito='PERSONAL',
        oculto=False,
        fecha__month=mes_primer_dia.month,
        fecha__year=mes_primer_dia.year,
    )
    if not base.exists():
        return

    cuenta_ids = list(base.values_list('cuenta_id', flat=True).distinct())
    for cid in cuenta_ids:
        if cid is None:
            sub = base.filter(cuenta_id__isnull=True)
            ck = 0
        else:
            sub = base.filter(cuenta_id=cid)
            ck = int(cid)
        efectivo, cnt, ing, egr = _efectivo_neto_personal_qs(sub)
        SaldoMensualSnapshot.objects.update_or_create(
            espacio_id=espacio_id,
            usuario_id=usuario_id,
            mes=mes_primer_dia,
            cuenta_id=ck,
            defaults={
                'ingresos_efectivo': ing,
                'egresos_efectivo': egr,
                'efectivo_neto': efectivo,
                'movimientos_contados': cnt,
            },
        )


def recalcular_mes_saldos_personales_familia(espacio_id: int, mes_primer_dia: date) -> None:
    SaldoMensualSnapshot.objects.filter(espacio_id=espacio_id, mes=mes_primer_dia).delete()

    for usuario in _usuarios_en_espacio(espacio_id):
        recalcular_mes_saldos_personales_usuario(espacio_id, usuario.pk, mes_primer_dia)


def _primer_mes_movimiento_personal_usuario(espacio_id: int, usuario_id: int) -> date | None:
    m = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario_id,
        ambito='PERSONAL',
    ).aggregate(m=Min('fecha'))['m']
    return primer_dia_mes(m) if m else None


def backfill_saldos_personales_usuario(usuario_id: int, espacio_id: int) -> int:
    """
    Recalcula SaldoMensualSnapshot del usuario desde el primer mes con movimientos PERSONAL
    hasta el mes calendario actual (inclusive).
    """
    primero = _primer_mes_movimiento_personal_usuario(espacio_id, usuario_id)
    if not primero:
        return 0
    hoy = timezone.localdate()
    fin = primer_dia_mes(hoy)
    n = 0
    for mes_pd in meses_desde_hasta(primero, fin):
        recalcular_mes_saldos_personales_usuario(espacio_id, usuario_id, mes_pd)
        n += 1
    return n


def recalcular_familia_desde(espacio_id: int, mes_inicio: date) -> int:
    """
    Recalcula snapshots desde mes_inicio (inclusive) hasta el mes actual.
    Solo procesa meses con actividad (movimientos, ingresos o cuotas).
    Retorna cantidad de meses recalculados.
    """
    mes_inicio = primer_dia_mes(mes_inicio)
    hoy = timezone.localdate()
    fin = primer_dia_mes(hoy)
    n = 0
    for mes in _meses_con_actividad_espacio(espacio_id, mes_inicio, fin):
        recalcular_mes_liquidacion_comun(espacio_id, mes)
        recalcular_mes_saldos_personales_familia(espacio_id, mes)
        n += 1
    return n


def recalcular_familia_meses(espacio_id: int, meses: Iterable[date]) -> None:
    """Recalcula snapshots solo para los meses especificados."""
    meses_norm = sorted({primer_dia_mes(m) for m in meses})
    for mes in meses_norm:
        recalcular_mes_liquidacion_comun(espacio_id, mes)
        recalcular_mes_saldos_personales_familia(espacio_id, mes)


def dispatch_recalculo_tras_cambio(espacio_id: int, mes_afectado: date) -> None:
    """Tras crear/editar/borrar datos: recalcula snapshots del mes afectado."""
    recalcular_familia_meses(espacio_id, [mes_afectado])


def meses_afectados_por_movimiento(
    anterior: Movimiento | None, nuevo: Movimiento | None
) -> set[date]:
    meses: set[date] = set()
    if anterior is not None:
        meses.add(primer_dia_mes(anterior.fecha))
    if nuevo is not None:
        meses.add(primer_dia_mes(nuevo.fecha))
    return meses


def meses_afectados_por_ingreso_comun(
    anterior: IngresoComun | None, nuevo: IngresoComun | None
) -> set[date]:
    meses: set[date] = set()
    if anterior is not None:
        meses.add(primer_dia_mes(anterior.mes))
    if nuevo is not None:
        meses.add(primer_dia_mes(nuevo.mes))
    return meses


def dispatch_recalculo_multiples_meses(
    espacio_id: int,
    meses: set[date],
    *,
    refrescar_resumen_compensacion: bool = False,
) -> None:
    """Recalcula snapshots de los meses indicados; opcionalmente refresca resumen de compensación."""
    if not meses:
        return
    meses_norm = sorted({primer_dia_mes(m) for m in meses})
    recalcular_familia_meses(espacio_id, meses_norm)
    if not refrescar_resumen_compensacion:
        return
    from .recalculo_context import get_recalculo_context

    ctx = get_recalculo_context()
    suprimir = bool(ctx and ctx.suprimir_notificaciones)
    for mes in meses_norm:
        refrescar_resumen_historico_mes(
            espacio_id,
            mes,
            registrar_cambios=not suprimir,
        )


def procesar_recalculos_pendientes(limit_familias: int | None = None) -> int:
    """Compatibilidad: ya no existe cola diferida, no hay trabajo pendiente."""
    _ = limit_familias
    return 0


def nombre_usuario_liquidacion(usuario) -> str:
    """Nombre completo para API de liquidación (coherente con el resto de la app)."""
    if usuario is None:
        return ''
    return (usuario.get_full_name() or usuario.username or str(usuario.pk)).strip()


def nombre_para_liquidacion_valores(
    first_name: str | None, last_name: str | None, username: str | None
) -> str:
    """Construye el mismo criterio que get_full_name cuando solo hay columnas en values()."""
    full = f'{(first_name or "").strip()} {(last_name or "").strip()}'.strip()
    return full or (username or '').strip() or ''


def liquidacion_datos_desde_snapshot_o_query(espacio_id: int, mes: int, anio: int):
    """
    Retorna (ingresos_list, gastos_list) como listas de dicts compatibles con la vista liquidacion,
    o None si no hay snapshots y debe usarse query directa.
    """
    mes_pd = date(anio, mes, 1)
    qs = LiquidacionComunMensualSnapshot.objects.filter(
        espacio_id=espacio_id,
        mes=mes_pd,
    ).select_related('usuario')
    if not qs.exists():
        return None
    if mes_esta_cerrado(mes_pd):
        min_calc = qs.aggregate(m=Min('calculado_at'))['m']
        if _snapshot_calculado_con_mes_abierto(min_calc, mes_pd):
            recalcular_mes_liquidacion_comun(espacio_id, mes_pd)
            qs = LiquidacionComunMensualSnapshot.objects.filter(
                espacio_id=espacio_id,
                mes=mes_pd,
            ).select_related('usuario')
            if not qs.exists():
                return None

    ingresos = []
    gastos = []
    for row in qs:
        nombre = nombre_usuario_liquidacion(row.usuario)
        if row.tipo_linea == 'INGRESO_COMUN':
            ingresos.append(
                {
                    'usuario_id': row.usuario_id,
                    'nombre': nombre,
                    'total': str(row.total),
                }
            )
        else:
            gastos.append(
                {
                    'usuario_id': row.usuario_id,
                    'nombre': nombre,
                    'total': str(row.total),
                }
            )
    return ingresos, gastos


def efectivo_por_cuenta_live(usuario, espacio_id: int, mes: int, anio: int):
    """Calcula efectivo neto por cuenta sin persistir snapshot (fallback)."""
    from .models import CuentaPersonal

    base = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario.pk,
        ambito='PERSONAL',
        oculto=False,
        fecha__month=mes,
        fecha__year=anio,
    )
    if not base.exists():
        return []

    out = []
    for cid in base.values_list('cuenta_id', flat=True).distinct():
        if cid is None:
            sub = base.filter(cuenta_id__isnull=True)
            ck = 0
            nombre = 'Sin cuenta'
        else:
            sub = base.filter(cuenta_id=cid)
            ck = int(cid)
            c = CuentaPersonal.objects.filter(pk=cid, usuario=usuario).first()
            nombre = c.nombre if c else 'Cuenta'
        efectivo, _cnt, ing, egr = _efectivo_neto_personal_qs(sub)
        out.append(
            {
                'cuenta_id': ck,
                'nombre': nombre,
                'efectivo': str(efectivo),
                'ingresos': str(ing),
                'egresos': str(egr),
            }
        )
    return sorted(out, key=lambda x: x['cuenta_id'])


def _primer_mes_datos_familia(espacio_id: int) -> date | None:
    m1 = Movimiento.objects.filter(espacio_id=espacio_id).aggregate(m=Min('fecha'))['m']
    m2 = IngresoComun.objects.filter(espacio_id=espacio_id).aggregate(m=Min('mes'))['m']
    cands = [d for d in (m1, m2) if d is not None]
    if not cands:
        return None
    return primer_dia_mes(min(cands))


def _total_ingresos_comunes_mes(espacio_id: int, mes_pd: date) -> Decimal:
    t = IngresoComun.objects.filter(
        espacio_id=espacio_id,
        mes__year=mes_pd.year,
        mes__month=mes_pd.month,
    ).aggregate(t=Sum('monto'))['t']
    return t if t is not None else Decimal('0')


def _ingreso_comun_usuario_mes(espacio_id: int, usuario_id: int, mes_pd: date) -> Decimal:
    t = IngresoComun.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario_id,
        mes__year=mes_pd.year,
        mes__month=mes_pd.month,
    ).aggregate(t=Sum('monto'))['t']
    return t if t is not None else Decimal('0')


def _total_comun_neto_familia_mes(espacio_id: int, mes_pd: date) -> Decimal:
    """
    Neto familia en ámbito COMÚN (efectivo/débito): suma ingresos − suma egresos del mes.
    Egresos en categoría de inversión/patrimonio (es_inversion) no cuentan en liquidación/prorrateo.
    """
    qs = Movimiento.objects.filter(
        espacio_id=espacio_id,
        ambito='COMUN',
        oculto=False,
        fecha__year=mes_pd.year,
        fecha__month=mes_pd.month,
    ).exclude(metodo_pago__tipo='CREDITO')
    ing = (
        qs.filter(tipo='INGRESO')
        .exclude(categoria__nombre=CATEGORIA_INGRESO_DECLARADO_FONDO_COMUN)
        .aggregate(t=Sum('monto'))['t']
    )
    egr = (
        qs.filter(tipo='EGRESO')
        .exclude(categoria__es_inversion=True)
        .aggregate(t=Sum('monto'))['t']
    )
    ing = ing if ing is not None else Decimal('0')
    egr = egr if egr is not None else Decimal('0')
    return ing - egr


def _gastos_comunes_por_usuario_mes(espacio_id: int, mes_pd: date) -> dict[int, Decimal]:
    """Totales de gastos comunes por usuario en el mes (efectivo/débito + cuotas pendientes)."""
    z = Decimal('0')
    out: dict[int, Decimal] = {}
    egr_rows = (
        Movimiento.objects.filter(
            espacio_id=espacio_id,
            ambito='COMUN',
            tipo='EGRESO',
            oculto=False,
            fecha__year=mes_pd.year,
            fecha__month=mes_pd.month,
        )
        .exclude(metodo_pago__tipo='CREDITO')
        .values('usuario_id')
        .annotate(t=Sum('monto'))
    )
    for row in egr_rows:
        out[row['usuario_id']] = row['t'] or z
    if mes_esta_cerrado(mes_pd):
        # Mes cerrado: solo gasto real (ver recalcular_mes_liquidacion_comun).
        return {uid: v.quantize(Decimal('0.01')) for uid, v in out.items()}
    cuota_rows = (
        Cuota.objects.filter(
            movimiento__espacio_id=espacio_id,
            movimiento__ambito='COMUN',
            movimiento__tipo='EGRESO',
            movimiento__oculto=False,
            movimiento__metodo_pago__tipo='CREDITO',
            incluir=True,
            mes_facturacion__month=mes_pd.month,
            mes_facturacion__year=mes_pd.year,
            estado='PENDIENTE',
        )
        .values('movimiento__usuario_id')
        .annotate(t=Sum('monto'))
    )
    for row in cuota_rows:
        uid = row['movimiento__usuario_id']
        out[uid] = out.get(uid, z) + (row['t'] or z)
    return {uid: v.quantize(Decimal('0.01')) for uid, v in out.items()}


def _gasto_comun_registrado_usuario_mes(
    usuario_id: int, espacio_id: int, mes_pd: date
) -> Decimal:
    """
    Total positivo de gastos comunes registrados en el mes (misma base que GET liquidación).
    Egresos efectivo/débito + cuotas de crédito pendientes facturadas en el mes
    (estas últimas solo mientras el mes está abierto).
    """
    return _gastos_comunes_por_usuario_mes(espacio_id, mes_pd).get(
        usuario_id, Decimal('0.00')
    )


def _compensacion_estilo_liquidacion(
    espacio_id: int,
    mes_pd: date,
    miembros: list,
    uid_to_nombre: dict[int, str],
) -> tuple[list[dict], list[dict]]:
    """
    Compensación alineada con LiquidacionPage: pagado (gastos registrados positivos),
    debería = prorrateo sobre total de gastos según ingresos declarados,
    diferencia = pagado − debería (positivo → recibe, negativo → debe).
    """
    miembros_ids = [u.pk for u in miembros]
    tot_ing = sum(
        (_ingreso_comun_usuario_mes(espacio_id, uid, mes_pd) for uid in miembros_ids),
        start=Decimal('0'),
    )
    pagados_map = _gastos_comunes_por_usuario_mes(espacio_id, mes_pd)
    pagados = {uid: pagados_map.get(uid, Decimal('0.00')) for uid in miembros_ids}
    total_gastos = sum(pagados.values(), start=Decimal('0'))

    por_usuario_comp: list[dict] = []
    deltas: dict[int, Decimal] = {}

    for uid in miembros_ids:
        pagado = pagados[uid]
        ing_mes = _ingreso_comun_usuario_mes(espacio_id, uid, mes_pd)
        if tot_ing > Decimal('0'):
            deberia = (total_gastos * ing_mes / tot_ing).quantize(Decimal('0.01'))
        else:
            deberia = Decimal('0')
        diff = (pagado - deberia).quantize(Decimal('0.01'))
        deltas[uid] = diff
        por_usuario_comp.append(
            {
                'usuario_id': uid,
                'nombre': uid_to_nombre[uid],
                'pagado_efectivo': str(pagado),
                'gasto_prorrateado': str(deberia),
                'diferencia': str(diff),
            }
        )

    transferencias = _transferencias_compensacion(deltas, uid_to_nombre)
    return por_usuario_comp, transferencias


def _efectivo_comun_neto_usuario_mes(usuario_id: int, espacio_id: int, mes_pd: date) -> Decimal:
    """
    Neto efectivo/débito ámbito COMÚN en el mes: suma ingresos como positivo y egresos como negativo
    (excluye crédito). Misma convención que el listado de gastos comunes en la app.
    """
    qs = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario_id,
        ambito='COMUN',
        oculto=False,
        fecha__year=mes_pd.year,
        fecha__month=mes_pd.month,
    ).exclude(metodo_pago__tipo='CREDITO')

    ing = (
        qs.filter(tipo='INGRESO')
        .exclude(categoria__nombre=CATEGORIA_INGRESO_DECLARADO_FONDO_COMUN)
        .aggregate(t=Sum('monto'))['t']
    )
    egr = (
        qs.filter(tipo='EGRESO')
        .exclude(categoria__es_inversion=True)
        .aggregate(t=Sum('monto'))['t']
    )
    ing = ing if ing is not None else Decimal('0')
    egr = egr if egr is not None else Decimal('0')
    return ing - egr


def _monto_d_desde_payload_resumen(payload: dict, usuario_id: int) -> Decimal:
    """
    Magnitud D (a restar) para un mes del resumen histórico.

    Usa la cuota del neto familiar COMÚN (`gasto_comun_prorrateado_por_usuario`),
    no `compensacion.gasto_prorrateado` (debería de liquidación sobre gastos brutos
    y cuotas de crédito pendientes).
    """
    for row in payload.get('gasto_comun_prorrateado_por_usuario') or []:
        if row.get('usuario_id') == usuario_id:
            return abs(Decimal(str(row.get('total', '0'))))
    # Snapshots muy antiguos sin lista de esperado: último recurso.
    for row in (payload.get('compensacion') or {}).get('por_usuario') or []:
        if row.get('usuario_id') == usuario_id:
            return abs(Decimal(str(row.get('gasto_prorrateado', '0'))))
    return Decimal('0')


def efectivo_disponible_dashboard(usuario, espacio=None) -> dict:
    """
    Efectivo para el dashboard (usuario autenticado).
    Con espacio PERSONAL: solo movimientos del espacio personal (sin prorrateo).
    """
    espacio_id = resolver_espacio_id(usuario, espacio)
    z = Decimal('0')
    zq = z.quantize(Decimal('0.01'))
    vacio = {
        'a': zq, 'b': zq, 'c': zq, 'd': zq, 'e': zq,
        'e_personal': zq, 'e_comun': zq,
    }

    if espacio is not None and espacio.es_personal:
        hoy = timezone.localdate()
        mes_actual_pd = primer_dia_mes(hoy)
        qs = Movimiento.objects.filter(
            espacio_id=espacio.pk,
            usuario_id=usuario.pk,
            oculto=False,
        )
        neto_total, _, _, _ = _efectivo_neto_personal_qs(qs)
        qs_mes = qs.filter(
            fecha__year=mes_actual_pd.year,
            fecha__month=mes_actual_pd.month,
        )
        neto_mes, _, _, _ = _efectivo_neto_personal_qs(qs_mes)
        neto_hist = neto_total - neto_mes
        desglose = {
            'a': zq,
            'b': zq,
            'c': neto_hist.quantize(Decimal('0.01')),
            'd': zq,
            'e': neto_mes.quantize(Decimal('0.01')),
            'e_personal': neto_mes.quantize(Decimal('0.01')),
            'e_comun': zq,
        }
        return {
            'efectivo': neto_total.quantize(Decimal('0.01')),
            'personal_historico': neto_hist.quantize(Decimal('0.01')),
            'comun_movimientos_historico': zq,
            'prorrateo_gastos_comunes_acumulado': zq,
            'desglose': desglose,
        }

    if not espacio_id:
        return {
            'efectivo': zq,
            'personal_historico': zq,
            'comun_movimientos_historico': zq,
            'prorrateo_gastos_comunes_acumulado': zq,
            'desglose': vacio,
        }

    hoy = timezone.localdate()
    mes_actual_pd = primer_dia_mes(hoy)
    uid = usuario.pk

    # A — Total sueldos declarados (IngresoComun), todos los meses excepto el actual
    sueldos_historico = (
        IngresoComun.objects.filter(espacio_id=espacio_id, usuario_id=uid)
        .exclude(mes__year=mes_actual_pd.year, mes__month=mes_actual_pd.month)
        .aggregate(t=Sum('monto'))['t']
        or z
    )

    # B — Suma de efectivo_neto de cada mes en el resumen de cada cuenta + sin cuenta (como la pantalla)
    personal_snap_historico = _total_b_resumen_mensual_todas_cuentas_personales(
        usuario, espacio_id
    )

    # C — Sueldo declarado (IngresoComun) del mes calendario en curso
    sueldo_mes_actual = (
        IngresoComun.objects.filter(
            espacio_id=espacio_id,
            usuario_id=uid,
            mes__year=mes_actual_pd.year,
            mes__month=mes_actual_pd.month,
        ).aggregate(t=Sum('monto'))['t']
        or z
    )

    # D — Suma de |esperado| del neto familiar COMÚN prorrateado (meses cerrados).
    # Debe leerse de gasto_comun_prorrateado_por_usuario (ingresos − egresos, sin crédito),
    # no de compensacion.gasto_prorrateado (ese es el «debería» de liquidación: gastos brutos
    # + cuotas pendientes), o el efectivo se infla al hacer backfill/recálculo histórico.
    gastos_prorrateados_resumen = z
    primero_datos = _primer_mes_datos_familia(espacio_id)
    if primero_datos:
        mes_fin_hist = ultimo_mes_cerrado(hoy)
        for mes_pd in meses_desde_hasta(primero_datos, mes_fin_hist):
            if mes_pd == mes_actual_pd:
                continue
            payload_mes = _obtener_payload_resumen_mes(espacio_id, mes_pd)
            if not payload_mes:
                continue
            gastos_prorrateados_resumen += _monto_d_desde_payload_resumen(
                payload_mes, uid
            )
    d_monto_restar = gastos_prorrateados_resumen

    # E — Mes actual: neto personal sin duplicar sueldos (excluye ingreso vinculado a IngresoComun) + neto común
    qs_pers_mes = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=uid,
        ambito='PERSONAL',
        oculto=False,
        fecha__year=mes_actual_pd.year,
        fecha__month=mes_actual_pd.month,
    )
    neto_pers_base, _, _, _ = _efectivo_neto_personal_qs(qs_pers_mes)
    neto_comun_mes_actual = _efectivo_comun_neto_usuario_mes(uid, espacio_id, mes_actual_pd)
    e_total = neto_pers_base + neto_comun_mes_actual

    efectivo_total = (
        sueldos_historico
        + personal_snap_historico
        + sueldo_mes_actual
        - d_monto_restar
        + e_total
    )
    efectivo_total = efectivo_total.quantize(Decimal('0.01'))

    qs_com = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=uid,
        ambito='COMUN',
        oculto=False,
    )
    comun_raw, _, _, _ = _efectivo_neto_personal_qs(qs_com)

    def q(d: Decimal) -> Decimal:
        return d.quantize(Decimal('0.01'))

    desglose = {
        'a': q(sueldos_historico),
        'b': q(sueldo_mes_actual),
        'c': q(personal_snap_historico),
        'd': q(d_monto_restar),
        'e': q(e_total),
        'e_personal': q(neto_pers_base),
        'e_comun': q(neto_comun_mes_actual),
    }

    return {
        'efectivo': efectivo_total,
        'personal_historico': q(personal_snap_historico),
        'comun_movimientos_historico': comun_raw.quantize(Decimal('0.01')),
        'prorrateo_gastos_comunes_acumulado': q(d_monto_restar),
        'desglose': desglose,
    }


def datos_compensacion_proyectada(usuario, mes: int, anio: int, espacio=None) -> dict | None:
    """
    Base para compensación como Resumen común del mes indicado.
    """
    espacio_id = resolver_espacio_id(usuario, espacio)
    if espacio is not None and espacio.es_personal:
        return None
    if not espacio_id:
        return None
    mes_pd = date(anio, mes, 1)
    neto_familiar = _total_comun_neto_familia_mes(espacio_id, mes_pd)
    miembros = miembros_prorrateo(usuario, espacio, mes_pd)
    if not miembros:
        return None
    out_miembros = []
    for u in miembros:
        neto_mes = _efectivo_comun_neto_usuario_mes(u.pk, espacio_id, mes_pd)
        ing_decl = _ingreso_comun_usuario_mes(espacio_id, u.pk, mes_pd)
        nombre = (u.get_full_name() or u.first_name or u.email or str(u.pk)).strip()
        out_miembros.append(
            {
                'usuario_id': u.pk,
                'nombre': nombre,
                'neto_comun_mes': str(neto_mes.quantize(Decimal('0.01'))),
                'ingreso_declarado_mes': str(ing_decl.quantize(Decimal('0.01'))),
            }
        )
    return {
        'periodo': {'mes': mes, 'anio': anio},
        'neto_familiar_comun': str(neto_familiar.quantize(Decimal('0.01'))),
        'miembros': out_miembros,
    }


def _transferencias_compensacion(
    deltas: dict[int, Decimal], uid_to_nombre: dict[int, str]
) -> list[dict]:
    """Empareja deudores con acreedores para sugerir transferencias que liquidan las diferencias."""
    creditors: list[list] = []
    debtors: list[list] = []
    for uid, d in deltas.items():
        if d > Decimal('0.005'):
            creditors.append([uid, d])
        elif d < Decimal('-0.005'):
            debtors.append([uid, d])
    creditors.sort(key=lambda x: -x[1])
    debtors.sort(key=lambda x: x[1])
    transfers: list[dict] = []
    i, j = 0, 0
    while i < len(creditors) and j < len(debtors):
        cu, c_amt = creditors[i]
        du, d_amt = debtors[j]
        amt = min(c_amt, -d_amt)
        if amt > Decimal('0.005'):
            transfers.append(
                {
                    'de_usuario_id': du,
                    'de_nombre': uid_to_nombre.get(du, ''),
                    'a_usuario_id': cu,
                    'a_nombre': uid_to_nombre.get(cu, ''),
                    'monto': str(amt.quantize(Decimal('0.01'))),
                }
            )
        creditors[i][1] -= amt
        debtors[j][1] += amt
        if creditors[i][1] < Decimal('0.01'):
            i += 1
        if debtors[j][1] > Decimal('-0.01'):
            j += 1
    return transfers


def invalidar_snapshots_resumen_historico(espacio_id: int, meses: Iterable[date]) -> None:
    """
    Reconstruye snapshots de resumen para los meses indicados (sin recalcular liquidación/saldos).
    Preferir `dispatch_recalculo_multiples_meses(..., refrescar_resumen_compensacion=True)`.
    """
    if not espacio_id:
        return
    from .recalculo_context import get_recalculo_context

    ctx = get_recalculo_context()
    suprimir = bool(ctx and ctx.suprimir_notificaciones)
    for m in meses:
        refrescar_resumen_historico_mes(
            espacio_id,
            primer_dia_mes(m),
            registrar_cambios=not suprimir,
        )


def _obtener_payload_resumen_mes(
    espacio_id: int,
    mes_pd: date,
    *,
    persistir_si_falta: bool = True,
) -> dict | None:
    """Payload del resumen mensual; calcula y persiste si falta el snapshot."""
    mes_pd = primer_dia_mes(mes_pd)
    snap = ResumenHistoricoMesSnapshot.objects.filter(
        espacio_id=espacio_id, mes=mes_pd
    ).first()
    if snap is not None:
        if not (
            persistir_si_falta
            and mes_esta_cerrado(mes_pd)
            and _snapshot_calculado_con_mes_abierto(snap.calculado_at, mes_pd)
        ):
            return snap.payload
        # Primer uso tras el cierre del mes: recalcular con el gasto real.
        refrescar_resumen_historico_mes(espacio_id, mes_pd, registrar_cambios=False)
        snap = ResumenHistoricoMesSnapshot.objects.filter(
            espacio_id=espacio_id, mes=mes_pd
        ).first()
        return snap.payload if snap is not None else None
    if not persistir_si_falta:
        return None
    row = calcular_resumen_mes(espacio_id, mes_pd, miembros=None)
    if row is None:
        return None
    ResumenHistoricoMesSnapshot.objects.update_or_create(
        espacio_id=espacio_id,
        mes=mes_pd,
        defaults={'payload': row},
    )
    return row


def refrescar_resumen_historico_mes(
    espacio_id: int,
    mes_pd: date,
    *,
    registrar_cambios: bool = True,
    origen_tipo: str | None = None,
    origen_id: int | None = None,
    modificado_por_id: int | None = None,
) -> int:
    """
    Recalcula y persiste el snapshot de resumen de un mes.
    Si había snapshot previo y registrar_cambios, registra delta y notifica afectados.
    Retorna 1 si se guardó fila, 0 si el mes no tiene datos.
    """
    from .models import CambioCompensacionMensual
    from .recalculo_context import get_recalculo_context
    from .services_compensacion_cambios import registrar_cambio_y_notificar

    mes_pd = primer_dia_mes(mes_pd)
    ctx = get_recalculo_context()
    payload_antes = None
    if ctx and ctx.payloads_resumen_antes:
        payload_antes = ctx.payloads_resumen_antes.get(mes_pd.isoformat())
    snap_ant = ResumenHistoricoMesSnapshot.objects.filter(
        espacio_id=espacio_id, mes=mes_pd
    ).first()
    if payload_antes is None and snap_ant is not None:
        payload_antes = snap_ant.payload

    row = calcular_resumen_mes(espacio_id, mes_pd, miembros=None)
    if row is None:
        if snap_ant:
            ResumenHistoricoMesSnapshot.objects.filter(
                espacio_id=espacio_id, mes=mes_pd
            ).delete()
        return 0

    ResumenHistoricoMesSnapshot.objects.update_or_create(
        espacio_id=espacio_id,
        mes=mes_pd,
        defaults={'payload': row},
    )

    if registrar_cambios and payload_antes is not None:
        ctx = get_recalculo_context()
        o_tipo = origen_tipo or (ctx.origen_tipo if ctx else CambioCompensacionMensual.ORIGEN_MOVIMIENTO)
        o_id = origen_id if origen_id is not None else (ctx.origen_id if ctx else None)
        mod_id = (
            modificado_por_id
            if modificado_por_id is not None
            else (ctx.modificado_por_id if ctx else None)
        )
        if o_tipo is None:
            o_tipo = CambioCompensacionMensual.ORIGEN_MOVIMIENTO
        registrar_cambio_y_notificar(
            espacio_id=espacio_id,
            mes_pd=mes_pd,
            payload_antes=payload_antes,
            payload_despues=row,
            origen_tipo=o_tipo,
            origen_id=o_id,
            modificado_por_id=mod_id,
        )

    return 1


def calcular_resumen_mes(
    espacio_id: int,
    mes_pd: date,
    miembros: list | None = None,
    espacio=None,
) -> dict | None:
    """
    Un mes calendario: neto familiar COMÚN (ingresos − egresos), neto por usuario, sueldos
    declarados, prorrateo sobre el neto familiar, compensación (neto vs esperado) y
    transferencias sugeridas.

    Si ``miembros`` es None, el conjunto depende del mes respecto al mes en curso
    (ver ``miembros_para_prorrateo_fondo_comun``): meses pasados = todos; mes actual y
    futuros = solo ``Usuario.activo``.
    El total de ingresos comunes para porcentajes es la suma solo de esos miembros.
    """
    if miembros is None:
        if espacio is not None:
            from applications.espacios.services import miembros_activos_espacio
            miembros = miembros_activos_espacio(espacio, mes_pd)
        else:
            miembros = miembros_para_prorrateo_fondo_comun(espacio_id, mes_pd)
    if not miembros:
        return None
    miembros_ids = [u.pk for u in miembros]
    n_miembros = len(miembros_ids)
    uid_to_nombre = {
        u.pk: (u.get_full_name() or u.first_name or u.email or u.username or str(u.pk)).strip()
        for u in miembros
    }

    neto_familiar = _total_comun_neto_familia_mes(espacio_id, mes_pd)
    tot_ing = sum(
        (_ingreso_comun_usuario_mes(espacio_id, uid, mes_pd) for uid in miembros_ids),
        start=Decimal('0'),
    )

    gastos_por_usuario = []
    sueldos = []
    prorrateo_list = []
    esperado_list = []
    por_usuario_comp, transferencias = _compensacion_estilo_liquidacion(
        espacio_id, mes_pd, miembros, uid_to_nombre
    )

    for uid in miembros_ids:
        neto_mes = _efectivo_comun_neto_usuario_mes(uid, espacio_id, mes_pd)
        ing_mes = _ingreso_comun_usuario_mes(espacio_id, uid, mes_pd)

        pct, esperado = calcular_esperado_prorrateo(
            espacio, uid, miembros_ids, tot_ing, neto_familiar, ing_mes
        )

        gastos_por_usuario.append(
            {
                'usuario_id': uid,
                'nombre': uid_to_nombre[uid],
                'total': str(neto_mes.quantize(Decimal('0.01'))),
            }
        )
        sueldos.append(
            {
                'usuario_id': uid,
                'nombre': uid_to_nombre[uid],
                'total': str(ing_mes.quantize(Decimal('0.01'))),
            }
        )
        prorrateo_list.append(
            {
                'usuario_id': uid,
                'nombre': uid_to_nombre[uid],
                'porcentaje': str(pct.quantize(Decimal('0.01'))),
                'ingreso_comun_mes': str(ing_mes.quantize(Decimal('0.01'))),
            }
        )
        esperado_list.append(
            {
                'usuario_id': uid,
                'nombre': uid_to_nombre[uid],
                'total': str(esperado.quantize(Decimal('0.01'))),
            }
        )

    return {
        'mes': mes_pd.month,
        'anio': mes_pd.year,
        'gasto_comun_total': str(neto_familiar.quantize(Decimal('0.01'))),
        'gastos_comunes_por_usuario': gastos_por_usuario,
        'sueldos_por_usuario': sueldos,
        'prorrateo_por_usuario': prorrateo_list,
        'gasto_comun_prorrateado_por_usuario': esperado_list,
        'compensacion': {
            'por_usuario': por_usuario_comp,
            'transferencias_sugeridas': transferencias,
        },
        'base_prorrateo': {
            'mes': mes_pd.month,
            'anio': mes_pd.year,
            'nota': 'El neto familiar y las cuotas usan ingresos − egresos. Proporciones según ingresos comunes declarados del mismo mes.',
        },
    }


def refrescar_resumen_historico_ultimo_mes_cerrado(
    espacio_id: int, hoy: date | None = None
) -> int:
    """
    Persiste solo el snapshot del último mes calendario cerrado (útil en cron de inicio de mes).
    Retorna 1 si hubo fila guardada, 0 si no aplicaba.
    """
    if not _tiene_miembros_espacio(espacio_id):
        return 0
    if hoy is None:
        hoy = timezone.localdate()
    mes_pd = ultimo_mes_cerrado(hoy)
    return refrescar_resumen_historico_mes(
        espacio_id, mes_pd, registrar_cambios=False
    )


def backfill_resumen_historico_snapshots(espacio_id: int) -> int:
    """
    Recalcula y persiste snapshots para todos los meses con datos hasta el último mes cerrado
    (no incluye el mes calendario en curso).
    Útil tras migraciones o para reparar datos.
    """
    if not _tiene_miembros_espacio(espacio_id):
        return 0
    primero = _primer_mes_datos_familia(espacio_id)
    if not primero:
        return 0
    mes_fin = ultimo_mes_cerrado()
    n = 0
    for mes_pd in _meses_con_actividad_espacio(espacio_id, primero, mes_fin):
        if refrescar_resumen_historico_mes(espacio_id, mes_pd, registrar_cambios=False):
            n += 1
    return n


def resumen_historico_familia(espacio_id: int) -> list[dict]:
    """
    Por cada mes calendario cerrado con datos: neto familiar COMÚN (ing. − egr.), neto por usuario,
    sueldos declarados, prorrateo sobre el neto familiar, compensación y transferencias.
    No incluye el mes calendario en curso (pasa a formar parte del resumen al cambiar de mes).
    Usa snapshots persistidos; si falta un mes, calcula y guarda.
    """
    if not _tiene_miembros_espacio(espacio_id):
        return []

    primero = _primer_mes_datos_familia(espacio_id)
    if not primero:
        return []
    hoy = timezone.localdate()
    mes_fin = ultimo_mes_cerrado(hoy)
    out: list[dict] = []

    for mes_pd in meses_desde_hasta(primero, mes_fin):
        payload = _obtener_payload_resumen_mes(espacio_id, mes_pd)
        if payload is None:
            continue
        out.append(payload)
    return out


def saldo_efectivo_cuentas_desde_snapshot(usuario, espacio_id: int, mes: int, anio: int):
    """
    Lista {cuenta_id, nombre, efectivo, ingresos, egresos} desde snapshots; None si falta snapshot.
    cuenta_id 0 = sin cuenta.
    """
    mes_pd = date(anio, mes, 1)
    qs = SaldoMensualSnapshot.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario.pk,
        mes=mes_pd,
    )
    if not qs.exists():
        return None
    from .models import CuentaPersonal

    out = []
    for row in qs.order_by('cuenta_id'):
        nombre = 'Sin cuenta'
        if row.cuenta_id:
            c = CuentaPersonal.objects.filter(pk=row.cuenta_id, usuario=usuario).first()
            if c:
                nombre = c.nombre
        out.append(
            {
                'cuenta_id': row.cuenta_id,
                'nombre': nombre,
                'efectivo': str(row.efectivo_neto),
                'ingresos': str(row.ingresos_efectivo),
                'egresos': str(row.egresos_efectivo),
            }
        )
    return out


def resumen_cuenta_personal_mensual(espacio_id: int, cuenta_id: int) -> list[dict]:
    """
    Por mes calendario cerrado (desde el primer movimiento en la cuenta hasta el mes anterior al actual):
    ingresos/egresos/neto con la misma regla que snapshots personales (sin sueldos declarados
    en ingresos; egresos solo gastos corrientes en esa cuenta, sin categoría inversión).
    `ingresos_con_declarado` suma además el sueldo al fondo común (para tasa de ahorro).
    No incluye el mes en curso. Solo movimientos de esta cuenta (cuenta_id) y ámbito PERSONAL.
    """
    base_q = Movimiento.objects.filter(
        espacio_id=espacio_id,
        cuenta_id=cuenta_id,
        ambito='PERSONAL',
        oculto=False,
    )
    min_f = base_q.aggregate(m=Min('fecha'))['m']
    if not min_f:
        return []
    primero = primer_dia_mes(min_f)
    hoy = timezone.localdate()
    mes_fin = ultimo_mes_cerrado(hoy)
    rows: list[dict] = []
    for mes_pd in meses_desde_hasta(primero, mes_fin):
        sub = base_q.filter(
            fecha__month=mes_pd.month,
            fecha__year=mes_pd.year,
        )
        efectivo, cnt, ing, egr = _efectivo_neto_personal_qs(sub)
        ing_decl = _ingresos_efectivo_debito_incluyendo_declarado(sub)
        if cnt == 0 and efectivo == Decimal('0') and ing_decl == Decimal('0'):
            continue
        rows.append(
            {
                'mes': mes_pd.month,
                'anio': mes_pd.year,
                'ingresos': str(ing),
                'ingresos_con_declarado': str(ing_decl),
                'egresos': str(egr),
                'efectivo_neto': str(efectivo),
            }
        )
    rows.reverse()
    return rows


def resumen_sin_cuenta_personal_mensual(espacio_id: int, usuario_id: int) -> list[dict]:
    """
    Igual que resumen_cuenta_personal_mensual pero para movimientos PERSONAL del usuario
    sin cuenta asignada (cuenta_id nulo).
    """
    base_q = Movimiento.objects.filter(
        espacio_id=espacio_id,
        usuario_id=usuario_id,
        cuenta_id__isnull=True,
        ambito='PERSONAL',
        oculto=False,
    )
    min_f = base_q.aggregate(m=Min('fecha'))['m']
    if not min_f:
        return []
    primero = primer_dia_mes(min_f)
    hoy = timezone.localdate()
    mes_fin = ultimo_mes_cerrado(hoy)
    rows: list[dict] = []
    for mes_pd in meses_desde_hasta(primero, mes_fin):
        sub = base_q.filter(
            fecha__month=mes_pd.month,
            fecha__year=mes_pd.year,
        )
        efectivo, cnt, ing, egr = _efectivo_neto_personal_qs(sub)
        ing_decl = _ingresos_efectivo_debito_incluyendo_declarado(sub)
        if cnt == 0 and efectivo == Decimal('0') and ing_decl == Decimal('0'):
            continue
        rows.append(
            {
                'mes': mes_pd.month,
                'anio': mes_pd.year,
                'ingresos': str(ing),
                'ingresos_con_declarado': str(ing_decl),
                'egresos': str(egr),
                'efectivo_neto': str(efectivo),
            }
        )
    rows.reverse()
    return rows


def _total_b_resumen_mensual_todas_cuentas_personales(
    usuario, espacio_id: int | None = None
) -> Decimal:
    """
    Suma de los netos mensuales (ingresos − egresos) del resumen de cada cuenta personal
    del usuario, más el resumen «sin cuenta». Misma fuente que la pantalla de resumen por cuenta.
    """
    if not espacio_id:
        return Decimal('0')
    total = Decimal('0')
    for cuenta in CuentaPersonal.objects.filter(usuario=usuario):
        for row in resumen_cuenta_personal_mensual(espacio_id, cuenta.pk):
            total += Decimal(row['efectivo_neto'])
    for row in resumen_sin_cuenta_personal_mensual(espacio_id, usuario.pk):
        total += Decimal(row['efectivo_neto'])
    return total
