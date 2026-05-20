import json
import os
from datetime import datetime, timedelta

SCOPES = ["https://www.googleapis.com/auth/calendar"]
DEFAULT_CALENDAR_NAME = "Renovación de activos"
EVENT_ASSET_KEY = "asset_key"
LEGACY_DOMAIN_KEY = "domain_name"
TOKEN_FILE = "token.json"
SYNC_STATE_FILE = "calendar_sync.json"
LOCAL_CREDENTIALS_FILE = "credentials.local.json"
LOCAL_TOKEN_FILE = "token.local.json"
LOCAL_SYNC_STATE_FILE = "calendar_sync.local.json"


class CalendarSyncError(Exception):
    """Errores controlados durante la sincronización con Google Calendar."""


class GoogleCalendarSync:
    def __init__(
        self,
        base_dir,
        log_func,
        credentials_path=None,
        token_path=None,
        state_path=None,
        calendar_name=DEFAULT_CALENDAR_NAME,
    ):
        self.base_dir = base_dir
        self.log = log_func
        self.credentials_path = credentials_path or self._preferred_path(
            base_dir, LOCAL_CREDENTIALS_FILE, "credentials.json"
        )
        self.token_path = token_path or self._preferred_path(
            base_dir, LOCAL_TOKEN_FILE, TOKEN_FILE
        )
        self.state_path = state_path or self._preferred_path(
            base_dir, LOCAL_SYNC_STATE_FILE, SYNC_STATE_FILE
        )
        self.calendar_name = calendar_name
        self._service = None
        self._calendar_id = None
        self._state = None
        self._deps = None

    @staticmethod
    def _preferred_path(base_dir, preferred_name, fallback_name):
        preferred_path = os.path.join(base_dir, preferred_name)
        if os.path.exists(preferred_path):
            return preferred_path
        return os.path.join(base_dir, fallback_name)

    def sync_domains(self, resultados):
        return self.sync_assets(resultados)

    def sync_assets(self, resultados):
        if not os.path.exists(self.credentials_path):
            raise CalendarSyncError(
                f"No existe el archivo de credenciales para Google Calendar: {self.credentials_path}"
            )

        cambios = []
        for item in resultados:
            if item["vencimiento"] == "N/A":
                cambios.append((item["nombre"], "omitido"))
                continue

            accion = self._create_or_update_asset_event(item)
            cambios.append((item["nombre"], accion))

        self._save_state()
        return cambios

    def _service_client(self):
        if self._service is None:
            build = self._imports()["build"]
            creds = self._load_credentials()
            self._service = build("calendar", "v3", credentials=creds)
        return self._service

    def _load_credentials(self):
        imports = self._imports()
        Credentials = imports["Credentials"]
        InstalledAppFlow = imports["InstalledAppFlow"]
        Request = imports["Request"]
        creds = None
        if os.path.exists(self.token_path):
            creds = Credentials.from_authorized_user_file(self.token_path, SCOPES)

        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(self.token_path, "w", encoding="utf-8") as archivo:
                archivo.write(creds.to_json())
            return creds

        if creds and creds.valid:
            return creds

        flow = InstalledAppFlow.from_client_secrets_file(
            self.credentials_path, SCOPES
        )
        creds = flow.run_local_server(port=0)
        with open(self.token_path, "w", encoding="utf-8") as archivo:
            archivo.write(creds.to_json())
        return creds

    def _imports(self):
        if self._deps is not None:
            return self._deps

        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
            from googleapiclient.errors import HttpError
        except ModuleNotFoundError as exc:
            raise CalendarSyncError(
                "Faltan dependencias de Google. Instala con 'pip install -r requirements.txt'."
            ) from exc

        self._deps = {
            "Request": Request,
            "Credentials": Credentials,
            "InstalledAppFlow": InstalledAppFlow,
            "build": build,
            "HttpError": HttpError,
        }
        return self._deps

    def _load_state(self):
        if self._state is not None:
            return self._state

        if os.path.exists(self.state_path):
            with open(self.state_path, "r", encoding="utf-8") as archivo:
                self._state = json.load(archivo)
        else:
            self._state = {"calendar_id": None, "assets": {}}

        legacy_assets = self._state.pop("domains", {})
        self._state.setdefault("calendar_id", None)
        self._state.setdefault("assets", {})
        for clave, valor in legacy_assets.items():
            asset_key = f"dominio:{clave}"
            self._state["assets"].setdefault(asset_key, valor)
        return self._state

    def _save_state(self):
        if self._state is None:
            return

        with open(self.state_path, "w", encoding="utf-8") as archivo:
            json.dump(self._state, archivo, indent=2, ensure_ascii=False, sort_keys=True)

    def _calendar_id_value(self):
        if self._calendar_id is not None:
            return self._calendar_id

        state = self._load_state()
        cached_calendar_id = state.get("calendar_id")
        if cached_calendar_id:
            self._calendar_id = cached_calendar_id
            return self._calendar_id

        service = self._service_client()
        page_token = None
        while True:
            response = service.calendarList().list(pageToken=page_token).execute()
            for item in response.get("items", []):
                if item.get("summary") == self.calendar_name:
                    self._calendar_id = item["id"]
                    state["calendar_id"] = self._calendar_id
                    return self._calendar_id

            page_token = response.get("nextPageToken")
            if not page_token:
                break

        calendar = service.calendars().insert(
            body={"summary": self.calendar_name}
        ).execute()
        self._calendar_id = calendar["id"]
        state["calendar_id"] = self._calendar_id
        self.log(f"Se creó el calendario de Google: {self.calendar_name}")
        return self._calendar_id

    def _create_or_update_asset_event(self, item):
        service = self._service_client()
        calendar_id = self._calendar_id_value()
        state = self._load_state()
        asset_state = state["assets"].setdefault(item["clave"], {})

        event = None
        event_id = asset_state.get("event_id")
        if event_id:
            HttpError = self._imports()["HttpError"]
            try:
                event = service.events().get(
                    calendarId=calendar_id, eventId=event_id
                ).execute()
            except HttpError as exc:
                status_code = getattr(getattr(exc, "resp", None), "status", None)
                if status_code != 404:
                    raise
                self.log(
                    f"El evento previo de {item['nombre']} ya no existe; se recreará."
                )
                event = None

        if event is None:
            event = self._find_existing_event(service, calendar_id, item)

        body = self._build_event_body(item)
        if event is None:
            created = service.events().insert(calendarId=calendar_id, body=body).execute()
            asset_state["event_id"] = created["id"]
            asset_state["last_synced_expiration"] = item["vencimiento"]
            return "creado"

        current_expiration = event.get("start", {}).get("date")
        current_provider = self._extract_private_value(event, "provider")
        current_notes = self._extract_private_value(event, "notes")
        if (
            current_expiration == item["vencimiento"]
            and current_provider == item["proveedor"]
            and current_notes == item["notas"]
        ):
            asset_state["event_id"] = event["id"]
            asset_state["last_synced_expiration"] = item["vencimiento"]
            return "sin cambios"

        updated = service.events().update(
            calendarId=calendar_id, eventId=event["id"], body={**event, **body}
        ).execute()
        asset_state["event_id"] = updated["id"]
        asset_state["last_synced_expiration"] = item["vencimiento"]
        return "actualizado"

    def _find_existing_event(self, service, calendar_id, item):
        for property_name, property_value in self._search_properties(item):
            response = service.events().list(
                calendarId=calendar_id,
                privateExtendedProperty=f"{property_name}={property_value}",
                singleEvents=False,
                showDeleted=False,
            ).execute()
            items = response.get("items", [])
            if items:
                return items[0]
        return None

    def _search_properties(self, item):
        yield EVENT_ASSET_KEY, item["clave"]
        if item["tipo"] == "dominio":
            yield LEGACY_DOMAIN_KEY, item["nombre"]

    def _build_event_body(self, item):
        event_date = datetime.strptime(item["vencimiento"], "%Y-%m-%d").date()
        next_day = event_date + timedelta(days=1)
        summary = f"Renovación {item['tipo']}: {item['nombre']}"
        description_lines = [
            f"Tipo: {item['tipo']}",
            f"Nombre: {item['nombre']}",
            f"Proveedor: {item['proveedor']}",
            f"Origen: {item['origen']}",
            f"Último vencimiento detectado: {item['vencimiento']}",
        ]
        if item["notas"]:
            description_lines.append(f"Notas: {item['notas']}")

        private_properties = {
            EVENT_ASSET_KEY: item["clave"],
            "asset_type": item["tipo"],
            "provider": item["proveedor"],
            "notes": item["notas"],
        }
        if item["tipo"] == "dominio":
            private_properties[LEGACY_DOMAIN_KEY] = item["nombre"]

        return {
            "summary": summary,
            "description": "\n".join(description_lines),
            "start": {"date": event_date.isoformat()},
            "end": {"date": next_day.isoformat()},
            "recurrence": ["RRULE:FREQ=YEARLY"],
            "reminders": {
                "useDefault": False,
                "overrides": [
                    {"method": "popup", "minutes": 60 * 24 * 30},
                    {"method": "popup", "minutes": 60 * 24 * 15},
                    {"method": "popup", "minutes": 60 * 24 * 7},
                ],
            },
            "extendedProperties": {"private": private_properties},
        }

    @staticmethod
    def _extract_private_value(event, key):
        return event.get("extendedProperties", {}).get("private", {}).get(key, "")
