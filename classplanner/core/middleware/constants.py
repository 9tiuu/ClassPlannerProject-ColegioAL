# https://github.com/shoutit/shoutit-api/blob/a5cea9b764a2e1dcb3a1b8f90b89f8501d743b45/src/common/constants.py#L302
# https://www.curriculumnacional.cl/Curriculum/Planes_Estudio
# https://www.curriculumnacional.cl/Curriculum/Bases_Curriculares
from django.db.models.query import QuerySet
from classplanner.models import AnioPlanificacion, AreasPlanesDiferenciales, NombresAsignatura, Asignatura, Curso, PlanDeEstudio

periodo_actual = AnioPlanificacion.objects.filter(activo=True).first()
planesDiferenciales = AreasPlanesDiferenciales.objects.all()
asignatura = NombresAsignatura.objects.all()

AREAS_PLAN_DIFERENCIADO = {}
for plan in list(planesDiferenciales.values_list('nombre',flat=True)):
    AREAS_PLAN_DIFERENCIADO[plan] = plan

asignaturas = Asignatura.objects.all()
cursos = Curso.objects.filter(anio_planificacion=periodo_actual)
niveles = Curso.Nivel
planes = PlanDeEstudio.objects.all()

# Horas dictadas por MINEDUC
asigns_1_4_b = {}
asigns_5_6_b = {}
asigns_7_8_b = {}
asigns_1_2_m = {}
asigns_3_m = {}
asigns_4_m = {}

for c in list(cursos):
    asignaturas_plan = planes.filter(curso_id=c).values_list('asignatura_id__nombres_asignatura_id__nombre', flat=True)
    for asig in list(asignaturas_plan):
        if asig not in asigns_1_4_b.keys() and (
            c.nivel == niveles.PRIMERO or
            c.nivel == niveles.SEGUNDO or
            c.nivel == niveles.TERCERO or
            c.nivel == niveles.CUARTO
        ):
            asigns_1_4_b[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)

        if asig not in asigns_5_6_b.keys() and (
            c.nivel == niveles.QUINTO or
            c.nivel == niveles.SEXTO
        ):
            asigns_5_6_b[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)

        if asig not in asigns_7_8_b.keys() and (
            c.nivel == niveles.SEPTIMO or
            c.nivel == niveles.OCTAVO
        ):
            asigns_7_8_b[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)

        if asig not in asigns_1_2_m.keys() and (
            c.nivel == niveles.PRIMERO_MEDIO or
            c.nivel == niveles.SEGUNDO_MEDIO
        ):
            asigns_1_2_m[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)

        if asig not in asigns_3_m.keys() and (
            c.nivel == niveles.TERCERO_MEDIO
        ):
            asigns_3_m[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)

        if asig not in asigns_4_m.keys() and (
            c.nivel == niveles.CUARTO_MEDIO
        ):
            asigns_4_m[asig] = int(asignaturas.filter(nombres_asignatura_id__nombre=asig).get().horas_mineduc)