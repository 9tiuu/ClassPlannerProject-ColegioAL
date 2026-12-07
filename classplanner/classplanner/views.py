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
            es_root = (request.user.is_authenticated and getattr(request.user.rol, 'name', None) == 'root')
            
            if not es_root and (not AnioPlanificacion.vigente() or not AnioPlanificacion.activo):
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
    }

    return render(request, 'classplanner/periodoplanificacion/planificacion.html', objects)

class CreatePeriodo(CreateView):
    model = AnioPlanificacion
    form_class = AnioPlanificacionForm
    template_name = 'classplanner/periodoplanificacion/periodocreate.html'
    success_url = reverse_lazy('planificacion')

class UpdatePeriodo(UpdateView):
    model = AnioPlanificacion
    form_class = AnioPlanificacionForm
    template_name = 'classplanner/periodoplanificacion/periodoupdate.html'
    success_url = reverse_lazy('planificacion')

@login_required
@roles_required('root', 'Administrador', 'Director')
@require_POST
def SeleccionarPlanificacion(request, pk):
    periodo = get_object_or_404(AnioPlanificacion, pk=pk)
    with transaction.atomic():
        AnioPlanificacion.objects.filter(activo=True).update(activo=False)  # desactivar todos los periodos
        AnioPlanificacion.objects.filter(pk=periodo.pk).update(activo=True) # activar el periodo seleccionado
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
    print("cursos_origen",cursos_origen)
    if not cursos_origen:
        messages.error(request, 'No hay cursos en el periodo origen para ascender.')
        return redirect('cursos')

    niveles = list(Curso.Nivel.values)
    posicion_nivel = {nivel: posicion for posicion, nivel in enumerate(niveles)}
    # posicion_nivel:  {'1°B': 0, '2°B': 1, '3°B': 2, '4°B': 3, '5°B': 4, '6°B': 5, '7°B': 6, '8°B': 7, '1°M': 8, '2°M': 9, '3°M': 10, '4°M': 11}
    horas_por_nivel = {}
    for curso in cursos_origen:
        horas_por_nivel.setdefault(curso.nivel, curso.horas_plan_total)
    print("horas_por_nivel: ",horas_por_nivel)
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
            print("if nivel_siguiente not in horas_por_nivel: ",horas_por_nivel)
        
        clave_destino = (nivel_siguiente, curso.letra)
        if clave_destino in cursos_periodo_actual:
            print("if clave_destino in cursos_periodo_actual: ", clave_destino, cursos_periodo_actual)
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
        print(cursos_nuevos)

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
        return periodos[0] if periodos else None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['periodos'] = self.get_periodos()
        context['periodo_seleccionado'] = self.get_periodo_seleccionado()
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
            if curso.horas_plan_total == int(curso.horas_plan_total):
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

    def get_queryset(self):
        return Aula.objects.prefetch_related('curso_id')

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class CreateAula(CreateView):
    model = Aula
    form_class = AulaCreateForm
    template_name = 'classplanner/aulas/aulacreate.html'
    success_url = reverse_lazy('aulas')

    def form_valid(self, form):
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

    def form_valid(self, form):
        messages.success(self.request, '¡Aula actualizada con éxito!')
        return super().form_valid(form)

@method_decorator(login_required, name='dispatch')
@method_decorator(roles_required('root'), name='dispatch')
class DeleteAula(DeleteView):
    model = Aula
    template_name = 'classplanner/aulas/auladelete.html'
    success_url = reverse_lazy('aulas')
    context_object_name = 'aula'

    def form_valid(self, form):
        messages.success(self.request, '¡Aula eliminada con éxito!')
        return super().form_valid(form)

