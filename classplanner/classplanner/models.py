from django.db import models
from django.contrib.auth.models import AbstractUser
# from datetime import datetime, date, timedelta
# from django.utils.timezone import now
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.db.models import Q

# ID proporcionado por django EN TODOS los MODELOS ---------

class AnioPlanificacion(models.Model):
    anio = models.PositiveIntegerField(
        unique=True,
        error_messages={'unique': 'Ya existe un periodo para este año.'},
    )
    fecha_inicio = models.DateField()
    fecha_termino = models.DateField()
    activo = models.BooleanField(default=False)

    class Meta:
        ordering = ['-anio']
        constraints = [
            models.UniqueConstraint(
                fields = ['activo'],
                condition = Q(activo=True),
                name = 'un_solo_periodo_activo'
            )
        ]

    def clean(self):
        if self.fecha_inicio and self.fecha_termino and self.fecha_termino < self.fecha_inicio:
            raise ValidationError({'fecha_termino': 'La fecha de término no puede ser anterior a la de inicio.'})

    @classmethod
    def vigente(cls, hoy=None):
        hoy = hoy or timezone.localdate()
        return cls.objects.filter(activo=True, fecha_inicio__lte=hoy, fecha_termino__gte=hoy).first()

    def __str__(self) -> str:
        return f'Planificación {self.anio}: {self.fecha_inicio:%d-%m-%Y} a {self.fecha_termino:%d-%m-%Y}'

class Rol(models.Model):
    name = models.CharField(max_length=50, unique=True)
    description = models.TextField(blank=True, null=True)

    def __str__(self) -> str:
        return self.name

class NombresAsignatura(models.Model):
    nombre = models.CharField(max_length=80, unique=True,
        error_messages = {
            'unique': 'Este nombre ya está registrado.'
        }                      
    )
    is_active = models.BooleanField(default=True, blank=True)

    def delete(self, *args, **kwargs):
        # para mantener dependencias en cargas/horarios
        self.is_active = False
        self.save()

    def __str__(self):
        return self.nombre

class AreasPlanesDiferenciales(models.Model):
    nombre = models.CharField(max_length=60, unique=True,
        error_messages = {
            'unique': 'Este nombre ya está registrado.'
        }                      
    )
    is_active = models.BooleanField(default=True, blank=True)

    def delete(self, *args, **kwargs):
        # para mantener dependencias en cargas/horarios
        self.is_active = False
        self.save()

    def __str__(self):
        return self.nombre

class Asignatura(models.Model):
    ident = models.CharField(
        max_length=10, unique=True,
        error_messages = {
            'unique': 'Ya existe una asignatura con este identificador.'
        }
        )
    descripcion = models.TextField()
    nombres_asignatura_id = models.OneToOneField(
        NombresAsignatura, on_delete=models.RESTRICT,
        error_messages = {
            'unique': 'Ya existe una asignatura con este nombre.'
        }
        )
    areas_planes_diferenciales_id = models.ForeignKey(AreasPlanesDiferenciales, on_delete=models.RESTRICT, blank=True, null=True)
    is_active = models.BooleanField(default=True, blank=True)
    color = models.CharField(max_length=7, default='#64748b')
    horas_mineduc = models.FloatField()

    def delete(self, *args, **kwargs):
        self.is_active = False
        self.save()

    def __str__(self) -> str:
        return f'{self.ident} - {self.nombres_asignatura_id}'

class Usuario(AbstractUser):
    # Contraseña proporcionada por django
    name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)
    rut = models.CharField(max_length=10, unique=True, null=True,
        error_messages = {
            'unique': 'Ya existe un usuario con este RUT.'
        }
    )
    email = models.EmailField(max_length=254, unique=True,
        error_messages = {
            'unique': 'Ya existe un usuario con este correo.'
        }
    )
    telefono = models.CharField(max_length=12, blank=True, null=True)
    rol = models.ForeignKey(Rol, on_delete=models.RESTRICT, null=True)
    avatar = models.ImageField(upload_to='avatars', blank=True, null=True)
    passwd_changed = models.BooleanField(default=False, blank=True)
    asignatura_id = models.ManyToManyField(Asignatura, blank=True)
    totp_secret = models.CharField(max_length=255, blank=True, null=True)
    totp_enabled = models.BooleanField(default=False)
    totp_last_counter = models.PositiveBigIntegerField(null=True, blank=True)
    # abstractuser tiene campo is_active

    def delete(self, *args, **kwargs):
        self.is_active = False
        self.rol = None
        self.save()

    def __str__(self) -> str:
        return f'{self.name} {self.last_name}'

