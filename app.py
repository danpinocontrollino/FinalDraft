# =============================================================================
# SCRIPT BREAKDOWN (Spoglio della Sceneggiatura) - Web App Streamlit
# =============================================================================
# Questa applicazione analizza file .fdx (Final Draft) e, tramite un modello
# LLM via OpenRouter, esegue lo spoglio automatico di ogni scena estraendo:
# fabbisogno di scena, arredamento, figurazioni, mezzi di scena, costumi,
# effetti speciali e logline sintetica.
# =============================================================================

import re
import math
import io
from collections import Counter

import streamlit as st
import xml.etree.ElementTree as ET
import json
import pandas as pd
from openai import OpenAI

# ---- Configurazione pagina ----
st.set_page_config(
    page_title="Script Breakdown - Spoglio Sceneggiatura",
    page_icon="🎬",
    layout="wide",
)

# ---- Costanti ----
SYSTEM_PROMPT = (
    "Sei un Aiuto Regista italiano esperto. "
    "Leggi la scena e restituisci SOLO un oggetto JSON valido. "
    "NON includere Location o Giorno/Notte (le ho già). "
    "Usa rigorosamente e solo queste chiavi come liste di stringhe: "
    "'Fabbisogno_di_Scena' (solo oggetti manipolati dagli attori, come telefoni, armi, cibo, ecc.), "
    "'Arredamento' (elementi scenografici di sfondo), "
    "'Figurazioni' (solo comparse generiche, NON inserire i personaggi parlanti principali), "
    "'Mezzi_di_Scena' (solo veicoli: auto, jeep, moto, biciclette, furgoni, barche), "
    "'Costumi' (abiti, scarpe, occhiali, divise o SCRITTE STAMPATE SUI VESTITI menzionate nell'azione), "
    "'Effetti_Speciali' (pioggia finta, spari, sangue, fuoco). "
    "Se una categoria è vuota, restituisci []. "
    "Inoltre, scrivi una brevissima logline che riassuma l'azione principale della scena. "
    "DEVE essere lunga al massimo 7 parole. "
    "Inseriscila in una chiave stringa chiamata 'Riassunto_Scena'."
)

DEFAULT_MODEL = "google/gemini-2.0-flash-001"

# Categorie attese nello spoglio (liste di stringhe)
CATEGORIE = [
    "Fabbisogno_di_Scena",
    "Arredamento",
    "Figurazioni",
    "Mezzi_di_Scena",
    "Costumi",
    "Effetti_Speciali",
]

# Etichette leggibili per le categorie (per la visualizzazione)
ETICHETTE = {
    "Fabbisogno_di_Scena": "🎭 Fabbisogno di Scena",
    "Arredamento": "🪑 Arredamento",
    "Figurazioni": "👥 Figurazioni",
    "Mezzi_di_Scena": "🔧 Mezzi di Scena",
    "Costumi": "👗 Costumi",
    "Effetti_Speciali": "✨ Effetti Speciali",
}

# ---- Costanti di calcolo ----
RIGHE_PER_PAGINA = 55        # 1 pagina standard ≈ 55 righe
SECONDI_PER_OTTAVO = 7.5     # 1 pagina (8/8) = 60 secondi → 1/8 = 7.5 secondi
MINUTI_GIORNATA_SET = 600    # Giornata lavorativa sul set = 10 ore = 600 minuti

# Marcatori per voci fuori campo / fuori scena
_VO_OS_MARKERS = re.compile(r"\(\s*(V\.?O\.?|O\.?S\.?|F\.?C\.?)\s*\)", re.IGNORECASE)


# =============================================================================
# FUNZIONI DI CALCOLO
# =============================================================================
def _calcola_ottavi(num_righe: int) -> tuple[int, str]:
    """
    Converte un conteggio di righe in ottavi cinematografici.

    Logica:
      - 1 pagina = RIGHE_PER_PAGINA (55) righe.
      - Frazione di pagina = num_righe / 55.
      - Ottavi = frazione * 8, arrotondato all'ottavo superiore (min 1).

    Restituisce una tupla (ottavi_int, formato_stringa).
    Es: (3, "3/8"), (10, "1 2/8"), (16, "2").
    """
    if num_righe <= 0:
        return (0, "0/8")
    frazione_pagina = num_righe / RIGHE_PER_PAGINA
    ottavi = max(1, math.ceil(frazione_pagina * 8))
    pagine_intere = ottavi // 8
    resto = ottavi % 8
    if pagine_intere == 0:
        return (ottavi, f"{resto}/8")
    elif resto == 0:
        return (ottavi, str(pagine_intere))
    else:
        return (ottavi, f"{pagine_intere} {resto}/8")


