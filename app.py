import re
from datetime import datetime, timezone
import requests
import streamlit as st

st.set_page_config(page_title="Reporte NOTAM FAA (NMS) y ClickUp", layout="wide")

# Endpoints del nuevo sistema FAA NMS (NOTAM Management System)
FAA_AUTH_URL = "https://api-staging.cgifederal-aim.com/v1/auth/token"  # Cambia a producción si tus llaves son prod
FAA_NMS_BASE_URL = "https://api-staging.cgifederal-aim.com/nmsapi/v1/notams"

FAA_CLIENT_ID = st.secrets.get("FAA_CLIENT_ID", "")
FAA_CLIENT_SECRET = st.secrets.get("FAA_CLIENT_SECRET", "")
# Permite sobreescribir las URLs desde Secrets si usas entorno de Producción
FAA_TOKEN_ENDPOINT = st.secrets.get("FAA_AUTH_URL", "https://api.cgifederal-aim.com/v1/auth/token")
FAA_NOTAM_ENDPOINT = st.secrets.get("FAA_NOTAM_URL", "https://api.cgifederal-aim.com/nmsapi/v1/notams")

CLICKUP_TOKEN = st.secrets.get("CLICKUP_API_TOKEN", "")
CLICKUP_LIST_ID = st.secrets.get("CLICKUP_LIST_ID", "")


def obtener_token_oauth2_faa(client_id: str, client_secret: str) -> str:
    """Intercambia Client ID y Client Secret por un Access Token Bearer OAuth2."""
    resp = requests.post(
        FAA_TOKEN_ENDPOINT,
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Error OAuth2 FAA ({resp.status_code}): {resp.text[:200]}")
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("La respuesta de la FAA no incluyó access_token.")
    return token


def es_pista_cerrada(texto: str) -> bool:
    """Detecta CLSD RWY, RWY ... CLSD o el código Q QMRLC."""
    mayus = (texto or "").upper()
    if "CLSD RWY" in mayus or "QMRLC" in mayus:
        return True
    if re.search(r"\bRWY\b.*\bCLSD\b", mayus, re.DOTALL):
        return True
    return False


def extraer_aeropuertos(texto: str) -> set:
    """Busca códigos OACI de 4 letras (ej. KJFK, KMIA, KTEB, KAPF, SKBO)."""
    encontrados = re.findall(r"\b[KCMSELTPVRZOYU][A-Z]{3}\b", (texto or "").upper())
    ignorar = {"CLSD", "FROM", "OPEN", "LATE", "TEST", "TASK", "LIST", "TIME", "CREW", "TRIP"}
    return {codigo for codigo in encontrados if codigo not in ignorar}


def obtener_aeropuertos_clickup(token: str, list_id: str) -> list:
    url = f"https://api.clickup.com/api/v2/list/{list_id}/task"
    resp = requests.get(url, headers={"Authorization": token}, params={"archived": "false"}, timeout=15)
    resp.raise_for_status()
    tareas = resp.json().get("tasks", [])

    aeropuertos = set()
    for tarea in tareas:
        texto_completo = f"{tarea.get('name', '')} {tarea.get('description', '')}"
        aeropuertos.update(extraer_aeropuertos(texto_completo))
    return sorted(list(aeropuertos))


def extraer_datos_notam_nms(item: dict) -> dict:
    """Extrae texto, ID y fechas tanto si NMS responde en formato GeoJSON como plano."""
    props = item.get("properties", {})
    core = props.get("coreNOTAMData", {}).get("notam", {}) if "coreNOTAMData" in props else item

    notam_id = core.get("id") or core.get("number") or props.get("id") or "N/A"
    texto = core.get("text") or core.get("icaoMessage") or core.get("traditionalMessage") or ""
    inicio = core.get("effectiveStart") or core.get("issueDate") or "N/A"
    fin = core.get("effectiveEnd") or "PERM"
    return {"id": notam_id, "texto": texto, "inicio": inicio, "fin": fin}


def buscar_notams_nms(aeropuertos: list, bearer_token: str) -> tuple:
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
    }
    resultados = []
    errores = []

    for icao in aeropuertos:
        try:
            resp = requests.get(
                FAA_NOTAM_ENDPOINT,
                params={"icaoLocation": icao, "pageSize": 100},
                headers=headers,
                timeout=20,
            )
            if resp.status_code != 200:
                errores.append(f"{icao}: Error HTTP {resp.status_code} ({resp.text[:140]})")
                continue

            data = resp.json()
            # NMS devuelve lista en 'data', 'items' o 'features' (GeoJSON)
            items = data.get("data") or data.get("items") or data.get("features") or []

            for item in items:
                parsed = extraer_datos_notam_nms(item)
                resultados.append({
                    "aeropuerto": icao,
                    "id": parsed["id"],
                    "inicio": parsed["inicio"],
                    "fin": parsed["fin"],
                    "texto": parsed["texto"],
                    "marcado": es_pista_cerrada(parsed["texto"]),
                })
        except Exception as e:
            errores.append(f"{icao}: {str(e)}")

    resultados.sort(key=lambda x: (not x["marcado"], x["aeropuerto"]))
    return resultados, errores