class Curso(models.Model):
    class Nivel(models.TextChoices):
        PRIMERO = '1°B', '1ro Básico'
        SEGUNDO = '2°B', '2do Básico'
        TERCERO = '3°B', '3ro Básico'
        CUARTO = '4°B', '4to Básico'
        QUINTO = '5°B', '5to Básico'
        SEXTO = '6°B', '6to Básico'
        SEPTIMO = '7°B', '7mo Básico'
        OCTAVO = '8°B', '8vo Básico'
        PRIMERO_MEDIO = '1°M', '1ro Medio'
        SEGUNDO_MEDIO = '2°M', '2do Medio'
        TERCERO_MEDIO = '3°M', '3ro Medio'
        CUARTO_MEDIO = '4°M', '4to Medio'

    nivel = models.CharField(max_length=12, choices=Nivel.choices)
    letra = models.CharField(max_length=1)
    horas_plan_total = models.FloatField()
    usuario_id = models.ForeignKey(Usuario, on_delete=models.RESTRICT, null=True)
    anio_planificacion = models.ForeignKey(AnioPlanificacion, on_delete=models.RESTRICT)
    
    def __str__(self) -> str:
        return f'{self.nivel} "{self.letra}"'

class Estudiante(models.Model):
    pk = models.CompositePrimaryKey('rut', 'curso_id')
    nombre = models.CharField(max_length=50)
    apellido_p = models.CharField(max_length=50)
    apellido_m = models.CharField(max_length=50)
    rut = models.CharField(max_length=10, unique=True,
        error_messages = {
                    'unique': 'Un estudiante ya está registrado con este RUT.'
                }    
        )
    promedio = models.FloatField(default=0, blank=True)
    curso_id = models.ForeignKey(Curso, on_delete=models.RESTRICT)
    is_active = models.BooleanField(default=True, blank=True)

    def delete(self, *args, **kwargs):
        self.is_active = False
        self.save()
    def __str__(self) -> str:
        return f'{self.nombre} {self.apellido_p} {self.apellido_m}'

class PromedioAsignatura(models.Model):
    nota = models.FloatField(null=True, blank=True)
    estudiante_id = models.ForeignKey(Estudiante, on_delete=models.CASCADE, to_field='rut')
    asignatura_id = models.ForeignKey(Asignatura, on_delete=models.CASCADE)
    updated_at = models.DateField(auto_now=True)

    def __str__(self) -> str:
        valor = '—' if self.nota is None else self.nota
        return f'Nota de {self.estudiante_id} en {self.asignatura_id}: {valor}'
    
class Aula(models.Model):
    class Sector(models.TextChoices):
        SECTOR_1 = '1', 'Sector 1'
        SECTOR_2 = '2', 'Sector 2'
        SECTOR_3 = '3', 'Sector 3'
        
    nombre = models.CharField(max_length=50)
    cupos = models.IntegerField()
    curso_id = models.ManyToManyField(Curso, blank=True)
    created_at = models.DateField(auto_now_add=True)
    anio_planificacion = models.ForeignKey(AnioPlanificacion, on_delete=models.RESTRICT, related_name='aulas', null=True, blank=True)
    sector = models.CharField(max_length=1, choices=Sector.choices, null=True, blank=True)

    def __str__(self) -> str:
        return f'{self.nombre}'

class Bloque(models.Model):
    class DiaSemana(models.TextChoices):
        LUNES = 'L', 'Lunes'
        MARTES = 'M', 'Martes'
        MIERCOLES = 'X', 'Miércoles'
        JUEVES = 'J', 'Jueves'
        VIERNES = 'V', 'Viernes'

    dia = models.CharField(max_length=50, choices=DiaSemana.choices)
    hora_inicio = models.TimeField() #HH:MM
    hora_termino = models.TimeField()

    def __str__(self) -> str:
        return f'{self.dia}: {self.hora_inicio} - {self.hora_termino}'

