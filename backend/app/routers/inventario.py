"""
Módulo Inventario (proceso IN del Mapa SGC).

Cada planilla representa un inventario independiente.
El kardex (inventario_movimientos) es la única fuente de verdad:
  * El stock actual y la cantidad total de cada ítem se calculan y sincronizan desde sus movimientos.
  * Todas las consultas (ítems, kardex, códigos sugeridos, duplicados, reportes) filtran por planilla_id.
  * No se permite stock negativo en ninguna salida; el cálculo se realiza en transacción atómica.
"""

import os
import re
from datetime import date, datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import case, distinct, func, or_, select, text
from sqlalchemy.orm import Session, selectinload

from app.core.cloudinary import eliminar_archivo_cloudinary, upload_foto_inventario
from app.core.security import get_current_user, require_seccion
from app.database import get_db
from app.models.inventario import (
    TIPOS_MOVIMIENTO_ENTRADA,
    TIPOS_MOVIMIENTO_SALIDA,
    InventarioItem,
    InventarioMovimiento,
    InventarioPlanilla,
)
from app.models.usuario import Usuario
from app.schemas.inventario import (
    CodigoSugeridoResponse,
    DuplicadoMatch,
    DuplicadosResponse,
    ItemCreate,
    ItemListResponse,
    ItemResponse,
    ItemUpdate,
    KardexResponse,
    MovimientoCreate,
    MovimientoResponse,
    PlanillaCreate,
    PlanillaResponse,
    PlanillaResumen,
    PlanillaUpdate,
    ReporteGlobalResponse,
)
from app.models.inventario_salida import InventarioSalidaRegistro
from app.schemas.inventario_nuevo import (
    BusquedaResultadoResponse,
    ExcelContenidoResponse,
    SalidaRegistroCreate,
    SalidaRegistroResponse,
)
from app.services.auditoria import registrar_auditoria
from app.services.inventario_duplicados import buscar_duplicados
from app.services.inventario_excel import (
    PLANILLA_PILOTO_EXCEL,
    PLANILLA_COMWARE_ID,
    buscar_en_app_desde_bd,
    buscar_en_excel,
    obtener_datos_app_desde_bd,
    obtener_datos_inventario_excel,
    obtener_detalle_tecnico_mantenimiento,
    obtener_resumen_mantenimiento,
    obtener_resumen_menu,
    obtener_resumen_menu_app,
    obtener_tecnicos_mantenimiento,
    obtener_vista_mantenimiento,
    resolver_ruta_excel,
)
from app.services.inventario_excel_sync import (
    obtener_estado_sincronizacion,
    obtener_o_generar_excel_vivo_bajo_demanda,
    regenerar_excel_planilla,
)
from app.services.inventario_excel_carga import (
    ejecutar_aplicacion_excel,
    iniciar_aplicacion_excel,
    listar_cargas_planilla,
    obtener_estado_aplicacion,
    previsualizar_excel_planilla,
)
from app.services.inventario_dashboard import obtener_dashboard_planilla, obtener_info_planilla
from app.services.inventario_errores_planilla import (
    normalizar_filtros,
    obtener_errores_planilla,
    obtener_filas_error,
)
from app.services.inventario_informes import generar_informe_pdf, nombre_archivo_pdf
from app.services.inventario_locks import invalidar_caches_planilla
from app.services.inventario_lectura_inteligente import (
    obtener_lectura_inteligente_mantenimiento,
)
from app.models.inventario_registros import InventarioRegistro, InventarioHistorialMovimiento
from app.schemas.inventario_comware import (
    EntradaCreate,
    SalidaCreate,
    InstalacionCreate,
    DevolucionCreate,
    AnulacionCreate,
    OperacionResponse,
    MovimientoResponse,
)
from app.services.inventario_comware import (
    registrar_entrada,
    registrar_salida,
    registrar_instalacion,
    devolver_a_bodega,
    anular_entrada,
    calcular_catalogo,
    calcular_tecnicos,
    calcular_resumen_app,
)

router = APIRouter(prefix="/inventario", tags=["Inventario (IN)"])

LectorIN = Annotated[Usuario, Depends(require_seccion("IN", "lector"))]
AdminIN = Annotated[Usuario, Depends(require_seccion("IN", "admin"))]
CurrentUser = LectorIN
DB = Annotated[Session, Depends(get_db)]

PREFIJO_CODIGO = "INV"
_RE_CODIGO_INTERNO = re.compile(r"^INV-(\d{4})-(\d+)$")


# -----------------------------------------------------------------------------
# HELPERS DE STOCK Y KARDEX
# -----------------------------------------------------------------------------
def _calcular_stock_kardex(db: Session, item_id: int) -> int:
    """Calcula la cantidad total real a partir de todas las entradas y salidas del kardex."""
    val = db.scalar(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_ENTRADA), InventarioMovimiento.cantidad),
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_SALIDA), -InventarioMovimiento.cantidad),
                        else_=0,
                    )
                ),
                0,
            )
        ).where(InventarioMovimiento.item_id == item_id)
    )
    return int(val or 0)


def _a_item_response(item: InventarioItem, stock_calculado: Optional[int] = None) -> ItemResponse:
    stock_real = stock_calculado if stock_calculado is not None else item.stock_actual
    return ItemResponse(
        id=item.id,
        codigo=item.codigo,
        descripcion=item.descripcion,
        marca=item.marca,
        planilla_id=item.planilla_id,
        planilla_nombre=item.planilla.nombre if item.planilla else None,
        stock_actual=stock_real,
        cantidad_total=stock_real,
        foto_referencia_url=item.foto_referencia_url,
        creado_en=item.creado_en,
        actualizado_en=item.actualizado_en,
    )


def _a_movimiento_response(
    mov: InventarioMovimiento, usuario_nombre: Optional[str] = None
) -> MovimientoResponse:
    return MovimientoResponse(
        id=mov.id,
        item_id=mov.item_id,
        tipo=mov.tipo,
        cantidad=mov.cantidad,
        usuario_id=mov.usuario_id,
        usuario_nombre=usuario_nombre,
        observacion=mov.observacion,
        origen=mov.origen,
        stock_resultante=mov.stock_resultante,
        fecha=mov.fecha,
    )


def _items_vivos_stmt():
    return (
        select(InventarioItem)
        .options(selectinload(InventarioItem.planilla))
        .where(InventarioItem.eliminado_en.is_(None))
    )


def _obtener_item_o_404(db: Session, item_id: int, for_update: bool = False) -> InventarioItem:
    stmt = _items_vivos_stmt().where(InventarioItem.id == item_id)
    if for_update:
        stmt = stmt.with_for_update()
    item = db.scalar(stmt)
    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="El ítem de inventario no existe o fue eliminado.",
        )
    return item


