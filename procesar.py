import csv
import os
import smtplib
import sys
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from dotenv import find_dotenv, load_dotenv

from google_calendar import CalendarSyncError, GoogleCalendarSync

try:
    import whois
except ModuleNotFoundError:
    print(
        "Falta la dependencia 'python-whois'. "
        "Instala con 'pip install -r requirements.txt' o 'pip install .'.",
        file=sys.stderr,
    )
    raise SystemExit(1)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOMAINS_INPUT_FILE = os.path.join(BASE_DIR, "dominios.txt")
HOSTING_INPUT_FILE = os.path.join(BASE_DIR, "hosting.csv")


def log_verbose(mensaje):
    """Imprime mensajes con timestamp para seguimiento detallado."""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [VERBOSE] {mensaje}")


def construir_salida(ahora):
    """Genera el nombre del reporte usando el momento real de ejecución."""
    timestamp_archivo = ahora.strftime("%Y-%m-%d_%H-%M")
    return os.path.join(BASE_DIR, f"reporte_vencimientos_{timestamp_archivo}.csv")


def calcular_alerta(dias_restantes):
    if dias_restantes < 15:
        return "🔴 CRÍTICO"
    if dias_restantes < 30:
        return "🟡 ATENCIÓN"
    return "🟢 OK"


def normalizar_expiracion(expiration_date):
    """Normaliza la fecha de expiración devuelta por WHOIS."""
    if isinstance(expiration_date, list):
        fechas = [fecha for fecha in expiration_date if fecha]
        expiration_date = min(fechas) if fechas else None

    if expiration_date and expiration_date.tzinfo is not None:
        expiration_date = expiration_date.replace(tzinfo=None)

    return expiration_date


def normalizar_texto(valor, default=""):
    if valor is None:
        return default
    texto = str(valor).strip()
    return texto if texto else default


def construir_clave_activo(tipo, nombre):
    limpio = normalizar_texto(nombre).lower()
    return f"{tipo}:{limpio}"


def construir_resultado(
    *,
    tipo,
    nombre,
    proveedor,
    vencimiento,
    dias_restantes,
    origen,
    notas="",
    clave=None,
):
    return {
        "clave": clave or construir_clave_activo(tipo, nombre),
        "tipo": tipo,
        "nombre": nombre,
        "proveedor": proveedor,
        "vencimiento": vencimiento,
        "dias_restantes": dias_restantes,
        "alerta": calcular_alerta(dias_restantes) if vencimiento != "N/A" else "⚪ REVISAR",
        "origen": origen,
        "notas": notas,
    }


def leer_dominios(path):
    """Lee dominios, elimina vacíos y deduplica conservando el orden original."""
    with open(path, "r", encoding="utf-8") as archivo:
        dominios = [line.strip() for line in archivo if line.strip()]

    dominios_unicos = list(dict.fromkeys(dominios))
    duplicados = len(dominios) - len(dominios_unicos)
    if duplicados:
        log_verbose(
            f"Se omitieron {duplicados} dominios duplicados del archivo de entrada."
        )

    return dominios_unicos


def obtener_datos_dominio(dominio):
    log_verbose(f"Consultando WHOIS para: {dominio}")
    try:
        w = whois.whois(dominio)
        exp = normalizar_expiracion(w.expiration_date)

        registrar = w.registrar if w.registrar else "Desconocido"
        registrar_limpio = str(registrar).replace(",", " ")

        return {
            "expiracion": exp,
            "proveedor": registrar_limpio,
        }
    except Exception as e:
        log_verbose(f"ERROR en consulta WHOIS: {str(e)}")
        return None


