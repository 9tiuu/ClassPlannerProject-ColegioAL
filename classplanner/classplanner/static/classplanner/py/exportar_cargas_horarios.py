from datetime import date, datetime, time
from html import escape
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import reportlab
from django.conf import settings
from django.core.exceptions import BadRequest
from django.db.models.query import QuerySet
from django.http import Http404, HttpResponse
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Image,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table as PDFTable,
    TableStyle as PDFTableStyle,
)

from classplanner.models import Bloque, BloqueNoLectivo
from core.middleware import constants
from django.contrib import messages
from django.shortcuts import redirect

reportlab_fonts = Path(reportlab.__file__).parent / 'fonts'
pdfmetrics.registerFont(TTFont('Vera', str(reportlab_fonts / 'Vera.ttf')))
pdfmetrics.registerFont(TTFont('Vera-Bold', str(reportlab_fonts / 'VeraBd.ttf')))

DIAS = (
    ('L', 'Lunes'),
    ('M', 'Martes'),
    ('X', 'Miércoles'),
    ('J', 'Jueves'),
    ('V', 'Viernes'),
)
JORNADAS = (
    ('JM', 'J. Mañana'),
    ('JT', 'J. Tarde'),
)
COLORES = {
    'borde': colors.HexColor('#64748B'),
    'encabezado': colors.HexColor('#DDE3F8'),
    'encabezado_borde': colors.HexColor('#7488D5'),
    'recreo': colors.HexColor('#FFF4D6'),
}