def _conteo_planilla(db: Session, planilla_id: int) -> tuple[int, int]:
    """Retorna (total_items, total_unidades) para una planilla calculando desde BD o kardex."""

    pl = db.get(InventarioPlanilla, planilla_id)
    if planilla_id == PLANILLA_COMWARE_ID or (pl and getattr(pl, "fuente", "excel") == "app"):
        stock = db.execute(
            text(
                "SELECT COUNT(*) FROM inventario_registros "
                "WHERE planilla_id = :pid AND estado = 'stock' AND anulado_en IS NULL"
            ),
            {"pid": planilla_id},
        ).scalar() or 0
        productos = db.execute(
            text(
                "SELECT COUNT(DISTINCT descripcion) FROM inventario_registros "
                "WHERE planilla_id = :pid AND estado = 'stock' AND anulado_en IS NULL"
            ),
            {"pid": planilla_id},
        ).scalar() or 0
        return int(productos), int(stock)

    total_items = db.scalar(
        select(func.count(InventarioItem.id)).where(
            InventarioItem.planilla_id == planilla_id,
            InventarioItem.eliminado_en.is_(None),
        )
    ) or 0

    total_unidades = db.scalar(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_ENTRADA), InventarioMovimiento.cantidad),
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_SALIDA), -InventarioMovimiento.cantidad),
                        else_=0,
                    )
                ),
                0,
            )
        )
        .select_from(InventarioItem)
        .join(InventarioMovimiento, InventarioMovimiento.item_id == InventarioItem.id)
        .where(
            InventarioItem.planilla_id == planilla_id,
            InventarioItem.eliminado_en.is_(None),
        )
    ) or 0

    # Fallback si no hay movimientos pero hay stock_actual
    if total_unidades == 0 and total_items > 0:
        total_unidades = db.scalar(
            select(func.coalesce(func.sum(InventarioItem.stock_actual), 0)).where(
                InventarioItem.planilla_id == planilla_id,
                InventarioItem.eliminado_en.is_(None),
            )
        ) or 0

    # Suma condicional legacy si la planilla tiene mapeo
    ut_legacy = db.scalar(
        text("SELECT union_temporal FROM inventario_mapeo_legacy WHERE planilla_id = :pid"),
        {"pid": planilla_id},
    )
    if ut_legacy:
        legacy_stats = db.execute(
            text("""
                SELECT 
                    COUNT(id) AS cant_items,
                    COALESCE(SUM(cantidad_stock), 0) AS cant_unidades
                FROM inventario_legacy_items_v2
                WHERE union_temporal::text = :ut
            """),
            {"ut": ut_legacy},
        ).one()
        total_items += int(legacy_stats.cant_items or 0)
        total_unidades += int(legacy_stats.cant_unidades or 0)

    return int(total_items), int(total_unidades)


def _siguiente_codigo_interno(db: Session, planilla_id: Optional[int] = None, anio: Optional[int] = None) -> tuple[str, int, int]:
    anio = anio or datetime.now().year
    stmt = select(InventarioItem.codigo).where(
        InventarioItem.codigo.like(f"{PREFIJO_CODIGO}-{anio}-%")
    )
    if planilla_id:
        stmt = stmt.where(InventarioItem.planilla_id == planilla_id)

    codigos = db.scalars(stmt).all()
    ultimo = 0
    for codigo in codigos:
        match = _RE_CODIGO_INTERNO.match((codigo or "").strip().upper())
        if match and int(match.group(1)) == anio:
            ultimo = max(ultimo, int(match.group(2)))

    secuencial = ultimo + 1
    return f"{PREFIJO_CODIGO}-{anio}-{secuencial:04d}", anio, secuencial


def _verificar_codigo_disponible(
    db: Session, codigo: Optional[str], planilla_id: int, excluir_id: Optional[int] = None
) -> None:
    if not codigo:
        return
    filtros = [
        func.upper(InventarioItem.codigo) == codigo.strip().upper(),
        InventarioItem.planilla_id == planilla_id,
        InventarioItem.eliminado_en.is_(None),
    ]
    if excluir_id:
        filtros.append(InventarioItem.id != excluir_id)

    existente = db.scalar(select(InventarioItem).where(*filtros))
    if existente:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"El código '{codigo}' ya está asignado a '{existente.descripcion}' en esta planilla. "
                "Genera uno nuevo o registra el movimiento sobre el ítem existente."
            ),
        )


def _aplicar_movimiento_atomico(
    db: Session,
    item: InventarioItem,
    tipo: str,
    cantidad: int,
    usuario: Usuario,
    observacion: Optional[str],
    origen: str = "manual",
) -> InventarioMovimiento:
    """
    Calcula el stock actual del kardex, valida que no quede negativo y registra
    el movimiento actualizando item.stock_actual en la misma transacción.
    """
    # Kardex como única fuente de verdad
    stock_actual_kardex = _calcular_stock_kardex(db, item.id)
    delta = -cantidad if tipo in TIPOS_MOVIMIENTO_SALIDA else cantidad
    nuevo_stock = stock_actual_kardex + delta

    if nuevo_stock < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"No hay stock suficiente de '{item.descripcion}'. "
                f"Disponible: {stock_actual_kardex}, solicitado para salida: {cantidad}."
            ),
        )

    item.stock_actual = nuevo_stock
    movimiento = InventarioMovimiento(
        item_id=item.id,
        tipo=tipo,
        cantidad=cantidad,
        usuario_id=usuario.id,
        observacion=observacion,
        origen=origen,
        stock_resultante=nuevo_stock,
    )
    db.add(movimiento)
    return movimiento


# -----------------------------------------------------------------------------
# PLANILLAS
# -----------------------------------------------------------------------------
@router.get("/planillas", response_model=List[PlanillaResponse])
def listar_planillas(
    db: DB,
    current_user: LectorIN,
    incluir_inactivas: bool = Query(False),
):
    """Devuelve las planillas ordenadas (1. RTC - Comware, 2. RTC - American Global 2026, etc.)."""
    inc_inactivas = incluir_inactivas if isinstance(incluir_inactivas, bool) else False
    stmt = select(InventarioPlanilla).order_by(InventarioPlanilla.orden, InventarioPlanilla.id)
    if not inc_inactivas:
        stmt = stmt.where(InventarioPlanilla.activa.is_(True))
    planillas = db.scalars(stmt).all()

    # Conteos calculados desde el kardex para cada planilla
    resultado = []
    for p in planillas:
        n_items, unidades = _conteo_planilla(db, p.id)
        resultado.append(
            PlanillaResponse(
                id=p.id,
                nombre=p.nombre,
                descripcion=p.descripcion,
                orden=p.orden,
                fuente=getattr(p, "fuente", "excel") or "excel",
                color_hex=getattr(p, "color_hex", None),
                excel_sync=bool(getattr(p, "excel_sync", False)),
                activa=p.activa,
                creado_en=p.creado_en,
                total_items=n_items,
                total_unidades=unidades,
            )
        )
    return resultado


