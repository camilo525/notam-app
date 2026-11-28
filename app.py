import re
import time
from datetime import datetime, timezone
import requests
import streamlit as st

st.set_page_config(page_title="FAA NOTAM (NMS) & ClickUp Report", layout="wide")

FAA_CLIENT_ID = st.secrets.get("FAA_CLIENT_ID", "")
FAA_CLIENT_SECRET = st.secrets.get("FAA_CLIENT_SECRET", "")
FAA_TOKEN_ENDPOINT = st.secrets.get("FAA_AUTH_URL", "https://api-staging.cgifederal-aim.com/v1/auth/token")
FAA_NOTAM_ENDPOINT = st.secrets.get("FAA_NOTAM_URL", "https://api-staging.cgifederal-aim.com/nmsapi/v1/notams")

CLICKUP_TOKEN = st.secrets.get("CLICKUP_API_TOKEN", "")
CLICKUP_LIST_ID = st.secrets.get("CLICKUP_LIST_ID", "")


def get_faa_oauth2_token(client_id: str, client_secret: str) -> str:
    """Exchanges Client ID and Client Secret for an OAuth2 Bearer Access Token."""
    resp = requests.post(
        FAA_TOKEN_ENDPOINT,
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"FAA OAuth2 Error ({resp.status_code}): {resp.text[:200]}")
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError("FAA response did not include an access_token.")
    return token


def is_closed_runway(text: str) -> bool:
    """Detects CLSD RWY, RWY ... CLSD, or Q-code QMRLC."""
    upper = (text or "").upper()
    if "CLSD RWY" in upper or "QMRLC" in upper:
        return True
    if re.search(r"\bRWY\b.*\bCLSD\b", upper, re.DOTALL):
        return True
    return False


def extract_airports(text: str) -> set:
    """Finds 4-letter ICAO codes (e.g., KJFK, KMIA, KTEB, KAPF, SKBO)."""
    matches = re.findall(r"\b[KCMSELTPVRZOYU][A-Z]{3}\b", (text or "").upper())
    ignored = {"CLSD", "FROM", "OPEN", "LATE", "TEST", "TASK", "LIST", "TIME", "CREW", "TRIP"}
    return {code for code in matches if code not in ignored}


def fetch_clickup_airports(token: str, list_id: str) -> list:
    url = f"https://api.clickup.com/api/v2/list/{list_id}/task"
    resp = requests.get(url, headers={"Authorization": token}, params={"archived": "false"}, timeout=15)
    resp.raise_for_status()
    tasks = resp.json().get("tasks", [])

    airports = set()
    for task in tasks:
        full_text = f"{task.get('name', '')} {task.get('description', '')}"
        airports.update(extract_airports(full_text))
    return sorted(list(airports))


