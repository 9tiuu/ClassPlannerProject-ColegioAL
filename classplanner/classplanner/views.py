import logging

from django.forms import ValidationError
from django.http import request, FileResponse, Http404, HttpResponse
from django.core.exceptions import PermissionDenied, BadRequest
from django.shortcuts import render, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.views.generic.edit import CreateView, UpdateView, DeleteView
from django.views.generic.list import ListView
from django.views.generic.detail import DetailView
from django.views import View
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.db.models.deletion import RestrictedError
from django.db.models import Case, F, IntegerField, OuterRef, Subquery, When, Avg, Value
from django.db.models.functions import Coalesce
from collections import Counter, defaultdict
from datetime import datetime
from django.conf import settings
import ast
import json
import re
from math import floor
from pathlib import Path

from easyaudit.models import CRUDEvent, LoginEvent
from .models import Rol, Usuario, NombresAsignatura, AreasPlanesDiferenciales, Asignatura, PlanDeEstudio, Curso, Estudiante, Aula, PromedioAsignatura, CargaHoraria, Bloque, BloqueDeClase, Horario, BloqueNoLectivo, AnioPlanificacion
from .forms import (
    RolForm, UsuarioForm, UserUpdateForm,
    PlanDeEstudioCreateForm, PlanDeEstudioUpdateForm,
    NombresAsignaturaForm, AreasPlanesDiferencialesForm,
    CursoForm, AsignaturasCreateForm, AsignaturaUpdateForm,
    AulaCreateForm, AulaUpdateForm,
    EstudiantesCreateForm, EstudiantesUpdateForm,
    PlanillaNotasForm, MIN_NOTAS_PROMEDIO,
    AnioPlanificacionForm, BloqueForm,
)

from django.contrib.auth import logout, get_user_model
from django.shortcuts import redirect, render
from django.db import transaction
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q, Exists, OuterRef
from django.db.models.query import QuerySet
from functools import wraps
from .static.classplanner.py.exportar_planes import exportar_planes
from .static.classplanner.py.exportar_notas import _exportar_notas_pdf
from .static.classplanner.py.exportar_cargas_horarios import (
    DescargaHorariosHistoricos,
    DescargaCargasHistoricas,
    exportar_cargas,
    exportar_horarios,
)
from .static.classplanner.py.exportar_notas import (
    DescargaNotasHistoricos
)
from datetime import time, datetime, date
from collections import Counter
from django.db.models import Count
from django.db.utils import IntegrityError
from django.http import JsonResponse
from django.utils import timezone
from django.contrib.auth import update_session_auth_hash
from django.template.loader import render_to_string
from itertools import groupby

# Create your views here.

def fecha_actual():
    return datetime.now("America/Santiago")

def validar_rut(rut):
    rut = rut.replace(".", "").upper()
    match = re.match(r"^(\d{7,8})[-]([0-9Kk])$", rut)

    if not match:
        raise ValidationError("El RUT tiene un formato incorrecto")
    return True

def texto_titulo(nombre):
    return re.sub(
        r'\S+',
        lambda match: (
            match.group(0).title()
            if len(match.group(0)) > 3
            else match.group(0).lower()
        ),
        nombre,
    )

def roles_required(*roles_permitidos):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            try:
                rol = request.user.rol.name
            except AttributeError:
                raise PermissionDenied(
                    'Ha intentado visitar una página a la que no tiene acceso'
                )

            if rol not in roles_permitidos:
                raise PermissionDenied(
                    'Ha intentado visitar una página a la que no tiene acceso'
                )

            return view_func(request, *args, **kwargs)

        return wrapper
    return decorator

def periodo_planificacion_required():
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            es_root = (request.user.is_authenticated and getattr(getattr(request.user, 'rol', None), 'name', None) == 'root')
            periodo_activo = AnioPlanificacion.objects.filter(activo=True).exists()
            if not es_root and not periodo_activo:
                raise PermissionDenied(
                    'No se puede acceder a esta página fuera del periodo de planificación activo.'
                )
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator

@login_required
@roles_required('root', 'Administrador', 'Director')
def PeriodoPlanificacion(request):
    if request.method == 'POST':
        periodo = AnioPlanificacion.objects.filter(pk=a_int(request.POST.get('id'))).first()
        form = AnioPlanificacionForm(request.POST, instance=periodo)
        if not form.is_valid():
            return JsonResponse(
                {'ok': False, 'errores': {campo: lista[0] for campo, lista in form.errors.items()}},
                status=400,
            )
        else:
            anio = int(request.POST.get('anio'))
            if anio < datetime.today().year:
                return JsonResponse(
                    {'ok': False, 'errores': {campo: lista[0] for campo, lista in form.errors.items()}},
                    status=400,
                )
            elif not AnioPlanificacion.objects.filter(anio=request.POST.get('anio')).exists():
                i = AnioPlanificacion()
                form = AnioPlanificacionForm(request.POST, instance=i)
                form.save()
            else: 
                form = AnioPlanificacionForm(request.POST, instance=periodo)
                form.save()

    vigente = AnioPlanificacion.vigente()
    return JsonResponse({
        'ok': True,
        'vigente': vigente.pk if vigente else None,
        'periodos': [
            {
                'id': p.pk,
                'anio': p.anio,
                'fecha_inicio': p.fecha_inicio.isoformat(),
                'fecha_termino': p.fecha_termino.isoformat(),
            }
            for p in AnioPlanificacion.objects.all()
        ],
    })

def a_hora(valor):
    try:
        return datetime.strptime(valor, '%H:%M').time()
    except (TypeError, ValueError):
        return None

@login_required
@roles_required('root', 'Administrador', 'Director')
def Planificacion(request):
    p_planificacion = AnioPlanificacion.objects.all().order_by('-anio')
    bloques = Bloque.objects.all().order_by('hora_inicio', 'hora_termino', 'dia')
    perido_activo = AnioPlanificacion.objects.filter(activo=True) 

    group_bloques = []

    for b, group in groupby(bloques, key=lambda b: (b.hora_inicio, b.hora_termino)):
        group_bloques.append({
            'hora_inicio': b[0],
            'hora_termino': b[1],
            'dia': [bloque.dia for bloque in group],
        })

    objects = {
        'p_planificacion': p_planificacion,
        'bloques': group_bloques,
        'perido_activo': perido_activo,
    }

    return render(request, 'classplanner/periodoplanificacion/planificacion.html', objects)

class CreatePeriodo(CreateView):
    model = AnioPlanificacion
    form_class = AnioPlanificacionForm
    template_name = 'classplanner/periodoplanificacion/periodocreate.html'
    success_url = reverse_lazy('planificacion')

    def form_valid(self, form):
        messages.success(self.request, '¡Periodo de planificación agregado con éxito!')
        return super().form_valid(form)

class UpdatePeriodo(UpdateView):
    model = AnioPlanificacion
    form_class = AnioPlanificacionForm
    template_name = 'classplanner/periodoplanificacion/periodoupdate.html'
    success_url = reverse_lazy('planificacion')

    def form_valid(self, form):
        messages.success(self.request, '¡Periodo de planificación actualizado con éxito!')
        return super().form_valid(form)

@login_required
@roles_required('root', 'Administrador', 'Director')
@require_POST
def SeleccionarPlanificacion(request, pk):
    periodo = get_object_or_404(AnioPlanificacion, pk=pk)
    with transaction.atomic():
        AnioPlanificacion.objects.filter(activo=True).update(activo=False)  # desactivar todos los periodos
        AnioPlanificacion.objects.filter(pk=periodo.pk).update(activo=True) # activar el periodo seleccionado
        # Aula.objects.all().update(anio_planificacion=periodo) # Asignar el año seleccionado a todas las aulas

    messages.success(request, '¡Periodo de planificación activado!')
    return redirect('planificacion')

@login_required
@roles_required('root', 'Administrador', 'Director')
def ActivarPlanificacion(request):
    periodos = AnioPlanificacion.objects.all()
    return render(request, 'classplanner/periodoplanificacion/activarplanificacion.html', {'periodos': periodos})

@login_required
def EsPeriodoActivo(request, redirect_error):
    try:
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        return periodo_actual
    except AnioPlanificacion.DoesNotExist:
        messages.error(
            request,
            'Active un periodo de planificación antes de realizar esta acción.',
        )
        return redirect(redirect_error)

@login_required
@roles_required('root', 'Administrador', 'Director')
def BloquesHorarios(request):
    if request.method == 'POST':
        inicio_anterior = a_hora(request.POST.get('anterior_inicio'))
        termino_anterior = a_hora(request.POST.get('anterior_termino'))
        anterior = (inicio_anterior, termino_anterior) if inicio_anterior and termino_anterior else None

        if request.POST.get('accion') == 'eliminar':
            if not anterior:
                return JsonResponse(
                    {'ok': False, 'errores': {'bloque': 'No se encontró el bloque.'}},
                    status=400,
                )
            try:
                Bloque.objects.filter(hora_inicio=anterior[0], hora_termino=anterior[1]).delete()
            except RestrictedError:
                return JsonResponse(
                    {'ok': False, 'errores': {'bloque': 'Este bloque tiene clases asignadas en algún horario, no se puede eliminar.'}},
                    status=400,
                )
        else:
            form = BloqueForm(request.POST, anterior=anterior)
            if not form.is_valid():
                return JsonResponse(
                    {'ok': False, 'errores': {campo: lista[0] for campo, lista in form.errors.items()}},
                    status=400,
                )
            form.save()
    tramos = (
        Bloque.objects
        .order_by('hora_inicio', 'hora_termino')
        .values_list('hora_inicio', 'hora_termino')
        .distinct()
    )
    return JsonResponse({
        'ok': True,
        'bloques': [
            {'inicio': inicio.strftime('%H:%M'), 'termino': termino.strftime('%H:%M')}
            for inicio, termino in tramos
        ],
    })

# ----------------------------------- # HOME / DASHBOARD
DIAS_SEMANA = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

def anios_con_datos():
    return set(
        CargaHoraria.objects.exclude(anio_planificacion__isnull=True)
        .values_list('anio_planificacion', flat=True)
    ) | set(
        Horario.objects.exclude(anio_planificacion__isnull=True)
        .values_list('anio_planificacion', flat=True)
    )

def obtener_anios_dashboard():
    return sorted(anios_con_datos() | {timezone.now().year, anio_de_planificacion()}, reverse=True)

def filtro_anio_horario(anio):
    filtro = Q(horario_id__anio_planificacion=anio)
    if anio == timezone.now().year:
        filtro |= Q(horario_id__anio_planificacion__isnull=True)
    return filtro

def seleccionar_anio(anio, anios):
    anio_actual = timezone.now().year
    if anio in anios:
        return anio
    proximos = [a for a in anios if a >= anio_actual]
    if anio_actual in anios:
        return anio_actual
    return min(proximos) if proximos else max(anios)