@router.get("/planillas/{planilla_id}/resumen-comware")
def resumen_comware(planilla_id: int, db: DB, current_user: LectorIN):
    """Resumen de Comware (stock, salidas, instaladas, pendientes, alertas) calculado desde la BD."""
    if planilla_id != PLANILLA_COMWARE_ID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Este endpoint es exclusivo para la planilla Comware (id={PLANILLA_COMWARE_ID}).",
        )
    datos = obtener_dashboard_planilla(db, planilla_id)
    return {
        "encontrado": True,
        "fuente": "bd",
        "kpis": datos.get("kpis"),
        "alertas": datos.get("alertas"),
        "ultima_actualizacion": datos.get("ultima_actualizacion"),
        "errores": datos.get("errores"),
    }


@router.get("/planillas/{planilla_id}/resumen-menu")
def resumen_menu_lateral(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
    forzar: bool = Query(False, description="Forzar recálculo en memoria"),
):
    """Retorna los indicadores y tarjetas de acceso para el menú lateral (drawer) de la planilla."""
    pl = db.get(InventarioPlanilla, planilla_id)
    if pl and getattr(pl, "fuente", "excel") == "app":
        return obtener_resumen_menu_app(db, planilla_id=planilla_id)

    nombre_pl = pl.nombre if pl else None
    datos = obtener_resumen_menu(planilla_id=planilla_id, planilla_nombre=nombre_pl, forzar=forzar)
    if not datos.get("encontrado"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró el archivo Excel correspondiente a la planilla {planilla_id}.",
        )
    return datos


@router.post("/planillas", response_model=PlanillaResponse, status_code=status.HTTP_201_CREATED)
def crear_planilla(datos: PlanillaCreate, db: DB, current_user: AdminIN):
    existente = db.scalar(
        select(InventarioPlanilla).where(func.upper(InventarioPlanilla.nombre) == datos.nombre.upper())
    )
    if existente:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Ya existe una planilla llamada '{datos.nombre}'.",
        )

    planilla = InventarioPlanilla(
        nombre=datos.nombre,
        descripcion=datos.descripcion,
        orden=datos.orden or 1,
        creado_por_id=current_user.id,
    )
    db.add(planilla)
    db.commit()
    db.refresh(planilla)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_CREAR_PLANILLA",
        detalle=f"Creó la planilla de inventario '{planilla.nombre}' (id={planilla.id}).",
        resultado="exitoso",
    )

    return PlanillaResponse(
        id=planilla.id,
        nombre=planilla.nombre,
        descripcion=planilla.descripcion,
        orden=planilla.orden,
        activa=planilla.activa,
        creado_en=planilla.creado_en,
        total_items=0,
        total_unidades=0,
    )


@router.put("/planillas/{planilla_id}", response_model=PlanillaResponse)
def actualizar_planilla(planilla_id: int, datos: PlanillaUpdate, db: DB, current_user: AdminIN):
    planilla = db.get(InventarioPlanilla, planilla_id)
    if not planilla:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Planilla no encontrada.")

    if datos.nombre and datos.nombre.upper() != planilla.nombre.upper():
        duplicada = db.scalar(
            select(InventarioPlanilla).where(
                func.upper(InventarioPlanilla.nombre) == datos.nombre.upper(),
                InventarioPlanilla.id != planilla_id,
            )
        )
        if duplicada:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Ya existe una planilla llamada '{datos.nombre}'.",
            )

    for campo, valor in datos.model_dump(exclude_unset=True).items():
        setattr(planilla, campo, valor)

    db.commit()
    db.refresh(planilla)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_EDITAR_PLANILLA",
        detalle=f"Actualizó la planilla de inventario '{planilla.nombre}' (id={planilla.id}).",
        resultado="exitoso",
    )

    total_items, total_unidades = _conteo_planilla(db, planilla.id)
    return PlanillaResponse(
        id=planilla.id,
        nombre=planilla.nombre,
        descripcion=planilla.descripcion,
        orden=planilla.orden,
        activa=planilla.activa,
        creado_en=planilla.creado_en,
        total_items=total_items,
        total_unidades=total_unidades,
    )