def extract_features_list(payload) -> list:
    """Safely extracts the NOTAM list regardless of the NMS JSON wrapper."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []

    # Standard NMS v1 wrapper: {"status": "Success", "data": {"geojson": [...]}}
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


def extract_nms_notam_data(item: dict) -> dict:
    """Extracts text, ID, and dates from GeoJSON/AIXM or flat NMS response."""
    props = item.get("properties") if isinstance(item.get("properties"), dict) else {}
    core_wrapper = props.get("coreNOTAMData") if isinstance(props.get("coreNOTAMData"), dict) else {}
    core = core_wrapper.get("notam") if isinstance(core_wrapper.get("notam"), dict) else (props or item)

    notam_id = core.get("id") or core.get("number") or item.get("id") or "N/A"
    text = (
        core.get("text")
        or core.get("icaoMessage")
        or core.get("traditionalMessage")
        or core.get("plainText")
        or str(core)
    )
    start = core.get("effectiveStart") or core.get("issueDate") or "N/A"
    end = core.get("effectiveEnd") or "PERM"
    return {"id": notam_id, "text": text, "start": start, "end": end}


def fetch_nms_notams(airports: list, bearer_token: str) -> tuple:
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
        "nmsResponseFormat": "GEOJSON",
    }
    results = []
    errors = []

    for idx, icao in enumerate(airports):
        # Respect FAA 1 request per second rate limit (Spike Arrest)
        if idx > 0:
            time.sleep(1.2)

        try:
            resp = requests.get(
                FAA_NOTAM_ENDPOINT,
                params={"location": icao},
                headers=headers,
                timeout=20,
            )

            # Retry once if a residual 429 rate limit occurs
            if resp.status_code == 429:
                time.sleep(1.5)
                resp = requests.get(
                    FAA_NOTAM_ENDPOINT,
                    params={"location": icao},
                    headers=headers,
                    timeout=20,
                )

            if resp.status_code != 200:
                errors.append(f"{icao}: HTTP Error {resp.status_code} ({resp.text[:160]})")
                continue

            raw_json = resp.json()
            items = extract_features_list(raw_json)

            for item in items:
                parsed = extract_nms_notam_data(item)
                results.append({
                    "airport": icao,
                    "id": parsed["id"],
                    "start": parsed["start"],
                    "end": parsed["end"],
                    "text": parsed["text"],
                    "flagged": is_closed_runway(parsed["text"]),
                })
        except Exception as e:
            errors.append(f"{icao}: {str(e)}")

    results.sort(key=lambda x: (not x["flagged"], x["airport"]))
    return results, errors


# --- ON-SCREEN INTERFACE ---
st.image("https://thrust-aviation.com/wp-content/uploads/2024/02/Logo-White-500-2-e1710003051285.png.webp", width=220)
st.title("FAA NOTAM Report (NMS OAuth2) // ClickUp")
st.caption("Authenticates via OAuth2 with the FAA NMS system and highlights **CLSD RWY** NOTAMs.")

if "airports_text" not in st.session_state:
    st.session_state.airports_text = "KAPF, KJFK"

col1, col2 = st.columns([3, 1])
with col1:
    airports_input = st.text_input(
        "Airports (comma-separated ICAO codes)",
        value=st.session_state.airports_text,
    )
with col2:
    st.write("")
    st.write("")
    if st.button("1. Import all airports from ClickUp", use_container_width=True):
        if not CLICKUP_TOKEN or not CLICKUP_LIST_ID:
            st.error("CLICKUP_API_TOKEN and CLICKUP_LIST_ID must be configured in Streamlit Secrets.")
        else:
            try:
                found = fetch_clickup_airports(CLICKUP_TOKEN, CLICKUP_LIST_ID)
                if found:
                    st.session_state.airports_text = ", ".join(found)
                    st.rerun()
                else:
                    st.warning("Connected to ClickUp, but no 4-letter ICAO codes were found.")
            except Exception as e:
                st.error(f"ClickUp Error: {e}")

only_flagged = st.checkbox("Show only NOTAMs flagged with CLSD RWY", value=False)

if st.button("2. Run report", type="primary"):
    airports = list(dict.fromkeys([a.strip().upper() for a in airports_input.split(",") if a.strip()]))
    if not airports:
        st.warning("Enter at least one airport code (e.g., KAPF).")
    elif not FAA_CLIENT_ID or not FAA_CLIENT_SECRET:
        st.error("FAA_CLIENT_ID and FAA_CLIENT_SECRET must be configured in Streamlit Secrets.")
    else:
        try:
            with st.spinner("Requesting OAuth2 token from FAA..."):
                faa_token = get_faa_oauth2_token(FAA_CLIENT_ID, FAA_CLIENT_SECRET)

            with st.spinner("Querying NOTAMs from FAA NMS (1 airport/sec)..."):
                notams, errors = fetch_nms_notams(airports, faa_token)

            for err in errors:
                st.error(err)

            total_flagged = sum(1 for n in notams if n["flagged"])
            utc_time = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Airports", len(airports))
            m2.metric("Total NOTAMs", len(notams))
            m3.metric("CLSD RWY Alerts", total_flagged)
            m4.metric("Report Time", utc_time)

            st.divider()

            visible = [n for n in notams if n["flagged"]] if only_flagged else notams
            if not visible:
                st.info("No NOTAMs to display with the current filter.")

            for n in visible:
                if n["flagged"]:
                    st.error(f"ALERT CLSD RWY — **{n['airport']}** | NOTAM `{n['id']}` ({n['start']} → {n['end']})")
                else:
                    st.markdown(f"**{n['airport']}** | NOTAM `{n['id']}` ({n['start']} → {n['end']})")
                st.code(n["text"], language=None)

        except Exception as e:
            st.error(str(e))