@login_required
def Home(request):
    context = {}
    rol = request.user.rol.name if request.user.rol else None
    es_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest'
    anio = a_int(request.GET.get('anio'))
    if rol in ('root', 'Administrador', 'Director'):
        datos = datos_dashboard_admin(anio)
        if es_ajax:
            return JsonResponse(datos)
        context.update(datos)
    elif rol == 'Docente':
        datos = datos_dashboard_docente(request.user, anio, request.GET.get('curso'))
        jornadas = horario_docente(request.user, datos['anio'])
        if es_ajax:
            datos['horario_html'] = render_to_string(
                'classplanner/dashboards/horario_docente_tabla.html',
                {'jornadas': jornadas, 'dias': DIAS_SEMANA, 'anio': datos['anio']},
                request=request,
            )
            return JsonResponse(datos)
        context.update(datos)
        context['jornadas'] = jornadas
        context['dias'] = DIAS_SEMANA
    return render(request, 'classplanner/base.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
def dashboard_admin_data(request):
    return JsonResponse(datos_dashboard_admin(a_int(request.GET.get('anio'))))

def datos_dashboard_admin(anio=None):
    anio_actual = timezone.now().year
    con_datos = anios_con_datos()
    anios = sorted(con_datos | {anio_actual, anio_de_planificacion()}, reverse=True)
    if anio not in anios:
        proximos = [a for a in con_datos if a >= anio_actual]
        if anio_actual in con_datos or not con_datos:
            anio = anio_actual
        else:
            anio = min(proximos) if proximos else max(con_datos)
    cargas = (
        CargaHoraria.objects
        .filter(anio_planificacion=anio, usuario_id__rol__name='Docente')
        .select_related('usuario_id')
        .order_by('-hrs_contrato')[:5]
    )
    docentes_ley = []
    for c in cargas:
        contrato = c.hrs_contrato or 0
        lectivas = c.hrs_aula or 0
        no_lectivas = (c.hrs_cd or 0) + (c.hrs_aa or 0)

        if contrato > 0:
            porcentaje_lectivas = round((lectivas / contrato) * 100, 1)
            porcentaje_no_lectivas = round((no_lectivas / contrato) * 100, 1)
        else:
            porcentaje_lectivas = 0
            porcentaje_no_lectivas = 0

        docentes_ley.append({
            'nombre': f'{c.usuario_id.name} {c.usuario_id.last_name}',
            'hrs_contrato': contrato,
            'hrs_lectivas': lectivas,
            'hrs_no_lectivas': no_lectivas,
            'porcentaje_lectivas': porcentaje_lectivas,
            'porcentaje_no_lectivas': porcentaje_no_lectivas,
        })
    total_docentes = Usuario.objects.filter( # Los datos generales se obtienen directamente de la DB
        rol__name='Docente',
        is_active=True,
    ).count()
    total_asignaturas = Asignatura.objects.count()
    total_estudiantes = Estudiante.objects.filter(is_active=True).count()
    total_cursos = Curso.objects.count()
    totales = {
        fila['curso_id']: fila['total']
        for fila in (
            Estudiante.objects
            .filter(is_active=True)
            .values('curso_id')
            .annotate(total=Count('rut'))
        )
    }
    por_nivel = {}
    for curso in Curso.objects.all():
        fila = por_nivel.setdefault(
            curso.nivel,
            {'etiqueta': curso.get_nivel_display(), 'A': 0, 'B': 0},
        )
        if curso.letra in ('A', 'B'):
            fila[curso.letra] += totales.get(curso.pk, 0)

    orden = sorted(por_nivel, key=lambda nivel: (not nivel.endswith('B'), nivel))
    return {
        'anio': anio,
        'anios': anios,
        'total_docentes': total_docentes,
        'total_asignaturas': total_asignaturas,
        'total_estudiantes': total_estudiantes,
        'total_cursos': total_cursos,
        'docentes_carga': {
            'labels': [f'{c.usuario_id.name} {c.usuario_id.last_name}' for c in cargas],
            'values': [c.hrs_contrato for c in cargas],
        },
        'estudiantes_cursos': {
            'labels': [por_nivel[n]['etiqueta'] for n in orden],
            'a': [por_nivel[n]['A'] for n in orden],
            'b': [por_nivel[n]['B'] for n in orden],
        },
        'docentes_ley': docentes_ley,
    }

def nombre_asignatura(asignatura):
    nombre = asignatura.nombres_asignatura_id
    return nombre.nombre if nombre else asignatura.ident

def datos_dashboard_docente(usuario, anio=None, curso=None):
    anio_actual = timezone.now().year
    anios_carga = set(
        CargaHoraria.objects
        .filter(usuario_id=usuario)
        .exclude(anio_planificacion__isnull=True)
        .values_list('anio_planificacion', flat=True)
    )
    anios_horario = set(
        BloqueDeClase.objects
        .filter(usuario_id=usuario)
        .exclude(horario_id__anio_planificacion__isnull=True)
        .values_list('horario_id__anio_planificacion', flat=True)
    )
    anios = sorted(anios_carga | anios_horario | {anio_actual}, reverse=True)
    if anio not in anios:
        anio = anio_actual
    clases = (
        BloqueDeClase.objects
        .filter(usuario_id=usuario)
        .filter(filtro_anio_horario(anio))
        .select_related(
            'asignatura_id__nombres_asignatura_id',
            'curso_id',
        )
    )
    asignaturas = {}
    cursos = {}
    pares = set()
    for c in clases:
        asignaturas[c.asignatura_id_id] = nombre_asignatura(c.asignatura_id)
        cursos[c.curso_id_id] = c.curso_id
        pares.add((c.curso_id_id, c.asignatura_id_id))
    cursos_ordenados = sorted(
        cursos.values(),
        key=lambda curso: (not curso.nivel.endswith('B'), curso.nivel, curso.letra),
    )
    if curso not in {str(pk) for pk in cursos}:
        curso = None
    asignaturas_ordenadas = sorted(asignaturas.items(), key=lambda item: item[1])
    curso_de = dict(
        Estudiante.objects
        .filter(is_active=True, curso_id__in=list(cursos))
        .values_list('rut', 'curso_id')
    )
    notas_por = {}
    filas_notas = (
        PromedioAsignatura.objects
        .filter(
            estudiante_id__in=list(curso_de),
            asignatura_id__in=list(asignaturas),
            nota__isnull=False,
        )
        .values_list('estudiante_id', 'asignatura_id', 'nota')
    )
    for rut, asignatura_id, nota in filas_notas:
        notas_por.setdefault((rut, asignatura_id), []).append(nota)
    riesgo = {pk: 0 for pk in asignaturas}
    reprobando = []
    for (rut, asignatura_id), valores in notas_por.items():
        if len(valores) < MIN_NOTAS_PROMEDIO:
            continue
        if (curso_de[rut], asignatura_id) not in pares:
            continue
        if curso and str(curso_de[rut]) != curso:
            continue
        promedio = sum(valores) / len(valores)
        if promedio < 4:
            riesgo[asignatura_id] += 1
            reprobando.append((rut, asignatura_id, promedio))
    nombres = {
        e.rut: str(e)
        for e in Estudiante.objects.filter(rut__in=[r[0] for r in reprobando])
    }
    lista_reprobando = sorted(
        (
            {
                'estudiante': nombres.get(rut, rut),
                'asignatura': asignaturas[asignatura_id],
                'curso': str(cursos[curso_de[rut]]),
                'promedio': round(promedio, 1),
            }
            for rut, asignatura_id, promedio in reprobando
        ),
        key=lambda f: (f['asignatura'], f['promedio'], f['estudiante']),
    )
    carga = CargaHoraria.objects.filter(
        usuario_id=usuario,
        anio_planificacion=anio,
    ).first()
    return {
        'anio': anio,
        'anios': anios,
        'curso': curso or '',
        'lista_cursos': [{'id': c.pk, 'nombre': str(c)} for c in cursos_ordenados],
        'reprobando': lista_reprobando,
        'total_asignaturas': len(asignaturas),
        'total_cursos': len(cursos),
        'total_bloques': clases.count(),
        'hrs_pedagogicas': carga.hrs_contrato if carga else 0,
        'carga_registrada': carga is not None,
        'detalle_asignaturas': ', '.join(nombre for _, nombre in asignaturas_ordenadas),
        'detalle_cursos': ', '.join(str(curso) for curso in cursos_ordenados),
        'riesgo_asignaturas': {
            'labels': [f'{nombre} ({riesgo[pk]})' for pk, nombre in asignaturas_ordenadas],
            'values': [riesgo[pk] for pk, _ in asignaturas_ordenadas],
        },
    }

def horario_docente(usuario, anio):
    clases = (
        BloqueDeClase.objects
        .filter(usuario_id=usuario)
        .filter(filtro_anio_horario(anio))
        .select_related(
            'bloque_id',
            'asignatura_id__nombres_asignatura_id',
            'curso_id',
        )
    )

    ocupadas = {
        (c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino): c
        for c in clases
    }

    bloques_por_jornada = obtener_bloques_por_jornada()
    jornadas = []

    for codigo, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
        filas, numero = [], 0

        for b in bloques_por_jornada[codigo]:
            numero += 1
            filas.append({
                **b,
                'numero': numero,
                'celdas': [
                    ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']))
                    for n in sorted(DIAS_CODIGO)
                ],
            })

        if any(any(f['celdas']) for f in filas):
            jornadas.append({'codigo': codigo, 'nombre': nombre, 'filas': filas})

    return jornadas

# ----------------------------------- # ROLES

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class CreateRol(CreateView):
    model = Rol
    form_class = RolForm
    template_name = 'classplanner/sistema/roles/roluser_create.html'
    success_url = reverse_lazy('listrol')

    def form_valid(self, form):
        messages.success(self.request, '¡Rol Agregado con éxito!')
        return super().form_valid(form)
    
@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch') 
class ListRol(ListView):
    model = Rol
    template_name = 'classplanner/sistema/roles/roluser_list.html'
    context_object_name = 'rol'

def FindRol(request):
    response = request.GET.get('find-rol')
    if response:
        roluser = Rol.objects.filter(name__icontains = response)
    else:
        roluser = Rol.objects.all()   
    return render(request, 'classplanner/sistema/roles/rolser_find.html', {'rol':roluser, 'response':response})

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class UpdateRol(UpdateView):
    model = Rol
    form_class = RolForm
    template_name = 'classplanner/sistema/roles/roluser_update.html'
    success_url = reverse_lazy('listrol')

    def form_valid(self, form):
        messages.success(self.request, '¡Rol Actualizado con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class DeleteRol(DeleteView):
    model = Rol
    template_name = 'classplanner/sistema/roles/roluser_delete.html'
    context_object_name = 'rol'
    success_url = reverse_lazy('listrol')

    def form_valid(self, form):
        messages.success(self.request, '¡Rol Eliminado con éxito!')
        return super().form_valid(form)

# ----------------------------------- # USUARIOS

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class CreateUsuario(CreateView):
    model = Usuario
    form_class = UsuarioForm
    template_name = 'classplanner/usuarios/usercreate.html'
    success_url = reverse_lazy('userlist')

    def form_valid(self, form):
        username = form.cleaned_data.get('username')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', username):
            form.add_error('username', 'El nombre de usuario solo puede contener letras y espacios.')
            return self.form_invalid(form)

        rut = form.cleaned_data.get('rut')
        try:
            validar_rut(rut)
        except ValidationError as e:
            form.add_error('rut', str(e))
            return self.form_invalid(form)

        name = form.cleaned_data.get('name')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', name):
            form.add_error('name', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        last_name = form.cleaned_data.get('last_name')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', last_name):
            form.add_error('last_name', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)

        form.instance.name = form.cleaned_data['name'].title()
        form.instance.last_name = form.cleaned_data['last_name'].capitalize()
        messages.success(self.request, '¡Usuario Registrado con éxito!')
        return super().form_valid(form)
    
@method_decorator(login_required, name='dispatch') 
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListUsuario(ListView):
    model = Usuario
    template_name = 'classplanner/usuarios/userlist.html'
    context_object_name = 'usersys'
    def get_queryset(self):
        self.queryset = Usuario.objects.all()
        is_root = self.request.user.rol.name == 'root'
        if is_root:
            mostrar_desactivados = self.request.GET.get('change_state') == '1'
            return Usuario.objects.filter(is_active=not mostrar_desactivados)
        else: 
            # Director solo lista profesores
            if self.request.user.rol.name == 'Director' or self.request.user.rol.name == 'Administrador':
                return Usuario.objects.filter(rol__name='Docente', is_active=True)
            else:
                return Usuario.objects.filter(is_active=True)
        
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['mostrar_desactivados'] = (
            self.request.GET.get('change_state') == '1'
        )
        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Director', 'Administrador'), name='dispatch')
class UpdateUsuario(UpdateView):
    model = Usuario
    form_class = UserUpdateForm
    template_name = 'classplanner/usuarios/userupdate.html'
    success_url = reverse_lazy('userlist')
    context_object_name = 'usuario'

    # Al ingresar como Director, solo muestra roles Docente y Administrador como opciones
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.request.user.rol.name == 'Director':
            form.fields['username'].disabled = True
            form.fields['name'].disabled = True
            form.fields['last_name'].disabled = True
            form.fields['email'].disabled = True
            form.fields['rut'].disabled = True
            form.fields['rol'].queryset = Rol.objects.filter(
                name__in=('Docente', 'Administrador')
            ).order_by('name')

        if self.request.user.rol.name == 'Administrador':
            form.fields['rol'].queryset = Rol.objects.filter(
                name__in=('Docente', '')
            ).order_by('name')

        if self.request.user.rol.name != 'root':
            form.fields.pop('password_nueva', None)
            form.fields.pop('password_confirmacion', None)  
        return form

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if (self.request.user.rol.name == 'Director' and obj.rol.name == 'Docente') or self.request.user.rol.name == 'root' or self.request.user.rol.name == 'Administrador':
            if not obj.is_active and self.request.user.rol.name != 'root':
                raise Http404('Este usuario está desactivado')
            return obj
        elif self.request.user.rol.name == 'Director':
            raise PermissionDenied('No tiene permisos suficientes para editar este usuario')

    def form_invalid(self, form):
        logging.error("UpdateUsuario form invalid: %s", form.errors)
        return super().form_invalid(form)
    
    def form_valid(self, form):
        username = form.cleaned_data.get('username')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', username):
            form.add_error('username', 'El nombre de usuario solo puede contener letras y espacios.')
            return self.form_invalid(form)

        rut = form.cleaned_data.get('rut')
        try:
            validar_rut(rut)
        except ValidationError as e:
            form.add_error('rut', str(e))
            return self.form_invalid(form)

        name = form.cleaned_data.get('name')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', name):
            form.add_error('name', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        last_name = form.cleaned_data.get('last_name')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', last_name):
            form.add_error('last_name', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)

        form.instance.name = name.title()
        form.instance.last_name = last_name.capitalize()
        messages.success(self.request, '¡Usuario actualizado con éxito!')

        # si como root se cambia la password se mantiene la sesion
        response = super().form_valid(form)
        if form.cleaned_data.get('password_nueva') and form.instance == self.request.user:
            update_session_auth_hash(self.request, form.instance)
        return response

@method_decorator(login_required, name='dispatch')    
@method_decorator(roles_required('root'), name='dispatch')
class DeleteUsuario(DeleteView):
    model = Usuario
    template_name = 'classplanner/usuarios/userdelete.html'
    success_url = reverse_lazy('userlist')
    context_object_name = 'usuario'

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if self.request.user.pk == obj.pk:
            raise PermissionDenied("No puede desactivar su propio usuario")
        if not obj.is_active:
            raise Http404('Este usuario ya está desactivado')
        return obj
    
    def form_valid(self, form):
        messages.success(self.request, '¡Usuario desactivado con éxito!')
        return super().form_valid(form)

@login_required
@roles_required('root')
def ActivateUsuario(request, pk):
    if request.method != 'POST':
        return HttpResponse(status=405)

    user = get_object_or_404(Usuario, pk=pk)
    user.is_active = True
    user.save(update_fields=['is_active'])
    messages.success(request, '¡Usuario activado con éxito!')
    return redirect('userlist')

# ----------------------------------- # REGISTROS

def _parse_changed_fields(changed_fields):
    if not changed_fields or not changed_fields.strip():
        return {}, ''

    try:
        parsed_fields = json.loads(changed_fields)
    except json.JSONDecodeError:
        try:
            parsed_fields = ast.literal_eval(changed_fields)
        except (SyntaxError, ValueError):
            return {}, changed_fields

    if isinstance(parsed_fields, dict):
        return parsed_fields, ''
    return {}, changed_fields

def _asignatura_ids(values):
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        return [values]
    return values

def _format_asignatura_change(values, event_type, idents_by_id):
    asignaturas = ', '.join(
        idents_by_id.get(str(asignatura_id), str(asignatura_id))
        for asignatura_id in _asignatura_ids(values)
        if asignatura_id is not None
    ) or '---'

    if event_type == CRUDEvent.M2M_REMOVE:
        return {'before': asignaturas, 'after': '---'}
    return {'before': '---', 'after': asignaturas}

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class ListRegistros(ListView):
    model = CRUDEvent
    template_name = 'classplanner/sistema/registros/registroslist.html'
    context_object_name = 'registros'

    def get_queryset(self):
        user_model = get_user_model()
        user_content_type = ContentType.objects.get_for_model(user_model)

        queryset = (
            CRUDEvent.objects
            .select_related("content_type", "user")
            .order_by("-datetime")
        )

        # Excluir update last_login
        queryset = queryset.exclude(
            Q(content_type=user_content_type) &
            Q(event_type=CRUDEvent.UPDATE) &
            Q(changed_fields__icontains="last_login")
        )

        # Filtros
        fecha_desde = self.request.GET.get("fecha_desde")
        if fecha_desde:
            queryset = queryset.filter(datetime__date__gte=fecha_desde)

        fecha_hasta = self.request.GET.get("fecha_hasta")
        if fecha_hasta:
            queryset = queryset.filter(datetime__date__lte=fecha_hasta)

        modulo = self.request.GET.get("modulo")
        if modulo:
            queryset = queryset.filter(content_type_id=modulo)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        for registro in context["registros"]:
            (
                registro.changed_fields_dict,
                registro.changed_fields_text,
            ) = _parse_changed_fields(registro.changed_fields)

        subject_ids = {
            str(asignatura_id)
            for registro in context["registros"]
            if registro.content_type.model == 'usuario'
            for asignatura_id in _asignatura_ids(
                registro.changed_fields_dict.get('asignatura_id')
            )
        }
        idents_by_id = {
            str(pk): ident
            for pk, ident in Asignatura.objects.filter(pk__in=subject_ids).values_list('pk', 'ident')
        }

        for registro in context["registros"]:
            if (
                registro.content_type.model == 'usuario'
                and 'asignatura_id' in registro.changed_fields_dict
            ):
                registro.asignatura_change = _format_asignatura_change(
                    registro.changed_fields_dict['asignatura_id'],
                    registro.event_type,
                    idents_by_id,
                )

        # Módulos utilizados en los registros de auditoría
        context["modulos"] = (
            ContentType.objects
            .filter(
                id__in=CRUDEvent.objects.values_list(
                    "content_type_id",
                    flat=True
                )
            )
            .order_by("model")
        )

        # Mantener los valores seleccionados en el formulario
        context["fecha_desde"] = self.request.GET.get("fecha_desde", "")
        context["fecha_hasta"] = self.request.GET.get("fecha_hasta", "")
        context["modulo_seleccionado"] = self.request.GET.get("modulo", "")

        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class ListLogins(ListView):
    model = LoginEvent
    template_name = 'classplanner/sistema/login/loginlist.html'
    context_object_name = 'logins'

    def get_queryset(self):
        queryset = (
            LoginEvent.objects
            .order_by("-datetime")
        )

        fecha_desde = self.request.GET.get("fecha_desde")
        if fecha_desde:
            queryset = queryset.filter(datetime__date__gte=fecha_desde)

        fecha_hasta = self.request.GET.get("fecha_hasta")
        if fecha_hasta:
            queryset = queryset.filter(datetime__date__lte=fecha_hasta)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["fecha_desde"] = self.request.GET.get("fecha_desde", "")
        context["fecha_hasta"] = self.request.GET.get("fecha_hasta", "")
        return context

# ----------------------------------- # NOMBRES ASIGNATURAS

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class ListNombresAsignatura(ListView):
    model = NombresAsignatura
    template_name = 'classplanner/sistema/nombresasignatura/nomasignaturalist.html'
    context_object_name = 'asignaturas'
    def get_queryset(self):
        is_admin = self.request.user.rol.name == 'root' or self.request.user.rol.name == 'Administrador'
        if is_admin:
            mostrar_desactivados = self.request.GET.get('change_state') == '1'
            queryset = NombresAsignatura.objects.filter(is_active=not mostrar_desactivados)
        else:
            queryset = NombresAsignatura.objects.filter(is_active=True)

        return queryset.order_by('nombre')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['mostrar_desactivados'] = (
            self.request.GET.get('change_state') == '1'
        )
        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class CreateNombresAsignatura(CreateView):
    model = NombresAsignatura
    form_class = NombresAsignaturaForm
    template_name = 'classplanner/sistema/nombresasignatura/nomasignaturacreate.html'
    success_url = reverse_lazy('nombresasignatura')

    def form_valid(self, form):
        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        form.instance.nombre = texto_titulo(nombre)
        messages.success(self.request, '¡Nombre agregado con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class UpdateNombresAsignatura(UpdateView):
    model = NombresAsignatura
    form_class = NombresAsignaturaForm
    template_name = 'classplanner/sistema/nombresasignatura/nomasignaturaupdate.html'
    success_url = reverse_lazy('nombresasignatura')
    context_object_name = 'asignaturas'

    def form_valid(self, form):
        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        form.instance.nombre = texto_titulo(nombre)
        try:
            response = super().form_valid(form)
            messages.success(self.request, '¡Nombre actualizado con éxito!')
            return response
        except IntegrityError:
            form.add_error('nombre', 'Este nombre ya está registrado.')
            return self.form_invalid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class DeleteNombresAsignatura(DeleteView):
    model = NombresAsignatura
    template_name = 'classplanner/sistema/nombresasignatura/nomasignaturadelete.html'
    context_object_name = 'asignaturas'
    success_url = reverse_lazy('nombresasignatura')

    def form_valid(self, form):
        try: 
            response = super().form_valid(form)
            messages.success(self.request, '¡Nombre eliminado con éxito!')
            return response
        except RestrictedError:
            raise PermissionDenied('Existen asignaturas con este nombre asignado, un nombre no se puede eliminar si tiene una o más asignaturas asignadas')

@login_required
@roles_required('root', 'Administrador')
def ActivateNombresAsignatura(request, pk):
    if request.method != 'POST':
        return HttpResponse(status=405)

    nombre = get_object_or_404(NombresAsignatura, pk=pk)
    nombre.is_active = True
    nombre.save(update_fields=['is_active'])
    messages.success(request, '¡Nombre activado con éxito!')
    return redirect('nombresasignatura')

# ----------------------------------- # NOMBRES PLANES DIFERENCIALES

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class ListAreasPlanesDiferenciales(ListView):
    model = AreasPlanesDiferenciales
    template_name = 'classplanner/sistema/areasplanesdiferenciales/nomplaneslist.html'
    context_object_name = 'planesdiferenciales'

    def get_queryset(self):
        is_admin = self.request.user.rol.name == 'root' or self.request.user.rol.name == 'Administrador'
        if is_admin:
            mostrar_desactivados = self.request.GET.get('change_state') == '1'
            queryset = AreasPlanesDiferenciales.objects.filter(is_active=not mostrar_desactivados)
        else:
            queryset = AreasPlanesDiferenciales.objects.filter(is_active=True)

        return queryset.order_by('nombre')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['mostrar_desactivados'] = (
            self.request.GET.get('change_state') == '1'
        )
        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class CreateAreasPlanesDiferenciales(CreateView):
    model = AreasPlanesDiferenciales
    form_class = AreasPlanesDiferencialesForm
    template_name = 'classplanner/sistema/areasplanesdiferenciales/nomplanescreate.html'
    success_url = reverse_lazy('nombresplanesdiferenciales')

    def form_valid(self, form):
        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        form.instance.nombre = texto_titulo(nombre)
        messages.success(self.request, '¡Nombre agregado con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class UpdateAreasPlanesDiferenciales(UpdateView):
    model = AreasPlanesDiferenciales
    form_class = AreasPlanesDiferencialesForm
    template_name = 'classplanner/sistema/areasplanesdiferenciales/nomplanesupdate.html'
    success_url = reverse_lazy('nombresplanesdiferenciales')
    context_object_name = 'planesdiferenciales'

    def form_valid(self, form):
        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)
        
        form.instance.nombre = texto_titulo(nombre)
        try:
            response = super().form_valid(form)
            messages.success(self.request, '¡Nombre actualizado con éxito!')
            return response
        except IntegrityError:
            form.add_error('nombre', 'Este nombre ya está registrado.')
            return self.form_invalid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class DeleteAreasPlanesDiferenciales(DeleteView):
    model = AreasPlanesDiferenciales
    template_name = 'classplanner/sistema/areasplanesdiferenciales/nomplanesdelete.html'
    context_object_name = 'planesdiferenciales'
    success_url = reverse_lazy('nombresplanesdiferenciales')

    def form_valid(self, form):
        try: 
            response = super().form_valid(form)
            messages.success(self.request, '¡Nombre eliminado con éxito!')
            return response
        except RestrictedError:
            raise PermissionDenied('Existen asignaturas con este nombre de plan diferencial asignado, un nombre de plan diferencial no se puede eliminar si tiene una o más asignaturas asignadas')

@login_required
@roles_required('root', 'Administrador')
def ActivateAreasPlanesDiferenciales(request, pk):
    plan_diferencial = get_object_or_404(AreasPlanesDiferenciales, pk=pk)
    plan_diferencial.is_active = True
    plan_diferencial.save(update_fields=['is_active'])
    messages.success(request, '¡Nombre activado con éxito!')
    return redirect('nombresplanesdiferenciales')

# ----------------------------------- # CURSOS

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def AscenderJefaturas(request):
    periodo_actual = EsPeriodoActivo(request, 'cursos')
    if not isinstance(periodo_actual, AnioPlanificacion):
        return periodo_actual

    periodo_origen_id = (
        Curso.objects
        .filter(anio_planificacion__anio__lt=periodo_actual.anio)
        .order_by('-anio_planificacion__anio')
        .values_list('anio_planificacion_id', flat=True)
        .first()
    )
    if periodo_origen_id is None:
        messages.error(request, 'No hay cursos de un periodo anterior para ascender.')
        return redirect('cursos')

    cursos_origen = list(
        Curso.objects
        .filter(anio_planificacion_id=periodo_origen_id)
        .order_by('pk')
    )
    if not cursos_origen:
        messages.error(request, 'No hay cursos en el periodo origen para ascender.')
        return redirect('cursos')

    niveles = list(Curso.Nivel.values)
    posicion_nivel = {nivel: posicion for posicion, nivel in enumerate(niveles)}
    # posicion_nivel:  {'1°B': 0, '2°B': 1, '3°B': 2, '4°B': 3, '5°B': 4, '6°B': 5, '7°B': 6, '8°B': 7, '1°M': 8, '2°M': 9, '3°M': 10, '4°M': 11}
    horas_por_nivel = {}
    for curso in cursos_origen:
        horas_por_nivel.setdefault(curso.nivel, curso.horas_plan_total)
    cursos_periodo_actual = set(
        Curso.objects
        .filter(anio_planificacion_id=periodo_actual.pk)
        .values_list('nivel', 'letra')
    )
    cursos_nuevos = []
    cursos_omitidos = 0
    docentes_omitidos = 0
    for curso in cursos_origen:
        posicion = posicion_nivel.get(curso.nivel)
        if posicion is None:
            messages.error(
                request,
                f'El curso {curso.pk} tiene un nivel no válido para ascender.',
            )
            return redirect('cursos')

        nivel_siguiente = niveles[(posicion + 1) % len(niveles)]
        if nivel_siguiente not in horas_por_nivel:
            try: 
                curso_actual_hrs = Curso.objects.filter(nivel=nivel_siguiente).first()
                horas_por_nivel.setdefault(str(nivel_siguiente), curso_actual_hrs.horas_plan_total)
            except AttributeError:
                messages.error(
                    request,
                    f'No hay cursos del nivel {nivel_siguiente} en el periodo origen '
                    'para determinar sus horas. Cree el curso primero.',
                )
                return redirect('cursos')
        
        clave_destino = (nivel_siguiente, curso.letra)
        if clave_destino in cursos_periodo_actual:
            cursos_omitidos += 1
            continue

        if Curso.objects.filter(anio_planificacion=periodo_actual, usuario_id=curso.usuario_id).exists():
            cursos_nuevos.append(Curso(
                        nivel=nivel_siguiente,
                        letra=curso.letra,
                        horas_plan_total=horas_por_nivel[nivel_siguiente],
                        usuario_id_id=None,
                        anio_planificacion_id=periodo_actual.pk,
                    ))
            docentes_omitidos += 1
        else:
            cursos_nuevos.append(Curso(
                nivel=nivel_siguiente,
                letra=curso.letra,
                horas_plan_total=horas_por_nivel[nivel_siguiente],
                usuario_id_id=curso.usuario_id_id,
                anio_planificacion_id=periodo_actual.pk,
            ))

        cursos_periodo_actual.add(clave_destino)

    if not cursos_nuevos:
        messages.info(
            request,
            'Ya ascendió jefaturas en este periodo, si desea hacer modificaciones puntuales, edite las jefaturas por curso.',
        )
        return redirect('cursos')

    with transaction.atomic():
        Curso.objects.bulk_create(cursos_nuevos)

    messages.success(request, '¡Jefaturas ascendidas con éxito! ' \
    'Si existen cursos faltantes, puede crearlos para asignarles un profesor jefe.')
    msg = ''
    if cursos_omitidos:
        msg += f'Se omitieron {cursos_omitidos} cursos que ya existían en el periodo actual. '
    if docentes_omitidos:
        msg += f'Se omitieron {docentes_omitidos} docentes que ya estaban asignados a un curso en el periodo actual.'
    messages.info(
        request,
        msg,
    )
    return redirect('cursos')

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListCursos(ListView):
    model = Curso
    template_name = 'classplanner/cursos/cursolist.html'
    context_object_name = 'curso'

    def get_periodos(self):
        return list(
            AnioPlanificacion.objects.order_by('-anio').values_list('anio', flat=True)
        )

    def get_periodo_seleccionado(self):
        periodos = self.get_periodos()
        periodo = self.request.GET.get('periodo')
        if periodo and periodo.isdecimal() and int(periodo) in periodos:
            return int(periodo)
        periodo_activo = AnioPlanificacion.objects.filter(
            activo=True
        ).values_list('anio', flat=True).first()
        if periodo_activo in periodos:
            return periodo_activo
        return periodos[0] if periodos else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['periodos'] = self.get_periodos()
        context['periodo_seleccionado'] = self.get_periodo_seleccionado()
        context['periodo_activo'] = AnioPlanificacion.objects.filter(
            activo=True
        ).values_list('anio', flat=True).first()
        return context

    def get_queryset(self):
        queryset = super().get_queryset()

        periodo = self.get_periodo_seleccionado()
        if periodo is None:
            queryset = queryset.none()
        else:
            queryset = queryset.filter(anio_planificacion__anio=periodo)

        # mostrar horas como entero si es XX,0
        for curso in queryset:
            if curso.horas_plan_total == float(curso.horas_plan_total):
                curso.horas_plan_total = floor(curso.horas_plan_total)

        orden_nivel = Case(
            *[
                When(nivel=nivel, then=posicion)
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
        )
        return queryset.order_by(orden_nivel)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class CreateCurso(CreateView):
    model = Curso
    form_class = CursoForm
    template_name = 'classplanner/cursos/cursocreate.html'
    success_url = reverse_lazy('cursos')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        cursos_otros = Curso.objects.filter(anio_planificacion=periodo_actual)
        docentes = Usuario.objects.filter(
            rol__name__iexact='docente',
            is_active=True
        )
        
        docentes_asignados = cursos_otros.values_list(
            'usuario_id', flat=True
        )
        
        docentes_disponibles = docentes.exclude(pk__in=docentes_asignados)

        docentes_no_disp = docentes.filter(pk__in=docentes_asignados)

        context['docentes_disponibles'] = docentes_disponibles
        context['docentes_no_disponibles'] = docentes_no_disp
        return context
    
    def form_valid(self, form):
        periodo_actual = AnioPlanificacion.objects.filter(
            activo=True
        ).first()
        
        if not periodo_actual:
            form.add_error(None, 'No existe un año de planificación activo.')
            return self.form_invalid(form)
        
        form.instance.anio_planificacion = periodo_actual
        
        # Validar que no exista otro curso con el mismo nivel y letra
        nivel = form.cleaned_data.get('nivel')
        letra = form.cleaned_data.get('letra')
        if (
            Curso.objects.filter(
                nivel=nivel, 
                letra=letra, 
                anio_planificacion_id=AnioPlanificacion.objects.filter(activo=True).get().pk)
                .exists()
        ):
                form.add_error('letra', 'Ya existe un curso con este nivel y letra.')
                return self.form_invalid(form)

        # Validar que no exista otro curso con la misma jefatura
        usuario_id = form.cleaned_data.get('usuario_id')
        if usuario_id and Curso.objects.filter(usuario_id=usuario_id).exists():
            form.add_error('usuario_id', 'El docente seleccionado ya tiene jefatura.')
            return self.form_invalid(form)
        
        form.instance.letra = letra
        form.instance.anio_planificacion_id = AnioPlanificacion.objects.filter(activo=True).get().pk
        messages.success(self.request, '¡Curso agregado con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class UpdateCurso(UpdateView):
    model = Curso
    form_class = CursoForm
    template_name = 'classplanner/cursos/cursoupdate.html'
    success_url = reverse_lazy('cursos')
    context_object_name = 'curso'

    def get_queryset(self):
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        if periodo_actual is None:
            return Curso.objects.none()
        return Curso.objects.filter(anio_planificacion=periodo_actual)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        docentes = Usuario.objects.filter(
            rol__name__iexact='docente',
            is_active=True
        )
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        cursos_otros = Curso.objects.filter(anio_planificacion=periodo_actual)
        
        docentes_asignados = cursos_otros.values_list(
            'usuario_id', flat=True
        )
        
        docentes_disponibles = docentes.exclude(pk__in=docentes_asignados)

        docentes_no_disp = docentes.filter(pk__in=docentes_asignados)

        context['docentes_disponibles'] = docentes_disponibles
        context['docentes_no_disponibles'] = docentes_no_disp
        return context

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.request.user.rol.name == 'Director':
            form.fields['nivel'].disabled = True
        return form

    def form_valid(self, form):
        # Validar que no exista otro curso con el mismo nivel y letra
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        nivel = form.cleaned_data.get('nivel')
        letra = form.cleaned_data.get('letra')
        if Curso.objects.filter(
            anio_planificacion=periodo_actual,
            nivel=nivel,
            letra=letra,
        ).exclude(pk=self.object.pk).exists():
            form.add_error('letra', 'El curso que intenta agregar ya existe.')
            return self.form_invalid(form)
        
        # Hacer intercambio de jefatura
        usuario_id = form.cleaned_data.get('usuario_id')
        with transaction.atomic():
            curso_actual = Curso.objects.select_for_update().get(
                pk=self.object.pk,
                anio_planificacion=periodo_actual,
            )
            if usuario_id and usuario_id.pk != curso_actual.usuario_id_id:
                cursos_docente_seleccionado = list(
                    Curso.objects.select_for_update()
                    .filter(
                        usuario_id=usuario_id,
                        anio_planificacion=periodo_actual,
                    )
                    .exclude(pk=curso_actual.pk)
                )
                if len(cursos_docente_seleccionado) > 1:
                    form.add_error(
                        'usuario_id',
                        'No se puede realizar el intercambio porque el docente seleccionado tiene más de una jefatura.'
                    )
                    return self.form_invalid(form)
                if cursos_docente_seleccionado:
                    if Curso.objects.filter(
                        usuario_id=curso_actual.usuario_id_id,
                        anio_planificacion=periodo_actual,
                    ).exclude(pk=curso_actual.pk).exists():
                        form.add_error(
                            'usuario_id',
                            'No se puede realizar el intercambio porque el docente actual tiene otra jefatura asignada.'
                        )
                        return self.form_invalid(form)
                    curso_docente_seleccionado = cursos_docente_seleccionado[0]
                    curso_docente_seleccionado.usuario_id_id = curso_actual.usuario_id_id
                    curso_docente_seleccionado.save(update_fields=['usuario_id'])

            messages.success(self.request, '¡Curso actualizado con éxito!')
            return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class DeleteCurso(DeleteView):
    model = Curso
    template_name = 'classplanner/cursos/cursodelete.html'
    context_object_name = 'curso'
    success_url = reverse_lazy('cursos')

    def form_valid(self, form):
        try:
            response = super().form_valid(form)
        except RestrictedError:
            messages.error(
                self.request,
                'No se puede eliminar el curso.'
            )
            return redirect(self.get_success_url())

        messages.success(self.request, '¡Curso eliminado con éxito!')
        return response

# ----------------------------------- # AULAS
@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListAula(ListView):
    model = Aula
    template_name = 'classplanner/aulas/aulalist.html'
    context_object_name = 'aulas'

    def get_periodos(self):
        return list(
            AnioPlanificacion.objects.order_by('-anio').values_list('anio', flat=True)
        )

    def get_periodo_seleccionado(self):
        periodos = self.get_periodos()
        periodo = self.request.GET.get('periodo')
        if periodo and periodo.isdecimal() and int(periodo) in periodos:
            return int(periodo)
        periodo_activo = AnioPlanificacion.objects.filter(
            activo=True
        ).values_list('anio', flat=True).first()
        if periodo_activo in periodos:
            return periodo_activo
        return periodos[0] if periodos else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['periodos'] = self.get_periodos()
        context['periodo_seleccionado'] = self.get_periodo_seleccionado()
        context['periodo_activo'] = AnioPlanificacion.objects.filter(
            activo=True
        ).values_list('anio', flat=True).first()
        return context
    
    def get_queryset(self):
        periodo = self.get_periodo_seleccionado()

        if periodo is None:
            return Aula.objects.none()

        return Aula.objects.filter(
            anio_planificacion__anio=periodo
        ).prefetch_related('curso_id')

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class CreateAula(CreateView):
    model = Aula
    form_class = AulaCreateForm
    template_name = 'classplanner/aulas/aulacreate.html'
    success_url = reverse_lazy('aulas')

    def get_form(self, form_class=None):
        form = super().get_form(form_class)

        orden_nivel = Case(
            *[
                When(nivel=nivel, then=Value(posicion))
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
        )

        form.fields['curso_id'].queryset = (
            form.fields['curso_id'].queryset
            .filter(anio_planificacion__activo=True)
            .order_by(orden_nivel)
        )

        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        sector = self.request.POST.get('sector') or self.request.GET.get('seccion')

        context['sector'] = sector if sector in ('1', '2', '3') else ''

        return context

    def form_valid(self, form):
        periodo_actual = AnioPlanificacion.objects.filter(
            activo=True
        ).first()

        if not periodo_actual:
            form.add_error(None, 'No existe un año de planificación activo.')
            return self.form_invalid(form)

        form.instance.anio_planificacion = periodo_actual

        messages.success(self.request, '¡Aula creada con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class UpdateAula(UpdateView):
    model = Aula
    form_class = AulaUpdateForm
    template_name = 'classplanner/aulas/aulaupdate.html'
    success_url = reverse_lazy('aulas')
    context_object_name = 'aula'

    def get_form(self, form_class=None):
        form = super().get_form(form_class)

        orden_nivel = Case(
            *[
                When(nivel=nivel, then=Value(posicion))
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
        )

        form.fields['curso_id'].queryset = (
            form.fields['curso_id'].queryset
            .filter(anio_planificacion__activo=True)
            .order_by(orden_nivel)
        )

        return form

    def form_valid(self, form):
        messages.success(self.request, '¡Aula actualizada con éxito!')
        return super().form_valid(form)

    def get_queryset(self):
        return super().get_queryset().filter(
            anio_planificacion__activo=True
        )

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class DeleteAula(DeleteView):
    model = Aula
    template_name = 'classplanner/aulas/auladelete.html'
    success_url = reverse_lazy('aulas')
    context_object_name = 'aula'

    def form_valid(self, form):
        if BloqueDeClase.objects.filter(aula_id=self.object).exists():
            messages.error(
                self.request,
                'No se puede eliminar el aula porque tiene bloques de clase asignados.'
            )
            return redirect(self.get_success_url())

        messages.success(self.request, '¡Aula eliminada con éxito!')
        return super().form_valid(form)

    def get_queryset(self):
        return super().get_queryset().filter(
            anio_planificacion__activo=True
        )

# ----------------------------------- # ESTUDIANTES
def error_cupo_curso(curso, estudiante=None):
    aula = Aula.objects.filter(curso_id=curso).first()

    # Si el curso no tiene un aula asignada, no se aplica este límite.
    if aula is None:
        return None
    estudiantes = Estudiante.objects.filter(
        curso_id=curso,
        is_active=True,
    )

    # Al editar, no contamos al estudiante que estamos modificando.
    if estudiante is not None:
        estudiantes = estudiantes.exclude(rut=estudiante.rut)

    cantidad = estudiantes.count()
    if cantidad >= aula.cupos:
        return (
            f'No se puede realizar la operación. El curso {curso} '
            f'ha alcanzado la capacidad máxima del aula {aula.nombre}: '
            f'{aula.cupos} alumnos.'
        )
    return None

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def AscenderEstudiantes(request):
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    queryset = Curso.objects.filter(
        anio_planificacion=periodo_actual
    )
    estudiantes = list(
        Estudiante.objects.select_related('curso_id').all()
    )
    orden_nivel = Case(
        *[
            When(nivel=nivel, then=posicion)
            for posicion, nivel in enumerate(Curso.Nivel.values)
        ],
        output_field=IntegerField(),
    )
    cursos_por_nivel = {}
    for curso_id, nivel, letra in queryset.order_by(
        orden_nivel, 'letra', 'pk'
    ).values_list('id', 'nivel', 'letra'):

        cursos_por_nivel.setdefault(nivel, []).append(
            (curso_id, letra)
        )
    niveles = list(Curso.Nivel.values)
    nivel_siguiente = {
        niveles[i]: niveles[i + 1]
        for i in range(len(niveles) - 1)
    }

    # AULAS ASIGNADAS A LOS CURSOS
    aulas_por_curso = {}
    aulas = Aula.objects.filter(
        anio_planificacion=periodo_actual
    ).prefetch_related('curso_id')

    for aula in aulas:
        for curso in aula.curso_id.all():
            aulas_por_curso[curso.pk] = aula

    # SIMULAR EL ASCENSO
    cambios = []
    ocupacion_por_curso = {}
    niveles_destino_faltantes = set()

    for estudiante in estudiantes:
        next_nivel = nivel_siguiente.get(
            estudiante.curso_id.nivel
        )
        if next_nivel:
            cursos_destino = cursos_por_nivel.get(next_nivel)
            if not cursos_destino:
                niveles_destino_faltantes.add(next_nivel)

                # El estudiante permanece en su curso actual.
                curso_destino_id = estudiante.curso_id_id

                cambios.append(
                    (estudiante, None, False)
                )
            else:
                curso_destino_id = next(
                    (
                        curso_id
                        for curso_id, letra in cursos_destino
                        if letra == estudiante.curso_id.letra
                    ),
                    cursos_destino[0][0],
                )
                cambios.append(
                    (estudiante, curso_destino_id, False)
                )

            # Solo contamos estudiantes activos.
            if estudiante.is_active:
                ocupacion_por_curso[curso_destino_id] = (
                    ocupacion_por_curso.get(curso_destino_id, 0) + 1
                )

        else:
            # Último nivel: el estudiante será desactivado.
            cambios.append(
                (estudiante, None, True)
            )

    # VALIDAR CAPACIDAD DE CADA CURSO
    cursos = Curso.objects.in_bulk(
        ocupacion_por_curso.keys()
    )

    errores_cupo = []

    for curso_id, cantidad in ocupacion_por_curso.items():

        aula = aulas_por_curso.get(curso_id)

        # Si el curso no tiene aula, no se aplica límite.
        if aula is None:
            continue

        if cantidad > aula.cupos:
            curso = str(cursos[curso_id]).replace('"', '').replace("'", '')

            errores_cupo.append(
                f'{curso}: {cantidad}/{aula.cupos} alumnos '
                f'({aula.nombre})'
            )

    # Si algún curso supera su capacidad, no se realiza ningún cambio.
    if errores_cupo:
        messages.error(
            request,
            'No se puede realizar el ascenso porque se superaría '
            'la capacidad de las siguientes aulas: '
            + '; '.join(errores_cupo)
        )

        return redirect('estudiantes')

    # EJECUTAR EL ASCENSO
    with transaction.atomic():

        for estudiante, curso_destino_id, egresa in cambios:

            if egresa:

                Estudiante.objects.filter(
                    rut=estudiante.rut,
                    curso_id_id=estudiante.curso_id_id,
                ).update(
                    is_active=False
                )

            elif curso_destino_id is not None:

                if curso_destino_id != estudiante.curso_id_id:

                    Estudiante.objects.filter(
                        rut=estudiante.rut,
                        curso_id_id=estudiante.curso_id_id,
                    ).update(
                        curso_id_id=curso_destino_id,
                        promedio=0,
                    )

                    PromedioAsignatura.objects.filter(
                        estudiante_id=estudiante.rut
                    ).delete()

    messages.success(
        request,
        '¡Cursos de estudiantes cambiados con éxito!'
    )
    if niveles_destino_faltantes:

        niveles_faltantes = ', '.join(
            nivel
            for nivel in niveles
            if nivel in niveles_destino_faltantes
        )

        messages.warning(
            request,
            'No se realizaron cambios a algunos estudiantes porque faltan '
            f'los cursos destino {niveles_faltantes} en el periodo actual.',
        )
    return redirect('estudiantes')

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director', 'Docente'), name='dispatch')
class ListEstudiantes(ListView):
    model = Estudiante
    template_name = 'classplanner/estudiantes/estudianteslist.html'
    context_object_name = 'estudiantes'

    def get_queryset(self):
        is_root = self.request.user.rol.name == 'root' or self.request.user.rol.name == 'Administrador'
        if is_root:
            mostrar_desactivados = self.request.GET.get('change_state') == '1'
            queryset = Estudiante.objects.filter(is_active=not mostrar_desactivados)
        else:
            queryset = Estudiante.objects.filter(is_active=True)

        orden_nivel = Case(
            *[
                When(curso_id__nivel=nivel, then=posicion)
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
            )
        return queryset.order_by(orden_nivel)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['mostrar_desactivados'] = (
            self.request.GET.get('change_state') == '1'
        )
        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class CreateEstudiante(CreateView):
    model = Estudiante
    form_class = EstudiantesCreateForm
    template_name = 'classplanner/estudiantes/estudiantescreate.html'
    success_url = reverse_lazy('estudiantes')

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).first()
        orden_nivel = Case(
            *[
                When(nivel=nivel, then=Value(posicion))
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
        )
        form.fields["curso_id"].queryset = (
            Curso.objects.filter(anio_planificacion=periodo_actual).order_by(orden_nivel)
        )
        return form

    def form_valid(self, form):
        rut = form.cleaned_data.get('rut')
        try:
            validar_rut(rut)
        except ValidationError as e:
            form.add_error('rut', str(e).removeprefix("['").removesuffix("']"))
            return self.form_invalid(form)

        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)

        apellido_p = form.cleaned_data.get('apellido_p')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', apellido_p):
            form.add_error('apellido_p', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)
        apellido_m = form.cleaned_data.get('apellido_m')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', apellido_m):
            form.add_error('apellido_m', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)
        curso = form.cleaned_data['curso_id']

        error_cupo = error_cupo_curso(curso)

        if error_cupo:
            form.add_error('curso_id', error_cupo)
            return self.form_invalid(form)

        form.instance.nombre = form.cleaned_data['nombre'].title()
        form.instance.apellido_p = form.cleaned_data['apellido_p'].capitalize()
        form.instance.apellido_m = form.cleaned_data['apellido_m'].capitalize()
        messages.success(self.request, '¡Estudiante registrado con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class UpdateEstudiante(UpdateView):
    model = Estudiante
    form_class = EstudiantesUpdateForm
    template_name = 'classplanner/estudiantes/estudiantesupdate.html'
    success_url = reverse_lazy('estudiantes')
    context_object_name = 'estudiantes'

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).first()
        orden_nivel = Case(
            *[
                When(nivel=nivel, then=Value(posicion))
                for posicion, nivel in enumerate(Curso.Nivel.values)
            ],
            output_field=IntegerField(),
        )
        form.fields["curso_id"].queryset = (
            Curso.objects.filter(anio_planificacion=periodo_actual).order_by(orden_nivel)
        )
        return form

    def get_object(self, queryset=None):
        e = get_object_or_404(
            Estudiante,
            rut=self.kwargs['rut'],
            curso_id_id=self.kwargs['curso_id']
        )
        if not e.is_active and self.request.user.rol.name != 'root':
            raise Http404('Estudiante no encontrado')
        
        return e

    def form_valid(self, form):
        nombre = form.cleaned_data.get('nombre')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', nombre):
            form.add_error('nombre', 'El nombre solo puede contener letras y espacios.')
            return self.form_invalid(form)

        apellido_p = form.cleaned_data.get('apellido_p')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', apellido_p):
            form.add_error('apellido_p', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)
        apellido_m = form.cleaned_data.get('apellido_m')
        if not re.match(r'^[A-Za-záéíóúÁÉÍÓÚ\s]+$', apellido_m):
            form.add_error('apellido_m', 'El apellido solo puede contener letras y espacios.')
            return self.form_invalid(form)
        curso_nuevo = form.cleaned_data['curso_id']

        if self.object.is_active:
            error_cupo = error_cupo_curso(
                curso_nuevo,
                estudiante=self.object
            )

            if error_cupo:
                form.add_error('curso_id', error_cupo)
                return self.form_invalid(form)
        
        Estudiante.objects.filter(
            rut=self.kwargs['rut'],
            curso_id_id=self.kwargs['curso_id']
        ).update(
            nombre=nombre.title(),
            apellido_p=apellido_p.capitalize(),
            apellido_m=apellido_m.capitalize(),
            curso_id=form.cleaned_data['curso_id'],
        )
        # recalcular el promedio al cambiar de curso
        cambio_curso = form.cleaned_data['curso_id'].pk != int(self.kwargs['curso_id'])
        messages.success(self.request, '¡Estudiante actualizado con éxito!')
        response = super().form_valid(form)
        if cambio_curso:
            PromedioAsignatura.objects.filter(estudiante_id=self.kwargs['rut']).delete()
        actualizar_promedios([self.kwargs['rut']])
        return response

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class DeleteEstudiante(DeleteView):
    model = Estudiante
    template_name = 'classplanner/estudiantes/estudiantesdelete.html'
    success_url = reverse_lazy('estudiantes')
    context_object_name = 'estudiante'

    def get_object(self, queryset=None):
        e = get_object_or_404(
            Estudiante,
            rut=self.kwargs['rut'],
            curso_id_id=self.kwargs['curso_id']
        )
        if not e.is_active:
            raise Http404('El estudiante está desactivado')
        
        return e

    def form_valid(self, form):
        messages.success(self.request, '¡Estudiante eliminado con éxito!')
        return super().form_valid(form)

@login_required
@roles_required('root')
def ActivateEstudiante(request, rut):
    if request.method != 'POST':
        return HttpResponse(status=405)

    nombre = get_object_or_404(Estudiante, rut=rut)
    nombre.is_active = True
    nombre.save(update_fields=['is_active'])
    messages.success(request, '¡Estudiante activado con éxito!')
    return redirect('estudiantes')

# ----------------------------------- # PROMEDIOS

def obtener_planes(curso, solo_diferenciales=False):
    planes = PlanDeEstudio.objects.filter(
        curso_id=curso,
        asignatura_id__is_active=True,
    ).select_related(
        'curso_id',
        'asignatura_id__nombres_asignatura_id',
        'asignatura_id__areas_planes_diferenciales_id',
    ).order_by('asignatura_id__ident')
    if solo_diferenciales:
        planes = planes.filter(asignatura_id__areas_planes_diferenciales_id__isnull=False)
    return planes

def actualizar_promedios(ruts):
    por_estudiante = defaultdict(list)
    vigentes = PlanDeEstudio.objects.filter(
        curso_id=OuterRef('estudiante_id__curso_id'),
        asignatura_id=OuterRef('asignatura_id'),
        asignatura_id__is_active=True,
    )
    medias = (
        PromedioAsignatura.objects
        .filter(estudiante_id__in=ruts, nota__isnull=False)
        .filter(Exists(vigentes))
        .values('estudiante_id', 'asignatura_id')
        .annotate(media=Avg('nota'))
    )
    for fila in medias:
        por_estudiante[fila['estudiante_id']].append(fila['media'])
    resultado = {}
    for rut in ruts:
        valores = por_estudiante.get(rut, [])
        resultado[rut] = round(sum(valores) / len(valores), 1) if valores else 0
        Estudiante.objects.filter(rut=rut).update(promedio=resultado[rut])
    return resultado

def actualizar_promedio_estudiante(rut):
    return actualizar_promedios([rut])[rut]

def limpiar_notas_huerfanas(curso):
    huerfanas = PromedioAsignatura.objects.filter(estudiante_id__curso_id=curso).exclude(
        asignatura_id__in=PlanDeEstudio.objects.filter(curso_id=curso).values('asignatura_id')
    )
    ruts = list(huerfanas.values_list('estudiante_id', flat=True).distinct())
    huerfanas.delete()
    actualizar_promedios(ruts)

def clases_docente(usuario):
    return BloqueDeClase.objects.filter(
        usuario_id=usuario,
        horario_id__isnull=False,
    ).annotate(
        anio=Coalesce(
            'horario_id__anio_planificacion',
            Value(timezone.now().year),
            output_field=IntegerField(),
        )
    )

def elegir_anio(anios, solicitado):
    anio_actual = timezone.now().year
    solicitado = a_int(solicitado)
    if solicitado in anios:
        return solicitado
    return anio_actual if anio_actual in anios else anios[0]

def obtener_planes_docente(usuario, curso):
    return obtener_planes(curso).filter(
        asignatura_id__in=usuario.asignatura_id.all()
    )

@login_required
@roles_required('root', 'Administrador', 'Director')
def ExportarNotas(request, rut, export):
    estudiante = get_object_or_404(Estudiante, rut=rut)
    if not export:
        raise BadRequest('No se pudo completar la exportación')
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    if periodo_actual is None:
        messages.error(
            request,
            'No existe un periodo de planificación para exportar las notas.',
        )
        return redirect(
            'promedioasignatura',
            rut=estudiante.rut,
            curso_id=estudiante.curso_id_id,
        )

    planes = list(obtener_planes(estudiante.curso_id))
    asignaturas = [plan.asignatura_id for plan in planes]
    notas_estudiante = PromedioAsignatura.objects.filter(
        estudiante_id=estudiante.rut,
        asignatura_id__in=[asignatura.pk for asignatura in asignaturas],
        updated_at__year=periodo_actual.anio-1,
    ).order_by(
        'asignatura_id__ident',
        'id',
    )
    anios_notas = set(
        notas_estudiante.order_by().values_list(
            'updated_at__year',
            flat=True,
        ).distinct()
    )
    if len(anios_notas) > 1:
        messages.error(
            request,
            'No se pueden exportar notas que pertenecen a distintos años.',
        )
        return redirect(
            'promedioasignatura',
            rut=estudiante.rut,
            curso_id=estudiante.curso_id_id,
        )

    return _exportar_notas_pdf(
        notas_estudiante,
        Estudiante.objects.filter(rut=estudiante.rut),
        export,
        asignaturas=asignaturas,
        anio_periodo=periodo_actual.anio-1,
        asistencia=request.GET.get('asistencia'),
        observacion=request.GET.get('observacion'),
    )

@login_required
def ListNotasHistoricas(request, rut, curso_id):
    estudiante = Estudiante.objects.filter(rut=rut, curso_id=curso_id).get()
    fecha_desde = request.GET.get('fecha_desde', '')
    fecha_hasta = request.GET.get('fecha_hasta', '')
    try:
        anio_desde = int(fecha_desde) if fecha_desde else None
    except ValueError:
        anio_desde = None
    try:
        anio_hasta = int(fecha_hasta) if fecha_hasta else None
    except ValueError:
        anio_hasta = None

    p = Path(settings.MEDIA_ROOT) / 'promedios'
    anios = []
    exportados = {}
    if p.is_dir():
        for archivo in p.iterdir():
            if (
                not archivo.is_file()
                or not archivo.name.startswith('InformeDeNotas_')
                or archivo.suffix.lower() != '.pdf'
            ):
                continue
            try:
                anio = int(
                    archivo.stem.removeprefix('InformeDeNotas_')[:4]
                )
                semestre = archivo.stem.removesuffix('oSemestre').endswith('d') # Es segundo semestre
            except ValueError:
                continue

            anios.append(anio)
            if anio_desde is not None and anio < anio_desde:
                continue
            if anio_hasta is not None and anio > anio_hasta:
                continue

            exportados[archivo.name] = ['Segundo' if semestre else 'Primer',anio]

    return render(request, 'classplanner/promedioasignatura/promedioasignaturahistorico.html', {
        'estudiante': estudiante,
        'exportados': exportados,
        'ult_anio': max(anios)+1 if anios else '',
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    })

def DescargarNotasHistoricos(request, rut, curso_id):
    return DescargaNotasHistoricos(request.POST.getlist('export_checkbox'), request, rut, curso_id)

@login_required
def DescargarNota(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'promedios').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=True,
        filename=nombre.name,
    )

@login_required
def PrevisualizarNota(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'promedios').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=False,
        filename=nombre.name,
    )

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListPromedioAsignatura(View):
    template_name = 'classplanner/promedioasignatura/promedioasignaturalist.html'

    def get_estudiante(self):
        estudiante = get_object_or_404(
            Estudiante,
            rut=self.kwargs['rut'],
            curso_id=self.kwargs['curso_id'],
        )
        if not estudiante.is_active:
            raise Http404('No se pueden editar las notas de un estudiante desactivado')
        return estudiante

    def crear_form(self, estudiante, datos=None):
        planes = obtener_planes(estudiante.curso_id)
        return PlanillaNotasForm(
            datos,
            estudiantes=[estudiante],
            asignaturas=[p.asignatura_id for p in planes],
        )

    def get(self, request, *args, **kwargs):
        estudiante = self.get_estudiante()
        return self.render_page(request, estudiante, self.crear_form(estudiante))

    def post(self, request, *args, **kwargs):
        estudiante = self.get_estudiante()
        form = self.crear_form(estudiante, request.POST)
        if form.is_valid():
            actualizar_promedios(form.save())
            messages.success(request, '¡Notas actualizadas correctamente!')
            return redirect(
                'promedioasignatura',
                rut=estudiante.rut,
                curso_id=estudiante.curso_id_id,
            )
        return self.render_page(request, estudiante, form)

    def render_page(self, request, estudiante, form):
        promedios = [
            {'asignatura': asignatura, **form.fila(estudiante.rut, asignatura.pk)}
            for asignatura in form.asignaturas
        ]
        medias = [p['media'] for p in promedios if p['media'] is not None]
        return render(request, self.template_name, {
            'estudiante': estudiante,
            'form': form,
            'notas': PromedioAsignatura.objects.filter(
                estudiante_id=estudiante.rut,
                asignatura_id__in=[a.pk for a in form.asignaturas],
            ).select_related(
                'asignatura_id__nombres_asignatura_id'
            ).order_by(
                'asignatura_id__ident',
                'id',
            ),
            'promedios': promedios,
            'promedio_final': round(sum(medias) / len(medias), 1) if medias else None,
            'con_promedio': len(medias),
        })

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('Docente'), name='dispatch')
class NotasDocente(View):
    template_name = 'classplanner/promedioasignatura/notasdocentelist.html'

    def obtener_seleccion(self, request):
        datos = request.POST if request.method == 'POST' else request.GET
        clases = clases_docente(request.user)
        anios = sorted(set(clases.values_list('anio', flat=True)), reverse=True) or [timezone.now().year]
        anio = elegir_anio(anios, datos.get('anio'))
        clases_anio = clases.filter(anio=anio)
        cursos = Curso.objects.filter(pk__in=clases_anio.values('curso_id')).order_by('nivel', 'letra')

        curso = plan = None
        asignaturas = PlanDeEstudio.objects.none()
        estudiantes = []

        if datos.get('curso'):
            curso = get_object_or_404(cursos, pk=a_int(datos.get('curso')))
            asignaturas = obtener_planes_docente(request.user, curso)
            if datos.get('asignatura'):
                plan = get_object_or_404(asignaturas, pk=a_int(datos.get('asignatura')))
                estudiantes = list(
                    Estudiante.objects
                    .filter(curso_id=curso, is_active=True)
                    .order_by('apellido_p', 'apellido_m', 'nombre')
                )
        return {
            'anios': anios,
            'anio': anio,
            'cursos': cursos,
            'curso_seleccionado': curso,
            'asignaturas': asignaturas,
            'plan_seleccionado': plan,
            'estudiantes': estudiantes,
        }

    def get(self, request, *args, **kwargs):
        contexto = self.obtener_seleccion(request)
        plan = contexto['plan_seleccionado']
        form = None
        if plan:
            form = PlanillaNotasForm(
                estudiantes=contexto['estudiantes'],
                asignaturas=[plan.asignatura_id],
            )
        return self.render_page(request, contexto, form)

    def post(self, request, *args, **kwargs):
        contexto = self.obtener_seleccion(request)
        plan = contexto['plan_seleccionado']
        if not plan:
            raise Http404('No se encontró una asignatura válida para este curso.')
        form = PlanillaNotasForm(
            request.POST,
            estudiantes=contexto['estudiantes'],
            asignaturas=[plan.asignatura_id],
        )
        if form.is_valid():
            actualizar_promedios(form.save())
            messages.success(request, '¡Las notas de los estudiantes se actualizaron correctamente!')
            return redirect(
                f'{request.path}?anio={contexto["anio"]}&curso={contexto["curso_seleccionado"].pk}&asignatura={plan.pk}'
            )
        return self.render_page(request, contexto, form)

    def render_page(self, request, contexto, form):
        plan = contexto['plan_seleccionado']
        contexto['form'] = form
        contexto['filas'] = [
            {'estudiante': estudiante, **form.fila(estudiante.rut, plan.asignatura_id.pk)}
            for estudiante in contexto['estudiantes']
        ] if form else []
        return render(request, self.template_name, contexto)

# ----------------------------------- # ASIGNATURAS

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListAsignatura(ListView):
    model = Asignatura
    template_name = 'classplanner/asignaturas/asignaturalist.html'
    context_object_name = 'asignatura'

    def get_queryset(self):
        is_admin = self.request.user.rol.name == 'root' or self.request.user.rol.name == 'Administrador'
        if is_admin:
            mostrar_desactivados = self.request.GET.get('change_state') == '1'
            queryset = Asignatura.objects.filter(is_active=not mostrar_desactivados)
        else:
            queryset = Asignatura.objects.filter(is_active=True)

        return queryset.order_by('nombres_asignatura_id')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['mostrar_desactivados'] = (
            self.request.GET.get('change_state') == '1'
        )
        return context

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class CreateAsignatura(UserPassesTestMixin, CreateView):
    model = Asignatura
    form_class = AsignaturasCreateForm
    template_name = 'classplanner/asignaturas/asignaturacreate.html'
    success_url = reverse_lazy('asignaturas')

    def test_func(self):
        rol = self.request.user.rol.name
        return rol in ['root', 'Administrador']

    def form_valid(self, form):
        form.instance.ident = form.cleaned_data['ident'].strip().upper()
        form.instance.ident = form.cleaned_data['ident'].replace(" ","")
        form.instance.descripcion = form.cleaned_data['descripcion'].capitalize()
        messages.success(self.request, '¡Asignatura creada con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class UpdateAsignatura(UpdateView):
    model = Asignatura
    form_class = AsignaturaUpdateForm
    template_name = 'classplanner/asignaturas/asignaturaupdate.html'
    success_url = reverse_lazy('asignaturas')
    context_object_name = 'asignatura'

    def form_valid(self, form):
        form.instance.ident = form.cleaned_data['ident'].strip().upper()
        form.instance.ident = form.cleaned_data['ident'].replace(" ","")
        form.instance.descripcion = form.cleaned_data['descripcion'].capitalize()
        messages.success(self.request, '¡Asignatura actualizada con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador'), name='dispatch')
class DeleteAsignatura(DeleteView):
    model = Asignatura
    template_name = 'classplanner/asignaturas/asignaturadelete.html'
    success_url = reverse_lazy('asignaturas')
    context_object_name = 'asignatura'

    def form_valid(self, form):
        try: 
            response = super().form_valid(form)
            messages.success(self.request, '¡Asignatura eliminada con éxito!')
            return response
        except RestrictedError:
            raise PermissionDenied(
                'Esta asignatura está asignada en uno o más planes de estudio. ' \
                'Procure reorganizar las horas de los planes de estudio antes de continuar con la eliminación')

@login_required
@roles_required('root', 'Administrador')
def ActivateAsignatura(request, pk):
    if request.method != 'POST':
        return HttpResponse(status=405)

    nombre = get_object_or_404(Asignatura, pk=pk)
    nombre.is_active = True
    nombre.save(update_fields=['is_active'])
    messages.success(request, '¡Asignatura activada con éxito!')
    return redirect('asignaturas')

# ----------------------------------- # PLAN DE ESTUDIO

@login_required
@roles_required('root', 'Administrador', 'Director')
def ExportarPlanes(request, export):
    if export == 'excel':
        if request.method != 'POST':
            # raise BadRequest('Solicitud de exportación inválida')
            messages.error(request, 'Solicitud de exportación inválida')
            return redirect('plandeestudio')

        planes_seleccionados = request.POST.getlist('plan_checkbox')
        if 'exportar_todo' in planes_seleccionados:
            return exportar_planes(PlanDeEstudio.objects.all(), export)

        cursos_seleccionados = [
            curso_id for curso_id in planes_seleccionados
            if curso_id != 'exportar_todo'
        ]
        if not cursos_seleccionados:
            # raise BadRequest('Seleccione planes válidos para exportar')
            messages.error(request, 'Seleccione planes válidos para exportar')
            return redirect('plandeestudio')

        planes = PlanDeEstudio.objects.filter(curso_id__in=cursos_seleccionados)
        return exportar_planes(planes, export)
    
    elif export == 'pdf':
        if request.method != 'POST':
            # raise BadRequest('Solicitud de exportación inválida')
            messages.error(request, 'Solicitud de exportación inválida')
            return redirect('plandeestudio')
    
        planes_seleccionados = request.POST.getlist('plan_checkbox')
        if 'exportar_todo' in planes_seleccionados:
            return exportar_planes(PlanDeEstudio.objects.all(), export)

        cursos_seleccionados = [
            curso_id for curso_id in planes_seleccionados
            if curso_id != 'exportar_todo'
        ]
        if not cursos_seleccionados:
            # raise BadRequest('Seleccione planes válidos para exportar')
            messages.error(request, 'Seleccione planes válidos para exportar')
            return redirect('plandeestudio')

        planes = PlanDeEstudio.objects.filter(curso_id__in=cursos_seleccionados)
        return exportar_planes(planes, export)

@login_required
@roles_required('root', 'Administrador', 'Director')
def ListPlanDeEstudio(request):
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    cursosModel = Curso.objects.filter(anio_planificacion=periodo_actual)
    plandeestudio = PlanDeEstudio.objects.all()

    cursos = []
    planes = {}
    for p in plandeestudio.values_list('curso_id', flat=True).distinct():
        if cursosModel.filter(id=p).exists():
            cursos.append(int(p))

    cursos_ordenados = list(
        cursosModel.filter(id__in=cursos).order_by('nivel').values_list('id', 'nivel')
    )
    cursos_ordenados.sort(
        key=lambda curso: (
            0 if str(curso[1]).endswith('°B')
            else 1 if str(curso[1]).endswith('°M')
            else 2
        )
    )

    for c, _nivel in cursos_ordenados:
        curso_update = str(cursosModel.filter(id=c).first())
        curso_update_id = cursosModel.filter(id=c).first().id
        asignaturas_update = list(
            plandeestudio.filter(curso_id=c).values_list('asignatura_id__nombres_asignatura_id__nombre','hrs_asignatura')
        )
        horas = sum(plandeestudio.filter(curso_id=c).values_list('hrs_asignatura', flat=True))

        areas = AreasPlanesDiferenciales.objects.all().values_list('id', flat=True)
        asignaturas = plandeestudio.filter(curso_id=c).values_list('asignatura_id__areas_planes_diferenciales_id','hrs_asignatura')
        electivos_count = {a: 0 for a in areas}
        horas_reales = 0
        for ele, hrs in list(asignaturas):
            if ele != None:
                for area_id, count in electivos_count.items():
                    if area_id==ele: electivos_count[area_id] += 1
                    if count==1: horas_reales += hrs
            else: horas_reales += hrs

        planes.update({f"{c}": [curso_update, asignaturas_update, horas, curso_update_id, horas_reales]})

    context = {'plandeestudio': [planes[str(c)] for c, _nivel in cursos_ordenados]}

    return render(request, 'classplanner/plandeestudio/plandeestudiolist.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def CreatePlanDeEstudio(request):
    asignaturas = Asignatura.objects.filter(is_active=True).order_by('nombres_asignatura_id__nombre')
    cursos = Curso.objects.filter(anio_planificacion__activo=True)
    orden_nivel = Case(
    *[
        When(nivel=nivel, then=posicion)
        for posicion, nivel in enumerate(Curso.Nivel.values)
    ],
    output_field=IntegerField(),
    )
    context = {'form': PlanDeEstudioCreateForm(), 'asignaturas': asignaturas, 'cursos': cursos.order_by(orden_nivel)}

    return render(request, 'classplanner/plandeestudio/plandeestudiocreate.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def CreatePlanDeEstudioForm(request): # hacer validacion hrs plan curso >= total horas ingresadas (solo está en pde.js)
    max_forms = 7
    if request.method == 'POST':
        form = PlanDeEstudioCreateForm(request.POST)
        try:
            lote_planes = json.loads(request.POST.get('planes', ''))
        except (TypeError, ValueError):
            lote_planes = None

        if not isinstance(lote_planes, list) or not lote_planes:
            form.add_error(None, 'Por favor, complete todos los campos')
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )

        curso_ids = []
        for datos_curso in lote_planes:
            if not isinstance(datos_curso, dict):
                form.add_error(None, 'Uno de los cursos ingresados no es válido')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )
            try:
                curso_ids.append(int(datos_curso.get('curso_id')))
            except (TypeError, ValueError):
                form.add_error(None, 'Uno de los cursos ingresados no es válido')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )

        cursos_validos = set(
            Curso.objects.filter(
                pk__in=curso_ids,
                anio_planificacion__activo=True,
            ).values_list('pk', flat=True)
        )
        if cursos_validos != set(curso_ids):
            form.add_error(None, 'Uno de los cursos ingresados no es válido')
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )

        if len(curso_ids) != len(set(curso_ids)):
            curso_repetido = next(
                curso_id for curso_id, cantidad in Counter(curso_ids).items()
                if cantidad > 1
            )
            repetido = Curso.objects.get(pk=curso_repetido)
            form.add_error(
                None,
                f'No puede crear 2 planes de estudio para un mismo curso, por favor, elimine un {repetido}',
            )
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )

        curso_con_plan = PlanDeEstudio.objects.filter(
            curso_id__in=curso_ids,
        ).values_list('curso_id', flat=True).first()
        if curso_con_plan is not None:
            repetido = Curso.objects.get(pk=curso_con_plan)
            form.add_error(
                None,
                f'No puede crear 2 planes de estudio para un mismo curso, por favor, elimine un {repetido}',
            )
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )

        planes = []
        for datos_curso, curso_id in zip(lote_planes, curso_ids):
            asignaturas_curso = datos_curso.get('asignaturas')
            if not isinstance(asignaturas_curso, list) or not asignaturas_curso:
                form.add_error(None, 'Por favor, complete todos los campos')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )

            total_horas_curso = 0
            for datos_asignatura in asignaturas_curso:
                if not isinstance(datos_asignatura, dict):
                    form.add_error(None, 'Datos inválidos')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': form},
                    )
                item_form = PlanDeEstudioCreateForm({
                    'curso_id': curso_id,
                    'hrs_asignatura': datos_asignatura.get('hrs_asignatura'),
                    'asignatura_id': datos_asignatura.get('asignatura_id'),
                })
                if not item_form.is_valid():
                    form.add_error(None, 'Datos inválidos')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': form},
                    )

                horas_asignatura = item_form.cleaned_data['hrs_asignatura']
                if horas_asignatura > 8:
                    form.add_error(None, 'Una asignatura excede el límite de horas')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': form},
                    )
                if horas_asignatura > 0:
                    total_horas_curso += horas_asignatura
                    planes.append(item_form.cleaned_data)

            if total_horas_curso == 0:
                form.add_error(None, 'El total de horas semanales no puede ser 0')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )

        with transaction.atomic():
            cursos_bloqueados = set(
                Curso.objects.select_for_update()
                .filter(pk__in=curso_ids, anio_planificacion__activo=True)
                .order_by('pk')
                .values_list('pk', flat=True)
            )
            if cursos_bloqueados != set(curso_ids):
                form.add_error(None, 'Uno de los cursos ingresados no es válido')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )

            curso_con_plan = PlanDeEstudio.objects.filter(
                curso_id__in=curso_ids,
            ).values_list('curso_id', flat=True).first()
            if curso_con_plan is not None:
                repetido = Curso.objects.get(pk=curso_con_plan)
                form.add_error(
                    None,
                    f'No puede crear 2 planes de estudio para un mismo curso, por favor, elimine un {repetido}',
                )
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )

            PlanDeEstudio.objects.bulk_create(
                [PlanDeEstudio(**plan) for plan in planes]
            )

        response = render(
            request,
            'classplanner/plandeestudio/plandeestudioform.html',
        )
        response['X-Planes-Guardados'] = 'true'
        response['X-Planes-Guardados-Msg'] = '¡Planes de estudio añadidos con éxito!'
        return response
    elif request.method == 'GET':
        try:
            forms_count = int(request.GET.get('forms_count', 0))
        except (TypeError, ValueError):
            forms_count = 0

        if forms_count >= max_forms:
            messages.error(
                request,
                'Solo se pueden agregar los planes de estudio de 7 cursos a la vez.'
            )
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioform.html',
                {'form': None}
            )

        form = PlanDeEstudioCreateForm()

        return render(
            request,
            'classplanner/plandeestudio/plandeestudioform.html',
            {'form': form},
        )

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def UpdatePlanDeEstudio(request, pk=None):
    curso = Curso.objects.get(pk=pk)
    horasCurso = float(curso.horas_plan_total)
    pdeModel = PlanDeEstudio.objects.all()
    asignaturasModel = Asignatura.objects.filter(is_active=True)
    asignaturasSelected = list(pdeModel.filter(curso_id=curso.id).values_list('asignatura_id__ident','hrs_asignatura'))
    pdes = list(pdeModel.filter(curso_id=curso.id).values_list('pk', 'asignatura_id__ident'))
    context = {
        'form': PlanDeEstudioUpdateForm(),
        'asignaturas': asignaturasModel,
        'asignaturasSelected': asignaturasSelected,
        'curso': curso,
        'horasCurso': horasCurso,
        'planesdeestudio': pdes,
    }

    return render(request, 'classplanner/plandeestudio/plandeestudioupdate.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def UpdatePlanDeEstudioForm(request, pk): 
    curso = Curso.objects.get(pk=pk)
    planes = request.POST.getlist('pde_id')
    horas = request.POST.getlist('hrs_asignatura')
    asignaturas = request.POST.getlist('asignatura_id')
    
    if request.method == 'POST':
        form = PlanDeEstudioUpdateForm(request.POST)

        if not horas or len(horas) != len(asignaturas):
            form.add_error(None, 'Por favor, complete todos los campos')
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )
        else:
            # Obtener planes del curso actual
            planes_existentes = {
                str(plan.pk): plan
                for plan in PlanDeEstudio.objects.filter(curso_id=curso)
            }

            planesUpdate = []
            planesCreate = []
            planesDelete = []
            for plan_id, hrs, asignatura_id in zip(
                planes, horas, asignaturas
            ):
                plan = planes_existentes.get(plan_id)

                if plan is None and not plan_id == "":
                    form.add_error(None, 'Ocurrió un error, no se pudo validar el plan seleccionado.')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': form}
                    )

                item_form = PlanDeEstudioUpdateForm({
                    'curso_id': curso.pk,
                    'hrs_asignatura': float(hrs),
                    'asignatura_id': asignatura_id,
                })

                if not item_form.is_valid():
                    print("--- not item_form.is_valid() ---", item_form.as_ul())
                    print("curso_id: ",curso.pk,"hrs_asignatura: ",hrs,"asignatura_id: ",asignatura_id)
                    
                    horas = request.POST.getlist('hrs_asignatura')  
                    asignaturas = request.POST.getlist('asignatura_id')
                    print(horas,"\n",asignaturas)

                    item_form.add_error(None, 'Datos inválidos.')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': item_form}
                    )

                # Modificar obj
                if plan is None:
                    nuevoPlan = PlanDeEstudio(
                        curso_id=curso,
                        hrs_asignatura=item_form.cleaned_data['hrs_asignatura'],
                        asignatura_id=item_form.cleaned_data['asignatura_id'],
                    )
                    if not float(nuevoPlan.hrs_asignatura) < 0.5:
                        planesCreate.append(nuevoPlan)
                elif float(hrs) < 0.5:
                    planesDelete.append(plan)
                else:
                    plan.hrs_asignatura = item_form.cleaned_data['hrs_asignatura']
                    plan.asignatura_id = item_form.cleaned_data['asignatura_id']

                    if not float(hrs) < 0.5:
                        planesUpdate.append(plan)

            with transaction.atomic():
                for plan in planes_existentes.values():
                    if plan not in planesDelete and plan not in planesUpdate:
                        planesDelete.append(plan)
                PlanDeEstudio.objects.bulk_update(
                    planesUpdate,
                    ['hrs_asignatura', 'asignatura_id']
                )
                if planesCreate != []:
                    PlanDeEstudio.objects.bulk_create(planesCreate)
                if planesDelete != []:
                    try:
                        PlanDeEstudio.objects.filter(
                            pk__in=[plan.pk for plan in planesDelete]
                        ).delete()
                    except RestrictedError:
                        asig_restringidas = (str([p.asignatura_id.nombres_asignatura_id.nombre for p in planesDelete])
                            .replace('[', '')
                            .replace(']', '')
                        )
                        item_form.add_error(None, f'Las siguientes asignaturas están en el horario: {asig_restringidas} \nPrimero elimine estos bloques desde el horario.')
                        return render(
                            request,
                            'classplanner/plandeestudio/plandeestudioformerror.html',
                            {'form': item_form}
                        )
                limpiar_notas_huerfanas(curso)

            response = render(
                request,
                'classplanner/plandeestudio/plandeestudioupdateform.html',
            )
            response['X-Planes-Guardados'] = 'true'
            response['X-Planes-Guardados-Msg'] = '¡Plan de estudio actualizado con éxito!'
            return response
        
    elif request.method == 'GET':
        form = PlanDeEstudioUpdateForm()

    if request.method == 'POST' and form.errors:
        return render(
            request,
            'classplanner/plandeestudio/plandeestudioformerror.html',
            {'form': form},
        )

    return render(request, 'classplanner/plandeestudio/plandeestudioupdateform.html', {'form': form})