def recolectar_dominios(ahora):
    if not os.path.exists(DOMAINS_INPUT_FILE):
        log_verbose(f"Error: No existe el archivo de entrada {DOMAINS_INPUT_FILE}")
        return None

    dominios = leer_dominios(DOMAINS_INPUT_FILE)
    resultados = []

    for idx, dominio in enumerate(dominios, 1):
        print(f"[{idx}/{len(dominios)}] Analizando dominio: {dominio}...", end="\r")
        info = obtener_datos_dominio(dominio)

        if info and info["expiracion"]:
            dias = (info["expiracion"] - ahora).days
            resultados.append(
                construir_resultado(
                    tipo="dominio",
                    nombre=dominio,
                    proveedor=info["proveedor"],
                    vencimiento=info["expiracion"].strftime("%Y-%m-%d"),
                    dias_restantes=dias,
                    origen="whois",
                )
            )
            continue

        log_verbose(f"Fallo en {dominio}, se marca para revisión manual.")
        resultados.append(
            {
                "clave": construir_clave_activo("dominio", dominio),
                "tipo": "dominio",
                "nombre": dominio,
                "proveedor": "N/A",
                "vencimiento": "N/A",
                "dias_restantes": 9999,
                "alerta": "⚪ REVISAR",
                "origen": "whois",
                "notas": "Revisar manualmente el vencimiento del dominio.",
            }
        )

    print(" " * 100, end="\r")
    return resultados


def parsear_fecha(texto, nombre_activo):
    try:
        return datetime.strptime(texto, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"Fecha inválida para '{nombre_activo}': '{texto}'. Usa formato YYYY-MM-DD."
        ) from exc


def leer_hosting(path, ahora):
    if not os.path.exists(path):
        log_verbose(
            "No existe hosting.csv; se omite la carga de vencimientos de hosting."
        )
        return []

    resultados = []
    claves_vistas = set()
    with open(path, "r", encoding="utf-8", newline="") as archivo:
        reader = csv.DictReader(archivo)
        columnas = reader.fieldnames or []
        requeridas = {"nombre", "proveedor", "vencimiento"}
        if not requeridas.issubset(set(columnas)):
            faltantes = ", ".join(sorted(requeridas - set(columnas)))
            raise ValueError(
                f"hosting.csv no contiene columnas requeridas: {faltantes}."
            )

        for fila in reader:
            nombre = normalizar_texto(fila.get("nombre"))
            proveedor = normalizar_texto(fila.get("proveedor"), "Desconocido")
            vencimiento_texto = normalizar_texto(fila.get("vencimiento"))
            notas = normalizar_texto(fila.get("notas"))
            origen = normalizar_texto(fila.get("origen"), "manual")
            clave = normalizar_texto(fila.get("clave")) or construir_clave_activo(
                "hosting", nombre
            )

            if not nombre and not proveedor and not vencimiento_texto and not notas:
                continue

            if not nombre:
                raise ValueError("hosting.csv contiene una fila sin nombre.")
            if not vencimiento_texto:
                raise ValueError(
                    f"hosting.csv contiene una fila sin vencimiento para '{nombre}'."
                )
            if clave in claves_vistas:
                raise ValueError(
                    f"hosting.csv contiene claves duplicadas: '{clave}'."
                )
            claves_vistas.add(clave)

            fecha = parsear_fecha(vencimiento_texto, nombre)
            dias = (fecha - ahora).days
            resultados.append(
                construir_resultado(
                    tipo="hosting",
                    nombre=nombre,
                    proveedor=proveedor,
                    vencimiento=fecha.strftime("%Y-%m-%d"),
                    dias_restantes=dias,
                    origen=origen,
                    notas=notas,
                    clave=clave,
                )
            )

    log_verbose(f"Se cargaron {len(resultados)} vencimientos de hosting.")
    return resultados


def formatear_cuerpo_email(resultados):
    """Genera un reporte en HTML filtrando por alertas críticas y de atención."""
    html = "<h2>Resumen de Vencimientos</h2>"

    criticos = [r for r in resultados if r["alerta"].startswith("🔴")]
    atencion = [r for r in resultados if r["alerta"].startswith("🟡")]

    if not criticos and not atencion:
        return (
            "<p>Todos los activos están en buen estado. "
            "No hay vencimientos próximos.</p>"
        )

    for titulo, items in (
        ("🔴 CRÍTICO (Menos de 15 días)", criticos),
        ("🟡 ATENCIÓN (Menos de 30 días)", atencion),
    ):
        if not items:
            continue
        html += f"<h3>{titulo}</h3><ul>"
        for item in items:
            html += (
                f"<li><b>{item['nombre']}</b> [{item['tipo']}] - "
                f"Vence: {item['vencimiento']} "
                f"(Proveedor: {item['proveedor']})</li>"
            )
        html += "</ul>"

    html += f"<p><small>Total auditados: {len(resultados)}</small></p>"
    return html


