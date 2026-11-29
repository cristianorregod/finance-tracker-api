"""Default category tree every new user starts with (design doc, section 7).

The names are user-facing data in Spanish and can be edited by each user afterwards.
"""

from dataclasses import dataclass

from app.categories.domain import CategoryKind


@dataclass(frozen=True, slots=True)
class DefaultGroup:
    name: str
    kind: CategoryKind
    children: tuple[str, ...] = ()


_INCOME = CategoryKind.INCOME
_EXPENSE = CategoryKind.EXPENSE

DEFAULT_CATEGORY_TREE: tuple[DefaultGroup, ...] = (
    DefaultGroup(
        "Ingresos",
        _INCOME,
        (
            "Salario",
            "Honorarios",
            "Rendimientos",
            "Ventas",
            "Regalos recibidos",
            "Otros ingresos",
        ),
    ),
    DefaultGroup(
        "Vivienda",
        _EXPENSE,
        (
            "Arriendo",
            "Administración",
            "Servicios públicos",
            "Internet y telefonía",
            "Mantenimiento",
        ),
    ),
    DefaultGroup("Alimentación", _EXPENSE, ("Mercado", "Restaurantes", "Domicilios")),
    DefaultGroup(
        "Transporte",
        _EXPENSE,
        (
            "Combustible",
            "Taxi y transporte público",
            "Parqueaderos y peajes",
            "Mantenimiento del vehículo",
            "SOAT y seguros del vehículo",
        ),
    ),
    DefaultGroup("Salud", _EXPENSE, ("Medicina prepagada y EPS", "Medicamentos", "Consultas")),
    DefaultGroup("Educación", _EXPENSE, ("Colegio y jardín", "Cursos")),
    DefaultGroup("Familia e hijos", _EXPENSE, ("Cuidado", "Ropa y artículos")),
    DefaultGroup("Personal", _EXPENSE, ("Ropa", "Cuidado personal", "Gimnasio")),
    DefaultGroup("Entretenimiento", _EXPENSE, ("Suscripciones", "Salidas", "Hobbies", "Viajes")),
    DefaultGroup("Regalos y donaciones", _EXPENSE),
    DefaultGroup(
        "Créditos", _EXPENSE, ("Vehículo", "Libre inversión", "Vivienda", "Otros créditos")
    ),
    DefaultGroup(
        "Costos financieros",
        _EXPENSE,
        ("Intereses", "Cuota de manejo", "Seguros deudores", "4x1000", "Comisiones"),
    ),
    DefaultGroup("Impuestos", _EXPENSE),
    DefaultGroup("Otros gastos", _EXPENSE),
)