# ----------------------------------- # CARGAS HORARIAS

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root', 'Administrador', 'Director'), name='dispatch')
class ListCargaHoraria(ListView):
    model = CargaHoraria
    template_name = 'classplanner/cargahoraria/cargahorarialist.html'
    context_object_name = 'cargahoraria'

    def get_queryset(self):
        periodo_actual = EsPeriodoActivo(self.request, 'cargahoraria')
        if not isinstance(periodo_actual, AnioPlanificacion):
            return CargaHoraria.objects.none()

        periodo_actual = periodo_actual.anio
        queryset = CargaHoraria.objects.filter(anio_planificacion=periodo_actual, usuario_id__is_active=True)
        return queryset

DIAS_CODIGO = {1: 'L', 2: 'M', 3: 'X', 4: 'J', 5: 'V'}
PATRON_CASILLA = re.compile(r'^asignatura_(JM|JT)_(\d+)_(\d+)_([01])$')
MAX_CLASES_POR_BLOQUE = 2

JORNADAS = {
    'JM': {'nombre': 'Jornada de mañana', 'inicio': time(7, 45), 'fin': time(15, 45)},
    'JT': {'nombre': 'Jornada de tarde',  'inicio': time(14, 0),  'fin': time(19, 0)},
}

def agrupar_por_bloque(clases):
    ocupadas = defaultdict(list)
    for c in clases:
        ocupadas[(c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino)].append(c)
    return ocupadas

