"""MCP server that wraps the Cerca de Ti API for OpenLivery agents.

Transport: Streamable HTTP (endpoint /mcp by default).
Config (environment):
  CDT_API_BASE       Base URL of the API (default https://cercadeti-api.onrender.com/api)
  CDT_AGENT_TOKEN    X-Agent-Key used for authenticated tools
  MCP_HOST           Bind host (default 0.0.0.0)
  MCP_PORT           Bind port (default 8765)
  CDT_TIMEOUT        HTTP timeout in seconds (default 40)
  CDT_ALLOW_PRIVATE_MEDIA_URLS  "true" to allow fetching images from private hosts
  MCP_AUTH_TOKEN     If set, every request except /health needs X-MCP-Token
  MCP_LOG_LEVEL      uvicorn log level (default info)
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import socket
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

API_BASE = os.environ.get("CDT_API_BASE", "https://cercadeti-api.onrender.com/api").rstrip("/")
ENV_TOKEN = os.environ.get("CDT_AGENT_TOKEN", "").strip()
MCP_HOST = os.environ.get("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.environ.get("MCP_PORT", "8765"))
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "").strip()
MCP_LOG_LEVEL = os.environ.get("MCP_LOG_LEVEL", "info").lower()
HTTP_TIMEOUT = float(os.environ.get("CDT_TIMEOUT", "40"))
MAX_IMAGE_BYTES = 5 * 1024 * 1024

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, openWorldHint=True)

mcp = FastMCP(
    name="cercadeti",
    instructions=(
        "Herramientas de Cerca de Ti (directorio local de negocios). Usa search_businesses, "
        "get_business y los catálogos para responder consultas. Usa lookup_business_by_phone "
        "para identificar al dueño por su teléfono. Para altas: create_business deja el negocio "
        "en DRAFT; luego publish_business lo publica. Antes de cualquier escritura (crear, "
        "actualizar, publicar, subir fotos, reclamar) confirma con la persona. El agente solo "
        "puede editar negocios reclamados o creados por él, nunca cambia el teléfono principal, "
        "y no puede tocar claim_status. Si falta el token de agente, las herramientas de "
        "escritura y lookup responderán con un error de credenciales."
    ),
    host=MCP_HOST,
    port=MCP_PORT,
    streamable_http_path="/mcp",
)


class ContactIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Literal["PHONE", "WHATSAPP", "EMAIL", "FACEBOOK", "INSTAGRAM", "WEBSITE"]
    value: str
    label: str | None = None
    is_primary: bool = False
    is_public: bool = True


class OfferingIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    type: Literal["PRODUCT", "SERVICE"] = "PRODUCT"
    description: str | None = None
    price_min: float | None = None
    price_max: float | None = None
    currency: str = "MXN"
    available: bool = True
    categories: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class ServiceAreaIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    municipality: str | None = None
    zone: str | None = None
    radius_km: float | None = None
    notes: str | None = None


class DataSourceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_type: Literal[
        "OWNER", "FACEBOOK", "INSTAGRAM", "WEBSITE", "GOOGLE",
        "WHATSAPP", "PUBLIC_DIRECTORY", "OTHER",
    ] = "OWNER"
    url: str | None = None
    confidence: float | None = None
    notes: str | None = None


class BusinessInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=2, max_length=200)
    slug: str | None = None
    short_description: str | None = None
    description: str | None = None
    presence_type: Literal["PHYSICAL", "SERVICE_AREA", "ONLINE"] = "PHYSICAL"
    last_verified_at: str | None = None
    address: str | None = None
    postal_code: str | None = None
    zone: str | None = Field(default=None, description="Slug de la colonia, p. ej. texcoco-centro.")
    municipality: str | None = Field(default=None, description="Slug del municipio, p. ej. chiconcuac.")
    latitude: float | None = None
    longitude: float | None = None
    categories: list[str] = Field(default_factory=list, description="Slugs de categoría.")
    tags: list[str] = Field(default_factory=list, description="Slugs de etiqueta.")
    offerings: list[OfferingIn] = Field(default_factory=list)
    contacts: list[ContactIn] = Field(default_factory=list)
    hours: dict[str, str] = Field(
        default_factory=dict,
        description='Horario por día: {"monday": "09:00-19:00", "sunday": "closed"} o {"default": "09:00-18:00"}.',
    )
    service_areas: list[ServiceAreaIn] = Field(default_factory=list)
    data_sources: list[DataSourceIn] = Field(default_factory=list)


class BusinessUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    slug: str | None = None
    short_description: str | None = None
    description: str | None = None
    presence_type: Literal["PHYSICAL", "SERVICE_AREA", "ONLINE"] | None = None
    address: str | None = None
    postal_code: str | None = None
    zone: str | None = None
    municipality: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    categories: list[str] | None = None
    tags: list[str] | None = None
    offerings: list[OfferingIn] | None = None
    contacts: list[ContactIn] | None = None
    hours: dict[str, str] | None = None
    service_areas: list[ServiceAreaIn] | None = None
    data_sources: list[DataSourceIn] | None = None


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _incoming_header(ctx: Context | None, name: str) -> str | None:
    if ctx is None:
        return None
    try:
        request = ctx.request_context.request
        if request is not None:
            return request.headers.get(name)
    except Exception:
        return None
    return None


def _token(ctx: Context | None) -> str:
    header = _incoming_header(ctx, "x-agent-key")
    if not header:
        auth = _incoming_header(ctx, "authorization") or ""
        if auth.lower().startswith("bearer "):
            header = auth[7:].strip()
    return (header or ENV_TOKEN).strip()


def _clean_params(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if not params:
        return None
    return {k: v for k, v in params.items() if v is not None and v != ""}


async def _request(
    ctx: Context | None,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: Any = None,
    auth: bool = False,
    files: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> tuple[int | None, Any]:
    token = _token(ctx)
    if auth and not token:
        return None, {
            "error": "Falta el token de agente (X-Agent-Key).",
            "hint": "Configura CDT_AGENT_TOKEN en el servidor MCP o la cabecera X-Agent-Key en OpenLivery.",
        }
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Agent-Key"] = token
    url = f"{API_BASE}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout or HTTP_TIMEOUT, follow_redirects=False) as client:
            response = await client.request(
                method, url, params=_clean_params(params), json=body, headers=headers, files=files
            )
    except httpx.HTTPError as exc:
        return None, {"error": f"Falló la petición a Cerca de Ti: {type(exc).__name__}"}
    content_type = response.headers.get("content-type", "")
    if "json" in content_type:
        try:
            payload: Any = response.json()
        except ValueError:
            payload = response.text
    else:
        payload = response.text
    return response.status_code, payload


def _failure(status: int | None, payload: Any) -> str:
    if status is None:
        return _j(payload)
    return _j({"ok": False, "http_status": status, "detail": payload})


def _sniff_image(data: bytes) -> tuple[str, str] | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png"
    if data[:4] == b"GIF8":
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def _allow_private_media() -> bool:
    return os.environ.get("CDT_ALLOW_PRIVATE_MEDIA_URLS", "").lower() in ("1", "true", "yes")


def _url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if _allow_private_media():
        return True
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            return False
    return True


async def _image_bytes(image_url: str | None, image_base64: str | None) -> tuple[bytes, str, str] | str:
    if image_url:
        if not _url_allowed(image_url):
            return "La URL de la imagen no es pública o no es http/https."
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
                response = await client.get(image_url)
                response.raise_for_status()
                data = response.content
        except httpx.HTTPError as exc:
            return f"No se pudo descargar la imagen: {type(exc).__name__}"
    elif image_base64:
        raw = image_base64.strip()
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        try:
            data = base64.b64decode(raw, validate=False)
        except Exception:
            return "image_base64 no es base64 válido."
    else:
        return "Indica image_url o image_base64."
    if len(data) > MAX_IMAGE_BYTES:
        return "La imagen supera 5 MB."
    sniffed = _sniff_image(data)
    if sniffed is None:
        return "El archivo no es una imagen JPEG, PNG, WebP o GIF."
    content_type, extension = sniffed
    return data, content_type, extension


@mcp.tool(annotations=READ)
async def search_businesses(
    q: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    radius_km: float | None = None,
    municipality: str | None = None,
    category: str | None = None,
    offering_type: Literal["PRODUCT", "SERVICE"] | None = None,
    open_now: bool | None = None,
    page: int | None = None,
    limit: int | None = None,
) -> str:
    """Busca productos, servicios y negocios por necesidad (no por nombre).

    Usa q con lo que la persona necesita ("plomero", "pastel de chocolate").
    Filtros: municipality/category por slug, offering_type, open_now, lat/lng.
    Devuelve resultados con slug, nombre, contacto y oferta coincidente.
    """
    status, payload = await _request(
        None,
        "GET",
        "/search",
        params={
            "q": q, "lat": lat, "lng": lng, "radius_km": radius_km,
            "municipality": municipality, "category": category,
            "offering_type": offering_type, "open_now": open_now,
            "page": page, "limit": limit,
        },
    )
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def suggest_terms(q: str, limit: int = 6) -> str:
    """Devuelve términos alternativos que sí existen en el catálogo."""
    status, payload = await _request(None, "GET", "/suggest", params={"q": q, "limit": limit})
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def get_business(slug: str) -> str:
    """Perfil completo de un negocio publicado (ofertas, horarios, contactos).

    Solo devuelve negocios ACTIVE. Si responde 404, el negocio no existe o
    sigue en DRAFT (no visible): publícalo o usa lookup_business_by_phone.
    """
    status, payload = await _request(None, "GET", f"/businesses/{quote(slug, safe='')}")
    if status == 404:
        return _j({"ok": False, "http_status": 404, "detail": "No existe o no está publicado (DRAFT)."})
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def list_categories(only_used: bool = True) -> str:
    """Categorías de negocio con su conteo."""
    status, payload = await _request(None, "GET", "/categories", params={"only_used": only_used})
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def list_municipalities() -> str:
    """Municipios con cobertura."""
    status, payload = await _request(None, "GET", "/municipalities")
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def list_zones() -> str:
    """Zonas o colonias disponibles."""
    status, payload = await _request(None, "GET", "/zones")
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def list_tags() -> str:
    """Etiquetas disponibles."""
    status, payload = await _request(None, "GET", "/tags")
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=READ)
async def lookup_business_by_phone(ctx: Context, phone: str) -> str:
    """Identifica negocios por teléfono/WhatsApp (con o sin +52/521).

    Requiere token de agente (businesses:read). La coincidencia identifica,
    no acredita: si el negocio está UNCLAIMED, la escritura va por reclamo.
    """
    status, payload = await _request(ctx, "GET", "/businesses/lookup", params={"phone": phone}, auth=True)
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


@mcp.tool(annotations=WRITE)
async def create_business(ctx: Context, business: dict[str, Any]) -> str:
    """Crea un negocio en DRAFT (requiere businesses:write).

    `business` es un objeto JSON con estos campos:
    - name (obligatorio), short_description, description
    - presence_type: PHYSICAL | SERVICE_AREA | ONLINE (por defecto PHYSICAL)
    - address, postal_code, zone (slug), municipality (slug), latitude, longitude
    - categories: [slug], tags: [slug]
    - contacts: [{type: PHONE|WHATSAPP|EMAIL|FACEBOOK|INSTAGRAM|WEBSITE, value, label?, is_primary?, is_public?}]
      Incluye al menos un contacto PHONE o WHATSAPP: es la identidad para recuperar el negocio y para reclamos.
    - hours: {"monday": "09:00-19:00", "sunday": "closed"} o {"default": "09:00-18:00"}
    - offerings: [{name, type: PRODUCT|SERVICE, description?, price_min?, price_max?, currency?, categories:[slug], tags:[slug]}]
    - service_areas: [{municipality?, zone?, radius_km?, notes?}]

    Ejemplo: {"name":"Taqueria El Compadre","municipality":"chiconcuac","categories":["restaurantes"],
    "contacts":[{"type":"WHATSAPP","value":"+52 55 1234 5678","is_primary":true}]}

    Tras crearlo, publica con publish_business. No asigna dueno; la propiedad se acredita con reclamo.
    """
    try:
        parsed = BusinessInput.model_validate(business)
    except ValidationError as exc:
        return _j({"ok": False, "error": "Datos del negocio invalidos.", "details": exc.errors()})
    phones = [
        c.value for c in parsed.contacts
        if c.type in ("PHONE", "WHATSAPP") and c.value
    ]
    if not phones:
        return _j({"ok": False, "error": "Incluye al menos un contacto PHONE o WHATSAPP."})
    body = parsed.model_dump(exclude_none=True)
    status, payload = await _request(ctx, "POST", "/businesses", body=body, auth=True)
    if status is not None and 200 <= status < 300:
        return _j({"ok": True, "business": payload})
    if status == 500:
        for phone in phones:
            s2, found = await _request(ctx, "GET", "/businesses/lookup", params={"phone": phone}, auth=True)
            if s2 == 200 and isinstance(found, list):
                for item in found:
                    if str(item.get("name", "")).strip().lower() == parsed.name.strip().lower():
                        return _j({
                            "ok": True,
                            "recovered_after_api_error": True,
                            "business": item,
                            "note": "El API devolvió 500 al crear (bug DRAFT/ACTIVE), pero el negocio se guardó en DRAFT. Publícalo con publish_business.",
                        })
        return _j({
            "ok": False,
            "http_status": 500,
            "error": "El API falló al crear y no se pudo recuperar por teléfono.",
            "detail": payload,
        })
    return _failure(status, payload)


def _build_update_payload(changes: dict[str, Any], profile: dict[str, Any] | None, slug: str) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if profile is not None:
        payload["name"] = changes.get("name") or profile.get("name")
        payload["presence_type"] = changes.get("presence_type") or profile.get("presence_type") or "PHYSICAL"
        payload["claim_status"] = profile.get("claim_status") or "UNCLAIMED"
        payload["slug"] = changes.get("slug") or profile.get("slug") or slug
        if profile.get("last_verified_at"):
            payload["last_verified_at"] = profile["last_verified_at"]
        if "data_sources" not in changes:
            sources = profile.get("data_sources") or []
            if sources:
                source = sources[0]
                payload["data_sources"] = [{
                    "source_type": source.get("source_type") or "OTHER",
                    "url": source.get("url"),
                    "confidence": source.get("confidence"),
                }]
    else:
        payload["name"] = changes.get("name")
        payload["presence_type"] = changes.get("presence_type") or "PHYSICAL"
        payload["claim_status"] = changes.get("claim_status") or "UNCLAIMED"
        payload["slug"] = changes.get("slug") or slug
    for key in (
        "short_description", "description", "address", "postal_code", "zone",
        "municipality", "latitude", "longitude", "categories", "tags",
        "offerings", "contacts", "hours", "service_areas", "data_sources",
    ):
        if key in changes and changes[key] is not None:
            payload[key] = changes[key]
    return payload


@mcp.tool(annotations=WRITE)
async def update_business(ctx: Context, slug: str, changes: dict[str, Any]) -> str:
    """Actualiza un negocio (requiere businesses:write).

    `changes` es un objeto JSON con solo los campos a cambiar; misma forma que
    create_business (name, short_description, description, presence_type,
    address, postal_code, zone, municipality, latitude, longitude, categories,
    tags, contacts, hours, offerings, service_areas).

    Para negocios ACTIVE el servidor lee el perfil primero; si está en DRAFT
    incluye name. Las listas enviadas (categories, tags, contacts, hours,
    offerings, service_areas) reemplazan la sección entera, así que envíalas
    completas. No puede cambiar el teléfono principal ni claim_status.
    """
    try:
        parsed = BusinessUpdate.model_validate(changes)
    except ValidationError as exc:
        return _j({"ok": False, "error": "Cambios invalidos.", "details": exc.errors()})
    changes_dict = parsed.model_dump(exclude_unset=True)
    if not changes_dict:
        return _j({"ok": False, "error": "No hay cambios que aplicar."})
    status, profile = await _request(None, "GET", f"/businesses/{quote(slug, safe='')}")
    if status == 200 and isinstance(profile, dict):
        current: dict[str, Any] | None = profile
    else:
        current = None
        if not changes_dict.get("name"):
            return _j({
                "ok": False,
                "error": "El negocio no está publicado (DRAFT) o no existe; incluye name para actualizarlo.",
                "http_status": status,
                "detail": profile,
            })
    payload = _build_update_payload(changes_dict, current, slug)
    status, result = await _request(
        ctx, "PATCH", f"/businesses/{quote(slug, safe='')}", body=payload, auth=True
    )
    if status is not None and 200 <= status < 300:
        return _j({"ok": True, "business": result})
    if status == 500 and current is None:
        return _j({
            "ok": True,
            "note": "La actualización se guardó, pero el negocio sigue en DRAFT (bug DRAFT/ACTIVE del API). Publícalo para verlo.",
            "http_status": 500,
            "detail": result,
        })
    return _failure(status, result)


@mcp.tool(annotations=WRITE)
async def publish_business(ctx: Context, business_id: int) -> str:
    """Publica un negocio en DRAFT (requiere businesses:publish).

    Solo DRAFT→ACTIVE. Un negocio SUSPENDED no se publica por aquí.
    """
    status, payload = await _request(
        ctx, "PATCH", f"/businesses/{business_id}/status", auth=True
    )
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


async def _upload_photo(ctx: Context, path: str, image_url: str | None, image_base64: str | None) -> str:
    prepared = await _image_bytes(image_url, image_base64)
    if isinstance(prepared, str):
        return _j({"ok": False, "error": prepared})
    data, content_type, extension = prepared
    status, payload = await _request(
        ctx,
        "POST",
        path,
        auth=True,
        files={"file": (f"photo{extension}", data, content_type)},
    )
    return _failure(status, payload) if status is None or status >= 400 else _j({"ok": True, "photo": payload})


@mcp.tool(annotations=WRITE)
async def upload_business_photo(
    ctx: Context,
    slug: str,
    image_url: str | None = None,
    image_base64: str | None = None,
) -> str:
    """Sube una foto de negocio (requiere media:write) desde una URL pública o base64.

    La primera foto se vuelve portada. Solo negocios reclamados o creados
    por el agente. Máximo 5 MB; JPEG, PNG, WebP o GIF.
    """
    return await _upload_photo(ctx, f"/businesses/{quote(slug, safe='')}/photos", image_url, image_base64)


@mcp.tool(annotations=WRITE)
async def upload_offering_photo(
    ctx: Context,
    offering_id: int,
    image_url: str | None = None,
    image_base64: str | None = None,
) -> str:
    """Sube una foto de producto/servicio (requiere media:write) por URL o base64.

    El offering_id sale del perfil del negocio (get_business).
    """
    return await _upload_photo(ctx, f"/offerings/{offering_id}/photos", image_url, image_base64)


@mcp.tool(annotations=WRITE)
async def request_business_claim(
    slug: str,
    contact_name: str,
    contact_value: str,
    contact_email: str,
) -> str:
    """Solicita reclamar un perfil de negocio (público, no otorga acceso).

    Queda en REQUESTED y se verifica manualmente. El correo será la cuenta
    propietaria cuando se verifique.
    """
    body = {
        "slug": slug,
        "contact_name": contact_name,
        "contact_value": contact_value,
        "contact_email": contact_email,
    }
    status, payload = await _request(None, "POST", "/claims", body=body)
    return _failure(status, payload) if status is None or status >= 400 else _j({"ok": True, "claim": payload})


@mcp.tool(annotations=READ)
async def get_claim_status(slug: str) -> str:
    """Estado de reclamo de un negocio (público)."""
    status, payload = await _request(None, "GET", f"/claims/{quote(slug, safe='')}/status")
    return _failure(status, payload) if status is None or status >= 400 else _j(payload)


class _Guard:
    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    @staticmethod
    def _header(scope: dict[str, Any], name: str) -> str | None:
        target = name.lower().encode("latin-1")
        for key, value in scope.get("headers", []):
            if key.lower() == target:
                return value.decode("latin-1")
        return None

    async def _reply(self, send: Any, status: int, body: bytes) -> None:
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            if scope.get("path") == "/health":
                await self._reply(send, 200, b'{"status":"ok"}')
                return
            if self.token:
                provided = self._header(scope, "x-mcp-token") or ""
                if not hmac.compare_digest(provided, self.token):
                    await self._reply(send, 401, b'{"error":"unauthorized"}')
                    return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    app = _Guard(mcp.streamable_http_app(), MCP_AUTH_TOKEN)
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level=MCP_LOG_LEVEL)