def _calcola_screen_time(ottavi: int) -> str:
    """
    Calcola il minutaggio stimato (Screen Time) della scena.
    Regola d'oro: 1 pagina (8/8) = 60 secondi → 1/8 = 7.5 secondi.
    Restituisce la stringa formattata "MM:SS".
    """
    if ottavi <= 0:
        return "00:00"
    secondi_totali = round(ottavi * SECONDI_PER_OTTAVO)
    minuti = secondi_totali // 60
    secondi = secondi_totali % 60
    return f"{minuti:02d}:{secondi:02d}"


def _calcola_shooting_time(ottavi: int, pagine_giorno: int) -> str:
    """
    Calcola il tempo di ripresa stimato sul set (Shooting Time).
    - Giornata lavorativa: 600 minuti (10 ore).
    - Minuti per pagina: 600 / pagine_giorno.
    - Tempo scena: (ottavi / 8) * minuti_per_pagina.
    Restituisce la stringa formattata "Xh YYm" o "Ym".
    """
    if ottavi <= 0 or pagine_giorno <= 0:
        return "0m"
    minuti_per_pagina = MINUTI_GIORNATA_SET / pagine_giorno
    minuti_scena = (ottavi / 8) * minuti_per_pagina
    minuti_totali = round(minuti_scena)
    ore = minuti_totali // 60
    minuti_resto = minuti_totali % 60
    if ore > 0:
        return f"{ore}h {minuti_resto:02d}m"
    else:
        return f"{minuti_resto}m"


def _stima_righe_paragrafo(testo: str) -> int:
    """Stima il numero di righe occupate da un blocco di testo (≈ 60 char/riga)."""
    return max(1, math.ceil(len(testo) / 60))