def jornadas_de_horario(horario, clases):
    codigo = horario.jornada
    ocupadas = agrupar_por_bloque(clases)
    filas = []
    for numero, b in enumerate(obtener_bloques_por_jornada()[codigo], start=1):
        celdas = [
            ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']), [])
            for n in sorted(DIAS_CODIGO)
        ]
        filas.append({**b, 'numero': numero, 'celdas': celdas})
    return [{'codigo': codigo, 'nombre': JORNADAS[codigo]['nombre'], 'filas': filas}]

def recalcular_hrs_aula(docentes_ids, anio):
    for docente_id in docentes_ids:
        n = (BloqueDeClase.objects
            .filter(usuario_id=docente_id, horario_id__anio_planificacion=anio)
            .order_by().values('bloque_id').distinct().count()
        )

        CargaHoraria.objects.filter(usuario_id=docente_id, anio_planificacion=anio).update(hrs_aula=n)

def guardar_clases(horario, curso, casillas):
    for c in casillas:
        BloqueDeClase.objects.create(
            horario_id=horario,
            usuario_id=c['carga'].usuario_id,
            bloque_id=c['bloque'],
            asignatura_id=c['asignatura'],
            curso_id=curso,
            aula_id=c['aula'],
        )

@login_required
def ListCargasHistoricas(request):
    fecha_desde = request.GET.get('fecha_desde', '')
    fecha_hasta = request.GET.get('fecha_hasta', '')
    try:
        anio_desde = int(fecha_desde) if fecha_desde else None
    except ValueError:
        anio_desde = None
    try:
        anio_hasta = int(fecha_hasta) if fecha_hasta else None
    except ValueError:
        anio_hasta = None

    p = Path(settings.MEDIA_ROOT) / 'cargas'
    anios = []
    exportados = {}
    if p.is_dir():
        for archivo in p.iterdir():
            if (
                not archivo.is_file()
                or not archivo.name.startswith('CargaHoraria_')
                or archivo.suffix.lower() != '.pdf'
            ):
                continue
            try:
                anio = int(
                    archivo.stem.removeprefix('CargaHoraria_')
                )
            except ValueError:
                continue

            anios.append(anio)
            if anio_desde is not None and anio < anio_desde:
                continue
            if anio_hasta is not None and anio > anio_hasta:
                continue

            exportados[archivo.name] = ['',anio]

    return render(request, 'classplanner/cargahoraria/cargahorariahistorica.html', {
        'exportados': exportados,
        'ult_anio': max(anios)+1 if anios else '',
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    })