def _format_pdf_value(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _clasificar_jornada(hora_inicio):
    if time(7, 45) <= hora_inicio < time(13, 30):
        return 'JM'
    if time(14, 0) <= hora_inicio < time(19, 0):
        return 'JT'
    return None


def _es_recreo(bloque):
    inicio = datetime.combine(date.today(), bloque.hora_inicio)
    termino = datetime.combine(date.today(), bloque.hora_termino)
    return (termino - inicio).total_seconds() < 30 * 60


def _format_hora(hora):
    return hora.strftime('%H:%M')


def _build_jornada_table_data(jornada, bloques, clases, no_lectivos=()):
    clases_jornada = [
        clase
        for clase in clases
        if _clasificar_jornada(clase.bloque_id.hora_inicio) == jornada
    ]
    no_lectivos_jornada = [
        no_lectivo
        for no_lectivo in no_lectivos
        if _clasificar_jornada(no_lectivo.bloque_id.hora_inicio) == jornada
    ]
    if not clases_jornada and not no_lectivos_jornada:
        return None

    bloques_unicos = {}
    for bloque in bloques:
        if _clasificar_jornada(bloque.hora_inicio) == jornada:
            bloques_unicos.setdefault(
                (bloque.hora_inicio, bloque.hora_termino),
                bloque,
            )
    for no_lectivo in no_lectivos_jornada:
        bloque = no_lectivo.bloque_id
        bloques_unicos.setdefault(
            (bloque.hora_inicio, bloque.hora_termino),
            bloque,
        )
    for clase in clases_jornada:
        bloque = clase.bloque_id
        bloques_unicos.setdefault(
            (bloque.hora_inicio, bloque.hora_termino),
            bloque,
        )

    bloques_ordenados = sorted(
        bloques_unicos.values(),
        key=lambda bloque: (bloque.hora_inicio, bloque.hora_termino),
    )
    clases_por_casilla = {}
    for clase in clases_jornada:
        bloque = clase.bloque_id
        clave = (
            bloque.dia,
            bloque.hora_inicio,
            bloque.hora_termino,
        )
        clases_por_casilla.setdefault(clave, []).append(clase)
    for clases_casilla in clases_por_casilla.values():
        clases_casilla.sort(
            key=lambda clase: (
                clase.asignatura_id.ident,
                str(clase.curso_id),
            )
        )

    no_lectivos_por_casilla = {}
    for no_lectivo in no_lectivos_jornada:
        bloque = no_lectivo.bloque_id
        clave = (bloque.dia, bloque.hora_inicio, bloque.hora_termino)
        no_lectivos_por_casilla.setdefault(clave, []).append(no_lectivo)

    encabezado = [dict(JORNADAS)[jornada]] + [nombre for _, nombre in DIAS]
    filas = [encabezado]
    for numero, bloque in enumerate(bloques_ordenados, start=1):
        etiqueta_bloque = (
            f'Hora {numero}\n'
            f'{_format_hora(bloque.hora_inicio)} - {_format_hora(bloque.hora_termino)}'
        )
        if _es_recreo(bloque):
            filas.append([etiqueta_bloque, 'Recreo', '', '', '', ''])
            continue

        fila = [etiqueta_bloque]
        for codigo_dia, _ in DIAS:
            clave = (codigo_dia, bloque.hora_inicio, bloque.hora_termino)
            clases_casilla = clases_por_casilla.get(clave, [])
            no_lectivos_casilla = no_lectivos_por_casilla.get(clave, [])
            contenidos = [
                (clase.asignatura_id.ident, str(clase.curso_id))
                for clase in clases_casilla
            ]
            contenidos.extend(
                (
                    no_lectivo.tipo_hora,
                    no_lectivo.get_tipo_hora_display(),
                )
                for no_lectivo in no_lectivos_casilla
            )
            fila.append(contenidos or '')
        filas.append(fila)
    return filas


def _cargar_bloques():
    return Bloque.objects.order_by('hora_inicio', 'hora_termino')


def _paragraph(value, style):
    text = escape(_format_pdf_value(value)).replace('\n', '<br/>')
    return Paragraph(text, style)


def _crear_tabla_jornada(
    jornada,
    bloques,
    clases,
    ancho,
    estilos,
    no_lectivos=(),
):
    datos = _build_jornada_table_data(jornada, bloques, clases, no_lectivos)
    if datos is None:
        return None

    ancho_bloque = 96
    ancho_dia = (ancho - ancho_bloque) / len(DIAS)
    filas = []
    for indice, fila in enumerate(datos):
        fila_parrafos = []
        for columna, valor in enumerate(fila):
            estilo = estilos['cabecera'] if indice == 0 else (
                estilos['bloque'] if columna == 0 else estilos['celda']
            )
            if indice and columna and valor and valor != 'Recreo':
                contenidos = [
                    Paragraph(
                        '<b>{}</b><br/>{}'.format(
                            escape(asignatura),
                            escape(curso),
                        ),
                        estilos['celda'],
                    )
                    for asignatura, curso in valor
                ]
                if len(contenidos) == 1:
                    fila_parrafos.append(contenidos[0])
                else:
                    celda_dividida = PDFTable(
                        [contenidos],
                        colWidths=[
                            (ancho_dia - 10) / len(contenidos)
                        ] * len(contenidos),
                        hAlign='LEFT',
                    )
                    celda_dividida.setStyle(
                        PDFTableStyle(
                            [
                                (
                                    'LINEBEFORE',
                                    (1, 0),
                                    (-1, -1),
                                    0.5,
                                    COLORES['borde'],
                                ),
                                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                                ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                                ('LEFTPADDING', (0, 0), (-1, -1), 2),
                                ('RIGHTPADDING', (0, 0), (-1, -1), 2),
                                ('TOPPADDING', (0, 0), (-1, -1), 0),
                                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
                            ]
                        )
                    )
                    fila_parrafos.append(celda_dividida)
            else:
                fila_parrafos.append(_paragraph(valor, estilo))
        filas.append(fila_parrafos)

    tabla = PDFTable(
        filas,
        colWidths=[ancho_bloque] + [ancho_dia] * len(DIAS),
        repeatRows=1,
        hAlign='LEFT',
    )
    estilo_tabla = [
        ('GRID', (0, 0), (-1, -1), 0.5, COLORES['borde']),
        ('BACKGROUND', (0, 0), (-1, 0), COLORES['encabezado']),
        ('BOX', (0, 0), (-1, 0), 0.8, COLORES['encabezado_borde']),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (-1, 0), 'LEFT'),
        ('ALIGN', (1, 1), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]
    for indice, fila in enumerate(datos[1:], start=1):
        if len(fila) > 1 and fila[1] == 'Recreo':
            estilo_tabla.extend(
                [
                    ('SPAN', (1, indice), (-1, indice)),
                    ('BACKGROUND', (1, indice), (-1, indice), COLORES['recreo']),
                    ('ALIGN', (1, indice), (-1, indice), 'CENTER'),
                ]
            )
    tabla.setStyle(PDFTableStyle(estilo_tabla))
    return tabla


def _crear_tabla_resumen(filas, ancho, estilos):
    datos = [
        [
            _paragraph(etiqueta, estilos['etiqueta']),
            _paragraph(valor, estilos['valor']),
        ]
        for etiqueta, valor in filas
    ]
    tabla = PDFTable(
        datos,
        colWidths=[ancho * 0.52, ancho * 0.48],
        hAlign='LEFT',
    )
    tabla.setStyle(
        PDFTableStyle(
            [
                ('GRID', (0, 0), (-1, -1), 0.45, COLORES['borde']),
                ('BACKGROUND', (0, 0), (-1, 0), COLORES['encabezado']),
                ('SPAN', (0, 0), (-1, 0)),
                ('FONTNAME', (0, 0), (-1, 0), 'Vera-Bold'),
                ('BOX', (0, 0), (-1, 0), 0.8, COLORES['encabezado_borde']),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 6),
                ('RIGHTPADDING', (0, 0), (-1, -1), 6),
                ('TOPPADDING', (0, 0), (-1, -1), 4),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]
        )
    )
    return tabla