# -----------------------------------------------------------------------------
# ÍTEMS (ESTRICTAMENTE INDEPENDIENTES POR PLANILLA)
# -----------------------------------------------------------------------------
@router.get("/items", response_model=ItemListResponse)
def listar_items(
    db: DB,
    current_user: LectorIN,
    planilla_id: int = Query(..., description="ID de la planilla requerida"),
    q: Optional[str] = Query(None, description="Busca en descripción, código y marca"),
    solo_con_stock: bool = Query(False),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Lista ítems de la planilla indicada con su stock real calculado desde el kardex."""
    # Subconsulta para calcular stock exacto desde el kardex por ítem
    subq_kardex = (
        select(
            InventarioMovimiento.item_id,
            func.coalesce(
                func.sum(
                    case(
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_ENTRADA), InventarioMovimiento.cantidad),
                        (InventarioMovimiento.tipo.in_(TIPOS_MOVIMIENTO_SALIDA), -InventarioMovimiento.cantidad),
                        else_=0,
                    )
                ),
                0,
            ).label("kardex_stock"),
        )
        .group_by(InventarioMovimiento.item_id)
        .subquery()
    )

    q_str = q if isinstance(q, str) and q.strip() else None
    solo_stock = solo_con_stock if isinstance(solo_con_stock, bool) else False
    lim = limit if isinstance(limit, int) else 200
    off = offset if isinstance(offset, int) else 0

    filtros = [
        InventarioItem.eliminado_en.is_(None),
        InventarioItem.planilla_id == planilla_id,
    ]

    if solo_stock:
        filtros.append(
            func.coalesce(subq_kardex.c.kardex_stock, InventarioItem.stock_actual) > 0
        )

    if q_str:
        patron = f"%{q_str.strip().upper()}%"
        filtros.append(
            or_(
                func.upper(InventarioItem.descripcion).like(patron),
                func.upper(func.coalesce(InventarioItem.codigo, "")).like(patron),
                func.upper(InventarioItem.marca).like(patron),
            )
        )

    # Conteo total y unidades de la planilla
    total_filtro = db.scalar(
        select(func.count(InventarioItem.id))
        .outerjoin(subq_kardex, subq_kardex.c.item_id == InventarioItem.id)
        .where(*filtros)
    ) or 0

    _, total_unidades_planilla = _conteo_planilla(db, planilla_id)

    # Consulta paginada con stock de kardex
    query_items = (
        select(
            InventarioItem,
            func.coalesce(subq_kardex.c.kardex_stock, InventarioItem.stock_actual).label("stock_real"),
        )
        .options(selectinload(InventarioItem.planilla))
        .outerjoin(subq_kardex, subq_kardex.c.item_id == InventarioItem.id)
        .where(*filtros)
        .order_by(InventarioItem.descripcion)
        .limit(lim)
        .offset(off)
    )
    filas = db.execute(query_items).all()

    items_resp = [_a_item_response(it, int(stock_r)) for it, stock_r in filas]
    return ItemListResponse(
        total=total_filtro,
        total_unidades=total_unidades_planilla,
        items=items_resp,
    )


@router.get("/duplicados", response_model=DuplicadosResponse)
def revisar_duplicados(
    db: DB,
    current_user: LectorIN,
    planilla_id: int = Query(..., description="Planilla donde se evalúa el ítem"),
    descripcion: str = Query(..., min_length=1),
    codigo: Optional[str] = Query(None),
    marca: Optional[str] = Query(None),
):
    """Advierte si el ítem ya existe dentro de la misma planilla."""
    stmt = _items_vivos_stmt().where(InventarioItem.planilla_id == planilla_id)
    existentes = db.scalars(stmt).all()

    tipo, matches = buscar_duplicados(codigo, descripcion, marca, existentes)
    return DuplicadosResponse(
        tipo=tipo,
        matches=[
            DuplicadoMatch(item=_a_item_response(item), score=round(score, 3))
            for score, item in matches
        ],
    )


@router.get("/siguiente-codigo", response_model=CodigoSugeridoResponse)
def siguiente_codigo(
    db: DB,
    current_user: LectorIN,
    planilla_id: Optional[int] = Query(None, description="Planilla a la que pertenece el código"),
):
    """Sugiere el próximo código interno disponible dentro de la planilla indicada."""
    p_id = planilla_id if isinstance(planilla_id, int) else None
    codigo, anio, secuencial = _siguiente_codigo_interno(db, planilla_id=p_id)
    return CodigoSugeridoResponse(codigo=codigo, anio=anio, secuencial=secuencial, planilla_id=p_id)


@router.post("/items", response_model=ItemResponse, status_code=status.HTTP_201_CREATED)
def crear_item(datos: ItemCreate, db: DB, current_user: CurrentUser):
    planilla = db.get(InventarioPlanilla, datos.planilla_id)
    if not planilla or not planilla.activa:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La planilla indicada no existe o está inactiva.",
        )

    _verificar_codigo_disponible(db, datos.codigo, planilla_id=datos.planilla_id)

    item = InventarioItem(
        codigo=datos.codigo,
        descripcion=datos.descripcion,
        marca=datos.marca or "GENERICA",
        planilla_id=datos.planilla_id,
        stock_actual=0,
        creado_por_id=current_user.id,
    )
    db.add(item)
    db.flush()

    if datos.cantidad_inicial > 0:
        _aplicar_movimiento_atomico(
            db,
            item,
            tipo="ajuste_inicial",
            cantidad=datos.cantidad_inicial,
            usuario=current_user,
            observacion=datos.observacion or "Carga inicial del ítem.",
        )

    db.commit()
    db.refresh(item)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_CREAR_ITEM",
        detalle=(
            f"Creó el ítem '{item.descripcion}' (id={item.id}, código={item.codigo or 'N/A'}) "
            f"en la planilla '{planilla.nombre}' con stock inicial {item.stock_actual}."
        ),
        resultado="exitoso",
    )

    return _a_item_response(item)


@router.put("/items/{item_id}", response_model=ItemResponse)
def actualizar_item(item_id: int, datos: ItemUpdate, db: DB, current_user: AdminIN):
    item = _obtener_item_o_404(db, item_id)

    destino_planilla_id = datos.planilla_id or item.planilla_id
    if datos.planilla_id and datos.planilla_id != item.planilla_id:
        destino = db.get(InventarioPlanilla, datos.planilla_id)
        if not destino or not destino.activa:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La planilla de destino no existe o está inactiva.",
            )

    if "codigo" in datos.model_fields_set and datos.codigo != item.codigo:
        _verificar_codigo_disponible(db, datos.codigo, planilla_id=destino_planilla_id, excluir_id=item.id)

    cambios = datos.model_dump(exclude_unset=True)
    for campo, valor in cambios.items():
        setattr(item, campo, valor)

    db.commit()
    db.refresh(item)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_EDITAR_ITEM",
        detalle=(
            f"Editó el ítem de inventario id={item.id} ('{item.descripcion}'). "
            f"Campos modificados: {', '.join(cambios.keys()) or 'ninguno'}."
        ),
        resultado="exitoso",
    )

    stock_kardex = _calcular_stock_kardex(db, item.id)
    return _a_item_response(item, stock_kardex)


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_item(item_id: int, db: DB, current_user: AdminIN):
    """Soft-delete: el ítem deja de listarse pero su kardex se conserva."""
    item = _obtener_item_o_404(db, item_id)
    descripcion = item.descripcion
    item.eliminado_en = datetime.now()
    db.commit()

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_ELIMINAR_ITEM",
        detalle=f"Eliminó (soft-delete) el ítem de inventario id={item_id} ('{descripcion}').",
        resultado="exitoso",
    )
    return None


@router.post("/items/{item_id}/foto", response_model=ItemResponse)
async def subir_foto_item(item_id: int, db: DB, current_user: CurrentUser, file: UploadFile):
    """Adjunta o reemplaza la foto de referencia del ítem."""
    item = _obtener_item_o_404(db, item_id)
    public_id_anterior = item.foto_public_id

    resultado = await upload_foto_inventario(file)
    item.foto_referencia_url = resultado.secure_url
    item.foto_public_id = resultado.public_id
    db.commit()
    db.refresh(item)

    if public_id_anterior:
        await eliminar_archivo_cloudinary(public_id_anterior)

    stock_kardex = _calcular_stock_kardex(db, item.id)
    return _a_item_response(item, stock_kardex)


# -----------------------------------------------------------------------------
# MOVIMIENTOS / KARDEX (CONECTADO Y ATÓMICO)
# -----------------------------------------------------------------------------
@router.post(
    "/items/{item_id}/movimientos",
    response_model=MovimientoResponse,
    status_code=status.HTTP_201_CREATED,
)
def registrar_movimiento(
    item_id: int, datos: MovimientoCreate, db: DB, current_user: CurrentUser
):
    """
    Registra una entrada o salida en el kardex y actualiza el stock del ítem
    en una sola transacción atómica con bloqueo select for update.
    """
    item = _obtener_item_o_404(db, item_id, for_update=True)
    movimiento = _aplicar_movimiento_atomico(
        db,
        item,
        tipo=datos.tipo,
        cantidad=datos.cantidad,
        usuario=current_user,
        observacion=datos.observacion,
    )
    db.commit()
    db.refresh(movimiento)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_MOVIMIENTO",
        detalle=(
            f"Registró {datos.tipo} de {datos.cantidad} unidades en '{item.descripcion}' "
            f"(Planilla: {item.planilla.nombre if item.planilla else item.planilla_id}). "
            f"Stock resultante: {movimiento.stock_resultante}."
        ),
        resultado="exitoso",
    )

    return _a_movimiento_response(movimiento, usuario_nombre=current_user.nombre)


@router.get("/items/{item_id}/kardex", response_model=KardexResponse)
def obtener_kardex(item_id: int, db: DB, current_user: LectorIN):
    item = _obtener_item_o_404(db, item_id)
    stock_kardex = _calcular_stock_kardex(db, item.id)

    filas = db.execute(
        select(InventarioMovimiento, Usuario.nombre)
        .join(Usuario, Usuario.id == InventarioMovimiento.usuario_id)
        .where(InventarioMovimiento.item_id == item_id)
        .order_by(InventarioMovimiento.fecha.desc(), InventarioMovimiento.id.desc())
    ).all()

    return KardexResponse(
        item=_a_item_response(item, stock_kardex),
        movimientos=[_a_movimiento_response(mov, nombre) for mov, nombre in filas],
    )


# -----------------------------------------------------------------------------
# REPORTE INDEPENDIENTE POR PLANILLA / GLOBAL
# -----------------------------------------------------------------------------
@router.get("/reportes/global", response_model=ReporteGlobalResponse)
def reporte_global(
    db: DB,
    current_user: LectorIN,
    planilla_id: Optional[int] = Query(None, description="Filtra reporte por planilla específica"),
):
    """
    Reporte consolidado que desglosa cada planilla con su total real de unidades
    e ítems, o filtra exclusivamente por la planilla indicada sin mezclar datos.
    """
    stmt_planillas = select(InventarioPlanilla).where(InventarioPlanilla.activa.is_(True)).order_by(InventarioPlanilla.orden, InventarioPlanilla.id)
    if planilla_id:
        stmt_planillas = stmt_planillas.where(InventarioPlanilla.id == planilla_id)

    planillas = db.scalars(stmt_planillas).all()
    por_planilla: List[PlanillaResumen] = []

    for p in planillas:
        n_items, unidades = _conteo_planilla(db, p.id)
        # Ítems en cero en esta planilla
        en_cero = db.scalar(
            select(func.count(InventarioItem.id)).where(
                InventarioItem.planilla_id == p.id,
                InventarioItem.eliminado_en.is_(None),
                InventarioItem.stock_actual == 0,
            )
        ) or 0

        por_planilla.append(
            PlanillaResumen(
                planilla_id=p.id,
                planilla_nombre=p.nombre,
                orden=p.orden,
                total_items=n_items,
                total_unidades=unidades,
                items_en_cero=en_cero,
            )
        )

    # Conteo de movimientos
    stmt_movs = select(func.count(InventarioMovimiento.id))
    if planilla_id:
        stmt_movs = (
            stmt_movs.select_from(InventarioMovimiento)
            .join(InventarioItem, InventarioItem.id == InventarioMovimiento.item_id)
            .where(InventarioItem.planilla_id == planilla_id)
        )
    total_movimientos = db.scalar(stmt_movs) or 0

    return ReporteGlobalResponse(
        total_items=sum(p.total_items for p in por_planilla),
        total_unidades=sum(p.total_unidades for p in por_planilla),
        items_en_cero=sum(p.items_en_cero for p in por_planilla),
        total_movimientos=total_movimientos,
        por_planilla=por_planilla,
    )


# -----------------------------------------------------------------------------
# VISOR Y BÚSQUEDA EXCEL (DESDE backend/data/migracion_inventario/)
# -----------------------------------------------------------------------------
@router.get("/excel", response_model=ExcelContenidoResponse)
def leer_excel_inventario(
    current_user: LectorIN,
    db: DB,
    hoja: Optional[str] = Query(None, description="Nombre de la hoja a consultar"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    planilla_id: Optional[int] = Query(None, description="ID de la planilla activa"),
    planilla_nombre: Optional[str] = Query(None, description="Nombre de la planilla activa"),
    archivo: Optional[str] = Query(None, description="Nombre de archivo específico"),
    forzar: bool = Query(False, description="Forzar recarga en memoria"),
    serial_filtro: Optional[str] = Query(None, description="Filtro directo por serial"),
    fila_filtro: Optional[int] = Query(None, description="Filtro por fila de Excel"),
    q: Optional[str] = Query(None, description="Búsqueda simple en servidor (serial, descripción, técnico)"),
    estado: Optional[str] = Query(None, description="Filtro de estado en servidor (todos, bodega, salida, prestamo)"),
):
    """Retorna una página (50/100 filas) del Excel o de inventario_registros si es app-managed."""
    nombre_pl = planilla_nombre
    pl = db.get(InventarioPlanilla, planilla_id) if planilla_id else None
    if pl and not nombre_pl:
        nombre_pl = pl.nombre

    if pl and getattr(pl, "fuente", "excel") == "app" and not archivo:
        return obtener_datos_app_desde_bd(
            db,
            planilla_id=pl.id,
            hoja=hoja,
            limit=limit,
            offset=offset,
            serial_filtro=serial_filtro,
            fila_filtro=fila_filtro,
            q=q,
            estado=estado,
        )

    datos = obtener_datos_inventario_excel(
        planilla_id=planilla_id,
        planilla_nombre=nombre_pl,
        archivo=archivo,
        hoja=hoja,
        limit=limit,
        offset=offset,
        forzar_recarga=forzar,
        q=q,
        estado=estado,
    )
    return datos


@router.get("/buscar", response_model=BusquedaResultadoResponse)
def buscar_en_excel_endpoint(
    current_user: LectorIN,
    db: DB,
    hoja: Optional[str] = Query(None),
    serial: Optional[str] = Query(None),
    oficina: Optional[str] = Query(None),
    tecnico: Optional[str] = Query(None),
    fecha: Optional[str] = Query(None),
    planilla_id: Optional[int] = Query(None),
    planilla_nombre: Optional[str] = Query(None),
    archivo: Optional[str] = Query(None),
):
    """Busca en el archivo Excel de la planilla activa por serial, oficina, técnico o fecha."""
    nombre_pl = planilla_nombre
    pl = db.get(InventarioPlanilla, planilla_id) if planilla_id else None
    if pl and not nombre_pl:
        nombre_pl = pl.nombre

    if pl and getattr(pl, "fuente", "excel") == "app" and not archivo:
        return buscar_en_app_desde_bd(
            db,
            planilla_id=pl.id,
            hoja=hoja,
            serial=serial,
            oficina=oficina,
            tecnico=tecnico,
            fecha=fecha,
        )

    return buscar_en_excel(
        hoja=hoja,
        serial=serial,
        oficina=oficina,
        tecnico=tecnico,
        fecha=fecha,
        planilla_id=planilla_id,
        planilla_nombre=nombre_pl,
        archivo=archivo,
    )


@router.post("/salidas", response_model=SalidaRegistroResponse, status_code=status.HTTP_201_CREATED)
def guardar_salida_registro(
    datos: SalidaRegistroCreate,
    db: DB,
    current_user: CurrentUser,
):
    """Guarda un registro de salida de inventario."""
    registro = InventarioSalidaRegistro(
        serial=datos.serial,
        oficina=datos.oficina,
        tecnico=datos.tecnico,
        fecha_busqueda=datos.fecha_busqueda,
        orden=datos.orden,
        oficina_instalada=datos.oficina_instalada,
        fecha=datos.fecha,
        observaciones=datos.observaciones,
        creado_por_id=current_user.id,
    )
    db.add(registro)
    db.commit()
    db.refresh(registro)

    registrar_auditoria(
        db,
        actor=current_user,
        usuario_objetivo=None,
        accion="INVENTARIO_REGISTRO_SALIDA",
        detalle=f"Registró salida orden '{registro.orden}' hacia '{registro.oficina_instalada}' (Serial: {registro.serial or 'N/A'}).",
        resultado="exitoso",
    )
    return registro


@router.get("/salidas", response_model=List[SalidaRegistroResponse])
def listar_salidas_registradas(
    db: DB,
    current_user: LectorIN,
    limit: int = Query(100, ge=1, le=500),
):
    """Lista las salidas de inventario registradas recientemente."""
    stmt = (
        select(InventarioSalidaRegistro)
        .order_by(InventarioSalidaRegistro.id.desc())
        .limit(limit)
    )
    return db.scalars(stmt).all()


@router.get("/planillas/{planilla_id}/lectura-inteligente")
def lectura_inteligente_planilla(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
):
    """
    Lectura inteligente determinística del estado del inventario.
    Piloto controlado: activo exclusivamente para CI FR - INVENTARIO MANTENIMIENTO 2026 (planilla_id = 1).
    """
    return obtener_lectura_inteligente_mantenimiento(db, planilla_id)


# -----------------------------------------------------------------------------
# ENDPOINTS OPTIMIZADOS MANTENIMIENTO 2026 (PLANILLA 1)
# -----------------------------------------------------------------------------

@router.get("/planillas/{planilla_id}/excel-resumen")
def resumen_excel_planilla(
    planilla_id: int,
    current_user: LectorIN,
):
    """Retorna los 4 indicadores del encabezado y números para las tarjetas resumen de Mantenimiento 2026."""
    if planilla_id != PLANILLA_PILOTO_EXCEL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Este módulo optimizado está disponible únicamente para Mantenimiento 2026 (planilla {PLANILLA_PILOTO_EXCEL}).",
        )
    return obtener_resumen_mantenimiento(planilla_id)


@router.get("/planillas/{planilla_id}/excel-vista")
def vista_excel_planilla(
    planilla_id: int,
    current_user: LectorIN,
    vista: str = Query(..., description="cantidad_total | salidas | prestamos | compras"),
    q: Optional[str] = Query(None, description="Búsqueda por texto"),
    filtro_estado: Optional[str] = Query(None, description="Filtro estado para salidas (instalada/pendiente/devuelta/danada)"),
    filtro_tecnico: Optional[str] = Query(None, description="Filtro técnico para salidas"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
):
    """Retorna los datos de una vista específica de Mantenimiento 2026 con filtros y paginación en servidor."""
    if planilla_id != PLANILLA_PILOTO_EXCEL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Este módulo optimizado está disponible únicamente para Mantenimiento 2026 (planilla {PLANILLA_PILOTO_EXCEL}).",
        )
    return obtener_vista_mantenimiento(
        planilla_id=planilla_id,
        vista=vista,
        q=q,
        filtro_estado=filtro_estado,
        filtro_tecnico=filtro_tecnico,
        page=page,
        page_size=page_size,
    )


@router.get("/planillas/{planilla_id}/excel-tecnicos")
def tecnicos_excel_planilla(
    planilla_id: int,
    current_user: LectorIN,
):
    """Retorna la lista de técnicos activos con préstamos para el slider/carrusel."""
    if planilla_id != PLANILLA_PILOTO_EXCEL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Este módulo optimizado está disponible únicamente para Mantenimiento 2026 (planilla {PLANILLA_PILOTO_EXCEL}).",
        )
    return obtener_tecnicos_mantenimiento(planilla_id)


@router.get("/planillas/{planilla_id}/excel-tecnicos/{nombre_hoja}")
def detalle_tecnico_excel_planilla(
    planilla_id: int,
    nombre_hoja: str,
    current_user: LectorIN,
    q: Optional[str] = Query(None, description="Búsqueda por texto"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
):
    """Retorna el detalle de préstamos de un técnico específico. Rechaza hojas no autorizadas con 404."""
    if planilla_id != PLANILLA_PILOTO_EXCEL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Este módulo optimizado está disponible únicamente para Mantenimiento 2026 (planilla {PLANILLA_PILOTO_EXCEL}).",
        )
    return obtener_detalle_tecnico_mantenimiento(
        planilla_id=planilla_id,
        nombre_hoja=nombre_hoja,
        q=q,
        page=page,
        page_size=page_size,
    )



# ═══════════════════════════════════════════════════════════════════════════════
# ENDPOINTS APP-MANAGED (Comware y futuras planillas con fuente='app')
# ═══════════════════════════════════════════════════════════════════════════════


def _verificar_planilla_app(db: Session, planilla_id: int) -> None:
    """Lanza 400 si la planilla no es app-managed."""
    fuente = db.execute(
        text("SELECT fuente FROM inventario_planillas WHERE id = :id"),
        {"id": planilla_id},
    ).scalar()
    if fuente != "app":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Esta planilla no es app-managed. Los movimientos se gestionan por Excel.",
        )


# ── Catálogo / autocomplete ──────────────────────────────────────────────────

@router.get("/planillas/{planilla_id}/catalogo")
def obtener_catalogo(planilla_id: int, db: DB, current_user: LectorIN):
    """Lista de descripciones únicas con stock y sugerencia de tipo serial."""
    _verificar_planilla_app(db, planilla_id)
    return calcular_catalogo(db, planilla_id)


@router.get("/planillas/{planilla_id}/tecnicos")
def obtener_tecnicos(planilla_id: int, db: DB, current_user: LectorIN):
    """Lista de técnicos únicos que han tenido salidas."""
    _verificar_planilla_app(db, planilla_id)
    return calcular_tecnicos(db, planilla_id)


# ── Resumen app ──────────────────────────────────────────────────────────────

@router.get("/planillas/{planilla_id}/resumen-app")
def resumen_planilla_app_endpoint(planilla_id: int, db: DB, current_user: LectorIN):
    """Resumen de conteos actuales leyendo de inventario_registros."""
    _verificar_planilla_app(db, planilla_id)
    return calcular_resumen_app(db, planilla_id)


# ── Entrada ──────────────────────────────────────────────────────────────────

@router.post("/planillas/{planilla_id}/entradas", response_model=OperacionResponse, status_code=201)
def endpoint_entrada(planilla_id: int, datos: EntradaCreate, db: DB, current_user: AdminIN):
    """Registra una entrada (ingreso a bodega). AdminIN requerido."""
    _verificar_planilla_app(db, planilla_id)
    try:
        registros, resumen = registrar_entrada(db, planilla_id, datos, current_user.id)
        db.commit()
        invalidar_caches_planilla(planilla_id)
        from app.schemas.inventario_comware import RegistroResponse
        return OperacionResponse(
            ok=True,
            mensaje=f"Entrada registrada: {len(registros)} unidad(es) ingresada(s) a bodega.",
            resumen=resumen,
            registros=[RegistroResponse.model_validate(r) for r in registros],
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al registrar entrada: {exc}") from exc


# ── Salida ───────────────────────────────────────────────────────────────────

@router.post("/planillas/{planilla_id}/salidas", response_model=OperacionResponse, status_code=201)
def endpoint_salida(planilla_id: int, datos: SalidaCreate, db: DB, current_user: AdminIN):
    """Despacha equipos: mueve filas de stock a pendiente. AdminIN requerido."""
    _verificar_planilla_app(db, planilla_id)
    try:
        registros, resumen = registrar_salida(db, planilla_id, datos, current_user.id)
        db.commit()
        invalidar_caches_planilla(planilla_id)
        from app.schemas.inventario_comware import RegistroResponse
        return OperacionResponse(
            ok=True,
            mensaje=f"Salida registrada: {len(registros)} unidad(es) despachada(s) a {datos.tecnico.upper()}.",
            resumen=resumen,
            registros=[RegistroResponse.model_validate(r) for r in registros],
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al registrar salida: {exc}") from exc


# ── Instalación ──────────────────────────────────────────────────────────────

@router.post("/planillas/{planilla_id}/salidas/instalar", response_model=OperacionResponse)
def endpoint_instalar(planilla_id: int, datos: InstalacionCreate, db: DB, current_user: AdminIN):
    """Marca salidas pendientes como instaladas. AdminIN requerido."""
    _verificar_planilla_app(db, planilla_id)
    try:
        registros, resumen = registrar_instalacion(db, planilla_id, datos, current_user.id)
        db.commit()
        invalidar_caches_planilla(planilla_id)
        from app.schemas.inventario_comware import RegistroResponse
        return OperacionResponse(
            ok=True,
            mensaje=f"Instalación registrada: {len(registros)} unidad(es) instalada(s).",
            resumen=resumen,
            registros=[RegistroResponse.model_validate(r) for r in registros],
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al registrar instalación: {exc}") from exc


# ── Devolución ───────────────────────────────────────────────────────────────

@router.post(
    "/planillas/{planilla_id}/salidas/{registro_id}/devolver",
    response_model=OperacionResponse,
)
def endpoint_devolver(
    planilla_id: int, registro_id: int, datos: DevolucionCreate, db: DB, current_user: AdminIN
):
    """Devuelve una salida pendiente a bodega. AdminIN requerido."""
    _verificar_planilla_app(db, planilla_id)
    try:
        reg, resumen = devolver_a_bodega(db, planilla_id, registro_id, datos.motivo, current_user.id)
        db.commit()
        invalidar_caches_planilla(planilla_id)
        from app.schemas.inventario_comware import RegistroResponse
        return OperacionResponse(
            ok=True,
            mensaje=f"Registro #{registro_id} devuelto a bodega.",
            resumen=resumen,
            registros=[RegistroResponse.model_validate(reg)],
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al devolver a bodega: {exc}") from exc


# ── Anulación ────────────────────────────────────────────────────────────────

@router.post(
    "/planillas/{planilla_id}/entradas/{registro_id}/anular",
    response_model=OperacionResponse,
)
def endpoint_anular(
    planilla_id: int, registro_id: int, datos: AnulacionCreate, db: DB, current_user: AdminIN
):
    """Anula una entrada en stock (soft-delete). AdminIN requerido."""
    _verificar_planilla_app(db, planilla_id)
    try:
        reg, resumen = anular_entrada(db, planilla_id, registro_id, datos.motivo, current_user.id)
        db.commit()
        invalidar_caches_planilla(planilla_id)
        from app.schemas.inventario_comware import RegistroResponse
        return OperacionResponse(
            ok=True,
            mensaje=f"Entrada #{registro_id} anulada.",
            resumen=resumen,
            registros=[RegistroResponse.model_validate(reg)],
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al anular entrada: {exc}") from exc


# ── Historial de movimientos ─────────────────────────────────────────────────

@router.get("/planillas/{planilla_id}/movimientos")
def endpoint_movimientos(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Lista el historial de movimientos (paginado). LectorIN requerido."""
    offset = (page - 1) * page_size
    total = db.execute(
        text("SELECT COUNT(*) FROM inventario_historial_movimientos WHERE planilla_id = :pid"),
        {"pid": planilla_id},
    ).scalar() or 0

    rows = db.execute(
        text(
            "SELECT id, planilla_id, tipo, usuario_id, fecha, "
            "detalle_items, datos_despacho, motivo, resumen_texto "
            "FROM inventario_historial_movimientos "
            "WHERE planilla_id = :pid "
            "ORDER BY fecha DESC "
            "LIMIT :limit OFFSET :offset"
        ),
        {"pid": planilla_id, "limit": page_size, "offset": offset},
    ).fetchall()

    movimientos = [
        {
            "id": r[0], "planilla_id": r[1], "tipo": r[2], "usuario_id": r[3],
            "fecha": r[4].isoformat() if r[4] else None,
            "detalle_items": r[5], "datos_despacho": r[6],
            "motivo": r[7], "resumen_texto": r[8],
        }
        for r in rows
    ]
    return {"total": total, "page": page, "page_size": page_size, "movimientos": movimientos}


# ═══════════════════════════════════════════════════════════════════════════════
# EXCEL VIVO: ESTADO, DESCARGA Y REGENERACIÓN
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/planillas/{planilla_id}/excel/estado")
def estado_sincronizacion_excel(planilla_id: int, current_user: LectorIN):
    """Retorna el estado de sincronización del Excel vivo de la planilla."""
    return obtener_estado_sincronizacion(planilla_id)


@router.get("/planillas/{planilla_id}/excel/descargar")
def descargar_excel_planilla(planilla_id: int, db: DB, current_user: LectorIN):
    """Descarga el Excel actualizado bajo demanda: regenera solo si hubo movimientos desde la última descarga."""
    pl = db.get(InventarioPlanilla, planilla_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Planilla no encontrada.")

    regenerado = False
    if getattr(pl, "fuente", "excel") == "app":
        ruta, regenerado = obtener_o_generar_excel_vivo_bajo_demanda(db, planilla_id)
    else:
        ruta, _ = resolver_ruta_excel(planilla_id=planilla_id, planilla_nombre=pl.nombre)

    if not ruta or not os.path.exists(ruta):
        raise HTTPException(
            status_code=404,
            detail=f"No se encontró un archivo Excel disponible para '{pl.nombre}'.",
        )

    return FileResponse(
        path=ruta,
        filename=os.path.basename(ruta),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "X-Excel-Regenerado": "true" if regenerado else "false",
            "Access-Control-Expose-Headers": "X-Excel-Regenerado",
        },
    )


@router.post("/planillas/{planilla_id}/excel/regenerar")
def regenerar_excel_endpoint(planilla_id: int, current_user: AdminIN):
    """Regenera manualmente el Excel vivo de la planilla app-managed. AdminIN requerido."""
    return regenerar_excel_planilla(planilla_id, "regeneracion_manual")


# ═══════════════════════════════════════════════════════════════════════════════
# CARGA / REEMPLAZO MASIVO DE EXCEL POR PLANILLA
# ═══════════════════════════════════════════════════════════════════════════════

class AplicarExcelRequest(BaseModel):
    token: str


@router.post("/planillas/{planilla_id}/excel/previsualizar")
async def previsualizar_excel_endpoint(
    planilla_id: int,
    db: DB,
    current_user: AdminIN,
    file: UploadFile = File(...),
):
    """Valida estructura, calcula resumen/diffs/advertencias y guarda token por 15 min sin tocar inventario."""
    contenido = await file.read()
    return previsualizar_excel_planilla(
        db=db,
        planilla_id=planilla_id,
        contenido_bytes=contenido,
        nombre_archivo=file.filename or "archivo.xlsx",
        usuario_id=current_user.id,
    )


@router.post("/planillas/{planilla_id}/excel/aplicar", status_code=202)
def aplicar_excel_endpoint(
    planilla_id: int,
    body: AplicarExcelRequest,
    background_tasks: BackgroundTasks,
    db: DB,
    current_user: AdminIN,
):
    """Inicia el reemplazo completo del inventario con el token de vista previa.

    Responde de inmediato (202, estado 'aplicando'); el reemplazo corre en segundo
    plano y su avance se consulta en GET .../excel/aplicar/{token}/estado.
    """
    res = iniciar_aplicacion_excel(db=db, planilla_id=planilla_id, token=body.token)
    background_tasks.add_task(
        ejecutar_aplicacion_excel,
        planilla_id,
        body.token,
        current_user.id,
        current_user.nombre,
    )
    return res


@router.get("/planillas/{planilla_id}/excel/aplicar/{token}/estado")
def estado_aplicacion_excel_endpoint(
    planilla_id: int,
    token: str,
    db: DB,
    current_user: AdminIN,
):
    """Estado de una carga en curso: aplicando | aplicada | error (con motivo corto)."""
    return obtener_estado_aplicacion(db=db, planilla_id=planilla_id, token=token)


@router.get("/planillas/{planilla_id}/excel/cargas")
def listar_cargas_excel_endpoint(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
):
    """Historial de cargas de Excel realizadas en la planilla (sin exponer blobs pesados)."""
    return listar_cargas_planilla(db=db, planilla_id=planilla_id)


# ═══════════════════════════════════════════════════════════════════════════════
# DASHBOARD INDEPENDIENTE POR PLANILLA
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/planillas/{planilla_id}/info")
def info_planilla_endpoint(planilla_id: int, db: DB, current_user: LectorIN):
    """Nombre y color de la planilla (encabezado del dashboard), sin cálculos."""
    return obtener_info_planilla(db, planilla_id)


@router.get("/planillas/{planilla_id}/dashboard")
def dashboard_planilla_endpoint(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
    desde: Optional[date] = Query(None, description="Fecha inicial YYYY-MM-DD"),
    hasta: Optional[date] = Query(None, description="Fecha final YYYY-MM-DD"),
    producto: Optional[str] = Query(None),
    tecnico: Optional[str] = Query(None),
    oficina: Optional[str] = Query(None),
    forzar: bool = Query(False),
):
    """Dashboard analítico aislado e independiente para cada planilla."""
    return obtener_dashboard_planilla(
        db=db,
        planilla_id=planilla_id,
        desde=desde,
        hasta=hasta,
        producto=producto,
        tecnico=tecnico,
        oficina=oficina,
        forzar=forzar,
    )


@router.get("/planillas/{planilla_id}/errores")
def errores_planilla_endpoint(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
    desde: Optional[date] = Query(None),
    hasta: Optional[date] = Query(None),
    producto: Optional[str] = Query(None),
    tecnico: Optional[str] = Query(None),
    oficina: Optional[str] = Query(None),
    forzar: bool = Query(False),
):
    """Errores del inventario E01–E13: totales por gravedad y tabla código | error | filas."""
    filtros = normalizar_filtros(desde, hasta, producto, tecnico, oficina)
    return obtener_errores_planilla(db, planilla_id, filtros, forzar=forzar)


@router.get("/planillas/{planilla_id}/errores/{codigo}")
def filas_error_endpoint(
    planilla_id: int,
    codigo: str,
    db: DB,
    current_user: LectorIN,
    desde: Optional[date] = Query(None),
    hasta: Optional[date] = Query(None),
    producto: Optional[str] = Query(None),
    tecnico: Optional[str] = Query(None),
    oficina: Optional[str] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=2000),
):
    """Filas de un error: fila Excel, serial, descripción, campo y problema."""
    filtros = normalizar_filtros(desde, hasta, producto, tecnico, oficina)
    return obtener_filas_error(db, planilla_id, codigo, filtros, offset=offset, limit=limit)