@login_required
def PrevisualizarCarga(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'cargas').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=False,
        filename=nombre.name,
    )

@login_required
@require_POST
def DescargarCargasHistoricas(request):
    return DescargaCargasHistoricas(request.POST.getlist('export_checkbox'), request)

@login_required
def DescargarCargaHoraria(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'cargas').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=True,
        filename=nombre.name,
    )

def a_int(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None

SIN_RECREO = {'JM': {(time(15, 30), time(15, 45))}}

def es_recreo(inicio, termino, jornada=None):
    # deteccion de un bloque correspondiente a recreo; detecta si dura menos de 30 min
    if (inicio, termino) in SIN_RECREO.get(jornada, set()): 
        return False
    
    duracion = (datetime.combine(date.today(), termino) - datetime.combine(date.today(), inicio)).total_seconds() / 60
    return duracion < 30

def obtener_bloques_por_jornada():
    resultado = {codigo: [] for codigo in JORNADAS}
    vistos = {codigo: set() for codigo in JORNADAS}

    for b in Bloque.objects.order_by('hora_inicio', 'hora_termino'):
        clave = (b.hora_inicio, b.hora_termino)

        for codigo, j in JORNADAS.items():
            if (j['inicio'] <= b.hora_inicio and b.hora_termino <= j['fin'] and clave not in vistos[codigo]):
                vistos[codigo].add(clave)

                resultado[codigo].append({
                    'hora_inicio': b.hora_inicio,
                    'hora_termino': b.hora_termino,
                    'es_recreo': es_recreo(b.hora_inicio, b.hora_termino, codigo),
                })
    return resultado

@login_required
@roles_required('root', 'Administrador', 'Director')
def CreateCargaHoraria(request): # Pendiente: distribucion de horas no lectivas
    errores = {}

    if request.method == 'POST':
        errores = {
            'docente': [], 'anio': [], 'hrs_contrato': []
        }

        # Año
        valor = request.POST.get('anio_planificacion', '').strip()
        anio = a_int(valor)

        if valor == '' or anio is None or not (1000 <= anio <= 9999):
            errores['anio'].append('Ingrese un año válido de 4 dígitos (por ejemplo 2026).')
            anio = None
        elif anio <= datetime.today().year:
            errores['anio'].append('No puede crear una carga horaria para años anteriores.')
            anio = None

        # Docente
        docente = Usuario.objects.filter(
            pk=a_int(request.POST.get('usuario_id')), rol__name='Docente', is_active=True
        ).first()

        if not docente:
            errores['docente'].append('Seleccione un docente disponible.')
        elif anio and CargaHoraria.objects.filter(usuario_id=docente, anio_planificacion=anio).exists():
            errores['docente'].append(f'{docente} ya tiene una carga horaria para el año {anio}.')

        # Horas de contrato
        try:
            hrs_contrato = float(request.POST.get('hrs_contrato', '').replace(',', '.'))
            if hrs_contrato <= 0:
                raise ValueError
        except ValueError:
            hrs_contrato = None
            errores['hrs_contrato'].append('Las horas de contrato deben ser un número mayor que 0.')

        if not any(errores.values()):
            CargaHoraria.objects.create(
                usuario_id=docente,
                anio_planificacion=anio,
                hrs_contrato=hrs_contrato,
                hrs_aula=0,
                hrs_cd=0,
                hrs_aa=0,
            )
            messages.success(request, 'Carga horaria creada correctamente.')
            return redirect('cargashorarias')

    docentes = Usuario.objects.filter(
        rol__name='Docente', 
        is_active=True,
    ).order_by('name', 'last_name')

    return render(request, 'classplanner/cargahoraria/cargahorariacreate.html', {
        'docentes': docentes,
        'errores': errores,
        'anio_sel': request.POST.get('anio_planificacion', int(date.today().year) + 1),
    })

@login_required
@roles_required('root', 'Administrador', 'Director')
def UpdateCargaHoraria(request, pk):
    carga = get_object_or_404(
        CargaHoraria.objects.select_related('usuario_id'), pk=pk
    )   
    docente = carga.usuario_id
    anio = carga.anio_planificacion
    errores = {}

    if request.method == 'POST':
        errores = {'hrs_contrato': []}

        try:
            hrs_contrato = float(request.POST.get('hrs_contrato', ''.replace(',', '.')))
            if hrs_contrato <= 0:
                raise ValueError
        except ValueError:
            hrs_contrato = None
            errores['hrs_contrato'].append(
                f'Las horas de contrato deben ser un número mayor que 0.'
            )

        if hrs_contrato and hrs_contrato < (carga.hrs_aula or 0):
            errores['hrs_contrato'].append(
                f'El docente ya tiene {carga.hrs_aula:g} horas de aula asignadas.'
            )

        if not any(errores.values()):
            carga.hrs_contrato = hrs_contrato
            carga.save(update_fields=['hrs_contrato'])
            
            messages.success(request, 'Carga horaria actualizada correctamente.')
            return redirect('cargashorarias')

    clases = list(
        BloqueDeClase.objects
        .filter(usuario_id=docente, horario_id__anio_planificacion=anio)
        .select_related('bloque_id', 'asignatura_id', 'curso_id', 'horario_id')
        .order_by('pk')
    )

    jornadas = []
    bloques_por_jornada = obtener_bloques_por_jornada()

    for codigo_jornada, datos_j in JORNADAS.items():
        ocupadas = {}

        for c in clases:
            if c.horario_id.jornada == codigo_jornada:
                ocupadas.setdefault((c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino), c)

        if not ocupadas:
            continue

        filas = []
        for cantidad, b in enumerate(bloques_por_jornada[codigo_jornada], start=1):
            celdas = [
                ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']))
                for n in sorted(DIAS_CODIGO)
            ]
            filas.append({**b, 'cantidad': cantidad, 'celdas': celdas})
        jornadas.append({'codigo_jornada': codigo_jornada, 'nombre': datos_j['nombre'], 'filas': filas})

    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/cargahoraria/cargahorariaupdate.html', {
        'carga': carga,
        'docente': docente,
        'anio': anio,
        'jornadas': jornadas,
        'total_bloques': len({c.bloque_id_id for c in clases}),
        'dias': dias,
        'errores': errores,
    })

