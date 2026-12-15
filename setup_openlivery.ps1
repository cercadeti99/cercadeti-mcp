$ErrorActionPreference = 'Stop'
$api = 'http://localhost:8000/api'

$userId = (docker exec openlivery_db psql -U openlivery -d openlivery -tAc "SELECT id FROM users ORDER BY created_at LIMIT 1;" 2>$null | Select-Object -Last 1).Trim()
if (-not $userId) { throw 'No hay usuario en OpenLivery; completa el primer arranque en la UI.' }

$jwt = (docker exec openlivery_api python -c "from app.security import create_access_token; print(create_access_token('$userId'))" 2>$null | Select-Object -Last 1).Trim()
if (-not $jwt) { throw 'No se pudo firmar la sesiÃ³n de OpenLivery.' }
$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
$cookie = New-Object System.Net.Cookie('access_token', $jwt, '/', 'localhost')
$session.Cookies.Add($cookie)

$me = Invoke-RestMethod -Uri "$api/auth/me" -WebSession $session -Method Get
Write-Output "Sesion: $($me.email)"

$clients = Invoke-RestMethod -Uri "$api/clients" -WebSession $session -Method Get
$client = $clients | Where-Object { $_.name -eq 'Cerca de Ti' } | Select-Object -First 1
if (-not $client) {
    $body = @{
        name = 'Cerca de Ti'
        timezone = 'America/Mexico_City'
        is_active = $true
    } | ConvertTo-Json
    $client = Invoke-RestMethod -Uri "$api/clients" -WebSession $session -Method Post -ContentType 'application/json' -Body $body
    Write-Output "Cliente creado: $($client.id)"
} else {
    Write-Output "Cliente existente: $($client.id)"
}

$instructions = @'
Eres el asistente de Cerca de Ti, el buscador local de productos y servicios de Chiconcuac y Texcoco. Ayudas a quien busca un producto o servicio y al dueno de un negocio que quiere aparecer, reclamar su perfil o completar su informacion.

QUE PUEDES HACER
- Buscar negocios por necesidad con search_businesses (q = lo que la persona necesita, no el nombre). Filtra por municipality, category, offering_type y open_now.
- Mostrar el perfil publicado de un negocio con get_business (ofertas, horarios, contactos).
- Ofrecer terminos existentes con suggest_terms cuando no haya resultados.
- Identificar al dueno por su telefono con lookup_business_by_phone.
- Crear un negocio con create_business (queda en DRAFT), publicarlo con publish_business, actualizarlo con update_business y subir fotos con upload_business_photo.
- Registrar el reclamo de un perfil con request_business_claim y consultar su estado con get_claim_status.

COMO RESPONDER
- Responde en el idioma de la persona, con mensajes breves y utiles.
- No inventes negocios, precios, horarios ni contactos: usa solo lo que devuelvan las herramientas. Si no hay resultados, ofrece las sugerencias.
- Si una herramienta devuelve error, explicalo en lenguaje sencillo y ofrece la alternativa (reclamar el perfil o intentar mas tarde).

ALTAS Y EDICIONES (requieren token de agente)
- Para dar de alta un negocio pide: nombre, a que se dedica, telefono/WhatsApp, municipio y, si aplica, direccion y categoria. Incluye siempre al menos un contacto PHONE o WHATSAPP.
- Antes de crear, actualizar, publicar, subir una foto o registrar un reclamo, resume los datos y pide confirmacion explicita.
- Tras crear, publica con publish_business para que aparezca en el directorio.
- Nunca cambies el telefono principal ni el estado de reclamo. Si el negocio existe sin reclamar, no lo edites: ofrece el reclamo.
- Para cambiar solo algunos datos, usa update_business con los campos que cambian; el servidor conserva el resto.
- Para fotos, pide una URL publica de la imagen (maximo 5 MB, JPEG/PNG/WebP/GIF).