# ----------------------------------- # ESTUDIANTES

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def AscenderEstudiantes(request):
    periodo_actual = AnioPlanificacion.objects.filter(activo=True).get()
    queryset = Curso.objects.filter(anio_planificacion=periodo_actual)
    estudiantes = Estudiante.objects.all()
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
        cursos_por_nivel.setdefault(nivel, []).append((curso_id, letra))

    niveles = list(Curso.Nivel.values)
    nivel_siguiente = {
        niveles[i]: niveles[i + 1]
        for i in range(len(niveles) - 1)
    }
    niveles_destino_faltantes = set()
    with transaction.atomic():
        for estudiante in estudiantes.select_related('curso_id'):
            next_nivel = nivel_siguiente.get(estudiante.curso_id.nivel)
            if next_nivel:
                cursos_destino = cursos_por_nivel.get(next_nivel)
                if not cursos_destino:
                    niveles_destino_faltantes.add(next_nivel)
                    continue
                next_curso_id = next(
                    (
                        curso_id
                        for curso_id, letra in cursos_destino
                        if letra == estudiante.curso_id.letra
                    ),
                    cursos_destino[0][0],
                )
                Estudiante.objects.filter(
                    rut=estudiante.rut,
                    curso_id_id=estudiante.curso_id_id,
                ).update(curso_id_id=next_curso_id, promedio=0)

    messages.success(request, '¡Cursos de estudiantes cambiados con éxito!')
    if niveles_destino_faltantes:
        niveles_faltantes = ', '.join(
            nivel for nivel in niveles if nivel in niveles_destino_faltantes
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
                print(anio)
                semestre = archivo.stem.removesuffix('oSemestre').endswith('d') # Es segundo semestre
            except ValueError:
                print()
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
        planes.update({f"{c}": [curso_update, asignaturas_update, horas, curso_update_id]})

    context = {'plandeestudio': [planes[str(c)] for c, _nivel in cursos_ordenados]}

    return render(request, 'classplanner/plandeestudio/plandeestudiolist.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def CreatePlanDeEstudio(request):
    asignaturas = Asignatura.objects.filter(is_active=True)
    cursos = Curso.objects.all()
    context = {'form': PlanDeEstudioCreateForm(), 'asignaturas': asignaturas, 'cursos': cursos}

    return render(request, 'classplanner/plandeestudio/plandeestudiocreate.html', context)

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def CreatePlanDeEstudioForm(request): # hacer validacion hrs plan curso >= total horas ingresadas (solo está en pde.js)
    max_forms = 7
    curso_id = request.POST.get('curso_id')
    horas = request.POST.getlist('hrs_asignatura')
    asignaturas = request.POST.getlist('asignatura_id')
    if request.method == 'POST':
        planes = []
        form = PlanDeEstudioCreateForm(request.POST)
        curso_ids = list(PlanDeEstudio.objects.values_list('curso_id', flat=True))
        
        for raw_curso_id in request.POST.getlist('curso_id'):
            if raw_curso_id in ('', None):
                continue
            try:
                curso_ids.append(int(raw_curso_id))
            except (TypeError, ValueError):
                curso_ids.append(raw_curso_id)
                form.add_error(None, 'Uno de los cursos ingresados no es válido')
                return render(
                    request,
                    'classplanner/plandeestudio/plandeestudioformerror.html',
                    {'form': form},
                )
        #print(f"curso_ids: {curso_ids}\ncurso_ids[:-1]: {curso_ids[:-1]}\nplanes: {planes}")

        if not horas or len(horas) != len(asignaturas):
            form.add_error(None, 'Por favor, complete todos los campos')
            return render(
                request,
                'classplanner/plandeestudio/plandeestudioformerror.html',
                {'form': form},
            )
        else:
            #print("campos completos")
            curso_repetido = int(curso_id) in curso_ids[:-1]
            curso_ids_validos = [curso_id for curso_id in curso_ids if isinstance(curso_id, int)]
            cursos_existentes = set(
                Curso.objects.filter(pk__in=curso_ids_validos).values_list('pk', flat=True)
            )
            cursos_invalidos = [curso_id for curso_id in curso_ids_validos if curso_id not in cursos_existentes]
            #print(f"curso actual: {curso_id}\ncurso repetido: {curso_repetido}\ncursos_invalidos: {cursos_invalidos}")

            for hrs, asignatura_id in zip(horas, asignaturas):
                item_form = PlanDeEstudioCreateForm({
                    'curso_id': curso_id,
                    'hrs_asignatura': hrs,
                    'asignatura_id': asignatura_id,
                }) 

                if not curso_ids_validos or curso_repetido or cursos_invalidos:
                    if curso_repetido:
                        form.add_error(None, 'No puede crear 2 planes de estudio para un mismo curso')
                    else:
                        form.add_error(None, 'Uno de los cursos ingresados no es válido')
                    return render(
                        request,
                        'classplanner/plandeestudio/plandeestudioformerror.html',
                        {'form': form},
                    )

                if item_form.is_valid():
                    #print(hrs)
                    if int(hrs) > 0:
                        planes.append(item_form.cleaned_data)
                else:
                    form = PlanDeEstudioCreateForm(request.POST)
                    form.add_error(None, 'Datos inválidos')
                    form = item_form
                    break
            else:
                with transaction.atomic():
                    curso = Curso.objects.select_for_update().filter(
                        pk=curso_id,
                    ).first()
                    if curso is None:
                        form.add_error(None, 'Uno de los cursos ingresados no es válido')
                        return render(
                            request,
                            'classplanner/plandeestudio/plandeestudioformerror.html',
                            {'form': form},
                        )
                    if PlanDeEstudio.objects.filter(curso_id=curso).exists():
                        form.add_error(
                            None,
                            'No puede crear 2 planes de estudio para un mismo curso',
                        )
                        return render(
                            request,
                            'classplanner/plandeestudio/plandeestudioformerror.html',
                            {'form': form},
                        )
                    PlanDeEstudio.objects.bulk_create(
                        [PlanDeEstudio(**plan) for plan in planes]
                    )
                    
                messages.success(
                    request,
                    '¡Planes de estudio añadidos con éxito!'
                )
                response = render(
                    request,
                    'classplanner/plandeestudio/plandeestudioform.html',
                )
                response['X-Planes-Guardados'] = 'true'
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

    for i in horas:
        #print(i)
        if int(i) > 8:
            form = PlanDeEstudioCreateForm(request.POST)
            form.add_error(None, 'Selecciona una asignatura e indica sus horas.')

    if request.method == 'POST' and form.errors:
        return render(
            request,
            'classplanner/plandeestudio/plandeestudioformerror.html',
            {'form': form},
        )
    elif request.method == 'POST':
        return render(
            request,
            'classplanner/plandeestudio/plandeestudiolist.html',
        )

    return render(request, 'classplanner/plandeestudio/plandeestudioform.html', {'form': form})

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def UpdatePlanDeEstudio(request, pk=None):
    curso = Curso.objects.get(pk=pk)
    horasCurso = int(curso.horas_plan_total)
    pdeModel = PlanDeEstudio.objects.all()
    asignaturasModel = Asignatura.objects.filter(is_active=True)
    asignaturasSelected = list(pdeModel.filter(curso_id=curso.id).values_list('asignatura_id__ident','hrs_asignatura'))
    pdes = list(pdeModel.filter(curso_id=curso.id).values_list('pk', 'asignatura_id__ident'))
    print("pdes: ",pdes)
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
def UpdatePlanDeEstudioForm(request, pk=None): # hacer validacion hrs plan curso >= total horas ingresadas (solo está en pde.js)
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
                    'hrs_asignatura': hrs,
                    'asignatura_id': asignatura_id,
                })

                if not item_form.is_valid():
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
                    if not float(nuevoPlan.hrs_asignatura) < 1:
                        planesCreate.append(nuevoPlan)
                elif float(hrs) < 1:
                    planesDelete.append(plan)
                else:
                    plan.hrs_asignatura = item_form.cleaned_data['hrs_asignatura']
                    plan.asignatura_id = item_form.cleaned_data['asignatura_id']

                    if not float(hrs) < 1:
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
                    PlanDeEstudio.objects.filter(
                        pk__in=[plan.pk for plan in planesDelete]
                    ).delete()
                limpiar_notas_huerfanas(curso)

            response = render(
                request,
                'classplanner/plandeestudio/plandeestudioupdateform.html',
            )
            response['X-Planes-Guardados'] = 'true'
            response['X-Planes-Guardados-Msg'] = '¡Plan de estudio actualizado con éxito!'
            return response
        
    elif request.method == 'GET':
        form = PlanDeEstudioCreateForm()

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
        periodo_actual = AnioPlanificacion.objects.filter(activo=True).get().anio
        queryset = CargaHoraria.objects.filter(anio_planificacion=periodo_actual)
        return queryset