def _crear_pagina_docente(carga, clases, bloques, ancho, no_lectivos=()):
    docente = carga.usuario_id
    anio = carga.anio_planificacion
    jornadas_presentes = {
        _clasificar_jornada(clase.bloque_id.hora_inicio)
        for clase in clases
    }
    jornadas_presentes.update(
        _clasificar_jornada(no_lectivo.bloque_id.hora_inicio)
        for no_lectivo in no_lectivos
    )
    jornadas_texto = ' + '.join(
        codigo for codigo, _ in JORNADAS if codigo in jornadas_presentes
    ) or '—'
    estilo_titulo = ParagraphStyle(
        'CargaHorariaTitle',
        fontName='Vera-Bold',
        fontSize=15,
        leading=19,
        alignment=TA_CENTER,
        textColor=colors.HexColor('#344054'),
    )
    estilo_general = ParagraphStyle(
        'CargaHorariaText',
        fontName='Vera',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#344054'),
    )
    estilo_etiqueta = ParagraphStyle(
        'CargaHorariaLabel',
        parent=estilo_general,
        fontName='Vera-Bold',
    )
    estilo_celda = ParagraphStyle(
        'CargaHorariaCell',
        parent=estilo_general,
        fontSize=7,
        leading=8.5,
    )
    estilo_bloque = ParagraphStyle(
        'CargaHorariaBlock',
        parent=estilo_celda,
        fontName='Vera-Bold',
    )
    estilo_cabecera = ParagraphStyle(
        'CargaHorariaHeader',
        parent=estilo_general,
        fontName='Vera-Bold',
        fontSize=8,
        leading=10,
    )
    estilos = {
        'etiqueta': estilo_etiqueta,
        'valor': estilo_general,
        'celda': estilo_celda,
        'bloque': estilo_bloque,
        'cabecera': estilo_cabecera,
    }

    imagen_logo = Path(__file__).resolve().parents[1] / 'img' / 'export' / 'logo_bk.png'
    logo = Image(str(imagen_logo), width=112, height=28, kind='proportional')
    titulo = Paragraph(f'Carga Horaria {escape(_format_pdf_value(anio))}', estilo_titulo)
    encabezado = PDFTable(
        [[logo, titulo]],
        colWidths=[130, ancho - 130],
        hAlign='LEFT',
    )
    encabezado.setStyle(
        PDFTableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (0, 0), (0, 0), 'LEFT'),
                ('ALIGN', (1, 0), (1, 0), 'CENTER'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]
        )
    )

    horas_contrato = carga.hrs_contrato or 0
    horas_aula = carga.hrs_aula or 0
    horas_cd = carga.hrs_cd or 0
    horas_aa = carga.hrs_aa or 0
    horas_no_lectivas = horas_cd + horas_aa
    libre_disposicion = horas_contrato - horas_aula - horas_no_lectivas
    info_docente = _crear_tabla_resumen(
        [
            ('Información Docente', ''),
            ('Docente', f'{docente.name} {docente.last_name}'.strip()),
            ('RUT', docente.rut or '—'),
            ('Año', _format_pdf_value(anio) or '—'),
            ('Jornadas', jornadas_texto),
        ],
        ancho * 0.42,
        estilos,
    )
    distribucion_horas = _crear_tabla_resumen(
        [
            ('Distribución de horas', ''),
            ('Horas Contrato', _format_pdf_value(horas_contrato)),
            ('Horas Aula', _format_pdf_value(horas_aula)),
            ('Horas No Lectivas', _format_pdf_value(horas_no_lectivas)),
            ('Carrera Docente (CD)', _format_pdf_value(horas_cd)),
            ('Atención Apoderados (AA)', _format_pdf_value(horas_aa)),
            ('Libre Disposición', _format_pdf_value(libre_disposicion)),
        ],
        ancho * 0.56,
        estilos,
    )
    resumen = PDFTable(
        [[info_docente, '', distribucion_horas]],
        colWidths=[ancho * 0.42, ancho * 0.02, ancho * 0.56],
        hAlign='LEFT',
    )
    resumen.setStyle(
        PDFTableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]
        )
    )

    historia = [encabezado, Spacer(1, 15), resumen, Spacer(1, 24)]
    for codigo, _ in JORNADAS:
        tabla_jornada = _crear_tabla_jornada(
            codigo,
            bloques,
            clases,
            ancho,
            estilos,
            no_lectivos,
        )
        if tabla_jornada is not None:
            historia.extend([tabla_jornada, Spacer(1, 18)])
    return historia


