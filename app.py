import re
import time
from datetime import datetime, timezone
import requests
import streamlit as st

st.set_page_config(page_title="Report NOTAM FAA (NMS) y ClickUp", layout="wide")

FAA_CLIENT_ID = st.secrets.get("FAA_CLIENT_ID", "")
FAA_CLIENT_SECRET = st.secrets.get("FAA_CLIENT_SECRET", "")
FAA_TOKEN_ENDPOINT = st.secrets.get("FAA_AUTH_URL", "https://api-staging.cgifederal-aim.com/v1/auth/token")
FAA_NOTAM_ENDPOINT = st.secrets.get("FAA_NOTAM_URL", "https://api-staging.cgifederal-aim.com/nmsapi/v1/notams")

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


def extraer_lista_features(payload) -> list:
    """Extrae de forma segura la lista de NOTAMs sin importar la envoltura JSON de NMS."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []

    # Envoltura estándar NMS v1: {"status": "Success", "data": {"geojson": [...]}}
    data_node = payload.get("data")
    if isinstance(data_node, dict):
        for key in ("geojson", "features", "items", "notams"):
            if isinstance(data_node.get(key), list):
                return [x for x in data_node[key] if isinstance(x, dict)]
    elif isinstance(data_node, list):
        return [x for x in data_node if isinstance(x, dict)]

    for key in ("features", "items", "geojson", "notams"):
        if isinstance(payload.get(key), list):
            return [x for x in payload[key] if isinstance(x, dict)]

    return []


def extraer_datos_notam_nms(item: dict) -> dict:
    """Extrae texto, ID y fechas desde GeoJSON/AIXM o respuesta plana de NMS."""
    props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
    core_wrapper = props.get("coreNOTAMData") if isinstance(props.get("coreNOTAMData"), dict) else {}
    core = core_wrapper.get("notam") if isinstance(core_wrapper.get("notam"), dict) else (props or item)

    notam_id = core.get("id") or core.get("number") or item.get("id") or "N/A"
    texto = (
        core.get("text")
        or core.get("icaoMessage")
        or core.get("traditionalMessage")
        or core.get("plainText")
        or str(core)
    )
    inicio = core.get("effectiveStart") or core.get("issueDate") or "N/A"
    fin = core.get("effectiveEnd") or "PERM"
    return {"id": notam_id, "texto": texto, "inicio": inicio, "fin": fin}


def buscar_notams_nms(aeropuertos: list, bearer_token: str) -> tuple:
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
        "nmsResponseFormat": "GEOJSON",
    }
    resultados = []
    errores = []

    for idx, icao in enumerate(aeropuertos):
        # Respeta el límite de 1 petición por segundo (Spike Arrest) de la FAA
        if idx > 0:
            time.sleep(1.2)

        try:
            resp = requests.get(
                FAA_NOTAM_ENDPOINT,
                params={"location": icao},
                headers=headers,
                timeout=20,
            )

            # Si hay Spike Arrest residual, espera 1.5 s y reintenta una vez
            if resp.status_code == 429:
                time.sleep(1.5)
                resp = requests.get(
                    FAA_NOTAM_ENDPOINT,
                    params={"location": icao},
                    headers=headers,
                    timeout=20,
                )

            if resp.status_code != 200:
                errores.append(f"{icao}: Error HTTP {resp.status_code} ({resp.text[:160]})")
                continue

            raw_json = resp.json()
            items = extraer_lista_features(raw_json)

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
st.image("https://thrust-aviation.com/wp-content/uploads/2024/02/Logo-White-500-2-e1710003051285.png.webp", width=220)
st.title("Report NOTAM FAA (NMS OAuth2) // ClickUp")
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
    if st.button("1. Import all airports from ClickUp", use_container_width=True):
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

            with st.spinner("Consultando NOTAMs en FAA NMS (1 aeropuerto/seg)..."):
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