# =============================================================================
# FUNZIONE 1: Parsing del file FDX
# =============================================================================
def parse_fdx(file_bytes: bytes, pagine_giorno: int = 4) -> list[dict]:
    """
    Legge un file .fdx (formato XML di Final Draft) e restituisce una lista
    di dizionari, ciascuno rappresentante una scena.

    Ogni dizionario contiene:
      - numero:            numero progressivo della scena
      - intestazione:      testo completo dell'intestazione (Scene Heading)
      - int_est:           INT / EST / INT/EST
      - location:          nome della location
      - tempo:             momento della giornata (GIORNO, NOTTE, ecc.)
      - contenuto:         blocco di testo con azioni, personaggi e dialoghi
      - ottavi / ottavi_int: lunghezza in ottavi (stringa + intero)
      - num_righe:         conteggio righe della scena
      - pagina_inizio:     pagina stimata in cui inizia la scena
      - cast:              lista ordinata dei personaggi (con Board Number)
      - num_attori:        numero di attori unici
      - voci_fuori_campo:  personaggi V.O. / O.S. / F.C. (con Board Number)
      - screen_time:       minutaggio stimato "MM:SS"
      - shooting_time:     tempo di ripresa stimato "Xh Ym"
    """
    try:
        root = ET.fromstring(file_bytes)
    except ET.ParseError as e:
        raise ValueError(f"Il file FDX non è un XML valido: {e}")

    # I paragrafi si trovano sotto <Content><Paragraph>
    paragraphs = root.findall(".//Paragraph")
    if not paragraphs:
        raise ValueError(
            "Nessun tag <Paragraph> trovato nel file. "
            "Assicurati che sia un file Final Draft (.fdx) valido."
        )

    scene_list: list[dict] = []
    current_scene: dict | None = None
    scene_counter = 0

    # Contatore globale delle righe del documento per il calcolo pagina_inizio
    totale_righe_documento = 0

    # Contatore globale delle occorrenze dei personaggi (per ranking)
    frequenza_personaggi: Counter = Counter()

    # Tipi di paragrafo da includere nel contenuto della scena
    content_types = {"Action", "Character", "Dialogue", "Parenthetical", "Transition"}

    for para in paragraphs:
        p_type = para.get("Type", "")

        # Estrai tutto il testo contenuto nei sotto-elementi <Text>
        texts = [t.text for t in para.findall(".//Text") if t.text]
        full_text = " ".join(texts).strip()

        if not full_text:
            continue

        # Stima righe occupate da questo paragrafo
        righe_paragrafo = _stima_righe_paragrafo(full_text)

        if p_type == "Scene Heading":
            # --- Nuova scena: finalizza la precedente e inizia una nuova ---
            if current_scene is not None:
                _finalizza_scena(current_scene, pagine_giorno)
                scene_list.append(current_scene)

            # Calcola la pagina di inizio PRIMA di aggiornare il contatore
            pagina_inizio = (totale_righe_documento // RIGHE_PER_PAGINA) + 1
            totale_righe_documento += righe_paragrafo

            scene_counter += 1

            # Parsing dell'intestazione (es. "INT. CUCINA - GIORNO")
            int_est, location, tempo = _parse_scene_heading(full_text)

            current_scene = {
                "numero": scene_counter,
                "intestazione": full_text,
                "int_est": int_est,
                "location": location,
                "tempo": tempo,
                "contenuto": "",
                "pagina_inizio": pagina_inizio,
                # Contatori temporanei per il calcolo ottavi
                "_righe_accumulate": 0,
                # Set temporanei per cast e voci
                "_cast_set": set(),
                "_vo_os_set": set(),
            }

        elif p_type in content_types and current_scene is not None:
            # Aggiorna il contatore globale delle righe
            totale_righe_documento += righe_paragrafo

            # Aggiungi il testo al contenuto della scena corrente
            prefix = f"[{p_type.upper()}] " if p_type in ("Character",) else ""
            current_scene["contenuto"] += f"{prefix}{full_text}\n"

            # Conta righe per calcolo ottavi (scena)
            current_scene["_righe_accumulate"] += righe_paragrafo

            # --- Estrazione Cast e V.O./O.S./F.C. ---
            if p_type == "Character":
                nome_raw = full_text.strip().upper()
                # Controlla marcatori V.O. / O.S. / F.C. nel nome personaggio
                if _VO_OS_MARKERS.search(nome_raw):
                    nome_pulito = _VO_OS_MARKERS.sub("", nome_raw).strip()
                    current_scene["_vo_os_set"].add(nome_raw)
                else:
                    nome_pulito = nome_raw
                # Aggiungi al cast (nome pulito, senza marcatori)
                if nome_pulito:
                    current_scene["_cast_set"].add(nome_pulito)
                    # Incrementa contatore globale frequenza
                    frequenza_personaggi[nome_pulito] += 1

            elif p_type == "Parenthetical":
                # Controlla anche le parentetiche per V.O./O.S.
                if _VO_OS_MARKERS.search(full_text):
                    if current_scene["_cast_set"]:
                        ultimo = list(current_scene["_cast_set"])[-1]
                        tag = _VO_OS_MARKERS.search(full_text).group(1).upper()
                        current_scene["_vo_os_set"].add(f"{ultimo} ({tag})")
        else:
            # Paragrafi fuori scena (titolo, note, ecc.): conta comunque le righe
            totale_righe_documento += righe_paragrafo

    # Salva l'ultima scena
    if current_scene is not None:
        _finalizza_scena(current_scene, pagine_giorno)
        scene_list.append(current_scene)

    if not scene_list:
        raise ValueError(
            "Nessuna scena (Scene Heading) trovata nel file FDX."
        )
    # --- NUOVO: PULIZIA SCENE "TITOLO" ---
    scene_list_pulita = []
    nuovo_numero = 1
    for s in scene_list:
        intestazione_upper = s["intestazione"].strip().upper()
        
        # Se l'intestazione è un titolo palese, la saltiamo
        is_titolo = (
            intestazione_upper in ["TITOLO", "TITOLI", "TITOLI DI TESTA", "TITOLI DI CODA", "TITLE", "TITLES"] 
            or intestazione_upper.startswith("TITOLO")
        )
        
        if is_titolo:
            continue  # Ignora questa scena e passa alla successiva
            
        # Riassegna il numero progressivo per evitare "buchi" nella numerazione
        s["numero"] = nuovo_numero
        scene_list_pulita.append(s)
        nuovo_numero += 1

    scene_list = scene_list_pulita
    
    if not scene_list:
        raise ValueError("Il file conteneva solo titoli e nessuna scena reale.")
    # -------------------------------------
    
    # =====================================================================
    # POST-PROCESSING: Ranking d'Importanza dei Personaggi (Board Number)
    # =====================================================================
    # Classifica globale: il personaggio più frequente ottiene #1
    classifica = {
        nome: rank
        for rank, (nome, _) in enumerate(
            frequenza_personaggi.most_common(), start=1
        )
    }

    # Aggiorna cast e voci_fuori_campo di ogni scena con il Board Number
    for scena in scene_list:
        scena["cast"] = [
            f"{nome} (#{classifica.get(nome, '?')})"
            for nome in scena["cast"]
        ]
        nuove_voci = []
        for voce in scena["voci_fuori_campo"]:
            # Estrai il nome base dalla voce (es. "MARCO (V.O.)" → "MARCO")
            nome_base = _VO_OS_MARKERS.sub("", voce).strip()
            board = classifica.get(nome_base, "?")
            nuove_voci.append(f"{voce} (#{board})")
        scena["voci_fuori_campo"] = nuove_voci
        # num_attori resta basato sui nomi unici (senza ID)
        scena["num_attori"] = len(scena["cast"])

    # Restituisce la lista delle scene, la classifica e le frequenze in modo pulito
    return scene_list, classifica, frequenza_personaggi


def _finalizza_scena(scena: dict, pagine_giorno: int):
    """
    Calcola i campi derivati (ottavi, screen_time, shooting_time, cast)
    e rimuove i set temporanei dalla scena.
    """
    righe = scena.pop("_righe_accumulate", 0)
    cast_set = scena.pop("_cast_set", set())
    vo_os_set = scena.pop("_vo_os_set", set())

    # Calcolo ottavi (restituisce tupla: int + stringa formattata)
    ottavi_int, ottavi_str = _calcola_ottavi(righe)

    scena["num_righe"] = righe
    scena["ottavi_int"] = ottavi_int
    scena["ottavi"] = ottavi_str
    scena["screen_time"] = _calcola_screen_time(ottavi_int)
    scena["shooting_time"] = _calcola_shooting_time(ottavi_int, pagine_giorno)
    # Cast e voci: salvati come liste ordinate (senza Board Number per ora;
    # il Board Number verrà applicato dal post-processing globale)
    scena["cast"] = sorted(cast_set)
    scena["num_attori"] = len(cast_set)
    scena["voci_fuori_campo"] = sorted(vo_os_set)


def _parse_scene_heading(heading: str) -> tuple[str, str, str]:
    """
    Separa un'intestazione di scena nei suoi componenti.
    Esempio: "INT. CUCINA - GIORNO" → ("INT", "CUCINA", "GIORNO")
    """
    int_est = ""
    location = ""
    tempo = ""

    cleaned = heading.strip()
    upper = cleaned.upper()

    # Identifica INT / EST / INT/EST
    if upper.startswith("INT/EST") or upper.startswith("INT./EST."):
        int_est = "INT/EST"
    elif upper.startswith("EST") or upper.startswith("EXT"):
        int_est = "EST"
    elif upper.startswith("INT"):
        int_est = "INT"

    # Rimuovi il prefisso INT/EST dal testo
    rest = cleaned
    for prefix in ("INT./EST.", "INT/EST.", "INT/EST", "INT.", "EST.", "EXT.", "INT", "EST", "EXT"):
        if rest.upper().startswith(prefix):
            rest = rest[len(prefix):].strip()
            break

    # Separa location e tempo tramite il trattino " - "
    if " - " in rest:
        parts = rest.split(" - ", 1)
        location = parts[0].strip()
        tempo = parts[1].strip()
    else:
        location = rest.strip()

    return int_est, location, tempo


# =============================================================================
# FUNZIONE 2: Chiamata AI tramite OpenRouter
# =============================================================================
def analizza_scena_con_ai(
    testo_scena: str,
    intestazione: str,
    api_key: str,
    model: str = DEFAULT_MODEL,
) -> dict:
    """
    Invia il testo di una scena al modello LLM via OpenRouter e restituisce
    un dizionario con le categorie dello spoglio + Riassunto_Scena.
    """
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
    )

    user_message = (
        f"INTESTAZIONE SCENA: {intestazione}\n\n"
        f"CONTENUTO SCENA:\n{testo_scena}"
    )

    try:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            temperature=0.2,
        )

        raw = response.choices[0].message.content.strip()
        raw = raw.replace("```json", "").replace("```", "").strip()

        result = json.loads(raw)

        # Assicura che tutte le categorie-lista siano presenti e normalizzate
        for cat in CATEGORIE:
            if cat not in result:
                result[cat] = []
            if isinstance(result[cat], str):
                result[cat] = [result[cat]] if result[cat] else []

        # Assicura che Riassunto_Scena sia presente come stringa
        if "Riassunto_Scena" not in result or not isinstance(result["Riassunto_Scena"], str):
            result["Riassunto_Scena"] = ""

        result = _correggi_categorizzazione(result)

        return result

    except json.JSONDecodeError:
        raise ValueError(
            f"L'AI non ha restituito un JSON valido. Risposta grezza:\n{raw}"
        )
    except Exception as e:
        raise RuntimeError(f"Errore nella chiamata API: {e}")