def _clases_para_carga(carga, bloques):
    return [
        clase
        for clase in bloques
        if clase.usuario_id_id == carga.usuario_id_id
        and clase.horario_id is not None
        and clase.horario_id.anio_planificacion == carga.anio_planificacion
    ]

# ----------------------------------- # CARGAS HORARIAS

def exportar_cargas(
    cargas: QuerySet,
    bloques: QuerySet,
    guardar_en_media: bool = True,
    no_lectivos=None,
):
    cargas_exportadas = list(
        cargas.select_related('usuario_id').order_by(
            'anio_planificacion',
            'usuario_id__name',
            'usuario_id__last_name',
        )
    )
    if not cargas_exportadas:
        raise BadRequest('No hay cargas horarias para exportar')

    bloques_exportados = list(
        bloques.select_related(
            'usuario_id',
            'bloque_id',
            'asignatura_id',
            'curso_id',
            'horario_id',
        ).order_by(
            'usuario_id__name',
            'bloque_id__hora_inicio',
            'bloque_id__dia',
            'asignatura_id__ident',
        )
    )
    bloques_disponibles = list(_cargar_bloques())
    no_lectivos_exportados = (
        list(no_lectivos.select_related('carga_horaria_id', 'bloque_id'))
        if no_lectivos is not None
        else []
    )

    pdf_buffer = BytesIO()
    document = SimpleDocTemplate(
        pdf_buffer,
        pagesize=letter,
        leftMargin=34,
        rightMargin=34,
        topMargin=30,
        bottomMargin=30,
        title='Cargas Horarias',
    )
    ancho_disponible = letter[0] - document.leftMargin - document.rightMargin
    historia = []

    for indice, carga in enumerate(cargas_exportadas):
        if indice:
            historia.append(PageBreak())
        clases_docente = _clases_para_carga(carga, bloques_exportados)
        no_lectivos_docente = [
            no_lectivo
            for no_lectivo in no_lectivos_exportados
            if no_lectivo.carga_horaria_id_id == carga.pk
        ]
        historia.extend(
            _crear_pagina_docente(
                carga,
                clases_docente,
                bloques_disponibles,
                ancho_disponible,
                no_lectivos_docente,
            )
        )

    document.build(historia)
    anios = sorted(
        {
            str(carga.anio_planificacion)
            for carga in cargas_exportadas
            if carga.anio_planificacion is not None
        }
    )

    anio_archivo = '-'.join(anios) or 'sin-anio'

    nombre_archivo = f'CargaHoraria_{anio_archivo}.pdf'
    contenido_pdf = pdf_buffer.getvalue()
    if guardar_en_media:
        directorio_exportaciones = Path(settings.MEDIA_ROOT) / 'cargas'
        directorio_exportaciones.mkdir(parents=True, exist_ok=True)
        (directorio_exportaciones / nombre_archivo).write_bytes(contenido_pdf)

    response = HttpResponse(contenido_pdf, content_type='application/pdf')
    response['Content-Disposition'] = (
        f'attachment; filename=CargaHoraria_{anio_archivo}.pdf'
    )
    return response