@login_required
@roles_required('root', 'Administrador', 'Director', 'Docente')
def ExportarCargaHoraria(request):
    if request.method != 'POST':
        raise BadRequest('Solicitud de exportación inválida')

    cargas_seleccionadas = request.POST.getlist('export_checkbox')

    cargas = CargaHoraria.objects.select_related('usuario_id').order_by(
        'anio_planificacion',
        'usuario_id__name',
        'usuario_id__last_name',
    )
    exportar_solo_mi_carga = 'exportar_mi_carga' in cargas_seleccionadas
    if exportar_solo_mi_carga:
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
        if periodo_actual is None:
            cargas = cargas.none()
        else:
            cargas = cargas.filter(
                usuario_id=request.user,
                anio_planificacion=periodo_actual.anio,
            )
    elif 'exportar_todo' not in cargas_seleccionadas:
        if not cargas_seleccionadas:
            messages.error(request, 'Seleccione cargas horarias válidas para exportar')
            return redirect('cargashorarias')
        cargas = cargas.filter(pk__in=cargas_seleccionadas)
    elif 'exportar_todo_historico' not in cargas_seleccionadas:    
        cargas = cargas.filter(anio_planificacion=AnioPlanificacion.objects.order_by('-anio').first().anio)
    elif 'exportar_mi_carga' not in cargas_seleccionadas:
        cargas = cargas.filter(pk=request.user.pk, anio_planificacion=AnioPlanificacion.objects.order_by('-anio').first().anio)

    if not cargas.exists():
        if exportar_solo_mi_carga:
            messages.error(request, 'No existe una carga horaria para el periodo actual.')
            return redirect('home')
        messages.error(request, 'Seleccione cargas horarias válidas para exportar')
        return redirect('cargashorarias')

    bloques = (
        BloqueDeClase.objects
        .filter(
            usuario_id__in=cargas.values('usuario_id'),
            horario_id__anio_planificacion__in=cargas.values('anio_planificacion'),
        )
        .select_related(
            'usuario_id',
            'bloque_id',
            'asignatura_id',
            'curso_id',
            'horario_id',
        )
        .order_by(
            'usuario_id__name',
            'bloque_id__hora_inicio',
            'bloque_id__dia',
            'asignatura_id__ident',
        )
    )
    no_lectivos = (
        BloqueNoLectivo.objects
        .filter(carga_horaria_id__in=cargas)
        .select_related('carga_horaria_id', 'bloque_id')
    )
    if exportar_solo_mi_carga:
        return exportar_cargas(
            cargas,
            bloques,
            guardar_en_media=False,
            no_lectivos=no_lectivos,
        )
    return exportar_cargas(cargas, bloques, no_lectivos=no_lectivos)

# ----------------------------------- # BLOQUES NO LECTIVOS

def recalcular_horas_no_lectivas(carga):
    conteo = BloqueNoLectivo.objects.filter(carga_horaria_id=carga).aggregate(
        cd=Count('pk', filter=Q(tipo_hora='CD')),
        aa=Count('pk', filter=Q(tipo_hora='AA')),
    )

    CargaHoraria.objects.filter(pk=carga.pk).update(
        hrs_cd=conteo['cd'],
        hrs_aa=conteo['aa'],
    )