# =============================================================================
# FUNZIONE 6: Correttore dizionario
# =============================================================================

def _correggi_categorizzazione(risultato: dict) -> dict:
    """
    Passata finale con dizionari di parole chiave per forzare 
    gli elementi fraintesi dall'AI nella categoria corretta.
    """
    # 1. Definisci i tuoi dizionari (puoi aggiungere tutte le parole che vuoi in futuro)
    parole_costumi = {
        "maglia", "maglietta", "t-shirt", "camicia", "pantalone", "pantaloni", 
        "scarpe", "cappello", "giacca", "vestito", "felpa", "jeans", "abito", 
        "occhiali", "divisa", "uniforme", "costume", "gonna"
    }
    
    parole_mezzi = {
        "auto", "automobile", "macchina", "jeep", "furgone", "moto", 
        "motocicletta", "bicicletta", "bici", "camion", "scooter", "volante", 
        "fiat", "panda", "suv", "veicolo", "ambulanza", "volante"
    }

    # Controlliamo se nei props (Fabbisogno) o nell'arredamento ci sono intrusi
    da_controllare = ["Fabbisogno_di_Scena", "Arredamento"]
    
    for cat in da_controllare:
        elementi_rimasti = []
        for item in risultato.get(cat, []):
            item_lower = item.lower()
            
            # Usiamo le espressioni regolari per cercare la parola esatta 
            # (evita che "autobus" matchi "auto" se non vogliamo, anche se qui va bene)
            is_mezzo = any(re.search(r'\b' + p + r'\b', item_lower) for p in parole_mezzi)
            is_costume = any(re.search(r'\b' + p + r'\b', item_lower) for p in parole_costumi)

            # Caso speciale: frasi scritte sui vestiti (es. frasi tra virgolette che l'AI non capisce)
            # Se vuoi puoi anche intercettare scritte specifiche del tuo film
            if "i will follow don amos" in item_lower:
                is_costume = True

            if is_mezzo:
                risultato["Mezzi_di_Scena"].append(item)
            elif is_costume:
                risultato["Costumi"].append(item)
            else:
                elementi_rimasti.append(item) # Se non è né mezzo né costume, resta dov'era
        
        # Aggiorna la lista originale togliendo gli elementi spostati
        risultato[cat] = elementi_rimasti
    
    # Pulizia finale: rimuoviamo eventuali duplicati
    for c in CATEGORIE:
        if c in risultato:
            # Mantieni l'ordine usando un trucco con i dizionari
            risultato[c] = list(dict.fromkeys(risultato[c]))
            
    return risultato