def DescargaCargasHistoricas(filenames, request):
    filenames = list(dict.fromkeys(filenames))
    filenames = [
        filename for filename in filenames if filename != 'exportar_todo_historico'
    ]
    if not filenames:
        messages.error(request, 'No existen cargas horarias para descargar o asegúrese de haber seleccionado por lo menos una carga')
        return redirect('cargashistorica')

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'cargas').resolve()
    archivo_zip = BytesIO()
    with ZipFile(archivo_zip, 'w', compression=ZIP_DEFLATED) as zip_file:
        for filename in filenames:
            nombre = Path(filename)
            if (
                nombre.name != filename
                or '/' in filename
                or '\\' in filename
                or nombre.suffix.lower() != '.pdf'
            ):
                raise Http404

            ruta_pdf = (directorio_exportaciones / nombre).resolve()
            if (
                directorio_exportaciones not in ruta_pdf.parents
                or not ruta_pdf.is_file()
            ):
                raise Http404

            zip_file.write(ruta_pdf, arcname=nombre.name)

    response = HttpResponse(
        archivo_zip.getvalue(),
        content_type='application/zip',
    )
    response['Content-Disposition'] = 'attachment; filename=CargasHistoricas.zip'
    return response

# ----------------------------------- # HORARIOS

DIAS_HORARIO = (
    ('L', 'Lunes'),
    ('M', 'Martes'),
    ('X', 'Miércoles'),
    ('J', 'Jueves'),
    ('V', 'Viernes'),
)

def _build_horario_table_data(bloques, clases, jornada):
    clases_jornada = [
        clase
        for clase in clases
        if _clasificar_jornada(clase.bloque_id.hora_inicio) == jornada
    ]
    if not clases_jornada:
        return []

    bloques_por_hora = {}
    for bloque in bloques:
        if _clasificar_jornada(bloque.hora_inicio) == jornada:
            bloques_por_hora.setdefault(
                (bloque.hora_inicio, bloque.hora_termino),
                bloque,
            )
    for clase in clases_jornada:
        bloque = clase.bloque_id
        bloques_por_hora.setdefault(
            (bloque.hora_inicio, bloque.hora_termino),
            bloque,
        )

    clases_por_casilla = {}
    for clase in clases_jornada:
        bloque = clase.bloque_id
        clases_por_casilla.setdefault(
            (bloque.dia, bloque.hora_inicio, bloque.hora_termino),
            [],
        ).append(clase)

    filas = [
        {
            'tipo': 'encabezado',
            'celdas': ['Hora'] + [nombre for _, nombre in DIAS_HORARIO],
        }
    ]
    bloques_ordenados = sorted(
        bloques_por_hora.values(),
        key=lambda bloque: (bloque.hora_inicio, bloque.hora_termino),
    )
    for bloque in bloques_ordenados:
        es_recreo = _es_recreo(bloque)
        filas.append(
            {
                'tipo': 'recreo' if es_recreo else 'bloque',
                'bloque': bloque,
                'celdas': (
                    []
                    if es_recreo
                    else [
                        clases_por_casilla.get(
                            (codigo_dia, bloque.hora_inicio, bloque.hora_termino),
                            [],
                        )
                        for codigo_dia, _ in DIAS_HORARIO
                    ]
                ),
            }
        )
    return filas


def _colores_asignaturas(clases):
    def con_opacidad(color, opacidad=0.4):
        color.alpha = opacidad
        return color

    return {
        asignatura_id: con_opacidad(colors.HexColor(color))
        for asignatura_id, color in {
            clase.asignatura_id_id: clase.asignatura_id.color
            for clase in clases
        }.items()
    }


def _paragraph_horario(texto, estilo):
    return Paragraph(escape(_format_pdf_value(texto)).replace('\n', '<br/>'), estilo)