@login_required
@roles_required('root', 'Administrador', 'Director')
def UpdateHorasNoLectivas(request, pk):
    carga = get_object_or_404(
        CargaHoraria.objects.select_related('usuario_id'), pk=pk
    )
    docente = carga.usuario_id
    anio = carga.anio_planificacion
    
    errores = {
        'bloques': []
    }

    bloques_por_jornada = obtener_bloques_por_jornada()

    flags = defaultdict(list)
    for filas in bloques_por_jornada.values():
        for b in filas:
            flags[(b['hora_inicio'], b['hora_termino'])].append(b['es_recreo'])

    recreos = {
        (DIAS_CODIGO[n], ini, fin)
        for (ini, fin), f in flags.items() if all(f)
        for n in DIAS_CODIGO
    }

    clases = (
        BloqueDeClase.objects
        .filter(usuario_id=docente, horario_id__anio_planificacion=anio)
        .select_related('bloque_id', 'asignatura_id', 'curso_id')
        .order_by('pk')
    )

    if request.method == 'POST':
        accion = request.POST.get('accion', '')

        if accion == 'asignar_no_lectivo': # asignar bloques no lectivos
            tipo = request.POST.get('tipo_hora', '')
            ids = {a_int(i) for i in request.POST.getlist('bloques')}
            ids.discard(None)

            if tipo not in BloqueNoLectivo.HoraNoLectiva.values:
                errores['bloques'].append('Seleccione un tipo de hora no lectiva válido.')
            if not ids:
                errores['bloques'].append('Seleccione al menos un bloque.')

            bloques = []
            if not errores['bloques']:
                bloques = list(Bloque.objects.filter(pk__in=ids))
                
                if len(bloques) != len(ids):
                    errores['bloques'].append('Alguno de los bloques seleccionados no existe.')

            if not errores['bloques']:
                con_clase = set(clases.filter(bloque_id__in=ids).values_list('bloque_id', flat=True))

                con_no_lectivo = set(
                    BloqueNoLectivo.objects
                    .filter(carga_horaria_id=carga, bloque_id__in=ids)
                    .values_list('bloque_id', flat=True)
                )

                for b in bloques:
                    if (b.dia, b.hora_inicio, b.hora_termino) in recreos:
                        errores['bloques'].append(f'{b} corresponde a un recreo.')
                    elif b.pk in con_clase:
                        errores['bloques'].append(f'{b} ya tiene una clase asignada, no se puede usar como hora no lectiva.')
                    elif b.pk in con_no_lectivo:
                        errores['bloques'].append(f'{b} ya tiene una hora no lectiva asignada.')

            if not errores['bloques']:
                with transaction.atomic():
                    carga = CargaHoraria.objects.select_for_update().get(pk=carga.pk)

                    if BloqueNoLectivo.objects.filter(carga_horaria_id=carga, bloque_id__in=ids).exists():
                        errores['bloques'].append('Alguno de los bloques ya tiene una hora no lectiva asignada.')
                    else:
                        hrs_aula = BloqueDeClase.objects.filter(usuario_id=docente, horario_id__anio_planificacion=anio).order_by().values('bloque_id').distinct().count()
                        hrs_nolectivas = BloqueNoLectivo.objects.filter(carga_horaria_id=carga).count()
                        total_no_lectivas = hrs_aula + hrs_nolectivas + len(bloques)

                        if total_no_lectivas > carga.hrs_contrato:
                            errores['bloques'].append(f'{carga.usuario_id} no puede sobrepasar sus {carga.hrs_contrato} horas de contrato (hrs de aula: {hrs_aula} / hrs no lectivas: {hrs_nolectivas})')
                        else:
                            BloqueNoLectivo.objects.bulk_create([
                                BloqueNoLectivo(tipo_hora=tipo, carga_horaria_id=carga, bloque_id=b)
                                for b in bloques
                            ])
                            recalcular_horas_no_lectivas(carga)

                if not errores['bloques']:
                    messages.success(request, 'Bloques no lectivos asignados correctamente.')
                    return redirect('cargashorariasnolectivas', pk=carga.pk)

        elif accion == 'quitar_no_lectivo':
            BloqueNoLectivo.objects.filter(
                pk=a_int(request.POST.get('bloque_no_lectivo_id')), carga_horaria_id=carga,
            ).delete()
            recalcular_horas_no_lectivas(carga) 
            
            messages.success(request, 'Bloque no lectivo eliminado.')
            return redirect('cargashorariasnolectivas', pk=carga.pk)

    ocupadas = defaultdict(list)
    
    for c in clases:
        ocupadas[(c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino)].append(c)

    no_lectivos = {
        (n.bloque_id.dia, n.bloque_id.hora_inicio, n.bloque_id.hora_termino): n
        for n in BloqueNoLectivo.objects
        .filter(carga_horaria_id=carga)
        .select_related('bloque_id')
    }

    bloques_db = {
        (b.dia, b.hora_inicio, b.hora_termino): b
        for b in Bloque.objects.all()
    }

    jornadas = []

    for codigo_jornada, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
        filas = []

        for cantidad, b in enumerate(bloques_por_jornada[codigo_jornada], start=1):
            if b['es_recreo']:
                continue 
            
            celdas = []

            for n in sorted(DIAS_CODIGO):
                clave = (DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino'])
                clases_celda = ocupadas.get(clave)
                no_lect = no_lectivos.get(clave)
                bloque = bloques_db.get(clave)

                if clases_celda:
                    celdas.append({'tipo': 'clase', 'clases': clases_celda})
                elif no_lect:
                    celdas.append({'tipo': 'no_lectivo', 'no_lectivo': no_lect})
                elif bloque:
                    celdas.append({'tipo': 'libre', 'bloque': bloque})
                else:
                    celdas.append({'tipo': 'vacio'})
            filas.append({**b, 'cantidad': cantidad, 'celdas': celdas})   
        jornadas.append({'codigo_jornada': codigo_jornada, 'nombre': nombre, 'filas': filas})

    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/cargahoraria/horasnolectivas.html', {
        'carga': carga,
        'docente': docente,
        'anio': anio,
        'jornadas': jornadas,
        'total_bloques': len({c.bloque_id_id for c in clases}),
        'total_no_lectivos': len(no_lectivos),
        'tipos_no_lectivo': BloqueNoLectivo.HoraNoLectiva.choices,
        'dias': dias,
        'errores': errores,
    })

# ----------------------------------- # HORARIOS

@login_required
def ListHorariosHistoricos(request):
    fecha_desde = request.GET.get('fecha_desde', '')
    fecha_hasta = request.GET.get('fecha_hasta', '')
    try:
        anio_desde = int(fecha_desde) if fecha_desde else None
    except ValueError:
        anio_desde = None
    try:
        anio_hasta = int(fecha_hasta) if fecha_hasta else None
    except ValueError:
        anio_hasta = None

    p = Path(settings.MEDIA_ROOT) / 'horarios'
    anios = []
    exportados = {}
    if p.is_dir():
        for archivo in p.iterdir():
            if (
                not archivo.is_file()
                or not archivo.name.startswith('Horarios_')
                or archivo.suffix.lower() != '.pdf'
            ):
                continue
            try:
                curso, anio_texto = (
                    archivo.stem.removeprefix('Horarios_').rsplit('_', 1)
                )
                anio = int(anio_texto)
            except ValueError:
                continue

            anios.append(anio)
            if anio_desde is not None and anio < anio_desde:
                continue
            if anio_hasta is not None and anio > anio_hasta:
                continue

            if curso == 'ExportacionCompleta':
                curso = 'Exportación Completa'
            else:
                nvl = curso[0:3]
                ltr = curso[3]
                curso = f'{nvl} "{ltr}"'
            exportados[archivo.name] = [curso, anio]

    return render(request, 'classplanner/horarios/horarioshistorico.html', {
        'exportados': exportados,
        'ult_anio': max(anios)+1 if anios else '',
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
    })

@login_required
def PrevisualizarHorario(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'horarios').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=False,
        filename=nombre.name,
    )

@login_required
@require_POST
def DescargarHorariosHistoricos(request):
    return DescargaHorariosHistoricos(request.POST.getlist('export_checkbox'), request)

@login_required
def DescargarHorario(request, filename):
    nombre = Path(filename)
    if (
        nombre.name != filename
        or '/' in filename
        or '\\' in filename
        or nombre.suffix.lower() != '.pdf'
    ):
        raise Http404

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'horarios').resolve()
    ruta_pdf = (directorio_exportaciones / nombre).resolve()
    if directorio_exportaciones not in ruta_pdf.parents or not ruta_pdf.is_file():
        raise Http404

    return FileResponse(
        ruta_pdf.open('rb'),
        content_type='application/pdf',
        as_attachment=True,
        filename=nombre.name,
    )

def estado_periodo(periodo):
    hoy = timezone.localdate()
    if hoy < periodo.fecha_inicio:
        return 'proximo', (periodo.fecha_inicio - hoy).days
    if hoy > periodo.fecha_termino:
        return 'cerrado', (hoy - periodo.fecha_termino).days
    return 'vigente', (periodo.fecha_termino - hoy).days

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def VerDetallesHorario(request, curso, anio):
    periodo = AnioPlanificacion.objects.filter(anio=anio).get()
    curso = get_object_or_404(
        Curso, nivel=curso[:3], letra=curso[5], anio_planificacion=periodo
    )
    bloques_por_jornada = obtener_bloques_por_jornada()
    jornadas = []

    horario = get_object_or_404(
        Horario,
        plan_de_estudio_id__curso_id=curso.pk,
        anio_planificacion=anio,
    )

    # Reconstruir horario
    clases = (
        BloqueDeClase.objects
        .filter(curso_id=curso.pk, horario_id=horario)
        .select_related('bloque_id', 'asignatura_id__nombres_asignatura_id', 'usuario_id', 'aula_id')
        .order_by('pk')
    )
    cargas = (
        CargaHoraria.objects
        .filter(
            anio_planificacion=anio,
            usuario_id__in=clases.values('usuario_id'),
        )
        .select_related('usuario_id')
        .order_by('usuario_id__last_name', 'usuario_id__name')
    )

    ocupadas = agrupar_por_bloque(clases)

    for codigo, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
        filas, tiene_clases = [], False

        # numero = forloop.counter de la creación (cuenta también los recreos)
        for numero, b in enumerate(bloques_por_jornada[codigo], start=1):
            celdas = [
                ocupadas.get(
                    (DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']),
                    [],
                )
                for n in sorted(DIAS_CODIGO)
            ]
            
            if any(celdas):
                tiene_clases = True
            filas.append({**b, 'numero': numero, 'celdas': celdas})

        if tiene_clases: # solo se muestran las jornadas con clases
            jornadas.append({'codigo': codigo, 'nombre': nombre, 'filas': filas})

    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/horarios/horariohistoricodetalle.html', {
        'cargahoraria': cargas,
        'curso': curso,
        'bloques': clases,
        'jornadas': jornadas,
        'dias': dias,
        'horario': horario,
    })

def validar_hrs_plan(casillas, plan_asig_hrs):
    errores, nombres = [], {}
    hrs_usadas = defaultdict(float)
    por_bloque = Counter((c['dia'], c['hora_inicio']) for c in casillas)

    for c in casillas:
        es_electivo = c['asignatura'].areas_planes_diferenciales_id_id is not None
        # los electivos siempre cuentan 1 hr, solo las asignaturas normales que comparten bloque cuentan 0.5 hrs.
        compartido = por_bloque[(c['dia'], c['hora_inicio'])] > 1 and not es_electivo

        hrs_usadas[c['asignatura_id']] += 0.5 if compartido else 1
        nombres[c['asignatura_id']] = c['asignatura'].nombres_asignatura_id.nombre

    for asig_id, total in hrs_usadas.items():
        permitidas = plan_asig_hrs.get(asig_id, 0)

        if total > permitidas:
            errores.append(f'{nombres[asig_id]} tiene {total:g} hrs asignadas y el plan de estudio del curso solo permite {permitidas:g} hrs.')
    return errores

# Se agregan curso_id y horario para identificar el curso que se está
# planificando y excluir el horario actual cuando se está editando.
def validar_casillas(casillas, anio, ids_plan, jornada, curso_id, horario=None, plan_horas=None):
    errores = []
    docentes_ids = {c['docente_id'] for c in casillas}

    asignaturas_db = (
        Asignatura.objects.select_related('nombres_asignatura_id')
        .in_bulk({c['asignatura_id'] for c in casillas})
    )

    aulas_db = Aula.objects.in_bulk({c['aula_id'] for c in casillas})
    docente_db = Usuario.objects.in_bulk(docentes_ids)

    cargas_db = {
        c.usuario_id.pk: c
        for c in CargaHoraria.objects
        .filter(usuario_id__in=docentes_ids, anio_planificacion=anio)
        .select_related('usuario_id')
    }

    bloques_db = {
        (b.dia, b.hora_inicio, b.hora_termino): b
        for b in Bloque.objects.filter(hora_inicio__in={c['hora_inicio'] for c in casillas})
    }

    asig_por_docente = {
        u.pk: {a.pk for a in u.asignatura_id.all()}
        for u in Usuario.objects.filter(pk__in=docentes_ids).prefetch_related('asignatura_id')
    }

    datos_ok = True
    sin_carga, vistos = set(), set()

    for c in casillas:
        c['asignatura'] = asignaturas_db.get(c['asignatura_id'])
        c['carga'] = cargas_db.get(c['docente_id'])
        c['bloque'] = bloques_db.get((c['dia'], c['hora_inicio'], c['hora_termino']))
        c['aula'] = aulas_db.get(c['aula_id'])

        # Se permite que las asignaturas electivas se asignen en una jornada
        # diferente a la seleccionada. Las asignaturas normales deben respetarla.
        if (
            c['jornada'] != jornada
            and (
                not c['asignatura']
                or c['asignatura'].areas_planes_diferenciales_id_id is None
            )
        ):
            errores.append('Hay horas de clase que no pertenecen a la jornada seleccionada.')
            datos_ok = False

        if not c['asignatura']:
            errores.append('Una asignatura seleccionada ya no existe.')
            datos_ok = False
        elif ids_plan is not None and c['asignatura_id'] not in ids_plan:
            errores.append(f'La asignatura "{c["asignatura"].nombres_asignatura_id.nombre}" no pertenece al plan de estudio del curso.')
            datos_ok = False

        if c['docente_id'] not in docente_db:
            errores.append('Un docente seleccionado ya no existe.')
            datos_ok = False
        elif c['asignatura'] and c['carga'] and c['asignatura_id'] not in asig_por_docente.get(c['docente_id'], set()):
            errores.append(f'{c["carga"].usuario_id} no tiene asignada la asignatura {c["asignatura"].nombres_asignatura_id.nombre}.')
            datos_ok = False

        if not c['carga']:
            sin_carga.add(c['docente_id'])
            datos_ok = False

        if not c['bloque']:
            errores.append(f'No existe el bloque {c["dia"]} {c["hora_inicio"]:%H:%M} en la base de datos.')
            datos_ok = False

        if not c['aula']:
            errores.append('Un aula seleccionada ya no existe.')
            datos_ok = False

        clave = (c['dia'], c['hora_inicio'], c['asignatura_id'], c['docente_id'])

        if clave in vistos:
            errores.append('Hay una asignatura repetida con el mismo docente en un mismo bloque.')
            datos_ok = False
        vistos.add(clave)

    for d in sin_carga:
        if d in docente_db:
            errores.append(f'{docente_db[d]} no tiene una carga horaria para el año {anio}.')

    ocupados_slot0 = {(c['dia'], c['hora_inicio']) for c in casillas if c['slot'] == 0}

    for c in casillas:
        if c['slot'] == 1 and (c['dia'], c['hora_inicio']) not in ocupados_slot0:
            errores.append('Hay un bloque con segunda asignatura pero sin primera asignatura.')
            datos_ok = False
            break

    if datos_ok:
        # Se consultan las clases de otros horarios del mismo año para detectar
        # conflictos de docentes, aulas y asignaturas en los mismos bloques.
        otros = BloqueDeClase.objects.filter(horario_id__anio_planificacion=anio)

        # Al editar un horario, se excluyen sus propias clases de la consulta
        # para evitar que entren en conflicto con los datos que se están modificando.
        if horario:
            otros = otros.exclude(horario_id=horario)

        bloque_ids = [c['bloque'].pk for c in casillas]

        # Se obtienen únicamente las clases existentes que coinciden con los
        # bloques que se están intentando asignar.
        clases_otros = list(
            otros.filter(bloque_id__in=bloque_ids)
            .select_related(
                'usuario_id', 'bloque_id', 'curso_id',
                'aula_id', 'asignatura_id'
            )
        )

        for c in casillas:
            # Se identifican las clases existentes en el mismo bloque horario.
            mismo_bloque = [
                e for e in clases_otros
                if e.bloque_id_id == c['bloque'].pk
            ]

            # Se comprueba si la asignatura que se intenta asignar es electiva.
            es_electivo = (
                c['asignatura'].areas_planes_diferenciales_id_id is not None
            )

            # Se buscan las clases existentes que corresponden a la misma
            # asignatura electiva y que están en el mismo bloque.
            misma_asignatura = [
                e for e in mismo_bloque
                if e.asignatura_id_id == c['asignatura_id']
                and e.asignatura_id.areas_planes_diferenciales_id_id is not None
            ]

            # Se identifican los cursos que ya tienen asignada esa electiva.
            cursos_asignatura = {
                e.curso_id_id for e in misma_asignatura
            }

            # Se obtienen las asignaciones de esa electiva que pertenecen
            # a cursos distintos del curso que se está planificando.
            electivo_compartido = [
                e for e in misma_asignatura
                if e.curso_id_id != curso_id
            ]

            # Inicialmente no se permite compartir la asignatura.
            puede_compartir = False

            if es_electivo and electivo_compartido:

                # Se impide que una misma electiva sea asignada a un tercer curso.
                if len(cursos_asignatura) >= 2 and curso_id not in cursos_asignatura:
                    errores.append(
                        f'El electivo {c["asignatura"].nombres_asignatura_id.nombre} '
                        f'ya está asignado a dos cursos en ese bloque. No puede agregarse a un tercer curso.'
                    )

                # Se permite compartir únicamente si todos los cursos existentes
                # utilizan el mismo docente y la misma aula.
                elif all(
                    e.usuario_id_id == c['docente_id']
                    and e.aula_id_id == c['aula'].pk
                    for e in electivo_compartido
                ):
                    puede_compartir = True

                # Si cambia el docente o el aula, no se permite compartir la electiva.
                else:
                    errores.append(
                        f'El electivo {c["asignatura"].nombres_asignatura_id.nombre} '
                        f'ya está asignado en ese bloque con otro docente o aula.'
                    )

            # Se valida si el docente ya está ocupado en el mismo bloque.
            # Se excluye la clase electiva compartida cuando cumple las condiciones.
            docente_ocupado = [
                e for e in mismo_bloque
                if e.usuario_id_id == c['docente_id']
                and not (puede_compartir and e in electivo_compartido)
            ]

            # Se valida si el aula ya está ocupada en el mismo bloque.
            # También se excluye la clase electiva que se permite compartir.
            aula_ocupada = [
                e for e in mismo_bloque
                if e.aula_id_id == c['aula'].pk
                and not (puede_compartir and e in electivo_compartido)
            ]

            # Si existe otro horario que utiliza al docente en ese bloque,
            # se informa el conflicto.
            if docente_ocupado:
                e = docente_ocupado[0]
                errores.append(
                    f'{c["carga"].usuario_id} ya tiene clase el {c["bloque"].get_dia_display()} '
                    f'a las {c["hora_inicio"]:%H:%M} en el curso {e.curso_id}.'
                )

            # Si existe otro horario que utiliza el aula en ese bloque,
            # se informa que el espacio no está disponible.
            if aula_ocupada:
                e = aula_ocupada[0]
                errores.append(
                    f'El aula {c["aula"]} ya está ocupada el {c["bloque"].get_dia_display()} '
                    f'a las {c["hora_inicio"]:%H:%M} por el curso {e.curso_id}.'
                )
        
        errores += conflictos_no_lectivos(casillas, cargas_db)

        if plan_horas is not None:
            errores += validar_hrs_plan(casillas, plan_horas)

        # Horas de contrato: bloques DISTINTOS de otros horarios + bloques distintos de este
        nuevos = defaultdict(set)

        for c in casillas:
            nuevos[c['docente_id']].add(c['bloque'].pk)

        existentes = defaultdict(set)

        for usuario_id, bloque_id in (
            otros.filter(usuario_id__in=list(nuevos))
            .order_by()
            .values_list('usuario_id', 'bloque_id')
            .distinct()
        ):
            existentes[usuario_id].add(bloque_id)

        for docente_id, bloques in nuevos.items():
            carga = cargas_db[docente_id]
            total = len(existentes[docente_id] | bloques) # la union evita contar dos veces un bloque compartido (electivo en 2 cursos)

            if total > carga.hrs_contrato:
                errores.append(
                    f'{carga.usuario_id} no puede sobrepasar sus horas de contrato (Hrs de contrato: {carga.hrs_contrato:g} / Hrs asignadas: {total}).'
                )
    return list(dict.fromkeys(errores))