# =============================================================================
# FUNZIONE 3: Visualizzazione dei risultati AI di una singola scena
# =============================================================================
def mostra_risultati_scena(risultato: dict):
    """
    Mostra i risultati dello spoglio AI (categorie reparti)
    usando colonne con liste puntate e una tabella riepilogativa.
    """
    # --- Logline della scena ---
    logline = risultato.get("Riassunto_Scena", "")
    if logline:
        st.caption(f"_✍️ {logline}_")

    # --- Visualizzazione a colonne con liste puntate ---
    col1, col2, col3 = st.columns(3)
    colonne = [col1, col2, col3]

    for i, cat in enumerate(CATEGORIE):
        col = colonne[i % 3]
        items = risultato.get(cat, [])
        etichetta = ETICHETTE.get(cat, cat)
        with col:
            st.markdown(f"**{etichetta}**")
            if items:
                for item in items:
                    st.markdown(f"- {item}")
            else:
                st.caption("_Nessun elemento_")

    # Tabella riepilogativa
    st.markdown("---")
    st.markdown("**📋 Riepilogo tabellare**")
    rows = []
    for cat in CATEGORIE:
        items = risultato.get(cat, [])
        etichetta = ETICHETTE.get(cat, cat).split(" ", 1)[-1]
        if items:
            for item in items:
                rows.append({"Categoria": etichetta, "Elemento": item})
        else:
            rows.append({"Categoria": etichetta, "Elemento": "—"})

    df = pd.DataFrame(rows)
    st.dataframe(df, width="stretch", hide_index=True)


