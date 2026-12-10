from datetime import date, datetime
from typing import Any, Dict, List, Optional
from pydantic import BaseModel


class SalidaRegistroCreate(BaseModel):
    # Campos opcionales del formulario previo de búsqueda
    serial: Optional[str] = None
    oficina: Optional[str] = None
    tecnico: Optional[str] = None
    fecha_busqueda: Optional[str] = None

    # Campos del formulario de salida
    orden: Optional[str] = None
    oficina_instalada: Optional[str] = None
    fecha: Optional[date] = None

    observaciones: Optional[str] = None


class SalidaRegistroResponse(BaseModel):
    id: int
    serial: Optional[str] = None
    oficina: Optional[str] = None
    tecnico: Optional[str] = None
    fecha_busqueda: Optional[str] = None
    orden: Optional[str] = None
    oficina_instalada: Optional[str] = None
    fecha: Optional[date] = None
    observaciones: Optional[str] = None
    creado_por_id: Optional[int] = None
    creado_en: datetime

    class Config:
        from_attributes = True


class ExcelHojaInfo(BaseModel):
    nombre: str
    columnas: List[str]
    total_filas: int


class ExcelContenidoResponse(BaseModel):
    existe: bool
    archivo: str
    # Planillas de la app: fecha de la última carga (dd/mm/aaaa hh:mm, Bogotá) y
    # filtros rápidos por ESTADO con su conteo
    archivo_fecha_carga: Optional[str] = None
    filtros_estado: List[Dict[str, Any]] = []
    hojas: List[str]
    hojas_meta: Dict[str, Any] = {}
    hoja_activa: Optional[str] = None
    hoja_vacia: bool = False
    columnas: List[str] = []
    total_filas: int = 0
    limit: int = 50
    offset: int = 0
    filas: List[Dict[str, Any]] = []
    mensaje: Optional[str] = None


class BusquedaResultadoResponse(BaseModel):
    total_encontrados: int
    hoja: str
    criterios: Dict[str, Optional[str]]
    resultados: List[Dict[str, Any]]