@login_required
def ListHorarios(request):
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    horarios = Horario.objects.select_related('plan_de_estudio_id__curso_id').filter(plan_de_estudio_id__curso_id__anio_planificacion=periodo_actual)

    # Cursos que ya tienen horario
    ids_cursos = set(horarios.values_list('plan_de_estudio_id__curso_id', flat=True))
    cursos = list(Curso.objects.filter(pk__in=ids_cursos))

    if request.user.rol.name == 'Docente':
        curso_sel = next((c for c in cursos if c.usuario_id == request.user), None)
        
    else:
        curso_sel = next((c for c in cursos if c.pk == a_int(request.GET.get('curso'))), None)
        if curso_sel is None and cursos:
            curso_sel = cursos[0]

    jornadas, horario_sel = [], None

    if curso_sel:
        horario_sel = horarios.filter(plan_de_estudio_id__curso_id=curso_sel).order_by('-anio_planificacion').first()

        if horario_sel:
            clases = (
                BloqueDeClase.objects
                .filter(horario_id=horario_sel)
                .select_related('bloque_id', 'asignatura_id__nombres_asignatura_id', 'usuario_id', 'aula_id')
                .order_by('pk')
            )
            jornadas = jornadas_de_horario(horario_sel, clases)

    periodo = None
    periodo_estado = None
    periodo_dias = 0
    if horario_sel and horario_sel.anio_planificacion:
        periodo = AnioPlanificacion.objects.filter(anio=horario_sel.anio_planificacion).first()
    if periodo:
        periodo_estado, periodo_dias = estado_periodo(periodo)
    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/horarios/horarioslist.html', {
        'horarios': horarios,
        'cursos': cursos,
        'curso_sel': curso_sel,
        'horario_sel': horario_sel,
        'jornadas': jornadas,
        'dias': dias,
        'periodo': periodo,
        'periodo_estado': periodo_estado,
        'periodo_dias': periodo_dias,
    })

def leer_casillas(post, bloques_por_jornada):
    casillas, errores = [], [] 

    for clave in post:
        m = PATRON_CASILLA.match(clave)
        if not m:
            continue

        jornada, fila, dia, slot = m.group(1), int(m.group(2)), int(m.group(3)), int(m.group(4))
        sufijo = f'{jornada}_{fila}_{dia}_{slot}'
        asignatura_id = post.get(clave)
        docente_id = post.get(f'docente_{sufijo}')
        aula_id = post.get(f'aula_{sufijo}')

        if not (asignatura_id or docente_id or aula_id):
            continue
        
        if not (asignatura_id and docente_id and aula_id):
            errores.append('Hay una casilla incompleta: falta asignatura, docente o aula.')
            continue

        try:
            bloque = bloques_por_jornada[jornada][fila - 1]
            casillas.append({
                'jornada': jornada,
                'slot': slot,
                'hora_inicio': bloque['hora_inicio'],
                'hora_termino': bloque['hora_termino'],
                'dia': DIAS_CODIGO[dia],
                'asignatura_id': int(asignatura_id),
                'docente_id': int(docente_id),
                'aula_id': int(aula_id),
            })
        except (IndexError, KeyError, ValueError):
            errores.append('Se recibió una casilla con una posición inválida.')

    casillas.sort(key=lambda c: c['slot'])
    return casillas, errores

def restaurar_casillas(post):
    restauradas = []

    for clave in post:
        m = PATRON_CASILLA.match(clave)
        if not m:
            continue

        jornada, fila, dia, slot = m.groups()
        sufijo = f'{jornada}_{fila}_{dia}_{slot}'
        asignatura = post.get(clave)
        docente = post.get(f'docente_{sufijo}')
        aula = post.get(f'aula_{sufijo}')

        if asignatura and docente:
            restauradas.append({
                'clave': sufijo,
                'asignatura': asignatura,
                'docente': docente,
                'aula': aula,
            })
    return restauradas

def datos_para_horario(anio):
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    filas = PlanDeEstudio.objects.select_related('curso_id', 'asignatura_id').filter(curso_id__anio_planificacion=periodo_actual)
    planes_data = {}

    for p in filas:
        curso = p.curso_id
        entrada = planes_data.setdefault(
            str(curso.pk), {'curso': str(curso), 'asignaturas': []}
        )
        entrada['asignaturas'].append(
            {'id': p.asignatura_id.pk, 'nombre': p.asignatura_id.nombres_asignatura_id.nombre, 'color': p.asignatura_id.color}
        )

    cursos = list(Curso.objects.filter(pk__in=[int(k) for k in planes_data]))

    asignadas = {
        fila['usuario_id']: fila['n']
        for fila in (
            BloqueDeClase.objects
            .filter(horario_id__anio_planificacion=anio)
            .order_by()
            .values('usuario_id')
            .annotate(n=Count('bloque_id', distinct=True))
        )
    }

    cargas = (
        CargaHoraria.objects
        .filter(usuario_id__is_active=True, anio_planificacion=anio)
        .select_related('usuario_id')
        .prefetch_related('usuario_id__asignatura_id') 
        .order_by('usuario_id__name', 'usuario_id__last_name')
    )
    
    docentes_data = [
        {
            'id': c.usuario_id.pk,
            'nombre': str(c.usuario_id),
            'contrato': c.hrs_contrato,
            'asignadas': asignadas.get(c.usuario_id.pk, 0),
            'asignaturas': [a.pk for a in c.usuario_id.asignatura_id.all()],
        }
        for c in cargas
    ]
    return cursos, planes_data, docentes_data

def anio_de_planificacion(hoy=None):
    periodo = AnioPlanificacion.vigente(hoy)
    if periodo:
        return periodo.anio
    hoy = hoy or date.today()
    return hoy.year + 1 if hoy.month >= 8 else hoy.year

def conflictos_no_lectivos(casillas, cargas_db): # devuelve errores para las casillas si un docente ya tiene una hora no lectiva en ese bloque
    errores = []
    
    no_lectivos = {
        (usuario_id, bloque_id): tipo
        for usuario_id, bloque_id, tipo in BloqueNoLectivo.objects.filter(
            carga_horaria_id__in=[c.pk for c in cargas_db.values()], bloque_id__in=[c['bloque'].pk for c in casillas]
        ).values_list('carga_horaria_id__usuario_id', 'bloque_id', 'tipo_hora')
    }

    for c in casillas:
        tipo = no_lectivos.get((c['docente_id'], c['bloque'].pk))
        if tipo:
            errores.append(
                f'{c["carga"].usuario_id} tiene una hora no lectiva '
                f'({BloqueNoLectivo.HoraNoLectiva(tipo).label}) el {c["bloque"].get_dia_display()} '
                f'a las {c["hora_inicio"]:%H:%M}.'
            )
    return errores

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def CreateHorario(request):
    if request.user.rol.name == 'Docente':
        horario = get_object_or_404(Horario.objects.all())

    bloques_por_jornada = obtener_bloques_por_jornada()
    errores = {}
    anio = anio_de_planificacion()  

    if request.method == 'POST':
        errores = {
            'plan': [], 'casillas': []
        }

        jornada = request.POST.get('jornada', '')

        if jornada not in JORNADAS:
            errores['casillas'].append('Seleccione una jornada válida.')

        # Curso (plan de estudio)
        curso = Curso.objects.filter(pk=a_int(request.POST.get('curso_id'))).first()
        plan = None
        ids_plan = None
        plan_horas = None

        if not curso:
            errores['plan'].append('Seleccione un curso disponible.')
        else:
            filas_plan = PlanDeEstudio.objects.filter(curso_id=curso)
            plan = filas_plan.first()
            plan_horas = {p.asignatura_id_id: float(p.hrs_asignatura) for p in filas_plan}
            ids_plan = set(plan_horas)

            if not plan:
                errores['plan'].append(f'El curso {curso} no tiene plan de estudio registrado.')
            elif Horario.objects.filter(
                plan_de_estudio_id__curso_id=curso, anio_planificacion=anio
            ).exists():
                errores['plan'].append(f'El curso {curso} ya tiene un horario para el año {anio}.')

        casillas, errores_casillas = leer_casillas(request.POST, bloques_por_jornada)
        errores['casillas'] += errores_casillas
        if not casillas:
            errores['casillas'].append('Asigne al menos una hora de clase.')

        # Se ejecuta la validación de las casillas solamente cuando existe
        # una jornada válida y se ha seleccionado un curso.
        elif jornada in JORNADAS and curso:
            # Se envía el ID del curso para controlar la cantidad de cursos
            # que pueden compartir una misma asignatura electiva.
            errores['casillas'] += validar_casillas(casillas, anio, ids_plan, jornada, curso.pk, plan_horas=plan_horas)

        if not any(errores.values()):
            with transaction.atomic():
                horario = Horario.objects.create(
                    plan_de_estudio_id=plan,
                    anio_planificacion=anio,
                    jornada=jornada,
                )
                guardar_clases(horario, curso, casillas)
                recalcular_hrs_aula({c['docente_id'] for c in casillas}, anio)

            messages.success(request, 'Horario creado correctamente.')
            return redirect('horarios')

    cursos, planes_data, docentes_data = datos_para_horario(anio)
    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/horarios/horariocreate.html', {
        'bloques_jm': bloques_por_jornada['JM'],
        'bloques_jt': bloques_por_jornada['JT'],
        'dias': dias,
        'cursos': cursos,
        'aulas': Aula.objects.all(),
        'datos': {
            'planes': planes_data,
            'docentes': docentes_data,
            'previas': restaurar_casillas(request.POST) if request.method == 'POST' else [],
        },
        'errores': errores,
        'curso_sel': request.POST.get('curso_id', ''),
        'jornada_sel': request.POST.get('jornada', 'JM'),
        'anio_sel': anio,
    })

def casillas_de_horario(horario, bloques_por_jornada):
    jornada = horario.jornada

    posiciones = {
        (b['hora_inicio'], b['hora_termino']): fila
        for fila, b in enumerate(bloques_por_jornada[jornada], start=1)
    }

    dia_num = {codigo: n for n, codigo in DIAS_CODIGO.items()}
    usados = defaultdict(int)
    previas = []

    clases = (
        BloqueDeClase.objects.filter(horario_id=horario)
        .select_related('bloque_id').order_by('pk')
    )

    for c in clases:
        fila = posiciones.get((c.bloque_id.hora_inicio, c.bloque_id.hora_termino))

        if not fila:
            continue

        dia = dia_num[c.bloque_id.dia]
        slot = usados[(fila, dia)]
        usados[(fila, dia)] += 1

        if slot >= MAX_CLASES_POR_BLOQUE:
            continue
        
        previas.append({
            'clave': f'{jornada}_{fila}_{dia}_{slot}',
            'asignatura': c.asignatura_id_id,
            'docente': c.usuario_id_id,
            'aula': c.aula_id_id,
        })
    return previas, jornada

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def UpdateHorario(request, pk):
    horario = get_object_or_404(
        Horario.objects.select_related('plan_de_estudio_id__curso_id'), pk=pk
    )
    curso = horario.plan_de_estudio_id.curso_id
    anio = horario.anio_planificacion
    bloques_por_jornada = obtener_bloques_por_jornada()
    errores = {}

    previas, jornada_sel = casillas_de_horario(horario, bloques_por_jornada)

    if request.method == 'POST':
        errores = {'casillas': []}
        previas = restaurar_casillas(request.POST)

        jornada_sel = request.POST.get('jornada', '')

        if jornada_sel not in JORNADAS:
            errores['casillas'].append('Seleccione una jornada válida.')
            jornada_sel = horario.jornada

        if anio is None:
            errores['casillas'].append('Este horario no tiene año de planificación.')

        filas_plan = PlanDeEstudio.objects.filter(curso_id=curso)
        plan_horas = {p.asignatura_id_id: float(p.hrs_asignatura) for p in filas_plan}
        ids_plan = set(plan_horas)

        casillas, errores_casillas = leer_casillas(request.POST, bloques_por_jornada)
        errores['casillas'] += errores_casillas

        if not casillas:
            errores['casillas'].append('Asigne al menos una hora de clase.')
        elif anio is not None and not errores['casillas']:
            # Se envía el ID del curso y el horario actual para validar
            # los conflictos sin comparar el horario consigo mismo.
            errores['casillas'] += validar_casillas(
                casillas, anio, ids_plan, jornada_sel, curso.pk, horario=horario, plan_horas=plan_horas
            )

        if not any(errores.values()):
            with transaction.atomic():
                docentes_previos = set(
                    BloqueDeClase.objects.filter(horario_id=horario)
                    .values_list('usuario_id', flat=True)
                )

                BloqueDeClase.objects.filter(horario_id=horario).delete()
                guardar_clases(horario, curso, casillas)
                
                horario.jornada = jornada_sel
                horario.save(update_fields=['jornada'])
                recalcular_hrs_aula(docentes_previos | {c['docente_id'] for c in casillas}, anio)

            messages.success(request, 'Horario actualizado correctamente.')
            return redirect(f"{reverse('horarios')}?curso={curso.pk}")

    cursos, planes_data, docentes_data = datos_para_horario(anio)
    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/horarios/horarioupdate.html', {
        'horario': horario,
        'curso': curso,
        'anio': anio,
        'bloques_jm': bloques_por_jornada['JM'],
        'bloques_jt': bloques_por_jornada['JT'],
        'dias': dias,
        'aulas': Aula.objects.all(),
        'datos': {
            'planes': planes_data,
            'docentes': docentes_data,
            'previas': previas,
        },
        'errores': errores,
        'jornada_sel': jornada_sel,
    })

@login_required
def ExportarHorario(request):
    if request.method != 'POST':
        messages.error(request, 'Solicitud de exportación inválida')
        return redirect('horarios')

    cursos_seleccionados = [
        curso_id.strip()
        for curso_id in request.POST.getlist('curso_id')
        if curso_id.strip()
    ]
    valores_exportar_todos = request.POST.getlist('exportar_todo')
    if (
        len(valores_exportar_todos) != 1
        or valores_exportar_todos[0] not in ('', '1')
    ):
        messages.error(request, 'Selección de exportación inválida')
        return redirect('horarios')

    exportar_todos = valores_exportar_todos[0] == '1'
    if exportar_todos and cursos_seleccionados:
        messages.error(request, 'Seleccione un curso o todos los cursos')
        return redirect('horarios')
    
    if not exportar_todos and len(cursos_seleccionados) != 1:
        messages.error(request, 'Seleccione un curso o todos los cursos')
        return redirect('horarios')

    ultimo_horario = (
        Horario.objects
        .filter(plan_de_estudio_id__curso_id=OuterRef('plan_de_estudio_id__curso_id'))
        .order_by('-anio_planificacion', '-pk')
        .values('pk')[:1]
    )
    orden_nivel = Case(
        *[
            When(
                plan_de_estudio_id__curso_id__nivel=nivel,
                then=posicion,
            )
            for posicion, nivel in enumerate(Curso.Nivel.values)
        ],
        output_field=IntegerField(),
    )
    horarios = (
        Horario.objects
        .annotate(_horario_reciente=Subquery(ultimo_horario))
        .filter(pk=F('_horario_reciente'))
        .select_related('plan_de_estudio_id__curso_id__usuario_id')
        .order_by(
            orden_nivel,
            'plan_de_estudio_id__curso_id__letra',
        )
    )
    if not exportar_todos:
        curso_id = a_int(cursos_seleccionados[0])
        if curso_id is None:
            messages.error(request, 'Seleccione un curso válido')
            return redirect('horarios')
        horarios = horarios.filter(plan_de_estudio_id__curso_id=curso_id)

    horarios_exportados = list(horarios)
    if not horarios_exportados:
        messages.error(request, 'No hay horarios disponibles para exportar')
        return redirect('horarios')

    cursos = []
    for horario in horarios_exportados:
        curso = horario.plan_de_estudio_id.curso_id
        curso.horario_export = horario
        cursos.append(curso)

    horario_ids = [horario.pk for horario in horarios_exportados]
    bloques = (
        BloqueDeClase.objects
        .filter(horario_id__in=horario_ids)
        .select_related(
            'usuario_id',
            'bloque_id',
            'asignatura_id__nombres_asignatura_id',
            'curso_id',
            'aula_id',
        )
        .order_by(
            'bloque_id__hora_inicio',
            'bloque_id__dia',
            'asignatura_id__ident',
        )
    )
    cargas = (
        CargaHoraria.objects
        .filter(
            usuario_id__in=bloques.values('usuario_id'),
            anio_planificacion__in=[
                horario.anio_planificacion for horario in horarios_exportados
            ],
        )
        .select_related('usuario_id')
    )
    return exportar_horarios(
        cursos,
        cargas,
        bloques,
        guardar_individuales=exportar_todos,
    )

# ----------------------------------- # ERROR 404

def error_404(request):
    return render(request, 'classplanner/notfound.html', status=404)

# ----------------------------------- #

def custom_logout(request):
    logout(request)
    return redirect('login') 