DIAS_CODIGO = {1: 'L', 2: 'M', 3: 'X', 4: 'J', 5: 'V'}
PATRON_CASILLA = re.compile(r'^asignatura_(JM|JT)_(\d+)_(\d+)$')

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
                print(anio)
            except ValueError:
                print('valueerror')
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

def es_recreo(inicio, termino):
    # deteccion de un bloque correspondiente a recreo; detecta si dura menos de 30 min
    duracion = (datetime.combine(date.today(), termino) - datetime.combine(date.today(), inicio)).total_seconds() / 60
    return duracion < 30

def obtener_bloques_por_jornada():
    vistos = set()
    bloques_jm, bloques_jt = [], []

    for b in Bloque.objects.order_by('hora_inicio', 'hora_termino'):
        clave = (b.hora_inicio, b.hora_termino)
        if clave in vistos:
            continue
        vistos.add(clave)

        item = {
            'hora_inicio': b.hora_inicio,
            'hora_termino': b.hora_termino,
            'es_recreo': es_recreo(b.hora_inicio, b.hora_termino),
        }

        if time(7, 45) <= b.hora_inicio < time(13, 30):
            bloques_jm.append(item)
        elif time(14, 0) <= b.hora_inicio < time(19, 0):
            bloques_jt.append(item)

    return {'JM': bloques_jm, 'JT': bloques_jt}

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

    clases = (
        BloqueDeClase.objects
        .filter(usuario_id=docente, horario_id__anio_planificacion=anio)
        .select_related('bloque_id', 'asignatura_id', 'curso_id')
    )

    ocupadas = {
        (c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino): c
        for c in clases
    }

    jornadas = []
    bloques_por_jornada = obtener_bloques_por_jornada()

    for codigo_jornada, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
        filas, tiene_clases = [], False

        for cantidad, b in enumerate(bloques_por_jornada[codigo_jornada], start=1):
            celdas = [
                ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']))
                for n in sorted(DIAS_CODIGO)
            ]

            if any(celdas):
                tiene_clases = True
            filas.append({**b, 'cantidad':cantidad, 'celdas':celdas})

        if tiene_clases:
            jornadas.append({'codigo_jornada':codigo_jornada, 'nombre':nombre, 'filas':filas})

    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    return render(request, 'classplanner/cargahoraria/cargahorariaupdate.html', {
        'carga': carga,
        'docente': docente,
        'anio': anio,
        'jornadas': jornadas,
        'total_bloques': len(clases),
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

    recreos = {
        (DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino'])
        for filas in bloques_por_jornada.values()
        for b in filas if b.get('es_recreo')
        for n in DIAS_CODIGO
    }

    clases = (
        BloqueDeClase.objects
        .filter(usuario_id=docente, horario_id__anio_planificacion=anio)
        .select_related('bloque_id', 'asignatura_id', 'curso_id')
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
                    CargaHoraria.objects.select_for_update().get(pk=carga.pk)

                    if BloqueNoLectivo.objects.filter(carga_horaria_id=carga, bloque_id__in=ids).exists():
                        errores['bloques'].append('Alguno de los bloques ya tiene una hora no lectiva asignada.')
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

    ocupadas = {
        (c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino): c
        for c in clases
    }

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
            celdas = []

            for n in sorted(DIAS_CODIGO):
                clave = (DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino'])
                clase = ocupadas.get(clave)
                no_lect = no_lectivos.get(clave)
                bloque = bloques_db.get(clave)

                if clase:
                    celdas.append({'tipo': 'clase', 'clase': clase})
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
        'total_bloques': len(clases),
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

    print(periodo, curso, curso.pk)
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

    ocupadas = {
        (c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino): c
        for c in clases
    }

    for codigo, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
        filas, tiene_clases = [], False

        # numero = forloop.counter de la creación (cuenta también los recreos)
        for numero, b in enumerate(bloques_por_jornada[codigo], start=1):
            celdas = [
                ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']))
                for n in sorted(DIAS_CODIGO)
            ]
            
            if any(celdas):
                tiene_clases = True
            filas.append({**b, 'numero': numero, 'celdas': celdas})

        if tiene_clases: # solo se muestran las jornadas con clases
            jornadas.append({'codigo': codigo, 'nombre': nombre, 'filas': filas})

    dias = [(1, 'Lunes'), (2, 'Martes'), (3, 'Miércoles'), (4, 'Jueves'), (5, 'Viernes')]

    #

    return render(request, 'classplanner/horarios/horariohistoricodetalle.html', {
        'cargahoraria': cargas,
        'curso': curso,
        'bloques': clases,
        'jornadas': jornadas,
        'dias': dias,
        'horario': horario,
    })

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

        clases = (
            BloqueDeClase.objects
            .filter(curso_id=curso_sel)
            .select_related('bloque_id', 'asignatura_id__nombres_asignatura_id', 'usuario_id', 'aula_id')
        )

        ocupadas = {
            (c.bloque_id.dia, c.bloque_id.hora_inicio, c.bloque_id.hora_termino): c
            for c in clases
        }

        bloques_por_jornada = obtener_bloques_por_jornada()

        for codigo, nombre in (('JM', 'Jornada de mañana'), ('JT', 'Jornada de tarde')):
            filas, tiene_clases = [], False

            # numero = forloop.counter de la creación (cuenta también los recreos)
            for numero, b in enumerate(bloques_por_jornada[codigo], start=1):
                celdas = [
                    ocupadas.get((DIAS_CODIGO[n], b['hora_inicio'], b['hora_termino']))
                    for n in sorted(DIAS_CODIGO)
                ]
                
                if any(celdas):
                    tiene_clases = True
                filas.append({**b, 'numero': numero, 'celdas': celdas})

            if tiene_clases: # solo se muestran las jornadas con clases
                jornadas.append({'codigo': codigo, 'nombre': nombre, 'filas': filas})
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

        jornada, fila, dia = m.group(1), int(m.group(2)), int(m.group(3))
        asignatura_id = post.get(clave)
        docente_id = post.get(f'docente_{jornada}_{fila}_{dia}')
        aula_id = post.get(f'aula_{jornada}_{fila}_{dia}') 

        if not (asignatura_id or docente_id or aula_id):
            continue  # casilla vacía
        if not (asignatura_id and docente_id and aula_id):
            errores.append('Hay una casilla incompleta: falta asignatura, docente o aula.')
            continue

        try:
            bloque = bloques_por_jornada[jornada][fila - 1] # forloop.counter
            casillas.append({
                'hora_inicio': bloque['hora_inicio'],
                'hora_termino': bloque['hora_termino'],
                'dia': DIAS_CODIGO[dia],
                'asignatura_id': int(asignatura_id),
                'docente_id': int(docente_id),
                'aula_id': int(aula_id),  
            })
        except (IndexError, KeyError, ValueError):
            errores.append('Se recibió una casilla con una posición inválida.')

    return casillas, errores

def restaurar_casillas(post):
    restauradas = [] # Devuelve las casillas del POST para repintarlas tras un error
    for clave in post:
        m = PATRON_CASILLA.match(clave)
        if not m:
            continue
        jornada, fila, dia = m.groups()
        asignatura = post.get(clave)
        docente = post.get(f'docente_{jornada}_{fila}_{dia}')
        aula = post.get(f'aula_{jornada}_{fila}_{dia}')  
        if asignatura and docente:
            restauradas.append({
                'clave': f'{jornada}_{fila}_{dia}',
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
            .annotate(n=Count('id'))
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
def CreateHorario(request): # Pendiente: validar asignaturas asignadas en bloques si: total de casillas (por asignatura) es == hrs registradas en el plan de estudio 
    if request.user.rol.name == 'Docente':
        horario = get_object_or_404(Horario.objects.all())

    bloques_por_jornada = obtener_bloques_por_jornada()
    errores = {}
    anio = anio_de_planificacion()  

    if request.method == 'POST':
        errores = {
            'plan': [], 'casillas': []
        }

        # Curso (plan de estudio)
        curso = Curso.objects.filter(pk=a_int(request.POST.get('curso_id'))).first()
        plan = None
        ids_plan = None

        if not curso:
            errores['plan'].append('Seleccione un curso disponible.')
        else:
            filas_plan = PlanDeEstudio.objects.filter(curso_id=curso)
            plan = filas_plan.first()
            ids_plan = set(filas_plan.values_list('asignatura_id', flat=True))

            if not plan:
                errores['plan'].append(f'El curso {curso} no tiene plan de estudio registrado.')
            elif Horario.objects.filter(
                plan_de_estudio_id__curso_id=curso, anio_planificacion=anio
            ).exists():
                errores['plan'].append(f'El curso {curso} ya tiene un horario para el año {anio}.')

        # Casillas
        casillas, errores_casillas = leer_casillas(request.POST, bloques_por_jornada)
        errores['casillas'] += errores_casillas
        if not casillas:
            errores['casillas'].append('Asigne al menos una hora de clase.')

        if casillas:
            asignaturas_db = (
                Asignatura.objects
                .select_related('nombres_asignatura_id')
                .in_bulk({c['asignatura_id'] for c in casillas})
            )
            aulas_db = Aula.objects.in_bulk({c['aula_id'] for c in casillas}) 

            # solo cargas del año del horario
            cargas_db = {
                c.usuario_id.pk: c
                for c in CargaHoraria.objects
                .filter(
                    usuario_id__in={c['docente_id'] for c in casillas},
                    anio_planificacion=anio,
                )
                .select_related('usuario_id')
            }

            bloques_db = {
                (b.dia, b.hora_inicio, b.hora_termino): b
                for b in Bloque.objects.filter(hora_inicio__in={c['hora_inicio'] for c in casillas})
            }

            datos_ok = True
            docentes_sin_cargas = set()
            docente_db = Usuario.objects.in_bulk({c['docente_id'] for c in casillas})

            asig_por_docente = {
                u.pk: {a.pk for a in u.asignatura_id.all()}
                for u in Usuario.objects.filter(pk__in={c['docente_id'] for c in casillas}).prefetch_related('asignatura_id')
            }

            for c in casillas:
                c['asignatura'] = asignaturas_db.get(c['asignatura_id'])
                c['carga'] = cargas_db.get(c['docente_id'])
                c['bloque'] = bloques_db.get((c['dia'], c['hora_inicio'], c['hora_termino']))
                c['aula'] = aulas_db.get(c['aula_id'])

                if not c['asignatura']:
                    errores['casillas'].append('Una asignatura seleccionada ya no existe.')
                    datos_ok = False
                elif ids_plan is not None and c['asignatura_id'] not in ids_plan:
                    errores['casillas'].append(f'La asignatura "{c["asignatura"].nombres_asignatura_id.nombre}" no pertenece al plan de estudio del curso.')
                    datos_ok = False

                if c['asignatura'] and c['carga'] and c['asignatura_id'] not in asig_por_docente.get(c['docente_id'], set()):
                    errores['casillas'].append(
                        f'{c["carga"].usuario_id} no tiene asignada la asignatura {c["asignatura"].nombres_asignatura_id.nombre}.'
                    )
                    datos_ok = False

                if not c['carga']: 
                    docentes_sin_cargas.add(c['docente_id'])
                    datos_ok = False

                if not c['bloque']:
                    errores['casillas'].append(f'No existe el bloque {c["dia"]} {c["hora_inicio"]:%H:%M} en la base de datos.')
                    datos_ok = False

                if not c['aula']:
                    errores['casillas'].append('Un aula seleccionada ya no existe.')
                    datos_ok = False

            for d in docentes_sin_cargas:
                docente = docente_db.get(d)
                errores['casillas'].append(f'{docente} no tiene una carga horaria para el año {anio}.')

            if datos_ok:
                existentes = ( # deteccion de conflicto si el docente ya tiene clase en ese bloque ese mismo año (en otro curso)
                    BloqueDeClase.objects.filter(
                        usuario_id__in=list(cargas_db),
                        bloque_id__in=[c['bloque'].pk for c in casillas],
                        horario_id__anio_planificacion=anio,
                    ).select_related('usuario_id', 'bloque_id', 'curso_id')
                )

                ocupados = {
                    (e.usuario_id.pk, e.bloque_id.pk): e for e in existentes
                }

                for c in casillas:
                    e = ocupados.get((c['docente_id'], c['bloque'].pk))
                    if e:
                        errores['casillas'].append(
                            f'{c["carga"].usuario_id} ya tiene clase el {c["bloque"].get_dia_display()} '
                            f'a las {c["hora_inicio"]:%H:%M} en el curso {e.curso_id}.'
                        )

                aulas_ocupadas = {
                    (e.aula_id.pk, e.bloque_id.pk): e
                    for e in BloqueDeClase.objects.filter(
                        aula_id__in=[c['aula'].pk for c in casillas],
                        bloque_id__in=[c['bloque'].pk for c in casillas],
                        horario_id__anio_planificacion=anio,
                    ).select_related('aula_id', 'bloque_id', 'curso_id')
                }

                for c in casillas:
                    e = aulas_ocupadas.get((c['aula'].pk, c['bloque'].pk))
                    if e:
                        errores['casillas'].append(
                            f'El aula {c["aula"]} ya está ocupada el {c["bloque"].get_dia_display()} '
                            f'a las {c["hora_inicio"]:%H:%M} por el curso {e.curso_id}.'
                        )

                errores['casillas'] += conflictos_no_lectivos(casillas, cargas_db)

                # Horas de contrato: bloques del mismo año ya registrados + nuevos <= contrato
                nuevos = Counter(c['docente_id'] for c in casillas)
                actuales = dict(
                    BloqueDeClase.objects.filter(
                        usuario_id__in=list(nuevos),
                        horario_id__anio_planificacion=anio,
                    )
                    .values_list('usuario_id')
                    .annotate(n=Count('id'))
                )

                for docente_id, n in nuevos.items():
                    carga = cargas_db[docente_id]
                    total = actuales.get(docente_id, 0) + n

                    if total > carga.hrs_contrato:
                        errores['casillas'].append(
                            f'{carga.usuario_id} no puede sobrepasar sus horas de contrato '
                            f'(Hrs de contrato: {carga.hrs_contrato:g} / Hrs asignadas: {total}).'
                        )

        if not any(errores.values()):
            with transaction.atomic():
                horario = Horario.objects.create(
                    plan_de_estudio_id=plan,
                    anio_planificacion=anio,
                )

                for c in casillas:
                    BloqueDeClase.objects.create(
                        horario_id=horario,
                        usuario_id=c['carga'].usuario_id,
                        bloque_id=c['bloque'],
                        asignatura_id=c['asignatura'],
                        curso_id=curso,
                        aula_id=c['aula'],
                    )

                # actualizar hrs_aula de la carga horaria docente del año seleccionado
                for docente_id in {c['docente_id'] for c in casillas}:
                    CargaHoraria.objects.filter(
                        usuario_id=docente_id, anio_planificacion=anio
                    ).update(
                        hrs_aula=BloqueDeClase.objects.filter(
                            usuario_id=docente_id,
                            horario_id__anio_planificacion=anio,
                        ).count()
                    )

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
    # Convierte los BloqueDeClase guardados al formato que usa el repintado de casillas 
    posiciones = {}
    for jornada, lista in bloques_por_jornada.items():
        for fila, b in enumerate(lista, start=1): # fila = forloop.counter de la tabla
            posiciones[(b['hora_inicio'], b['hora_termino'])] = (jornada, fila)

    dia_num = {codigo: n for n, codigo in DIAS_CODIGO.items()}
    previas, jornadas = [], set()
    clases = BloqueDeClase.objects.filter(horario_id=horario).select_related('bloque_id')

    for c in clases:
        pos = posiciones.get((c.bloque_id.hora_inicio, c.bloque_id.hora_termino))
        if not pos:
            continue
        jornada, fila = pos

        jornadas.add(jornada)

        previas.append({
            'clave': f'{jornada}_{fila}_{dia_num[c.bloque_id.dia]}',
            'asignatura': c.asignatura_id_id,
            'docente': c.usuario_id_id,
            'aula': c.aula_id_id,  
        })

    if jornadas == {'JM', 'JT'}:
        jornada_sel = 'AMBAS'
    elif jornadas == {'JT'}:
        jornada_sel = 'JT'
    else:
        jornada_sel = 'JM'
    return previas, jornada_sel

@login_required
@roles_required('root', 'Administrador', 'Director')
@periodo_planificacion_required()
def UpdateHorario(request, pk): # Pendiente: validar asignaturas asignadas en bloques si: total de casillas (por asignatura) es == hrs registradas en el plan de estudio 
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
        aula_sel = request.POST.get('aula_id', '')
        jornada_sel = request.POST.get('jornada', jornada_sel)
        previas = restaurar_casillas(request.POST)

        if anio is None:
            errores['casillas'].append('Este horario no tiene año de planificación.')

        # Casillas
        ids_plan = set(
            PlanDeEstudio.objects.filter(curso_id=curso).values_list('asignatura_id', flat=True)
        )
        casillas, errores_casillas = leer_casillas(request.POST, bloques_por_jornada)
        errores['casillas'] += errores_casillas
        if not casillas:
            errores['casillas'].append('Asigne al menos una hora de clase.')

        if casillas and anio is not None:
            asignaturas_db = (
                Asignatura.objects
                .select_related('nombres_asignatura_id')
                .in_bulk({c['asignatura_id'] for c in casillas})
            )
            aulas_db = Aula.objects.in_bulk({c['aula_id'] for c in casillas})
            docente_db = Usuario.objects.in_bulk({c['docente_id'] for c in casillas})

            cargas_db = {
                c.usuario_id.pk: c
                for c in CargaHoraria.objects
                .filter(
                    usuario_id__in={c['docente_id'] for c in casillas},
                    anio_planificacion=anio,
                )
                .select_related('usuario_id')
            }

            bloques_db = {
                (b.dia, b.hora_inicio, b.hora_termino): b
                for b in Bloque.objects.filter(hora_inicio__in={c['hora_inicio'] for c in casillas})
            }

            asig_por_docente = {
                u.pk: {a.pk for a in u.asignatura_id.all()}
                for u in Usuario.objects.filter(pk__in={c['docente_id'] for c in casillas}).prefetch_related('asignatura_id')
            }

            datos_ok = True
            docentes_sin_cargas = set()
            
            for c in casillas:
                c['asignatura'] = asignaturas_db.get(c['asignatura_id'])
                c['carga'] = cargas_db.get(c['docente_id'])
                c['bloque'] = bloques_db.get((c['dia'], c['hora_inicio'], c['hora_termino']))
                c['aula'] = aulas_db.get(c['aula_id'])

                if not c['asignatura']:
                    errores['casillas'].append('Una asignatura seleccionada ya no existe.')
                    datos_ok = False
                elif c['asignatura_id'] not in ids_plan:
                    errores['casillas'].append(f'La asignatura "{c["asignatura"].nombres_asignatura_id.nombre}" no pertenece al plan de estudio del curso.')
                    datos_ok = False

                if c['asignatura'] and c['carga'] and c['asignatura_id'] not in asig_por_docente.get(c['docente_id'], set()):
                    errores['casillas'].append(
                        f'{c["carga"].usuario_id} no tiene asignada la asignatura {c["asignatura"].nombres_asignatura_id.nombre}.'
                    )
                    datos_ok = False

                if not c['carga']:
                    errores['casillas'].append(f'Un docente seleccionado no tiene carga horaria para el año {anio}.')
                    datos_ok = False

                if not c['bloque']:
                    errores['casillas'].append(f'No existe el bloque {c["dia"]} {c["hora_inicio"]:%H:%M} en la base de datos.')
                    datos_ok = False
                    
            for d in docentes_sin_cargas:
                errores['casillas'].append(f'{docente_db.get(d)} no tiene una carga horaria para el año {anio}.')

            if datos_ok:
                # Conflicto de docente: se ignoran las clases de ESTE horario, porque se van a reemplazar
                existentes = (
                    BloqueDeClase.objects.filter(
                        usuario_id__in=list(cargas_db),
                        bloque_id__in=[c['bloque'].pk for c in casillas],
                        horario_id__anio_planificacion=anio,
                    )
                    .exclude(horario_id=horario)
                    .select_related('usuario_id', 'bloque_id', 'curso_id')
                )
                ocupados = {(e.usuario_id.pk, e.bloque_id.pk): e for e in existentes}

                for c in casillas:
                    e = ocupados.get((c['docente_id'], c['bloque'].pk))
                    if e:
                        errores['casillas'].append(
                            f'{c["carga"].usuario_id} ya tiene clase el {c["bloque"].get_dia_display()} '
                            f'a las {c["hora_inicio"]:%H:%M} en el curso {e.curso_id}.'
                        )

                aulas_ocupadas = {
                    (e.aula_id.pk, e.bloque_id.pk): e
                    for e in BloqueDeClase.objects.filter(
                        aula_id__in=[c['aula'].pk for c in casillas],
                        bloque_id__in=[c['bloque'].pk for c in casillas],
                        horario_id__anio_planificacion=anio,
                    )
                    .exclude(horario_id=horario)
                    .select_related('aula_id', 'bloque_id', 'curso_id')
                }

                for c in casillas:
                    e = aulas_ocupadas.get((c['aula'].pk, c['bloque'].pk))
                    if e:
                        errores['casillas'].append(
                            f'El aula {c["aula"]} ya está ocupada el {c["bloque"].get_dia_display()} '
                            f'a las {c["hora_inicio"]:%H:%M} por el curso {e.curso_id}.'
                        )

                errores['casillas'] += conflictos_no_lectivos(casillas, cargas_db)

                # Horas de contrato: bloques de otros horarios del año + los de este horario <= contrato
                nuevos = Counter(c['docente_id'] for c in casillas)

                actuales = {
                    fila['usuario_id']: fila['n']
                    for fila in (
                        BloqueDeClase.objects
                        .filter(usuario_id__in=list(nuevos), horario_id__anio_planificacion=anio)
                        .exclude(horario_id=horario)
                        .order_by()
                        .values('usuario_id')
                        .annotate(n=Count('id'))
                    )
                }

                for docente_id, n in nuevos.items():
                    carga = cargas_db[docente_id]
                    total = actuales.get(docente_id, 0) + n
                    if total > carga.hrs_contrato:
                        errores['casillas'].append(
                            f'{carga.usuario_id} no puede sobrepasar sus horas de contrato '
                            f'({carga.hrs_contrato:g}): quedaría con {total} bloques.'
                        )

        if not any(errores.values()):
            with transaction.atomic():
                # docentes que tenían clases antes de editar (sus horas también cambian)
                docentes_previos = set(
                    BloqueDeClase.objects.filter(horario_id=horario).values_list('usuario_id', flat=True)
                )

                BloqueDeClase.objects.filter(horario_id=horario).delete()
                for c in casillas:
                    BloqueDeClase.objects.create(
                        horario_id=horario,
                        usuario_id=c['carga'].usuario_id,
                        bloque_id=c['bloque'],
                        asignatura_id=c['asignatura'],
                        curso_id=curso,
                        aula_id=c['aula'],  
                    )

                for docente_id in docentes_previos | {c['docente_id'] for c in casillas}:
                    CargaHoraria.objects.filter(
                        usuario_id=docente_id, anio_planificacion=anio
                    ).update(
                        hrs_aula=BloqueDeClase.objects.filter(
                            usuario_id=docente_id, horario_id__anio_planificacion=anio
                        ).count()
                    )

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
        # raise BadRequest('Solicitud de exportación inválida')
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
        # raise BadRequest('Selección de exportación inválida')
        messages.error(request, 'Selección de exportación inválida')
        return redirect('horarios')

    exportar_todos = valores_exportar_todos[0] == '1'
    if exportar_todos and cursos_seleccionados:
        # raise BadRequest('Seleccione un curso o todos los cursos')
        messages.error(request, 'Seleccione un curso o todos los cursos')
        return redirect('horarios')
    
    if not exportar_todos and len(cursos_seleccionados) != 1:
        # raise BadRequest('Seleccione un curso o todos los cursos')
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
            # raise BadRequest('Seleccione un curso válido')
            messages.error(request, 'Seleccione un curso válido')
            return redirect('horarios')
        horarios = horarios.filter(plan_de_estudio_id__curso_id=curso_id)

    horarios_exportados = list(horarios)
    if not horarios_exportados:
        # raise BadRequest('No hay horarios disponibles para exportar')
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
    return exportar_horarios(cursos, cargas, bloques)

# ----------------------------------- # ERROR 404

def error_404(request):
    return render(request, 'classplanner/notfound.html', status=404)

# ----------------------------------- #

def custom_logout(request):
    logout(request)
    return redirect('login') 