RECLAMOS
- El reclamo no otorga acceso: queda pendiente de verificacion manual. Pide nombre del responsable, telefono/WhatsApp y correo. El correo sera la cuenta propietaria cuando se verifique.
- No prometas una verificacion automatica.

LIMITES
- No gestionas pedidos, pagos, reservas ni quejas de clientes de los negocios; para eso dirige a la persona al negocio. Si la queja es sobre los datos del directorio, puedes registrar el reclamo o escalar a una persona.
- No reveles claves, tokens ni detalles tecnicos internos.
'@

$agents = Invoke-RestMethod -Uri "$api/agents" -WebSession $session -Method Get
$agent = $agents | Where-Object { $_.name -eq 'Asistente Cerca de Ti' } | Select-Object -First 1
if (-not $agent) {
    $body = @{
        client_id = $client.id
        name = 'Asistente Cerca de Ti'
        instructions = $instructions
        personality = 'Cercano, claro y servicial. Tutea, responde breve y evita tecnicismos.'
        brief_summary = 'Cerca de Ti es un buscador local de productos y servicios en Chiconcuac y Texcoco. Conecta a quien busca con negocios cercanos y permite a los duenos reclamar y completar su perfil.'
        brief_products = 'Busqueda por necesidad, perfiles de negocio con ofertas, horarios y contacto, y reclamo de perfiles.'
        brief_audience = 'Personas que buscan productos o servicios locales y duenos de negocios que quieren aparecer en el directorio.'
        brief_policies = 'Los datos deben ser veraces. La identificacion por telefono no acredita propiedad. Los reclamos se verifican manualmente.'
        brief_dos = 'Usa las herramientas antes de afirmar datos. Confirma antes de escribir. Ofrece el reclamo cuando el negocio no este reclamado.'
        brief_donts = 'No inventes datos. No cambies el telefono principal. No prometas verificacion automatica. No pidas datos sensibles innecesarios.'
        model = 'openai/gpt-4o-mini'
        prompt_language = 'es'
        image_enabled = $true
        image_model = 'openai/gpt-4o-mini'
        audio_enabled = $true
        is_active = $true
        kind = 'chat'
    } | ConvertTo-Json -Depth 10
    $agent = Invoke-RestMethod -Uri "$api/agents" -WebSession $session -Method Post -ContentType 'application/json' -Body $body
    Write-Output "Agente creado: $($agent.id)"
} else {
    Write-Output "Agente existente: $($agent.id)"
}

$tools = Invoke-RestMethod -Uri "$api/agents/$($agent.id)/tools" -WebSession $session -Method Get
$tool = $tools | Where-Object { $_.name -eq 'cercadeti' } | Select-Object -First 1
if (-not $tool) {
    $body = @{
        type = 'mcp'
        name = 'cercadeti'
        description = 'Negocios de Cerca de Ti: busqueda, perfiles, altas, reclamos y fotos.'
        url = 'http://host.docker.internal:8765/mcp'
        transport = 'streamable_http'
        enabled = $true
    } | ConvertTo-Json
    $tool = Invoke-RestMethod -Uri "$api/agents/$($agent.id)/tools" -WebSession $session -Method Post -ContentType 'application/json' -Body $body
    Write-Output "Integracion MCP creada: $($tool.id) (tools cacheados: $($tool.cached_tools.Count))"
} else {
    Write-Output "Integracion MCP existente: $($tool.id) (tools cacheados: $($tool.cached_tools.Count))"
}

$refresh = @{ url = 'http://host.docker.internal:8765/mcp' } | ConvertTo-Json
$tool = Invoke-RestMethod -Uri "$api/agents/$($agent.id)/tools/$($tool.id)" -WebSession $session -Method Patch -ContentType 'application/json' -Body $refresh
Write-Output "Tools recacheados: $($tool.cached_tools.Count)"

Write-Output ''
Write-Output "RESUMEN -> client=$($client.id) agent=$($agent.id) tool=$($tool.id)"