class PlanDeEstudio(models.Model):
    hrs_asignatura = models.FloatField()
    curso_id = models.ForeignKey(Curso, on_delete=models.CASCADE)
    asignatura_id = models.ForeignKey(Asignatura, on_delete=models.RESTRICT)

    def __str__(self) -> str:
        return f'{self.curso_id}: {self.hrs_asignatura}hrs. {self.asignatura_id}'

class CargaHoraria(models.Model):
    usuario_id = models.ForeignKey(Usuario, on_delete=models.CASCADE)
    hrs_contrato = models.FloatField()
    hrs_aula = models.FloatField(null=True, blank=True)
    hrs_cd = models.FloatField(null=True, blank=True)
    hrs_aa = models.FloatField(null=True, blank=True)
    anio_planificacion = models.PositiveIntegerField(null=True, blank=True)

    def __str__(self) -> str:
        return f'{self.usuario_id} - {self.hrs_contrato} hrs. Contrato - {self.hrs_aula} hrs. Aula / Planificación: {self.anio_planificacion}'

class Horario(models.Model):
    class Jornada(models.TextChoices):
        MANANA = 'JM', 'Jornada de mañana'
        TARDE = 'JT', 'Jornada de tarde'

    plan_de_estudio_id = models.ForeignKey(PlanDeEstudio, on_delete=models.RESTRICT)
    anio_planificacion = models.PositiveIntegerField(null=True, blank=True)
    jornada = models.CharField(max_length=2, choices=Jornada.choices, default=Jornada.MANANA)

    def __str__(self) -> str:
        return f'Plan {self.plan_de_estudio_id}, Planificacion: {self.anio_planificacion}'

class BloqueDeClase(models.Model):
    horario_id = models.ForeignKey(Horario, on_delete=models.CASCADE, null=True, blank=True)
    usuario_id = models.ForeignKey(Usuario, on_delete=models.RESTRICT, null=True, blank=True)
    bloque_id = models.ForeignKey(Bloque, on_delete=models.RESTRICT)
    asignatura_id = models.ForeignKey(Asignatura, on_delete=models.RESTRICT)
    curso_id = models.ForeignKey(Curso, on_delete=models.RESTRICT)
    aula_id = models.ForeignKey(Aula, on_delete=models.RESTRICT, null=True, blank=True)

    def __str__(self) -> str:
        return f'({self.asignatura_id} / {self.curso_id} / {self.usuario_id}): {self.bloque_id}'

class BloqueNoLectivo(models.Model):
    class HoraNoLectiva(models.TextChoices):
        CD = 'CD', 'Carrera Docente'
        AA = 'AA', 'Atención Apoderados'

    tipo_hora = models.CharField(max_length=50, choices=HoraNoLectiva.choices)
    carga_horaria_id = models.ForeignKey(CargaHoraria, on_delete=models.CASCADE, null=True, blank=True)
    bloque_id = models.ForeignKey(Bloque, on_delete=models.RESTRICT)

    def __str__(self) -> str:
        return f'{self.tipo_hora}: ({self.bloque_id} / {self.carga_horaria_id})'

class SolicitudRecuperacion(models.Model):
    usuario = models.ForeignKey(Usuario, on_delete=models.CASCADE, related_name='solicitudes_recuperacion')
    token_hash = models.CharField(max_length=64, unique=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    expira_en = models.DateTimeField()
    intentos_fallidos = models.PositiveSmallIntegerField(default=0)
    verificada_en = models.DateTimeField(null=True, blank=True)
    usada_en = models.DateTimeField(null=True, blank=True)
    ip_origen = models.GenericIPAddressField(null=True, blank=True)

    def esta_vigente(self) -> bool:
        return self.usada_en is None and self.expira_en > timezone.now()

    def __str__(self) -> str:
        return f'Solicitud de {self.usuario} ({self.creado_en:%d-%m-%Y %H:%M})'

class IntentoRecuperacion(models.Model):
    clave_hash = models.CharField(max_length=64)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['clave_hash', 'creado_en']),
        ]