def _crear_tabla_horario(
    horario,
    clases,
    bloques,
    jornada,
    anchos,
    estilos,
    colores_asignaturas,
    cargas_por_docente,
):
    filas_datos = _build_horario_table_data(bloques, clases, jornada)
    if not filas_datos:
        return None

    filas_pdf = []
    coordenadas_color = []
    celdas_asignaturas_compartidas = []
    for indice_fila, fila in enumerate(filas_datos):
        if fila['tipo'] == 'encabezado':
            filas_pdf.append(
                [
                    _paragraph_horario(valor, estilos['encabezado'])
                    for valor in fila['celdas']
                ]
            )
            continue

        bloque = fila['bloque']
        hora = (
            f'{_format_hora(bloque.hora_inicio)} - '
            f'{_format_hora(bloque.hora_termino)}'
        )
        if fila['tipo'] == 'recreo':
            filas_pdf.append(
                [_paragraph_horario(hora, estilos['hora']),
                 _paragraph_horario('Recreo', estilos['recreo']),
                 '', '', '', '']
            )
            continue

        celdas_pdf = [_paragraph_horario(hora, estilos['hora'])]
        for indice_dia, clases_celda in enumerate(fila['celdas'], start=1):
            if not clases_celda:
                celdas_pdf.append(_paragraph_horario('—', estilos['vacio']))
                continue

            contenidos = []
            for clase in clases_celda:
                asignatura = clase.asignatura_id
                docente = clase.usuario_id
                carga_docente = cargas_por_docente.get(
                    (clase.usuario_id_id, horario.anio_planificacion)
                )
                if carga_docente is not None:
                    docente = carga_docente.usuario_id
                nombre_docente = str(docente) if docente else ''
                aula = clase.aula_id.nombre if clase.aula_id else ''
                contenido = (
                    '<b>{}</b><br/><font size="6.5">'
                    'Prof.: {}<br/>Aula: {}</font>'.format(
                        escape(str(asignatura.nombres_asignatura_id)),
                        escape(nombre_docente),
                        escape(str(aula)),
                    )
                )
                contenidos.append(
                    (
                        Paragraph(contenido, estilos['asignatura']),
                        colores_asignaturas[clase.asignatura_id_id],
                    )
                )

            if len(contenidos) == 1:
                contenido, color_fondo = contenidos[0]
                celdas_pdf.append(contenido)
                coordenadas_color.append(
                    (indice_dia, indice_fila, color_fondo)
                )
            else:
                celdas_asignaturas_compartidas.append(
                    (indice_dia, indice_fila)
                )
                tabla_asignaturas = PDFTable(
                    [[contenido] for contenido, _ in contenidos],
                    colWidths=[anchos[indice_dia]],
                    hAlign='LEFT',
                )
                estilos_asignaturas = [
                    ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                    ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                    ('LEFTPADDING', (0, 0), (-1, -1), 4),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                    ('TOPPADDING', (0, 0), (-1, -1), 3),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ]
                for indice_contenido, (_, color_fondo) in enumerate(contenidos):
                    estilos_asignaturas.append(
                        (
                            'BACKGROUND',
                            (0, indice_contenido),
                            (0, indice_contenido),
                            color_fondo,
                        )
                    )
                tabla_asignaturas.setStyle(
                    PDFTableStyle(estilos_asignaturas)
                )
                celdas_pdf.append(tabla_asignaturas)
        filas_pdf.append(celdas_pdf)

    tabla = PDFTable(
        filas_pdf,
        colWidths=anchos,
        repeatRows=1,
        hAlign='LEFT',
    )
    estilos_tabla = [
        ('GRID', (0, 0), (-1, -1), 0.7, colors.white),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#244E9A')),
        ('BACKGROUND', (0, 1), (0, -1), colors.HexColor('#E5E7EB')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ('ALIGN', (1, 1), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LINEBELOW', (0, 0), (-1, 0), 1, colors.white),
    ]
    for columna, fila, color_fondo in coordenadas_color:
        estilos_tabla.append(
            ('BACKGROUND', (columna, fila), (columna, fila), color_fondo)
        )
    for columna, fila in celdas_asignaturas_compartidas:
        estilos_tabla.extend(
            [
                ('LEFTPADDING', (columna, fila), (columna, fila), 0),
                ('RIGHTPADDING', (columna, fila), (columna, fila), 0),
            ]
        )

    indice_fila = 1
    for fila in filas_datos[1:]:
        if fila['tipo'] == 'recreo':
            estilos_tabla.extend(
                [
                    ('SPAN', (1, indice_fila), (-1, indice_fila)),
                    ('BACKGROUND', (1, indice_fila), (-1, indice_fila), colors.HexColor('#FDE68A')),
                    ('TEXTCOLOR', (1, indice_fila), (-1, indice_fila), colors.HexColor('#713F12')),
                ]
            )
        indice_fila += 1
    tabla.setStyle(PDFTableStyle(estilos_tabla))
    return tabla


def _crear_pagina_horario(curso, horario, clases, bloques, ancho, colores_asignaturas, cargas_por_docente):
    estilos = {
        'titulo': ParagraphStyle(
            'HorarioTitulo',
            fontName='Helvetica-Bold',
            fontSize=24,
            leading=29,
            alignment=TA_CENTER,
            textColor=colors.HexColor('#182230'),
        ),
        'encabezado': ParagraphStyle(
            'HorarioEncabezado',
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            alignment=TA_CENTER,
            textColor=colors.white,
        ),
        'hora': ParagraphStyle(
            'HorarioHora',
            fontName='Helvetica-Bold',
            fontSize=8,
            leading=10,
            alignment=TA_CENTER,
            textColor=colors.HexColor('#1F2937'),
        ),
        'asignatura': ParagraphStyle(
            'HorarioAsignatura',
            fontName='Vera',
            fontSize=7.5,
            leading=9,
            alignment=TA_CENTER,
            textColor=colors.HexColor('#172033'),
        ),
        'vacio': ParagraphStyle(
            'HorarioVacio',
            fontName='Vera',
            fontSize=10,
            leading=12,
            alignment=TA_CENTER,
            textColor=colors.HexColor('#6B7280'),
        ),
        'recreo': ParagraphStyle(
            'HorarioRecreo',
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            alignment=TA_CENTER,
            textColor=colors.HexColor('#713F12'),
        ),
        'detalle': ParagraphStyle(
            'HorarioDetalle',
            fontName='Vera',
            fontSize=9,
            leading=11,
            alignment=TA_LEFT,
            textColor=colors.HexColor('#344054'),
        ),
    }
    estilos['detalle_derecha'] = ParagraphStyle(
        'HorarioDetalleDerecha',
        parent=estilos['detalle'],
        alignment=TA_RIGHT,
    )

    ruta_logo = Path(__file__).resolve().parents[1] / 'img' / 'export' / 'logo_bk.png'
    logo = Image(str(ruta_logo), width=112, height=28, kind='proportional')
    titulo = Paragraph(
        f'Horario {escape(_format_pdf_value(horario.anio_planificacion))}',
        estilos['titulo'],
    )
    ancho_columna = ancho / 3
    encabezado = PDFTable(
        [[logo, titulo, '']],
        colWidths=[ancho_columna] * 3,
        hAlign='LEFT',
    )
    encabezado.setStyle(
        PDFTableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (0, 0), (0, 0), 'LEFT'),
                ('ALIGN', (1, 0), (1, 0), 'CENTER'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]
        )
    )
    profesor_jefe = str(curso.usuario_id) if curso.usuario_id else 'Sin asignar'
    detalles = PDFTable(
        [[
            _paragraph_horario(f'Curso: {curso}', estilos['detalle']),
            _paragraph_horario(
                f'Profesor(a) jefe: {profesor_jefe}',
                estilos['detalle_derecha'],
            ),
        ]],
        colWidths=[ancho / 2, ancho / 2],
    )
    detalles.setStyle(
        PDFTableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (0, 0), (0, 0), 'LEFT'),
                ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
                ('LEFTPADDING', (0, 0), (-1, -1), 4),
                ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
            ]
        )
    )

    ancho_hora = 68
    anchos_columnas = [ancho_hora] + [
        (ancho - ancho_hora) / len(DIAS_HORARIO)
    ] * len(DIAS_HORARIO)
    jornadas_presentes = [
        codigo
        for codigo, _ in JORNADAS
        if any(
            _clasificar_jornada(clase.bloque_id.hora_inicio) == codigo
            for clase in clases
        )
    ]
    if not jornadas_presentes:
        return [
            encabezado,
            Spacer(1, 13),
            detalles,
            Spacer(1, 6),
            _paragraph_horario(
                'No hay clases asignadas para este horario.',
                estilos['detalle'],
            ),
        ]

    historia = []
    for indice, jornada in enumerate(jornadas_presentes):
        tabla_horario = _crear_tabla_horario(
            horario,
            clases,
            bloques,
            jornada,
            anchos_columnas,
            estilos,
            colores_asignaturas,
            cargas_por_docente,
        )
        if tabla_horario is None:
            continue
        if indice:
            historia.append(PageBreak())
        historia.extend(
            [
                encabezado,
                Spacer(1, 13),
                detalles,
                Spacer(1, 6),
                tabla_horario,
            ]
        )
    return historia