# =============================================================================
# FUNZIONE 4: Generazione file .sex (Schedule Exchange per Movie Magic)
# =============================================================================
def genera_sex(scene: list[dict], risultati: list[dict], titolo: str = "Sceneggiatura") -> str:
    """
    Genera il contenuto di un file .sex (Schedule Exchange) compatibile
    con Movie Magic Scheduling.

    Il formato .sex è un file di testo strutturato con campi separati da
    tabulazione, un breakdown sheet per ogni scena.
    """
    buf = io.StringIO()

    # Intestazione del file
    buf.write("SCHEDULE EXCHANGE FILE\n")
    buf.write(f"Title: {titolo}\n")
    buf.write(f"Total Scenes: {len(scene)}\n")
    buf.write("\n")

    for idx, s in enumerate(scene):
        r = risultati[idx] if idx < len(risultati) else {}

        buf.write("BEGIN BREAKDOWN SHEET\n")
        buf.write(f"Scene Number\t{s['numero']}\n")
        buf.write(f"Page Number\t{s['pagina_inizio']}\n")
        buf.write(f"Int/Ext\t{s['int_est']}\n")
        buf.write(f"Day/Night\t{s['tempo']}\n")
        buf.write(f"Scene Name\t{s['intestazione']}\n")
        buf.write(f"Location\t{s['location']}\n")
        buf.write(f"Page Length\t{s['ottavi']}\n")
        buf.write(f"Screen Time\t{s['screen_time']}\n")
        buf.write(f"Shooting Time\t{s['shooting_time']}\n")

        # Logline
        logline = r.get("Riassunto_Scena", "")
        if logline:
            buf.write(f"Logline\t{logline}\n")

        # Cast Members con Board Number (uno per riga)
        for nome in s.get("cast", []):
            buf.write(f"Cast Member\t{nome}\n")

        # Voci fuori campo con Board Number
        for voce in s.get("voci_fuori_campo", []):
            buf.write(f"Voice Over\t{voce}\n")

        # Categorie reparti dall'AI
        mapping_sex = {
            "Fabbisogno_di_Scena": "Prop",
            "Arredamento": "Set Dressing",
            "Figurazioni": "Extra",
            "Mezzi_di_Scena": "Vehicle",
            "Costumi": "Wardrobe",
            "Effetti_Speciali": "Special Effect",
        }
        for cat, tag in mapping_sex.items():
            for item in r.get(cat, []):
                buf.write(f"{tag}\t{item}\n")

        buf.write("END BREAKDOWN SHEET\n")
        buf.write("\n")

    return buf.getvalue()