@router.get("/planillas/{planilla_id}/informe.pdf")
def informe_pdf_endpoint(
    planilla_id: int,
    db: DB,
    current_user: LectorIN,
    desde: Optional[date] = Query(None),
    hasta: Optional[date] = Query(None),
    producto: Optional[str] = Query(None),
    tecnico: Optional[str] = Query(None),
    oficina: Optional[str] = Query(None),
):
    """Informe único en PDF (dashboard + errores). Respeta los filtros activos; se genera al descargar."""
    pl = db.get(InventarioPlanilla, planilla_id)
    if not pl or not pl.activa:
        raise HTTPException(status_code=404, detail="Planilla no encontrada o inactiva.")
    usuario = current_user.nombre or current_user.correo  # quien tiene la sesión iniciada
    filtros = {"desde": desde, "hasta": hasta, "producto": producto, "tecnico": tecnico, "oficina": oficina}
    contenido, metricas = generar_informe_pdf(db, planilla_id, usuario, filtros)
    nombre = nombre_archivo_pdf(pl)
    return Response(
        content=contenido,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{nombre}"',
            "Access-Control-Expose-Headers": "Content-Disposition, X-Informe-Paginas, X-Informe-Segundos",
            "X-Informe-Paginas": str(metricas["paginas"]),
            "X-Informe-Segundos": str(metricas["segundos"]),
        },
    )