def _crear_pdf_horarios(
    cursos_exportados,
    cargas_exportadas,
    bloques_exportados,
    bloques_disponibles,
):
    colores_asignaturas = _colores_asignaturas(bloques_exportados)
    cargas_por_docente = {
        (carga.usuario_id_id, carga.anio_planificacion): carga
        for carga in cargas_exportadas
    }

    pdf_buffer = BytesIO()
    document = SimpleDocTemplate(
        pdf_buffer,
        pagesize=landscape(A4),
        leftMargin=28,
        rightMargin=28,
        topMargin=24,
        bottomMargin=24,
        title='Horarios de cursos',
    )
    ancho_disponible = landscape(A4)[0] - document.leftMargin - document.rightMargin
    historia = []

    for indice, curso in enumerate(cursos_exportados):
        if indice:
            historia.append(PageBreak())
        horario = curso.horario_export
        clases_curso = [
            clase
            for clase in bloques_exportados
            if clase.curso_id_id == curso.pk
            and clase.horario_id_id == horario.pk
        ]
        historia.extend(
            _crear_pagina_horario(
                curso,
                horario,
                clases_curso,
                bloques_disponibles,
                ancho_disponible,
                colores_asignaturas,
                cargas_por_docente,
            )
        )

    document.build(historia)
    return pdf_buffer.getvalue()


def _nombre_archivo_horarios(cursos_exportados, exportacion_completa=False):
    anios = sorted({
        str(curso.horario_export.anio_planificacion)
        for curso in cursos_exportados
        if curso.horario_export.anio_planificacion is not None
    })
    anio_archivo = '-'.join(anios) or 'sin-anio'
    if not exportacion_completa and len(cursos_exportados) == 1:
        ext_archivo = (
            str(cursos_exportados[0])
            .replace(' "', '')
            .replace('"', '')
        )
    else:
        ext_archivo = 'ExportacionCompleta'
    return f'Horarios_{ext_archivo}_{anio_archivo}.pdf'


def exportar_horarios(
    cursos,
    cargas: QuerySet,
    bloques: QuerySet,
    guardar_individuales=False,
):
    cursos_exportados = list(cursos)
    if not cursos_exportados:
        raise BadRequest('No hay horarios para exportar')

    cargas_exportadas = list(cargas.select_related('usuario_id'))
    bloques_exportados = list(
        bloques.select_related(
            'usuario_id',
            'bloque_id',
            'asignatura_id__nombres_asignatura_id',
            'curso_id',
            'aula_id',
        ).order_by(
            'bloque_id__hora_inicio',
            'bloque_id__dia',
            'asignatura_id__nombres_asignatura_id',
        )
    )
    bloques_disponibles = list(_cargar_bloques())
    contenido_pdf = _crear_pdf_horarios(
        cursos_exportados,
        cargas_exportadas,
        bloques_exportados,
        bloques_disponibles,
    )
    nombre_archivo = _nombre_archivo_horarios(
        cursos_exportados,
        exportacion_completa=guardar_individuales,
    )
    directorio_exportaciones = Path(settings.MEDIA_ROOT) / 'horarios'
    directorio_exportaciones.mkdir(parents=True, exist_ok=True)
    (directorio_exportaciones / nombre_archivo).write_bytes(contenido_pdf)

    if guardar_individuales:
        for curso in cursos_exportados:
            horario = curso.horario_export
            bloques_curso = [
                bloque
                for bloque in bloques_exportados
                if bloque.curso_id_id == curso.pk
                and bloque.horario_id_id == horario.pk
            ]
            contenido_individual = _crear_pdf_horarios(
                [curso],
                cargas_exportadas,
                bloques_curso,
                bloques_disponibles,
            )
            nombre_individual = _nombre_archivo_horarios([curso])
            (directorio_exportaciones / nombre_individual).write_bytes(
                contenido_individual
            )

    response = HttpResponse(contenido_pdf, content_type='application/pdf')
    response['Content-Disposition'] = (
        f'attachment; filename={nombre_archivo}'
    )
    return response

def DescargaHorariosHistoricos(filenames, request):
    filenames = list(dict.fromkeys(filenames))
    filenames = [
        filename for filename in filenames if filename != 'exportar_todo'
    ]
    if not filenames:
        messages.error(request, 'No existen horarios para descargar o asegúrese de haber seleccionado por lo menos un horario')
        return redirect('horarioshistorico')

    directorio_exportaciones = (Path(settings.MEDIA_ROOT) / 'horarios').resolve()
    archivo_zip = BytesIO()
    with ZipFile(archivo_zip, 'w', compression=ZIP_DEFLATED) as zip_file:
        for filename in filenames:
            nombre = Path(filename)
            if (
                nombre.name != filename
                or '/' in filename
                or '\\' in filename
                or nombre.suffix.lower() != '.pdf'
            ):
                raise Http404

            ruta_pdf = (directorio_exportaciones / nombre).resolve()
            if (
                directorio_exportaciones not in ruta_pdf.parents
                or not ruta_pdf.is_file()
            ):
                raise Http404

            zip_file.write(ruta_pdf, arcname=nombre.name)

    response = HttpResponse(
        archivo_zip.getvalue(),
        content_type='application/zip',
    )
    response['Content-Disposition'] = 'attachment; filename=HorariosHistoricos.zip'
    return response