# =============================================================================
# INTERFACCIA PRINCIPALE STREAMLIT
# =============================================================================
def main():
    st.title("🎬 Script Breakdown")
    st.subheader("Spoglio Automatico della Sceneggiatura")
    st.markdown(
        "Carica un file **Final Draft (.fdx)** e l'app analizzerà ogni scena "
        "estraendo automaticamente: fabbisogno di scena, arredamento, "
        "figurazioni, mezzi di scena, costumi ed effetti speciali."
    )
    st.markdown("---")

    # ---- Sidebar: configurazione ----
    with st.sidebar:
        st.header("⚙️ Configurazione")

        # Chiave API
        api_key = ""
        if hasattr(st, "secrets") and "OPENROUTER_API_KEY" in st.secrets:
            api_key = st.secrets["OPENROUTER_API_KEY"]
            st.success("Chiave API caricata dai secrets.")
        else:
            api_key = st.text_input(
                "🔑 Chiave API OpenRouter",
                type="password",
                help="Inserisci la tua chiave API di OpenRouter. "
                     "Puoi ottenerla su https://openrouter.ai/keys",
            )

        # Selezione del modello (Campo di testo libero)
        model = st.text_input(
            "🤖 Modello LLM (OpenRouter)",
            value="",
            placeholder="es. google/gemini-2.0-flash-exp:free",
            help="Inserisci l'ID esatto del modello di OpenRouter che vuoi usare.",
        )

        st.markdown("---")

        # Ritmo di ripresa per calcolo Shooting Time
        pagine_giorno = st.slider(
            "🎥 Ritmo di ripresa (Pagine al giorno)",
            min_value=1,
            max_value=10,
            value=4,
            help=(
                "Quante pagine di sceneggiatura prevedi di girare in un giorno. "
                "Valore tipico: 3-5 per fiction TV, 1-2 per cinema d'autore, "
                "5-8 per soap/sitcom. Usato per stimare lo Shooting Time."
            ),
        )

        # Mostra calcoli derivati nella sidebar come info
        min_per_pagina = MINUTI_GIORNATA_SET / pagine_giorno
        st.caption(
            f"⏱️ Con {pagine_giorno} pag/giorno → "
            f"**{min_per_pagina:.0f} min** per pagina "
            f"({min_per_pagina / 8:.1f} min per 1/8)"
        )

        st.markdown("---")
        st.caption("Sviluppato per l'industria cinematografica italiana 🇮🇹")

    # ---- Upload del file FDX ----
    uploaded_file = st.file_uploader(
        "📂 Carica il file della sceneggiatura (.fdx)",
        type=["fdx"],
        help="Il file .fdx è il formato nativo di Final Draft.",
    )

    if uploaded_file is not None:
        st.success(f"File caricato: **{uploaded_file.name}**")

        # Parsing del file FDX (con pagine_giorno per calcolo shooting_time)
    # Parsing del file FDX (con pagine_giorno per calcolo shooting_time)
        try:
            file_bytes = uploaded_file.read()
            # Spacchettiamo i tre valori restituiti dalla funzione
            scene, classifica, frequenza = parse_fdx(file_bytes, pagine_giorno=pagine_giorno)
            st.info(f"📄 Trovate **{len(scene)}** scene nel file.")
        except ValueError as e:
            st.error(f"❌ Errore nel parsing del file: {e}")
            return

        # ---- Riepilogo rapido tempi totali ----
        totale_ottavi = sum(s["ottavi_int"] for s in scene)
        totale_screen_sec = round(totale_ottavi * SECONDI_PER_OTTAVO)
        totale_screen_min = totale_screen_sec // 60
        totale_screen_sec_r = totale_screen_sec % 60
        totale_pagine = totale_ottavi / 8
        totale_giorni = totale_pagine / pagine_giorno

        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("📄 Scene totali", len(scene))
        mc2.metric("📐 Pagine stimate", f"{totale_pagine:.1f}")
        mc3.metric("🎬 Screen Time totale", f"{totale_screen_min}:{totale_screen_sec_r:02d}")
        mc4.metric("📅 Giorni di ripresa", f"{totale_giorni:.1f}")

        # ---- Classifica Cast globale ----
        if classifica:
            with st.expander("🏆 Classifica Cast (Board Numbers)", expanded=False):
                rank_data = [
                    {"#": rank, "Personaggio": nome, "Battute": frequenza[nome]}
                    for nome, rank in sorted(classifica.items(), key=lambda x: x[1])
                ]
                st.dataframe(
                    pd.DataFrame(rank_data),
                    width="stretch",
                    hide_index=True,
                )

        # Mostra anteprima delle scene trovate
        with st.expander("👁️ Anteprima scene trovate", expanded=False):
            preview_data = []
            for s in scene:
                preview_data.append({
                    "#": s["numero"],
                    "Pag.": s["pagina_inizio"],
                    "Int/Est": s["int_est"],
                    "Location": s["location"],
                    "Tempo": s["tempo"],
                    "Ottavi": s["ottavi"],
                    "Screen Time": s["screen_time"],
                    "Shooting Time": s["shooting_time"],
                    "Attori": s["num_attori"],
                })
            st.dataframe(
                pd.DataFrame(preview_data),
                width="stretch",
                hide_index=True,
            )

        # --- NUOVO: Inizializza la memoria dell'app ---
        if "risultati_memoria" not in st.session_state:
            st.session_state.risultati_memoria = None

        # ---- Pulsante per avviare lo spoglio ----
        if st.button("🚀 Avvia Spoglio", type="primary", use_container_width=True):
            # Validazione chiave API
            if not api_key:
                st.error("⚠️ Inserisci la chiave API di OpenRouter nella barra laterale.")
                return

            # Validazione Modello
            if not model.strip():
                st.error("⚠️ Inserisci il nome del modello LLM nella barra laterale.")
                return

            st.markdown("---")
            st.subheader("📊 Risultati dello Spoglio")

            progress_bar = st.progress(0, text="Avvio analisi...")
            risultati_temporanei = []

            for i, s in enumerate(scene):
                progress_text = f"Analisi scena {i + 1}/{len(scene)}: {s['intestazione']}"
                progress_bar.progress(i / len(scene), text=progress_text)

                with st.expander(f"🎬 Scena {s['numero']}: {s['intestazione']}", expanded=(i == 0)):
                    m1, m2, m3, m4, m5, m6 = st.columns(6)
                    m1.metric("📄 Pagina", s["pagina_inizio"])
                    m2.metric("📐 Ottavi", s["ottavi"])
                    m3.metric("🎬 Screen Time", s["screen_time"])
                    m4.metric("⏱️ Shooting Time", s["shooting_time"])
                    m5.metric("🎭 Attori", s["num_attori"])
                    m6.metric("📝 Righe", s["num_righe"])

                    c1, c2 = st.columns(2)
                    with c1:
                        st.markdown("**🎭 Cast in scena:**")
                        if s["cast"]:
                            st.markdown(", ".join(s["cast"]))
                        else:
                            st.caption("_Nessun personaggio_")
                    with c2:
                        st.markdown("**🎙️ V.O. / O.S. / F.C.:**")
                        if s["voci_fuori_campo"]:
                            st.markdown(", ".join(s["voci_fuori_campo"]))
                        else:
                            st.caption("_Nessuno_")

                    st.markdown("---")

                    with st.popover("📝 Mostra testo scena"):
                        st.text(s["contenuto"] if s["contenuto"] else "Scena vuota.")

                    if not s["contenuto"].strip():
                        st.warning("Scena senza contenuto testuale, salto analisi.")
                        risultati_temporanei.append({cat: [] for cat in CATEGORIE} | {"Riassunto_Scena": ""})
                        continue

                    try:
                        with st.spinner("Analisi in corso..."):
                            risultato = analizza_scena_con_ai(
                                testo_scena=s["contenuto"],
                                intestazione=s["intestazione"],
                                api_key=api_key,
                                model=model,
                            )
                        mostra_risultati_scena(risultato)
                        risultati_temporanei.append(risultato)

                    except (ValueError, RuntimeError) as e:
                        st.error(f"❌ Errore nell'analisi della scena: {e}")
                        risultati_temporanei.append({cat: [] for cat in CATEGORIE} | {"Riassunto_Scena": ""})

            progress_bar.progress(1.0, text="✅ Spoglio completato!")
            st.balloons()
            
            # --- NUOVO: Salva i risultati nella memoria di Streamlit ---
            st.session_state.risultati_memoria = risultati_temporanei


        # =============================================================
        # SEZIONE RIEPILOGO ED ESPORTAZIONE (FUORI DAL PULSANTE)
        # =============================================================
        # Questa sezione si attiva solo se c'è qualcosa in memoria, 
        # così non scompare quando clicchi i bottoni di download!
        
        if st.session_state.risultati_memoria is not None:
            risultati_finali = st.session_state.risultati_memoria

            st.markdown("---")
            st.subheader("📊 Riepilogo Generale")

            # Conteggi per categoria
            totali = {cat: [] for cat in CATEGORIE}
            for r in risultati_finali:
                for cat in CATEGORIE:
                    totali[cat].extend(r.get(cat, []))

            cols = st.columns(len(CATEGORIE))
            for i, cat in enumerate(CATEGORIE):
                unici = sorted(set(totali[cat]))
                etichetta = ETICHETTE[cat]
                with cols[i]:
                    st.metric(label=etichetta.split(" ", 1)[-1], value=len(unici))

            # Tabella elementi unici
            with st.expander("📋 Tutti gli elementi unici (completo)", expanded=True):
                rows = []
                for cat in CATEGORIE:
                    unici = sorted(set(totali[cat]))
                    etichetta = ETICHETTE[cat].split(" ", 1)[-1]
                    for item in unici:
                        rows.append({"Categoria": etichetta, "Elemento": item})
                if rows:
                    df_finale = pd.DataFrame(rows)
                    st.dataframe(df_finale, width="stretch", hide_index=True)
                else:
                    st.info("Nessun elemento estratto.")

            # ESPORTAZIONE
            st.markdown("---")
            st.subheader("📥 Esportazione")

            mm_rows = []
            for idx, s in enumerate(scene):
                r = risultati_finali[idx] if idx < len(risultati_finali) else {}
                mm_rows.append({
                    "Scene Number": s["numero"],
                    "Page Number": s["pagina_inizio"],
                    "Int/Ext": s["int_est"],
                    "Location": s["location"],
                    "Day/Night": s["tempo"],
                    "Page Length": s["ottavi"],
                    "Screen Time": s["screen_time"],
                    "Shooting Time": s["shooting_time"],
                    "Logline": r.get("Riassunto_Scena", ""),
                    "Characters": ", ".join(s["cast"]),
                    "VO_OS": ", ".join(s["voci_fuori_campo"]),
                    "Props": ", ".join(r.get("Fabbisogno_di_Scena", [])),
                    "Set Dressing": ", ".join(r.get("Arredamento", [])),
                    "Extras": ", ".join(r.get("Figurazioni", [])),
                    "Vehicles": ", ".join(r.get("Mezzi_di_Scena", [])),
                    "Wardrobe": ", ".join(r.get("Costumi", [])),
                    "Special Effects": ", ".join(r.get("Effetti_Speciali", [])),
                })

            df_mm = pd.DataFrame(mm_rows)

            with st.expander("📊 Anteprima tabella di esportazione", expanded=False):
                st.dataframe(df_mm, width="stretch", hide_index=True)

            dl1, dl2 = st.columns(2)
            with dl1:
                csv_mm = df_mm.to_csv(index=False).encode("utf-8")
                st.download_button(
                    label="📥 Scarica CSV per Movie Magic",
                    data=csv_mm,
                    file_name="script_breakdown_movie_magic.csv",
                    mime="text/csv",
                    type="primary",
                    use_container_width=True,
                )

            with dl2:
                titolo_file = uploaded_file.name.replace(".fdx", "")
                sex_content = genera_sex(scene, risultati_finali, titolo=titolo_file)
                st.download_button(
                    label="📥 Scarica .sex (Movie Magic Schedule)",
                    data=sex_content.encode("utf-8"),
                    file_name=f"{titolo_file}_breakdown.sex",
                    mime="text/plain",
                    type="secondary",
                    use_container_width=True,
                )

# ---- Entry point ----
if __name__ == "__main__":
    main()