# --- INTERFAZ EN PANTALLA ---
st.title("Reporte NOTAM FAA (NMS OAuth2) // ClickUp")
st.caption("Autentica vía OAuth2 en el sistema NMS de la FAA y resalta los NOTAM con **CLSD RWY**.")

if "texto_aeropuertos" not in st.session_state:
    st.session_state.texto_aeropuertos = "KAPF, KJFK"

col1, col2 = st.columns([3, 1])
with col1:
    entrada_aeropuertos = st.text_input(
        "Aeropuertos (códigos OACI separados por coma)",
        value=st.session_state.texto_aeropuertos,
    )
with col2:
    st.write("")
    st.write("")
    if st.button("1. Traer aeropuertos de ClickUp", use_container_width=True):
        if not CLICKUP_TOKEN or not CLICKUP_LIST_ID:
            st.error("Falta configurar CLICKUP_API_TOKEN y CLICKUP_LIST_ID en Secrets de Streamlit.")
        else:
            try:
                encontrados = obtener_aeropuertos_clickup(CLICKUP_TOKEN, CLICKUP_LIST_ID)
                if encontrados:
                    st.session_state.texto_aeropuertos = ", ".join(encontrados)
                    st.rerun()
                else:
                    st.warning("Conectado a ClickUp, pero no se encontraron códigos OACI de 4 letras.")
            except Exception as e:
                st.error(f"Error de ClickUp: {e}")

solo_marcados = st.checkbox("Mostrar solo NOTAM marcados con CLSD RWY", value=False)

if st.button("2. Generar Reporte en Pantalla", type="primary"):
    aeropuertos = list(dict.fromkeys([a.strip().upper() for a in entrada_aeropuertos.split(",") if a.strip()]))
    if not aeropuertos:
        st.warning("Escribe al menos un código de aeropuerto (ej. KAPF).")
    elif not FAA_CLIENT_ID or not FAA_CLIENT_SECRET:
        st.error("Falta configurar FAA_CLIENT_ID y FAA_CLIENT_SECRET en Secrets de Streamlit.")
    else:
        try:
            with st.spinner("Solicitando token OAuth2 a la FAA..."):
                token_faa = obtener_token_oauth2_faa(FAA_CLIENT_ID, FAA_CLIENT_SECRET)

            with st.spinner("Consultando NOTAMs en FAA NMS..."):
                notams, errores = buscar_notams_nms(aeropuertos, token_faa)

            for err in errores:
                st.error(err)

            total_marcados = sum(1 for n in notams if n["marcado"])
            hora_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Aeropuertos", len(aeropuertos))
            m2.metric("Total NOTAMs", len(notams))
            m3.metric("Alertas CLSD RWY", total_marcados)
            m4.metric("Hora del Reporte", hora_utc)

            st.divider()

            visibles = [n for n in notams if n["marcado"]] if solo_marcados else notams
            if not visibles:
                st.info("No hay NOTAMs para mostrar con el filtro actual.")

            for n in visibles:
                if n["marcado"]:
                    st.error(f"ALERTA CLSD RWY — **{n['aeropuerto']}** | NOTAM `{n['id']}` ({n['inicio']} → {n['fin']})")
                else:
                    st.markdown(f"**{n['aeropuerto']}** | NOTAM `{n['id']}` ({n['inicio']} → {n['fin']})")
                st.code(n["texto"], language=None)

        except Exception as e:
            st.error(str(e))
Paso 2: Verificar tus URLs en Secrets de Streamlit
En el portal NMS de la FAA (nms.aim.faa.gov o api.cgifederal-aim.com), te entregan dos entornos distintos: Staging (pruebas) y Producción. El código anterior apunta por defecto a Producción ([https://api.cgifederal-aim.com/](https://api.cgifederal-aim.com/)...).

Si tus llaves son del entorno Staging (pruebas) de NMS, abre ⋮ -> Settings -> Secrets en Streamlit y añade las dos líneas de URL así:
