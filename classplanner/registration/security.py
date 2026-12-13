import base64
import hashlib
import hmac
import io
import json
import secrets
import time
import urllib.parse
import urllib.request
from datetime import timedelta
from functools import wraps

import pyotp
import qrcode
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from classplanner.models import IntentoRecuperacion, SolicitudRecuperacion, Usuario

EMISOR = 'ClassPlanner'
INTERVALO = 30
VENTANA = 1
LIMITE_INTENTOS = 5
VENTANA_BLOQUEO = timedelta(minutes=15)
DURACION_SOLICITUD = timedelta(minutes=10)
MAX_INTENTOS_SOLICITUD = 5
LIMITE_POR_CORREO = 5
LIMITE_POR_IP = 10
TOPE_DIARIO_CUENTA = 15
CLAVE_PENDIENTE = 'totp_pendiente'
CLAVE_INTENTOS_CONFIG = 'totp_pendiente_intentos'
MAX_INTENTOS_CONFIG = 5
CLAVES_RECUPERACION = ('rec_token', 'rec_expira', 'rec_clave', 'rec_intentos', 'rec_fase')
URL_CAPTCHA = 'https://www.google.com/recaptcha/api/siteverify'


def _fernet():
    return MultiFernet([Fernet(clave.encode()) for clave in settings.TOTP_ENCRYPTION_KEYS])


def cifrar_secreto(secreto):
    return _fernet().encrypt(secreto.encode()).decode()


def descifrar_secreto(token):
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def hash_clave(valor, contexto):
    clave = hashlib.sha256(f'{contexto}:{settings.SECRET_KEY}'.encode()).digest()
    return hmac.new(clave, str(valor).encode(), hashlib.sha256).hexdigest()


def _normalizar_codigo(codigo):
    codigo = (codigo or '').replace(' ', '').strip()
    if len(codigo) == 6 and codigo.isascii() and codigo.isdigit():
        return codigo
    return None


def contador_valido(secreto, codigo, ultimo_contador=None):
    codigo = _normalizar_codigo(codigo)
    if codigo is None:
        return None

    totp = pyotp.TOTP(secreto, interval=INTERVALO)
    actual = int(time.time() // INTERVALO)
    coincidencia = None

    for contador in range(actual - VENTANA, actual + VENTANA + 1):
        if hmac.compare_digest(totp.generate_otp(contador), codigo):
            coincidencia = contador

    if coincidencia is None:
        return None
    if ultimo_contador is not None and coincidencia <= ultimo_contador:
        return None
    return coincidencia


def verificar_totp_usuario(usuario, codigo):
    if not usuario.totp_enabled or not usuario.totp_secret:
        return False

    secreto = descifrar_secreto(usuario.totp_secret)
    if secreto is None:
        return False

    contador = contador_valido(secreto, codigo, usuario.totp_last_counter)
    if contador is None:
        return False

    actualizados = Usuario.objects.filter(pk=usuario.pk).filter(
        Q(totp_last_counter__isnull=True) | Q(totp_last_counter__lt=contador)
    ).update(totp_last_counter=contador)

    if actualizados:
        usuario.totp_last_counter = contador
        return True
    return False


def _clave_intento(tipo, identificador):
    return hash_clave(f'{tipo}:{identificador}', 'intentos')


def registrar_intento_fallido(tipo, identificador):
    IntentoRecuperacion.objects.create(clave_hash=_clave_intento(tipo, identificador))


def esta_bloqueado(tipo, identificador, limite=LIMITE_INTENTOS, ventana=VENTANA_BLOQUEO):
    desde = timezone.now() - ventana
    return IntentoRecuperacion.objects.filter(
        clave_hash=_clave_intento(tipo, identificador),
        creado_en__gte=desde,
    ).count() >= limite


def _limpiar_antiguos():
    IntentoRecuperacion.objects.filter(
        creado_en__lt=timezone.now() - timedelta(days=1)
    ).delete()
    SolicitudRecuperacion.objects.filter(
        creado_en__lt=timezone.now() - timedelta(days=1)
    ).delete()


def verificar_captcha(token, ip=None):
    if not token or len(token) > 4096:
        return False

    datos = {'secret': settings.RECAPTCHA_SECRET_KEY, 'response': token}
    if ip:
        datos['remoteip'] = ip

    solicitud = urllib.request.Request(
        URL_CAPTCHA,
        data=urllib.parse.urlencode(datos).encode(),
        method='POST',
    )

    try:
        with urllib.request.urlopen(solicitud, timeout=5) as respuesta:
            resultado = json.loads(respuesta.read().decode())
    except (OSError, ValueError):
        return False

    return resultado.get('success') is True


def qr_como_data_uri(secreto, correo):
    uri = pyotp.TOTP(secreto, interval=INTERVALO).provisioning_uri(
        name=correo, issuer_name=EMISOR
    )
    buffer = io.BytesIO()
    qrcode.make(uri).save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()


def root_requerido(vista):
    @wraps(vista)
    def envoltura(request, *args, **kwargs):
        rol = getattr(request.user, 'rol', None)
        if rol is None or rol.name != 'root':
            raise PermissionDenied(
                'Ha intentado visitar una página a la que no tiene acceso'
            )
        return vista(request, *args, **kwargs)
    return envoltura


class ConfirmarForm(forms.Form):
    password = forms.CharField(max_length=128)
    codigo = forms.CharField(max_length=16)


class CorreoForm(forms.Form):
    correo = forms.EmailField(max_length=254)


class CodigoForm(forms.Form):
    codigo = forms.CharField(max_length=16)


def _nuevo_pendiente(request):
    secreto = pyotp.random_base32()
    request.session[CLAVE_PENDIENTE] = cifrar_secreto(secreto)
    request.session[CLAVE_INTENTOS_CONFIG] = 0
    return secreto


def _activar(request, usuario, secreto, datos):
    if esta_bloqueado('activar', usuario.pk):
        return 'Demasiados intentos fallidos. Intente nuevamente en unos minutos.'

    contador = None
    if usuario.check_password(datos['password']):
        contador = contador_valido(secreto, datos['codigo'])

    if contador is None:
        registrar_intento_fallido('activar', usuario.pk)
        request.session[CLAVE_INTENTOS_CONFIG] = request.session.get(CLAVE_INTENTOS_CONFIG, 0) + 1
        return 'Contraseña o código incorrectos.'

    usuario.totp_secret = cifrar_secreto(secreto)
    usuario.totp_enabled = True
    usuario.totp_last_counter = contador
    usuario.save(update_fields=['totp_secret', 'totp_enabled', 'totp_last_counter'])
    request.session.pop(CLAVE_PENDIENTE, None)
    request.session.pop(CLAVE_INTENTOS_CONFIG, None)
    return None


def _desactivar(usuario, datos):
    if esta_bloqueado('desactivar', usuario.pk):
        return 'Demasiados intentos fallidos. Intente nuevamente en unos minutos.'

    if not (
        usuario.check_password(datos['password'])
        and verificar_totp_usuario(usuario, datos['codigo'])
    ):
        registrar_intento_fallido('desactivar', usuario.pk)
        return 'Contraseña o código incorrectos.'

    with transaction.atomic():
        usuario.totp_secret = None
        usuario.totp_enabled = False
        usuario.totp_last_counter = None
        usuario.save(update_fields=['totp_secret', 'totp_enabled', 'totp_last_counter'])
        SolicitudRecuperacion.objects.filter(
            usuario_id=usuario.pk,
            usada_en__isnull=True,
        ).update(usada_en=timezone.now())
    return None


@login_required
@root_requerido
@never_cache
@require_http_methods(['GET', 'POST'])
def seguridad(request):
    usuario = request.user
    form = ConfirmarForm(request.POST or None)
    error = None
    datos = None

    if request.method == 'POST':
        if form.is_valid():
            datos = form.cleaned_data
        else:
            error = 'Complete todos los campos.'

    if usuario.totp_enabled:
        if datos is not None:
            error = _desactivar(usuario, datos)
            if error is None:
                return redirect('security')
        return render(request, 'registration/security.html', {'activo': True, 'error': error})

    pendiente = request.session.get(CLAVE_PENDIENTE)
    secreto = descifrar_secreto(pendiente) if pendiente else None
    if secreto is None:
        secreto = _nuevo_pendiente(request)

    if datos is not None:
        if request.session.get(CLAVE_INTENTOS_CONFIG, 0) >= MAX_INTENTOS_CONFIG:
            secreto = _nuevo_pendiente(request)
            error = 'Demasiados intentos fallidos. Se generó un nuevo código QR: elimine la entrada anterior de su aplicación y escanee este.'
        else:
            error = _activar(request, usuario, secreto, datos)
            if error is None:
                return redirect('security')

    return render(request, 'registration/security.html', {
        'activo': False,
        'error': error,
        'qr': qr_como_data_uri(secreto, usuario.email),
        'secreto_manual': ' '.join(secreto[i:i + 4] for i in range(0, len(secreto), 4)),
    })


def _ip(request):
    return request.META.get('REMOTE_ADDR') or '0.0.0.0'


def _hash_token(token):
    return hash_clave(token, 'token_recuperacion')


def _limpiar_sesion(request):
    for clave in CLAVES_RECUPERACION:
        request.session.pop(clave, None)


def _invalidar(request):
    token = request.session.get('rec_token')
    if token:
        SolicitudRecuperacion.objects.filter(
            token_hash=_hash_token(token),
            usada_en__isnull=True,
        ).update(usada_en=timezone.now())
    _limpiar_sesion(request)


def _reiniciar(request, mensaje):
    _invalidar(request)
    messages.error(request, mensaje)
    return redirect('recovery_request')


def _es_elegible(usuario):
    return bool(
        usuario.is_active
        and usuario.totp_enabled
        and usuario.totp_secret
        and usuario.rol is not None
        and usuario.rol.name == 'root'
    )


def _usuario_elegible(correo):
    usuario = Usuario.objects.select_related('rol').filter(
        email__iexact=correo,
        is_active=True,
    ).first()
    if usuario is not None and _es_elegible(usuario):
        return usuario
    return None


def _flujo_vigente(request):
    expira = request.session.get('rec_expira')
    return (
        bool(request.session.get('rec_token'))
        and expira is not None
        and timezone.now().timestamp() < expira
    )


def _solicitud_activa(request):
    token = request.session.get('rec_token')
    if not token:
        return None
    return SolicitudRecuperacion.objects.select_related(
        'usuario', 'usuario__rol'
    ).filter(
        token_hash=_hash_token(token),
        usada_en__isnull=True,
        expira_en__gt=timezone.now(),
    ).first()


def _paso_actual(request):
    if not request.session.get('rec_token'):
        return 'correo'
    if request.session.get('rec_fase') == 'verificada':
        return 'clave'
    return 'codigo'


def _paso_correo(request, solicitud):
    form = CorreoForm(request.POST)
    if not form.is_valid():
        return None, form

    correo = form.cleaned_data['correo'].strip().lower()
    ip = _ip(request)

    if (
        esta_bloqueado('rec_ip', ip, LIMITE_POR_IP)
        or esta_bloqueado('rec_correo', correo, LIMITE_POR_CORREO)
    ):
        form.add_error(None, 'Demasiados intentos. Intente nuevamente en unos minutos.')
        return None, form

    registrar_intento_fallido('rec_ip', ip)

    if not verificar_captcha(request.POST.get('g-recaptcha-response', ''), ip):
        form.add_error(None, 'Complete la verificación «No soy un robot» e inténtelo de nuevo.')
        return None, form

    registrar_intento_fallido('rec_correo', correo)
    _limpiar_antiguos()

    usuario = _usuario_elegible(correo)
    _limpiar_sesion(request)

    token = secrets.token_urlsafe(32)
    ahora = timezone.now()
    expira = ahora + DURACION_SOLICITUD

    if usuario is not None:
        SolicitudRecuperacion.objects.filter(
            usuario=usuario,
            usada_en__isnull=True,
        ).update(usada_en=ahora)
        SolicitudRecuperacion.objects.create(
            usuario=usuario,
            token_hash=_hash_token(token),
            expira_en=expira,
            ip_origen=ip,
        )
        clave = f'u{usuario.pk}'
    else:
        clave = 'c' + hash_clave(correo, 'correo_ficticio')[:32]

    request.session.cycle_key()
    request.session['rec_token'] = token
    request.session['rec_expira'] = expira.timestamp()
    request.session['rec_clave'] = clave
    request.session['rec_intentos'] = 0
    return redirect('recovery_request'), form


def _paso_codigo(request, solicitud):
    form = CodigoForm(request.POST)
    if not form.is_valid():
        return None, form

    clave = request.session.get('rec_clave', '')

    if (
        request.session.get('rec_intentos', 0) >= MAX_INTENTOS_SOLICITUD
        or esta_bloqueado('rec_totp', clave)
        or esta_bloqueado('rec_totp', clave, TOPE_DIARIO_CUENTA, timedelta(hours=24))
    ):
        return _reiniciar(request, 'Demasiados intentos fallidos. Inicie el proceso nuevamente.'), form

    valido = (
        solicitud is not None
        and _es_elegible(solicitud.usuario)
        and verificar_totp_usuario(solicitud.usuario, form.cleaned_data['codigo'])
    )

    if valido:
        nuevo_token = secrets.token_urlsafe(32)
        solicitud.token_hash = _hash_token(nuevo_token)
        solicitud.verificada_en = timezone.now()
        solicitud.save(update_fields=['token_hash', 'verificada_en'])

        request.session.cycle_key()
        request.session['rec_token'] = nuevo_token
        request.session['rec_fase'] = 'verificada'
        return redirect('recovery_request'), form

    request.session['rec_intentos'] = request.session.get('rec_intentos', 0) + 1
    registrar_intento_fallido('rec_totp', clave)

    if solicitud is not None:
        SolicitudRecuperacion.objects.filter(pk=solicitud.pk).update(
            intentos_fallidos=F('intentos_fallidos') + 1
        )

    form.add_error(None, 'Código incorrecto.')
    return None, form


def _paso_clave(request, solicitud):
    usuario = solicitud.usuario
    form = SetPasswordForm(usuario, request.POST)
    if not form.is_valid():
        return None, form

    consumida = 0
    with transaction.atomic():
        ahora = timezone.now()
        consumida = SolicitudRecuperacion.objects.filter(
            pk=solicitud.pk,
            usada_en__isnull=True,
        ).update(usada_en=ahora)

        if consumida:
            usuario.passwd_changed = True
            form.save()
            SolicitudRecuperacion.objects.filter(
                usuario=usuario,
                usada_en__isnull=True,
            ).update(usada_en=ahora)

    if not consumida:
        return _reiniciar(request, 'La solicitud ya fue utilizada. Inicie el proceso nuevamente.'), form

    _limpiar_sesion(request)
    request.session.cycle_key()
    messages.success(request, 'Contraseña actualizada.')
    return redirect('login'), form


@never_cache
@require_http_methods(['GET', 'POST'])
def recuperar(request):
    if request.user.is_authenticated:
        return redirect('home')

    if request.method == 'POST' and request.POST.get('cancelar'):
        _invalidar(request)
        return redirect('recovery_request')

    if request.session.get('rec_token') and not _flujo_vigente(request):
        _invalidar(request)
        messages.error(request, 'La solicitud expiró. Inicie el proceso nuevamente.')

    paso = _paso_actual(request)
    solicitud = _solicitud_activa(request) if paso != 'correo' else None

    if paso == 'clave' and (
        solicitud is None
        or solicitud.verificada_en is None
        or not _es_elegible(solicitud.usuario)
    ):
        return _reiniciar(request, 'La solicitud no es válida. Inicie el proceso nuevamente.')

    manejadores = {
        'correo': _paso_correo,
        'codigo': _paso_codigo,
        'clave': _paso_clave,
    }

    form = None
    if request.method == 'POST':
        respuesta, form = manejadores[paso](request, solicitud)
        if respuesta is not None:
            return respuesta
    elif paso == 'clave':
        form = SetPasswordForm(solicitud.usuario)

    return render(request, 'registration/recovery.html', {
        'paso': paso,
        'form': form,
        'recaptcha_site_key': settings.RECAPTCHA_SITE_KEY,
    })