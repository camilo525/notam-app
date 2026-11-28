import re
from datetime import datetime, timezone
import requests
import streamlit as st

st.set_page_config(page_title="Reporte NOTAM FAA y ClickUp", layout="wide")

FAA_NOTAM_URL = "https://external-api.faa.gov/notamapi/v1/notams"

FAA_CLIENT_ID = st.secrets.get("FAA_CLIENT_ID", "")
FAA_CLIENT_SECRET = st.secrets.get("FAA_CLIENT_SECRET", "")
CLICKUP_TOKEN = st.secrets.get("CLICKUP_API_TOKEN", "")
CLICKUP_LIST_ID = st.secrets.get("CLICKUP_LIST_ID", "")


def es_pista_cerrada(texto: str) -> bool:
    """Detecta CLSD RWY, RWY ... CLSD o el código Q QMRLC."""
    mayus = (texto or "").upper()
    if "CLSD RWY" in mayus or "QMRLC" in mayus:
        return True
    if re.search(r"\bRWY\b.*\bCLSD\b", mayus, re.DOTALL):
        return True
    return False


def extraer_aeropuertos(texto: str) -> set:
    """Busca códigos OACI de 4 letras (ej. KJFK, KMIA, KTEB, SKBO)."""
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


def buscar_notams_faa(aeropuertos: list, client_id: str, client_secret: str) -> tuple:
    headers = {"client_id": client_id, "client_secret": client_secret}
    resultados = []
    errores = []

    for icao in aeropuertos:
        try:
            resp = requests.get(
                FAA_NOTAM_URL,
                params={"domesticLocation": icao, "pageSize": 100},
                headers=headers,
                timeout=20,
            )
            if resp.status_code != 200:
                errores.append(f"{icao}: Error HTTP {resp.status_code} de la FAA")
                continue

            for item in resp.json().get("items", []):
                notam = item.get("properties", {}).get("coreNOTAMData", {}).get("notam", {})
                texto = notam.get("text", "")
                resultados.append({
                    "aeropuerto": icao,
                    "id": notam.get("id") or notam.get("number") or "N/A",
                    "inicio": notam.get("effectiveStart", "N/A"),
                    "fin": notam.get("effectiveEnd", "PERM"),
                    "texto": texto,
                    "marcado": es_pista_cerrada(texto),
                })
        except Exception as e:
            errores.append(f"{icao}: {str(e)}")

    resultados.sort(key=lambda x: (not x["marcado"], x["aeropuerto"]))
    return resultados, errores


st.title("Reporte NOTAM FAA // Tablero de Vuelos ClickUp")
st.caption("Extrae aeropuertos de ClickUp y resalta en pantalla los NOTAM con **CLSD RWY**.")

if "texto_aeropuertos" not in st.session_state:
    st.session_state.texto_aeropuertos = "KJFK, KMIA"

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
                    st.warning("Conectado a ClickUp, pero no se encontraron códigos de 4 letras en las tareas.")
            except Exception as e:
                st.error(f"Error de ClickUp: {e}")

solo_marcados = st.checkbox("Mostrar solo NOTAM marcados con CLSD RWY", value=False)

if st.button("2. Generar Reporte en Pantalla", type="primary"):
    aeropuertos = list(dict.fromkeys([a.strip().upper() for a in entrada_aeropuertos.split(",") if a.strip()]))
    if not aeropuertos:
        st.warning("Escribe al menos un código de aeropuerto (ej. KJFK).")
    elif not FAA_CLIENT_ID or not FAA_CLIENT_SECRET:
        st.error("Falta configurar FAA_CLIENT_ID y FAA_CLIENT_SECRET en Secrets de Streamlit.")
    else:
        with st.spinner("Consultando base de datos NOTAM de la FAA..."):
            notams, errores = buscar_notams_faa(aeropuertos, FAA_CLIENT_ID, FAA_CLIENT_SECRET)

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