def cargar_dotenv_local():
    dotenv_path = find_dotenv(filename=".env.local", usecwd=True) or ""
    if not dotenv_path:
        dotenv_path = find_dotenv(usecwd=True) or ""
    if not dotenv_path:
        for candidate_name in (".env.local", ".env", "env"):
            candidate = os.path.join(BASE_DIR, candidate_name)
            if os.path.exists(candidate):
                dotenv_path = candidate
                break
    load_dotenv(dotenv_path or None, override=True)


def enviar_email(html_cuerpo):
    cargar_dotenv_local()
    servidor = os.getenv("SMTP_SERVER")
    puerto = os.getenv("SMTP_PORT")
    usuario = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    destino = os.getenv("EMAIL_DESTINO")

    if not all([servidor, puerto, usuario, password, destino]):
        log_verbose(
            "Omisión de envío de correo: faltan credenciales en el archivo .env."
        )
        return

    try:
        mensaje = MIMEMultipart("alternative")
        mensaje["Subject"] = "Alerta: Vencimiento de Activos"
        mensaje["From"] = usuario
        mensaje["To"] = destino

        cuerpo = MIMEText(html_cuerpo, "html")
        mensaje.attach(cuerpo)

        log_verbose("Conectando al servidor SMTP...")
        with smtplib.SMTP(servidor, int(puerto)) as server:
            server.starttls()
            server.login(usuario, password)
            server.sendmail(usuario, destino, mensaje.as_string())
        log_verbose("Correo enviado exitosamente.")
    except Exception as e:
        log_verbose(f"Error al enviar el correo: {e}")


def guardar_csv(output_csv, resultados):
    campos = [
        "clave",
        "tipo",
        "nombre",
        "proveedor",
        "vencimiento",
        "dias_restantes",
        "alerta",
        "origen",
        "notas",
    ]
    log_verbose(f"Escribiendo reporte: {os.path.basename(output_csv)}")
    with open(output_csv, "w", newline="", encoding="utf-8") as archivo:
        writer = csv.DictWriter(archivo, fieldnames=campos)
        writer.writeheader()
        writer.writerows(resultados)


def ejecutar():
    start_time = datetime.now()
    ahora = start_time
    output_csv = construir_salida(ahora)

    print(f"=== AUDITORÍA INICIADA: {ahora.strftime('%d/%m/%Y %H:%M:%S')} ===")

    resultados_dominios = recolectar_dominios(ahora)
    if resultados_dominios is None:
        return 1

    try:
        resultados_hosting = leer_hosting(HOSTING_INPUT_FILE, ahora)
    except ValueError as e:
        log_verbose(f"Error al leer hosting.csv: {e}")
        return 1

    resultados = resultados_dominios + resultados_hosting
    log_verbose("Ordenando resultados por urgencia...")
    resultados.sort(key=lambda x: x["dias_restantes"])

    try:
        guardar_csv(output_csv, resultados)
    except Exception as e:
        log_verbose(f"Error al guardar el CSV: {e}")
        return 1

    try:
        log_verbose("Sincronizando Google Calendar...")
        calendar_sync = GoogleCalendarSync(base_dir=BASE_DIR, log_func=log_verbose)
        cambios = calendar_sync.sync_assets(resultados)
        resumen = {}
        for _, accion in cambios:
            resumen[accion] = resumen.get(accion, 0) + 1
        log_verbose(
            "Calendario sincronizado: "
            + ", ".join(
                f"{cantidad} {accion}" for accion, cantidad in sorted(resumen.items())
            )
        )
    except CalendarSyncError as e:
        log_verbose(f"Google Calendar no se sincronizó: {e}")
    except Exception as e:
        log_verbose(f"Error inesperado al sincronizar Google Calendar: {e}")

    log_verbose("Generando reporte por correo...")
    html_correo = formatear_cuerpo_email(resultados)
    enviar_email(html_correo)

    duration = datetime.now() - start_time
    print(f"\n✅ Proceso completado en {duration.total_seconds():.2f}s")
    print(f"📁 Archivo: {os.path.basename(output_csv)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(ejecutar())
