# ==============================================================================
# KABELÁŘSKÝ NÁKUPNÍ DASHBOARD — app.py
# Verze: 2.0.0
# Popis: Inteligentní nákupní dashboard pro kabelářský průmysl.
#        Sleduje ceny LME kovů, čínský spot (CCMN), FX kurzy, ceny ropy (BZ=F + SMA)
#        a landed cost. Data jsou stahována živě
#        ze zdarma dostupných zdrojů bez placených API klíčů.
# Stack: Streamlit · Pandas · Plotly · BeautifulSoup4 · lxml · requests · yfinance
# ==============================================================================

# ── Standardní knihovny ────────────────────────────────────────────────────────
import base64
import hmac
import html
import json
import math
import re
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

# ── Web scraping ───────────────────────────────────────────────────────────────
import requests
from bs4 import BeautifulSoup

# ── Finanční data ──────────────────────────────────────────────────────────────
import yfinance as yf

# ── Vizualizace ────────────────────────────────────────────────────────────────
import plotly.express as px
import plotly.graph_objects as go

# ── Streamlit ─────────────────────────────────────────────────────────────────
import streamlit as st


def t(text: str, **kwargs) -> str:
    """UI text (čeština). Zachováno kvůli stávajícím voláním t()."""
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text
    return text

try:
    from helukabel_tables import (
        decode_cable_designation,
        ktg_min_drums_for_bend,
        ktg_wood_drums,
        lookup_ktg_drums,
        open_helu_section,
        render_helukabel_catalog,
        search_catalog,
    )
except ImportError:  # chybí soubor na deployi (např. nepushnutý na GitHub)
    render_helukabel_catalog = None  # type: ignore[assignment]
    ktg_min_drums_for_bend = None  # type: ignore[assignment]
    ktg_wood_drums = None  # type: ignore[assignment]
    decode_cable_designation = None  # type: ignore[assignment]
    lookup_ktg_drums = None  # type: ignore[assignment]
    open_helu_section = None  # type: ignore[assignment]
    search_catalog = None  # type: ignore[assignment]

TZ_PRAGUE = ZoneInfo("Europe/Prague")
CACHE_TTL = 3600
_YF_HIST_PERIOD = "1y"


def now_prague() -> datetime:
    """Aktuální datum a čas ve středoevropském pásmu (Praha)."""
    return datetime.now(TZ_PRAGUE)


# ==============================================================================
# KONFIGURACE STRÁNKY
# Musí být PRVNÍ Streamlit příkaz – před jakýmkoliv jiným st.*
# ==============================================================================
st.set_page_config(
    page_title="pbcable Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
    menu_items={
        "Get Help": None,
        "Report a bug": None,
        "About": "Kabelářský Nákupní Dashboard v2.0 · Živá data · Bez placených API",
    },
)

_SESSION_AUTH = "app_authenticated"
_SESSION_ROLE = "user_role"


def _load_app_key() -> str | None:
    """Načte APP_KEY ze Streamlit secrets; při chybě vrátí None."""
    try:
        key = st.secrets["APP_KEY"]
        if key is None:
            return None
        key_str = str(key).strip()
        return key_str if key_str else None
    except Exception:
        return None


def _load_supplier_key() -> str | None:
    """Načte SUPPLIER_KEY ze Streamlit secrets (přístup dodavatele)."""
    try:
        key = st.secrets["SUPPLIER_KEY"]
        if key is None:
            return None
        key_str = str(key).strip()
        return key_str if key_str else None
    except Exception:
        return None


def _key_matches(given: str, expected: str | None) -> bool:
    """Stejná délka i obsah. Heslo se nikam nezapisuje."""
    if not expected or not given:
        return False
    left = given.encode()
    right = expected.encode()
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def _authenticate_user(access_key: str) -> bool:
    """Ověří APP_KEY / SUPPLIER_KEY a nastaví relaci. Vrací True při úspěchu."""
    key = access_key.strip()
    if _key_matches(key, _load_app_key()):
        st.session_state[_SESSION_AUTH] = True
        st.session_state[_SESSION_ROLE] = "admin"
        return True
    if _key_matches(key, _load_supplier_key()):
        st.session_state[_SESSION_AUTH] = True
        st.session_state[_SESSION_ROLE] = "supplier"
        return True
    return False


def _drop_key_from_address() -> None:
    """Heslo nesmí zůstat v odkazu. Stačí, že relace už běží."""
    if "key" not in st.query_params:
        return
    try:
        del st.query_params["key"]
    except Exception:
        pass


def _logout() -> None:
    st.session_state[_SESSION_AUTH] = False
    st.session_state.pop(_SESSION_ROLE, None)
    _drop_key_from_address()
    st.rerun()


def _query_param_key() -> str | None:
    """Hodnota parametru ?key= z URL."""
    raw = st.query_params.get("key")
    if raw is None:
        return None
    if isinstance(raw, list):
        return str(raw[0]).strip() if raw else None
    return str(raw).strip()


def require_app_authentication() -> None:
    """
    Ověření přístupu: tajný klíč v URL (?key=) nebo heslo.
    Bez úspěšného ověření zastaví běh skriptu (st.stop).
    """
    app_key = _load_app_key()
    if not app_key:
        st.error(t("Přihlášení teď nejde."))
        st.stop()

    if st.session_state.get(_SESSION_AUTH):
        st.session_state.setdefault(_SESSION_ROLE, "admin")
        if "key" in st.query_params:
            _drop_key_from_address()
            st.rerun()
        return

    url_key = _query_param_key()
    if url_key and _authenticate_user(url_key):
        _drop_key_from_address()
        st.rerun()

    _left, _center, _right = st.columns([1, 1.2, 1])
    with _center:
        st.markdown(f"### {t('🔒 Přístup k dashboardu')}")
        manual_key = st.text_input(
            t("Heslo"),
            type="password",
            key="app_manual_key",
        )
        if st.button(t("Přihlásit se"), type="primary", use_container_width=True):
            if _authenticate_user(manual_key):
                _drop_key_from_address()
                st.rerun()
            else:
                st.error(t("Neplatné heslo. Přístup odepřen."))

    st.stop()


require_app_authentication()

# ==============================================================================
# CSS INJEKCE — Veškeré styly přímo v kódu
# ==============================================================================
CUSTOM_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500;600&display=swap');

*, *::before, *::after { box-sizing: border-box; }

/* ── Základ: plochá břidlice, bez září (rychlejší vykreslení) ─────────── */
.stApp {
    background: #0B0E14 !important;
    color: #E9EDF3 !important;
    font-family: 'Inter', system-ui, sans-serif !important;
}

[data-testid="stAppViewContainer"],
[data-testid="stMain"],
section[data-testid="stMain"] > div:first-child {
    background: transparent !important;
    color: #E9EDF3 !important;
    font-family: 'Inter', system-ui, sans-serif !important;
}

h1, h2, h3, h4, h5 { color: #F2F5F9 !important; }

/* Postranní kabelové čáry jsou vypnuté — na širokém monitoru jen zdržovaly kreslení. */
.stApp::before,
.stApp::after { content: none; display: none; }

/* Obsah nad dekorací + decentní vycentrování na velkých monitorech */
[data-testid="stMain"] { position: relative; z-index: 1; }
[data-testid="stMainBlockContainer"],
.block-container {
    max-width: min(1680px, 96%);
    margin: 0 auto;
    padding-top: 1.1rem !important;
    padding-bottom: 2rem !important;
}

.card-value, .card-unit, .spread-value, .dash-timestamp,
[data-testid="stMetricValue"], [data-testid="stMetricDelta"],
[data-testid="stDataFrame"] {
    font-variant-numeric: tabular-nums;
    font-feature-settings: "tnum" 1;
}

p, span, label, .stMarkdown { color: #D6DDE7; }

#MainMenu { visibility: hidden; }
header[data-testid="stHeader"] {
    visibility: hidden;
    height: 0 !important;
    min-height: 0 !important;
}
footer { visibility: hidden; }
[data-testid="stDecoration"] { display: none; }
[data-testid="stStatusWidget"] { display: none; }
.st-key-pbcable_theme_store,
.st-key-set_pbcable_log_quotes {
    height: 0 !important;
    min-height: 0 !important;
    margin: 0 !important;
    padding: 0 !important;
    overflow: hidden !important;
    border: none !important;
}

[data-testid="stSidebar"],
[data-testid="stSidebarContent"] {
    background-color: #1A1F28 !important;
    border-right: 1px solid #2C3442 !important;
}

::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #3A4454; border-radius: 4px; }

/* ── Hlavička: tmavé sklo + gradientní linka ───────────────────────────── */
.dash-header {
    background: #121721;
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px;
    padding: 12px 18px 10px;
    margin-bottom: 12px;
    position: relative;
    overflow: hidden;
}

.dash-header::before {
    content: '';
    position: absolute;
    top: 0; left: 0; right: 0;
    height: 4px;
    background: linear-gradient(90deg, #4D9FFF, #8B5CF6, #FD7E14, #34C98E);
    border-radius: 20px 20px 0 0;
}

.dash-header-content {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 16px;
}

.dash-brand {
    display: flex;
    align-items: center;
    gap: 18px;
}

.dash-logo {
    flex-shrink: 0;
    background: #FFFFFF;
    border-radius: 14px;
    padding: 7px 12px;
    display: flex;
    align-items: center;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
}

.dash-logo img {
    height: 52px;
    display: block;
}

.dash-title {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 2rem;
    font-weight: 800;
    color: #F2F5F9;
    margin: 0 0 6px 0;
}

.dash-title span {
    background: linear-gradient(120deg, #4D9FFF, #A78BFA);
    -webkit-background-clip: text;
    background-clip: text;
    color: transparent;
}

.dash-subtitle {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.72rem;
    color: #8D99AB;
    letter-spacing: 1.5px;
    text-transform: uppercase;
}

.dash-timestamp {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.75rem;
    color: #B8C2D0;
    line-height: 1.7;
}

.dash-timestamp strong { color: #F2F5F9; }

.dash-meta {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 10px;
}

.henry-chip {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 8px 14px;
    border-radius: 100px;
    text-decoration: none !important;
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 0.82rem;
    font-weight: 700;
    letter-spacing: 0.2px;
    color: #F2F5F9 !important;
    background: linear-gradient(135deg, rgba(77,159,255,0.24), rgba(139,92,246,0.18));
    border: 1px solid rgba(77, 159, 255, 0.38);
    box-shadow: 0 6px 16px -10px rgba(77, 159, 255, 0.7);
}
.henry-chip:hover {
    border-color: #4D9FFF;
    background: linear-gradient(135deg, rgba(77,159,255,0.36), rgba(139,92,246,0.28));
}

.badge {
    display: inline-flex;
    align-items: center;
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.65rem;
    font-weight: 600;
    padding: 4px 12px;
    border-radius: 100px;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.08);
}

.badge-live { background: rgba(52, 201, 142, 0.14); color: #4ADE9C; border: 1px solid rgba(52, 201, 142, 0.4); }
.badge-offline { background: rgba(240, 86, 94, 0.14); color: #F58489; border: 1px solid rgba(240, 86, 94, 0.4); }
.badge-model { background: rgba(250, 204, 21, 0.12); color: #E8C654; border: 1px solid rgba(250, 204, 21, 0.35); }

.section-header {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px 12px;
    margin: 24px 0 16px 0;
    padding-bottom: 12px;
    position: relative;
    border-bottom: 1px solid #2C3442;
}

.section-header::after {
    content: '';
    position: absolute;
    left: 0;
    bottom: -1px;
    width: 96px;
    height: 3px;
    border-radius: 3px;
    background: linear-gradient(90deg, #4D9FFF, #8B5CF6);
}

.section-title {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 1rem;
    font-weight: 700;
    color: #F2F5F9;
    text-transform: uppercase;
    letter-spacing: 1.2px;
}

.metric-card {
    position: relative;
    background: #121721;
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px;
    padding: 16px 16px 16px 20px;
    margin-bottom: 10px;
    min-height: 118px;
    box-shadow: none;
    transition: border-color 0.15s ease;
    overflow: hidden;
}

.metric-card:hover {
    border-color: rgba(255, 255, 255, 0.18);
}

.metric-card::before {
    content: '';
    position: absolute;
    top: 0; left: 0;
    width: 5px;
    height: 100%;
    border-radius: 16px 0 0 16px;
}

.card-copper::before { background: #E07A5F; }
.card-aluminum::before { background: #38BDF8; }
.card-usd::before { background: #34C98E; }
.card-eur::before { background: #4D9FFF; }
.card-cny::before { background: #F0565E; }
.card-oil::before { background: #FACC15; }
.card-plastic::before { background: #2DD4BF; }
.card-logistics::before { background: #A78BFA; }
.card-neutral::before { background: #64748B; }
.card-lead::before { background: #A78BFA; }
.card-zinc::before { background: #818CF8; }
.card-tin::before { background: #F472B6; }
.card-nickel::before { background: #22D3EE; }

.card-label {
    font-size: 0.68rem;
    font-weight: 700;
    color: #8D99AB;
    text-transform: uppercase;
    margin-bottom: 8px;
}

.card-value {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 1.45rem;
    font-weight: 700;
    color: #F7FAFD;
    margin-bottom: 6px;
}

.card-value-sm { font-size: 1.1rem; }
.card-unit {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.85rem;
    font-weight: 600;
    color: #B8C2D0;
    margin: 4px 0 8px 0;
    letter-spacing: 0.4px;
}
.card-unit-emphasis {
    font-size: 1.2rem;
    font-weight: 700;
    color: #F2F5F9;
    margin: 8px 0 12px 0;
    letter-spacing: 0.6px;
    text-transform: uppercase;
}
.card-extra {
    font-size: 0.78rem;
    font-weight: 500;
    color: #9AA6B8;
    line-height: 1.45;
    margin-top: 8px;
}
.card-extra-emphasis {
    font-size: 1rem;
    font-weight: 700;
    color: #E9EDF3;
    margin-top: 14px;
    padding-top: 10px;
    border-top: 1px solid #2C3442;
    line-height: 1.5;
}
.card-delta-row { margin-top: 6px; display: flex; gap: 6px; flex-wrap: wrap; }

.metal-cmp-wrap { overflow-x: auto; }
.metal-cmp {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.84rem;
}
.metal-cmp th,
.metal-cmp td {
    padding: 7px 8px;
    text-align: right;
    border-bottom: 1px solid #2C3442;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
}
.metal-cmp th:first-child,
.metal-cmp td:first-child {
    text-align: left;
    font-family: Inter, system-ui, sans-serif;
}
.metal-cmp th {
    font-family: Inter, system-ui, sans-serif;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.3px;
    color: #8D99AB;
}
.metal-cmp td {
    font-family: 'IBM Plex Mono', monospace;
    color: #F2F5F9;
}
.metal-cmp td:first-child { color: #9AA6B8; font-weight: 650; }
.metal-cmp-section td {
    text-align: left !important;
    font-family: Inter, system-ui, sans-serif !important;
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 1px;
    text-transform: uppercase;
    color: #8D99AB !important;
    padding-top: 12px;
}
.metal-cmp-name {
    font-family: Inter, system-ui, sans-serif;
    font-size: 1.7rem;
    font-weight: 800;
    letter-spacing: -0.03em;
    line-height: 1.1;
    margin-bottom: 6px;
}
.metal-cmp-cu { color: #fb923c; }
.metal-cmp-al { color: #d5dde8; }
.metal-cmp-hero { margin: 2px 0 12px; }
.metal-cmp-pct {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 2rem;
    font-weight: 700;
    letter-spacing: -0.03em;
    line-height: 1.1;
}
.metal-cmp-abs {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 1.15rem;
    font-weight: 700;
    color: #F2F5F9;
    margin-top: 2px;
}
.metal-cmp-kicker {
    font-size: 0.75rem;
    color: #9AA6B8;
    margin-top: 2px;
}
.metal-cmp-up { color: #4ADE9C; }
.metal-cmp-down { color: #F58489; }
.metal-cmp-flat { color: #9AA6B8; }
.metal-cmp-story {
    margin-top: 10px;
    font-size: 0.92rem;
    line-height: 1.45;
    color: #E9EDF3;
}
.metal-cmp-note {
    margin-top: 8px;
    font-size: 0.78rem;
    color: #9AA6B8;
    line-height: 1.4;
}

.metal-price-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0;
    margin-top: 8px;
    border: 1px solid #2C3442;
    border-radius: 12px;
    overflow: hidden;
    background: rgba(20, 24, 31, 0.35);
}

.metal-price-col {
    min-width: 0;
    padding: 12px 14px 14px;
}

.metal-price-col-lme {
    background: rgba(77, 159, 255, 0.05);
}

.metal-price-col-ccmn {
    border-left: 1px solid #2C3442;
    background: rgba(250, 204, 21, 0.04);
}

.metal-price-region {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 0.72rem;
    font-weight: 800;
    color: #F2F5F9;
    letter-spacing: 1.1px;
    text-transform: uppercase;
    margin-bottom: 2px;
}

.metal-price-src {
    font-size: 0.58rem;
    font-weight: 600;
    color: #8D99AB;
    text-transform: uppercase;
    letter-spacing: 0.6px;
    margin-bottom: 6px;
}

.metal-price-sub {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.68rem;
    color: #9AA6B8;
    margin-top: 4px;
}

.card-spark {
    margin-top: 8px;
    line-height: 0;
}

.card-spark svg {
    width: 100%;
    max-width: 220px;
    height: 36px;
    display: block;
}
.metric-card.fx-compact {
    padding: 8px 10px 8px 12px;
    margin-bottom: 6px;
    border-radius: 10px;
}
.metric-card.fx-compact .card-label {
    margin-bottom: 2px;
    font-size: 0.62rem;
}
.metric-card.fx-compact .card-value {
    font-size: 1.02rem;
    margin-bottom: 0;
}
.metric-card.fx-compact .card-unit {
    font-size: 0.7rem;
    margin: 1px 0 0;
}
.metric-card.fx-compact .card-spark {
    margin-top: 2px;
}
.metric-card.fx-compact .card-spark svg {
    height: 18px;
    max-width: 120px;
}

.fill-gallery {
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    gap: 10px;
    margin: 8px 0 6px;
}
.fill-gallery-card {
    background: linear-gradient(160deg, rgba(35, 42, 54, 0.95), rgba(27, 32, 41, 0.95));
    border: 1px solid #2C3442;
    border-radius: 10px;
    padding: 10px 8px 10px;
    text-align: center;
}
.fill-gallery-card svg {
    width: 56px;
    height: 56px;
    display: block;
    margin: 0 auto 6px;
}
.fill-gallery-title {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 0.88rem;
    font-weight: 700;
    color: #F2F5F9;
}
.fill-gallery-sub {
    font-size: 0.72rem;
    color: #8D99AB;
    margin: 3px 0 8px;
    line-height: 1.3;
    min-height: 2.2em;
}
.fill-card-vals {
    display: flex;
    flex-direction: column;
    gap: 4px;
}
.fill-card-row {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 6px;
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.82rem;
    font-weight: 700;
    padding: 5px 8px;
    border-radius: 6px;
    line-height: 1.3;
    text-align: left;
}
.fill-card-row > span:last-child {
    text-align: right;
}
.fill-card-ff {
    display: block;
    font-size: 0.72rem;
    font-weight: 600;
    opacity: 0.9;
    margin-top: 2px;
}
.fill-card-row.fill-min {
    background: rgba(240, 86, 94, 0.14);
    color: #F58489;
}
.fill-card-row.fill-gold {
    background: rgba(250, 204, 21, 0.14);
    color: #FACC15;
}
.fill-card-row.fill-max {
    background: rgba(52, 201, 142, 0.14);
    color: #4ADE9C;
}
.fill-chip {
    display: inline-block;
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.8rem;
    font-weight: 700;
    padding: 3px 8px;
    border-radius: 6px;
    white-space: nowrap;
}
.fill-min { color: #F58489; }
.fill-gold { color: #FACC15; }
.fill-max { color: #4ADE9C; }
.fill-legend {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 4px 0 6px;
    align-items: center;
    font-size: 0.85rem;
}
@media (max-width: 900px) {
    .fill-gallery { grid-template-columns: repeat(3, 1fr); }
}
@media (max-width: 520px) {
    .fill-gallery { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

.delta-chip {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.72rem;
    padding: 2px 8px;
    border-radius: 6px;
}

.delta-up { background: rgba(52, 201, 142, 0.14); color: #4ADE9C; }
.delta-down { background: rgba(240, 86, 94, 0.14); color: #F58489; }
.delta-flat { background: rgba(141, 153, 171, 0.14); color: #9AA6B8; }

.spread-card {
    background: linear-gradient(160deg, rgba(35, 42, 54, 0.95), rgba(27, 32, 41, 0.95));
    border: 1px solid #2C3442;
    border-radius: 14px;
    padding: 12px 14px;
    margin-bottom: 8px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 10px 22px -14px rgba(0, 0, 0, 0.4);
}

.spread-label { font-size: 0.65rem; font-weight: 700; color: #8D99AB; text-transform: uppercase; }
.spread-value { font-family: 'IBM Plex Mono', monospace; font-size: 1.2rem; font-weight: 700; color: #F7FAFD; }
.spread-details { font-family: 'IBM Plex Mono', monospace; font-size: 0.68rem; color: #9AA6B8; }

.chart-wrap {
    background: #121721;
    border: 1px solid rgba(255, 255, 255, 0.07);
    border-radius: 10px;
    padding: 12px 10px;
    margin-bottom: 12px;
}

/* ── Mobil & tablet: kompaktní rozvržení, posuvné taby ─────────────────── */
@media (max-width: 768px) {
    html, body, .stApp,
    [data-testid="stAppViewContainer"] {
        overflow-x: clip;
        max-width: 100%;
    }
    .block-container {
        padding-left: max(0.7rem, env(safe-area-inset-left)) !important;
        padding-right: max(0.7rem, env(safe-area-inset-right)) !important;
        padding-top: max(0.45rem, env(safe-area-inset-top)) !important;
        padding-bottom: max(1.6rem, env(safe-area-inset-bottom)) !important;
    }
    .dash-subtitle, .dash-cache { display: none; }
    .dash-title { font-size: 1.05rem !important; line-height: 1.2; margin: 0; }
    .dash-header {
        padding: 8px 54px 8px 38px !important;
        border-radius: 12px;
        margin-top: 20px;
        margin-bottom: 8px;
    }
    .dash-brand { gap: 8px; }
    .dash-logo { border-radius: 8px; padding: 3px 6px; }
    .dash-logo img { height: 28px !important; }
    .dash-timestamp { font-size: 0.68rem; line-height: 1.35; }
    .dash-meta { gap: 4px; }
    .st-key-theme_toggle {
        top: max(6px, env(safe-area-inset-top)) !important;
        right: max(8px, env(safe-area-inset-right)) !important;
    }
    [data-testid="stExpandSidebarButton"] {
        top: max(8px, env(safe-area-inset-top)) !important;
        left: max(8px, env(safe-area-inset-left)) !important;
        z-index: 1001;
    }
    .metal-price-col { padding: 8px 8px 10px; }
    .metal-price-src {
        white-space: normal;
        line-height: 1.35;
        font-size: 0.62rem;
    }
    [data-testid="stHorizontalBlock"]:has(.metal-price-grid) > [data-testid="stColumn"],
    [data-testid="stHorizontalBlock"]:has(.metal-cmp) > [data-testid="stColumn"] {
        flex: 1 1 100% !important;
        width: 100% !important;
        max-width: 100% !important;
    }
    .metric-card { padding: 12px 12px 12px 16px; min-height: 0; }
    .card-value { font-size: 1.2rem; overflow-wrap: anywhere; }
    .card-unit-emphasis { font-size: 1.05rem; }
    .card-extra-emphasis { font-size: 0.92rem; }
    .section-title { font-size: 0.85rem; }
    /* Dvojice karet vedle sebe. Mapa, tabulka a formulář zůstanou přes celou šířku. */
    [data-testid="stHorizontalBlock"] {
        flex-direction: row !important;
        flex-wrap: wrap !important;
        gap: 8px !important;
    }
    [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        flex: 1 1 148px !important;
        width: auto !important;
        min-width: 0 !important;
        max-width: 100% !important;
    }
    /* Dvojice polí (adresa | výsledek, formulář | cena) pod sebou na celou šířku. */
    [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"]:nth-child(2)):not(:has(> [data-testid="stColumn"]:nth-child(3))):has([data-testid="stTextInput"], [data-testid="stNumberInput"], [data-testid="stTextArea"], [data-testid="stDateInput"]) > [data-testid="stColumn"] {
        flex: 1 1 100% !important;
        width: 100% !important;
        max-width: 100% !important;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stPlotlyChart"]) > div,
    [data-testid="stHorizontalBlock"]:has([data-testid="stDataFrame"]) > div,
    [data-testid="stHorizontalBlock"]:has([data-testid="stDataEditor"]) > div,
    [data-testid="stForm"] [data-testid="stHorizontalBlock"] > div {
        flex: 1 1 100% !important;
        width: 100% !important;
        max-width: 100% !important;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stButtonGroup"]) {
        align-items: flex-end !important;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stButtonGroup"]) > div {
        flex: 0 1 auto !important;
        width: auto !important;
        max-width: 100% !important;
    }
    [data-testid="stTabs"] {
        position: relative !important;
        top: auto !important;
        z-index: auto;
        padding: 4px 6px 10px !important;
        margin-left: -0.4rem;
        margin-right: -0.4rem;
        border-radius: 14px;
    }
    [data-testid="stTabs"] button {
        font-size: 0.88rem !important;
        padding: 6px 10px !important;
        white-space: nowrap !important;
    }
    /* Lepí se jen hlavní lišta (Kovy, Měny, …), ne celý blok i s grafy */
    [data-testid="stTabs"] [data-baseweb="tab-list"] {
        position: sticky;
        top: 0;
        z-index: 50;
        overflow-x: auto !important;
        flex-wrap: nowrap !important;
        scrollbar-width: none;
        background: #171B22;
        padding: 6px 4px 8px;
        border-radius: 0 0 12px 12px;
        box-shadow: 0 10px 18px -12px rgba(0, 0, 0, 0.7);
    }
    [data-testid="stTabs"] [data-baseweb="tab-list"]::-webkit-scrollbar { display: none; }
    /* Vnořené Graf / Tabulka u kovů se nesmí lepit přes další karty */
    [data-testid="stTabs"] [data-testid="stTabs"] {
        position: relative !important;
        top: auto !important;
        z-index: 1 !important;
        margin-left: 0 !important;
        margin-right: 0 !important;
        padding: 4px 0 8px !important;
        background: transparent;
        backdrop-filter: none;
        -webkit-backdrop-filter: none;
        border: none;
        box-shadow: none;
        overflow: hidden;
    }
    [data-testid="stTabs"] [data-testid="stTabs"] [data-baseweb="tab-list"] {
        position: relative !important;
        top: auto !important;
        z-index: 1 !important;
        background: transparent;
        box-shadow: none;
        padding: 0 0 6px;
    }
    .chart-wrap {
        padding: 10px 4px;
        border-radius: 12px;
        overflow: hidden;
        isolation: isolate;
    }
    div[data-testid="stPlotlyChart"] { overflow: hidden; }
    .currency-bar { padding: 10px 12px; }
    .gps-shipment { padding: 12px 14px; }
    .gps-shipment-name { font-size: 1.08rem; }
    .gps-track-grid { grid-template-columns: 1fr; }
    .stButton > button { min-height: 44px; }
    .currency-bar-hint { display: none; }
    .dash-header-content { flex-direction: column; align-items: flex-start; }
    .dash-meta { align-items: flex-start; }
    .henry-chip { min-height: 40px; padding: 6px 10px; font-size: 0.75rem; }
    [data-testid="stMetric"] { width: 100%; min-width: 0; }
    [data-testid="stMetricValue"],
    [data-testid="stMetricLabel"] { white-space: normal !important; overflow-wrap: anywhere; }
    [data-testid="stMetricValue"] { font-size: 1.02rem !important; }
    .briefing-tile { padding: 8px 8px 8px 10px; min-width: 0; }
    .briefing-tile .bv { font-size: 0.98rem; overflow-wrap: anywhere; }
    .spread-value { font-size: 1rem; overflow-wrap: anywhere; }
    .st-key-refresh_row [data-testid="stColumn"]:last-child { display: none !important; }
    .st-key-refresh_row [data-testid="stColumn"]:first-child {
        flex: 1 1 100% !important;
        width: 100% !important;
    }
    [data-testid="stDataFrame"],
    [data-testid="stDataEditor"] {
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
        max-width: 100%;
    }
    [data-testid="stRadio"] > div { flex-wrap: wrap !important; }
    /* Sekce (Kovy, Kontejnery, …) v jednom řádku, zbytek se posune do strany. */
    [data-testid="stButtonGroup"] {
        max-width: 100%;
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
    }
    .st-key-dash_page_admin [data-testid="stButtonGroup"],
    .st-key-dash_page_supplier [data-testid="stButtonGroup"] {
        touch-action: pan-x;
        scrollbar-width: thin;
        scrollbar-color: rgba(233, 237, 243, 0.45) transparent;
        padding-bottom: 4px;
    }
    .st-key-dash_page_admin [data-testid="stButtonGroup"]::-webkit-scrollbar,
    .st-key-dash_page_supplier [data-testid="stButtonGroup"]::-webkit-scrollbar {
        display: block;
        height: 4px;
    }
    .st-key-dash_page_admin [data-testid="stButtonGroup"]::-webkit-scrollbar-thumb,
    .st-key-dash_page_supplier [data-testid="stButtonGroup"]::-webkit-scrollbar-thumb {
        background: rgba(233, 237, 243, 0.45);
        border-radius: 4px;
    }
    [data-testid="stButtonGroup"] [role="radiogroup"] {
        flex-wrap: nowrap !important;
        width: max-content;
        max-width: none !important;
    }
    [data-testid="stButtonGroup"] button {
        white-space: nowrap !important;
        flex: 0 0 auto !important;
        font-size: 0.78rem !important;
        padding: 8px 10px !important;
        min-height: 40px !important;
    }
    input, textarea, select { font-size: 16px !important; }
    [data-testid="stTextInput"] input,
    [data-testid="stNumberInput"] input,
    [data-testid="stDateInput"] input,
    [data-testid="stSelectbox"] [data-baseweb="select"] > div {
        min-height: 44px;
    }
    div[data-testid="column"] {
        padding-left: 0 !important;
        padding-right: 0 !important;
    }
}

.gps-shipment {
    background: linear-gradient(160deg, rgba(35, 42, 54, 0.95), rgba(27, 32, 41, 0.95));
    border: 1px solid #2C3442;
    border-left: 3px solid #4D9FFF;
    border-radius: 14px;
    padding: 10px 14px 12px;
    margin: 2px 0 8px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 10px 22px -14px rgba(0, 0, 0, 0.4);
}
.gps-shipment.jagich { border-left-color: #34C98E; }
.gps-shipment-name {
    font-family: 'Inter', system-ui, sans-serif;
    font-weight: 700;
    font-size: 1.02rem;
    color: #F2F5F9;
    letter-spacing: 0.2px;
}
.gps-shipment-meta {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.72rem;
    color: #9AA6B8;
    margin-top: 4px;
    line-height: 1.45;
}
.gps-track-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 10px;
    margin: 8px 0 4px;
}
.gps-track-grid .spread-card {
    margin-bottom: 0;
    min-width: 0;
}

.info-box {
    background: rgba(77, 159, 255, 0.08);
    border: 1px solid rgba(77, 159, 255, 0.28);
    border-left: 4px solid #4D9FFF;
    border-radius: 10px;
    padding: 10px 14px;
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.78rem;
    color: #C9D3E0;
    line-height: 1.55;
    margin: 8px 0;
}

.info-box strong { color: #E9EDF3; }

.warning-box {
    background: rgba(250, 204, 21, 0.09);
    border: 1px solid rgba(250, 204, 21, 0.35);
    border-left: 4px solid #FACC15;
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 0.78rem;
    color: #E8C654;
}

.error-box {
    background: rgba(240, 86, 94, 0.10);
    border: 1px solid rgba(240, 86, 94, 0.32);
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 0.75rem;
    color: #F58489;
    text-align: center;
}

.success-box {
    background: rgba(52, 201, 142, 0.12);
    border: 1px solid rgba(52, 201, 142, 0.45);
    border-left: 4px solid #34C98E;
    border-radius: 10px;
    padding: 12px 14px;
    font-size: 0.85rem;
    color: #4ADE9C;
    font-weight: 600;
    line-height: 1.55;
    margin: 8px 0;
}

.success-box strong { color: #7FEBC0; }
.warning-box strong { color: #F5DA7A; }

.briefing-grid {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: 8px;
    margin: 4px 0 10px 0;
}
@media (max-width: 1100px) {
    .briefing-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 640px) {
    .briefing-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.briefing-tile {
    background: rgba(30, 36, 46, 0.92);
    border: 1px solid #2C3442;
    border-radius: 12px;
    padding: 10px 12px;
    border-left: 3px solid #3D4859;
}
.briefing-tile.ok { border-left-color: #34C98E; }
.briefing-tile.warn { border-left-color: #FACC15; }
.briefing-tile.bad { border-left-color: #F0565E; }
.briefing-tile .bl {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 0.62rem;
    font-weight: 700;
    letter-spacing: 0.7px;
    text-transform: uppercase;
    color: #8D99AB;
}
.briefing-tile .bv {
    font-family: 'Inter', system-ui, sans-serif;
    font-size: 1.12rem;
    font-weight: 700;
    color: #E9EDF3;
    margin-top: 2px;
    line-height: 1.2;
}
.briefing-tile .bs {
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.68rem;
    color: #8D99AB;
    margin-top: 4px;
}

.data-table-wrap {
    background: rgba(30, 36, 46, 0.92);
    border: 1px solid #2C3442;
    border-radius: 16px;
    padding: 16px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 12px 26px -16px rgba(0, 0, 0, 0.4);
}

.data-table-wrap table { width: 100%; border-collapse: collapse; }
.data-table-wrap th { color: #F2F5F9; border-bottom: 2px solid #3D4859; padding: 8px 12px; }
.data-table-wrap td { color: #C9D3E0; border-bottom: 1px solid #262D39; padding: 9px 12px; }
.data-table-wrap tr:hover td { background: #232A36; }
.nakup-fit { overflow-x: hidden; padding: 8px 10px; }
.nakup-fit table { table-layout: fixed; width: 100%; }
.nakup-fit th, .nakup-fit td {
    padding: 7px 6px;
    font-size: 0.82rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.nakup-fit th.num, .nakup-fit td.num {
    text-align: right;
    font-family: 'IBM Plex Mono', ui-monospace, monospace;
    font-variant-numeric: tabular-nums;
}
.nakup-kicker {
    font-family: Inter, system-ui, sans-serif;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #8D99AB;
    margin: 2px 0 8px;
}
.st-key-nav_groups {
    background: rgba(18, 23, 33, 0.72);
    border: 1px solid #2C3442;
    border-radius: 16px;
    padding: 8px 12px 4px;
    margin: 2px 0 14px;
}
[class*="st-key-nav_row_"] {
    margin-bottom: 2px;
}
[class*="st-key-nav_row_"][data-testid="stVerticalBlock"],
[class*="st-key-nav_row_"] [data-testid="stVerticalBlock"] {
    flex-direction: row !important;
    flex-wrap: wrap !important;
    align-items: center !important;
    gap: 8px !important;
}
[class*="st-key-nav_row_"] [data-testid="stElementContainer"] {
    width: auto !important;
    flex: 0 0 auto !important;
}
[class*="st-key-nav_row_"] .nakup-kicker {
    margin: 0 6px 0 0;
    min-width: 4.4rem;
}
[class*="st-key-nav_row_"] .stButton > button,
[class*="st-key-nav_row_"] button[kind="primary"],
[class*="st-key-nav_row_"] button[data-testid="baseButton-primary"] {
    width: auto !important;
    min-height: 34px !important;
    padding: 0.28rem 0.9rem !important;
    border-radius: 999px !important;
    box-shadow: none !important;
    white-space: nowrap !important;
}
.st-key-landed_transport_ccy,
.st-key-landed_inland_eur_ccy {
    margin-top: 1.55rem;
}
@media (max-width: 720px) {
    [data-testid="stNumberInput"] input,
    [data-testid="stTextInput"] input,
    [data-testid="stDateInput"] input,
    [data-testid="stSelectbox"] div[data-baseweb="select"] {
        font-size: 16px !important;
    }
    .st-key-nav_groups [data-testid="stHorizontalBlock"] {
        flex-direction: column !important;
    }
    .st-key-nav_groups [data-testid="stHorizontalBlock"] > div {
        width: 100% !important;
        flex: 1 1 100% !important;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stNumberInput"]) {
        flex-direction: column !important;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stNumberInput"]) > div {
        width: 100% !important;
        flex: 1 1 100% !important;
        min-width: 0 !important;
    }
}
.nakup-fit tfoot td {
    font-weight: 700;
    border-top: 2px solid #3D4859;
    border-bottom: none;
}
@media (max-width: 760px) {
    .nakup-fit { overflow-x: auto; }
    .nakup-fit table { min-width: 760px; }
}

.section-divider {
    height: 1px;
    background: linear-gradient(90deg, transparent, #3A4454 20%, #3A4454 80%, transparent);
    margin: 24px 0;
}

.dash-footer {
    text-align: center;
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.68rem;
    color: #8D99AB;
    padding: 20px 0;
    border-top: 1px solid #2C3442;
    margin-top: 32px;
}

button[kind="primary"],
button[data-testid="baseButton-primary"] {
    background: linear-gradient(135deg, #2E7CE8, #4D9FFF) !important;
    color: #FFFFFF !important;
    border: none !important;
    font-weight: 700 !important;
    border-radius: 10px !important;
    box-shadow: 0 6px 16px -6px rgba(77, 159, 255, 0.5) !important;
}

button[kind="secondary"],
.stButton > button {
    background: rgba(35, 42, 54, 0.9) !important;
    border: 1.5px solid #3A4454 !important;
    color: #7DB8FF !important;
    font-weight: 600 !important;
    border-radius: 10px !important;
    transition: background 0.15s ease, border-color 0.15s ease !important;
}

button[kind="secondary"]:hover { background: rgba(77, 159, 255, 0.12) !important; border-color: #4D9FFF !important; }

[data-testid="stExpander"] {
    background: rgba(30, 36, 46, 0.9) !important;
    border: 1px solid #2C3442 !important;
    border-radius: 14px !important;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 10px 22px -14px rgba(0, 0, 0, 0.35) !important;
}

[data-testid="stTabs"] {
    background: rgba(28, 33, 43, 0.85);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    padding: 10px 20px 20px 20px;
    border-radius: 18px;
    border: 1px solid #2C3442;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 18px 38px -20px rgba(0, 0, 0, 0.5);
}
[data-testid="stTabs"] button {
    font-family: 'Inter', system-ui, sans-serif !important;
    font-weight: 700 !important;
    font-size: 1.05rem !important;
    border-radius: 10px 10px 0 0 !important;
}
[data-testid="stTabs"] button:hover { background: rgba(77, 159, 255, 0.08) !important; }
[data-testid="stTabs"] [data-baseweb="tab-highlight"] {
    background: linear-gradient(90deg, #4D9FFF, #8B5CF6) !important;
    height: 3px !important;
    border-radius: 3px !important;
}
[data-testid="stTabs"] [data-baseweb="tab-border"] { background: #2C3442 !important; }
[data-testid="stTabs"] [data-testid="stTabs"] {
    position: relative !important;
    top: auto !important;
    z-index: 1;
}

details summary {
    font-family: 'Inter', system-ui, sans-serif !important;
    font-weight: 700 !important;
    color: #F2F5F9 !important;
}

[data-testid="stNumberInput"] input,
[data-testid="stDateInput"] input,
[data-testid="stTextInput"] input {
    background: #171C24 !important;
    border: 1.5px solid #323B4A !important;
    border-radius: 10px !important;
    color: #E9EDF3 !important;
    font-family: 'IBM Plex Mono', monospace !important;
}

[data-testid="stSelectbox"] > div > div {
    background: #171C24 !important;
    border: 1.5px solid #323B4A !important;
    border-radius: 10px !important;
    color: #E9EDF3 !important;
}

[data-baseweb="popover"] [data-baseweb="menu"],
[data-baseweb="popover"] ul {
    background: #1E242E !important;
    color: #E9EDF3 !important;
}

[data-testid="stDataFrame"] {
    border: 1px solid #2C3442 !important;
    border-radius: 14px !important;
}

[data-testid="stRadio"] label {
    background: rgba(35, 42, 54, 0.9) !important;
    border: 1.5px solid #3A4454 !important;
    border-radius: 100px !important;
    color: #C9D3E0 !important;
    font-weight: 600 !important;
    padding: 4px 14px !important;
    transition: border-color 0.15s ease, background 0.15s ease !important;
}

[data-testid="stRadio"] label[data-checked="true"],
[data-testid="stRadio"] div[aria-checked="true"] label {
    border-color: #4D9FFF !important;
    color: #FFFFFF !important;
    background: linear-gradient(135deg, #2E7CE8, #4D9FFF) !important;
    box-shadow: 0 4px 12px -4px rgba(77, 159, 255, 0.45) !important;
}

[data-testid="stSegmentedControl"] {
    background: #1A1F28 !important;
    border: 1px solid #2C3442 !important;
    border-radius: 12px !important;
}

.currency-bar {
    background: rgba(28, 33, 43, 0.88);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    border: 1px solid #2C3442;
    border-radius: 16px;
    padding: 14px 18px;
    margin-bottom: 16px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25), 0 14px 30px -18px rgba(0, 0, 0, 0.45);
}

.currency-bar-label {
    font-weight: 700;
    color: #F2F5F9;
    text-transform: uppercase;
}

.currency-bar-hint { color: #8D99AB; }

[data-testid="stMetricLabel"] { color: #8D99AB !important; font-weight: 700 !important; }
[data-testid="stMetricValue"] { color: #F7FAFD !important; font-weight: 700 !important; }

.stProgress > div > div > div > div {
    background: linear-gradient(90deg, #4D9FFF, #34C98E) !important;
}
.stProgress > div > div > div { background-color: #262D39 !important; }

[data-testid="stHorizontalBlock"] { gap: 0.65rem !important; }
div[data-testid="column"] {
    padding-left: 6px !important;
    padding-right: 6px !important;
    margin-bottom: 8px !important;
}

.health-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 2px 0 14px;
}
.health-pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    max-width: 100%;
    padding: 5px 10px 5px 8px;
    border-radius: 999px;
    border: 1px solid #2C3442;
    background: rgba(30, 36, 46, 0.9);
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.72rem;
    line-height: 1.35;
}
.health-orb {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    flex: 0 0 auto;
}
.health-ok .health-orb { background: #34C98E; box-shadow: 0 0 0 3px rgba(52, 201, 142, 0.22); }
.health-warn .health-orb { background: #F5C451; box-shadow: 0 0 0 3px rgba(245, 196, 81, 0.22); }
.health-bad .health-orb { background: #F0565E; box-shadow: 0 0 0 3px rgba(240, 86, 94, 0.24); }
.health-pill .health-name { font-weight: 700; color: #F2F5F9; }
.health-pill .health-meta { color: #9AA6B8; }
.route-banner-title { color: #F7FAFD; }
.route-banner-sub { color: #8D99AB; }

.st-key-theme_toggle {
    position: fixed;
    top: 8px;
    right: 116px;
    z-index: 1000;
    width: 46px !important;
    margin: 0 !important;
}
.st-key-theme_toggle button {
    width: 46px !important;
    height: 46px !important;
    min-width: 46px !important;
    min-height: 46px !important;
    border-radius: 50% !important;
    padding: 0 !important;
    font-size: 1.35rem !important;
    line-height: 1 !important;
}

</style>
"""

# Světlý režim se připojí jen když je zapnutý. Tmavý zůstává výchozí CSS výše.
LIGHT_CSS = """
.stApp {
    background:
        radial-gradient(1100px 520px at 88% -8%, rgba(77,159,255,0.10), transparent 60%),
        linear-gradient(180deg, #E6EBF2 0%, #DCE3EC 100%) !important;
    color: #121820 !important;
}
.stApp::before, .stApp::after { content: none; display: none; }
[data-testid="stAppViewContainer"],
[data-testid="stMain"],
section[data-testid="stMain"] > div:first-child {
    color: #1C2430 !important;
}
h1, h2, h3, h4, h5 { color: #17202A !important; }
p, span, label, .stMarkdown { color: #243140; }
.dash-header {
    background: rgba(255, 255, 255, 0.94);
    border-color: rgba(77, 159, 255, 0.2);
    box-shadow: 0 10px 28px -18px rgba(20, 32, 48, 0.28);
}
.dash-title { color: #17202A; }
.dash-subtitle, .dash-timestamp, .currency-bar-hint { color: #5C6B7C; }
.dash-timestamp strong, .currency-bar-label, .section-title { color: #17202A; }
.henry-chip { color: #14324F !important; }
.section-header, .dash-footer { border-color: #E1E6EE; }
.dash-footer { color: #5C6B7C; border-top-color: #E1E6EE; }
.metric-card, .fill-gallery-card, .gps-shipment, .briefing-tile, .chart-wrap, .data-table-wrap, .currency-bar {
    background: #FFFFFF;
    border-color: #E1E6EE;
    box-shadow: 0 10px 24px -18px rgba(20, 32, 48, 0.28);
}
.metric-card:hover { border-color: #C9D4E2; }
.card-label, .card-extra, .metal-price-src, .metal-price-sub, .fill-gallery-sub,
.briefing-tile .bl, .briefing-tile .bs, .gps-shipment-meta { color: #5C6B7C; }
.card-value, .card-unit-emphasis, .card-extra-emphasis, .metal-price-region,
.fill-gallery-title, .briefing-tile .bv, .gps-shipment-name { color: #142033; }
.card-unit { color: #3E4C5C; }
.card-extra-emphasis, .metal-price-grid, .metal-price-col-ccmn { border-color: #E1E6EE; }
.metal-price-grid { background: #F7F9FC; }
.metal-cmp th, .metal-cmp td { border-bottom-color: #E1E6EE; }
.metal-cmp th, .metal-cmp td:first-child, .metal-cmp-note, .metal-cmp-kicker { color: #5C6B7C; }
.metal-cmp td, .metal-cmp-abs, .metal-cmp-story { color: #142033; }
.metal-cmp-cu { color: #c2410c; }
.metal-cmp-al { color: #334155; }
.metal-cmp-up { color: #0E7A48; }
.metal-cmp-down { color: #9B1C1C; }
.metal-cmp-flat { color: #5C6B7C; }
.info-box { color: #243140; }
.info-box strong { color: #142033; }
.nakup-kicker { color: #5C6B7E; }
.st-key-nav_groups {
    background: #F4F7FB;
    border-color: #E1E6EE;
}
.success-box { color: #0E7A48; }
.success-box strong { color: #0E7A48; }
.warning-box { color: #7A4E00; }
.warning-box strong { color: #5C3A00; }
.error-box { color: #9B1C1C; }
.data-table-wrap th { color: #17202A; border-bottom-color: #E1E6EE; }
.data-table-wrap td { color: #243140; border-bottom-color: #EEF1F5; }
.data-table-wrap tr:hover td { background: #F4F7FB; }
.nakup-fit tfoot td { border-top-color: #E1E6EE; }
.section-divider {
    background: linear-gradient(90deg, transparent, #D5DCE6 20%, #D5DCE6 80%, transparent);
}
.health-pill { background: #FFFFFF; border-color: #E1E6EE; }
.health-pill .health-name { color: #142033; }
.health-pill .health-meta { color: #5C6B7C; }
button[kind="secondary"],
.stButton > button {
    background: #FFFFFF !important;
    color: #1D4F91 !important;
    border-color: #C5D0DE !important;
}
[data-testid="stExpander"] {
    background: #FFFFFF !important;
    border-color: #E1E6EE !important;
}
details summary { color: #142033 !important; }
[data-testid="stNumberInput"] input,
[data-testid="stDateInput"] input,
[data-testid="stTextInput"] input,
[data-testid="stTextArea"] textarea,
[data-baseweb="input"] input,
[data-baseweb="textarea"] textarea {
    background: #FFFFFF !important;
    background-color: #FFFFFF !important;
    color: #142033 !important;
    -webkit-text-fill-color: #142033 !important;
    border-color: #C5D0DE !important;
}
[data-baseweb="input"],
[data-baseweb="base-input"] {
    background-color: #FFFFFF !important;
}
[data-testid="stSelectbox"] > div > div,
[data-baseweb="select"] > div {
    background: #FFFFFF !important;
    background-color: #FFFFFF !important;
    color: #142033 !important;
    border-color: #C5D0DE !important;
}
[data-baseweb="popover"] [data-baseweb="menu"],
[data-baseweb="popover"] ul {
    background: #FFFFFF !important;
    color: #142033 !important;
}
[data-testid="stMetricLabel"],
[data-testid="stMetricLabel"] * { color: #2C3848 !important; }
[data-testid="stMetricValue"],
[data-testid="stMetricValue"] * { color: #101820 !important; }
[data-testid="stCaptionContainer"],
[data-testid="stCaptionContainer"] p,
[data-testid="stCaptionContainer"] span { color: #2A3544 !important; }
.route-banner-title { color: #121820 !important; }
.route-banner-sub { color: #3E4C5E !important; }
[data-testid="stWidgetLabel"] p,
[data-testid="stWidgetLabel"] span { color: #1A2330 !important; }
.st-key-theme_toggle button {
    background: #FFFFFF !important;
    color: #1A2330 !important;
    border-color: #8FA0B5 !important;
}
[data-testid="stRadio"] label {
    background: #FFFFFF !important;
    color: #1C2430 !important;
    border-color: #C5D0DE !important;
}
[data-testid="stButtonGroup"] button {
    background: #FFFFFF !important;
    color: #1C2430 !important;
    border-color: #D5DCE6 !important;
}
[data-testid="stButtonGroup"] button[aria-checked="true"] {
    background: linear-gradient(135deg, #2E7CE8, #4D9FFF) !important;
    color: #FFFFFF !important;
    border-color: #4D9FFF !important;
}
.stProgress > div > div > div { background-color: #E6EBF2 !important; }
[data-testid="stSidebar"],
[data-testid="stSidebarContent"] {
    background-color: #F7F8FA !important;
    border-right-color: #E1E6EE !important;
}
.stMarkdown [style*="#F7FAFD"],
.stMarkdown [style*="#F2F5F9"],
.stMarkdown [style*="#E9EDF3"],
.stMarkdown [style*="#D6DDE7"],
.stMarkdown [style*="#C9D3E0"] { color: #1C2430 !important; }
.stMarkdown [style*="#8D99AB"],
.stMarkdown [style*="#9AA6B8"],
.stMarkdown [style*="#B8C2D0"] { color: #5C6B7C !important; }
@media (max-width: 768px) {
    .st-key-dash_page_admin [data-testid="stButtonGroup"],
    .st-key-dash_page_supplier [data-testid="stButtonGroup"] {
        scrollbar-color: rgba(18, 24, 32, 0.4) transparent;
    }
    .st-key-dash_page_admin [data-testid="stButtonGroup"]::-webkit-scrollbar-thumb,
    .st-key-dash_page_supplier [data-testid="stButtonGroup"]::-webkit-scrollbar-thumb {
        background: rgba(18, 24, 32, 0.4);
    }
}
"""


def _render_app_branding() -> None:
    """Globální CSS (až po ověření přístupu). Logo je součástí dash-headeru."""
    css = CUSTOM_CSS
    if st.session_state.get("ui_theme") == "light":
        css = css.replace("</style>", LIGHT_CSS + "\n</style>")
    st.markdown(css, unsafe_allow_html=True)


@st.cache_data
def _logo_data_uri() -> str | None:
    """logo.png jako base64 data-URI pro vložení do HTML záhlaví."""
    try:
        raw = Path("logo.png").read_bytes()
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


def _henry_telegram_link() -> tuple[str, str]:
    """Odkaz z hlavičky: skupina (secret HENRY_TELEGRAM_URL), jinak 1:1 bot."""
    try:
        full = st.secrets.get("HENRY_TELEGRAM_URL")
        if full:
            return str(full).strip(), "Henry · skupina"
        name = st.secrets.get("HENRY_BOT_USERNAME")
        if name:
            return (
                "https://t.me/" + str(name).strip().lstrip("@"),
                "Henry · Telegram",
            )
    except Exception:
        pass
    return "https://t.me/pbcable_henry_bot", "Henry · Telegram"


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  POMOCNÉ FUNKCE UI
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

def _unsafe_html(fragment: str) -> None:
    """HTML přes markdown bez odsazení — jinak Streamlit ukáže kód místo karet."""
    cleaned = "\n".join(line.lstrip() for line in (fragment or "").splitlines()).strip()
    if cleaned:
        st.markdown(cleaned, unsafe_allow_html=True)


def badge_html(is_live: bool, source: str = "", model: bool = False) -> str:
    """Vrátí HTML pro status badge (LIVE / OFFLINE / MODEL)."""
    if model:
        return f'<span class="badge badge-model">◆ MODEL{" · " + source if source else ""}</span>'
    if is_live:
        return f'<span class="badge badge-live">LIVE{" · " + source if source else ""}</span>'
    return '<span class="badge badge-offline">OFFLINE</span>'


def _health_html(items: list[tuple[str, str, str]]) -> str:
    """Řádek kuliček: ok zelená, warn oranžová, bad červená."""
    parts: list[str] = []
    for level, label, detail in items:
        if level not in ("ok", "warn", "bad"):
            level = "warn"
        parts.append(
            f'<span class="health-pill health-{level}">'
            f'<span class="health-orb"></span>'
            f'<span class="health-name">{html.escape(label)}</span>'
            f'<span class="health-meta">{html.escape(detail)}</span>'
            f"</span>"
        )
    return f'<div class="health-row">{"".join(parts)}</div>'


def _health_row(items: list[tuple[str, str, str]]) -> None:
    _unsafe_html(_health_html(items))


def _bday_age(day) -> int | None:
    """Obchodní dny od data do dneška. 0 = dnes nebo v budoucnu."""
    if day is None:
        return None
    today = now_prague().date()
    if day >= today:
        return 0
    return int(len(pd.bdate_range(day + timedelta(days=1), today)))


def _iso_age_days(iso: str | None) -> int | None:
    try:
        day = datetime.strptime(str(iso)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return (now_prague().date() - day).days


def _wm_health(metal_key: str, label: str, wm_data: dict | None) -> tuple[str, str, str]:
    info = (wm_data or {}).get(metal_key)
    if not isinstance(info, dict) or info.get("price") is None:
        return ("bad", label, "nenačteno")
    try:
        day = datetime.strptime(str(info.get("asof") or ""), "%Y-%m-%d").date()
    except ValueError:
        day = None
    shown = str(info.get("asof_cs") or "bez data")
    detail = f"{format_num(info.get('price'), 0)} USD · {shown}"
    age = _bday_age(day)
    if age is None or age > 1:
        return ("warn", label, detail)
    return ("ok", label, detail)


def _china_health() -> tuple[str, str, str]:
    copper = fetch_ccmn_spot("copper")
    aluminum = fetch_ccmn_spot("aluminum")
    stale = _robot_stale_bdays()
    last = _robot_last_run()
    when = pd.Timestamp(last).strftime("%d.%m.") if last else ""
    bits: list[str] = []
    bits.append(f"Cu {format_num(copper['price'], 0)}" if copper else "Cu chybí")
    bits.append(f"Al {format_num(aluminum['price'], 0)}" if aluminum else "Al chybí")
    if when:
        bits.append(f"robot {when}")
    detail = " · ".join(bits)
    if not copper or not aluminum:
        return ("bad", "Čína", detail)
    if stale is None or stale > _ROBOT_STALE_BDAYS:
        return ("warn", "Čína", detail)
    return ("ok", "Čína", detail)


def _cnb_health(cnb: dict | None, need: tuple[str, ...] = ("USD", "EUR", "CNY")) -> tuple[str, str, str]:
    if not cnb:
        return ("bad", "ČNB", "lístek se nenačetl")
    missing = [code for code in need if code not in cnb]
    date_s = str(cnb.get("_date") or "bez data")
    if missing:
        return ("bad", "ČNB", "chybí " + ", ".join(missing))
    got = _parse_cnb_date(date_s)
    expected = _expected_cnb_date()
    if got and expected and got < expected:
        return ("warn", "ČNB", date_s)
    return ("ok", "ČNB", date_s)


def _oil_leg_health(oil: dict | None, key: str, label: str) -> tuple[str, str, str]:
    leg = (oil or {}).get(key) or {}
    price = leg.get("price")
    stale = _robot_stale_bdays()
    last = _robot_last_run()
    when = pd.Timestamp(last).strftime("%d.%m.") if last else ""
    if price is None:
        return ("bad", label, "nenačteno")
    detail = f"{float(price):.2f} USD"
    if when:
        detail += f" · robot {when}"
    if stale is None or stale > _ROBOT_STALE_BDAYS:
        return ("warn", label, detail)
    return ("ok", label, detail)


def _fx_chart_health() -> tuple[str, str, str]:
    hist = _yf_history("EURCZK=X")
    stale = _robot_stale_bdays()
    last = _robot_last_run()
    when = pd.Timestamp(last).strftime("%d.%m.") if last else ""
    if hist is None or hist.empty:
        return ("bad", "Grafy", "historie chybí")
    detail = "tvar z robota"
    if when:
        detail += f" · {when}"
    if stale is None or stale > _ROBOT_STALE_BDAYS:
        return ("warn", "Grafy", detail)
    return ("ok", "Grafy", detail)


def _diesel_health(diesel: dict | None, typed: float | None = None) -> tuple[str, str, str]:
    if not diesel:
        shown = typed if typed is not None else _DIESEL_BASE_CZK
        return ("bad", "Nafta", f"nenačteno, počítám z {format_num(shown, 2)} Kč/l")
    age = _iso_age_days(diesel.get("date"))
    nice = str(diesel.get("date") or "")
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", nice)
    if match:
        nice = f"{int(match.group(3))}. {int(match.group(2))}."
    detail = f"{format_num(diesel['czk'], 2)} Kč/l"
    if nice:
        detail += f" · {nice}"
    if diesel.get("stations"):
        detail += f" · {diesel['stations']} stanic"
    if typed is not None and abs(float(typed) - float(diesel["czk"])) >= 0.05:
        detail += f" · ručně {format_num(typed, 2)}"
        return ("warn", "Nafta", detail)
    if diesel.get("source") == "kurzy":
        detail += " · Kurzy.cz"
        return ("warn", "Nafta", detail)
    if age is None or age > 1:
        return ("warn", "Nafta", detail)
    return ("ok", "Nafta", detail)


def section_header(icon: str, title: str, *badges_html: str) -> None:
    """Vykreslí záhlaví sekce s ikonkou, titulkem a libovolnými odznaky."""
    badges_str = " &nbsp; ".join(badges_html)
    st.markdown(
        f"""
        <div class="section-header">
            <span class="section-icon">{icon}</span>
            <span class="section-title">{title}</span>
            {badges_str}
        </div>
        """,
        unsafe_allow_html=True,
    )


def format_num(value, decimals: int = 2, prefix: str = "", suffix: str = "") -> str:
    """Formátuje číslo na řetězec s mezerou jako oddělovačem tisíců."""
    if value is None:
        return "N/A"
    try:
        formatted = f"{float(value):,.{decimals}f}".replace(",", " ")
        return f"{prefix}{formatted}{suffix}"
    except (ValueError, TypeError):
        return "N/A"


def delta_chip(delta_val, suffix: str = "") -> str:
    """Vrátí HTML chip pro změnu hodnoty (▲ zelená / ▼ červená / — šedá)."""
    if delta_val is None:
        return '<span class="delta-chip delta-flat">— N/A</span>'
    try:
        d = float(delta_val)
        if d > 0:
            return f'<span class="delta-chip delta-up">▲ +{format_num(d, 2)}{suffix}</span>'
        elif d < 0:
            return f'<span class="delta-chip delta-down">▼ {format_num(d, 2)}{suffix}</span>'
        else:
            return f'<span class="delta-chip delta-flat">— 0.00{suffix}</span>'
    except (ValueError, TypeError):
        return '<span class="delta-chip delta-flat">— N/A</span>'


def metric_card(
    label: str,
    value: str,
    unit: str,
    delta=None,
    delta_suffix: str = "",
    card_class: str = "card-neutral",
    extra: str = None,
    value_size: str = "",
    emphasis: bool = False,
    delta_html: str | None = None,
    sparkline_html: str | None = None,
) -> str:
    """Sestaví HTML pro metrickou kartu a vrátí jako řetězec."""
    if delta_html is not None:
        delta_row = f'<div class="card-delta-row">{delta_html}</div>'
    elif delta is not None:
        delta_row = f'<div class="card-delta-row">{delta_chip(delta, delta_suffix)}</div>'
    else:
        delta_row = ""
    extra_cls = "card-extra card-extra-emphasis" if emphasis else "card-extra"
    unit_cls = "card-unit card-unit-emphasis" if emphasis else "card-unit"
    extra_row = (
        f'<span class="{extra_cls}" style="display:block;margin-top:8px;">{extra}</span>'
        if extra else ""
    )
    spark_row = f'<div class="card-spark">{sparkline_html}</div>' if sparkline_html else ""
    size_cls = " card-value-sm" if value_size == "sm" else ""
    return (
        f'<div class="metric-card {card_class}">'
        f'<div class="card-label">{label}</div>'
        f'<div class="card-value{size_cls}">{value}</div>'
        f'<div class="{unit_cls}">{unit}</div>'
        f"{delta_row}{spark_row}{extra_row}"
        f"</div>"
    )


def error_card(label: str, card_class: str = "card-neutral", msg: str = "Data momentálně nedostupná") -> str:
    """Vrátí metrickou kartu s chybovým hlášením."""
    return f"""
    <div class="metric-card {card_class}">
        <div class="card-label">{label}</div>
        <div class="error-box" style="margin-top:10px;">{msg}</div>
    </div>
    """


def _show_plotly(fig: go.Figure | None, *, toolbar: bool = False) -> None:
    """Vykreslí Plotly graf v chart-wrap kontejneru (bez modebaru — mobil-friendly)."""
    if fig is None:
        return
    _ensure_plot_separators(fig)
    st.markdown('<div class="chart-wrap">', unsafe_allow_html=True)
    st.plotly_chart(
        fig,
        use_container_width=True,
        config={
            "displayModeBar": toolbar,
            "displaylogo": False,
            "responsive": True,
            "scrollZoom": False,
        },
    )
    st.markdown("</div>", unsafe_allow_html=True)


_LME_METAL_CARDS: list[tuple[str, str, str, str]] = [
    ("copper", "Měď (Cu)", "card-copper", "copper_stock"),
    ("aluminum", "Hliník (Al)", "card-aluminum", "aluminum_stock"),
]

_CCMN_SPREAD_METALS = [("copper", "Měď"), ("aluminum", "Hliník")]

_CNB_METRIC_CARDS = [
    ("USD", "USD/CZK", "Americký dolar", "card-usd"),
    ("EUR", "EUR/CZK", "Euro", "card-eur"),
    ("CNY", "CNY/CZK", "Čínský jüan", "card-cny"),
]


# Období pro procentní změny na kartách kovů (label chipu, počet dní)
_METAL_TREND_PERIODS: list[tuple[str, int]] = [("7D", 7), ("1M", 30), ("3M", 90)]


def _wm_trend_pct(metal_key: str, days: int) -> float | None:
    """% změna LME Cash za posledních N dní (z historie Westmetall)."""
    try:
        df = fetch_westmetall_history(WM_HISTORY_URLS[metal_key])
        if df is None or df.empty:
            return None
        df = df.dropna(subset=["Close"]).sort_values("Date")
        last_date = df["Date"].iloc[-1]
        last = float(df["Close"].iloc[-1])
        past = df[df["Date"] <= last_date - pd.Timedelta(days=days)]
        if past.empty:
            return None
        ref = float(past["Close"].iloc[-1])
        if ref == 0:
            return None
        return (last / ref - 1.0) * 100.0
    except Exception:
        return None


def _trend_chip(label: str, pct: float | None) -> str:
    """Chip „7D ▲ +1.2 %“ — zelený růst, červený pokles, šedý beze změny."""
    if pct is None:
        return f'<span class="delta-chip delta-flat">{label} — N/A</span>'
    if pct > 0.05:
        return f'<span class="delta-chip delta-up">{label} ▲ +{format_num(pct, 1)} %</span>'
    if pct < -0.05:
        return f'<span class="delta-chip delta-down">{label} ▼ {format_num(pct, 1)} %</span>'
    return f'<span class="delta-chip delta-flat">{label} — 0.0 %</span>'


def _metal_trend_chips(metal_key: str) -> str:
    """HTML chipy procentních změn (7D / 1M / 3M) pro kartu kovu."""
    return "".join(
        _trend_chip(lbl, _wm_trend_pct(metal_key, days))
        for lbl, days in _METAL_TREND_PERIODS
    )


def _rsi_chip(metal_key: str) -> str:
    """Chip s RSI (14) a krátkou interpretací pro kartu kovu."""
    rsi = _metal_rsi_value(metal_key)
    if rsi is None:
        return ""
    msg, alert_type = interpret_rsi(rsi)
    cls = {"success": "delta-up", "warning": "delta-down"}.get(alert_type, "delta-flat")
    short = msg.split(" (")[0]
    return (
        f'<span class="delta-chip {cls}" title="RSI (14) · {msg} · zdroj: Westmetall">'
        f"RSI {rsi:.1f} · {short}</span>"
    )


def _ccmn_price_block(metal_key: str, lme_usd: float | None, unit: str, ccy: str) -> str:
    """HTML blok s cenou CCMN spotu (Čína) pro kartu kovu — vč. CNY a % vs LME."""
    china_usd, _, cny_price = get_ccmn_china_usd(metal_key)
    if china_usd is None and cny_price is None:
        return (
            '<div class="card-value card-value-sm">N/A</div>'
            '<div class="metal-price-sub">ccmn.cn momentálně nedostupné</div>'
        )
    china_disp = usd_to_display(china_usd, ccy) if china_usd is not None else None
    if china_disp is None:
        # chybí kurz pro přepočet — ukaž alespoň originál v CNY
        return (
            f'<div class="card-value">{format_num(cny_price, 0)}</div>'
            f'<div class="card-unit card-unit-emphasis">CNY / TONA</div>'
            '<div class="metal-price-sub">chybí kurz pro přepočet</div>'
        )
    sub_bits = [f"{format_num(cny_price, 0)} CNY/t"]
    spread_pct = _ccmn_vs_lme_spread_pct(china_usd, lme_usd) if lme_usd else None
    if spread_pct is not None:
        sign = "+" if spread_pct >= 0 else ""
        sub_bits.append(f"{sign}{format_num(spread_pct, 1)} % vs LME")
    return (
        f'<div class="card-value">{format_num(china_disp, 0)}</div>'
        f'<div class="card-unit card-unit-emphasis">{unit}</div>'
        f'<div class="metal-price-sub">{" · ".join(sub_bits)}</div>'
    )


def _render_lme_metal_card(
    metal_key: str,
    label: str,
    card_class: str,
    stock_key: str,
    wm_data: dict | None,
) -> None:
    """Metrická karta kovu — LME Cash (Westmetall) + CCMN spot (Čína) vedle sebe."""
    price_usd, _, _ = resolve_metal_price(metal_key, wm_data)
    unit = metal_unit_label()
    ccy = get_display_currency()
    stock_extra = wm_stock_extra(wm_data, stock_key)

    if price_usd is None:
        st.markdown(
            error_card(label, card_class, "Data nedostupná · Westmetall"),
            unsafe_allow_html=True,
        )
        return
    price_disp = usd_to_display(price_usd, ccy)
    if price_disp is None and ccy == "EUR":
        st.markdown(
            error_card(label, card_class, "N/A — chybí EUR/USD"),
            unsafe_allow_html=True,
        )
        return

    chips = _metal_trend_chips(metal_key) + _rsi_chip(metal_key)
    extra = stock_extra or "Westmetall LME Cash"
    info = (wm_data or {}).get(metal_key) if isinstance(wm_data, dict) else None
    if isinstance(info, dict) and info.get("stale") and info.get("asof_cs"):
        lme_src = f"Londýn · Cash {info['asof_cs']} (poslední settlement)"
    else:
        lme_src = "Londýn · Westmetall Cash"
    st.markdown(
        f"""
    <div class="metric-card {card_class}">
        <div class="card-label">{label}</div>
        <div class="metal-price-grid">
            <div class="metal-price-col metal-price-col-lme">
                <div class="metal-price-region">LME</div>
                <div class="metal-price-src">{lme_src}</div>
                <div class="card-value">{format_num(price_disp, 0)}</div>
                <div class="card-unit card-unit-emphasis">{unit}</div>
            </div>
            <div class="metal-price-col metal-price-col-ccmn">
                <div class="metal-price-region">Čína</div>
                <div class="metal-price-src">Changjiang spot · ccmn.cn</div>
                {_ccmn_price_block(metal_key, price_usd, unit, ccy)}
            </div>
        </div>
        <div class="card-delta-row">{chips}</div>
        <div class="card-extra card-extra-emphasis">{extra}</div>
    </div>
    """,
        unsafe_allow_html=True,
    )


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  DATOVÉ FUNKCE – METALY (LME via westmetall.com)
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

# Westmetall LME Cash — pole v URL (Settlement Kasse), ne skladové zásoby
_WESTMETALL_LME_FIELDS: dict[str, tuple[str, str, tuple[float, float]]] = {
    "copper":   ("LME_Cu_cash", "Copper",    (4_000, 25_000)),
    "aluminum": ("LME_Al_cash", "Aluminium", (1_500, 8_000)),
}

_WESTMETALL_STOCK_FIELDS: dict[str, tuple[str, str, tuple[int, int]]] = {
    "copper_stock":   ("LME_Cu_cash", "Copper",    (5_000, 2_000_000)),
    "aluminum_stock": ("LME_Al_cash", "Aluminium", (5_000, 1_500_000)),
}

WM_HISTORY_URLS: dict[str, str] = {
    "copper": (
        "https://www.westmetall.com/en/markdaten.php?action=table&field=LME_Cu_cash"
    ),
    "aluminum": (
        "https://www.westmetall.com/en/markdaten.php?action=table&field=LME_Al_cash"
    ),
}

_WM_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.westmetall.com/",
}

_WM_MONTHS_EN: dict[str, int] = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

# Počet dní pro filtrování westmetall historie (globální přepínač)
_WM_PERIOD_DAYS: dict[str, int] = {
    "5d":  7,
    "1mo": 31,
    "3mo": 92,
    "6mo": 183,
    "1y":  365,
}

def _parse_westmetall_price(text: str) -> float | None:
    """Parsuje čísla z westmetall: '13,545.00' (USD/t) i '391,900' (tuny zásob)."""
    if not text or not re.search(r"\d", text):
        return None
    raw = re.sub(r"[^\d.,]", "", text.strip())
    if "," in raw and "." in raw:
        raw = raw.replace(",", "")
    elif "," in raw:
        parts = raw.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and not parts[1].endswith("00"):
            # Tisícové oddělovače: 391,900 → 391900
            raw = parts[0] + parts[1]
        elif len(parts) == 2 and len(parts[1]) <= 2:
            raw = parts[0] + "." + parts[1]
        else:
            raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_wm_table_date(text: str) -> datetime | None:
    """Parsuje datum z westmetall tabulky, např. '22. May 2026'."""
    text = text.strip()
    m = re.match(r"(\d{1,2})\.\s*([A-Za-z]+)\s*(\d{4})", text)
    if m:
        day, month_name, year = int(m.group(1)), m.group(2).lower(), int(m.group(3))
        month = _WM_MONTHS_EN.get(month_name)
        if month:
            try:
                return datetime(year, month, day)
            except ValueError:
                return None
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _westmetall_field_from_url(url: str) -> str | None:
    match = re.search(r"field=(LME_[A-Za-z0-9_]+)", url or "")
    return match.group(1) if match else None


def _westmetall_history_from_xml(field: str) -> pd.DataFrame | None:
    """Grafová řada Westmetallu. HTML tabulka bývá o pár dní pozadu."""
    api = f"https://www.westmetall.com/api/marketdata/en/{field}/"
    resp = requests.get(api, headers=_WM_HTTP_HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "xml")
    price_by_date: dict[datetime, float] = {}
    stock_by_date: dict[datetime, float] = {}
    for series in soup.find_all("lineSeries"):
        name = (series.get("name") or "").lower()
        bucket = stock_by_date if "stock" in name else price_by_date
        for node in series.find_all("val"):
            raw_x = node.get("x") or ""
            raw_y = node.get("y")
            if not raw_x or raw_y is None:
                continue
            try:
                day = datetime.strptime(raw_x, "%Y/%m/%d")
                bucket[day] = float(raw_y)
            except ValueError:
                continue
    if not price_by_date:
        return None
    rows = []
    for day, price in price_by_date.items():
        stock = stock_by_date.get(day)
        rows.append({
            "Date": day,
            "Close": price,
            "Stock": int(round(stock)) if stock is not None else None,
        })
    df = pd.DataFrame(rows)
    return df.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").reset_index(drop=True)


def _westmetall_history_from_html(url: str) -> pd.DataFrame | None:
    """Záloha, když XML API neodpoví. Tabulka na webu končí dřív než graf."""
    is_aluminum = "LME_Al" in url
    price_lo, price_hi = (1_500, 8_000) if is_aluminum else (4_000, 25_000)
    stock_lo, stock_hi = 1_000, 2_000_000
    resp = requests.get(url, headers=_WM_HTTP_HEADERS, timeout=25)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    rows: list[dict] = []
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if len(cells) < 2:
                continue
            date_txt = cells[0].get_text(strip=True)
            if not date_txt or date_txt.lower() == "date":
                continue
            dt = _parse_wm_table_date(date_txt)
            if dt is None:
                continue
            price = _parse_westmetall_price(cells[1].get_text(strip=True))
            if price is None or not (price_lo <= price <= price_hi):
                continue
            stock = None
            if len(cells) >= 4:
                stock_raw = _parse_westmetall_price(cells[3].get_text(strip=True))
                if stock_raw is not None and stock_lo <= stock_raw <= stock_hi:
                    stock = int(round(stock_raw))
            rows.append({"Date": dt, "Close": price, "Stock": stock})
    if not rows:
        return None
    df = pd.DataFrame(rows)
    return df.drop_duplicates(subset=["Date"], keep="first").sort_values("Date").reset_index(drop=True)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_westmetall_history(url: str) -> pd.DataFrame | None:
    """
    Historie LME Cash z Westmetallu.
    Primárně XML grafu (aktuální den), tabulka na stránce je záloha.
    Sloupce: Date, Close (USD/t), Stock (tuny).
    """
    field = _westmetall_field_from_url(url)
    if field:
        try:
            df = _westmetall_history_from_xml(field)
            if df is not None and not df.empty:
                return df
        except Exception:
            pass
    try:
        return _westmetall_history_from_html(url)
    except Exception:
        return None


def _westmetall_last_settlement(metal_key: str) -> dict | None:
    """Poslední platný LME Cash z Westmetall tabulky (když denní stránka má jen pomlčky)."""
    url = WM_HISTORY_URLS.get(metal_key)
    spec = _WESTMETALL_LME_FIELDS.get(metal_key)
    if not url or not spec:
        return None
    df = fetch_westmetall_history(url)
    if df is None or df.empty:
        return None
    last = df.iloc[-1]
    try:
        price = float(last["Close"])
        dt = pd.to_datetime(last["Date"])
    except (TypeError, ValueError, KeyError):
        return None
    field, _, (lo, hi) = spec
    if not (lo <= price <= hi):
        return None
    row: dict = {
        "price": round(price, 2),
        "unit": "USD/t",
        "field": field,
        "asof": dt.strftime("%Y-%m-%d"),
        "asof_cs": dt.strftime("%d.%m.%Y"),
        "stale": True,
    }
    stock = last.get("Stock")
    try:
        if stock is not None and pd.notna(stock):
            row["stock_tons"] = int(round(float(stock)))
    except (TypeError, ValueError):
        pass
    return row


def filter_history_by_period(df: pd.DataFrame | None, date_col: str = "Date") -> pd.DataFrame | None:
    """Ořízne historii podle globálního přepínače období (1W–1Y) — bez nového stahování."""
    if df is None or df.empty:
        return None
    days = _WM_PERIOD_DAYS.get(get_chart_period(), 92)
    out = df.copy()
    if date_col in out.columns:
        out[date_col] = pd.to_datetime(out[date_col], utc=True).dt.tz_localize(None)
    prague_now = now_prague()
    cutoff = pd.Timestamp(prague_now.replace(tzinfo=None)).normalize() - pd.Timedelta(days=days)
    filtered = out[out[date_col] >= cutoff]
    return filtered.reset_index(drop=True) if not filtered.empty else None


filter_wm_history_by_period = filter_history_by_period


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_westmetall() -> dict | None:
    """
    Scrapuje LME Cash (Settlement Kasse) z westmetall.com/en/markdaten.php.
    Parsuje podle field=LME_*_cash v odkazech — vyhne se LME Stocks (tuny ve skladu).
    Když denní tabulka nemá čísla (svátek LME), doplní poslední Cash z historie.
    """
    result: dict = {}
    for metal in _WESTMETALL_LME_FIELDS:
        hist = _westmetall_last_settlement(metal)
        if not hist:
            continue
        fresh = {key: val for key, val in hist.items() if key != "stale"}
        result[metal] = fresh
        if hist.get("stock_tons"):
            result[f"{metal}_stock"] = {"tons": hist["stock_tons"], "unit": "t"}
    if "copper" in result or "aluminum" in result:
        result["_source"] = "westmetall.com"
        result["_ts"] = now_prague().strftime("%Y-%m-%d %H:%M")
        return result

    url = "https://www.westmetall.com/en/markdaten.php"
    try:
        resp = requests.get(url, headers=_WM_HTTP_HEADERS, timeout=18)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "lxml")
        in_official_prices = False
        in_lme_stocks = False

        for row in soup.find_all("tr"):
            row_lower = row.get_text(" ", strip=True).lower()

            if "official lme" in row_lower and "price" in row_lower:
                in_official_prices = True
                in_lme_stocks = False
                continue
            if in_official_prices and "lme stocks" in row_lower:
                in_official_prices = False
                in_lme_stocks = True
                continue
            if in_lme_stocks and (
                "exchange rates" in row_lower or "german metal" in row_lower
            ):
                in_lme_stocks = False
                continue

            if in_official_prices:
                for metal, (field, label, (lo, hi)) in _WESTMETALL_LME_FIELDS.items():
                    if metal in result:
                        continue
                    if label.lower() not in row_lower:
                        continue
                    cash_prices: list[float] = []
                    for link in row.find_all("a", href=True):
                        href = link.get("href", "")
                        if f"field={field}" not in href:
                            continue
                        val = _parse_westmetall_price(link.get_text(strip=True))
                        if val is not None and lo <= val <= hi:
                            cash_prices.append(val)
                    if cash_prices:
                        result[metal] = {
                            "price": round(cash_prices[0], 2),
                            "unit":  "USD/t",
                            "field": field,
                        }

            if in_lme_stocks:
                for stock_key, (field, label, (lo, hi)) in _WESTMETALL_STOCK_FIELDS.items():
                    if stock_key in result:
                        continue
                    if label.lower() not in row_lower:
                        continue
                    for link in row.find_all("a", href=True):
                        href = link.get("href", "")
                        if f"field={field}" not in href:
                            continue
                        val = _parse_westmetall_price(link.get_text(strip=True))
                        if val is not None and lo <= val <= hi:
                            result[stock_key] = {
                                "tons": int(round(val)),
                                "unit": "t",
                            }
                            break

    except Exception:
        result = {}

    stale_dates: list[str] = []
    for metal in _WESTMETALL_LME_FIELDS:
        info = result.get(metal)
        if isinstance(info, dict) and info.get("price") is not None:
            continue
        hist = _westmetall_last_settlement(metal)
        if not hist:
            continue
        result[metal] = hist
        if hist.get("asof_cs"):
            stale_dates.append(str(hist["asof_cs"]))
        stock_key = f"{metal}_stock"
        if stock_key not in result and hist.get("stock_tons"):
            result[stock_key] = {"tons": hist["stock_tons"], "unit": "t"}

    if "copper" not in result and "aluminum" not in result:
        return None

    result["_source"] = "westmetall.com"
    result["_ts"] = now_prague().strftime("%Y-%m-%d %H:%M")
    if stale_dates:
        result["_stale"] = True
        result["_settlement_cs"] = stale_dates[0]
    return result


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _yf_history(ticker: str) -> pd.DataFrame | None:
    try:
        import os
        if not os.path.exists("robot_history.csv"):
            return None
        df = pd.read_csv("robot_history.csv", parse_dates=["Date"])
        if ticker in df.columns:
            return df[["Date", ticker]].rename(columns={ticker: "Close"}).dropna()
    except Exception:
        pass
    return None


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  DATOVÉ FUNKCE – Čínský spot (ccmn.cn)
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_ccmn_spot(metal: str = "copper") -> dict | None:
    try:
        import json
        with open("robot_data.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        price = data.get("ccmn", {}).get(metal)
        if price:
            target = "1#铜" if metal == "copper" else "A00铝"
            return {"price": price, "unit": "CNY/t", "ticker": f"CCMN ({target})", "source": "ccmn.cn"}
    except Exception:
        pass
    return None


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  DATOVÉ FUNKCE – FX (ČNB + yfinance trendy)
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

_CNB_DAILY_TXT = (
    "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/"
    "kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/denni_kurz.txt"
)
_CNB_DAILY_JSON = "https://api.cnb.cz/cnbapi/exrates/daily?lang=EN"


def _cnb_rates_from_txt(text: str) -> dict | None:
    """Řádky denni_kurz.txt. Formát: Země|Měna|Množství|Kód|Kurz."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or "|" not in lines[0]:
        return None
    date_str = lines[0].split("#")[0].strip()
    rates: dict = {"_date": date_str, "_ts": now_prague().strftime("%Y-%m-%d %H:%M")}
    for line in lines[2:]:
        parts = line.split("|")
        if len(parts) != 5:
            continue
        country, currency, amount_str, code, rate_str = parts
        try:
            amount = int(amount_str)
            rate_unit = float(rate_str.replace(",", ".")) / amount
        except (ValueError, ZeroDivisionError):
            continue
        rates[code.strip().upper()] = {
            "rate": round(rate_unit, 6),
            "amount": amount,
            "currency": currency.strip(),
            "country": country.strip(),
        }
    return rates if len(rates) > 3 else None


def _cnb_rates_from_json(payload: dict) -> dict | None:
    """Záložní denní lístek z api.cnb.cz. Kurz je už za amount jednotek."""
    rows = payload.get("rates") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    valid = str(rows[0].get("validFor") or "")
    try:
        date_str = datetime.strptime(valid[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        date_str = valid
    rates: dict = {"_date": date_str, "_ts": now_prague().strftime("%Y-%m-%d %H:%M")}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("currencyCode") or "").strip().upper()
        try:
            amount = int(row.get("amount") or 1)
            rate_unit = float(row.get("rate")) / amount
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if not code:
            continue
        rates[code] = {
            "rate": round(rate_unit, 6),
            "amount": amount,
            "currency": str(row.get("currency") or "").strip(),
            "country": str(row.get("country") or "").strip(),
        }
    return rates if len(rates) > 3 else None


def _load_cnb_rates_once() -> dict:
    """Textový lístek, a když nepřijde, JSON z api.cnb.cz. Neúspěch vyhodí chybu."""
    try:
        resp = requests.get(_CNB_DAILY_TXT, timeout=15)
        resp.encoding = "utf-8"
        if resp.ok:
            parsed = _cnb_rates_from_txt(resp.text)
            if parsed:
                return parsed
    except Exception:
        pass
    resp = requests.get(_CNB_DAILY_JSON, timeout=15)
    resp.raise_for_status()
    parsed = _cnb_rates_from_json(resp.json())
    if not parsed:
        raise RuntimeError("ČNB")
    return parsed


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _fetch_cnb_rates_cached() -> dict:
    """Úspěšný lístek se hodinu drží. Neúspěch se neukládá, další otevření to zkusí znovu."""
    return _load_cnb_rates_once()


def fetch_cnb_rates() -> dict | None:
    """
    Denní kurzovní lístek ČNB.
    Vrátí dict {KÓD: {rate, amount, currency, country}, _date, _ts} nebo None.
    """
    try:
        rates = _fetch_cnb_rates_cached()
    except Exception:
        return None
    return rates if isinstance(rates, dict) and len(rates) > 3 else None


def _cnb_year_fx_once(year: int) -> pd.DataFrame | None:
    """Celý rok kurzů ČNB. Sloupce Date, eur_czk, usd_czk — za 1 jednotku měny."""
    url = (
        "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/"
        "kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/rok.txt?rok="
        + str(int(year))
    )
    try:
        resp = requests.get(url, timeout=20)
        resp.encoding = "utf-8"
        lines = [line.strip() for line in resp.text.splitlines() if line.strip()]
    except Exception:
        return None
    if len(lines) < 2 or not lines[0].lower().startswith("datum"):
        return None
    headers = [part.strip() for part in lines[0].split("|")]

    def column_for(code: str) -> tuple[int, int] | None:
        for index, header in enumerate(headers):
            match = re.fullmatch(rf"(\d+)\s+{code}", header, re.I)
            if match:
                amount = int(match.group(1))
                return index, amount if amount else 1
        return None

    eur_col = column_for("EUR")
    usd_col = column_for("USD")
    if not eur_col or not usd_col:
        return None
    rows: list[dict] = []
    for line in lines[1:]:
        parts = line.split("|")
        if len(parts) <= max(eur_col[0], usd_col[0]):
            continue
        try:
            day = datetime.strptime(parts[0].strip(), "%d.%m.%Y")
            eur = float(parts[eur_col[0]].replace(" ", "").replace(",", ".")) / eur_col[1]
            usd = float(parts[usd_col[0]].replace(" ", "").replace(",", ".")) / usd_col[1]
        except (ValueError, IndexError, ZeroDivisionError):
            continue
        if eur <= 0 or usd <= 0:
            continue
        rows.append({"Date": day, "eur_czk": eur, "usd_czk": usd})
    if not rows:
        return None
    frame = pd.DataFrame(rows)
    return frame.drop_duplicates(subset=["Date"], keep="last").sort_values("Date").reset_index(drop=True)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_cnb_year_fx(year: int) -> pd.DataFrame:
    """Roční lístek ČNB. Neúspěch se neukládá, další otevření to zkusí znovu."""
    frame = _cnb_year_fx_once(year)
    if frame is None or frame.empty:
        raise RuntimeError("ČNB rok")
    return frame


def _cnb_fx_asof(day) -> dict | None:
    """Poslední lístek ČNB v ten den nebo dřív. Vrací EUR/CZK a USD/CZK."""
    target = pd.Timestamp(day).normalize()
    frames: list[pd.DataFrame] = []
    for year in (int(target.year) - 1, int(target.year)):
        try:
            frames.append(fetch_cnb_year_fx(year))
        except Exception:
            continue
    if not frames:
        return None
    fx = pd.concat(frames, ignore_index=True)
    fx["Date"] = pd.to_datetime(fx["Date"]).dt.normalize()
    fx = fx.drop_duplicates(subset=["Date"], keep="last").sort_values("Date")
    past = fx[fx["Date"] <= target]
    if past.empty:
        return None
    row = past.iloc[-1]
    return {
        "date": pd.Timestamp(row["Date"]),
        "eur_czk": float(row["eur_czk"]),
        "usd_czk": float(row["usd_czk"]),
    }


def _wm_close_asof(metal_key: str, day) -> dict | None:
    """Poslední LME Cash (USD/t) v zadaný den nebo dřív."""
    url = WM_HISTORY_URLS.get(metal_key)
    if not url:
        return None
    history = fetch_westmetall_history(url)
    if history is None or history.empty or "Close" not in history.columns:
        return None
    work = history.dropna(subset=["Close"]).copy()
    work["Date"] = pd.to_datetime(work["Date"]).dt.normalize()
    target = pd.Timestamp(day).normalize()
    past = work[work["Date"] <= target]
    if past.empty:
        return None
    row = past.iloc[-1]
    usd = float(row["Close"])
    if not (usd > 0):
        return None
    return {"date": pd.Timestamp(row["Date"]), "usd": usd}


def _metal_quote_on(metal_key: str, day) -> dict | None:
    """Cena kovu v USD, EUR a CZK. Koruna = euro toho dne × EUR/CZK ČNB z toho dne."""
    price = _wm_close_asof(metal_key, day)
    if not price:
        return None
    fx = _cnb_fx_asof(price["date"])
    quote = {
        "price_date": price["date"],
        "fx_date": None,
        "usd": price["usd"],
        "eur": None,
        "czk": None,
        "eur_czk": None,
        "usd_czk": None,
        "eur_usd": None,
    }
    if not fx or not fx["eur_czk"] or not fx["usd_czk"]:
        return quote
    eur_usd = fx["eur_czk"] / fx["usd_czk"]
    eur = price["usd"] / eur_usd
    quote.update({
        "fx_date": fx["date"],
        "eur": eur,
        "czk": eur * fx["eur_czk"],
        "eur_czk": fx["eur_czk"],
        "usd_czk": fx["usd_czk"],
        "eur_usd": eur_usd,
    })
    return quote


def _move_pct(new: float | None, old: float | None) -> float | None:
    """Procento z první hodnoty na druhou. Záporné = pokles."""
    if new is None or old is None or old == 0:
        return None
    return (float(new) / float(old) - 1.0) * 100.0


def fetch_fx_history(ticker: str, period: str = "3mo") -> pd.DataFrame | None:
    """Historie FX páru oříznutá podle globálního období (period jen kvůli kompatibilitě)."""
    return filter_history_by_period(_yf_history(ticker))


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _cny_czk_history_full() -> tuple[pd.DataFrame | None, bool]:
    """Plná historie CNY/CZK — cache nezávislá na přepínači období."""
    direct = _yf_history("CNYCZK=X")
    if direct is not None and not direct.empty:
        return direct, False

    usd_czk = _yf_history("USDCZK=X")
    cny_usd = _yf_history("CNYUSD=X")
    if usd_czk is None or cny_usd is None or usd_czk.empty or cny_usd.empty:
        return None, False

    merged = pd.merge(
        usd_czk.rename(columns={"Close": "usd_czk"}),
        cny_usd.rename(columns={"Close": "cny_usd"}),
        on="Date",
        how="inner",
    )
    if merged.empty:
        return None, False
    merged["Close"] = merged["usd_czk"] * merged["cny_usd"]
    return merged[["Date", "Close"]].copy(), True


def fetch_cny_czk_history(period: str = "3mo") -> tuple[pd.DataFrame | None, bool]:
    """Historie CNY/CZK oříznutá podle globálního období."""
    full, derived = _cny_czk_history_full()
    return filter_history_by_period(full), derived


_EURCNY_CSV = "eurcny_history.csv"
_ECB_DAILY_XML = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
_ECB_RECENT_XML = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
_CFETS_EURCNY_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
_ALERT_EURCNY_7D_PCT = 1.0
_ALERT_EURCNY_GAP_PCT = 0.4
_EURCNY_COLUMNS = ("ECB", "CFETS", "CNB")


def _ecb_cny_from_xml(text: str) -> list[tuple[str, float]]:
    """Přímý kurz ECB: kolik CNY je za 1 EUR."""
    rows: list[tuple[str, float]] = []
    for match in re.finditer(
        r"time=['\"](\d{4}-\d{2}-\d{2})['\"](.*?)(?=time=['\"]|\Z)",
        text or "",
        flags=re.S,
    ):
        rate = re.search(
            r"currency=['\"]CNY['\"]\s+rate=['\"]([0-9.]+)['\"]",
            match.group(2),
        )
        if not rate:
            continue
        try:
            value = float(rate.group(1))
        except ValueError:
            continue
        if value > 0:
            rows.append((match.group(1), value))
    return rows


def _read_eurcny_csv() -> pd.DataFrame:
    """Uložená historie. Chybějící soubor vrátí prázdný rámec, nevyhodí chybu."""
    empty = pd.DataFrame(columns=["Date", *_EURCNY_COLUMNS])
    path = Path(_EURCNY_CSV)
    if not path.exists():
        return empty
    try:
        frame = pd.read_csv(path)
    except Exception:
        return empty
    if "Date" not in frame.columns:
        return empty
    frame["Date"] = pd.to_datetime(frame["Date"], errors="coerce").dt.tz_localize(None).dt.normalize()
    frame = frame.dropna(subset=["Date"])
    for col in _EURCNY_COLUMNS:
        if col not in frame.columns:
            frame[col] = pd.NA
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return (
        frame[["Date", *_EURCNY_COLUMNS]]
        .drop_duplicates(subset=["Date"], keep="last")
        .sort_values("Date")
        .reset_index(drop=True)
    )


def _overlay_eurcny(frame: pd.DataFrame, rows: list[tuple[str, float]], column: str) -> pd.DataFrame:
    """Doplní kurz ke dni. Existující den aktualizuje, ostatní dny nechá."""
    if not rows:
        return frame
    extra = pd.DataFrame(rows, columns=["Date", column])
    extra["Date"] = pd.to_datetime(extra["Date"], errors="coerce").dt.tz_localize(None).dt.normalize()
    extra[column] = pd.to_numeric(extra[column], errors="coerce")
    extra = extra.dropna(subset=["Date", column])
    extra = extra[extra[column] > 0].drop_duplicates(subset=["Date"], keep="last")
    if extra.empty:
        return frame
    base = frame.copy()
    if base.empty:
        out = extra
    else:
        out = base.merge(extra, on="Date", how="outer", suffixes=("", "_new"))
        fresh = out[f"{column}_new"]
        out[column] = fresh.where(fresh.notna(), out[column])
        out = out.drop(columns=[f"{column}_new"])
    for col in _EURCNY_COLUMNS:
        if col not in out.columns:
            out[col] = pd.NA
    return out[["Date", *_EURCNY_COLUMNS]].sort_values("Date").reset_index(drop=True)


def _fetch_ecb_cny_rows(url: str, timeout: int = 20) -> list[tuple[str, float]]:
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return _ecb_cny_from_xml(resp.text)


def _fetch_cfets_recent_rows(days: int = 21) -> list[tuple[str, float]]:
    """Čínský střed EUR/CNY za poslední dny. Při výpadku vrátí prázdný seznam."""
    end = now_prague().date()
    start = end - timedelta(days=days)
    try:
        resp = requests.post(
            _CFETS_EURCNY_URL,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.chinamoney.com.cn/chinese/bkccpr/index.html?tab=2",
                "Origin": "https://www.chinamoney.com.cn",
            },
            data={
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "pageNum": "1",
                "pageSize": "40",
                "currency": "EUR/CNY",
            },
            timeout=12,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return []
    data = payload.get("data") or {}
    head = data.get("head") or []
    search = data.get("searchlist") or []
    if search == ["EUR/CNY"]:
        idx = 0
    elif "EUR/CNY" in head:
        idx = head.index("EUR/CNY")
    else:
        idx = 0
    rows: list[tuple[str, float]] = []
    for rec in payload.get("records") or []:
        vals = rec.get("values") or []
        if idx >= len(vals):
            continue
        try:
            value = float(str(vals[idx]).replace(",", ""))
        except (TypeError, ValueError):
            continue
        day = str(rec.get("date") or "")[:10]
        if value > 0 and day:
            rows.append((day, value))
    return rows


def _eurcny_csv_token() -> str:
    path = Path(_EURCNY_CSV)
    if not path.exists():
        return "0"
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}"


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _load_eurcny_cached(token: str) -> pd.DataFrame:
    """Soubor plus dnešní ECB a čínský střed. Neúspěch živého zdroje soubor nesmaže."""
    del token  # jen klíč cache, ať se po uložení nového dne načte znovu
    frame = _read_eurcny_csv()
    try:
        frame = _overlay_eurcny(frame, _fetch_ecb_cny_rows(_ECB_DAILY_XML), "ECB")
    except Exception:
        pass
    frame = _overlay_eurcny(frame, _fetch_cfets_recent_rows(), "CFETS")
    ecb_count = int(pd.to_numeric(frame["ECB"], errors="coerce").notna().sum()) if not frame.empty else 0
    if ecb_count < 30:
        try:
            frame = _overlay_eurcny(frame, _fetch_ecb_cny_rows(_ECB_RECENT_XML, timeout=30), "ECB")
        except Exception:
            pass
    if frame.empty or not any(int(pd.to_numeric(frame[col], errors="coerce").notna().sum()) for col in _EURCNY_COLUMNS):
        raise RuntimeError("EUR/CNY")
    return frame


def load_eurcny_history() -> tuple[pd.DataFrame | None, bool]:
    """
    Historie EUR/CNY a příznak, že už leží v uloženém souboru.
    Druhá hodnota je False, když je k dispozici jen krátká živá řada ECB.
    """
    stored = _read_eurcny_csv()
    long_archive = (
        not stored.empty
        and int(pd.to_numeric(stored["ECB"], errors="coerce").notna().sum()) >= 30
    )
    try:
        frame = _load_eurcny_cached(_eurcny_csv_token())
    except Exception:
        frame = stored
    if frame is None or frame.empty:
        return None, False
    cnb = fetch_cnb_rates()
    cross = cnb_cross("EUR", "CNY", cnb)
    cnb_day = _parse_cnb_date(str((cnb or {}).get("_date") or ""))
    if cross and cnb_day:
        frame = _overlay_eurcny(frame, [(cnb_day.isoformat(), float(cross))], "CNB")
    return frame, long_archive


def _eurcny_last(frame: pd.DataFrame | None, column: str) -> tuple[float | None, pd.Timestamp | None]:
    if frame is None or frame.empty or column not in frame.columns:
        return None, None
    rows = frame.dropna(subset=[column]).sort_values("Date")
    if rows.empty:
        return None, None
    return float(rows.iloc[-1][column]), pd.Timestamp(rows.iloc[-1]["Date"])


def _eurcny_close_frame(frame: pd.DataFrame | None) -> pd.DataFrame | None:
    if frame is None or frame.empty or "ECB" not in frame.columns:
        return None
    out = frame.loc[frame["ECB"].notna(), ["Date", "ECB"]].rename(columns={"ECB": "Close"})
    return out if not out.empty else None


def _eurcny_gap_pct(frame: pd.DataFrame | None) -> float | None:
    """Rozdíl čínského středu a ECB ve stejný den, v procentech ECB."""
    if frame is None or frame.empty:
        return None
    both = frame.dropna(subset=["ECB", "CFETS"])
    if both.empty:
        return None
    row = both.sort_values("Date").iloc[-1]
    day = pd.Timestamp(row["Date"]).normalize()
    today = pd.Timestamp(now_prague().date())
    if day < today - pd.Timedelta(days=6):
        return None
    ecb = float(row["ECB"])
    if ecb == 0:
        return None
    return (float(row["CFETS"]) / ecb - 1.0) * 100.0


def _fmt_fx_day(day: pd.Timestamp | None) -> str:
    if day is None or pd.isna(day):
        return ""
    return pd.Timestamp(day).strftime("%d.%m.%Y")


_FX_SPARK_DAYS = 30
_FX_SPARK_COLORS = {
    "card-usd": "#34C98E",
    "card-eur": "#4D9FFF",
    "card-cny": "#F0565E",
}


def _sparkline_svg(values: list[float], color: str = "#4D9FFF", width: int = 160, height: int = 36) -> str:
    """Kompaktní SVG sparkline (posledních N hodnot) — bez Plotly, čistý HTML."""
    clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if len(clean) < 2:
        return ""
    lo, hi = min(clean), max(clean)
    span = hi - lo or 1.0
    pad = 2
    pts: list[str] = []
    n = len(clean)
    for i, v in enumerate(clean):
        x = pad + (width - 2 * pad) * i / (n - 1)
        y = height - pad - (height - 2 * pad) * ((v - lo) / span)
        pts.append(f"{x:.1f},{y:.1f}")
    polyline = " ".join(pts)
    # vyplněná plocha pod čárou (jemný gradient efekt)
    area = f"0,{height} {polyline} {width},{height}"
    return (
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'aria-hidden="true">'
        f'<polyline fill="none" stroke="{color}" stroke-width="1.8" '
        f'stroke-linejoin="round" stroke-linecap="round" points="{polyline}"/>'
        f'<polygon fill="{color}" fill-opacity="0.12" points="{area}"/>'
        f"</svg>"
    )


def _fx_series_tail(kind: str, n: int = _FX_SPARK_DAYS) -> list[float]:
    """Posledních n hodnot FX série pro sparkline (Yahoo / odvozené kříže)."""
    df: pd.DataFrame | None = None
    invert = False
    if kind == "usd":
        df = _yf_history("USDCZK=X")
    elif kind == "eur":
        df = _yf_history("EURCZK=X")
    elif kind == "cny":
        df, _ = _cny_czk_history_full()
    elif kind == "eurusd":
        df = _yf_history("EURUSD=X")
    elif kind == "usdeur":
        df = _yf_history("EURUSD=X")
        invert = True
    elif kind == "cnyeur":
        eur = _yf_history("EURCZK=X")
        cny, _ = _cny_czk_history_full()
        if eur is not None and cny is not None and not eur.empty and not cny.empty:
            merged = pd.merge(
                cny.rename(columns={"Close": "cny"}),
                eur.rename(columns={"Close": "eur"}),
                on="Date",
                how="inner",
            )
            merged = merged[merged["eur"] > 0]
            if not merged.empty:
                merged["Close"] = merged["cny"] / merged["eur"]
                df = merged[["Date", "Close"]]
    elif kind == "eurcny":
        hist, _long = load_eurcny_history()
        df = _eurcny_close_frame(hist)
    if df is None or df.empty or "Close" not in df.columns:
        return []
    s = pd.to_numeric(df["Close"], errors="coerce").dropna()
    if invert:
        s = 1.0 / s.replace(0, pd.NA)
        s = s.dropna()
    return [float(v) for v in s.tail(n).tolist()]


def _fx_sparkline_html(kind: str, card_class: str) -> str | None:
    """SVG sparkline (30d) pro FX kartu, nebo None pokud data chybí."""
    vals = _fx_series_tail(kind)
    if len(vals) < 2:
        return None
    color = _FX_SPARK_COLORS.get(card_class, "#4D9FFF")
    svg = _sparkline_svg(vals, color=color)
    return svg or None


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_yf_spot(ticker: str) -> dict | None:
    try:
        import json
        with open("robot_data.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("yf_spot", {}).get(ticker)
    except Exception:
        pass
    return None


# ==============================================================================
#  RSI — Smart signály (pandas ewm, bez nových knihoven)
# ==============================================================================

_RSI_PERIOD = 14


def calculate_rsi(df: pd.DataFrame, column: str, period: int = 14) -> float | None:
    """
    Relative Strength Index (Wilder) — průměrné zisky/ztráty přes pandas ewm.
    Vrátí poslední RSI (0–100) nebo None při nedostatku dat.
    """
    if df is None or df.empty or column not in df.columns:
        return None
    prices = pd.to_numeric(df[column], errors="coerce").dropna()
    if len(prices) < period + 1:
        return None
    delta = prices.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.where(avg_loss > 0, 100.0)
    last = rsi.iloc[-1]
    if pd.isna(last):
        return None
    return float(last)


def interpret_rsi(rsi: float) -> tuple[str, str]:
    """Textová interpretace RSI a typ Streamlit upozornění (success / warning / info)."""
    if rsi < 30:
        return "🟢 Přeprodáno (Silný potenciál k růstu / Zvážit nákup)", "success"
    if rsi > 70:
        return "🔴 Překoupeno (Riziko korekce / Vyčkat)", "warning"
    return "⚪ Neutrální zóna", "info"


def _rsi_from_history(df: pd.DataFrame | None, column: str = "Close") -> float | None:
    """Bezpečný výpočet RSI z historického DataFrame."""
    try:
        return calculate_rsi(df, column, period=_RSI_PERIOD)
    except Exception:
        return None


def _metal_rsi_value(metal_key: str) -> float | None:
    """Aktuální RSI pro měď nebo hliník (Westmetall)."""
    try:
        if metal_key == "copper":
            return _rsi_from_history(fetch_westmetall_history(WM_HISTORY_URLS["copper"]))
        if metal_key == "aluminum":
            return _rsi_from_history(fetch_westmetall_history(WM_HISTORY_URLS["aluminum"]))
    except Exception:
        return None
    return None


def build_daily_export_df() -> pd.DataFrame:
    """
    Jednořádkový snapshot aktuálních cen, kurzů a RSI pro export (datum = dnes, Praha).
    """
    today = now_prague().strftime("%Y-%m-%d")
    ccy = get_display_currency()
    wm = fetch_westmetall()
    cnb = fetch_cnb_rates()

    cu_usd, _, _ = resolve_metal_price("copper", wm)
    al_usd, _, _ = resolve_metal_price("aluminum", wm)

    row: dict = {
        "datum": today,
        "mena_zobrazeni": ccy,
        "med_cena_usd_t": cu_usd,
        "hlinik_cena_usd_t": al_usd,
        "med_cena_zobrazeni": usd_to_display(cu_usd, ccy),
        "hlinik_cena_zobrazeni": usd_to_display(al_usd, ccy),
        "eur_usd": get_eurusd_rate(),
    }

    for metal_key, prefix in [("copper", "med"), ("aluminum", "hlinik")]:
        rsi = _metal_rsi_value(metal_key)
        row[f"{prefix}_rsi"] = round(rsi, 2) if rsi is not None else None
        if rsi is not None:
            signal_text, _ = interpret_rsi(rsi)
            row[f"{prefix}_rsi_signal"] = signal_text
        else:
            row[f"{prefix}_rsi_signal"] = None

    if cnb:
        row["cnb_datum"] = cnb.get("_date")
        for code, col in [("USD", "usd_czk"), ("EUR", "eur_czk"), ("CNY", "cny_czk")]:
            info = cnb.get(code)
            row[col] = info.get("rate") if info else None
    else:
        row["cnb_datum"] = None
        row["usd_czk"] = row["eur_czk"] = row["cny_czk"] = None

    try:
        oil = fetch_oil_data()
        if oil and oil.get("brent"):
            row["brent_usd_bbl"] = oil["brent"].get("price")
        else:
            row["brent_usd_bbl"] = None
    except Exception:
        row["brent_usd_bbl"] = None

    return pd.DataFrame([row])


def render_data_export() -> None:
    """Postranní panel — stažení denního CSV snapshotu na vyžádání (nebrzdí ostatní záložky)."""
    with st.sidebar:
        st.markdown(f"### {t('💾 Export dat pro analýzu')}")
        st.caption(
            t(
                "Aktuální ceny kovů, kurzy ČNB, EUR/USD a RSI v jednom řádku. "
                "Generuje se až na klik, aby nezdržoval přepínání záložek."
            )
        )
        if st.button(t("Připravit CSV"), key="sidebar_prep_csv", use_container_width=True):
            try:
                with st.spinner(t("Připravuji export…")):
                    export_df = build_daily_export_df()
                if export_df.empty:
                    st.session_state.pop("_sidebar_csv_ready", None)
                    st.warning(t("Data pro export nejsou k dispozici."))
                else:
                    st.session_state["_sidebar_csv_ready"] = (
                        export_df.to_csv(index=False).encode("utf-8-sig"),
                        f"pbcable_ceny_{now_prague().strftime('%Y-%m-%d')}.csv",
                        now_prague().strftime("%H:%M:%S"),
                    )
            except Exception as e:
                st.session_state.pop("_sidebar_csv_ready", None)
                st.error(f"Export se nepodařilo připravit. Detail chyby: {e}")

        ready = st.session_state.get("_sidebar_csv_ready")
        if isinstance(ready, tuple) and len(ready) == 3:
            csv_bytes, file_name, prepared_at = ready
            st.download_button(
                label=t("⬇️ Stáhnout CSV"),
                data=csv_bytes,
                file_name=file_name,
                mime="text/csv",
                key="sidebar_dl_csv",
                use_container_width=True,
            )
            st.caption(f"Připraveno v {prepared_at}")


# Globální přepínač období grafů → yfinance period
CHART_PERIODS: dict[str, str] = {
    "1W": "5d",
    "1M": "1mo",
    "3M": "3mo",
    "6M": "6mo",
    "1Y": "1y",
}

def _cnb_pair(cnb: dict | None, code: str) -> float | None:
    """Kurz ČNB v CZK za 1 jednotku měny. Koruna je 1."""
    if code == "CZK":
        return 1.0
    if not cnb:
        return None
    rate = (cnb.get(code) or {}).get("rate")
    try:
        value = float(rate)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def cnb_cross(base: str, quote: str, cnb: dict | None = None) -> float | None:
    """Kolik jednotek quote stojí 1 base, obojí ze stejného lístku ČNB."""
    sheet = fetch_cnb_rates() if cnb is None else cnb
    base_czk = _cnb_pair(sheet, base)
    quote_czk = _cnb_pair(sheet, quote)
    if not base_czk or not quote_czk:
        return None
    return base_czk / quote_czk


def get_eurusd_rate() -> float | None:
    """USD za 1 EUR. Nejdřív kříž z ČNB, ať sedí s USD/CZK a EUR/CZK."""
    crossed = cnb_cross("EUR", "USD")
    if crossed:
        return crossed
    spot = fetch_yf_spot("EURUSD=X")
    if spot and spot.get("price"):
        rate = float(spot["price"])
        return rate if rate > 0 else None
    return None


def get_display_currency() -> str:
    """Aktuálně zvolená zobrazovací měna (USD nebo EUR)."""
    return st.session_state.get("display_currency", "USD")


def usd_to_display(amount_usd: float | None, currency: str | None = None) -> float | None:
    """Přepočet USD hodnoty do zvolené měny (EUR = USD / EURUSD)."""
    if amount_usd is None:
        return None
    currency = currency or get_display_currency()
    if currency == "USD":
        return float(amount_usd)
    rate = get_eurusd_rate()
    if not rate:
        return None
    return float(amount_usd) / rate


def apply_currency_to_df(df: pd.DataFrame, column: str = "Close") -> pd.DataFrame:
    """Přepočte sloupec historie z USD do zvolené měny (pro grafy)."""
    out = df.copy()
    if get_display_currency() == "EUR":
        rate = get_eurusd_rate()
        if rate and column in out.columns:
            out[column] = out[column] / rate
    return out


def metal_unit_label() -> str:
    return f"{get_display_currency()} / tona"


def oil_unit_label() -> str:
    return f"{get_display_currency()} / barel"


def currency_delta_suffix() -> str:
    return f" {get_display_currency()}"


def format_oil_price(value_usd: float | None, decimals: int = 2) -> str:
    """Formát ceny ropy v zvolené měně."""
    val = usd_to_display(value_usd)
    if val is None:
        return "N/A"
    sym = "€" if get_display_currency() == "EUR" else "$"
    return f"{sym}{format_num(val, decimals)}"


def get_usd_per_cny() -> float | None:
    """USD za 1 CNY — výhradně z kurzovního lístku ČNB (kód CNY)."""
    cnb = fetch_cnb_rates()
    if not cnb:
        return None
    cny_czk = cnb.get("CNY", {}).get("rate")
    usd_czk = cnb.get("USD", {}).get("rate")
    if cny_czk and usd_czk and usd_czk:
        return float(cny_czk) / float(usd_czk)
    return None



def get_chart_period() -> str:
    """Aktuální yfinance period string z globálního přepínače."""
    return st.session_state.get("chart_period_yf", "3mo")


def get_chart_period_label() -> str:
    """Štítek období (1W, 1M, …) pro titulky grafů."""
    return st.session_state.get("chart_period_label", "3M")


def _ccmn_vs_lme_spread_pct(ccmn_usd: float, lme_usd: float) -> float | None:
    """CCMN oproti LME v % — (CCMN − LME) / LME × 100."""
    try:
        if lme_usd is None or ccmn_usd is None or float(lme_usd) == 0:
            return None
        return (float(ccmn_usd) - float(lme_usd)) / float(lme_usd) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def get_ccmn_china_usd(metal_key: str) -> tuple[float | None, dict | None, float | None]:
    """
    Čínská strana spreadu — spot ccmn.cn + přepočet CNY přes ČNB.
    Vrátí (USD/t, ccmn dict, CNY/t).
    """
    ccmn = fetch_ccmn_spot(metal_key)
    if not ccmn or not ccmn.get("price"):
        return None, None, None
    usd_per_cny = get_usd_per_cny()
    if not usd_per_cny:
        return None, ccmn, ccmn["price"]
    return ccmn["price"] * usd_per_cny, ccmn, ccmn["price"]


def resolve_metal_price(
    metal_key: str,
    wm_data: dict | None,
) -> tuple[float | None, float | None, str]:
    """LME Cash cena USD/t — výhradně Westmetall (strict, bez zálohy)."""
    if not wm_data or metal_key not in wm_data:
        return None, None, ""
    info = wm_data[metal_key]
    if not isinstance(info, dict) or info.get("price") is None:
        return None, None, ""
    return float(info["price"]), None, "Westmetall"


def wm_stock_extra(wm_data: dict | None, stock_key: str) -> str | None:
    """Text LME zásob pro metric kartu."""
    if not wm_data:
        return None
    info = wm_data.get(stock_key)
    if isinstance(info, dict) and info.get("tons"):
        return f"LME zásoby: {format_num(int(info['tons']), 0)} t"
    return None


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  DATOVÉ FUNKCE – ROPA A PLASTY (proxy model)
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

_OIL_TICKERS = {
    "brent": ("BZ=F", "Brent Crude Oil"),
    "wti":   ("CL=F", "WTI Crude Oil"),
}


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def fetch_oil_data() -> dict | None:
    """Ceny ropy Brent a WTI — sdílená cache s fetch_yf_spot."""
    result: dict = {}
    for key, (ticker, name) in _OIL_TICKERS.items():
        spot = fetch_yf_spot(ticker)
        if not spot:
            continue
        result[key] = {
            "price":     round(spot["price"], 2),
            "prev":      round(spot["prev"], 2),
            "delta":     round(spot["delta"], 2),
            "delta_pct": spot["delta_pct"],
            "unit":      "USD/bbl",
            "name":      name,
            "ticker":    ticker,
        }
    if result:
        result["_ts"] = now_prague().strftime("%Y-%m-%d %H:%M")
        return result
    return None


_PLASTIC_LAG_DAYS = 42  # střed 4–8 týdnů zpoždění petrochemie za ropou
_PLASTIC_SPECS: dict[str, dict] = {
    "pvc":   {"a": 800.0,  "b": 8.5,  "desc": "PVC granulát (kabelový)", "formula": "800 + 8,5 × Brent"},
    "xlpe":  {"a": 1200.0, "b": 14.0, "desc": "XLPE granulát",           "formula": "1 200 + 14 × Brent"},
    "lldpe": {"a": 900.0,  "b": 10.0, "desc": "LLDPE separátor",         "formula": "900 + 10 × Brent"},
}


def _brent_close_n_days_ago(days: int) -> float | None:
    """Close Brent před N kalendářními dny (pro zpožděný proxy plastů)."""
    try:
        df = _yf_history("BZ=F")
        if df is None or df.empty:
            return None
        out = df.dropna(subset=["Close", "Date"]).sort_values("Date")
        cutoff = pd.to_datetime(out["Date"].max()) - pd.Timedelta(days=days)
        past = out[pd.to_datetime(out["Date"]) <= cutoff]
        if past.empty:
            return None
        return float(past["Close"].iloc[-1])
    except Exception:
        return None


def _brent_lagged_delta(days: int) -> float | None:
    """Denní změna Brentu v období před N kalendářními dny (sedí se zpožděnou cenou plastů)."""
    try:
        df = _yf_history("BZ=F")
        if df is None or df.empty:
            return None
        out = df.dropna(subset=["Close", "Date"]).sort_values("Date")
        cutoff = pd.to_datetime(out["Date"].max()) - pd.Timedelta(days=days)
        past = out[pd.to_datetime(out["Date"]) <= cutoff]
        if len(past) < 2:
            return None
        return float(past["Close"].iloc[-1]) - float(past["Close"].iloc[-2])
    except Exception:
        return None


def calc_plastic_prices(brent_usd: float | None) -> dict | None:
    """
    Lineární proxy cen kabelových plastů z Brent [USD/t].
    PVC / XLPE / LLDPE — bez PA12 (v silových kabelech se skoro nepoužívá).
    """
    if brent_usd is None:
        return None
    try:
        b = float(brent_usd)
        out: dict = {"_brent": b}
        for key, spec in _PLASTIC_SPECS.items():
            out[key] = {
                "price": round(spec["a"] + spec["b"] * b, 0),
                "desc": spec["desc"],
                "formula": spec["formula"],
                "slope": spec["b"],
            }
        return out
    except (ValueError, TypeError):
        return None


def fetch_oil_history(period: str = "6mo") -> pd.DataFrame | None:
    """Historie Brent (BZ=F) oříznutá podle globálního období."""
    return filter_history_by_period(_yf_history("BZ=F"))


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  GRAFICKÉ FUNKCE (Plotly)
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

_PLOT_PAPER = "#1E242E"
_PLOT_BG = "#1A1F28"
_PLOT_TITLE_COLOR = "#E9EDF3"
_PLOT_TICK_COLOR = "#B8C2D0"
_PLOT_GRID = "#2C3442"

_TICK_AXIS = dict(
    gridcolor=_PLOT_GRID,
    tickfont=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
    showgrid=True,
    zeroline=False,
    showline=True,
    linecolor="#3A4454",
)

_HOVER_LABEL = dict(
    bgcolor="#232A36",
    bordercolor="#3D4859",
    font=dict(family="IBM Plex Mono, monospace", size=11, color="#E9EDF3"),
)


def _use_plot_theme() -> None:
    """Barvy grafů podle přepínače. Konstanty se čtou až při kreslení figury."""
    global _PLOT_PAPER, _PLOT_BG, _PLOT_TITLE_COLOR, _PLOT_TICK_COLOR, _PLOT_GRID
    light = st.session_state.get("ui_theme") == "light"
    if light:
        paper, bg, title, tick, grid, line = (
            "#F4F7FB", "#FFFFFF", "#121820", "#243040", "#D5DCE6", "#C5D0DE",
        )
        hover_bg, hover_border, hover_font = "#FFFFFF", "#D5DCE6", "#121820"
    else:
        paper, bg, title, tick, grid, line = (
            "rgba(0,0,0,0)", "rgba(0,0,0,0)", "#E9EDF3", "#B8C2D0",
            "rgba(255,255,255,0.05)", "rgba(255,255,255,0.08)",
        )
        hover_bg, hover_border, hover_font = "#232A36", "#3D4859", "#E9EDF3"
    _PLOT_PAPER = paper
    _PLOT_BG = bg
    _PLOT_TITLE_COLOR = title
    _PLOT_TICK_COLOR = tick
    _PLOT_GRID = grid
    _TICK_AXIS["gridcolor"] = grid
    _TICK_AXIS["linecolor"] = line
    _TICK_AXIS["tickfont"]["color"] = tick
    _HOVER_LABEL["bgcolor"] = hover_bg
    _HOVER_LABEL["bordercolor"] = hover_border
    _HOVER_LABEL["font"]["color"] = hover_font

# Mezera = tisíce, tečka = desetinná (český standard v Plotly)
_PLOT_SEPARATORS = " ."


def _ensure_plot_separators(fig: go.Figure | None) -> go.Figure | None:
    """Jednotné české formátování čísel na osách a v hoveru."""
    if fig is not None:
        fig.update_layout(separators=_PLOT_SEPARATORS)
    return fig


def _tight_yaxis_range(
    *series: pd.Series | list | None,
    padding_ratio: float = 0.15,
    min_relative_span: float = 0.003,
) -> tuple[float, float] | None:
    """
    Rozsah osy Y podle min/max dat (bez nuly), aby byly vidět denní výkyvy.
    Při téměř ploché křivce rozšíří rozsah kolem středu (min. podíl od střední hodnoty).
    """
    vals: list[float] = []
    for s in series:
        if s is None:
            continue
        arr = pd.Series(s).dropna().astype(float)
        if arr.empty:
            continue
        vals.extend(arr.tolist())
    if not vals:
        return None
    lo, hi = min(vals), max(vals)
    span = hi - lo
    mid = (hi + lo) / 2.0
    min_span = max(abs(mid) * min_relative_span, 1e-6)
    if span < min_span:
        lo, hi = mid - min_span / 2.0, mid + min_span / 2.0
        span = min_span
    pad = span * padding_ratio
    return lo - pad, hi + pad


def _apply_financial_y_axis(fig: go.Figure, df: pd.DataFrame, y_col: str) -> go.Figure:
    """Osa Y bez nuly — dynamický rozsah dle min/max zobrazených dat (+ malá rezerva)."""
    if df is None or df.empty or y_col not in df.columns:
        return fig
    series = pd.to_numeric(df[y_col], errors="coerce").dropna()
    if series.empty:
        return fig
    y_min, y_max = float(series.min()), float(series.max())
    if y_min == y_max:
        pad = max(abs(y_min) * 0.02, 1.0)
        y_min -= pad
        y_max += pad
    else:
        span = y_max - y_min
        pad = span * 0.06
        y_min -= pad
        y_max += pad
    fig.update_yaxes(
        autorange=False,
        range=[y_min, y_max],
        rangemode="normal",
        showgrid=True,
        zeroline=False,
        tickformat=",.2f",
    )
    return fig


# Klouzavé průměry: (sloupec, popisek, barva, styl čáry) — jemné, ať nepřebíjí cenu
# Barvy záměrně odlišné od zásob LME (tyrkysová) i cenových křivek (oranžová/zelená/šedá)
_SMA_STYLES = [
    ("SMA20", "SMA 20d", "#7DB8FF", "dot"),
    ("SMA50", "SMA 50d", "#A78BFA", "dash"),
]


def _add_sma_columns(df: pd.DataFrame, price_col: str = "Close") -> pd.DataFrame:
    """Přidá SMA20/SMA50 z cenového sloupce (volat PŘED ořezem období, ať jsou průměry přesné)."""
    out = df.copy()
    s = pd.to_numeric(out[price_col], errors="coerce")
    out["SMA20"] = s.rolling(window=20, min_periods=1).mean()
    out["SMA50"] = s.rolling(window=50, min_periods=1).mean()
    return out


def _sma_extra_traces(df: pd.DataFrame | None) -> list[dict]:
    """Sestaví extra_traces s SMA řadami pro grafové funkce."""
    if df is None or df.empty:
        return []
    return [
        {"y": df[col], "name": name, "color": color, "width": 1.4, "dash": dash}
        for col, name, color, dash in _SMA_STYLES
        if col in df.columns
    ]


def metal_price_history_figure(
    df: pd.DataFrame,
    title: str,
    color: str,
    y_col: str = "Close",
    y_label: str = "USD/t",
    height: int = 320,
    extra_traces: list[dict] | None = None,
) -> go.Figure | None:
    """Profesionální čárový graf ceny kovu (Plotly Express) s dynamickou osou Y."""
    if df is None or df.empty or y_col not in df.columns:
        return None

    plot_df = df.copy()
    if "Date" in plot_df.columns:
        plot_df["Date"] = pd.to_datetime(plot_df["Date"])
    plot_df = plot_df.sort_values("Date").reset_index(drop=True)

    fig = px.line(
        plot_df,
        x="Date",
        y=y_col,
        title=title,
        labels={"Date": "Datum", y_col: y_label},
    )
    fig.update_traces(
        line_color=color,
        line_width=2.5,
        name="Cena",
        showlegend=bool(extra_traces),
        hovertemplate=(
            f"<b>%{{x|%d.%m.%Y}}</b><br>{y_label}: %{{y:,.2f}}<extra></extra>"
        ),
    )

    if extra_traces:
        for tr in extra_traces:
            fig.add_trace(go.Scatter(
                x=plot_df["Date"],
                y=tr["y"],
                mode="lines",
                name=tr.get("name", ""),
                line=dict(
                    color=tr.get("color", "#94a3b8"),
                    width=tr.get("width", 1.5),
                    dash=tr.get("dash", "dot"),
                ),
                hovertemplate=(
                    f"<b>%{{x|%d.%m.%Y}}</b><br>{tr.get('name', '')}: %{{y:,.2f}}<extra></extra>"
                ),
            ))

    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        height=height,
        margin=dict(l=12, r=12, t=44, b=12),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=_PLOT_BG,
        title=dict(
            text=title,
            font=dict(family="Inter, system-ui, sans-serif", size=13, color=_PLOT_TITLE_COLOR),
            x=0.02,
            xanchor="left",
        ),
        showlegend=bool(extra_traces),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.06,
            xanchor="right",
            x=1,
            font=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        hovermode="x unified",
        hoverlabel=_HOVER_LABEL,
        xaxis=dict(**_TICK_AXIS, tickformat="%d.%m.%Y", title=None),
    )

    # Rozsah osy Y přes cenu i SMA řady, ať se klouzavé průměry neoříznou
    range_df = plot_df[[y_col]].rename(columns={y_col: "_yr"})
    if extra_traces:
        combined = pd.concat(
            [pd.to_numeric(range_df["_yr"], errors="coerce")]
            + [pd.to_numeric(pd.Series(tr["y"]).reset_index(drop=True), errors="coerce")
               for tr in extra_traces],
            ignore_index=True,
        )
        range_df = pd.DataFrame({"_yr": combined})
    _apply_financial_y_axis(fig, range_df, "_yr")
    return fig


def _metal_history_table_df(
    df: pd.DataFrame,
    price_col: str = "Close",
    y_unit: str = "USD/t",
) -> pd.DataFrame:
    """Tabulka historie — nejnovější záznamy nahoře."""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "Date" in out.columns:
        out["Date"] = pd.to_datetime(out["Date"])
        out = out.sort_values("Date", ascending=False)
    rename: dict[str, str] = {
        "Date": "Datum",
        price_col: f"Cena ({y_unit})",
    }
    if "Stock" in out.columns:
        rename["Stock"] = "Zásoby (t)"
    keep = [c for c in ["Date", "Stock", price_col] if c in out.columns]
    out = out[keep].rename(columns=rename)
    if "Datum" in out.columns:
        out["Datum"] = out["Datum"].dt.strftime("%d.%m.%Y")
    return out.reset_index(drop=True)


def _render_metal_history_with_tabs(
    df: pd.DataFrame | None,
    chart_title: str,
    color: str,
    y_unit: str,
    price_col: str = "Close",
    source_note: str = "",
    is_dual: bool = False,
    extra_traces: list[dict] | None = None,
) -> None:
    """Graf + surová data v záložkách pro jeden kov."""
    if df is None or df.empty:
        st.markdown(
            '<div class="error-box">Historická data nejsou k dispozici</div>',
            unsafe_allow_html=True,
        )
        return

    period_lbl = get_chart_period_label()
    graph_title = f"{chart_title} — {period_lbl}"
    if source_note:
        graph_title += f" · {source_note}"

    view_key = "mh_" + "".join(ch.lower() if ch.isalnum() else "_" for ch in chart_title)[:40]
    view = st.segmented_control(
        "Zobrazení",
        options=["📈 Graf", "🗄️ Tabulka dat"],
        default="📈 Graf",
        key=view_key,
        label_visibility="collapsed",
    )
    show_table = view == "🗄️ Tabulka dat"

    if not show_table:
        if is_dual:
            fig = interactive_metal_dual_chart(
                df, graph_title, color, y_unit, extra_traces=extra_traces
            )
        else:
            fig = metal_price_history_figure(
                df,
                graph_title,
                color,
                price_col,
                y_unit,
                extra_traces=extra_traces,
            )
        if fig:
            _ensure_plot_separators(fig)
            st.plotly_chart(
                fig,
                use_container_width=True,
                config={
                    "displayModeBar": False,
                    "displaylogo": False,
                    "responsive": True,
                    "scrollZoom": False,
                },
            )
        else:
            st.markdown('<div class="error-box">Graf nelze vykreslit</div>', unsafe_allow_html=True)

    else:
        table_df = _metal_history_table_df(df, price_col, y_unit)
        price_label = f"Cena ({y_unit})"
        col_config = {
            "Datum": st.column_config.TextColumn("Datum", width="medium"),
        }
        if price_label in table_df.columns or "Zásoby (t)" in table_df.columns:
            table_df = table_df.copy()
        if price_label in table_df.columns:
            table_df[price_label] = table_df[price_label].apply(
                lambda x: format_num(x, 2) if pd.notna(x) else "N/A"
            )
            col_config[price_label] = st.column_config.TextColumn(price_label, width="medium")
        if "Zásoby (t)" in table_df.columns:
            table_df["Zásoby (t)"] = table_df["Zásoby (t)"].apply(
                lambda x: format_num(x, 0) if pd.notna(x) else "N/A"
            )
            col_config["Zásoby (t)"] = st.column_config.TextColumn("Zásoby (t)", width="medium")
        st.dataframe(
            table_df,
            use_container_width=True,
            hide_index=True,
            column_config=col_config,
        )


def _chart_table_selected(key: str) -> bool:
    """Stejný přepínač jako u mědi a hliníku. True = tabulka."""
    view = st.segmented_control(
        "Zobrazení",
        options=["📈 Graf", "🗄️ Tabulka dat"],
        default="📈 Graf",
        key=key,
        label_visibility="collapsed",
    )
    return view == "🗄️ Tabulka dat"


def _show_series_table(
    frame: pd.DataFrame | None,
    columns: list[tuple[str, str, int]],
) -> None:
    """Tabulka ke grafu. Nejnovější den nahoře. columns: (sloupec, název, desetinná místa)."""
    if frame is None or frame.empty or "Date" not in frame.columns:
        st.caption("Tabulka je prázdná.")
        return
    out = frame.copy()
    out["Date"] = pd.to_datetime(out["Date"], errors="coerce")
    out = out.dropna(subset=["Date"]).sort_values("Date", ascending=False)
    show = pd.DataFrame({"Datum": out["Date"].dt.strftime("%d.%m.%Y")})
    col_config = {"Datum": st.column_config.TextColumn("Datum", width="medium")}
    for source, label, decimals in columns:
        if source not in out.columns:
            continue
        show[label] = [
            format_num(value, decimals) if pd.notna(value) else ""
            for value in out[source]
        ]
        col_config[label] = st.column_config.TextColumn(label, width="medium")
    if len(show.columns) <= 1:
        st.caption("Tabulka je prázdná.")
        return
    st.dataframe(
        show,
        use_container_width=True,
        hide_index=True,
        column_config=col_config,
    )


def _render_chart_or_table(
    fig: go.Figure | None,
    frame: pd.DataFrame | None,
    columns: list[tuple[str, str, int]],
    key: str,
) -> None:
    """Graf, nebo tabulka stejných čísel."""
    if _chart_table_selected(key):
        _show_series_table(frame, columns)
        return
    if fig is not None:
        _show_plotly(fig)
        return
    st.markdown(
        '<div class="error-box">Graf nelze vykreslit</div>',
        unsafe_allow_html=True,
    )


def interactive_line_chart(
    df: pd.DataFrame,
    title: str,
    color: str = "#3b82f6",
    y_label: str = "",
    height: int = 300,
    y_column: str = "Close",
    extra_traces: list[dict] | None = None,
    show_legend: bool = False,
    tight_yaxis: bool = False,
    y_tickformat: str | None = None,
) -> go.Figure | None:
    """
    Interaktivní čárový graf (plotly.graph_objects) s volitelnými dalšími řadami.
    extra_traces: [{"y": Series/array, "name": str, "color": str, "dash": "solid"|"dot"|...}]
    tight_yaxis: osa Y jen kolem dat (vhodné pro FX — výkyvy v tisícinách).
    """
    if df is None or df.empty or y_column not in df.columns:
        return None

    x_data = df["Date"] if "Date" in df.columns else df.index
    fig = go.Figure()

    r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
    scatter_fill: str | None = "tozeroy"
    scatter_fillcolor = f"rgba({r},{g},{b},0.08)"
    if tight_yaxis:
        scatter_fill = None
        scatter_fillcolor = None

    fig.add_trace(go.Scatter(
        x=x_data,
        y=df[y_column],
        mode="lines",
        name=title.split("—")[0].strip() if "—" in title else "Cena",
        line=dict(color=color, width=2.2, shape="spline", smoothing=0.8),
        fill=scatter_fill,
        fillcolor=scatter_fillcolor,
        hovertemplate=f"<b>%{{x|%d.%m.%Y}}</b><br>{y_label}: %{{y:,.4f}}<extra></extra>",
    ))

    if extra_traces:
        for tr in extra_traces:
            fig.add_trace(go.Scatter(
                x=x_data,
                y=tr["y"],
                mode="lines",
                name=tr.get("name", ""),
                line=dict(
                    color=tr.get("color", "#94a3b8"),
                    width=tr.get("width", 1.8),
                    dash=tr.get("dash", "dot"),
                ),
                hovertemplate=f"<b>%{{x|%d.%m.%Y}}</b><br>{tr.get('name', '')}: %{{y:,.4f}}<extra></extra>",
            ))

    y_series = [df[y_column]]
    if extra_traces:
        y_series.extend(tr.get("y") for tr in extra_traces)
    y_range = _tight_yaxis_range(*y_series) if tight_yaxis else None
    default_tick = ",.4f" if tight_yaxis else ",.2f"
    yaxis_layout = dict(**_TICK_AXIS, tickformat=y_tickformat or default_tick)
    if y_range is not None:
        yaxis_layout["range"] = list(y_range)

    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        title=dict(text=title, font=dict(family="Inter, system-ui, sans-serif", size=13, color=_PLOT_TITLE_COLOR), y=0.97),
        height=height,
        margin=dict(l=10, r=10, t=42 if show_legend else 36, b=12),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=_PLOT_BG,
        showlegend=show_legend,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.08,
            xanchor="right",
            x=1,
            font=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ) if show_legend else None,
        xaxis=dict(**_TICK_AXIS, tickformat="%b %y"),
        yaxis=yaxis_layout,
        hoverlabel=_HOVER_LABEL,
        hovermode="x unified",
    )
    return fig


def interactive_metal_dual_chart(
    df: pd.DataFrame,
    title: str,
    price_color: str = "#f97316",
    y_price_label: str = "USD/t",
    height: int = 320,
    extra_traces: list[dict] | None = None,
) -> go.Figure | None:
    """
    Graf LME Cash-Settlement (osa Y vlevo) + LME Stock (osa Y vpravo).
    Obě osy jsou dynamicky oříznuty na min/max s 2% rezervou.
    extra_traces: [{"y": Series, "name": str, "color": str, "dash": str, "width": float}]
    — vykreslí se na primární cenové ose (např. SMA20/SMA50).
    """
    if df is None or df.empty or "Close" not in df.columns:
        return None

    x_data = df["Date"]
    r, g, b = int(price_color[1:3], 16), int(price_color[3:5], 16), int(price_color[5:7], 16)
    fig = go.Figure()

    # 1. Výpočet limitů pro cenu — včetně extra řad (SMA), ať se neoříznou
    price_s = pd.to_numeric(df["Close"], errors="coerce").dropna()
    if price_s.empty:
        return None
    range_series = [price_s]
    if extra_traces:
        range_series.extend(
            pd.to_numeric(pd.Series(tr["y"]).reset_index(drop=True), errors="coerce").dropna()
            for tr in extra_traces
        )
    range_all = pd.concat(range_series, ignore_index=True)
    p_min, p_max = float(range_all.min()), float(range_all.max())
    p_pad = (p_max - p_min) * 0.02 if p_max > p_min else p_max * 0.02
    if p_pad == 0:
        p_pad = 1.0

    # 2. Vykreslení křivky ceny (LME Cash-Settlement)
    fig.add_trace(go.Scatter(
        x=x_data,
        y=df["Close"],
        mode="lines",
        name="LME Cash-Settlement",
        yaxis="y",
        line=dict(color=price_color, width=2.2, shape="spline", smoothing=0.8),
        fill="tozeroy",
        fillcolor=f"rgba({r},{g},{b},0.08)",
        hovertemplate=(
            f"<b>%{{x|%d.%m.%Y}}</b><br>{y_price_label}: %{{y:,.2f}}<extra></extra>"
        ),
    ))

    # 2b. Extra řady na primární ose (klouzavé průměry apod.)
    if extra_traces:
        for tr in extra_traces:
            fig.add_trace(go.Scatter(
                x=x_data,
                y=tr["y"],
                mode="lines",
                name=tr.get("name", ""),
                yaxis="y",
                line=dict(
                    color=tr.get("color", "#94a3b8"),
                    width=tr.get("width", 1.5),
                    dash=tr.get("dash", "dot"),
                ),
                hovertemplate=(
                    f"<b>%{{x|%d.%m.%Y}}</b><br>{tr.get('name', '')}: %{{y:,.2f}}<extra></extra>"
                ),
            ))

    # 3. Zpracování limitů a křivky pro zásoby (LME Stock)
    has_stock = "Stock" in df.columns and df["Stock"].notna().any()
    y2_axis = None
    if has_stock:
        stock_s = pd.to_numeric(df["Stock"], errors="coerce").dropna()
        s_min, s_max = float(stock_s.min()), float(stock_s.max())
        s_pad = (s_max - s_min) * 0.02 if s_max > s_min else s_max * 0.02
        if s_pad == 0:
            s_pad = 100.0

        # Zásoby: plná tyrkysová čára, barevně sladěná s pravou osou — jasně
        # odlišitelná od přerušovaných SMA průměrů na cenové ose
        fig.add_trace(go.Scatter(
            x=x_data,
            y=df["Stock"],
            mode="lines",
            name="Zásoby LME (t)",
            yaxis="y2",
            opacity=0.65,
            line=dict(color="#2DD4BF", width=1.6),
            hovertemplate="<b>%{x|%d.%m.%Y}</b><br>Zásoby: %{y:,.0f} t<extra></extra>",
        ))

        y2_axis = dict(
            title=dict(text="Zásoby (t)", font=dict(size=10, color="#2DD4BF")),
            overlaying="y",
            side="right",
            showgrid=False,
            tickfont=dict(family="IBM Plex Mono, monospace", size=10, color="#2DD4BF"),
            tickformat=",.0f",
            range=[s_min - s_pad, s_max + s_pad],
            autorange=False,
        )

    # 4. Sestavení finálního layoutu s pevnými limity
    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        title=dict(text=title, font=dict(family="Inter, system-ui, sans-serif", size=13, color=_PLOT_TITLE_COLOR), y=0.98),
        height=height,
        margin=dict(l=10, r=10, t=48, b=12),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=_PLOT_BG,
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.1,
            xanchor="right",
            x=1,
            font=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        xaxis=dict(**_TICK_AXIS, tickformat="%b %y"),
        yaxis=dict(
            **_TICK_AXIS,
            tickformat=",.0f",
            title=dict(text=y_price_label, standoff=8),
            range=[p_min - p_pad, p_max + p_pad],
            autorange=False,
        ),
        yaxis2=y2_axis,
        hoverlabel=_HOVER_LABEL,
        hovermode="x unified",
    )
    return fig


def _render_wm_metal_history_chart(
    metal_key: str,
    chart_title: str,
    color: str,
) -> None:
    """Vykreslí westmetall historii mědi/hliníku nebo zobrazí chybu."""
    period_lbl = get_chart_period_label()
    ccy = get_display_currency()
    y_unit = f"{ccy}/t"
    url = WM_HISTORY_URLS[metal_key]

    full = fetch_westmetall_history(url)
    if full is None:
        st.warning("Chyba načítání dat z Westmetallu")
        st.markdown(
            '<div class="error-box">Chyba načítání dat z Westmetallu</div>',
            unsafe_allow_html=True,
        )
        return

    if ccy == "EUR" and not get_eurusd_rate():
        st.warning("Chyba načítání dat z Westmetallu — chybí kurz EUR/USD pro přepočet.")
        st.markdown(
            '<div class="error-box">Chyba načítání dat z Westmetallu</div>',
            unsafe_allow_html=True,
        )
        return

    # SMA počítáme z plné (převedené) historie, teprve potom ořez na zvolené období
    conv = _add_sma_columns(apply_currency_to_df(full.copy()))
    plot = filter_wm_history_by_period(conv)
    if plot is None or plot.empty:
        st.warning("Chyba načítání dat z Westmetallu")
        st.markdown(
            '<div class="error-box">Chyba načítání dat z Westmetallu</div>',
            unsafe_allow_html=True,
        )
        return

    _render_metal_history_with_tabs(
        plot,
        chart_title,
        color,
        y_unit,
        price_col="Close",
        source_note="Westmetall",
        is_dual=True,
        extra_traces=_sma_extra_traces(plot),
    )


def interactive_oil_chart(
    df: pd.DataFrame,
    title: str,
    color: str = "#f59e0b",
    height: int = 300,
) -> go.Figure | None:
    """Brent graf — SMA 20/50 musí být ve `df` spočítané z plné historie před ořezem."""
    if df is None or df.empty:
        return None
    return interactive_line_chart(
        df,
        title,
        color=color,
        y_label=oil_unit_label(),
        height=height,
        extra_traces=_sma_extra_traces(df),
        show_legend=True,
    )


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  HLAVNÍ RENDEROVACÍ FUNKCE
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

# Po kolika obchodních dnech bez běhu robota zobrazit varování
_ROBOT_STALE_BDAYS = 2
# Prahy ranního briefingu (jen tržní data — žádné interní nákupy)
_ALERT_METAL_7D_PCT = 3.0
_ALERT_CHINA_CHEAP_PCT = -2.0
_ALERT_CHINA_RICH_PCT = 5.0
_ALERT_BRENT_DAY_PCT = 3.0
_ALERT_EURCZK_7D_PCT = 1.5


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _load_robot_payload() -> dict | None:
    """Načte robot_data.json (CCMN, Yahoo spot, _ts, volitelně _health)."""
    try:
        import json
        with open("robot_data.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def _robot_last_run() -> str | None:
    """Čas posledního běhu data robota (ISO string kvůli cache serializaci)."""
    data = _load_robot_payload()
    if data and data.get("_ts"):
        try:
            return str(pd.Timestamp(data["_ts"]))
        except Exception:
            pass
    try:
        df = pd.read_csv("robot_history.csv", parse_dates=["Date"])
        if not df.empty:
            return str(pd.Timestamp(df["Date"].max()))
    except Exception:
        pass
    return None


def _robot_stale_bdays() -> int | None:
    """Obchodní dny od posledního běhu robota; None = soubor chybí."""
    last_str = _robot_last_run()
    if last_str is None:
        return None
    last = pd.Timestamp(last_str)
    today = now_prague().date()
    return len(pd.bdate_range(last.date() + timedelta(days=1), today))


def _expected_cnb_date(now: datetime | None = None):
    """Očekávané datum ČNB lístku (před ~15:00 ještě předchozí pracovní den)."""
    now = now or now_prague()
    d = now.date()
    if d.weekday() >= 5:
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d
    if now.hour < 15:
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return d


def _parse_cnb_date(date_str: str):
    try:
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y").date()
    except (TypeError, ValueError):
        return None


def _close_trend_pct(df: pd.DataFrame | None, days: int) -> float | None:
    """% změna Close za N dní."""
    try:
        if df is None or df.empty or "Close" not in df.columns or "Date" not in df.columns:
            return None
        out = df.dropna(subset=["Close"]).sort_values("Date")
        last_date = out["Date"].iloc[-1]
        last = float(out["Close"].iloc[-1])
        past = out[out["Date"] <= last_date - pd.Timedelta(days=days)]
        if past.empty:
            return None
        ref = float(past["Close"].iloc[-1])
        if ref == 0:
            return None
        return (last / ref - 1.0) * 100.0
    except Exception:
        return None


def _collect_health_alerts(
    wm_data: dict | None,
    cnb: dict | None,
    oil: dict | None,
) -> list[tuple[str, str, str]]:
    """Výpadky zdrojů. (severity, titulek, text) — error / warning."""
    alerts: list[tuple[str, str, str]] = []
    robot = _load_robot_payload()
    stale = _robot_stale_bdays()

    if stale is None:
        alerts.append((
            "error",
            "Data robota chybí",
            "robot_data.json / robot_history.csv se nenašly. "
            "Čína (CCMN), ropa a část FX grafů nepojedou. "
            "Zkontroluj GitHub Action data_robot.yml.",
        ))
    elif stale > _ROBOT_STALE_BDAYS:
        last_str = _robot_last_run()
        last_fmt = pd.Timestamp(last_str).strftime("%d.%m.%Y %H:%M") if last_str else "?"
        alerts.append((
            "error",
            "Data robota jsou stará",
            f"{stale} obchodních dní od posledního běhu ({last_fmt}). "
            "Action pravděpodobně padá — CCMN a Yahoo v aplikaci nejsou živé scrape.",
        ))

    if robot:
        health = robot.get("_health") if isinstance(robot.get("_health"), dict) else {}
        ccmn = robot.get("ccmn") or {}
        if not ccmn.get("copper") or health.get("ccmn_copper") is False:
            alerts.append((
                "error",
                "CCMN měď nedostupná",
                "Robot nenačetl 1#铜 z ccmn.cn — spread Čína vs LME u mědi je N/A. "
                "HTML webu se mohlo změnit.",
            ))
        if not ccmn.get("aluminum") or health.get("ccmn_aluminum") is False:
            alerts.append((
                "error",
                "CCMN hliník nedostupný",
                "Robot nenačetl A00铝 z ccmn.cn.",
            ))
        yf_spot = robot.get("yf_spot") or {}
        if not yf_spot.get("BZ=F") or health.get("brent") is False:
            alerts.append((
                "warning",
                "Brent (Yahoo) výpadek",
                "BZ=F v robot_data.json chybí — proxy plastů i karta ropy budou N/A.",
            ))
        if not yf_spot.get("EURUSD=X") or health.get("eurusd") is False:
            alerts.append((
                "warning",
                "EUR/USD výpadek",
                "Bez EURUSD=X nejde přepočítat kovy do EUR.",
            ))

    live_cu = wm_data and isinstance(wm_data.get("copper"), dict) and not wm_data["copper"].get("stale")
    live_al = wm_data and isinstance(wm_data.get("aluminum"), dict) and not wm_data["aluminum"].get("stale")
    has_cu = bool(wm_data and "copper" in wm_data)
    has_al = bool(wm_data and "aluminum" in wm_data)
    if not has_cu and not has_al:
        alerts.append((
            "error",
            "Westmetall LME výpadek",
            "Živý scrape westmetall.com nevrátil měď ani hliník a nejde vzít ani poslední settlement. "
            "Ceny LME v kartách budou N/A — to není záloha z robota.",
        ))
    elif wm_data.get("_stale") or not live_cu or not live_al:
        asof = str((wm_data or {}).get("_settlement_cs") or "").strip() or "poslední známý den"
        alerts.append((
            "warning",
            "LME dnes bez settlementu",
            f"Westmetall i LME teď nemají dnešní Cash (svátek / ještě nevyšlo). "
            f"Karty ukazují poslední oficiální settlement {asof} — pořád Westmetall, ne robot.",
        ))

    if not cnb:
        alerts.append((
            "error",
            "ČNB kurzovní lístek nedostupný",
            "Bez ČNB nejde spočítat landed cost ani přepočet CCMN (CNY→USD).",
        ))
    else:
        if "CNY" not in cnb or "USD" not in cnb:
            alerts.append((
                "error",
                "ČNB: chybí CNY nebo USD",
                "Spread Čína vs LME nelze spočítat.",
            ))
        cnb_d = _parse_cnb_date(str(cnb.get("_date", "")))
        expected = _expected_cnb_date()
        if cnb_d and cnb_d < expected:
            alerts.append((
                "warning",
                "ČNB lístek není dnešní",
                f"Načteno {cnb_d.strftime('%d.%m.%Y')}, očekáváno {expected.strftime('%d.%m.%Y')}.",
            ))

    if oil is None or "brent" not in (oil or {}):
        if not any(a[1].startswith("Brent") for a in alerts):
            alerts.append((
                "warning",
                "Brent nedostupný",
                "Yahoo/robot nevrátil BZ=F.",
            ))

    return alerts


def _collect_move_alerts(
    cu_7d: float | None,
    al_7d: float | None,
    cu_spread_pct: float | None,
    brent_day_pct: float | None,
    eur_7d: float | None,
    eurcny_7d: float | None = None,
    eurcny_gap: float | None = None,
) -> list[tuple[str, str, str]]:
    """Pohyby trhu nad prahem — jen veřejné indexy."""
    alerts: list[tuple[str, str, str]] = []

    def metal_move(name: str, pct: float | None) -> None:
        if pct is None:
            return
        if abs(pct) >= _ALERT_METAL_7D_PCT:
            smer = "nahoru" if pct > 0 else "dolů"
            alerts.append((
                "warning",
                f"{name} 7D {smer} {pct:+.1f} %",
                f"Práh ±{_ALERT_METAL_7D_PCT:.0f} % za 7 dní (LME Cash, Westmetall).",
            ))

    metal_move("Měď", cu_7d)
    metal_move("Hliník", al_7d)

    if cu_spread_pct is not None:
        if cu_spread_pct <= _ALERT_CHINA_CHEAP_PCT:
            alerts.append((
                "warning",
                f"Čína levnější než LME ({cu_spread_pct:+.1f} %)",
                "CCMN spot měď vs LME Cash. Spread je tržní, ne vaše nákupní cena.",
            ))
        elif cu_spread_pct >= _ALERT_CHINA_RICH_PCT:
            alerts.append((
                "warning",
                f"Čína dražší než LME ({cu_spread_pct:+.1f} %)",
                "CCMN spot měď vs LME Cash.",
            ))

    if brent_day_pct is not None and abs(brent_day_pct) >= _ALERT_BRENT_DAY_PCT:
        alerts.append((
            "warning",
            f"Brent denní pohyb {brent_day_pct:+.1f} %",
            f"Práh ±{_ALERT_BRENT_DAY_PCT:.0f} % (BZ=F). Proxy plastů se hýbe se zpožděním.",
        ))

    if eur_7d is not None and abs(eur_7d) >= _ALERT_EURCZK_7D_PCT:
        alerts.append((
            "warning",
            f"EUR/CZK 7D {eur_7d:+.1f} %",
            f"Práh ±{_ALERT_EURCZK_7D_PCT:.1f} % (Yahoo EURCZK=X).",
        ))

    if eurcny_7d is not None and abs(eurcny_7d) >= _ALERT_EURCNY_7D_PCT:
        smer = "víc jüanů za euro" if eurcny_7d > 0 else "míň jüanů za euro"
        alerts.append((
            "warning",
            f"EUR/CNY 7D {eurcny_7d:+.1f} %",
            f"{smer}. Práh ±{_ALERT_EURCNY_7D_PCT:.1f} % (ECB).",
        ))

    if eurcny_gap is not None and abs(eurcny_gap) >= _ALERT_EURCNY_GAP_PCT:
        alerts.append((
            "warning",
            f"EUR/CNY ECB a Čína se liší o {abs(eurcny_gap):.2f} %",
            f"Stejný den. Práh ±{_ALERT_EURCNY_GAP_PCT:.1f} %.",
        ))

    rsi_cu = _metal_rsi_value("copper")
    if rsi_cu is not None:
        if rsi_cu >= 70:
            alerts.append((
                "warning",
                f"Měď RSI {rsi_cu:.0f} — překoupeno",
                "Westmetall, RSI 14. Orientační signál, ne pokyn k nákupu.",
            ))
        elif rsi_cu <= 30:
            alerts.append((
                "warning",
                f"Měď RSI {rsi_cu:.0f} — přeprodáno",
                "Westmetall, RSI 14. Orientační signál, ne pokyn k nákupu.",
            ))
    return alerts


def _briefing_tile(label: str, value: str, sub: str, state: str) -> str:
    return (
        f'<div class="briefing-tile {state}">'
        f'<div class="bl">{label}</div>'
        f'<div class="bv">{value}</div>'
        f'<div class="bs">{sub}</div>'
        f"</div>"
    )


def _alert_banner(kind: str, title: str, body: str) -> str:
    cls = {"error": "error-box", "warning": "warning-box", "ok": "success-box"}[kind]
    return (
        f'<div class="{cls}" style="margin:6px 0;text-align:left;">'
        f"<strong>{title}</strong> — {body}</div>"
    )


def render_morning_briefing() -> None:
    """Ranní strip + alerty výpadků a pohybů trhu (žádná interní data)."""
    wm_data = fetch_westmetall()
    cnb = fetch_cnb_rates()
    oil = fetch_oil_data()
    ccy = get_display_currency()

    cu_usd, _, _ = resolve_metal_price("copper", wm_data)
    al_usd, _, _ = resolve_metal_price("aluminum", wm_data)
    cu_disp = usd_to_display(cu_usd, ccy)
    al_disp = usd_to_display(al_usd, ccy)
    cu_7d = _wm_trend_pct("copper", 7)
    al_7d = _wm_trend_pct("aluminum", 7)
    china_usd, _, _ = get_ccmn_china_usd("copper")
    cu_spread = _ccmn_vs_lme_spread_pct(china_usd, cu_usd) if china_usd and cu_usd else None
    brent = (oil or {}).get("brent") or {}
    brent_px = brent.get("price")
    brent_day = brent.get("delta_pct")
    eur_info = (cnb or {}).get("EUR")
    usd_info = (cnb or {}).get("USD")
    eur_7d = _close_trend_pct(_yf_history("EURCZK=X"), 7)
    eurcny_frame, _eurcny_long = load_eurcny_history()
    eurcny_7d = _close_trend_pct(_eurcny_close_frame(eurcny_frame), 7)
    eurcny_gap = _eurcny_gap_pct(eurcny_frame)

    def _tile_state(ok: bool, warn: bool = False) -> str:
        if not ok:
            return "bad"
        if warn:
            return "warn"
        return "ok"

    cu_sub = "7D N/A" if cu_7d is None else f"7D {cu_7d:+.1f} %"
    al_sub = "7D N/A" if al_7d is None else f"7D {al_7d:+.1f} %"
    if cu_spread is None:
        spread_val, spread_sub, spread_ok = "N/A", "CCMN vs LME", False
    else:
        spread_val = f"{cu_spread:+.1f} %"
        spread_sub = t("CCMN měď vs LME")
        spread_ok = True
    eur_sub = f"ČNB {(cnb or {}).get('_date', '')}".strip()
    if eur_7d is not None:
        eur_sub = f"7D {eur_7d:+.1f} % · {eur_sub}"
    brent_sub = "Yahoo BZ=F"
    if brent_day is not None:
        brent_sub = f"den {brent_day:+.1f} % · {brent_sub}"

    stale = _robot_stale_bdays()
    health = _collect_health_alerts(wm_data, cnb, oil)
    moves = _collect_move_alerts(
        cu_7d, al_7d, cu_spread, brent_day, eur_7d, eurcny_7d, eurcny_gap,
    )
    has_error = any(k == "error" for k, _, _ in health)

    tiles = [
        _briefing_tile(
            f"{t('Měď LME')} · {ccy}",
            format_num(cu_disp, 0) if cu_disp is not None else "N/A",
            cu_sub,
            _tile_state(cu_disp is not None, cu_7d is not None and abs(cu_7d) >= _ALERT_METAL_7D_PCT),
        ),
        _briefing_tile(
            f"{t('Hliník LME')} · {ccy}",
            format_num(al_disp, 0) if al_disp is not None else "N/A",
            al_sub,
            _tile_state(al_disp is not None, al_7d is not None and abs(al_7d) >= _ALERT_METAL_7D_PCT),
        ),
        _briefing_tile(
            t("Čína vs LME"),
            spread_val,
            spread_sub,
            _tile_state(
                spread_ok,
                spread_ok and (
                    cu_spread <= _ALERT_CHINA_CHEAP_PCT or cu_spread >= _ALERT_CHINA_RICH_PCT
                ),
            ),
        ),
        _briefing_tile(
            "EUR/CZK",
            f"{eur_info['rate']:.4f}" if eur_info else "N/A",
            eur_sub or "ČNB",
            _tile_state(bool(eur_info), eur_7d is not None and abs(eur_7d) >= _ALERT_EURCZK_7D_PCT),
        ),
        _briefing_tile(
            "USD/CZK",
            f"{usd_info['rate']:.4f}" if usd_info else "N/A",
            f"ČNB {(cnb or {}).get('_date', '')}".strip() or "ČNB",
            _tile_state(bool(usd_info)),
        ),
        _briefing_tile(
            "Brent",
            f"${brent_px:.2f}" if brent_px is not None else "N/A",
            brent_sub,
            _tile_state(
                brent_px is not None,
                brent_day is not None and abs(brent_day) >= _ALERT_BRENT_DAY_PCT,
            ),
        ),
    ]

    status_bits = []
    if has_error:
        status_bits.append(t("zdroj v chybě"))
    elif health:
        status_bits.append(t("zdroj varování"))
    else:
        status_bits.append(t("zdroje OK"))
    if moves:
        status_bits.append(f"{len(moves)} {t('pohyb trhu')}")
    if stale is not None and stale <= _ROBOT_STALE_BDAYS:
        last_str = _robot_last_run()
        if last_str:
            status_bits.append(f"robot {pd.Timestamp(last_str).strftime('%d.%m. %H:%M')}")

    st.markdown(
        "<div style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;margin:8px 0 6px 0;'>"
        f"{t('Ranní briefing')} · {' · '.join(status_bits)}</div>"
        f'<div class="briefing-grid">{"".join(tiles)}</div>',
        unsafe_allow_html=True,
    )

    for kind, title, body in health:
        st.markdown(_alert_banner(kind, title, body), unsafe_allow_html=True)
    for kind, title, body in moves:
        st.markdown(_alert_banner(kind, title, body), unsafe_allow_html=True)
    if not health and not moves:
        st.markdown(
            _alert_banner(
                "ok",
                t("Zdroje v pořádku"),
                "Westmetall, ČNB i robot odpovídají. Žádný pohyb nad prahem "
                f"(Cu/Al 7D ±{_ALERT_METAL_7D_PCT:.0f} %, Čína vs LME "
                f"{_ALERT_CHINA_CHEAP_PCT:.0f}…+{_ALERT_CHINA_RICH_PCT:.0f} %, "
                f"EUR/CNY 7D ±{_ALERT_EURCNY_7D_PCT:.0f} %).",
            ),
            unsafe_allow_html=True,
        )
    st.caption(
        t(
            "Jen veřejné trhy (LME Westmetall, CCMN, ČNB, Yahoo). "
            "Interní nákupy a zásilky sem nepatří."
        )
    )


def render_header() -> None:
    """Vykreslí animované záhlaví dashboardu."""
    now = now_prague()
    logo_uri = _logo_data_uri()
    logo_html = (
        f'<div class="dash-logo"><img src="{logo_uri}" alt="pbcable s.r.o."></div>'
        if logo_uri else ""
    )
    show_henry = st.session_state.get(_SESSION_ROLE) != "supplier"
    henry_href, henry_label = _henry_telegram_link()
    henry_url = html.escape(henry_href, quote=True)
    henry_chip = (
        f'<a class="henry-chip" href="{henry_url}" target="_blank" '
        f'rel="noopener noreferrer">{html.escape(henry_label)}</a>'
        if show_henry else ""
    )
    # Bez odsazení — Streamlit by z mezer udělal code block (hlavně bez loga).
    header_html = (
        '<div class="dash-header"><div class="dash-header-content">'
        f'<div class="dash-brand">{logo_html}'
        '<div>'
        f'<div class="dash-title">{t("Kabelářský dashboard")}</div>'
        '</div></div>'
        f'<div class="dash-meta">{henry_chip}'
        f'<div class="dash-timestamp"><strong>{t("Poslední aktualizace")}</strong><br>'
        f'{now.strftime("%d.%m.%Y %H:%M")}</div></div></div></div>'
    )
    st.markdown(header_html, unsafe_allow_html=True)

    with st.container(key="refresh_row"):
        c1, c2, _gap = st.columns([1.15, 1.05, 4.75])
        with c1:
            if st.button(t("🔄  Obnovit data"), use_container_width=True):
                st.cache_data.clear()
                st.session_state.pop("_sidebar_csv_ready", None)
                st.rerun()
        with c2:
            if st.button(t("Odhlásit"), use_container_width=True):
                _logout()


def render_global_controls() -> tuple[str, str]:
    """Globální přepínač měny (USD/EUR) a období grafů (1W–1Y)."""
    if "display_currency" not in st.session_state:
        st.session_state.display_currency = "USD"
    if "chart_period_yf" not in st.session_state:
        st.session_state.chart_period_yf = "3mo"
        st.session_state.chart_period_label = "3M"

    eurusd = get_eurusd_rate()
    if st.session_state.display_currency == "EUR" and not eurusd:
        st.warning(
            t(
                "Přepočet na EUR není k dispozici — chybí kurz EUR a USD na lístku ČNB. "
                "Ceny v EUR se zobrazí jako N/A."
            )
        )

    st.markdown('<div class="currency-bar">', unsafe_allow_html=True)
    c_cur, c_per, c_info = st.columns([1.6, 2.4, 2.8])
    with c_cur:
        st.markdown(
            f'<div class="currency-bar-label">{t("Zobrazovací měna")}</div>',
            unsafe_allow_html=True,
        )
        choice = st.segmented_control(
            "Měna",
            options=["USD", "EUR"],
            default=st.session_state.display_currency,
            key="global_currency_seg",
            label_visibility="collapsed",
        )
        if choice:
            st.session_state.display_currency = choice
    with c_per:
        st.markdown(
            f'<div class="currency-bar-label">{t("Období grafů")}</div>',
            unsafe_allow_html=True,
        )
        period_labels = list(CHART_PERIODS.keys())
        p_choice = st.segmented_control(
            "Období",
            options=period_labels,
            default=st.session_state.chart_period_label,
            key="global_period_seg",
            label_visibility="collapsed",
        )
        if p_choice:
            st.session_state.chart_period_label = p_choice
            st.session_state.chart_period_yf = CHART_PERIODS[p_choice]
    with c_info:
        eurusd_src = "ČNB" if cnb_cross("EUR", "USD") else "Yahoo"
        rate_txt = (
            f"EUR/USD ({eurusd_src}): <strong style='color:#0D6EFD;'>{eurusd:.4f}</strong>"
            if eurusd
            else f"EUR/USD: <strong style='color:#ef4444;'>{t('nedostupný')}</strong>"
        )
        hint_sources = t(
            "LME Cash, zásoby &amp; historie měď/hliník: <strong>Westmetall</strong> · "
            "Kurzy CZK: <strong>ČNB</strong> · ostatní grafy: <strong>Yahoo</strong>"
        )
        st.markdown(
            f'<div class="currency-bar-hint">{rate_txt}<br>{hint_sources}</div>',
            unsafe_allow_html=True,
        )
    st.markdown("</div>", unsafe_allow_html=True)
    return st.session_state.display_currency, st.session_state.chart_period_yf


# ──────────────────────────────────────────────────────────────────────────────
#  SEKCE 1: METALY
# ──────────────────────────────────────────────────────────────────────────────

# Minimální počet CCMN bodů v zobrazeném období, aby se graf přepnul
# ze zástupného COMEX proxy na skutečná čínská (CCMN) data
_MIN_CCMN_POINTS = 10

# Konfigurace korelačních grafů LME vs Čína (proxy) pro jednotlivé kovy
_CORRELATION_METALS = [
    {
        "wm_key": "copper",
        "metal_label": "měď",
        "lme_name": "LME Cu Cash",
        "ccmn_col": "CCMN_Cu",
        "fallback_ticker": "HG=F",
        "fallback_factor": 2204.62,  # USD/lb → USD/t
        "fallback_label": "COMEX HG=F (Proxy) v USD/t",
        "color": "#f97316",
    },
    {
        "wm_key": "aluminum",
        "metal_label": "hliník",
        "lme_name": "LME Al Cash",
        "ccmn_col": "CCMN_Al",
        "fallback_ticker": "ALI=F",
        "fallback_factor": 1.0,  # ALI=F je kótován přímo v USD/t
        "fallback_label": "COMEX ALI=F (Proxy) v USD/t",
        "color": "#A8B2C1",
    },
]


def _render_metal_correlation(cfg: dict, robot: pd.DataFrame, period_lbl: str) -> None:
    """Jeden korelační graf: LME Cash (Westmetall) vs čínský proxy (CCMN / COMEX) — USD/t."""
    lme = fetch_westmetall_history(WM_HISTORY_URLS[cfg["wm_key"]])
    if lme is None or lme.empty:
        st.warning(
            f"Westmetall: historii LME ({cfg['metal_label']}) se nepodařilo stáhnout — "
            "korelační graf není k dispozici."
        )
        return

    merged = pd.merge(lme[["Date", "Close"]], robot, on="Date", how="inner")
    merged = filter_history_by_period(merged)
    if merged is None or merged.empty:
        st.warning(
            f"Pro zvolené období nejsou k dispozici překrývající se data LME a robota "
            f"({cfg['metal_label']})."
        )
        return

    # Čínský proxy: primárně skutečný CCMN spot (CNY/t → USD/t), pokud je ve
    # střádané historii dost bodů pro smysluplný graf; jinak COMEX futures.
    proxy_label = None
    proxy_color = "#8b5cf6"
    if cfg["ccmn_col"] in merged.columns and "CNYUSD=X" in merged.columns:
        ccmn_proxy = pd.to_numeric(merged[cfg["ccmn_col"]], errors="coerce") * merged["CNYUSD=X"]
        if int(ccmn_proxy.notna().sum()) >= _MIN_CCMN_POINTS:
            merged["Proxy_USD"] = ccmn_proxy
            proxy_label = "CCMN (Čína) v USD/t"
            proxy_color = "#ef4444"
    if proxy_label is None:
        if cfg["fallback_ticker"] not in merged.columns:
            st.warning(
                f"V robot_history.csv chybí {cfg['ccmn_col']}/CNYUSD=X i {cfg['fallback_ticker']} — "
                f"korelační graf pro {cfg['metal_label']} nelze sestavit. "
                "Po dalším běhu datového robota se doplní automaticky."
            )
            return
        merged["Proxy_USD"] = merged[cfg["fallback_ticker"]] * cfg["fallback_factor"]
        proxy_label = cfg["fallback_label"]

    merged = merged.dropna(subset=["Close", "Proxy_USD"]).reset_index(drop=True)
    if merged.empty:
        st.warning(
            f"Po odfiltrování chybějících hodnot nezbyla žádná překrývající se data "
            f"({cfg['metal_label']})."
        )
        return

    close = pd.to_numeric(merged["Close"], errors="coerce")
    proxy = pd.to_numeric(merged["Proxy_USD"], errors="coerce")
    merged["Spread_pct"] = (proxy - close) / close.where(close != 0) * 100.0
    merged = merged.dropna(subset=["Spread_pct"]).reset_index(drop=True)
    if merged.empty:
        st.warning(f"Rozdíl v procentech pro {cfg['metal_label']} nejde spočítat.")
        return

    is_china = str(proxy_label).startswith("CCMN")
    spread_name = "Rozdíl Čína − LME (%)" if is_china else "Rozdíl proxy − LME (%)"
    who = "Čína" if is_china else "Proxy"
    fig = interactive_line_chart(
        merged,
        f"{cfg['lme_name']} — vs {proxy_label} · {period_lbl}",
        color=cfg["color"],
        y_label="USD/t",
        height=340,
        y_column="Close",
        extra_traces=[{
            "y": merged["Proxy_USD"],
            "name": proxy_label,
            "color": proxy_color,
            "dash": "solid",
        }],
        show_legend=True,
        tight_yaxis=True,
        y_tickformat=",.0f",
    )
    if fig is not None:
        spread = pd.to_numeric(merged["Spread_pct"], errors="coerce")
        s_min = float(spread.min())
        s_max = float(spread.max())
        pad = max((s_max - s_min) * 0.15, 0.4)
        fig.add_trace(go.Scatter(
            x=merged["Date"],
            y=spread,
            mode="lines",
            name=spread_name,
            yaxis="y2",
            line=dict(color="#2DD4BF", width=1.8),
            hovertemplate="<b>%{x|%d.%m.%Y}</b><br>Rozdíl: %{y:+.2f} %<extra></extra>",
        ))
        fig.add_hline(
            y=0,
            yref="y2",
            line_width=1,
            line_dash="dot",
            line_color="rgba(45,212,191,0.45)",
            annotation_text="",
        )
        fig.update_layout(
            margin=dict(l=10, r=52, t=48, b=12),
            yaxis2=dict(
                title=dict(text="Rozdíl %", font=dict(size=10, color="#2DD4BF")),
                overlaying="y",
                side="right",
                showgrid=False,
                zeroline=False,
                tickfont=dict(family="IBM Plex Mono, monospace", size=10, color="#2DD4BF"),
                tickformat="+.1f",
                range=[min(s_min, 0.0) - pad, max(s_max, 0.0) + pad],
                autorange=False,
            ),
        )
        _render_chart_or_table(
            fig,
            merged,
            [
                ("Close", f"{cfg['lme_name']} (USD/t)", 2),
                ("Proxy_USD", proxy_label, 2),
                ("Spread_pct", "Rozdíl (%)", 2),
            ],
            f"chart_view_corr_{cfg['wm_key']}",
        )
        st.caption(
            f"{who} proti LME: teď {_signed_pct(float(spread.iloc[-1]))} · "
            f"průměr {_signed_pct(float(spread.mean()))} · "
            f"od {_signed_pct(s_min)} do {_signed_pct(s_max)}. "
            "Záporné znamená, že je levnější než LME. Pravá osa je v procentech."
        )


def _render_historical_correlation() -> None:
    """Historická korelace LME vs Čína (proxy) — měď a hliník pod sebou, USD/t."""
    period_lbl = get_chart_period_label()
    st.markdown(
        "<div style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;margin-bottom:8px;'>"
        f"Historická korelace — LME vs Čína ({period_lbl}, USD/t a rozdíl v %)</div>",
        unsafe_allow_html=True,
    )

    try:
        robot = pd.read_csv("robot_history.csv", parse_dates=["Date"])
    except FileNotFoundError:
        st.warning("Soubor robot_history.csv nenalezen — spusťte datového robota (GitHub Actions).")
        return
    except Exception as e:
        st.warning(f"robot_history.csv se nepodařilo načíst — korelační grafy nejsou k dispozici. ({e})")
        return

    # Střádaná historie čínských CCMN spotů (robot ji doplňuje, nikdy nepřepisuje)
    try:
        ccmn_hist = pd.read_csv("ccmn_history.csv", parse_dates=["Date"])
        robot = pd.merge(robot, ccmn_hist, on="Date", how="left")
    except FileNotFoundError:
        pass  # soubor vznikne prvním během robota; do té doby jede COMEX proxy
    except Exception:
        pass

    for cfg in _CORRELATION_METALS:
        _render_metal_correlation(cfg, robot, period_lbl)


# ── Predikce trendu (ensemble statistických modelů) ──────────────────────────
_FORECAST_HORIZON = 21       # obchodních dní ≈ 1 kalendářní měsíc
_FORECAST_FIT_WINDOW = 45    # dní pro odhad trendu (OLS regrese)
_FORECAST_VOL_WINDOW = 90    # dní pro odhad denní volatility
_FORECAST_BAND_Z = 1.28      # ±1.28σ ≈ 80% interval spolehlivosti
_FORECAST_HOLT_WINDOW = 120  # dní pro fit Holtova vyhlazování
_FORECAST_MR_HALF_LIFE = 20.0  # poločas návratu k SMA50 (dny)
_FORECAST_DIR_THRESHOLD = 0.5  # ± % — pod tím bereme výhled jako stagnaci
_FORECAST_BACKTEST_ORIGINS = 24  # počet týdenních startů (krok 5 obch. dní ≈ půl roku)
_FORECAST_BACKTEST_STEP = 5      # rozestup mezi starty, ať se okna nepřekrývají ze 95 %
_FORECAST_BACKTEST_MIN = 6       # minimum úspěšných originů pro zobrazení MAPE

# (název modelu, barva, styl čáry) — pořadí odpovídá _forecast_models()
_FORECAST_MODEL_STYLES = [
    ("Trend (regrese 45d)", "#A78BFA", "dash"),
    ("Holt (adaptivní trend)", "#7DB8FF", "dot"),
    ("Návrat k SMA50", "#2DD4BF", "dashdot"),
]


def _forecast_trend_ols(s: pd.Series, horizon: int) -> list[float] | None:
    """Model 1: OLS přímka posledních _FORECAST_FIT_WINDOW dní ukotvená na poslední ceně."""
    if len(s) < _FORECAST_FIT_WINDOW + 1:
        return None
    y = s.iloc[-_FORECAST_FIT_WINDOW:].reset_index(drop=True).astype(float)
    x = pd.Series(range(len(y)), dtype=float)
    x_dev = x - x.mean()
    denom = float((x_dev ** 2).sum())
    if denom == 0:
        return None
    slope = float((x_dev * (y - y.mean())).sum()) / denom
    last_price = float(s.iloc[-1])
    return [last_price + slope * h for h in range(1, horizon + 1)]


def _forecast_holt(s: pd.Series, horizon: int, alpha: float = 0.3, beta: float = 0.1) -> list[float] | None:
    """
    Model 2: Holtovo dvojité exponenciální vyhlazování — adaptivní trend,
    který dává větší váhu novějším datům (rychleji zachytí obrat než regrese).
    """
    vals = [float(v) for v in s.iloc[-_FORECAST_HOLT_WINDOW:]]
    if len(vals) < 10:
        return None
    level, trend = vals[0], vals[1] - vals[0]
    for v in vals[1:]:
        prev_level = level
        level = alpha * v + (1 - alpha) * (level + trend)
        trend = beta * (level - prev_level) + (1 - beta) * trend
    return [level + h * trend for h in range(1, horizon + 1)]


def _forecast_mean_reversion(s: pd.Series, horizon: int) -> list[float] | None:
    """
    Model 3: návrat k průměru — cena exponenciálně konverguje k SMA50
    (poločas _FORECAST_MR_HALF_LIFE dní). Zachycuje „gumičkový“ efekt trhu.
    """
    if len(s) < 50:
        return None
    sma50 = float(s.rolling(50).mean().iloc[-1])
    last = float(s.iloc[-1])
    return [
        sma50 + (last - sma50) * (0.5 ** (h / _FORECAST_MR_HALF_LIFE))
        for h in range(1, horizon + 1)
    ]


def _forecast_models(
    hist: pd.DataFrame | None,
    price_col: str = "Close",
    horizon: int = _FORECAST_HORIZON,
) -> dict | None:
    """
    Spočítá všechny modely + ensemble (průměr modelů) + pásmo nejistoty
    z reálné denní volatility (šířka roste s √h). MODEL — ne předpověď budoucnosti.
    Vrací: {"dates", "last_price", "models": {název: [ceny]}, "ensemble", "lo", "hi"}.
    """
    if hist is None or hist.empty or price_col not in hist.columns:
        return None
    s = pd.to_numeric(hist[price_col], errors="coerce").dropna()
    if len(s) < _FORECAST_FIT_WINDOW + 1:
        return None

    paths = {
        "Trend (regrese 45d)": _forecast_trend_ols(s, horizon),
        "Holt (adaptivní trend)": _forecast_holt(s, horizon),
        "Návrat k SMA50": _forecast_mean_reversion(s, horizon),
    }
    models = {name: p for name, p in paths.items() if p is not None}
    if not models:
        return None

    ensemble = [
        sum(p[h] for p in models.values()) / len(models)
        for h in range(horizon)
    ]

    daily_changes = s.diff().dropna().iloc[-_FORECAST_VOL_WINDOW:]
    sigma = float(daily_changes.std()) if len(daily_changes) > 1 else 0.0
    lo = [ensemble[h] - _FORECAST_BAND_Z * sigma * math.sqrt(h + 1) for h in range(horizon)]
    hi = [ensemble[h] + _FORECAST_BAND_Z * sigma * math.sqrt(h + 1) for h in range(horizon)]

    last_date = pd.to_datetime(hist["Date"]).max()
    return {
        "dates": pd.bdate_range(last_date + pd.Timedelta(days=1), periods=horizon),
        "last_price": float(s.iloc[-1]),
        "models": models,
        "ensemble": ensemble,
        "lo": lo,
        "hi": hi,
    }


def _forecast_backtest(
    hist: pd.DataFrame | None,
    price_col: str = "Close",
    horizon: int = _FORECAST_HORIZON,
    n_origins: int = _FORECAST_BACKTEST_ORIGINS,
    step: int = _FORECAST_BACKTEST_STEP,
) -> dict | None:
    """
    Walk-forward backtest po týdnech (krok 5 obch. dní): pro až n_origins startů
    napříč posledním půlrokem srovná predikci za horizon dní s reálnou cenou.
    Vrací MAPE (%) pro ensemble i jednotlivé modely + počet úspěšných originů.
    """
    if hist is None or hist.empty or price_col not in hist.columns:
        return None
    df = hist[["Date", price_col]].dropna().copy()
    df["Date"] = pd.to_datetime(df["Date"])
    df = df.sort_values("Date").reset_index(drop=True)
    last_origin = len(df) - 1 - horizon
    if last_origin < _FORECAST_FIT_WINDOW:
        return None

    step = max(1, int(step))
    origins = list(range(last_origin, _FORECAST_FIT_WINDOW - 1, -step))[:n_origins]
    if len(origins) < _FORECAST_BACKTEST_MIN and step > 1:
        origins = list(range(last_origin, _FORECAST_FIT_WINDOW - 1, -1))[:n_origins]
    origins.reverse()
    if len(origins) < _FORECAST_BACKTEST_MIN:
        return None

    abs_pct: dict[str, list[float]] = {"ensemble": []}
    for name, _, _ in _FORECAST_MODEL_STYLES:
        abs_pct[name] = []

    for i in origins:
        past = df.iloc[: i + 1]
        actual = float(df[price_col].iloc[i + horizon])
        if actual == 0:
            continue
        fc = _forecast_models(past, price_col=price_col, horizon=horizon)
        if fc is None:
            continue
        for name, path in fc["models"].items():
            abs_pct.setdefault(name, []).append(abs(path[-1] / actual - 1.0) * 100.0)
        abs_pct["ensemble"].append(abs(fc["ensemble"][-1] / actual - 1.0) * 100.0)

    n_ok = len(abs_pct["ensemble"])
    if n_ok < _FORECAST_BACKTEST_MIN:
        return None

    def _mape(vals: list[float]) -> float | None:
        return sum(vals) / len(vals) if vals else None

    return {
        "n": n_ok,
        "horizon": horizon,
        "ensemble_mape": _mape(abs_pct["ensemble"]),
        "models_mape": {
            name: _mape(vals)
            for name, vals in abs_pct.items()
            if name != "ensemble" and vals
        },
    }


def _forecast_chart(
    hist: pd.DataFrame,
    fc: dict,
    title: str,
    color: str,
    y_label: str,
    height: int = 320,
    decimals: int = 0,
) -> go.Figure:
    """Vějířový graf: 60 dní historie + projekce všech modelů s pásmem nejistoty."""
    tail = hist.tail(60).copy()
    tail["Date"] = pd.to_datetime(tail["Date"])
    y_hover = f"%{{y:,.{decimals}f}}"
    y_ticks = f",.{decimals}f"

    # Napojení projekcí na poslední známý bod (bez vizuální mezery)
    last_date = tail["Date"].iloc[-1]
    last_price = fc["last_price"]
    x_fc = [last_date] + list(fc["dates"])
    lo_full = [last_price] + fc["lo"]
    hi_full = [last_price] + fc["hi"]

    fig = go.Figure()

    # Pásmo nejistoty kolem ensemble (fialový vějíř)
    fig.add_trace(go.Scatter(
        x=x_fc, y=hi_full, mode="lines",
        line=dict(width=0), showlegend=False, hoverinfo="skip",
    ))
    fig.add_trace(go.Scatter(
        x=x_fc, y=lo_full, mode="lines",
        line=dict(width=0), fill="tonexty", fillcolor="rgba(167,139,250,0.14)",
        name="Pásmo nejistoty (80 %)", hoverinfo="skip",
    ))

    # Historie (plná čára v barvě kovu)
    fig.add_trace(go.Scatter(
        x=tail["Date"], y=tail["Close"], mode="lines",
        name="Historie", line=dict(color=color, width=2.2),
        hovertemplate=f"<b>%{{x|%d.%m.%Y}}</b><br>{y_label}: {y_hover}<extra></extra>",
    ))

    # Jednotlivé modely (přerušované čáry)
    for name, mdl_color, dash in _FORECAST_MODEL_STYLES:
        path = fc["models"].get(name)
        if path is None:
            continue
        fig.add_trace(go.Scatter(
            x=x_fc, y=[last_price] + path, mode="lines",
            name=name, line=dict(color=mdl_color, width=1.7, dash=dash),
            hovertemplate=f"<b>%{{x|%d.%m.%Y}}</b><br>{name}: {y_hover}<extra></extra>",
        ))

    # Těsný rozsah osy Y přes historii, modely i pásmo
    all_vals = pd.concat([
        pd.to_numeric(tail["Close"], errors="coerce"),
        pd.Series(lo_full, dtype=float),
        pd.Series(hi_full, dtype=float),
    ]).dropna()
    y_min, y_max = float(all_vals.min()), float(all_vals.max())
    pad = (y_max - y_min) * 0.05 or 1.0

    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        title=dict(text=title, font=dict(family="Inter, system-ui, sans-serif", size=13, color=_PLOT_TITLE_COLOR), y=0.97),
        height=height,
        margin=dict(l=10, r=10, t=46, b=12),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=_PLOT_BG,
        showlegend=True,
        legend=dict(
            orientation="h", yanchor="bottom", y=1.08, xanchor="right", x=1,
            font=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        xaxis=dict(**_TICK_AXIS, tickformat="%d.%m."),
        yaxis=dict(**_TICK_AXIS, tickformat=y_ticks, title=dict(text=y_label, standoff=8),
                   range=[y_min - pad, y_max + pad], autorange=False),
        hoverlabel=_HOVER_LABEL,
        hovermode="x unified",
    )
    return fig


def _forecast_direction(end_price: float, last_price: float) -> str:
    """Směr výhledu modelu: up / down / flat (práh _FORECAST_DIR_THRESHOLD %)."""
    pct = (end_price / last_price - 1.0) * 100.0
    if pct > _FORECAST_DIR_THRESHOLD:
        return "up"
    if pct < -_FORECAST_DIR_THRESHOLD:
        return "down"
    return "flat"


_DIR_WORDS = {"up": "růst 📈", "down": "pokles 📉", "flat": "stagnaci ➡️"}


def _forecast_table_frame(hist: pd.DataFrame, fc: dict) -> pd.DataFrame:
    """Historie a projekce v jedné tabulce. Budoucí dny nemají sloupec historie."""
    tail = hist.tail(60).copy()
    tail["Date"] = pd.to_datetime(tail["Date"])
    rows: list[dict] = []
    for _, row in tail.iterrows():
        rows.append({"Date": row["Date"], "Historie": row.get("Close")})
    for index, day in enumerate(fc["dates"]):
        rec: dict = {"Date": pd.Timestamp(day), "Historie": None}
        for model_name, path in fc["models"].items():
            if index < len(path):
                rec[model_name] = path[index]
        ensemble = fc.get("ensemble")
        lo = fc.get("lo")
        hi = fc.get("hi")
        if ensemble is None:
            ensemble = []
        if lo is None:
            lo = []
        if hi is None:
            hi = []
        if index < len(ensemble):
            rec["Souhrn"] = ensemble[index]
        if index < len(lo):
            rec["Dolní pásmo"] = lo[index]
        if index < len(hi):
            rec["Horní pásmo"] = hi[index]
        rows.append(rec)
    return pd.DataFrame(rows)


def _forecast_table_columns(fc: dict, decimals: int) -> list[tuple[str, str, int]]:
    columns = [("Historie", "Historie", decimals)]
    columns.extend((name, name, decimals) for name in fc["models"])
    columns.extend((
        ("Souhrn", "Souhrn", decimals),
        ("Dolní pásmo", "Dolní pásmo", decimals),
        ("Horní pásmo", "Horní pásmo", decimals),
    ))
    return columns


def _render_forecast_for_metal(
    name: str,
    color: str,
    hist: pd.DataFrame | None,
    y_unit: str,
    *,
    decimals: int = 0,
) -> None:
    """Jedna predikce: graf všech modelů + konsenzus a shrnutí za horizont."""
    if hist is None or hist.empty:
        st.markdown(
            f'<div class="error-box">Predikce {name}: historická data nejsou k dispozici</div>',
            unsafe_allow_html=True,
        )
        return
    fc = _forecast_models(hist)
    if fc is None:
        st.markdown(
            f'<div class="error-box">Predikce {name}: nedostatek dat pro odhad trendu '
            f'(potřeba ≥ {_FORECAST_FIT_WINDOW} dní)</div>',
            unsafe_allow_html=True,
        )
        return

    last_price = fc["last_price"]

    fig = _forecast_chart(
        hist, fc, f"{name} — projekce {_FORECAST_HORIZON} obch. dní",
        color, y_unit, decimals=decimals,
    )
    _render_chart_or_table(
        fig,
        _forecast_table_frame(hist, fc),
        _forecast_table_columns(fc, decimals),
        "chart_view_fc_" + "".join(ch.lower() if ch.isalnum() else "_" for ch in name)[:40],
    )

    # Konsenzus: na čem se modely shodují?
    directions = {
        mdl_name: _forecast_direction(path[-1], last_price)
        for mdl_name, path in fc["models"].items()
    }
    counts = {d: list(directions.values()).count(d) for d in ("up", "down", "flat")}
    top_dir, top_count = max(counts.items(), key=lambda kv: kv[1])
    n_models = len(directions)

    ens_end = fc["ensemble"][-1]
    ens_pct = (ens_end / last_price - 1.0) * 100.0
    ens_sign = "+" if ens_pct >= 0 else ""

    model_bits = " · ".join(
        f"{mdl_name.split(' (')[0]}: <strong>{format_num(path[-1], decimals)}</strong>"
        for mdl_name, path in fc["models"].items()
    )

    if top_count == n_models and n_models >= 2:
        verdict_cls, verdict = "success-box", (
            f"🎯 <strong>Shoda {top_count}/{n_models} modelů na {_DIR_WORDS[top_dir]}</strong> — "
            "silnější signál (modely s různou logikou míří stejným směrem)."
        )
    elif top_count >= 2:
        verdict_cls, verdict = "info-box", (
            f"<strong>Převaha {top_count}/{n_models} modelů: {_DIR_WORDS[top_dir]}.</strong> "
            "Menšinový model se odchyluje — signál ber s rezervou."
        )
    else:
        verdict_cls, verdict = "warning-box", (
            "<strong>Modely se neshodují</strong> — trh bez jasného směru, "
            "výhledu nepřikládej velkou váhu."
        )

    # Walk-forward backtest — jak moc se model historicky mýlil
    bt = _forecast_backtest(hist)
    bt_html = ""
    if bt and bt.get("ensemble_mape") is not None:
        mape = bt["ensemble_mape"]
        model_mape = " · ".join(
            f"{mname.split(' (')[0]} {m:.1f} %"
            for mname, m in bt["models_mape"].items()
            if m is not None
        )
        bt_html = (
            f"<br>📏 <strong>Backtest MAPE</strong> (průměrná |odchylka| za posledních "
            f"{bt['n']} startů × {bt['horizon']} dní): "
            f"ensemble <strong>{mape:.1f} %</strong>"
            + (f" · {model_mape}" if model_mape else "")
            + " — čím nižší, tím spolehlivější výhled."
        )

    st.markdown(
        f'<div class="{verdict_cls}" style="margin:-4px 0 6px 0;">{verdict}</div>'
        f'<p class="card-extra" style="margin:0 0 14px 4px;">'
        f'Průměr modelů za ~1 měsíc: <strong>{format_num(ens_end, decimals)} {y_unit}</strong> '
        f'({ens_sign}{ens_pct:.1f} % vůči poslední ceně) · '
        f'80% pásmo: {format_num(fc["lo"][-1], decimals)} – {format_num(fc["hi"][-1], decimals)} {y_unit}<br>'
        f'{model_bits} {y_unit}{bt_html}</p>',
        unsafe_allow_html=True,
    )


def _render_price_forecast_section() -> None:
    """Sekce predikcí trendu pro Cu a Al — statistický MODEL."""
    ccy = get_display_currency()
    y_unit = f"{ccy}/t"
    st.markdown(
        "<div style='display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;'>"
        "<span style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;'>"
        f"Predikce trendu — ~1 měsíc dopředu ({y_unit})</span>"
        f"{badge_html(False, 'statistická extrapolace', model=True)}</div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        '<div class="warning-box">⚠️ <strong>Toto není předpověď budoucnosti.</strong> '
        "Tři nezávislé statistické modely s odlišnou logikou: "
        f"<strong>Trend</strong> (regrese posledních {_FORECAST_FIT_WINDOW} dní — „trh pokračuje stejným tempem“), "
        "<strong>Holt</strong> (adaptivní vyhlazování — větší váha nejnovějším dnům, rychleji chytá obraty) a "
        "<strong>Návrat k SMA50</strong> (cena se stahuje zpět ke klouzavému průměru). "
        f"Pásmo nejistoty vychází z reálné volatility posledních {_FORECAST_VOL_WINDOW} dní. "
        f"Pod grafem je <strong>backtest MAPE</strong> — průměrná absolutní odchylka predikce "
        f"za posledních {_FORECAST_BACKTEST_ORIGINS} startů × {_FORECAST_HORIZON} dní "
        "(čím nižší %, tím spolehlivější výhled). "
        "Shoda modelů = silnější signál; žádný z nich neumí zohlednit zprávy, cla ani výpadky hutí.</div>",
        unsafe_allow_html=True,
    )

    if get_display_currency() == "EUR" and not get_eurusd_rate():
        st.warning("Predikce: chybí kurz EUR/USD pro přepočet — přepněte na USD.")
        return

    # Měď a hliník — Westmetall LME Cash
    for wm_key, name, color in [("copper", "Měď (Cu)", "#f97316"), ("aluminum", "Hliník (Al)", "#A8B2C1")]:
        full = fetch_westmetall_history(WM_HISTORY_URLS[wm_key])
        conv = apply_currency_to_df(full.copy()) if full is not None and not full.empty else None
        _render_forecast_for_metal(name, color, conv, y_unit)


def _cz_day(value) -> str:
    ts = pd.Timestamp(value)
    return f"{int(ts.day)}. {int(ts.month)}. {int(ts.year)}"


def _quote_shift_note(picked, quote: dict | None) -> str:
    """Řekne, když cena nebo kurz nejsou přesně ze zadaného kalendářního dne."""
    if not quote or quote.get("usd") is None:
        return "cena LME v tento den ani dřív není"
    bits: list[str] = []
    picked_ts = pd.Timestamp(picked).normalize()
    price_ts = pd.Timestamp(quote["price_date"]).normalize()
    if price_ts != picked_ts:
        bits.append(f"cena je ze {_cz_day(price_ts)}")
    fx_date = quote.get("fx_date")
    if fx_date is None:
        bits.append("kurz ČNB chybí")
    elif pd.Timestamp(fx_date).normalize() != price_ts:
        bits.append(f"kurz ČNB je ze {_cz_day(fx_date)}")
    return ", ".join(bits)


def _signed_num(value: float | None, decimals: int) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return f"{sign}{format_num(value, decimals)}"


def _signed_pct(value: float | None) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return f"{sign}{format_num(value, 2)} %"


def _move_tone(value: float | None) -> str:
    if value is None or abs(value) <= 0.005:
        return "metal-cmp-flat"
    return "metal-cmp-up" if value > 0 else "metal-cmp-down"


def _metal_move_story(left: dict | None, right: dict | None) -> str:
    """Kolik procentních bodů v korunách udělal kov a kolik kurz."""
    if not left or not right:
        return ""
    usd = _move_pct(right.get("usd"), left.get("usd"))
    czk = _move_pct(right.get("czk"), left.get("czk"))
    if usd is None or czk is None:
        return ""
    return (
        f"V korunách {_signed_pct(czk)}. "
        f"Z toho {_signed_pct(usd)} je samotný kov a {_signed_pct(czk - usd)} udělal kurz."
    )


def _cmp_rows_html(rows: list[tuple[str, str, int]], left: dict | None, right: dict | None) -> str:
    body: list[str] = []
    for label, key, decimals in rows:
        start = None if not left else left.get(key)
        end = None if not right else right.get(key)
        diff = None if start is None or end is None else float(end) - float(start)
        body.append(
            "<tr>"
            f"<td>{html.escape(label)}</td>"
            f"<td>{html.escape('—' if start is None else format_num(start, decimals))}</td>"
            f"<td>{html.escape('—' if end is None else format_num(end, decimals))}</td>"
            f"<td>{html.escape(_signed_num(diff, decimals))}</td>"
            f"<td>{delta_chip(_move_pct(end, start), ' %')}</td>"
            "</tr>"
        )
    return "".join(body)


def _metal_compare_html(name: str, day_from, day_to, left: dict | None, right: dict | None) -> str:
    """Karta dvou dnů: velký rozdíl v korunách, ceny a kurzy zvlášť."""
    accent = "metal-cmp-cu" if "Cu" in name else "metal-cmp-al"
    czk_start = None if not left else left.get("czk")
    czk_end = None if not right else right.get("czk")
    czk_pct = _move_pct(czk_end, czk_start)
    czk_diff = None if czk_start is None or czk_end is None else float(czk_end) - float(czk_start)
    tone = _move_tone(czk_pct)
    prices = (("USD/t", "usd", 0), ("EUR/t", "eur", 0), ("CZK/t", "czk", 0))
    rates = (("EUR/CZK", "eur_czk", 3), ("EUR/USD", "eur_usd", 4))
    notes = []
    for label, day, quote in (("První den", day_from, left), ("Druhý den", day_to, right)):
        note = _quote_shift_note(day, quote)
        if note:
            notes.append(f"{label}: {note}.")
    if left and right and left.get("price_date") is not None and right.get("price_date") is not None:
        gap = abs((pd.Timestamp(right["price_date"]) - pd.Timestamp(left["price_date"])).days)
        notes.insert(0, f"Mezi cenami je {int(gap)} dní.")
    note_html = f'<div class="metal-cmp-note">{html.escape(" ".join(notes))}</div>' if notes else ""
    story = _metal_move_story(left, right)
    story_html = f'<div class="metal-cmp-story">{html.escape(story)}</div>' if story else ""
    return (
        '<div class="metric-card card-neutral">'
        f'<div class="metal-cmp-name {accent}">{html.escape(name)}</div>'
        f'<div class="metal-cmp-hero">'
        f'<div class="metal-cmp-pct {tone}">{html.escape(_signed_pct(czk_pct))}</div>'
        f'<div class="metal-cmp-abs">{html.escape(_signed_num(czk_diff, 0))} Kč/t</div>'
        '<div class="metal-cmp-kicker">v korunách za tunu</div>'
        "</div>"
        '<div class="metal-cmp-wrap"><table class="metal-cmp">'
        "<thead><tr><th></th>"
        f"<th>{html.escape(_cz_day(day_from))}</th>"
        f"<th>{html.escape(_cz_day(day_to))}</th>"
        "<th>Rozdíl</th><th>Změna</th></tr></thead><tbody>"
        '<tr class="metal-cmp-section"><td colspan="5">Ceny</td></tr>'
        f"{_cmp_rows_html(list(prices), left, right)}"
        '<tr class="metal-cmp-section"><td colspan="5">Kurzy toho dne</td></tr>'
        f"{_cmp_rows_html(list(rates), left, right)}"
        "</tbody></table></div>"
        f"{story_html}{note_html}</div>"
    )


def _metal_cmp_summary(day_from, day_to) -> str:
    bits = [f"{_cz_day(day_from)} → {_cz_day(day_to)}"]
    for metal_key, short in (("copper", "měď"), ("aluminum", "hliník")):
        left = _metal_quote_on(metal_key, day_from)
        right = _metal_quote_on(metal_key, day_to)
        pct = _move_pct(
            None if not right else right.get("czk"),
            None if not left else left.get("czk"),
        )
        bits.append(f"{short} {_signed_pct(pct)} v Kč")
    return " · ".join(bits)


def _metal_compare_excel_bytes(
    day_from,
    day_to,
    note: str,
    metals: list[tuple[str, dict | None, dict | None]],
) -> bytes:
    """Excel s trhem zamčeným ve vzorcích a žlutými buňkami na dvě nabídky."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.worksheet.page import PageMargins

    header_fill = PatternFill("solid", fgColor="1B3A4B")
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    title_font = Font(name="Calibri", bold=True, size=16, color="1B3A4B")
    label_font = Font(name="Calibri", bold=True, size=11)
    body_font = Font(name="Calibri", size=11)
    input_fill = PatternFill("solid", fgColor="FFF3C4")
    input_font = Font(name="Calibri", bold=True, size=12)
    metal_fill = PatternFill("solid", fgColor="F97316")
    metal_font = Font(name="Calibri", bold=True, color="FFFFFF", size=16)
    section_fill = PatternFill("solid", fgColor="E8EEF4")
    kov_fill = PatternFill("solid", fgColor="E7F6EE")
    mena_fill = PatternFill("solid", fgColor="E7F0FA")
    other_fill = PatternFill("solid", fgColor="FBF3E4")
    thin = Border(
        left=Side(style="thin", color="D0D5DD"),
        right=Side(style="thin", color="D0D5DD"),
        top=Side(style="thin", color="D0D5DD"),
        bottom=Side(style="thin", color="D0D5DD"),
    )
    mid = Alignment(vertical="center")
    wrap = Alignment(vertical="center", wrap_text=True)
    unlocked = Protection(locked=False)

    def paint(cell, value, font=body_font, fill=None, fmt=None, lock=True, align=None):
        cell.value = value
        cell.font = font
        cell.border = thin
        cell.alignment = align or mid
        cell.protection = Protection(locked=lock)
        if fill is not None:
            cell.fill = fill
        if fmt:
            cell.number_format = fmt
        return cell

    def market_row(ws, row, label, start, end, decimals):
        paint(ws.cell(row, 1), label, label_font)
        num_fmt = "#,##0.00" if decimals <= 2 else ("0.000" if decimals == 3 else "0.0000")
        paint(ws.cell(row, 2), None if start is None else float(start), fmt=num_fmt)
        paint(ws.cell(row, 3), None if end is None else float(end), fmt=num_fmt)
        b, c = f"B{row}", f"C{row}"
        paint(ws.cell(row, 4), f'=IF(OR({b}="",{c}=""),"",{c}-{b})', fmt=num_fmt)
        paint(ws.cell(row, 5), f'=IF(OR({b}="",{b}=0,{c}=""),"",{c}/{b}-1)', fmt="0.00%")

    wb = Workbook()
    wb.properties.title = "pbcable porovnání"
    wb.properties.creator = "pbcable dashboard"
    ws = wb.active
    ws.title = "Jednání"
    paint(ws.cell(1, 1), "Porovnání nabídek", title_font, align=wrap)
    ws.merge_cells("A1:E1")
    ws.row_dimensions[1].height = 24
    paint(ws.cell(2, 1), "Poznámka", label_font)
    paint(ws.cell(2, 2), note or None, input_font, input_fill, lock=False)
    ws.merge_cells("B2:E2")
    paint(ws.cell(3, 1), "První den", label_font)
    paint(ws.cell(3, 2), datetime(day_from.year, day_from.month, day_from.day), fmt="DD.MM.YYYY")
    paint(ws.cell(4, 1), "Druhý den", label_font)
    paint(ws.cell(4, 2), datetime(day_to.year, day_to.month, day_to.day), fmt="DD.MM.YYYY")
    paint(
        ws.cell(5, 1),
        "Žluté buňky se vyplňují. Podíl kovu 100 % znamená, že celá cena nabídky má jet s burzou. "
        "Když je v ceně i zpracování, podíl snižte. "
        "Kov je změna dolarové ceny LME. Měna je zbytek po přepočtu do měny nabídky kurzem toho dne. "
        "Jiné vícenáklady jsou to, co z rozdílu nabídek neudělal ani kov, ani kurz.",
        body_font,
        align=wrap,
    )
    ws.merge_cells("A5:E5")
    ws.row_dimensions[5].height = 48

    currency_cells: list[str] = []
    row = 7
    for name, left, right in metals:
        left = left or {}
        right = right or {}
        for col in range(1, 6):
            paint(ws.cell(row, col), name if col == 1 else None, metal_font, metal_fill)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
        ws.row_dimensions[row].height = 26
        row += 1
        for col, title in enumerate(("", "První den", "Druhý den", "Rozdíl", "Změna"), start=1):
            paint(ws.cell(row, col), title, header_font, header_fill)
        row += 1
        usd_row = row
        market_row(ws, row, "USD/t", left.get("usd"), right.get("usd"), 2)
        row += 1
        eur_row = row
        market_row(ws, row, "EUR/t", left.get("eur"), right.get("eur"), 2)
        row += 1
        czk_row = row
        market_row(ws, row, "CZK/t", left.get("czk"), right.get("czk"), 2)
        row += 1
        market_row(ws, row, "EUR/CZK", left.get("eur_czk"), right.get("eur_czk"), 3)
        row += 1
        market_row(ws, row, "EUR/USD", left.get("eur_usd"), right.get("eur_usd"), 4)
        row += 1
        shift = []
        for label, picked, quote in (("První den", day_from, left), ("Druhý den", day_to, right)):
            text = _quote_shift_note(picked, quote or None)
            if text:
                shift.append(f"{label}: {text}.")
        if shift:
            paint(ws.cell(row, 1), " ".join(shift), body_font, align=wrap)
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
            row += 1
        row += 1
        paint(ws.cell(row, 1), "Měna nabídky", label_font, section_fill)
        currency_cell = f"B{row}"
        paint(ws.cell(row, 2), "CZK", input_font, input_fill, lock=False)
        currency_cells.append(currency_cell)
        for col in range(3, 6):
            paint(ws.cell(row, col), None, fill=section_fill)
        row += 1
        paint(ws.cell(row, 1), "Cena první nabídky", label_font)
        offer1 = f"B{row}"
        paint(ws.cell(row, 2), None, input_font, input_fill, "#,##0.00", lock=False)
        row += 1
        paint(ws.cell(row, 1), "Cena druhé nabídky", label_font)
        offer2 = f"B{row}"
        paint(ws.cell(row, 2), None, input_font, input_fill, "#,##0.00", lock=False)
        row += 1
        paint(ws.cell(row, 1), "Podíl kovu v ceně", label_font)
        share = f"B{row}"
        share_cell = paint(ws.cell(row, 2), 1, input_font, input_fill, "0%", lock=False)
        share_cell.comment = Comment(
            "100 % = celá cena má následovat burzu. "
            "60 % = kov tvoří 60 % ceny, zpracování při srovnání s burzou stojí.",
            "pbcable",
            width=240,
            height=70,
        )
        row += 1
        paint(ws.cell(row, 2), "Částka", header_font, header_fill)
        paint(ws.cell(row, 3), "Podíl z první ceny", header_font, header_fill)
        for col in (1, 4, 5):
            paint(ws.cell(row, col), None, header_font, header_fill)
        row += 1
        u1, u2 = f"B{usd_row}", f"C{usd_row}"
        e1, e2 = f"B{eur_row}", f"C{eur_row}"
        k1, k2 = f"B{czk_row}", f"C{czk_row}"
        idx1 = f'IF({currency_cell}="EUR",{e1},IF({currency_cell}="USD",{u1},{k1}))'
        idx2 = f'IF({currency_cell}="EUR",{e2},IF({currency_cell}="USD",{u2},{k2}))'
        ready = f'OR({offer1}="",{offer2}="",{share}="",{u1}="",{u1}=0,{idx1}=0)'
        paint(ws.cell(row, 1), "Kov", label_font, kov_fill)
        kov = f"B{row}"
        paint(
            ws.cell(row, 2),
            f'=IF({ready},"",{offer1}*{share}*({u2}/{u1}-1))',
            label_font,
            kov_fill,
            "#,##0.00",
        )
        paint(
            ws.cell(row, 3),
            f'=IF(OR({kov}="",{offer1}="",{offer1}=0),"",{kov}/{offer1})',
            fmt="0.00%",
            fill=kov_fill,
        )
        for col in range(4, 6):
            paint(ws.cell(row, col), None, fill=kov_fill)
        row += 1
        paint(ws.cell(row, 1), "Měna", label_font, mena_fill)
        mena = f"B{row}"
        paint(
            ws.cell(row, 2),
            f'=IF({ready},"",{offer1}*{share}*(({idx2})/({idx1})-{u2}/{u1}))',
            label_font,
            mena_fill,
            "#,##0.00",
        )
        paint(
            ws.cell(row, 3),
            f'=IF(OR({mena}="",{offer1}="",{offer1}=0),"",{mena}/{offer1})',
            fmt="0.00%",
            fill=mena_fill,
        )
        for col in range(4, 6):
            paint(ws.cell(row, col), None, fill=mena_fill)
        row += 1
        paint(ws.cell(row, 1), "Jiné vícenáklady", label_font, other_fill)
        paint(
            ws.cell(row, 2),
            f'=IF(OR({offer1}="",{offer2}=""),"",({offer2}-{offer1})-IF({kov}="",0,{kov})-IF({mena}="",0,{mena}))',
            label_font,
            other_fill,
            "#,##0.00",
        )
        other = f"B{row}"
        paint(
            ws.cell(row, 3),
            f'=IF(OR({other}="",{offer1}="",{offer1}=0),"",{other}/{offer1})',
            fmt="0.00%",
            fill=other_fill,
        )
        for col in range(4, 6):
            paint(ws.cell(row, col), None, fill=other_fill)
        row += 1
        paint(ws.cell(row, 1), "Rozdíl nabídek", label_font)
        paint(
            ws.cell(row, 2),
            f'=IF(OR({offer1}="",{offer2}=""),"",{offer2}-{offer1})',
            label_font,
            fmt="#,##0.00",
        )
        diff = f"B{row}"
        paint(
            ws.cell(row, 3),
            f'=IF(OR({diff}="",{offer1}="",{offer1}=0),"",{diff}/{offer1})',
            fmt="0.00%",
        )
        row += 2

    paint(
        ws.cell(row, 1),
        "Ceny kovu: LME Cash, Westmetall. Kurzy: denní lístek ČNB. "
        "Euro = dolar ÷ EUR/USD toho dne. Koruna = euro × EUR/CZK toho dne. "
        f"Vygenerováno {now_prague().strftime('%d.%m.%Y %H:%M')}.",
        body_font,
        align=wrap,
    )
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
    ws.row_dimensions[row].height = 36

    if currency_cells:
        check = DataValidation(type="list", formula1='"CZK,EUR,USD"', allow_blank=False)
        check.error = "Vyberte CZK, EUR nebo USD."
        check.errorTitle = "Měna nabídky"
        for cell_ref in currency_cells:
            check.add(cell_ref)
        ws.add_data_validation(check)

    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 24
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 16
    ws.column_dimensions["E"].width = 14
    ws.freeze_panes = "A7"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins = PageMargins(left=0.6, right=0.6, top=0.7, bottom=0.7)
    ws.oddHeader.left.text = "pbcable — porovnání nabídek"
    ws.oddFooter.right.text = "Strana &P / &N"
    ws.sheet_view.showGridLines = False
    ws.protection.sheet = True

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _render_metal_date_compare(*, embedded: bool = True) -> None:
    """Dva dny a Excel na dvě nabídky.

    Na vlastní záložce je otevřené. embedded ho schová do sbalovacího okna.
    """
    today_d = now_prague().date()
    default_from = today_d - timedelta(days=30)
    default_to = today_d
    shown_from = st.session_state.get("metal_cmp_from", default_from)
    shown_to = st.session_state.get("metal_cmp_to", default_to)
    box = (
        st.expander(f"Porovnání dvou dnů · {_metal_cmp_summary(shown_from, shown_to)}", expanded=False)
        if embedded
        else st.container()
    )
    with box:
        st.caption(
            "Koruna je euro toho dne krát kurz EUR/CZK z ČNB. "
            "V Excelu se do žlutých buněk doplní obě nabídky a vzorce oddělí kov, kurz a jiné vícenáklady."
        )
        day_from, day_to = st.columns(2)
        first = day_from.date_input(
            "První den",
            value=default_from,
            format="DD.MM.YYYY",
            key="metal_cmp_from",
        )
        second = day_to.date_input(
            "Druhý den",
            value=default_to,
            format="DD.MM.YYYY",
            key="metal_cmp_to",
        )
        note = st.text_input(
            "Poznámka do Excelu",
            key="metal_cmp_note",
            placeholder="třeba číslo nabídky",
        )
        cards = st.columns(2)
        packed: list[tuple[str, dict | None, dict | None]] = []
        for (metal_key, label, _card_class, _stock), col in zip(_LME_METAL_CARDS, cards):
            left = _metal_quote_on(metal_key, first)
            right = _metal_quote_on(metal_key, second)
            packed.append((t(label), left, right))
            with col:
                st.markdown(
                    _metal_compare_html(t(label), first, second, left, right),
                    unsafe_allow_html=True,
                )
        st.download_button(
            "⬇️ Stáhnout porovnání (Excel)",
            data=_metal_compare_excel_bytes(first, second, note, packed),
            file_name=f"pbcable_porovnani_{first.isoformat()}_{second.isoformat()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="metal_cmp_excel",
            use_container_width=True,
        )


def _metal_price_position(metal_key: str, days: int = 90) -> float | None:
    """Kde je poslední cena v pásmu min–max za posledních N kalendářních dní (0 = dno, 1 = strop)."""
    try:
        df = fetch_westmetall_history(WM_HISTORY_URLS[metal_key])
        if df is None or df.empty:
            return None
        work = df.dropna(subset=["Close", "Date"]).copy()
        work["Date"] = pd.to_datetime(work["Date"])
        work["Close"] = pd.to_numeric(work["Close"], errors="coerce")
        work = work.dropna(subset=["Close"]).sort_values("Date")
        if len(work) < 10:
            return None
        cutoff = work["Date"].max() - pd.Timedelta(days=days)
        window = work[work["Date"] >= cutoff]["Close"]
        if len(window) < 5:
            window = work["Close"]
        lo = float(window.min())
        hi = float(window.max())
        last = float(work["Close"].iloc[-1])
        if hi <= lo:
            return None
        return (last - lo) / (hi - lo)
    except Exception:
        return None


def _metal_buy_verdict(metal_key: str) -> dict | None:
    """
    Nákupní verdikt oddělující cenovou úroveň (RSI + 90d pásmo) od směru trendu (výhled).
    Nekontroluje se prostým sčítáním, které by na dně rušilo signál k nákupu.
    """
    rsi = _metal_rsi_value(metal_key)
    hist = fetch_westmetall_history(WM_HISTORY_URLS[metal_key])
    fc = _forecast_models(hist)
    pos = _metal_price_position(metal_key, days=90)
    if rsi is None and fc is None and pos is None:
        return None

    parts: list[str] = []
    pct_month: float | None = None
    if rsi is not None:
        parts.append(f"RSI {rsi:.0f}")
    if fc:
        last = float(fc["last_price"])
        end = float(fc["ensemble"][-1])
        if last:
            pct_month = (end / last - 1.0) * 100.0
            parts.append(f"výhled {_signed_pct(pct_month)}/měs")
    if pos is not None:
        if pos > 0.65:
            parts.append(f"u horní hrany 90d pásma ({pos * 100:.0f} %)")
        elif pos < 0.35:
            parts.append(f"u dolní hrany 90d pásma ({pos * 100:.0f} %)")
        else:
            parts.append(f"střed 90d pásma ({pos * 100:.0f} %)")

    is_cheap = (pos is not None and pos < 0.35) or (rsi is not None and rsi < 35)
    is_expensive = (pos is not None and pos > 0.65) or (rsi is not None and rsi > 65)
    trend_up = pct_month is not None and pct_month > _FORECAST_DIR_THRESHOLD
    trend_down = pct_month is not None and pct_month < -_FORECAST_DIR_THRESHOLD

    if is_cheap and not is_expensive:
        if trend_up:
            verdict, tone, score = "Nakoupit (levno a otáčí nahoru)", "success", 2
        elif trend_down:
            verdict, tone, score = "Postupně nakupovat / hlídat dno", "info", 1
        else:
            verdict, tone, score = "Spíš nakoupit (u dolní hrany)", "success", 1
    elif is_expensive and not is_cheap:
        if trend_down:
            verdict, tone, score = "Počkat (vysoko a klesá)", "warning", -2
        else:
            verdict, tone, score = "Spíš počkat / brát jen nutné", "warning", -1
    else:
        if pct_month is not None and pct_month >= 1.5:
            verdict, tone, score = "Spíš nakoupit (rostoucí trend)", "success", 1
        elif pct_month is not None and pct_month <= -1.5:
            verdict, tone, score = "Spíš počkat (klesající trend)", "warning", -1
        else:
            verdict, tone, score = "Neutrální — sleduj", "info", 0

    return {"verdict": verdict, "tone": tone, "parts": parts, "score": score}


def _verdict_data_trust() -> tuple[str, bool]:
    """Jak jsou data k verdiktu čerstvá. Druhá hodnota = ukázat varování."""
    bits: list[str] = []
    warn = False
    wm = fetch_westmetall() or {}
    asof = (wm.get("copper") or {}).get("asof_cs") or (wm.get("aluminum") or {}).get("asof_cs")
    if asof:
        bits.append(f"LME k {asof}")
    else:
        bits.append("LME bez data")
        warn = True
    cnb = fetch_cnb_rates() or {}
    cnb_date = cnb.get("_date")
    if cnb_date:
        bits.append(f"ČNB {cnb_date}")
    else:
        bits.append("ČNB chybí")
        warn = True
    stale = _robot_stale_bdays()
    if stale is None:
        bits.append("data robota chybí")
        warn = True
    elif stale > _ROBOT_STALE_BDAYS:
        bits.append(f"robot je {stale} obchodních dní starý")
        warn = True
    else:
        bits.append(f"robot čerstvý ({stale} obch. dní)")
    return " · ".join(bits), warn


def _render_buy_verdicts() -> None:
    """Krátký nákupní verdikt pro měď a hliník nad grafy a výhledy."""
    rows = []
    for label, key in (("Měď", "copper"), ("Hliník", "aluminum")):
        verdict = _metal_buy_verdict(key)
        if verdict:
            rows.append((label, verdict))
    if not rows:
        return
    trust, trust_warn = _verdict_data_trust()
    st.markdown("#### Nákupní verdikt — kup teď / počkej")
    st.caption(
        "Spojuje RSI, měsíční výhled a pozici ceny v pásmu posledních 90 dnů. "
        "Orientační shrnutí, ne doporučení k obchodu. "
        + trust + "."
    )
    if trust_warn:
        st.warning(
            "Verdikt mědi a hliníku jede z LME. "
            "Čína a část dalších řad je z robota a ta teď není čerstvá."
        )
    cols = st.columns(len(rows))
    for col, (label, verdict) in zip(cols, rows):
        msg = f"**{label} → {verdict['verdict']}**\n\n{' · '.join(verdict['parts'])}"
        if verdict["tone"] == "success":
            col.success(msg)
        elif verdict["tone"] == "warning":
            col.warning(msg)
        else:
            col.info(msg)


def render_metals() -> None:
    """Sekce 1 – LME kovy, spot CCMN vs LME, historie Westmetall."""

    wm_data = fetch_westmetall()
    period_lbl = get_chart_period_label()

    has_cu = wm_data and "copper" in wm_data
    has_al = wm_data and "aluminum" in wm_data
    has_ccmn = fetch_ccmn_spot("copper") is not None

    section_header(
        "🔩", t("Metaly — LME & Čína (CCMN)"),
        badge_html(has_cu and has_al, "westmetall.com LME Cash"),
        badge_html(has_ccmn, "ccmn.cn spot"),
    )
    _health_row([
        _wm_health("copper", "Měď", wm_data),
        _wm_health("aluminum", "Hliník", wm_data),
        _china_health(),
        _cnb_health(fetch_cnb_rates()),
    ])

    if not wm_data:
        st.warning(t("Westmetall: LME data se nepodařilo stáhnout — ceny mědi a hliníku nejsou k dispozici."))

    _render_buy_verdicts()
    st.markdown("<br>", unsafe_allow_html=True)

    col_cu, col_al = st.columns(2)
    cu_cfg, al_cfg = _LME_METAL_CARDS
    with col_cu:
        _render_lme_metal_card(cu_cfg[0], t(cu_cfg[1]), cu_cfg[2], cu_cfg[3], wm_data)
    with col_al:
        _render_lme_metal_card(al_cfg[0], t(al_cfg[1]), al_cfg[2], al_cfg[3], wm_data)

    st.markdown("<br>", unsafe_allow_html=True)

    # ── Historické grafy — pod sebou na plnou šířku (mobil-friendly) ─────────
    st.markdown(
        "<div style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;margin-bottom:8px;'>"
        f"{t('Historické grafy — Měď & Hliník (Westmetall, {period})', period=period_lbl)}</div>",
        unsafe_allow_html=True,
    )

    _render_wm_metal_history_chart("copper", t("Měď (Cu)"), "#f97316")
    _render_wm_metal_history_chart("aluminum", t("Hliník (Al)"), "#A8B2C1")

    # ── Historická korelace LME vs Čína (CCMN / COMEX proxy) ─────────────────
    st.markdown("<br>", unsafe_allow_html=True)
    _render_historical_correlation()

    # ── Predikce trendu (statistický MODEL) ──────────────────────────────────
    st.markdown("<br>", unsafe_allow_html=True)
    _render_price_forecast_section()

    # ── CCMN vs LME spread — na závěr sekce ──────────────────────────────────
    st.markdown("<br>", unsafe_allow_html=True)
    _render_ccmn_spreads(wm_data)
    _render_eurcny_for_metals()

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)


def _render_ccmn_spread_item(metal_key: str, metal_name: str, wm_data: dict | None) -> None:
    """Jedna spread karta CCMN (Čína) vs LME."""
    ccy = get_display_currency()
    lme_usd, _, _ = resolve_metal_price(metal_key, wm_data)
    china_usd, _, cny_price = get_ccmn_china_usd(metal_key)

    if china_usd is not None and lme_usd is not None:
        spread_usd = china_usd - lme_usd
        spread_disp = usd_to_display(spread_usd, ccy)
        lme_disp = usd_to_display(lme_usd, ccy)
        china_disp = usd_to_display(china_usd, ccy)
        if spread_disp is None or lme_disp is None or china_disp is None:
            st.markdown(
                f'<div class="spread-card"><div class="spread-label">{metal_name}: CCMN (Čína) vs LME</div>'
                f'<div class="error-box" style="margin-top:6px;">N/A — chybí kurz EUR/USD</div></div>',
                unsafe_allow_html=True,
            )
            return
        s_color = "#10b981" if spread_usd >= 0 else "#ef4444"
        s_sign = "+" if spread_usd >= 0 else ""
        spread_pct = _ccmn_vs_lme_spread_pct(china_usd, lme_usd)
        pct_html = ""
        if spread_pct is not None:
            pct_sign = "+" if spread_pct >= 0 else ""
            pct_html = (
                f' <span style="font-size:0.85rem;font-weight:600;">'
                f"({pct_sign}{spread_pct:.1f} % vůči LME)</span>"
            )
        st.markdown(
            f"<div style='margin-bottom:6px;'>{badge_html(True, 'ccmn.cn (Spot)')}</div>"
            f'<div class="spread-card"><div class="spread-label">{metal_name}: CCMN (Čína) vs LME</div>'
            f'<div class="spread-value" style="color:{s_color};">'
            f"{s_sign}{format_num(spread_disp, 0)} {ccy}/t{pct_html}</div>"
            f'<div class="spread-details">CCMN: {format_num(cny_price, 0)} CNY/t (≈ {format_num(china_disp, 0)} {ccy}/t)<br>'
            f"LME Cash (Westmetall): {format_num(lme_disp, 0)} {ccy}/t</div></div>",
            unsafe_allow_html=True,
        )
        return

    missing = []
    if lme_usd is None:
        missing.append("LME Cash (Westmetall)")
    if china_usd is None:
        missing.append("ccmn.cn (spot) nebo kurz CNY (ČNB)")
    st.markdown(
        f'<div class="spread-card"><div class="spread-label">{metal_name}: CCMN (Čína) vs LME</div>'
        f'<div class="error-box" style="margin-top:6px;">Data nedostupná — {", ".join(missing)}</div></div>',
        unsafe_allow_html=True,
    )


def _render_ccmn_spreads(wm_data: dict | None) -> None:
    """CCMN (Čína) vs LME spread — živá data (ccmn.cn + ČNB + Westmetall)."""
    ccy = get_display_currency()
    st.markdown(
        f"<div style='margin-bottom:10px;'>"
        f"<span style='font-family:Inter, system-ui, sans-serif;font-size:0.7rem;font-weight:700;"
        f"color:#8D99AB;text-transform:uppercase;letter-spacing:1px;'>"
        f"CCMN (Čína) vs LME Spread ({ccy}/t)</span></div>",
        unsafe_allow_html=True,
    )
    if not get_usd_per_cny():
        st.warning(
            "Spread: chybí kurz CNY z ČNB — přepočet CCMN (CNY/t) na USD/EUR nelze spočítat."
        )
    spread_cols = st.columns(len(_CCMN_SPREAD_METALS))
    for (metal_key, metal_name), col in zip(_CCMN_SPREAD_METALS, spread_cols):
        with col:
            _render_ccmn_spread_item(metal_key, metal_name, wm_data)


def _eurcny_sentence(move: float | None, gap: float | None) -> str:
    """Jedna věta k pohybu jüanu vůči euru. Bez pokynu k nákupu."""
    bits: list[str] = []
    if move is None:
        bits.append("Pohyb za 7 dní teď nejde spočítat.")
    elif move >= 0.15:
        bits.append(
            f"Za 7 dní je za euro víc jüanů ({move:+.1f} %). "
            "Při ceně v eurech je na tom dodavatelka líp."
        )
    elif move <= -0.15:
        bits.append(
            f"Za 7 dní je za euro míň jüanů ({move:+.1f} %). "
            "Další nabídka v eurech půjde spíš nahoru."
        )
    else:
        bits.append(f"Za 7 dní se kurz skoro nehnul ({move:+.1f} %).")
    if gap is not None and abs(gap) >= _ALERT_EURCNY_GAP_PCT:
        bits.append(
            f"Evropský kurz a čínský střed se ten den liší o {abs(gap):.2f} %."
        )
    return " ".join(bits)


def _render_eurcny_chart(title: str, *, allow_full: bool, view_key: str) -> None:
    """Graf jüanů za euro. ECB je hlavní řada, čínský střed a český lístek vedle."""
    frame, long_archive = load_eurcny_history()
    show_all = False
    if allow_full:
        show_all = st.checkbox(
            "Zobrazit celou uloženou historii",
            key="eurcny_show_all",
        )
    if frame is None or frame.empty:
        st.markdown(
            '<div class="error-box">Graf EUR/CNY — data nedostupná</div>',
            unsafe_allow_html=True,
        )
        return
    work = frame.copy()
    work["Close"] = work["ECB"]
    if not show_all:
        work = filter_history_by_period(work)
    if work is None or work.empty or int(work["Close"].notna().sum()) < 2:
        st.markdown(
            '<div class="error-box">Graf EUR/CNY — v tomhle období chybí řada ECB</div>',
            unsafe_allow_html=True,
        )
        return
    traces = []
    for column, name, color, dash in (
        ("CFETS", "Čínský střed", "#F0565E", "solid"),
        ("CNB", "Český lístek", "#94A3B8", "dot"),
    ):
        if column not in work.columns:
            continue
        series = pd.to_numeric(work[column], errors="coerce")
        if int(series.notna().sum()) < 2:
            continue
        traces.append({
            "y": series.tolist(),
            "name": name,
            "color": color,
            "dash": dash,
            "width": 1.6,
        })
    fig = interactive_line_chart(
        work,
        title,
        "#f59e0b",
        "CNY",
        extra_traces=traces or None,
        show_legend=bool(traces),
        tight_yaxis=True,
    )
    _render_chart_or_table(
        fig,
        work,
        [
            ("Close", "ECB", 4),
            ("CFETS", "Čínský střed", 4),
            ("CNB", "Český lístek", 4),
        ],
        view_key,
    )
    first = pd.Timestamp(frame["Date"].min())
    last = pd.Timestamp(frame["Date"].max())
    stored = "Uložená historie" if long_archive else "Zatím jen krátká řada ECB"
    scope = "celá uložená historie" if show_all else "zvolené období"
    st.caption(
        f"{stored} od {_fmt_fx_day(first)} do {_fmt_fx_day(last)}. "
        f"Graf teď ukazuje {scope}. Staré dny se nemažou."
    )


def _render_eurcny_for_metals() -> None:
    """EUR/CNY hned u spreadu CCMN vs LME. Stejný kurz platí pro měď i hliník."""
    frame, _long = load_eurcny_history()
    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown(
        "<div style='margin-bottom:8px;'>"
        "<span style='font-family:Inter, system-ui, sans-serif;font-size:0.7rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;'>"
        "EUR/CNY — jüany za euro, u CCMN vs LME</span></div>",
        unsafe_allow_html=True,
    )
    st.caption(
        "CCMN mědi a hliníku je v jüanech, solární nabídka v eurech. "
        "Spread výš se do dolarů přepočítává lístkem ČNB. "
        "Tady je kurz, který vidí dodavatelka: kolik jüanů dostane za jedno euro."
    )
    ecb, ecb_day = _eurcny_last(frame, "ECB")
    cfets, cfets_day = _eurcny_last(frame, "CFETS")
    cnb_rate, cnb_day = _eurcny_last(frame, "CNB")
    move = _close_trend_pct(_eurcny_close_frame(frame), 7)
    gap = _eurcny_gap_pct(frame)
    cards = (
        ("ECB", ecb, ecb_day, "Evropský referenční"),
        ("Čínský střed", cfets, cfets_day, "To vidí továrna ráno"),
        ("Český lístek", cnb_rate, cnb_day, "Přes korunu"),
    )
    cols = st.columns(3)
    for col, (label, value, day, unit) in zip(cols, cards):
        with col:
            if value:
                delta = move if label == "ECB" else None
                st.markdown(
                    metric_card(
                        label,
                        f"{value:.4f}",
                        f"{unit} · {_fmt_fx_day(day)}".strip(" ·"),
                        delta=delta,
                        delta_suffix=" % / 7D",
                        card_class="card-cny fx-compact",
                    ),
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    error_card(label, "card-cny fx-compact", "Data nedostupná"),
                    unsafe_allow_html=True,
                )
    sentence = _eurcny_sentence(move, gap)
    hot = (
        (move is not None and abs(move) >= _ALERT_EURCNY_7D_PCT)
        or (gap is not None and abs(gap) >= _ALERT_EURCNY_GAP_PCT)
    )
    if hot:
        st.warning(sentence)
    else:
        st.caption(sentence)
    period_lbl = get_chart_period_label()
    _render_eurcny_chart(
        f"EUR/CNY — {period_lbl}",
        allow_full=True,
        view_key="chart_view_eurcny_kovy",
    )


# ──────────────────────────────────────────────────────────────────────────────
#  SEKCE 2: MĚNY (FX)
# ──────────────────────────────────────────────────────────────────────────────

def render_fx() -> None:
    """Sekce 2 – všechny karty z jednoho lístku ČNB, grafy z Yahoo."""

    cnb = fetch_cnb_rates()
    cnb_live = cnb is not None

    section_header(
        "💱", t("Měnové Kurzy — ČNB"),
        badge_html(cnb_live, "ČNB"),
        badge_html(True, "Yahoo grafy"),
    )
    _health_row([
        _cnb_health(cnb),
        _fx_chart_health(),
    ])

    if not cnb_live:
        st.warning(t("ČNB: kurzovní lístek se nepodařilo načíst — karty budou nedostupné."))
    elif "CNY" not in cnb:
        st.warning(
            t("ČNB: v denním kurzovním lístku chybí kód CNY — kurz jüanu nelze zobrazit.")
        )

    period = get_chart_period()
    period_lbl = get_chart_period_label()
    eurcny_fx_frame, _eurcny_fx_long = load_eurcny_history()

    fx_cards = [
        ("USD", "CZK", "USD/CZK", "Americký dolar", "card-usd", "usd"),
        ("EUR", "CZK", "EUR/CZK", "Euro", "card-eur", "eur"),
        ("CNY", "CZK", "CNY/CZK", "Čínský jüan", "card-cny", "cny"),
        ("EUR", "USD", "EUR/USD", "Euro / USD", "card-eur", "eurusd"),
        ("USD", "EUR", "USD/EUR", "Dolar / Euro", "card-usd", "usdeur"),
        ("EUR", "CNY", "EUR/CNY", "Jüanů za 1 euro", "card-cny", "eurcny"),
    ]
    for row in (fx_cards[:3], fx_cards[3:]):
        cols = st.columns(3)
        for spec, col in zip(row, cols):
            base, quote, pair, subtitle, cls, spark_kind = spec
            if pair == "EUR/CNY":
                ecb_now, ecb_day = _eurcny_last(eurcny_fx_frame, "ECB")
                if ecb_now:
                    value = ecb_now
                    subtitle = f"ECB {_fmt_fx_day(ecb_day)}".strip()
                else:
                    value = cnb_cross("EUR", "CNY", cnb)
                    subtitle = "přes lístek ČNB"
            else:
                value = cnb_cross(base, quote, cnb)
            with col:
                if value:
                    st.markdown(
                        metric_card(
                            pair,
                            f"{value:.4f}",
                            subtitle,
                            card_class=f"{cls} fx-compact",
                            sparkline_html=_fx_sparkline_html(spark_kind, cls),
                        ),
                        unsafe_allow_html=True,
                    )
                else:
                    missing = "Data nedostupná" if pair == "EUR/CNY" else "Data nedostupná · ČNB"
                    st.markdown(
                        error_card(pair, f"{cls} fx-compact", missing),
                        unsafe_allow_html=True,
                    )

    st.markdown("<br>", unsafe_allow_html=True)

    # ── Interaktivní grafy (globální období, Yahoo) ───────────────────────────
    fx_charts = [
        ("CNY/CZK", "#ef4444", "CZK", "cny"),
        ("EUR/CZK", "#3b82f6", "CZK", "eur"),
        ("USD/CZK", "#22c55e", "CZK", "usd"),
        ("EUR/USD", "#8b5cf6", "USD", "eurusd"),
        ("EUR/CNY", "#f59e0b", "CNY", "eurcny"),
    ]
    col_a, col_b = st.columns(2)
    chart_cols = [col_a, col_b, col_a, col_b, col_a]

    for (pair, color, unit, kind), col in zip(fx_charts, chart_cols):
        with col:
            derived = False
            if kind == "cny":
                hist, derived = fetch_cny_czk_history(period)
            elif kind == "eur":
                hist = fetch_fx_history("EURCZK=X", period)
            elif kind == "usd":
                hist = fetch_fx_history("USDCZK=X", period)
            elif kind == "eurcny":
                _render_eurcny_chart(
                    f"EUR/CNY — {period_lbl}",
                    allow_full=False,
                    view_key="chart_view_eurcny_meny",
                )
                continue
            else:
                hist = fetch_fx_history("EURUSD=X", period)
            if hist is not None and not hist.empty:
                if kind == "cny" and derived:
                    sub = " · odvozeno USDCZK×CNYUSD"
                else:
                    sub = ""
                fig = interactive_line_chart(
                    hist,
                    f"{pair} — {period_lbl}{sub}",
                    color,
                    unit,
                    tight_yaxis=True,
                )
                _render_chart_or_table(
                    fig,
                    hist,
                    [("Close", f"{pair} ({unit})", 4)],
                    f"chart_view_fx_{kind}",
                )
            else:
                st.markdown(
                    f'<div class="error-box">Graf {pair} — data nedostupná (Yahoo)</div>',
                    unsafe_allow_html=True,
                )

    # USD/EUR graf (inverze EUR/USD historie)
    st.markdown("<br>", unsafe_allow_html=True)
    hist_eu = fetch_fx_history("EURUSD=X", period)
    if hist_eu is not None and not hist_eu.empty:
        hist_ue = hist_eu.copy()
        hist_ue["Close"] = 1.0 / hist_ue["Close"]
        fig_ue = interactive_line_chart(
            hist_ue,
            f"USD/EUR — {period_lbl}",
            "#22c55e",
            "EUR",
            tight_yaxis=True,
        )
        _render_chart_or_table(
            fig_ue,
            hist_ue,
            [("Close", "USD/EUR", 4)],
            "chart_view_fx_usdeur",
        )

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)


# ──────────────────────────────────────────────────────────────────────────────
#  SEKCE 3: ROPA A PLASTY
# ──────────────────────────────────────────────────────────────────────────────

_CABLE_RECIPES: dict[str, dict[str, float]] = {
    "Měděný silový": {"copper": 62.0, "aluminum": 0.0, "pvc": 18.0, "xlpe": 15.0, "lldpe": 5.0},
    "Hliníkový silový": {"copper": 0.0, "aluminum": 55.0, "pvc": 25.0, "xlpe": 15.0, "lldpe": 5.0},
    "Solární Cu + XLPE": {"copper": 70.0, "aluminum": 0.0, "pvc": 0.0, "xlpe": 30.0, "lldpe": 0.0},
}
_CABLE_PARTS: tuple[tuple[str, str], ...] = (
    ("copper", "Měď"),
    ("aluminum", "Hliník"),
    ("pvc", "PVC"),
    ("xlpe", "XLPE"),
    ("lldpe", "LLDPE"),
)


def _cable_index(weights: dict[str, float], moves: dict[str, float | None]) -> dict | None:
    """Vážený pohyb receptury. Srovná ho s pohybem jen kovu ve stejné receptuře."""
    total = sum(float(weights.get(key) or 0.0) for key, _label in _CABLE_PARTS)
    if total <= 0:
        return None
    used = 0.0
    index_acc = 0.0
    metal_w = 0.0
    metal_acc = 0.0
    rows: list[dict] = []
    for key, label in _CABLE_PARTS:
        weight = float(weights.get(key) or 0.0)
        move = moves.get(key)
        share = weight / total * 100.0
        if weight > 0 and move is not None:
            used += weight
            index_acc += weight * float(move)
            if key in ("copper", "aluminum"):
                metal_w += weight
                metal_acc += weight * float(move)
        rows.append({"label": label, "weight": weight, "share": share, "move": move})
    if used <= 0:
        return None
    index = index_acc / used
    metal = metal_acc / metal_w if metal_w > 0 else None
    gap = None if metal is None else index - metal
    return {
        "index": index,
        "metal": metal,
        "gap": gap,
        "used_pct": used / total * 100.0,
        "rows": rows,
    }


def _render_cable_price_index(brent_now: float | None) -> None:
    """Jestli se cena kabelu hýbe jinak než samotný kov v receptuře."""
    st.markdown("#### Index ceny kabelu")
    st.caption(
        "Váhy jsou podíl suroviny v ceně kabelu. Za 30 dní srovná pohyb receptury "
        "s pohybem jen mědi a hliníku v ní. Plasty jsou model z Brentu, ne burza."
    )
    preset_names = list(_CABLE_RECIPES)
    preset = st.selectbox("Receptura", preset_names, key="cable_recipe")
    if preset not in _CABLE_RECIPES:
        preset = preset_names[0]
    if st.session_state.get("_cable_recipe_applied") != preset:
        for key, value in _CABLE_RECIPES[preset].items():
            st.session_state[f"cable_w_{key}"] = float(value)
        st.session_state["_cable_recipe_applied"] = preset
        st.rerun()
    weight_cols = st.columns(len(_CABLE_PARTS))
    weights: dict[str, float] = {}
    for col, (key, label) in zip(weight_cols, _CABLE_PARTS):
        weights[key] = float(col.number_input(
            f"{label} %",
            min_value=0.0,
            max_value=100.0,
            step=1.0,
            key=f"cable_w_{key}",
        ))
    brent_new = _brent_close_n_days_ago(_PLASTIC_LAG_DAYS) or brent_now
    brent_old = _brent_close_n_days_ago(_PLASTIC_LAG_DAYS + 30)
    plastic_note = "Plasty berou Brent se zpožděním 6 týdnů, a ten stejný posun o 30 dní zpátky."
    if brent_old is None:
        brent_new = brent_now
        brent_old = _brent_close_n_days_ago(30)
        plastic_note = "Historie se zpožděním chybí, plasty jedou z dnešního Brentu proti Brentu před 30 dny."
    moves: dict[str, float | None] = {
        "copper": _wm_trend_pct("copper", 30),
        "aluminum": _wm_trend_pct("aluminum", 30),
    }
    now_p = calc_plastic_prices(brent_new)
    old_p = calc_plastic_prices(brent_old)
    for key in ("pvc", "xlpe", "lldpe"):
        if not now_p or not old_p or key not in now_p or key not in old_p:
            moves[key] = None
            continue
        old_price = float(old_p[key]["price"])
        if old_price <= 0:
            moves[key] = None
            continue
        moves[key] = (float(now_p[key]["price"]) / old_price - 1.0) * 100.0
    built = _cable_index(weights, moves)
    if built is None:
        st.info("Dej aspoň jedné složce váhu a počkej na data, ať je co srovnat.")
        return
    c_idx, c_metal, c_gap = st.columns(3)
    c_idx.metric("Kabel za 30 dní", _signed_pct(built["index"]))
    c_metal.metric(
        "Jen kov v receptuře",
        _signed_pct(built["metal"]) if built["metal"] is not None else "—",
    )
    c_gap.metric(
        "Rozdíl proti kovu",
        _signed_pct(built["gap"]) if built["gap"] is not None else "—",
    )
    metal_weight = float(weights.get("copper") or 0) + float(weights.get("aluminum") or 0)
    if built["metal"] is None and metal_weight > 0:
        st.info("Pohyb mědi nebo hliníku teď chybí. Index je jen ze složek, které mají data.")
    elif built["metal"] is None:
        st.info("V receptuře není měď ani hliník. Index je jen z plastů, s kovem ho nesrovnávám.")
    elif abs(float(built["gap"])) < 0.15:
        st.success("Kabel se za 30 dní hýbe skoro stejně jako kov v receptuře.")
    elif float(built["gap"]) > 0:
        st.warning("Kabel jde nahoru víc než samotný kov. Táhnou ho ostatní složky, ne jen burza.")
    else:
        st.info("Kabel je níž než samotný kov. Ostatní složky ho brzdí.")
    total_w = sum(float(weights.get(key) or 0.0) for key, _lbl in _CABLE_PARTS)
    if abs(total_w - 100.0) >= 0.5:
        st.caption(
            f"Součet zadaných vah je {format_num(total_w, 0)} % — pro výpočet indexu se automaticky přepočítávají na 100 % (sloupec Podíl)."
        )
    if built["used_pct"] < 99.5:
        st.caption(f"Do indexu šlo {format_num(built['used_pct'], 0)} % vah. Zbytek nemá pohyb za 30 dní.")
    used_w = sum(
        float(r["weight"]) for r in built["rows"]
        if float(r["weight"]) > 0 and r["move"] is not None
    )
    table_rows = []
    for row in built["rows"]:
        if row["weight"] <= 0:
            continue
        move = row["move"]
        eff_share = (float(row["weight"]) / used_w * 100.0) if (used_w > 0 and move is not None) else row["share"]
        contribution = None if move is None else eff_share / 100.0 * float(move)
        table_rows.append([
            row["label"],
            _nakup_num(row["weight"], 0) + " %",
            _nakup_num(eff_share, 1) + " %",
            _signed_pct(move),
            _signed_pct(contribution),
        ])
    if table_rows:
        st.markdown(_nakup_fit_html([
            ("Složka", "22%", ""),
            ("Váha", "16%", "num"),
            ("Podíl", "18%", "num"),
            ("Pohyb 30 dní", "22%", "num"),
            ("Příspěvek", "22%", "num"),
        ], table_rows), unsafe_allow_html=True)
    st.caption(plastic_note)


def render_oil_plastics() -> None:
    """Sekce 3 – ropa Brent/WTI, proxy model cen plastů, SMA 20/50, predikce."""

    oil = fetch_oil_data()
    brent_price = (oil or {}).get("brent", {}).get("price")
    brent_delta = (oil or {}).get("brent", {}).get("delta")
    live = brent_price is not None
    brent_lag = _brent_close_n_days_ago(_PLASTIC_LAG_DAYS)
    brent_lag_delta = _brent_lagged_delta(_PLASTIC_LAG_DAYS)
    plastics = calc_plastic_prices(brent_lag or brent_price) if (brent_lag or brent_price) else None
    plastics_spot = calc_plastic_prices(brent_price) if brent_price else None
    used_lag = brent_lag is not None

    if not live:
        st.warning(t("Brent (BZ=F): Yahoo Finance nevrátilo živou cenu — data nedostupná."))

    section_header(
        "🛢️", t("Ropa & Plasty — Proxy Model"),
        badge_html(live, "Yahoo Finance"),
        badge_html(False, "", model=True) if plastics else badge_html(False),
    )
    _health_row([
        _oil_leg_health(oil, "brent", "Brent"),
        _oil_leg_health(oil, "wti", "WTI"),
    ])

    ccy_oil = get_display_currency()
    oil_unit = oil_unit_label()
    oil_d_suffix = currency_delta_suffix()
    plastic_unit = f"{ccy_oil}/t (model)"

    col_br, col_wt, col_spr, col_pvc, col_xlpe = st.columns(5)

    with col_br:
        if oil and "brent" in oil:
            b = oil["brent"]
            st.markdown(metric_card(
                "Brent Crude Oil",
                format_oil_price(b["price"]),
                oil_unit,
                delta=usd_to_display(b["delta"], ccy_oil),
                delta_suffix=oil_d_suffix,
                card_class="card-oil",
                extra=f"den {b['delta_pct']:+.1f} %" if b.get("delta_pct") is not None else None,
            ), unsafe_allow_html=True)
        else:
            st.markdown(
                error_card("Brent Crude Oil", "card-oil", "Data nedostupná"),
                unsafe_allow_html=True,
            )

    with col_wt:
        if oil and "wti" in oil:
            w = oil["wti"]
            st.markdown(metric_card(
                "WTI Crude Oil",
                format_oil_price(w["price"]),
                oil_unit,
                delta=usd_to_display(w["delta"], ccy_oil),
                delta_suffix=oil_d_suffix,
                card_class="card-oil",
                extra=f"den {w['delta_pct']:+.1f} %" if w.get("delta_pct") is not None else None,
            ), unsafe_allow_html=True)
        else:
            st.markdown(error_card("WTI Crude Oil", "card-oil"), unsafe_allow_html=True)

    with col_spr:
        if oil and "brent" in oil and "wti" in oil:
            spread_usd = oil["brent"]["price"] - oil["wti"]["price"]
            spread_disp = usd_to_display(spread_usd, ccy_oil)
            st.markdown(metric_card(
                "Brent / WTI",
                format_oil_price(spread_usd) if spread_disp is not None else "N/A",
                oil_unit,
                card_class="card-neutral",
                extra="prémie Brent nad WTI",
            ), unsafe_allow_html=True)
        else:
            st.markdown(error_card("Brent / WTI", "card-neutral"), unsafe_allow_html=True)

    for col, key, label in (
        (col_pvc, "pvc", "PVC granulát"),
        (col_xlpe, "xlpe", "XLPE granulát"),
    ):
        with col:
            if plastics and key in plastics:
                px_usd = plastics[key]["price"]
                px_disp = usd_to_display(px_usd, ccy_oil)
                slope = float(plastics[key]["slope"])
                ref_delta = brent_lag_delta if used_lag else brent_delta
                d_usd = (slope * float(ref_delta)) if ref_delta is not None else None
                d_disp = usd_to_display(d_usd, ccy_oil) if d_usd is not None else None
                spot_txt = ""
                if used_lag and plastics_spot and key in plastics_spot:
                    spot_disp = usd_to_display(plastics_spot[key]["price"], ccy_oil)
                    spot_txt = f"spot dnes ~{format_num(spot_disp, 0)}"
                extra = " · ".join(
                    x for x in (
                        f"Brent −{_PLASTIC_LAG_DAYS // 7}t" if used_lag else "Brent spot (bez historie)",
                        spot_txt,
                    ) if x
                )
                st.markdown(
                    metric_card(
                        label,
                        format_num(px_disp, 0, prefix="~") if px_disp is not None else "N/A",
                        plastic_unit,
                        delta=d_disp,
                        delta_suffix=f" {ccy_oil}",
                        card_class="card-plastic",
                        extra=extra or None,
                    ),
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(error_card(label, "card-plastic"), unsafe_allow_html=True)

    lag_note = (
        f"Karty PVC/XLPE berou Brent před <strong>{_PLASTIC_LAG_DAYS} dny</strong> "
        f"(střed pásma 4–8 týdnů), ne dnešní spot — petrochemie se hýbe se zpožděním."
        if used_lag else
        "Historie Brentu chybí, proxy je z <strong>dnešního</strong> spotu (bez zpoždění)."
    )
    st.markdown(
        f'<div class="warning-box">'
        f"⚠️ <strong>Model plastů</strong> je orientační lineární odhad z Brent, "
        f"ne burzovní kotace. {lag_note} "
        "Skutečný granulát závisí na alokaci kraků, kontraktech a logistice. "
        "PA12 v silových kabelech skoro nefiguruje, proto v kartách není."
        "</div>",
        unsafe_allow_html=True,
    )

    st.markdown("<br>", unsafe_allow_html=True)
    _render_cable_price_index(brent_price)
    st.markdown("<br>", unsafe_allow_html=True)

    period_lbl = get_chart_period_label()
    st.markdown(
        "<div style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;margin-bottom:8px;'>"
        f"Brent Crude (BZ=F) — historie &amp; SMA 20 / SMA 50 · {period_lbl}</div>",
        unsafe_allow_html=True,
    )
    oil_full = _yf_history("BZ=F")
    oil_plot = None
    if oil_full is not None and not oil_full.empty:
        oil_sma = _add_sma_columns(apply_currency_to_df(oil_full.copy()))
        oil_plot = filter_history_by_period(oil_sma)
        fig_oil = interactive_oil_chart(
            oil_plot,
            f"Brent Crude Oil ({ccy_oil}) — {period_lbl} · SMA 20 / SMA 50",
            "#f59e0b",
            320,
        )
        if oil_plot is not None and not oil_plot.empty:
            _render_chart_or_table(
                fig_oil,
                oil_plot,
                [
                    ("Close", f"Brent ({ccy_oil}/bbl)", 2),
                    ("SMA20", "SMA 20d", 2),
                    ("SMA50", "SMA 50d", 2),
                ],
                "chart_view_brent",
            )
        else:
            st.markdown(
                '<div class="error-box">Graf ropy momentálně nedostupný</div>',
                unsafe_allow_html=True,
            )
    else:
        st.markdown(
            '<div class="error-box">Graf ropy momentálně nedostupný</div>',
            unsafe_allow_html=True,
        )

    st.markdown("<br>", unsafe_allow_html=True)

    col_g, col_t = st.columns([3, 1])
    with col_g:
        sma_now = ""
        if oil_plot is not None and not oil_plot.empty:
            last = oil_plot.iloc[-1]
            if "SMA20" in last and pd.notna(last["SMA20"]):
                sma20 = float(last["SMA20"])
                sma50 = (
                    float(last["SMA50"])
                    if "SMA50" in last and pd.notna(last["SMA50"]) else None
                )
                close = float(last["Close"])
                vs20 = "nad" if close >= sma20 else "pod"
                sma_now = (
                    f"Poslední close je <strong>{vs20} SMA20</strong> "
                    f"({format_num(sma20, 2)} {ccy_oil}/bbl"
                    + (f", SMA50 {format_num(sma50, 2)}" if sma50 is not None else "")
                    + ")."
                )
        st.markdown(
            f'<div class="info-box">'
            f"Graf: <strong>oranžová</strong> = Brent spot, "
            f"<strong>modrá tečkovaná</strong> = SMA 20d, "
            f"<strong>fialová čárkovaná</strong> = SMA 50d. "
            f"{sma_now} Historie z Yahoo (robot_history.csv)."
            f"</div>",
            unsafe_allow_html=True,
        )

    with col_t:
        if plastics:
            ccy_hdr = f"{ccy_oil}/t"
            rows = []
            for k in ("pvc", "xlpe", "lldpe"):
                p = plastics[k]
                disp = usd_to_display(p["price"], ccy_oil)
                rows.append(
                    f'<tr><td>{p["desc"]}<br>'
                    f'<span style="color:#8D99AB;font-size:0.65rem;">{p["formula"]}</span></td>'
                    f'<td style="color:#14b8a6;text-align:right;">{format_num(disp, 0, prefix="~")}</td></tr>'
                )
            brent_used = plastics["_brent"]
            st.markdown(
                f'<div class="data-table-wrap" style="height:100%;">'
                f"<table><thead><tr><th>Materiál</th>"
                f'<th style="text-align:right;">{ccy_hdr}</th></tr></thead>'
                f"<tbody>{''.join(rows)}</tbody></table>"
                f'<p style="margin-top:12px;font-family:\'IBM Plex Mono\',monospace;'
                f'font-size:0.65rem;color:#8D99AB;line-height:1.7;">'
                f"Brent v modelu:<br><strong style=\"color:#E9EDF3;\">"
                f"${brent_used:.2f}/bbl</strong>"
                f"{' (před 6 týdny)' if used_lag else ' (spot)'}"
                f"<br>LLDPE jen v tabulce — separátor, ne karta."
                f"</p></div>",
                unsafe_allow_html=True,
            )

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown(
        "<div style='display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:8px;'>"
        "<span style='font-family:Inter, system-ui, sans-serif;font-size:0.75rem;font-weight:700;"
        "color:#8D99AB;text-transform:uppercase;letter-spacing:1px;'>"
        f"Predikce trendu Brent — ~1 měsíc dopředu ({oil_unit})</span>"
        f"{badge_html(False, 'statistická extrapolace', model=True)}</div>",
        unsafe_allow_html=True,
    )
    st.markdown(
        '<div class="warning-box">⚠️ <strong>Stejný model jako u kovů</strong> — '
        "Trend / Holt / návrat k SMA50. Není to předpověď OPEC ani zásob EIA. "
        "Proxy plastů z predikce Brentu nepočítáme dopředu (lag 4–8 týdnů by to zkreslil).</div>",
        unsafe_allow_html=True,
    )
    if ccy_oil == "EUR" and not get_eurusd_rate():
        st.warning("Predikce ropy: chybí kurz EUR/USD — přepněte na USD.")
    elif oil_full is not None and not oil_full.empty:
        oil_fc = apply_currency_to_df(oil_full.copy())
        _render_forecast_for_metal("Brent Crude", "#f59e0b", oil_fc, oil_unit, decimals=2)
    else:
        st.markdown(
            '<div class="error-box">Predikce Brent: historie BZ=F není k dispozici</div>',
            unsafe_allow_html=True,
        )

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)


# ──────────────────────────────────────────────────────────────────────────────
#  SEKCE 4: NÁKUP A LANDED COSTS
# ──────────────────────────────────────────────────────────────────────────────

_EXACT_HS_DUTIES = {
    "85446010": {"label": "Solární kabel / Kabel > 1000V Cu", "duty": 3.7},
    "85446090": {"label": "Kabel 3.6/6.6kV (Ostatní)", "duty": 3.7},
    "85444991": {"label": "Silový kabel 0,6/1kV", "duty": 3.3},
    "85444995": {"label": "Kabel > 80V <= 1000V (Cu/Al)", "duty": 3.3},
    "85444290": {"label": "Kabel s konektory", "duty": 3.3},
    "85444993": {"label": "Datový/Komunikační kabel <= 80V", "duty": 0.0},
    "85444920": {"label": "Ethernetový kabel v metráži", "duty": 0.0},
    "85447000": {"label": "Optický kabel", "duty": 0.0},
    "70196990": {"label": "Firesleeve HTFS", "duty": 7.0},
    "39209928": {"label": "HTFT silicone rubber firesleeve tape", "duty": 6.5},
    "39269097": {"label": "Heatshrink end caps", "duty": 6.5},
}

_HS_SELECTBOX_OPTIONS = [f"{k} - {v['label']}" for k, v in _EXACT_HS_DUTIES.items()]

_DEFAULT_INVOICE_DUTY = 3.7
_DEFAULT_IMPORT_HS_LABEL = f"85446010 - {_EXACT_HS_DUTIES['85446010']['label']}"

_INVOICE_COL_NAME = "Název / Typ kabelu"
_INVOICE_COL_QTY = "Množství (m)"
_INVOICE_COL_PRICE = "Nákupní cena za 1m (EUR)"
_INVOICE_COL_HS = "HS Kód / Nápověda"
_INVOICE_COL_DUTY = "Aplikované clo (%)"
_INVOICE_COL_CCY = "Měna"


def _extract_hs_code(hs_label: object) -> str:
    """Vytáhne 8místný HS kód z popisku selectboxu."""
    if hs_label is None or pd.isna(hs_label):
        return ""
    return "".join(c for c in str(hs_label) if c.isdigit())[:8]


def _hs_label_for_code(code: str) -> str:
    """Sjednocený popisek HS kategorie pro selectbox."""
    info = _EXACT_HS_DUTIES[code]
    return f"{code} - {info['label']}"


def _duty_for_hs_label(hs_label: object, *, force_zero: bool = False) -> float:
    """Clo (%) podle HS popisku; výchozí 3,7 % pokud kód není ve slovníku."""
    if force_zero:
        return 0.0
    code = _extract_hs_code(hs_label)
    if code in _EXACT_HS_DUTIES:
        return float(_EXACT_HS_DUTIES[code]["duty"])
    return _DEFAULT_INVOICE_DUTY


def _normalize_hs_label(hs_label: object) -> str:
    """Sjednotí HS popisek na platnou volbu selectboxu."""
    if hs_label is None or pd.isna(hs_label):
        return _DEFAULT_IMPORT_HS_LABEL
    hs_raw = str(hs_label).strip()
    if not hs_raw or hs_raw.lower() in ("nan", "none", "<na>"):
        return _DEFAULT_IMPORT_HS_LABEL
    code = _extract_hs_code(hs_raw)
    if code in _EXACT_HS_DUTIES:
        return _hs_label_for_code(code)
    if hs_raw in _HS_SELECTBOX_OPTIONS:
        return hs_raw
    return _DEFAULT_IMPORT_HS_LABEL


def _apply_duty_from_hs_column(df: pd.DataFrame, *, force_zero: bool = False) -> pd.DataFrame:
    """Přepočítá sloupec cla z HS kódů (při změně původu/A.TR nebo importu). Nemění ceny ani množství."""
    if df is None or df.empty:
        return df
    out = df.copy().reset_index(drop=True)
    if _INVOICE_COL_HS not in out.columns:
        out[_INVOICE_COL_HS] = _DEFAULT_IMPORT_HS_LABEL
    out[_INVOICE_COL_HS] = out[_INVOICE_COL_HS].apply(_normalize_hs_label)
    out[_INVOICE_COL_DUTY] = out[_INVOICE_COL_HS].apply(
        lambda hs: _duty_for_hs_label(hs, force_zero=force_zero)
    )
    return out


def _reconcile_invoice_editor(
    prev_snapshot: pd.DataFrame | None,
    edited_df: pd.DataFrame,
    editor_state: dict,
    *,
    zero_duty: bool,
    entry_ccy: str,
) -> tuple[pd.DataFrame, bool]:
    """
    Synchronizuje změny ze st.data_editor (včetně 2., 3., ... řádku):
    - přidaný řádek -> doplní výchozí měnu, HS kód a odpovídající clo (bez ztráty zapsaných hodnot),
    - změna HS kódu na existujícím řádku -> přepočítá clo dle sazebníku (i po ruční úpravě cla),
    - ruční změna cla bez změny HS -> zachová se (mimo režim zero_duty: EU / Turecko A.TR).
    Vrací (upravený_df, potřeba_překreslit_editor).
    """
    out = edited_df.copy().reset_index(drop=True)
    if "_row_id" in out.columns:
        out = out.drop(columns=["_row_id"])
    if _INVOICE_COL_CCY not in out.columns:
        out[_INVOICE_COL_CCY] = entry_ccy
    if _INVOICE_COL_HS not in out.columns:
        out[_INVOICE_COL_HS] = _DEFAULT_IMPORT_HS_LABEL
    if _INVOICE_COL_DUTY not in out.columns:
        out[_INVOICE_COL_DUTY] = 0.0 if zero_duty else _DEFAULT_INVOICE_DUTY
    if _COL_KG not in out.columns:
        out[_COL_KG] = pd.NA

    prev = prev_snapshot.reset_index(drop=True) if isinstance(prev_snapshot, pd.DataFrame) else pd.DataFrame()
    added_rows = (editor_state or {}).get("added_rows") or []
    prev_len = len(prev)
    cur_len = len(out)
    needs_sync = False

    def _fix_row_ccy(pos: int) -> None:
        nonlocal needs_sync
        raw_ccy = out.at[pos, _INVOICE_COL_CCY]
        ccy_s = "" if (raw_ccy is None or pd.isna(raw_ccy)) else str(raw_ccy).strip()
        if ccy_s not in _LANDED_CCYS:
            out.at[pos, _INVOICE_COL_CCY] = entry_ccy
            needs_sync = True

    if cur_len == prev_len:
        for pos in range(cur_len):
            _fix_row_ccy(pos)
            raw_hs = out.at[pos, _INVOICE_COL_HS]
            norm_hs = _normalize_hs_label(raw_hs)
            prev_hs = _normalize_hs_label(prev.at[pos, _INVOICE_COL_HS])

            if raw_hs is None or pd.isna(raw_hs) or str(raw_hs).strip() != norm_hs:
                out.at[pos, _INVOICE_COL_HS] = norm_hs
                needs_sync = True

            cur_duty = pd.to_numeric(out.at[pos, _INVOICE_COL_DUTY], errors="coerce")
            if zero_duty:
                if pd.isna(cur_duty) or float(cur_duty) != 0.0:
                    out.at[pos, _INVOICE_COL_DUTY] = 0.0
                    needs_sync = True
            elif norm_hs != prev_hs:
                new_duty = _duty_for_hs_label(norm_hs, force_zero=False)
                if pd.isna(cur_duty) or abs(float(cur_duty) - new_duty) > 1e-6:
                    out.at[pos, _INVOICE_COL_DUTY] = new_duty
                    needs_sync = True
            elif pd.isna(cur_duty):
                out.at[pos, _INVOICE_COL_DUTY] = _duty_for_hs_label(norm_hs, force_zero=False)
                needs_sync = True

    elif cur_len > prev_len:
        for pos in range(prev_len):
            _fix_row_ccy(pos)
            if zero_duty:
                cur_duty = pd.to_numeric(out.at[pos, _INVOICE_COL_DUTY], errors="coerce")
                if pd.isna(cur_duty) or float(cur_duty) != 0.0:
                    out.at[pos, _INVOICE_COL_DUTY] = 0.0
                    needs_sync = True

        new_count = cur_len - prev_len
        recent_added = added_rows[-new_count:] if len(added_rows) >= new_count else []
        for idx_in_new, pos in enumerate(range(prev_len, cur_len)):
            _fix_row_ccy(pos)
            add_dict = recent_added[idx_in_new] if idx_in_new < len(recent_added) else {}
            raw_hs = out.at[pos, _INVOICE_COL_HS]
            norm_hs = _normalize_hs_label(raw_hs)
            if raw_hs is None or pd.isna(raw_hs) or str(raw_hs).strip() != norm_hs:
                out.at[pos, _INVOICE_COL_HS] = norm_hs
                needs_sync = True

            cur_duty = pd.to_numeric(out.at[pos, _INVOICE_COL_DUTY], errors="coerce")
            duty_in_add = _INVOICE_COL_DUTY in add_dict and pd.notna(add_dict.get(_INVOICE_COL_DUTY))
            # Pokud uživatel při přidání řádku rovnou zvolil jiný HS kód a nechal výchozí clo 3.7 %, dopočítáme clo z HS
            auto_default_duty = (
                duty_in_add
                and abs(float(add_dict[_INVOICE_COL_DUTY]) - _DEFAULT_INVOICE_DUTY) < 1e-6
                and norm_hs != _DEFAULT_IMPORT_HS_LABEL
            )

            if zero_duty:
                if pd.isna(cur_duty) or float(cur_duty) != 0.0:
                    out.at[pos, _INVOICE_COL_DUTY] = 0.0
                    needs_sync = True
            elif not duty_in_add or auto_default_duty or pd.isna(cur_duty):
                expected_duty = _duty_for_hs_label(norm_hs, force_zero=False)
                if pd.isna(cur_duty) or abs(float(cur_duty) - expected_duty) > 1e-6:
                    out.at[pos, _INVOICE_COL_DUTY] = expected_duty
                    needs_sync = True

    else:
        for pos in range(cur_len):
            _fix_row_ccy(pos)
            raw_hs = out.at[pos, _INVOICE_COL_HS]
            norm_hs = _normalize_hs_label(raw_hs)
            if raw_hs is None or pd.isna(raw_hs) or str(raw_hs).strip() != norm_hs:
                out.at[pos, _INVOICE_COL_HS] = norm_hs
                needs_sync = True
            cur_duty = pd.to_numeric(out.at[pos, _INVOICE_COL_DUTY], errors="coerce")
            if zero_duty:
                if pd.isna(cur_duty) or float(cur_duty) != 0.0:
                    out.at[pos, _INVOICE_COL_DUTY] = 0.0
                    needs_sync = True
            elif pd.isna(cur_duty):
                out.at[pos, _INVOICE_COL_DUTY] = _duty_for_hs_label(norm_hs, force_zero=False)
                needs_sync = True

    return out, needs_sync


def _read_pohoda_upload(uploaded_file) -> pd.DataFrame:
    """Načte CSV nebo Excel z Pohody (zvládá středník, čárku, UTF-8 i Windows-1250)."""
    if uploaded_file.name.lower().endswith(".csv"):
        for encoding in ("utf-8-sig", "cp1250", "latin1"):
            for sep in (";", ","):
                try:
                    uploaded_file.seek(0)
                    df_try = pd.read_csv(uploaded_file, sep=sep, encoding=encoding, header=None)
                    if df_try.shape[1] > 1:
                        return df_try
                except Exception:
                    continue
        uploaded_file.seek(0)
        return pd.read_csv(uploaded_file, sep=None, engine="python", encoding="utf-8-sig", header=None)
    return pd.read_excel(uploaded_file, header=None)


def _parse_pohoda_number(token: object) -> float | None:
    """Bezpečně převede číslo z exportu Pohody (1.234,56 / 1,234.56 / s měnou)."""
    if token is None or (not isinstance(token, str) and pd.isna(token)):
        return None
    s = str(token).strip()
    if not s or "%" in s:
        return None
    clean = (
        s.replace(" ", "")
        .replace("\xa0", "")
        .replace("€", "")
        .replace("$", "")
        .replace("Kč", "")
        .replace("EUR", "")
        .replace("USD", "")
        .replace("CZK", "")
        .replace("eur", "")
        .replace("usd", "")
        .replace("czk", "")
    )
    if not clean:
        return None
    try:
        if "." in clean and "," in clean:
            if clean.rfind(".") > clean.rfind(","):
                clean = clean.replace(",", "")
            else:
                clean = clean.replace(".", "").replace(",", ".")
        else:
            clean = clean.replace(",", ".")
        return float(clean)
    except ValueError:
        return None


def _detect_pohoda_ccy(token: object, fallback: str) -> str:
    """Z buňky měny nebo cenového tokenu vyčte EUR / USD / CZK."""
    if token is None or (not isinstance(token, str) and pd.isna(token)):
        return fallback
    s = str(token).strip().upper()
    if "USD" in s or "$" in s:
        return "USD"
    if "CZK" in s or "KČ" in s:
        return "CZK"
    if "EUR" in s or "€" in s:
        return "EUR"
    return fallback


def _parse_pohoda_invoice_df(
    df_in: pd.DataFrame,
    *,
    zero_duty: bool,
    entry_ccy: str,
) -> tuple[list[dict], bool]:
    """
    Parsuje export z Pohody (CSV / Excel):
    - primárně podle nalezených sloupců hlavičky (označení, množství, j.cena, volitelně měna a HS),
    - záloha: původní heuristika prvního textu a prvních dvou čísel na řádku.
    Vrací (seznam_řádků, použito_mapování_hlavičky).
    """
    _balast_kw = (
        "celkem", "total", "zaokrouhl", "dph", "záloha", "tax",
        "subtotal", "page", "strana", "vystavil", "slev", "discount",
    )
    _hdr_trigger = (
        "označení", "množství", "j.cena", "jednotková cena", "description",
        "q´ty", "q'ty", "qty", "unit price", "název",
    )

    header_row_idx = -1
    for r_idx, row in df_in.iterrows():
        row_str = " ".join(str(x).lower() for x in row.values if pd.notna(x))
        if any(k in row_str for k in _hdr_trigger):
            header_row_idx = r_idx
            break

    col_name: int | None = None
    col_qty: int | None = None
    col_price: int | None = None
    col_ccy: int | None = None
    col_hs: int | None = None

    if header_row_idx >= 0:
        hdr_vals = [
            str(x).strip().lower() if pd.notna(x) else ""
            for x in df_in.iloc[header_row_idx].values
        ]
        def _hdr_is_code(label: str) -> bool:
            return any(k in label for k in ("kód", "kod", "code", "číslo", "cislo", "čís.", "sku", "artikl"))

        for idx, h in enumerate(hdr_vals):
            if h and not _hdr_is_code(h) and any(k in h for k in ("označení", "název", "popis", "description")):
                col_name = idx
                break
        if col_name is None:
            for idx, h in enumerate(hdr_vals):
                if h and not _hdr_is_code(h) and any(k in h for k in ("položk", "item", "text")):
                    col_name = idx
                    break
        for idx, h in enumerate(hdr_vals):
            if not h:
                continue
            if col_qty is None and any(k in h for k in ("množství", "množ", "qty", "q´ty", "q'ty", "quantity", "počet", "metráž")):
                col_qty = idx
            elif any(k in h for k in ("j.cena", "j. cena", "jednotk", "unit price", "cena/j", "cena za", "nákupní cena")):
                col_price = idx
            elif col_price is None and "cena" in h and not any(b in h for b in ("celkem", "total", "s dph", "bez dph")):
                col_price = idx
            elif col_ccy is None and any(k in h for k in ("měna", "mena", "currency", "curr")):
                col_ccy = idx
            elif col_hs is None and any(k in h for k in ("hs", "taric", "celní", "kombinovan")):
                col_hs = idx
    start_row = (header_row_idx + 1) if header_row_idx >= 0 else 0
    use_header_cols = (col_name is not None and col_qty is not None and col_price is not None)
    new_rows: list[dict] = []

    def _cell(row_vals, idx: int | None):
        if idx is None or idx >= len(row_vals):
            return None
        v = row_vals[idx]
        return None if pd.isna(v) else v

    for i in range(start_row, len(df_in)):
        row_vals = df_in.iloc[i].values
        non_empty = [str(x).strip() for x in row_vals if pd.notna(x) and str(x).strip() != ""]
        if not non_empty:
            continue

        if use_header_cols:
            raw_name = _cell(row_vals, col_name)
            name_val = str(raw_name).strip() if raw_name is not None else non_empty[0]
        else:
            name_val = non_empty[0]
        name_lower = name_val.lower()

        if name_lower in ("nan", "") or any(k in name_lower for k in _balast_kw):
            continue
        if "info:" in name_lower:
            continue

        qty_val: float | None = None
        price_val: float | None = None
        row_ccy = entry_ccy
        row_hs = _DEFAULT_IMPORT_HS_LABEL

        if use_header_cols:
            qty_val = _parse_pohoda_number(_cell(row_vals, col_qty))
            raw_price_cell = _cell(row_vals, col_price)
            price_val = _parse_pohoda_number(raw_price_cell)
            if col_ccy is not None:
                row_ccy = _detect_pohoda_ccy(_cell(row_vals, col_ccy), entry_ccy)
            else:
                row_ccy = _detect_pohoda_ccy(raw_price_cell, entry_ccy)
            if col_hs is not None:
                hs_code = _extract_hs_code(_cell(row_vals, col_hs))
                if hs_code in _EXACT_HS_DUTIES:
                    row_hs = _hs_label_for_code(hs_code)
        else:
            num_vals: list[float] = []
            for token in non_empty[1:]:
                parsed = _parse_pohoda_number(token)
                if parsed is not None:
                    num_vals.append(parsed)
                    if len(num_vals) == 2:
                        row_ccy = _detect_pohoda_ccy(token, entry_ccy)
            if len(num_vals) >= 2:
                qty_val, price_val = num_vals[0], num_vals[1]

        if qty_val is not None and price_val is not None and qty_val > 0 and price_val > 0:
            matched_duty = _duty_for_hs_label(row_hs, force_zero=zero_duty)
            new_rows.append({
                _INVOICE_COL_NAME: name_val,
                _INVOICE_COL_QTY: qty_val,
                _INVOICE_COL_PRICE: price_val,
                _INVOICE_COL_HS: row_hs,
                _INVOICE_COL_DUTY: matched_duty,
                _INVOICE_COL_CCY: row_ccy,
                _COL_KG: pd.NA,
            })
        else:
            # Řádek bez čísel = doplňující popis (např. barva) k předchozí položce
            has_any_num = any(_parse_pohoda_number(tok) is not None for tok in non_empty[1:])
            if not has_any_num and len(new_rows) > 0 and len(name_val) >= 3:
                new_rows[-1][_INVOICE_COL_NAME] += f" ({name_val})"

    return new_rows, use_header_cols


_DEFAULT_INVOICE_DF = pd.DataFrame([
    {
        _INVOICE_COL_NAME: "Solární kabel",
        _INVOICE_COL_QTY: 300_000.0,
        _INVOICE_COL_PRICE: 1.85,
        _INVOICE_COL_HS: _DEFAULT_IMPORT_HS_LABEL,
        _INVOICE_COL_DUTY: 3.7,
    },
])


def _get_eur_czk_rate(cnb: dict | None) -> float | None:
    """Kurz EUR/CZK z kurzovního lístku ČNB (CZK za 1 EUR)."""
    if not cnb:
        return None
    info = cnb.get("EUR")
    if info and info.get("rate"):
        return float(info["rate"])
    return None


def _sanitize_invoice_input(df: pd.DataFrame, *, force_zero_duty: bool = False) -> pd.DataFrame:
    """Vyčistí řádky z data_editor — zachová ručně zadané clo (mimo zero_duty)."""
    if df is None or df.empty:
        return pd.DataFrame(columns=_DEFAULT_INVOICE_DF.columns)
    out = df.copy()
    for col in _DEFAULT_INVOICE_DF.columns:
        if col not in out.columns:
            out[col] = _DEFAULT_INVOICE_DF[col].iloc[0] if len(_DEFAULT_INVOICE_DF) else ""
    extras = [c for c in out.columns if c not in _DEFAULT_INVOICE_DF.columns]
    out = out[list(_DEFAULT_INVOICE_DF.columns) + extras]
    out[_INVOICE_COL_NAME] = out[_INVOICE_COL_NAME].fillna("").astype(str).str.strip()
    out[_INVOICE_COL_QTY] = pd.to_numeric(out[_INVOICE_COL_QTY], errors="coerce").fillna(0.0)
    out[_INVOICE_COL_PRICE] = pd.to_numeric(out[_INVOICE_COL_PRICE], errors="coerce").fillna(0.0)
    out[_INVOICE_COL_HS] = out[_INVOICE_COL_HS].apply(_normalize_hs_label)
    if force_zero_duty:
        out[_INVOICE_COL_DUTY] = 0.0
    else:
        raw_duty = pd.to_numeric(out[_INVOICE_COL_DUTY], errors="coerce")
        fallback_duty = out[_INVOICE_COL_HS].apply(
            lambda hs: _duty_for_hs_label(hs, force_zero=False)
        )
        out[_INVOICE_COL_DUTY] = raw_duty.fillna(fallback_duty).clip(lower=0.0, upper=100.0)
    mask = (
        (out[_INVOICE_COL_NAME] != "")
        & (out[_INVOICE_COL_NAME].str.lower() != "nan")
        & (out[_INVOICE_COL_QTY] > 0)
        & (out[_INVOICE_COL_PRICE] > 0)
    )
    return out.loc[mask].reset_index(drop=True)


_COL_ROW_EUR = "Hodnota řádku (EUR)"
_COL_SHARE = "Podíl na faktuře"
_COL_FREIGHT_C = "Doprava do proclení (EUR)"
_COL_FREIGHT_I = "Dovoz po Česku (EUR)"
_COL_DUTY_BASE = "Základ pro clo (EUR)"
_COL_DUTY_EUR = "Clo (EUR)"
_COL_DECL = "Deklarace přidělená (EUR)"
_COL_LANDED = "Celková Landed cena položky (EUR)"
_COL_UNIT_EUR = "Finální landed za 1 jednotku (EUR)"
_COL_UNIT_CZK = "Finální landed za 1 jednotku (CZK)"
_COL_SALE_MARKUP = "Prodej při přirážce (CZK)"
_COL_SALE_MARGIN = "Prodej při marži (CZK)"
_COL_SALE = "Prodej (CZK)"
_PRICE_MODES = ("Přirážka", "Marže")


def compute_invoice_landed(
    invoice: pd.DataFrame,
    freight_customs_eur: float,
    inland_eur: float,
    customs_czk: float,
    eur_czk: float,
    force_zero_duty: bool,
) -> pd.DataFrame | None:
    """
    Podíl podle hodnoty řádku.
    Do cla vstupuje jen doprava do proclení. Dovoz po Česku je až v landed ceně.
    """
    if invoice is None or invoice.empty:
        return None

    rows: list[dict] = []
    for _, r in invoice.iterrows():
        qty = float(r[_INVOICE_COL_QTY])
        price = float(r[_INVOICE_COL_PRICE])
        row_value = qty * price
        duty_pct = 0.0 if force_zero_duty else float(r[_INVOICE_COL_DUTY])
        rows.append({
            _INVOICE_COL_NAME: r[_INVOICE_COL_NAME],
            _INVOICE_COL_HS: r.get(_INVOICE_COL_HS, ""),
            _INVOICE_COL_QTY: qty,
            _INVOICE_COL_PRICE: price,
            _INVOICE_COL_DUTY: duty_pct,
            _COL_ROW_EUR: row_value,
        })

    calc = pd.DataFrame(rows)
    total_goods = calc[_COL_ROW_EUR].sum()
    if total_goods <= 0:
        return None

    customs_total_eur = customs_czk / eur_czk
    calc[_COL_SHARE] = calc[_COL_ROW_EUR] / total_goods
    calc[_COL_FREIGHT_C] = calc[_COL_SHARE] * freight_customs_eur
    calc[_COL_FREIGHT_I] = calc[_COL_SHARE] * inland_eur
    calc[_COL_DUTY_BASE] = calc[_COL_ROW_EUR] + calc[_COL_FREIGHT_C]
    calc[_COL_DUTY_EUR] = calc[_COL_DUTY_BASE] * (calc[_INVOICE_COL_DUTY] / 100.0)
    calc[_COL_DECL] = calc[_COL_SHARE] * customs_total_eur
    calc[_COL_LANDED] = (
        calc[_COL_ROW_EUR]
        + calc[_COL_FREIGHT_C]
        + calc[_COL_FREIGHT_I]
        + calc[_COL_DUTY_EUR]
        + calc[_COL_DECL]
    )
    calc[_COL_UNIT_EUR] = calc[_COL_LANDED] / calc[_INVOICE_COL_QTY]
    calc[_COL_UNIT_CZK] = calc[_COL_UNIT_EUR] * eur_czk
    return calc


def _apply_sales_pricing(
    results: pd.DataFrame,
    margin_pct: float,
    price_mode: str,
) -> pd.DataFrame:
    """Přirážka je ×(1+p). Marže je ÷(1−p). Sloupec Prodej jede podle zvoleného způsobu."""
    out = results.copy()
    landed_czk = out[_COL_UNIT_CZK]
    pct = margin_pct / 100.0
    out[_COL_SALE_MARKUP] = landed_czk * (1.0 + pct)
    if pct >= 1.0:
        out[_COL_SALE_MARGIN] = float("nan")
    else:
        out[_COL_SALE_MARGIN] = landed_czk / (1.0 - pct)
    if price_mode == "Marže":
        out[_COL_SALE] = out[_COL_SALE_MARGIN]
    else:
        out[_COL_SALE] = out[_COL_SALE_MARKUP]
    return out


_METAL_CHOICES = ("Měď", "Hliník")
_METAL_CHOICE_KEY = {"Měď": "copper", "Hliník": "aluminum"}
_COL_METAL_NAME = "Název"
_COL_METAL = "Kov"
_COL_METAL_SHARE = "Podíl kovu (%)"
_COL_METAL_KOV = "Kov v ceně za 1 j. (EUR)"
_COL_METAL_FX = "Měna v ceně za 1 j. (EUR)"
_COL_NEW_PRICE = "Nová nákupní cena za 1 j. (EUR)"
_COL_PRICE_NOW = "Nákup teď (EUR)"
_COL_SALE_NOW = "Prodej teď (CZK)"
_COL_NEW_SALE = "Nový prodej (CZK)"
_COL_KG = "Kg kovu / km"
_COL_OFFER_DATE = "Datum"
_COL_RATIO = "Poměr burzy"
_ORIGINS = ("EU", "Turecko", "Čína", "Ostatní")
_INCOTERMS = ("EXW", "FOB", "CIF", "DAP")
_NAKUP_METAL_COLS = (
    _COL_METAL,
    _COL_METAL_SHARE,
    _COL_METAL_KOV,
    _COL_METAL_FX,
    _COL_NEW_PRICE,
    "Nová hodnota řádku (EUR)",
    "Nový podíl na faktuře",
    "Doprava do proclení po kovu (EUR)",
    "Dovoz po Česku po kovu (EUR)",
    "Základ cla po kovu (EUR)",
    "Clo po kovu (EUR)",
    "Deklarace po kovu (EUR)",
    "Landed po kovu (EUR)",
    "Landed po kovu za 1 j. (EUR)",
    "Landed po kovu za 1 j. (CZK)",
    "Prodej při přirážce po kovu (CZK)",
    "Prodej při marži po kovu (CZK)",
    _COL_NEW_SALE,
)


def _metal_pair(metal_key: str, day_from, day_to) -> dict | None:
    """USD a EUR za tunu ve dvou dnech. Bez ceny nebo kurzu vrací None."""
    left = _metal_quote_on(metal_key, day_from)
    right = _metal_quote_on(metal_key, day_to)
    if not left or not right:
        return None
    needed = ("usd", "eur")
    if any(left.get(key) in (None, 0) or right.get(key) in (None, 0) for key in needed):
        return None
    return {
        "usd1": float(left["usd"]),
        "usd2": float(right["usd"]),
        "eur1": float(left["eur"]),
        "eur2": float(right["eur"]),
    }


def _price_after_metal(price: float, share_pct: float, pair: dict) -> dict[str, float]:
    """Podíl kovu jede s LME. V eurech je v tom i kurz dolaru. Zbytek ceny stojí."""
    share = min(max(float(share_pct), 0.0), 100.0) / 100.0
    usd_ratio = pair["usd2"] / pair["usd1"]
    eur_ratio = pair["eur2"] / pair["eur1"]
    kov = float(price) * share * (usd_ratio - 1.0)
    mena = float(price) * share * (eur_ratio - usd_ratio)
    return {"kov": kov, "mena": mena, "new_price": float(price) + kov + mena, "share": share}


def _landed_metal_choices(invoice: pd.DataFrame) -> pd.DataFrame:
    """Kov a podíl u každého řádku. Drží se, dokud se nezmění seznam položek."""
    names = [str(value) for value in invoice[_INVOICE_COL_NAME].tolist()]
    signature = tuple(names)
    if (
        st.session_state.get("_landed_metal_sig") != signature
        or not isinstance(st.session_state.get("landed_metal_data"), pd.DataFrame)
    ):
        old = st.session_state.get("landed_metal_live")
        rows = []
        for i, name in enumerate(names):
            metal = "Měď"
            share = 100.0
            if isinstance(old, pd.DataFrame) and i < len(old):
                raw_metal = str(old.iloc[i].get(_COL_METAL, ""))
                if raw_metal in _METAL_CHOICES:
                    metal = raw_metal
                raw_share = pd.to_numeric(old.iloc[i].get(_COL_METAL_SHARE), errors="coerce")
                if pd.notna(raw_share):
                    share = float(min(max(float(raw_share), 0.0), 100.0))
            rows.append({
                _COL_METAL_NAME: name,
                _COL_METAL: metal,
                _COL_METAL_SHARE: share,
            })
        st.session_state.landed_metal_data = pd.DataFrame(rows)
        st.session_state._landed_metal_sig = signature
        st.session_state.pop("landed_metal_editor", None)
    edited = st.data_editor(
        st.session_state.landed_metal_data.copy(),
        key="landed_metal_editor",
        column_config={
            _COL_METAL_NAME: st.column_config.TextColumn("Název", disabled=True),
            _COL_METAL: st.column_config.SelectboxColumn(
                "Kov",
                options=list(_METAL_CHOICES),
                required=True,
                help="S kterou burzou má podíl ceny jet.",
            ),
            _COL_METAL_SHARE: st.column_config.NumberColumn(
                "Podíl kovu (%)",
                min_value=0.0,
                max_value=100.0,
                step=1.0,
                format="%.0f",
                help="100 % = celá nákupní cena jede s burzou. Když je v ceně i zpracování, podíl snižte.",
            ),
        },
        disabled=[_COL_METAL_NAME],
        hide_index=True,
        use_container_width=True,
    )
    st.session_state.landed_metal_live = edited.copy()
    return edited.reset_index(drop=True)


def _invoice_metal_move(
    invoice_eur: pd.DataFrame,
    choices: pd.DataFrame,
    day_from,
    day_to,
    *,
    invoice_raw: pd.DataFrame | None = None,
    entry_ccy: str = "EUR",
    eur_czk: float = 0.0,
    usd_czk: float = 0.0,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, dict | None]]:
    """
    Nová nákupní cena po kovu.
    U řádků v USD / CZK drží pohyb kovu v jejich měně a kurz aplikuje jednou přes _nakup_move_unit(),
    u EUR použije přímý eurový poměr LME. Řádek bez burzy nechá původní cenu a označí se.
    """
    adjusted = invoice_eur.copy().reset_index(drop=True)
    pairs: dict[str, dict | None] = {}
    quotes_then: dict[str, dict | None] = {}
    quotes_now: dict[str, dict | None] = {}
    rows: list[dict] = []
    for pos, row in adjusted.iterrows():
        metal = "Měď"
        share_pct = 100.0
        if pos < len(choices):
            raw_metal = str(choices.iloc[pos].get(_COL_METAL, ""))
            if raw_metal in _METAL_CHOICES:
                metal = raw_metal
            raw_share = pd.to_numeric(choices.iloc[pos].get(_COL_METAL_SHARE), errors="coerce")
            if pd.notna(raw_share):
                share_pct = float(raw_share)
        key = _METAL_CHOICE_KEY[metal]
        if key not in pairs:
            pairs[key] = _metal_pair(key, day_from, day_to)
            quotes_then[key] = _metal_quote_on(key, day_from)
            quotes_now[key] = _metal_quote_on(key, day_to)
        price_eur = float(row[_INVOICE_COL_PRICE])
        pair = pairs[key]
        if pair is None:
            rows.append({
                _COL_METAL: metal,
                _COL_METAL_SHARE: share_pct,
                _COL_METAL_KOV: None,
                _COL_METAL_FX: None,
                _COL_NEW_PRICE: None,
                "ok": False,
            })
            continue

        row_ccy = "EUR"
        raw_price = price_eur
        if invoice_raw is not None and pos < len(invoice_raw):
            c_val = str(invoice_raw.iloc[pos].get(_INVOICE_COL_CCY, entry_ccy))
            if c_val in _LANDED_CCYS:
                row_ccy = c_val
            raw_price = float(invoice_raw.iloc[pos][_INVOICE_COL_PRICE])

        if row_ccy in ("USD", "CZK") and eur_czk > 0 and (row_ccy == "CZK" or usd_czk > 0):
            moved_u = _nakup_move_unit(
                raw_price,
                row_ccy,
                share_pct,
                quotes_then[key],
                quotes_now[key],
                eur_czk,
                usd_czk,
            )
            kov_val = moved_u["kov"]
            mena_val = moved_u["mena"]
            new_p = moved_u["eur_now"]
        else:
            moved = _price_after_metal(price_eur, share_pct, pair)
            kov_val = moved["kov"]
            mena_val = moved["mena"]
            new_p = moved["new_price"]

        adjusted.at[pos, _INVOICE_COL_PRICE] = new_p
        rows.append({
            _COL_METAL: metal,
            _COL_METAL_SHARE: share_pct,
            _COL_METAL_KOV: kov_val,
            _COL_METAL_FX: mena_val,
            _COL_NEW_PRICE: new_p,
            "ok": True,
        })
    return adjusted, pd.DataFrame(rows), pairs


_COL_BUY_EUR = "Nákup €/j."
_COL_BUY_CZK = "Nákup Kč/j."
_NAKUP_EXPORT_COLS = (
    _INVOICE_COL_NAME,
    _INVOICE_COL_QTY,
    _INVOICE_COL_CCY,
    _INVOICE_COL_PRICE,
    _COL_BUY_EUR,
    _COL_BUY_CZK,
    _COL_UNIT_EUR,
    _COL_UNIT_CZK,
    _COL_SALE,
    _COL_LANDED,
    _COL_ROW_EUR,
    _COL_SHARE,
    _COL_FREIGHT_C,
    _COL_FREIGHT_I,
    _INVOICE_COL_HS,
    _INVOICE_COL_DUTY,
    _COL_DUTY_BASE,
    _COL_DUTY_EUR,
    _COL_DECL,
    _COL_SALE_MARKUP,
    _COL_SALE_MARGIN,
)
_NAKUP_EXCEL_HEADERS = {
    _INVOICE_COL_NAME: "Kabel",
    _INVOICE_COL_QTY: "Množství",
    _INVOICE_COL_CCY: "Měna",
    _INVOICE_COL_PRICE: "Cena nákup",
    _COL_BUY_EUR: "Nákup €/j.",
    _COL_BUY_CZK: "Nákup Kč/j.",
    _COL_UNIT_EUR: "Landed €/j.",
    _COL_UNIT_CZK: "Landed Kč/j.",
    _COL_SALE: "Prodej Kč/j.",
    _COL_LANDED: "Landed celkem €",
    _COL_ROW_EUR: "Hodnota řádku €",
    _COL_SHARE: "Podíl",
    _COL_FREIGHT_C: "Doprava do proclení €",
    _COL_FREIGHT_I: "Dovoz po Česku €",
    _INVOICE_COL_HS: "HS",
    _INVOICE_COL_DUTY: "Clo %",
    _COL_DUTY_BASE: "Základ cla €",
    _COL_DUTY_EUR: "Clo €",
    _COL_DECL: "Deklarace €",
    _COL_SALE_MARKUP: "Přirážka Kč/j.",
    _COL_SALE_MARGIN: "Marže Kč/j.",
}


def _nakup_excel_bytes(
    route_label: str,
    zero_duty: bool,
    freight_customs_eur: float,
    inland_eur: float,
    customs_czk: float,
    eur_czk: float,
    cnb_date: str,
    margin_pct: float,
    price_mode: str,
    results: pd.DataFrame,
    day_from,
    day_to,
    include_metal: bool = False,
    entry_ccy: str = "EUR",
    usd_czk: float = 0.0,
    count_customs: float = 1.0,
    count_inland: float = 1.0,
    cu_ratio: float = 1.0,
    al_ratio: float = 1.0,
    offer_day: str = "",
    today_label: str = "",
    incoterm: str = "FOB",
    freight_ccy: str = "EUR",
    inland_ccy: str = "EUR",
) -> bytes:
    """Excel nákupu se žlutými vstupy a vzorci.

    Souhrn: B3 clo Ano/Ne, B4 doprava do proclení, B5 dovoz po Česku,
    B6 deklarace CZK, B7 kurz, B9 Přirážka/Marže, B10 procento.
    Pohyb kovu je v souboru jen když include_metal.
    """
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.worksheet.page import PageMargins

    header_fill = PatternFill("solid", fgColor="1B3A4B")
    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    label_font = Font(name="Calibri", bold=True, size=11)
    body_font = Font(name="Calibri", size=11)
    note_font = Font(name="Calibri", size=11, italic=True, color="3D4A5C")
    thin = Border(
        left=Side(style="thin", color="D0D5DD"),
        right=Side(style="thin", color="D0D5DD"),
        top=Side(style="thin", color="D0D5DD"),
        bottom=Side(style="thin", color="D0D5DD"),
    )
    alt_fill = PatternFill("solid", fgColor="F4F7FB")
    input_fill = PatternFill("solid", fgColor="FFF3C4")
    note_fill = PatternFill("solid", fgColor="E8EEF4")
    wrap = Alignment(vertical="center", wrap_text=True)
    mid = Alignment(vertical="center")
    unlocked = Protection(locked=False)

    n_data = int(len(results))
    slots = n_data + 5
    last_row = 1 + slots
    hs_lookup_last = 40
    export_cols = _NAKUP_EXPORT_COLS + (_NAKUP_METAL_COLS if include_metal else ())
    input_names = {
        _INVOICE_COL_NAME,
        _INVOICE_COL_HS,
        _INVOICE_COL_QTY,
        _INVOICE_COL_PRICE,
        _COL_METAL,
        _COL_METAL_SHARE,
        _INVOICE_COL_CCY,
    }

    def _fx_expr(cell: str) -> str:
        return (
            f'IF({cell}="USD",IF(OR(Souhrn!$E$2="",Souhrn!$E$2=0,Souhrn!$B$7=0),1,Souhrn!$E$2/Souhrn!$B$7),'
            f'IF({cell}="CZK",IF(Souhrn!$B$7=0,1,1/Souhrn!$B$7),1))'
        )

    def _item_formulas(r: int) -> dict[int, str]:
        goods = f"SUM($K$2:$K${last_row})"
        active = f'OR(B{r}="",D{r}="",B{r}=0,D{r}=0)'
        fx_row = _fx_expr(f"C{r}")
        fx_customs = _fx_expr("Souhrn!$E$6")
        fx_inland = _fx_expr("Souhrn!$E$7")
        return {
            5: f'=IF({active},"",D{r}*({fx_row}))',
            6: f'=IF(OR(E{r}="",Souhrn!$B$7=0),"",E{r}*Souhrn!$B$7)',
            11: f'=IF({active},"",B{r}*E{r})',
            12: f'=IF(OR(K{r}="",{goods}=0),"",K{r}/{goods})',
            13: f'=IF(L{r}="","",L{r}*Souhrn!$B$4*({fx_customs})*IF(Souhrn!$E$16="",1,Souhrn!$E$16))',
            14: f'=IF(L{r}="","",L{r}*Souhrn!$B$5*({fx_inland})*IF(Souhrn!$E$17="",1,Souhrn!$E$17))',
            16: (
                f'=IF({active},"",'
                f'IF(Souhrn!$B$3="Ano",0,'
                f'IFERROR(VLOOKUP(LEFT(O{r},8),\'Sazby cla\'!$A$2:$B${hs_lookup_last},2,FALSE),'
                f"'Sazby cla'!$E$2)))"
            ),
            17: f'=IF(K{r}="","",K{r}+M{r})',
            18: f'=IF(Q{r}="","",Q{r}*P{r}/100)',
            19: f'=IF(K{r}="","",IF(Souhrn!$B$7=0,0,L{r}*Souhrn!$B$6/Souhrn!$B$7))',
            10: f'=IF(K{r}="","",K{r}+M{r}+N{r}+R{r}+S{r})',
            7: f'=IF(OR(J{r}="",B{r}=0),"",J{r}/B{r})',
            8: f'=IF(OR(G{r}="",Souhrn!$B$7=0),"",G{r}*Souhrn!$B$7)',
            20: f'=IF(H{r}="","",H{r}*(1+Souhrn!$B$10/100))',
            21: f'=IF(OR(H{r}="",Souhrn!$B$10>=100),"",H{r}/(1-Souhrn!$B$10/100))',
            9: f'=IF(H{r}="","",IF(Souhrn!$B$9="Marže",U{r},T{r}))',
        }

    def _metal_formulas(r: int) -> dict[int, str]:
        # Od sloupce V: kov, podíl, pohyb v původní měně řádku (USD/CZK/EUR — shodně s webem).
        active = f'OR(B{r}="",D{r}="",B{r}=0,D{r}=0)'
        usd = (
            f'IF(V{r}="Hliník",'
            f'IF(OR(Souhrn!$B$29="",Souhrn!$B$29=0),"",Souhrn!$B$30/Souhrn!$B$29),'
            f'IF(OR(Souhrn!$B$25="",Souhrn!$B$25=0),"",Souhrn!$B$26/Souhrn!$B$25))'
        )
        eur = (
            f'IF(V{r}="Hliník",'
            f'IF(OR(Souhrn!$B$31="",Souhrn!$B$31=0),"",Souhrn!$B$32/Souhrn!$B$31),'
            f'IF(OR(Souhrn!$B$27="",Souhrn!$B$27=0),"",Souhrn!$B$28/Souhrn!$B$27))'
        )
        czk = (
            f'IF(V{r}="Hliník",'
            f'IF(OR(Souhrn!$E$27="",Souhrn!$E$27=0),"",Souhrn!$E$28/Souhrn!$E$27),'
            f'IF(OR(Souhrn!$E$25="",Souhrn!$E$25=0),"",Souhrn!$E$26/Souhrn!$E$25))'
        )
        eur_then = (
            f'IF(C{r}="USD",IF(OR(Souhrn!$E$29="",Souhrn!$E$29=0,Souhrn!$E$30="",Souhrn!$E$30=0),E{r},D{r}*Souhrn!$E$30/Souhrn!$E$29),'
            f'IF(C{r}="CZK",IF(OR(Souhrn!$E$29="",Souhrn!$E$29=0),E{r},D{r}/Souhrn!$E$29),E{r}))'
        )
        row_ratio = f'IF(C{r}="USD",({usd}),IF(C{r}="CZK",IF(({czk})="",({eur}),({czk})),({eur})))'
        ready = f'OR({active},V{r}="",W{r}="",({usd})="",({eur})="")'
        goods = f"SUM($AA$2:$AA${last_row})"
        fx_customs = _fx_expr("Souhrn!$E$6")
        fx_inland = _fx_expr("Souhrn!$E$7")
        return {
            24: f'=IF({ready},"",({eur_then})*W{r}*(({usd})-1))',
            25: (
                f'=IF(OR({ready},X{r}="",Z{r}=""),"",'
                f'IF(C{r}="EUR",E{r}*W{r}*(({eur})-({usd})),Z{r}-({eur_then})-X{r}))'
            ),
            26: f'=IF({ready},"",E{r}*(1-W{r}+W{r}*({row_ratio})))',
            27: f'=IF(Z{r}="","",B{r}*Z{r})',
            28: f'=IF(OR(AA{r}="",{goods}=0),"",AA{r}/{goods})',
            29: f'=IF(AB{r}="","",AB{r}*Souhrn!$B$4*({fx_customs})*IF(Souhrn!$E$16="",1,Souhrn!$E$16))',
            30: f'=IF(AB{r}="","",AB{r}*Souhrn!$B$5*({fx_inland})*IF(Souhrn!$E$17="",1,Souhrn!$E$17))',
            31: f'=IF(AA{r}="","",AA{r}+AC{r})',
            32: f'=IF(AE{r}="","",AE{r}*P{r}/100)',
            33: f'=IF(AA{r}="","",IF(Souhrn!$B$7=0,0,AB{r}*Souhrn!$B$6/Souhrn!$B$7))',
            34: f'=IF(AA{r}="","",AA{r}+AC{r}+AD{r}+AF{r}+AG{r})',
            35: f'=IF(OR(AH{r}="",B{r}=0),"",AH{r}/B{r})',
            36: f'=IF(OR(AI{r}="",Souhrn!$B$7=0),"",AI{r}*Souhrn!$B$7)',
            37: f'=IF(AJ{r}="","",AJ{r}*(1+Souhrn!$B$10/100))',
            38: f'=IF(OR(AJ{r}="",Souhrn!$B$10>=100),"",AJ{r}/(1-Souhrn!$B$10/100))',
            39: f'=IF(AJ{r}="","",IF(Souhrn!$B$9="Marže",AL{r},AK{r}))',
        }

    # B3 clo, B4 doprava do proclení, B5 dovoz po Česku, B6 deklarace, B7 kurz, B9 způsob, B10 %.
    if freight_ccy not in _LANDED_CCYS:
        freight_ccy = "EUR"
    if inland_ccy not in _LANDED_CCYS:
        inland_ccy = "EUR"
    mode = price_mode if price_mode in _PRICE_MODES else "Přirážka"
    summary_rows: list[tuple[str, object, str]] = [
        ("Původ / parita", route_label, "text"),
        ("Clo vynulováno (EU / Turecko A.TR)", "Ano" if zero_duty else "Ne", "input"),
        (f"Doprava do proclení ({freight_ccy})", float(freight_customs_eur), "input"),
        (f"Dovoz po Česku ({inland_ccy})", float(inland_eur), "input"),
        ("Poplatek za celní deklaraci a JSD (CZK)", float(customs_czk), "input"),
        ("Kurz EUR/CZK (ČNB)", float(eur_czk), "input"),
        ("Datum kurzu ČNB", str(cnb_date or ""), "text"),
        ("Způsob prodejní ceny", mode, "input"),
        ("Procento prodejní ceny (%)", float(margin_pct), "input"),
        ("Celková metráž / ks", f"=SUM(Položky!B2:B{last_row})", "calc"),
        ("Hodnota zboží (EUR)", f"=SUM(Položky!K2:K{last_row})", "calc"),
        ("Doprava do proclení celkem (EUR)", f"=SUM(Položky!M2:M{last_row})", "calc"),
        ("Dovoz po Česku celkem (EUR)", f"=SUM(Položky!N2:N{last_row})", "calc"),
        ("Clo celkem (EUR)", f"=SUM(Položky!R2:R{last_row})", "calc"),
        ("Deklarace celkem (EUR)", f"=SUM(Položky!S2:S{last_row})", "calc"),
        ("Celkové náklady landed (EUR)", f"=SUM(Položky!J2:J{last_row})", "calc"),
        ("Celkem landed (CZK)", '=IF(B7=0,"",B17*B7)', "calc"),
        ("Vygenerováno", now_prague().strftime("%d.%m.%Y %H:%M"), "text"),
    ]

    wb = Workbook()
    wb.properties.title = "pbcable Nákup"
    wb.properties.creator = "pbcable dashboard"
    wb.calculation.fullCalcOnLoad = True
    souhrn = wb.active
    souhrn.title = "Souhrn"
    for col, title in ((1, "Položka"), (2, "Hodnota")):
        cell = souhrn.cell(1, col, title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = mid
        cell.border = thin
    for i, (label, value, kind) in enumerate(summary_rows, start=2):
        left = souhrn.cell(i, 1, label)
        right = souhrn.cell(i, 2, value)
        left.font = label_font
        right.font = body_font
        left.alignment = mid
        right.alignment = mid
        if isinstance(value, float):
            if "Kurz" in label:
                right.number_format = "0.0000"
            elif label.endswith("(%)"):
                right.number_format = "0.0"
            else:
                right.number_format = "#,##0.00"
        elif kind == "calc":
            right.number_format = "#,##0.00"
        for cell in (left, right):
            cell.border = thin
        if kind == "input":
            right.fill = input_fill
            right.protection = unlocked
        elif i % 2 == 0:
            left.fill = alt_fill
            right.fill = alt_fill
    if entry_ccy not in _LANDED_CCYS:
        entry_ccy = "EUR"
    ccy_label = souhrn.cell(20, 1, "Výchozí měna")
    ccy_value = souhrn.cell(20, 2, entry_ccy)
    ccy_label.font = label_font
    ccy_value.font = body_font
    ccy_value.fill = input_fill
    ccy_value.protection = unlocked
    for cell in (ccy_label, ccy_value):
        cell.border = thin
        cell.alignment = mid
    usd_label = souhrn.cell(2, 4, "Kurz USD/CZK (ČNB)")
    usd_value = souhrn.cell(2, 5, float(usd_czk or 0))
    fx_label = souhrn.cell(3, 4, "EUR za 1 jednotku měny")
    fx_value = souhrn.cell(3, 5, '=IF(B20="USD",IF(OR(E2="",E2=0,B7=0),"",E2/B7),IF(B20="CZK",IF(B7=0,"",1/B7),1))')
    usd_label.font = label_font
    fx_label.font = label_font
    usd_value.font = body_font
    fx_value.font = body_font
    usd_value.number_format = "0.0000"
    fx_value.number_format = "0.000000"
    usd_value.fill = input_fill
    usd_value.protection = unlocked
    for cell in (usd_label, usd_value, fx_label, fx_value):
        cell.border = thin
        cell.alignment = mid
    souhrn.column_dimensions["D"].width = 24
    souhrn.column_dimensions["E"].width = 14
    souhrn.column_dimensions["F"].width = 16
    if freight_ccy not in _LANDED_CCYS:
        freight_ccy = "EUR"
    if inland_ccy not in _LANDED_CCYS:
        inland_ccy = "EUR"
    for row_i, label, value in (
        (6, "Měna dopravy do proclení", freight_ccy),
        (7, "Měna dovozu po Česku", inland_ccy),
        (16, "Doprava do proclení se počítá (1 = ano)", float(count_customs)),
        (17, "Dovoz po Česku se počítá (1 = ano)", float(count_inland)),
    ):
        left = souhrn.cell(row_i, 4, label)
        right = souhrn.cell(row_i, 5, value)
        left.font = label_font
        right.font = body_font
        left.alignment = mid
        right.alignment = mid
        left.border = thin
        right.border = thin
        right.fill = input_fill
        right.protection = unlocked
    note = (
        "Žluté buňky se přepisují. Doprava do proclení vstupuje do cla, dovoz po Česku jen do landed ceny. "
        "Přirážka je × (1 + procento/100). Marže je ÷ (1 − procento/100). "
        "Sloupec Prodej jede podle způsobu v B9. Clo v % bere prvních 8 číslic HS z listu Sazby cla. "
        "Ano u vynulovaného cla dá všude 0. Na Položkách je pět prázdných řádků. "
        "Vlevo jsou cena nákup a landed. Clo a rozpis dopravy jsou sbalené od sloupce K. "
        "E16 a E17 jsou 1 nebo 0: CIF a DAP dopravu do proclení nepočítají, DAP ani dovoz po Česku. "
        "B20 je výchozí měna. Měna řádku a E6/E7 u dopravy ji přebíjejí."
    )
    if include_metal:
        note += (
            " Od sloupce Kov se nákupní cena posune jen o podíl kovu mezi dvěma dny. "
            "Zbytek ceny za jednotku zůstane. 100 % znamená, že s burzou jede celá cena."
        )
    souhrn.merge_cells("A21:B23")
    note_cell = souhrn.cell(21, 1, note)
    note_cell.font = note_font
    note_cell.alignment = wrap
    note_cell.fill = note_fill
    souhrn.row_dimensions[21].height = 22
    souhrn.row_dimensions[22].height = 22
    souhrn.row_dimensions[23].height = 22
    flag = DataValidation(type="list", formula1='"Ano,Ne"', allow_blank=False)
    flag.promptTitle = "Vynulovat clo"
    flag.prompt = "Ano dá clo 0 % na všech řádcích."
    flag.errorTitle = "Clo"
    flag.error = "Napište Ano nebo Ne."
    flag.showInputMessage = True
    flag.showErrorMessage = True
    flag.add("B3")
    souhrn.add_data_validation(flag)
    mode_dv = DataValidation(type="list", formula1='"Přirážka,Marže"', allow_blank=False)
    mode_dv.promptTitle = "Prodejní cena"
    mode_dv.prompt = "Přirážka násobí. Marže dělí zbytkem do 100 %."
    mode_dv.errorTitle = "Způsob ceny"
    mode_dv.error = "Napište Přirážka nebo Marže."
    mode_dv.showInputMessage = True
    mode_dv.showErrorMessage = True
    mode_dv.add("B9")
    souhrn.add_data_validation(mode_dv)
    ccy_dv = DataValidation(type="list", formula1='"EUR,USD,CZK"', allow_blank=False)
    ccy_dv.promptTitle = "Měna"
    ccy_dv.prompt = "Žlutá cena a obě dopravy jsou v této měně. E3 je přepočte na eura."
    ccy_dv.errorTitle = "Měna"
    ccy_dv.error = "Napište EUR, USD nebo CZK."
    ccy_dv.showInputMessage = True
    ccy_dv.showErrorMessage = True
    ccy_dv.add("B20")
    souhrn.add_data_validation(ccy_dv)
    freight_ccy_dv = DataValidation(type="list", formula1='"EUR,USD,CZK"', allow_blank=False)
    freight_ccy_dv.add("E6")
    freight_ccy_dv.add("E7")
    souhrn.add_data_validation(freight_ccy_dv)
    souhrn.column_dimensions["A"].width = 52
    souhrn.column_dimensions["B"].width = 28
    souhrn.freeze_panes = "A2"
    souhrn.page_setup.orientation = "portrait"
    souhrn.page_setup.paperSize = souhrn.PAPERSIZE_A4
    souhrn.page_setup.fitToWidth = 1
    souhrn.page_setup.fitToHeight = 1
    souhrn.sheet_properties.pageSetUpPr.fitToPage = True
    souhrn.page_margins = PageMargins(left=0.6, right=0.6, top=0.7, bottom=0.7)
    souhrn.oddHeader.left.text = "pbcable — Nákup"
    souhrn.oddFooter.right.text = "Strana &P / &N"
    if include_metal:
        copper = _metal_pair("copper", day_from, day_to) or {}
        aluminum = _metal_pair("aluminum", day_from, day_to) or {}
        q_cu1 = _metal_quote_on("copper", day_from) or {}
        q_cu2 = _metal_quote_on("copper", day_to) or {}
        q_al1 = _metal_quote_on("aluminum", day_from) or {}
        q_al2 = _metal_quote_on("aluminum", day_to) or {}
        fx_then_eur, fx_then_usd = _nakup_pair_rates(q_cu1 or q_al1 or None, float(eur_czk), float(usd_czk or 0))
        market_rows = [
            ("Měď USD/t první den", copper.get("usd1")),
            ("Měď USD/t druhý den", copper.get("usd2")),
            ("Měď EUR/t první den", copper.get("eur1")),
            ("Měď EUR/t druhý den", copper.get("eur2")),
            ("Hliník USD/t první den", aluminum.get("usd1")),
            ("Hliník USD/t druhý den", aluminum.get("usd2")),
            ("Hliník EUR/t první den", aluminum.get("eur1")),
            ("Hliník EUR/t druhý den", aluminum.get("eur2")),
        ]
        czk_fx_rows = [
            ("Měď CZK/t první den", q_cu1.get("czk"), "#,##0.00"),
            ("Měď CZK/t druhý den", q_cu2.get("czk"), "#,##0.00"),
            ("Hliník CZK/t první den", q_al1.get("czk"), "#,##0.00"),
            ("Hliník CZK/t druhý den", q_al2.get("czk"), "#,##0.00"),
            ("Kurz EUR/CZK první den", fx_then_eur or None, "0.0000"),
            ("Kurz USD/CZK první den", fx_then_usd or None, "0.0000"),
        ]
        title = souhrn.cell(24, 1, f"Pohyb kovu {_cz_day(day_from)} → {_cz_day(day_to)}")
        title.font = label_font
        souhrn.merge_cells("A24:B24")
        for i, (label, value) in enumerate(market_rows):
            row_i = 25 + i
            left = souhrn.cell(row_i, 1, label)
            right = souhrn.cell(row_i, 2, None if value is None else float(value))
            left.font = label_font
            right.font = body_font
            left.alignment = mid
            right.alignment = mid
            right.number_format = "#,##0.00"
            right.fill = input_fill
            right.protection = unlocked
            for cell in (left, right):
                cell.border = thin
        for i, (label, value, num_fmt) in enumerate(czk_fx_rows):
            row_i = 25 + i
            left = souhrn.cell(row_i, 4, label)
            right = souhrn.cell(row_i, 5, None if value is None else float(value))
            left.font = label_font
            right.font = body_font
            left.alignment = mid
            right.alignment = mid
            right.number_format = num_fmt
            right.fill = input_fill
            right.protection = unlocked
            for cell in (left, right):
                cell.border = thin
        market_note = souhrn.cell(
            33,
            1,
            "Žluté ceny burzy a kurzy jdou přepsat. Řádky v USD/CZK jedou v původní měně, "
            "řádky v EUR přes eurové LME (shodně s webem).",
        )
        market_note.font = note_font
        market_note.alignment = wrap
        souhrn.merge_cells("A33:B34")
    souhrn.protection.sheet = True
    souhrn.protection.autoFilter = False

    pol = wb.create_sheet("Položky")
    for c, name in enumerate(export_cols, start=1):
        header = _NAKUP_EXCEL_HEADERS.get(name, name)
        cell = pol.cell(1, c, header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = wrap
        cell.border = thin
    pol.row_dimensions[1].height = 22
    for r_i in range(2, last_row + 1):
        formulas = _item_formulas(r_i)
        if include_metal:
            formulas.update(_metal_formulas(r_i))
        src = results.iloc[r_i - 2] if r_i - 2 < n_data else None
        for c, name in enumerate(export_cols, start=1):
            cell = pol.cell(r_i, c)
            cell.font = body_font
            cell.border = thin
            cell.alignment = wrap if name in (_INVOICE_COL_NAME, _INVOICE_COL_HS) else mid
            if name in input_names:
                cell.fill = input_fill
                cell.protection = unlocked
                if src is not None and name in src.index:
                    val = src[name]
                    if name in (_INVOICE_COL_NAME, _INVOICE_COL_HS, _COL_METAL):
                        cell.value = None if pd.isna(val) else str(val)
                    elif name == _COL_METAL_SHARE and pd.notna(val):
                        cell.value = float(val) / 100.0 if include_metal else float(val)
                    elif name == _INVOICE_COL_CCY:
                        text = str(val) if pd.notna(val) else entry_ccy
                        cell.value = text if text in _LANDED_CCYS else entry_ccy
                    elif name == _INVOICE_COL_PRICE and pd.notna(val):
                        if "_entered_ccy" in src.index and pd.notna(src["_entered_ccy"]):
                            cell.value = round(float(src["_entered_ccy"]), 4)
                        else:
                            entered = _nakup_convert(
                                float(val), "EUR", entry_ccy, float(eur_czk), float(usd_czk or 0),
                            )
                            cell.value = float(val) if entered is None else round(float(entered), 4)
                    elif pd.notna(val):
                        cell.value = float(val)
            elif (
                name == _COL_RATIO
                and src is not None
                and "_row_ratio" in src.index
                and pd.notna(src["_row_ratio"])
            ):
                cell.value = round(float(src["_row_ratio"]), 6)
                cell.fill = input_fill
                cell.protection = unlocked
            elif (
                name == _INVOICE_COL_DUTY
                and not zero_duty
                and src is not None
                and _INVOICE_COL_DUTY in src.index
                and pd.notna(src[_INVOICE_COL_DUTY])
                and abs(
                    float(src[_INVOICE_COL_DUTY])
                    - _duty_for_hs_label(src.get(_INVOICE_COL_HS, ""), force_zero=False)
                ) > 1e-6
            ):
                cell.value = float(src[_INVOICE_COL_DUTY])
                cell.fill = input_fill
                cell.protection = unlocked
            else:
                cell.value = formulas[c]
                if r_i % 2 == 0:
                    cell.fill = alt_fill
            if name in ("Podíl na faktuře", "Nový podíl na faktuře") or (
                include_metal and name == _COL_METAL_SHARE
            ):
                cell.number_format = "0.00%"
            elif name == _COL_METAL_SHARE:
                cell.number_format = "0.0"
            elif name == _COL_RATIO:
                cell.number_format = "0.0000"
            elif name == _INVOICE_COL_DUTY:
                cell.number_format = "0.0"
            elif name == _INVOICE_COL_QTY:
                cell.number_format = "#,##0.00"
            elif name == _INVOICE_COL_PRICE:
                row_ccy_fmt = (
                    str(src[_INVOICE_COL_CCY])
                    if src is not None and _INVOICE_COL_CCY in src.index and pd.notna(src[_INVOICE_COL_CCY])
                    else entry_ccy
                )
                cell.number_format = "#,##0.00" if row_ccy_fmt == "CZK" else "#,##0.000"
            elif name in (_COL_BUY_EUR, _COL_UNIT_EUR, _COL_NEW_PRICE, _COL_METAL_KOV, _COL_METAL_FX, "Landed po kovu za 1 j. (EUR)"):
                cell.number_format = "#,##0.0000"
            elif name not in input_names and name != _COL_RATIO:
                cell.number_format = "#,##0.00"
    widths = {
        _INVOICE_COL_NAME: 32,
        _INVOICE_COL_HS: 18,
        _INVOICE_COL_QTY: 12,
        _INVOICE_COL_CCY: 10,
        _INVOICE_COL_PRICE: 14,
        _COL_BUY_EUR: 14,
        _COL_BUY_CZK: 14,
        _INVOICE_COL_DUTY: 10,
        _COL_SHARE: 16,
        _COL_FREIGHT_C: 26,
        _COL_FREIGHT_I: 24,
        _COL_UNIT_EUR: 14,
        _COL_UNIT_CZK: 14,
        _COL_LANDED: 16,
        _COL_SALE_MARKUP: 26,
        _COL_SALE_MARGIN: 24,
        _COL_SALE: 18,
        _COL_METAL: 16,
        _COL_METAL_SHARE: 16,
        _COL_METAL_KOV: 26,
        _COL_METAL_FX: 26,
        _COL_NEW_PRICE: 32,
        _COL_NEW_SALE: 22,
    }
    for c, name in enumerate(export_cols, start=1):
        pol.column_dimensions[get_column_letter(c)].width = widths.get(name, 24)
    last_col = get_column_letter(len(export_cols))
    if include_metal:
        metal_dv = DataValidation(type="list", formula1='"Měď,Hliník"', allow_blank=False)
        metal_dv.promptTitle = "Kov"
        metal_dv.prompt = "Měď nebo hliník, podle toho, s čím má podíl ceny jet."
        metal_dv.errorTitle = "Kov"
        metal_dv.error = "Napište Měď nebo Hliník."
        metal_dv.showInputMessage = True
        metal_dv.showErrorMessage = True
        metal_dv.add(f"V2:V{last_row}")
        pol.add_data_validation(metal_dv)
    row_ccy_dv = DataValidation(type="list", formula1='"EUR,USD,CZK"', allow_blank=False)
    row_ccy_dv.promptTitle = "Měna řádku"
    row_ccy_dv.prompt = "Cena v tomto sloupci je v této měně. EUR, USD nebo CZK."
    row_ccy_dv.showInputMessage = True
    row_ccy_dv.showErrorMessage = True
    row_ccy_dv.add(f"C2:C{last_row}")
    pol.add_data_validation(row_ccy_dv)
    for col_i in range(11, 22):
        grouped = pol.column_dimensions[get_column_letter(col_i)]
        grouped.outlineLevel = 1
        grouped.hidden = True
    pol.sheet_properties.outlinePr.summaryRight = True
    pol.freeze_panes = "B2"
    pol.auto_filter.ref = f"A1:{last_col}{last_row}"
    pol.page_setup.orientation = "landscape"
    pol.page_setup.paperSize = pol.PAPERSIZE_A4
    pol.page_setup.fitToWidth = 1
    pol.page_setup.fitToHeight = 0
    pol.sheet_properties.pageSetUpPr.fitToPage = True
    pol.page_setup.horizontalCentered = True
    pol.print_title_rows = "1:1"
    pol.page_margins = PageMargins(left=0.4, right=0.4, top=0.7, bottom=0.6, header=0.3, footer=0.3)
    pol.oddHeader.left.text = "pbcable — Nákup — položky"
    pol.oddFooter.right.text = "Strana &P / &N"
    pol.sheet_view.showGridLines = False
    pol.sheet_view.zoomScale = 110
    pol.protection.sheet = True
    pol.protection.autoFilter = False
    pol.protection.sort = False

    sazby = wb.create_sheet("Sazby cla")
    for col, title in ((1, "HS kód"), (2, "Clo (%)"), (3, "Název")):
        cell = sazby.cell(1, col, title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = mid
        cell.border = thin
    hs_items = list(_EXACT_HS_DUTIES.items())
    for i in range(2, hs_lookup_last + 1):
        code_cell = sazby.cell(i, 1, None)
        duty_cell = sazby.cell(i, 2, None)
        name_cell = sazby.cell(i, 3, None)
        if i - 2 < len(hs_items):
            code, info = hs_items[i - 2]
            code_cell.value = str(code)
            duty_cell.value = float(info["duty"])
            name_cell.value = str(info["label"])
        duty_cell.number_format = "0.0"
        for cell in (code_cell, duty_cell, name_cell):
            cell.font = body_font
            cell.border = thin
            cell.alignment = mid
            cell.protection = unlocked
        duty_cell.fill = input_fill
    default_lbl = sazby.cell(1, 5, "Výchozí clo, když kód v seznamu není (%)")
    default_lbl.font = label_font
    default_val = sazby.cell(2, 5, float(_DEFAULT_INVOICE_DUTY))
    default_val.number_format = "0.0"
    default_val.font = body_font
    default_val.fill = input_fill
    default_val.protection = unlocked
    default_val.border = thin
    sazby.column_dimensions["A"].width = 16
    sazby.column_dimensions["B"].width = 14
    sazby.column_dimensions["C"].width = 42
    sazby.column_dimensions["E"].width = 46
    sazby.page_setup.orientation = "portrait"
    sazby.page_setup.paperSize = sazby.PAPERSIZE_A4
    sazby.page_setup.fitToWidth = 1
    sazby.page_setup.fitToHeight = 1
    sazby.sheet_properties.pageSetUpPr.fitToPage = True
    sazby.oddHeader.left.text = "pbcable — sazby cla"
    sazby.protection.sheet = True
    sazby.protection.autoFilter = False

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()

def _nakup_hs_code(label: object) -> str:
    """V tabulce výsledků stačí kód. Celý popis je ve výběru HS u faktury."""
    match = re.match(r"(\d{6,10})", str(label or "").strip())
    return match.group(1) if match else str(label or "").strip()


def _nakup_num(value, decimals: int) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(number) or math.isinf(number):
        return "—"
    return format_num(number, decimals)


_LANDED_CCYS = ("EUR", "USD", "CZK")
_LANDED_CCY_MARK = {"EUR": "€", "USD": "$", "CZK": "Kč"}


def _nakup_eur_per_unit(ccy: str, eur_czk: float, usd_czk: float) -> float | None:
    """Kolik eur je jedna jednotka zvolené měny. Kurzy jsou z ČNB, koruny za 1 jednotku."""
    if ccy == "EUR":
        return 1.0
    if not eur_czk:
        return None
    if ccy == "CZK":
        return 1.0 / float(eur_czk)
    if not usd_czk:
        return None
    return float(usd_czk) / float(eur_czk)


def _nakup_convert(amount: float, from_ccy: str, to_ccy: str, eur_czk: float, usd_czk: float) -> float | None:
    src = _nakup_eur_per_unit(from_ccy, eur_czk, usd_czk)
    dst = _nakup_eur_per_unit(to_ccy, eur_czk, usd_czk)
    if src is None or not dst:
        return None
    return float(amount) * src / dst


def _nakup_apply_currency(entry_ccy: str, eur_czk: float, usd_czk: float) -> str:
    """Přepnutí výchozí měny přepočítá aktuální (živé) řádky, které jely ve staré výchozí měně."""
    if entry_ccy not in _LANDED_CCYS:
        entry_ccy = "EUR"
    applied = st.session_state.get("_landed_ccy_applied", "EUR")
    if applied not in _LANDED_CCYS:
        applied = "EUR"
    if entry_ccy == applied:
        st.session_state["_landed_ccy_applied"] = entry_ccy
        return entry_ccy
    src = _nakup_eur_per_unit(applied, eur_czk, usd_czk)
    dst = _nakup_eur_per_unit(entry_ccy, eur_czk, usd_czk)
    if src is None or not dst:
        st.session_state["landed_input_ccy"] = applied
        return applied
    factor = src / dst
    for amount_key, ccy_key in (
        ("landed_transport_eur", "landed_transport_ccy"),
        ("landed_inland_eur", "landed_inland_eur_ccy"),
    ):
        freight_ccy = st.session_state.get(ccy_key, applied)
        if freight_ccy not in _LANDED_CCYS or freight_ccy == applied:
            if amount_key in st.session_state:
                st.session_state[amount_key] = round(float(st.session_state[amount_key]) * factor, 2)
            st.session_state[ccy_key] = entry_ccy
            st.session_state["_landed_applied_" + ccy_key] = entry_ccy

    # Vždy vycházej z landed_invoice_live (obsahuje i nově přidané řádky a editace), ne ze starého base df!
    source = st.session_state.get("landed_invoice_live")
    if not isinstance(source, pd.DataFrame) or source.empty:
        source = st.session_state.get("landed_invoice_data")
    if isinstance(source, pd.DataFrame) and _INVOICE_COL_PRICE in source.columns:
        updated = source.copy().reset_index(drop=True)
        prices = pd.to_numeric(updated[_INVOICE_COL_PRICE], errors="coerce")
        if _INVOICE_COL_CCY in updated.columns:
            ccys = updated[_INVOICE_COL_CCY].fillna("").astype(str)
            follow = ~ccys.isin(list(_LANDED_CCYS)) | (ccys == applied)
        else:
            follow = pd.Series(True, index=updated.index)
            updated[_INVOICE_COL_CCY] = applied
        prices.loc[follow] = (prices.loc[follow] * factor).round(4)
        updated.loc[follow, _INVOICE_COL_CCY] = entry_ccy
        updated[_INVOICE_COL_PRICE] = prices
        st.session_state["landed_invoice_data"] = updated
        st.session_state["landed_invoice_live"] = updated.copy()
        st.session_state["landed_prev_snapshot"] = updated.copy()
    st.session_state["landed_editor_ver"] = int(st.session_state.get("landed_editor_ver", 0)) + 1
    st.session_state["_landed_ccy_applied"] = entry_ccy
    return entry_ccy


def _nakup_pair_rates(quote: dict | None, eur_today: float, usd_today: float) -> tuple[float, float]:
    """EUR/CZK a USD/CZK z kotace dne, jinak dnešní ČNB."""
    if quote and quote.get("eur_czk") and quote.get("usd_czk"):
        return float(quote["eur_czk"]), float(quote["usd_czk"])
    return float(eur_today), float(usd_today)


def _nakup_lme_ratio(then_q: dict | None, now_q: dict | None, key: str) -> float:
    old = None if not then_q else then_q.get(key)
    new = None if not now_q else now_q.get(key)
    if not old or not new:
        return 1.0
    return float(new) / float(old)


def _nakup_move_unit(
    price: float,
    ccy: str,
    share_pct: float,
    then_q: dict | None,
    now_q: dict | None,
    eur_today: float,
    usd_today: float,
) -> dict[str, float]:
    """Tehdejší jednotková cena a dnešní cena po podílu kovu.

    U dolarů a korun se kurz vezme jednou, až na výslednou částku.
    U eur jede podíl kovu s eurovou LME a zbytek ceny zůstane v eurech.
    """
    share = min(max(float(share_pct or 0), 0.0), 100.0) / 100.0
    eur_then_fx, usd_then_fx = _nakup_pair_rates(then_q, eur_today, usd_today)
    usd_r = _nakup_lme_ratio(then_q, now_q, "usd")
    eur_r = _nakup_lme_ratio(then_q, now_q, "eur")
    czk_r = _nakup_lme_ratio(then_q, now_q, "czk")
    cross_then = usd_then_fx / eur_then_fx if eur_then_fx else 0.0
    cross_today = float(usd_today) / float(eur_today) if eur_today else 0.0
    if ccy == "USD" and cross_then and cross_today:
        usd_now = float(price) * (1.0 - share + share * usd_r)
        eur_then = float(price) * cross_then
        eur_now = usd_now * cross_today
        kov = float(price) * share * (usd_r - 1.0) * cross_then
    elif ccy == "CZK" and eur_then_fx and eur_today:
        czk_now = float(price) * (1.0 - share + share * czk_r)
        eur_then = float(price) / eur_then_fx
        eur_now = czk_now / float(eur_today)
        kov = float(price) * share * (usd_r - 1.0) / eur_then_fx
    else:
        if ccy == "CZK" and eur_then_fx:
            eur_then = float(price) / eur_then_fx
        elif ccy == "USD" and cross_then:
            eur_then = float(price) * cross_then
        else:
            eur_then = float(price)
        kov = eur_then * share * (usd_r - 1.0)
        mena = eur_then * share * (eur_r - usd_r)
        eur_now = eur_then + kov + mena
        return {
            "eur_then": eur_then,
            "eur_now": eur_now,
            "czk_then": eur_then * eur_then_fx,
            "czk_now": eur_now * float(eur_today),
            "kov": kov,
            "mena": mena,
            "ratio": eur_r,
        }
    mena = eur_now - eur_then - kov
    ratio = usd_r if ccy == "USD" else czk_r
    return {
        "eur_then": eur_then,
        "eur_now": eur_now,
        "czk_then": eur_then * eur_then_fx,
        "czk_now": eur_now * float(eur_today),
        "kov": kov,
        "mena": mena,
        "ratio": ratio,
    }


def _nakup_share_from_kg(kg_per_km: float, eur_per_m: float, lme_eur_per_t: float) -> float | None:
    """Podíl kovu z kg na kilometr a z LME toho dne. Nad 100 % se ořízne."""
    if kg_per_km <= 0 or eur_per_m <= 0 or lme_eur_per_t <= 0:
        return None
    metal_eur = float(kg_per_km) * float(lme_eur_per_t) / 1_000_000.0
    return min(100.0, max(0.0, metal_eur / float(eur_per_m) * 100.0))


def _nakup_fit_html(columns: list[tuple[str, str, str]], rows: list[list[str]]) -> str:
    """Tabulka na šířku stránky. Sloupec je (název, šířka, třída)."""
    cols = "".join(f'<col style="width:{width}">' for _head, width, _kind in columns)
    heads = "".join(
        f'<th class="{kind}">{html.escape(head)}</th>'
        for head, _width, kind in columns
    )
    body: list[str] = []
    for row in rows:
        cells = []
        for value, (_head, _width, kind) in zip(row, columns):
            lines = str(value).split("\n")
            shown = "<br>".join(html.escape(line) for line in lines)
            title = html.escape(" ".join(lines))
            cells.append(f'<td class="{kind}" title="{title}">{shown}</td>')
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (
        '<div class="data-table-wrap nakup-fit"><table>'
        f"<colgroup>{cols}</colgroup>"
        f"<thead><tr>{heads}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></div>"
    )


def _landed_column_config(frame: pd.DataFrame) -> dict:
    """Měny a procenta ve sloupci, čísla pod sebou."""
    cfg: dict = {}
    for name in frame.columns:
        label = str(name)
        if label == "Podíl na faktuře":
            cfg[label] = st.column_config.NumberColumn(label, format="percent")
        elif "CZK" in label:
            cfg[label] = st.column_config.NumberColumn(label, format="%.2f")
        elif "EUR" in label:
            cfg[label] = st.column_config.NumberColumn(label, format="euro")
        elif "(%)" in label:
            cfg[label] = st.column_config.NumberColumn(label, format="%.1f")
        elif "Množství" in label:
            cfg[label] = st.column_config.NumberColumn(label, format="%.0f")
    return cfg


def _nakup_margin_from_sale(landed_czk: float, sale_czk: float) -> tuple[float, float] | None:
    """Z landed a cílové prodejní ceny vrátí přirážku a marži v procentech."""
    if landed_czk <= 0 or sale_czk <= 0:
        return None
    markup = (sale_czk / landed_czk - 1.0) * 100.0
    margin = (1.0 - landed_czk / sale_czk) * 100.0
    return markup, margin


def _nakup_landed_czk(
    invoice: pd.DataFrame,
    entry_ccy: str,
    freight_amt: float,
    freight_ccy: str,
    inland_amt: float,
    inland_ccy: str,
    customs_czk: float,
    eur_czk: float,
    usd_czk: float,
    zero_duty: bool,
    count_customs: float,
    count_inland: float,
) -> float | None:
    """Celkový landed v Kč při zadaných kurzech. Ceny na faktuře zůstávají ve své měně."""
    if eur_czk <= 0:
        return None
    prices: list[float] = []
    for _, row in invoice.iterrows():
        ccy = str(row.get(_INVOICE_COL_CCY, entry_ccy))
        if ccy not in _LANDED_CCYS:
            ccy = entry_ccy
        per = _nakup_eur_per_unit(ccy, float(eur_czk), float(usd_czk))
        if per is None:
            return None
        prices.append(float(row[_INVOICE_COL_PRICE]) * per)
    work = invoice.copy()
    work[_INVOICE_COL_PRICE] = pd.Series(prices, index=work.index)
    freight_unit = freight_ccy if freight_ccy in _LANDED_CCYS else entry_ccy
    inland_unit = inland_ccy if inland_ccy in _LANDED_CCYS else entry_ccy
    freight_per = _nakup_eur_per_unit(freight_unit, float(eur_czk), float(usd_czk))
    inland_per = _nakup_eur_per_unit(inland_unit, float(eur_czk), float(usd_czk))
    if freight_per is None or inland_per is None:
        return None
    calc = compute_invoice_landed(
        work,
        float(freight_amt) * freight_per * float(count_customs),
        float(inland_amt) * inland_per * float(count_inland),
        float(customs_czk),
        float(eur_czk),
        zero_duty,
    )
    if calc is None:
        return None
    return float(calc[_COL_LANDED].sum()) * float(eur_czk)


_NAKUP_MEM_KEY = "pbcable_nakup_memory_v1"
_NAKUP_MEM_STATE = "nakup_memory_rows"
_NAKUP_MEM_HYDRATED = "nakup_memory_hydrated"


def _nakup_memory_parse(raw) -> list[dict] | None:
    """None = prohlížeč ještě nic neposlal. Prázdný seznam je platný."""
    if raw is None:
        return None
    data = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except Exception:
            return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("rows"), list):
            out.append(item)
    return out[:8]


def _nakup_memory_rows() -> list[dict]:
    """Poslední nákupy z prohlížeče. Nejdřív počká, až se úložiště načte."""
    if st.session_state.get(_NAKUP_MEM_HYDRATED):
        cached = st.session_state.get(_NAKUP_MEM_STATE) or []
        return list(cached) if isinstance(cached, list) else []
    ls = _gps_local_storage()
    if ls is None:
        st.session_state[_NAKUP_MEM_HYDRATED] = True
        st.session_state.setdefault(_NAKUP_MEM_STATE, [])
        cached = st.session_state.get(_NAKUP_MEM_STATE) or []
        return list(cached) if isinstance(cached, list) else []
    try:
        raw = ls.getItem(_NAKUP_MEM_KEY)
    except Exception:
        raw = None
    parsed = _nakup_memory_parse(raw)
    if parsed is None:
        cached = st.session_state.get(_NAKUP_MEM_STATE) or []
        return list(cached) if isinstance(cached, list) else []
    st.session_state[_NAKUP_MEM_STATE] = parsed
    st.session_state[_NAKUP_MEM_HYDRATED] = True
    return list(parsed)


def _nakup_memory_save(items: list[dict]) -> None:
    """Uloží nejvýš 8 nákupů do relace a do prohlížeče. Na disk ani na GitHub ne."""
    kept = list(items[:8])
    st.session_state[_NAKUP_MEM_STATE] = kept
    st.session_state[_NAKUP_MEM_HYDRATED] = True
    ls = _gps_local_storage()
    if ls is None:
        return
    try:
        ls.setItem(_NAKUP_MEM_KEY, json.dumps(kept, ensure_ascii=False))
    except Exception:
        pass


def _nakup_memory_match(
    name: str,
    items: list[dict],
    *,
    skip_close_to: float | None = None,
) -> tuple[dict | None, dict | None]:
    """Nejnovější uložený řádek se stejným názvem. Stejnou cenu přeskočí."""
    key = str(name or "").strip().casefold()
    if not key:
        return None, None
    for item in items:
        for row in item.get("rows") or []:
            if str(row.get("name") or "").strip().casefold() != key:
                continue
            prev = row.get("landed_czk")
            if skip_close_to and prev not in (None, ""):
                try:
                    prev_f = float(prev)
                except (TypeError, ValueError):
                    prev_f = 0.0
                if prev_f and abs(prev_f - float(skip_close_to)) / float(skip_close_to) < 0.002:
                    continue
            return item, row
    return None, None


def render_landed_cost_pricing() -> None:
    """Logistika a cenotvorba — faktura (více řádků), landed cost, prodejní ceny."""
    section_header("📦", "Nákup")

    cnb = fetch_cnb_rates()
    _health_row([_cnb_health(cnb, ("EUR",))])
    eur_czk = _get_eur_czk_rate(cnb)
    cnb_date = (cnb or {}).get("_date", "N/A")

    st.markdown(
        f'<div class="info-box">'
        f'{t("Každá položka i doprava má vlastní měnu. Clo je ze zboží a dopravy do proclení. Kurz ČNB")}'
        f'{f" {cnb_date}." if cnb else "."}'
        f'</div>',
        unsafe_allow_html=True,
    )

    if not eur_czk or eur_czk <= 0:
        st.error(t("Kurz EUR/CZK z ČNB není k dispozici — landed cost nelze spočítat."))
        return

    usd_czk = float(((cnb or {}).get("USD") or {}).get("rate") or 0)

    # Aplikace načteného nákupu z paměti ještě PŘED vykreslením widgetů (bez StreamlitAPIException)
    pending_snap = st.session_state.pop("_nakup_pending_restore", None)
    if isinstance(pending_snap, dict) and isinstance(pending_snap.get("rows"), list):
        p_origin = pending_snap.get("origin")
        if p_origin in _ORIGINS:
            st.session_state["landed_origin"] = p_origin
        p_inco = pending_snap.get("incoterm")
        if p_inco in _INCOTERMS:
            st.session_state["landed_incoterm"] = p_inco
        if "atr" in pending_snap:
            st.session_state["landed_atr_zero"] = bool(pending_snap["atr"])
        p_entry_ccy = pending_snap.get("entry_ccy")
        if p_entry_ccy in _LANDED_CCYS:
            st.session_state["landed_input_ccy"] = p_entry_ccy
            st.session_state["_landed_ccy_applied"] = p_entry_ccy
        if pending_snap.get("freight") is not None:
            st.session_state["landed_transport_eur"] = float(pending_snap["freight"])
        if pending_snap.get("freight_ccy") in _LANDED_CCYS:
            st.session_state["landed_transport_ccy"] = pending_snap["freight_ccy"]
            st.session_state["_landed_applied_landed_transport_ccy"] = pending_snap["freight_ccy"]
        if pending_snap.get("inland") is not None:
            st.session_state["landed_inland_eur"] = float(pending_snap["inland"])
        if pending_snap.get("inland_ccy") in _LANDED_CCYS:
            st.session_state["landed_inland_eur_ccy"] = pending_snap["inland_ccy"]
            st.session_state["_landed_applied_landed_inland_eur_ccy"] = pending_snap["inland_ccy"]
        if pending_snap.get("customs_czk") is not None:
            st.session_state["landed_customs_czk"] = float(pending_snap["customs_czk"])

        eff_origin = st.session_state.get("landed_origin", "Čína")
        eff_atr = bool(st.session_state.get("landed_atr_zero", False))
        eff_zero = eff_origin == "EU" or (eff_origin == "Turecko" and eff_atr)
        eff_ccy = st.session_state.get("landed_input_ccy", "EUR")
        restored_rows = []
        for item_r in pending_snap["rows"]:
            r_hs = _normalize_hs_label(item_r.get("hs"))
            r_duty_raw = item_r.get("duty")
            if eff_zero:
                r_duty = 0.0
            elif r_duty_raw is not None:
                r_duty = float(r_duty_raw)
            else:
                r_duty = _duty_for_hs_label(r_hs, force_zero=False)
            r_ccy = item_r.get("ccy") if item_r.get("ccy") in _LANDED_CCYS else eff_ccy
            r_kg = item_r.get("kg")
            restored_rows.append({
                _INVOICE_COL_NAME: str(item_r.get("name") or ""),
                _INVOICE_COL_QTY: float(item_r.get("qty") or 0.0),
                _INVOICE_COL_PRICE: float(item_r.get("price") or 0.0),
                _INVOICE_COL_HS: r_hs,
                _INVOICE_COL_DUTY: r_duty,
                _INVOICE_COL_CCY: r_ccy,
                _COL_KG: float(r_kg) if (r_kg is not None and r_kg != "") else pd.NA,
            })
        if restored_rows:
            restored_df = pd.DataFrame(restored_rows)
            st.session_state.landed_invoice_data = restored_df
            st.session_state.landed_invoice_live = restored_df.copy()
            st.session_state.landed_prev_snapshot = restored_df.copy()
            st.session_state.landed_prev_zero_duty = bool(eff_zero)
            st.session_state.landed_editor_ver = int(st.session_state.get("landed_editor_ver", 0)) + 1
            st.success(f"Načten uložený nákup ({pending_snap.get('at', '')} · {pending_snap.get('note') or 'bez poznámky'}).")
    if "landed_input_ccy" not in st.session_state:
        st.session_state["landed_input_ccy"] = "EUR"
    entry_ccy = _nakup_apply_currency(
        str(st.session_state.get("landed_input_ccy") or "EUR"),
        float(eur_czk),
        usd_czk,
    )
    ccy_mark = _LANDED_CCY_MARK[entry_ccy]
    eur_per_unit = _nakup_eur_per_unit(entry_ccy, float(eur_czk), usd_czk)

    c_origin, c_ccy, c_fx = st.columns([2.2, 1.7, 1.1])
    with c_origin:
        origin_kwargs = dict(horizontal=True, key="landed_origin")
        if "landed_origin" not in st.session_state:
            origin_kwargs["index"] = _ORIGINS.index("Čína")
        origin = st.radio("Původ zboží", _ORIGINS, **origin_kwargs)
        if origin not in _ORIGINS:
            origin = "Čína"
    with c_ccy:
        entry_ccy = st.radio(
            "Výchozí měna",
            _LANDED_CCYS,
            horizontal=True,
            key="landed_input_ccy",
            help="Platí pro nové řádky a pro dopravu, které nepřepnete. U řádku jde vybrat jinou měnu.",
        )
        if not isinstance(entry_ccy, str) or entry_ccy not in _LANDED_CCYS:
            entry_ccy = "EUR"
        ccy_mark = _LANDED_CCY_MARK[entry_ccy]
        eur_per_unit = _nakup_eur_per_unit(entry_ccy, float(eur_czk), usd_czk)
    with c_fx:
        st.metric("EUR/CZK (ČNB)", f"{eur_czk:.4f}")
        if usd_czk:
            st.caption(f"USD/CZK {usd_czk:.4f}")
    if eur_per_unit is None:
        st.error("Pro zadání v dolarech chybí kurz USD/CZK z ČNB.")
        return

    c_inco, c_atr, _c_spacer = st.columns([1.2, 1.6, 2.2])
    with c_inco:
        inco_kwargs = dict(
            key="landed_incoterm",
            help="CIF už má dopravu do proclení v ceně. DAP má v ceně obě dopravy.",
        )
        if "landed_incoterm" not in st.session_state:
            inco_kwargs["index"] = _INCOTERMS.index("FOB")
        incoterm = st.selectbox("Dodací parita", _INCOTERMS, **inco_kwargs)
        if incoterm not in _INCOTERMS:
            incoterm = "FOB"
    with c_atr:
        st.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
        is_atr_turkey = st.checkbox(
            "A.TR certifikát (clo 0 %)",
            value=False,
            key="landed_atr_zero",
            disabled=(origin != "Turecko"),
            help="Aktivní jen při původu Turecko. Při EU je clo 0 % automaticky.",
        )
    if origin == "EU":
        st.caption("Původ EU: clo je na všech řádcích automaticky 0 %.")
    elif origin == "Turecko" and is_atr_turkey:
        st.caption("Turecko s A.TR: clo je na všech řádcích 0 %.")
    elif origin == "Turecko":
        st.caption("Turecko bez A.TR: clo se počítá dle HS kódu (nebo ruční sazby).")
    if incoterm == "CIF":
        st.caption("CIF: doprava do proclení je v ceně kabelu a do výpočtu nevstupuje.")
    elif incoterm == "DAP":
        st.caption("DAP: obě dopravy jsou v ceně kabelu a do výpočtu nevstupují.")
    zero_duty = origin == "EU" or (origin == "Turecko" and bool(is_atr_turkey))

    def _sync_freight_ccy(amount_key: str, ccy_key: str) -> None:
        chosen = st.session_state.get(ccy_key, entry_ccy)
        if chosen not in _LANDED_CCYS:
            chosen = entry_ccy
            if ccy_key in st.session_state:
                st.session_state[ccy_key] = chosen
        applied_key = "_landed_applied_" + ccy_key
        previous = st.session_state.get(applied_key, chosen)
        if previous in _LANDED_CCYS and previous != chosen and amount_key in st.session_state:
            factor_src = _nakup_eur_per_unit(previous, float(eur_czk), usd_czk)
            factor_dst = _nakup_eur_per_unit(chosen, float(eur_czk), usd_czk)
            if factor_src and factor_dst:
                st.session_state[amount_key] = round(
                    float(st.session_state[amount_key]) * factor_src / factor_dst, 2,
                )
        st.session_state[applied_key] = chosen

    _sync_freight_ccy("landed_transport_eur", "landed_transport_ccy")
    _sync_freight_ccy("landed_inland_eur", "landed_inland_eur_ccy")
    st.markdown('<div class="nakup-kicker">Doprava</div>', unsafe_allow_html=True)
    c_freight, c_inland, c_custom = st.columns(3)
    with c_freight:
        f_amt, f_ccy = st.columns([2.1, 1])
        with f_amt:
            freight_args = dict(
                min_value=0.0,
                step=100.0,
                format="%.2f",
                key="landed_transport_eur",
                help="Vstoupí do cla. Patří sem doprava do přístavu nebo na hranici EU.",
            )
            if "landed_transport_eur" not in st.session_state:
                freight_args["value"] = 12_000.0
            freight_customs_eur = st.number_input("Doprava do proclení", **freight_args)
        with f_ccy:
            freight_ccy_kwargs = {"key": "landed_transport_ccy"}
            if "landed_transport_ccy" not in st.session_state:
                freight_ccy_kwargs["index"] = _LANDED_CCYS.index(entry_ccy)
            freight_ccy = st.selectbox("Měna", _LANDED_CCYS, **freight_ccy_kwargs)
    with c_inland:
        i_amt, i_ccy = st.columns([2.1, 1])
        with i_amt:
            inland_args = dict(
                min_value=0.0,
                step=50.0,
                format="%.2f",
                key="landed_inland_eur",
                help="Jen do landed ceny. Do cla se nepočítá.",
            )
            if "landed_inland_eur" not in st.session_state:
                inland_args["value"] = 0.0
            inland_eur = st.number_input("Dovoz po Česku", **inland_args)
        with i_ccy:
            inland_ccy_kwargs = {"key": "landed_inland_eur_ccy"}
            if "landed_inland_eur_ccy" not in st.session_state:
                inland_ccy_kwargs["index"] = _LANDED_CCYS.index(entry_ccy)
            inland_ccy = st.selectbox("Měna", _LANDED_CCYS, **inland_ccy_kwargs)
    with c_custom:
        customs_czk = st.number_input(
            t("Poplatek za celní deklaraci a JSD (CZK)"),
            min_value=0.0,
            value=1_000.0,
            step=100.0,
            format="%.2f",
            key="landed_customs_czk",
        )

    st.markdown(f"#### {t('Import dat z Pohody')}")
    uploaded_file = st.file_uploader(
        t("Nahrát exportní soubor (CSV nebo Excel z Pohody)"),
        type=["csv", "xlsx", "xls"],
        key="landed_file_uploader"
    )

    if uploaded_file is None:
        st.session_state.pop("landed_parsed_file_id", None)
    elif st.session_state.get("landed_parsed_file_id") != uploaded_file.file_id:
        try:
            df_in = _read_pohoda_upload(uploaded_file)
            new_rows, matched_hdr = _parse_pohoda_invoice_df(
                df_in, zero_duty=zero_duty, entry_ccy=entry_ccy
            )
            if new_rows:
                imported_df = pd.DataFrame(new_rows)
                st.session_state.landed_invoice_data = imported_df
                st.session_state.landed_invoice_live = imported_df.copy()
                st.session_state.landed_prev_snapshot = imported_df.copy()
                st.session_state.landed_prev_zero_duty = bool(zero_duty)
                st.session_state.landed_editor_ver = int(st.session_state.get("landed_editor_ver", 0)) + 1
                duty_note = "0 %" if zero_duty else "dle HS / 3,7 %"
                mode_note = "podle hlavičky sloupců" if matched_hdr else "záložní heuristikou"
                st.success(
                    f"Úspěšně nahráno {len(new_rows)} položek ({mode_note}). Clo na řádcích je {duty_note}."
                )
            else:
                st.warning("Nenalezeny žádné platné položky. Zkontrolujte formát exportu.")
        except Exception as e:
            st.error(f"Chyba při zpracování exportu z Pohody: {e}")
        st.session_state.landed_parsed_file_id = uploaded_file.file_id

    st.markdown('<div class="nakup-kicker">Položky</div>', unsafe_allow_html=True)
    st.markdown("#### Položky faktury")
    st.caption(t("Na telefonu posuňte tabulku do strany. Nový řádek přidáš plusem dole v tabulce."))

    if "landed_editor_ver" not in st.session_state:
        st.session_state.landed_editor_ver = 0
    if "landed_prev_zero_duty" not in st.session_state:
        st.session_state.landed_prev_zero_duty = bool(zero_duty)
    if (
        "landed_invoice_data" not in st.session_state
        or not isinstance(st.session_state.get("landed_invoice_data"), pd.DataFrame)
        or st.session_state.landed_invoice_data.empty
    ):
        live_invoice = st.session_state.get("landed_invoice_live")
        source = (
            live_invoice
            if isinstance(live_invoice, pd.DataFrame) and not live_invoice.empty
            else _DEFAULT_INVOICE_DF.copy()
        )
        prepared = source.copy().reset_index(drop=True)
        if "_row_id" in prepared.columns:
            prepared = prepared.drop(columns=["_row_id"])
        for col in _DEFAULT_INVOICE_DF.columns:
            if col not in prepared.columns:
                prepared[col] = pd.NA
        if _INVOICE_COL_CCY not in prepared.columns:
            prepared[_INVOICE_COL_CCY] = entry_ccy
        else:
            ccys_now = prepared[_INVOICE_COL_CCY].fillna("").astype(str)
            prepared.loc[~ccys_now.isin(list(_LANDED_CCYS)), _INVOICE_COL_CCY] = entry_ccy
        if _COL_KG not in prepared.columns:
            prepared[_COL_KG] = pd.NA
        prepared = _apply_duty_from_hs_column(prepared, force_zero=zero_duty)
        st.session_state.landed_invoice_data = prepared
        st.session_state.landed_invoice_live = prepared.copy()
        st.session_state.landed_prev_snapshot = prepared.copy()
    if "landed_prev_snapshot" not in st.session_state:
        st.session_state.landed_prev_snapshot = st.session_state.landed_invoice_data.copy()

    st.caption(
        "Výběr HS kategorie automaticky přepočítá clo na libovolném řádku; mimo EU / Turecko s A.TR lze "
        "sloupec **Aplikované clo (%)** také ručně přepsat. "
        f"Nový řádek dostane výchozí měnu {entry_ccy} a clo {'0,0 %' if zero_duty else '3,7 %'}. "
        "Po úpravě buňky odejdi Enterem nebo kliknutím jinam."
    )

    editor_key = f"landed_invoice_editor_{st.session_state.landed_editor_ver}"
    # Při návratu z jiné záložky Streamlit vyčistí widget state — obnovíme poslední živé řádky
    if (
        editor_key not in st.session_state
        and isinstance(st.session_state.get("landed_invoice_live"), pd.DataFrame)
        and not st.session_state.landed_invoice_live.empty
    ):
        restored = st.session_state.landed_invoice_live.copy().reset_index(drop=True)
        st.session_state.landed_invoice_data = restored
        st.session_state.landed_prev_snapshot = restored.copy()
    base_df = st.session_state.landed_invoice_data.reset_index(drop=True)
    edited_df = st.data_editor(
        base_df,
        key=editor_key,
        column_order=[
            _INVOICE_COL_NAME,
            _INVOICE_COL_QTY,
            _INVOICE_COL_PRICE,
            _INVOICE_COL_CCY,
            _INVOICE_COL_HS,
            _INVOICE_COL_DUTY,
            _COL_KG,
        ],
        column_config={
            _INVOICE_COL_NAME: st.column_config.TextColumn("Název položky", width="large"),
            _INVOICE_COL_QTY: st.column_config.NumberColumn(
                "Množství", min_value=0.0, format="%.2f", default=0.0
            ),
            _INVOICE_COL_PRICE: st.column_config.NumberColumn(
                "Cena za 1 j.",
                min_value=0.0,
                format="%.3f",
                default=0.0,
                help="Částka v měně ze sloupce Měna.",
            ),
            _INVOICE_COL_CCY: st.column_config.SelectboxColumn(
                "Měna",
                options=list(_LANDED_CCYS),
                default=entry_ccy,
            ),
            _INVOICE_COL_HS: st.column_config.SelectboxColumn(
                "HS Kód / Nápověda",
                width="large",
                options=_HS_SELECTBOX_OPTIONS,
                default=_DEFAULT_IMPORT_HS_LABEL,
                help="Výběr HS kódu automaticky aktualizuje clo (%).",
            ),
            _INVOICE_COL_DUTY: st.column_config.NumberColumn(
                "Aplikované clo (%)",
                min_value=0.0,
                max_value=100.0,
                step=0.1,
                format="%.1f %%",
                default=0.0 if zero_duty else _DEFAULT_INVOICE_DUTY,
                help="Doplní se z HS kódu; mimo EU / Turecko s A.TR lze zadat i ručně.",
            ),
            _COL_KG: st.column_config.NumberColumn(
                "Kg kovu / km",
                min_value=0.0,
                format="%.2f",
                help="Prázdné nebo 0 znamená, že hmotnost kovu není zadaná.",
            ),
        },
        disabled=[_INVOICE_COL_DUTY] if zero_duty else [],
        num_rows="dynamic",
        hide_index=True,
        use_container_width=True,
    )

    # 1) Přepnutí nulového cla (EU / Turecko A.TR <-> zbytek) — zachová všechny řádky i ceny
    if bool(zero_duty) != bool(st.session_state.landed_prev_zero_duty):
        st.session_state.landed_prev_zero_duty = bool(zero_duty)
        recomputed = _apply_duty_from_hs_column(edited_df, force_zero=zero_duty)
        if "_row_id" in recomputed.columns:
            recomputed = recomputed.drop(columns=["_row_id"])
        if _INVOICE_COL_CCY not in recomputed.columns:
            recomputed[_INVOICE_COL_CCY] = entry_ccy
        ccys_rec = recomputed[_INVOICE_COL_CCY].fillna("").astype(str)
        recomputed.loc[~ccys_rec.isin(list(_LANDED_CCYS)), _INVOICE_COL_CCY] = entry_ccy
        st.session_state.landed_invoice_data = recomputed
        st.session_state.landed_invoice_live = recomputed.copy()
        st.session_state.landed_prev_snapshot = recomputed.copy()
        st.session_state.landed_editor_ver += 1
        st.rerun()

    # 2) Přidání řádku / změna HS kódu / smazání řádku — synchronizace cla bez ztráty editací
    editor_state = st.session_state.get(editor_key, {})
    synced_df, needs_sync = _reconcile_invoice_editor(
        st.session_state.landed_prev_snapshot,
        edited_df,
        editor_state,
        zero_duty=zero_duty,
        entry_ccy=entry_ccy,
    )
    st.session_state.landed_invoice_live = synced_df.copy()
    st.session_state.landed_prev_snapshot = synced_df.copy()
    if needs_sync:
        st.session_state.landed_invoice_data = synced_df
        st.session_state.landed_editor_ver += 1
        st.rerun()

    qty_now = pd.to_numeric(synced_df[_INVOICE_COL_QTY], errors="coerce").fillna(0.0)
    price_now = pd.to_numeric(synced_df[_INVOICE_COL_PRICE], errors="coerce").fillna(0.0)
    named = synced_df[_INVOICE_COL_NAME].fillna("").astype(str).str.strip()
    filled = (named != "") & (named.str.lower() != "nan") & (qty_now > 0) & (price_now > 0)
    if filled.any():
        sum_col1, sum_col2 = st.columns(2)
        sum_col1.metric("Celková metráž / ks", format_num(float(qty_now[filled].sum()), 2))
        entered_sum_eur = 0.0
        row_ccy = synced_df[_INVOICE_COL_CCY].astype(str) if _INVOICE_COL_CCY in synced_df.columns else None
        for i in synced_df.index[filled]:
            ccy = entry_ccy if row_ccy is None else str(row_ccy.at[i])
            if ccy not in _LANDED_CCYS:
                ccy = entry_ccy
            per = _nakup_eur_per_unit(ccy, float(eur_czk), usd_czk) or 0.0
            entered_sum_eur += float(qty_now.at[i]) * float(price_now.at[i]) * per
        sum_col2.metric("Hodnota v eurech", f"{format_num(entered_sum_eur, 2)} €")
        st.markdown("---")

    invoice = _sanitize_invoice_input(synced_df, force_zero_duty=zero_duty)
    if invoice.empty:
        st.info("Přidejte alespoň jeden řádek faktury (název, množství > 0, cena > 0).")
        return

    invoice_eur = invoice.copy()
    if _INVOICE_COL_CCY in invoice.columns:
        raw_ccys = invoice[_INVOICE_COL_CCY].astype(str).tolist()
    else:
        raw_ccys = [entry_ccy] * len(invoice)
    row_factors = []
    for raw_ccy in raw_ccys:
        ccy = raw_ccy if raw_ccy in _LANDED_CCYS else entry_ccy
        per = _nakup_eur_per_unit(ccy, float(eur_czk), usd_czk)
        if per is None:
            st.error("Pro řádek v dolarech chybí kurz USD/CZK z ČNB.")
            return
        row_factors.append(per)
    invoice_eur[_INVOICE_COL_PRICE] = (
        pd.to_numeric(invoice_eur[_INVOICE_COL_PRICE], errors="coerce") * pd.Series(row_factors, index=invoice_eur.index)
    )
    freight_per = _nakup_eur_per_unit(str(freight_ccy), float(eur_czk), usd_czk)
    inland_per = _nakup_eur_per_unit(str(inland_ccy), float(eur_czk), usd_czk)
    if freight_per is None or inland_per is None:
        st.error("Pro dopravu v dolarech chybí kurz USD/CZK z ČNB.")
        return
    count_customs = 0.0 if incoterm in ("CIF", "DAP") else 1.0
    count_inland = 0.0 if incoterm == "DAP" else 1.0
    freight_eur_calc = float(freight_customs_eur) * float(freight_per) * count_customs
    inland_eur_calc = float(inland_eur) * float(inland_per) * count_inland
    results = compute_invoice_landed(
        invoice_eur,
        freight_eur_calc,
        inland_eur_calc,
        customs_czk,
        eur_czk,
        zero_duty,
    )
    if results is None:
        st.warning("Celková hodnota zboží na faktuře musí být větší než nula.")
        return

    st.subheader("Tvorba prodejní ceny")
    c_mode, c_pct = st.columns([1, 1])
    with c_mode:
        price_mode = st.radio(
            "Způsob prodejní ceny",
            list(_PRICE_MODES),
            horizontal=True,
            key="landed_price_mode",
            help="Přirážka násobí landed cenu. Marže z ní dopočítá cenu tak, aby procento zůstalo z prodeje.",
        )
    with c_pct:
        margin_pct = st.number_input(
            "Procento (%)",
            min_value=0.0,
            max_value=99.0,
            value=30.0,
            step=1.0,
            format="%.1f",
            key="landed_margin_pct",
        )
    if not isinstance(price_mode, str):
        price_mode = "Přirážka"
    st.caption("Přirážka 30 % je cena × 1,30. Marže 30 % je cena ÷ 0,70. Sloupec Prodej jede podle přepínače.")

    results_sales = _apply_sales_pricing(results, margin_pct, price_mode)
    if _INVOICE_COL_CCY in invoice.columns:
        results_sales[_INVOICE_COL_CCY] = invoice[_INVOICE_COL_CCY].astype(str).to_numpy()
    else:
        results_sales[_INVOICE_COL_CCY] = entry_ccy
    results_sales["_entered_ccy"] = pd.to_numeric(invoice[_INVOICE_COL_PRICE], errors="coerce").to_numpy()
    include_metal = st.checkbox(
        "Zahrnout pohyb kovu",
        value=False,
        key="landed_include_metal",
        help="Doplní tabulku nové ceny a do Excelu sloupce kovu.",
    )
    _today_nakup = now_prague().date()
    day_from = st.session_state.get("metal_cmp_from", _today_nakup - timedelta(days=30))
    day_to = st.session_state.get("metal_cmp_to", _today_nakup)
    if include_metal:
        d_c1, d_c2 = st.columns(2)
        day_from = d_c1.date_input(
            "Datum původní nabídky (LME od)",
            value=day_from,
            format="DD.MM.YYYY",
            key="landed_metal_from",
        )
        day_to = d_c2.date_input(
            "Datum porovnání (LME do)",
            value=day_to,
            format="DD.MM.YYYY",
            key="landed_metal_to",
        )
        st.caption(
            f"Období burzy: {_cz_day(day_from)} → {_cz_day(day_to)}. "
            "Podíl kovu v nákupní ceně se posune s LME (u USD/CZK v původní měně, u EUR přes eurové LME). "
            "Zbytek ceny za jednotku zůstane. Doprava, clo a prodej se pak dopočítají stejně."
        )
        metal_choices = _landed_metal_choices(invoice_eur)
        if _COL_KG in invoice.columns:
            metal_choices = metal_choices.copy()
            kg_notes = []
            for i in range(len(invoice_eur)):
                kg_raw = pd.to_numeric(pd.Series([invoice.iloc[i].get(_COL_KG)]), errors="coerce").iloc[0]
                if pd.isna(kg_raw) or float(kg_raw) <= 0:
                    continue
                metal_name = str(metal_choices.iloc[i].get(_COL_METAL, "Měď"))
                metal_key = _METAL_CHOICE_KEY.get(metal_name, "copper")
                q_then = _metal_quote_on(metal_key, day_from)
                if not q_then or not q_then.get("eur"):
                    continue
                row_ccy_i = str(invoice.iloc[i].get(_INVOICE_COL_CCY, entry_ccy))
                if row_ccy_i not in _LANDED_CCYS:
                    row_ccy_i = entry_ccy
                raw_p_i = float(invoice.iloc[i][_INVOICE_COL_PRICE])
                eur_then_fx, usd_then_fx = _nakup_pair_rates(q_then, float(eur_czk), usd_czk)
                per_then = _nakup_eur_per_unit(row_ccy_i, eur_then_fx, usd_then_fx)
                unit_eur_then = (raw_p_i * per_then) if per_then else float(invoice_eur.iloc[i][_INVOICE_COL_PRICE])
                share = _nakup_share_from_kg(float(kg_raw), unit_eur_then, float(q_then["eur"]))
                if share is None:
                    continue
                metal_choices.at[i, _COL_METAL_SHARE] = share
                kg_notes.append(
                    f"{invoice.iloc[i][_INVOICE_COL_NAME]} {share:.0f} % z {float(kg_raw):.1f} kg/km"
                )
            if kg_notes:
                st.caption("Podíl kovu z hmotnosti (k datu původní nabídky): " + " · ".join(kg_notes) + ".")
        adjusted, metal_move, metal_pairs = _invoice_metal_move(
            invoice_eur,
            metal_choices,
            day_from,
            day_to,
            invoice_raw=invoice,
            entry_ccy=entry_ccy,
            eur_czk=float(eur_czk),
            usd_czk=usd_czk,
        )
        results_sales[_COL_METAL] = metal_move[_COL_METAL].to_numpy()
        results_sales[_COL_METAL_SHARE] = metal_move[_COL_METAL_SHARE].to_numpy()
        moved_landed = compute_invoice_landed(
            adjusted,
            freight_eur_calc,
            inland_eur_calc,
            customs_czk,
            eur_czk,
            zero_duty,
        )
        moved_sales = (
            _apply_sales_pricing(moved_landed, margin_pct, price_mode)
            if moved_landed is not None else None
        )
        move_bits = []
        for label, key in (("měď", "copper"), ("hliník", "aluminum")):
            pair = metal_pairs.get(key)
            if pair:
                move_bits.append(
                    f"{label} v eurech {_signed_pct(_move_pct(pair['eur2'], pair['eur1']))}"
                )
        if move_bits:
            st.caption("Pohyb burzy mezi těmi dny: " + " · ".join(move_bits) + ".")
        missing_metal = [
            label for label, key in (("Měď", "copper"), ("Hliník", "aluminum"))
            if key in metal_pairs and metal_pairs[key] is None
        ]
        if missing_metal:
            st.warning(
                "Pro " + " a ".join(missing_metal)
                + " v těchto dnech není uzavřená cena LME nebo kurz. Novou cenu u nich nepočítám."
            )
        move_view = pd.DataFrame({
            _INVOICE_COL_NAME: results_sales[_INVOICE_COL_NAME].to_numpy(),
            _COL_METAL: metal_move[_COL_METAL].to_numpy(),
            _COL_METAL_SHARE: metal_move[_COL_METAL_SHARE].to_numpy(),
            _COL_PRICE_NOW: results_sales[_INVOICE_COL_PRICE].to_numpy(),
            _COL_METAL_KOV: metal_move[_COL_METAL_KOV].to_numpy(),
            _COL_METAL_FX: metal_move[_COL_METAL_FX].to_numpy(),
            _COL_NEW_PRICE: metal_move[_COL_NEW_PRICE].to_numpy(),
            _COL_SALE_NOW: results_sales[_COL_SALE].to_numpy(),
            _COL_NEW_SALE: (
                moved_sales[_COL_SALE].to_numpy() if moved_sales is not None
                else [None] * len(metal_move)
            ),
        })
        not_ok = ~metal_move["ok"].astype(bool).to_numpy()
        if not_ok.any():
            move_view.loc[not_ok, [
                _COL_METAL_KOV, _COL_METAL_FX, _COL_NEW_PRICE, _COL_NEW_SALE,
            ]] = None
        st.dataframe(
            move_view,
            use_container_width=True,
            hide_index=True,
            column_config=_landed_column_config(move_view),
        )

    excel_bytes = _nakup_excel_bytes(
        f"{origin} · {incoterm}",
        zero_duty,
        freight_customs_eur,
        inland_eur,
        customs_czk,
        eur_czk,
        str(cnb_date or ""),
        margin_pct,
        price_mode,
        results_sales,
        day_from,
        day_to,
        include_metal,
        entry_ccy,
        usd_czk,
        freight_ccy=str(freight_ccy),
        inland_ccy=str(inland_ccy),
        count_customs=count_customs,
        count_inland=count_inland,
    )

    def _kc(eur_value) -> str:
        return _nakup_num(float(eur_value) * float(eur_czk), 2)

    st.markdown("#### Nákupní cena")
    buy_rows = []
    for pos, (_, row) in enumerate(results_sales.iterrows()):
        entered = float(invoice.iloc[pos][_INVOICE_COL_PRICE])
        row_ccy = str(invoice.iloc[pos][_INVOICE_COL_CCY]) if _INVOICE_COL_CCY in invoice.columns else entry_ccy
        if row_ccy not in _LANDED_CCYS:
            row_ccy = entry_ccy
        buy_rows.append([
            str(row[_INVOICE_COL_NAME]),
            _nakup_hs_code(row[_INVOICE_COL_HS]),
            _nakup_num(row[_INVOICE_COL_QTY], 0),
            f"{_nakup_num(entered, 2 if row_ccy == 'CZK' else 3)} {_LANDED_CCY_MARK[row_ccy]}",
            _nakup_num(row[_INVOICE_COL_PRICE], 3),
            _kc(row[_INVOICE_COL_PRICE]),
            _nakup_num(row[_COL_ROW_EUR], 2),
            _kc(row[_COL_ROW_EUR]),
            _nakup_num(row[_INVOICE_COL_DUTY], 1),
        ])
    st.markdown(_nakup_fit_html([
        ("Kabel", "18%", ""),
        ("HS", "11%", "num"),
        ("Množství", "10%", "num"),
        ("Zadáno", "12%", "num"),
        ("€ / j.", "10%", "num"),
        ("Kč / j.", "11%", "num"),
        ("Hodnota €", "12%", "num"),
        ("Hodnota Kč", "12%", "num"),
        ("Clo %", "5%", "num"),
    ], buy_rows), unsafe_allow_html=True)

    # Dekodér kovu: kolik z nákupní ceny je čistý kov podle LME dnes.
    _metal_data = st.session_state.get("landed_metal_live")
    if not isinstance(_metal_data, pd.DataFrame) or _metal_data.empty:
        _metal_data = st.session_state.get("landed_metal_data")

    def _row_metal_name(pos: int) -> str:
        if isinstance(_metal_data, pd.DataFrame) and pos < len(_metal_data):
            raw = str(_metal_data.iloc[pos].get(_COL_METAL, ""))
            if raw in _METAL_CHOICE_KEY:
                return raw
        return "Měď"

    _today = now_prague().date()
    _lme_today: dict[str, float | None] = {}
    _lme_date = None
    for _mkey in ("copper", "aluminum"):
        _q = _metal_quote_on(_mkey, _today)
        if _q and _q.get("eur"):
            _lme_today[_mkey] = float(_q["eur"])
            if _q.get("price_date"):
                _lme_date = _q["price_date"]
        else:
            _lme_today[_mkey] = None

    dec_rows = []
    below_metal = False
    for pos, (_, row) in enumerate(results_sales.iterrows()):
        kg_raw = pd.to_numeric(pd.Series([invoice.iloc[pos].get(_COL_KG)]), errors="coerce").iloc[0]
        if pd.isna(kg_raw) or float(kg_raw) <= 0:
            continue
        metal_name = _row_metal_name(pos)
        mkey = _METAL_CHOICE_KEY.get(metal_name, "copper")
        eur_per_t = _lme_today.get(mkey)
        unit_eur = float(row[_INVOICE_COL_PRICE])
        if not eur_per_t or unit_eur <= 0:
            continue
        metal_eur = float(kg_raw) * float(eur_per_t) / 1_000_000.0
        share = metal_eur / unit_eur * 100.0
        rest = unit_eur - metal_eur
        if share > 100.0:
            below_metal = True
        dec_rows.append([
            str(row[_INVOICE_COL_NAME]),
            metal_name,
            _nakup_num(float(kg_raw), 1),
            _nakup_num(metal_eur, 3),
            _nakup_num(share, 0) + " %",
            _nakup_num(rest, 3),
            _nakup_num(100.0 - share, 0) + " %",
        ])

    if dec_rows:
        st.markdown("#### Kov v ceně (prémie nad LME)")
        lme_bits = []
        for _lbl, _mkey in (("měď", "copper"), ("hliník", "aluminum")):
            v = _lme_today.get(_mkey)
            if v:
                lme_bits.append(f"{_lbl} {_nakup_num(v, 0)} €/t")
        date_str = _cz_day(_lme_date) if _lme_date else "?"
        st.caption(
            "Kolik z nákupní ceny je čistý kov podle LME a kolik zbytek (výroba + plasty + marže). "
            + (f"LME k {date_str}: " + " · ".join(lme_bits) + ". " if lme_bits else "")
            + "Kov u řádku se bere z „Zahrnout pohyb kovu“, jinak měď."
        )
        st.markdown(_nakup_fit_html([
            ("Kabel", "24%", ""),
            ("Kov", "12%", ""),
            ("kg/km", "12%", "num"),
            ("Kov €/j.", "13%", "num"),
            ("Podíl kovu", "13%", "num"),
            ("Zbytek €/j.", "13%", "num"),
            ("Zbytek", "13%", "num"),
        ], dec_rows), unsafe_allow_html=True)
        if below_metal:
            st.warning(
                "U některého řádku je kov podle LME dražší než nákupní cena — "
                "dodavatel účtuje míň než dnešní burza, nebo je špatně kg/km či měna."
            )

    st.markdown("#### Landed a prodej")
    other_sale = _COL_SALE_MARKUP if price_mode == "Marže" else _COL_SALE_MARGIN
    other_name = "Přirážka" if other_sale == _COL_SALE_MARKUP else "Marže"
    landed_rows = []
    other_rows = []
    for _, row in results_sales.iterrows():
        landed_rows.append([
            str(row[_INVOICE_COL_NAME]),
            _nakup_num(row[_COL_LANDED], 2),
            _kc(row[_COL_LANDED]),
            _nakup_num(row[_COL_UNIT_EUR], 3),
            _nakup_num(row[_COL_UNIT_CZK], 2),
            _nakup_num(float(row[_COL_SALE]) / float(eur_czk), 3),
            _nakup_num(row[_COL_SALE], 2),
        ])
        other_rows.append([
            str(row[_INVOICE_COL_NAME]),
            _nakup_num(float(row[other_sale]) / float(eur_czk), 3),
            _nakup_num(row[other_sale], 2),
        ])
    st.markdown(_nakup_fit_html([
        ("Kabel", "22%", ""),
        ("Landed €", "14%", "num"),
        ("Landed Kč", "16%", "num"),
        ("1 j. €", "12%", "num"),
        ("1 j. Kč", "12%", "num"),
        ("Prodej €", "12%", "num"),
        ("Prodej Kč", "12%", "num"),
    ], landed_rows), unsafe_allow_html=True)
    st.caption(f"Prodej je {price_mode} {format_num(margin_pct, 1)} %.")

    if price_mode == "Marže" and margin_pct >= 100.0:
        st.warning("Marže 100 % a více — prodej při marži není definovaný.")

    with st.expander("Marže z cílové prodejní ceny", expanded=False):
        st.caption(
            "Zadej cenu, za kterou chceš prodávat. Ukáže, jaká je z ní přirážka a marže "
            "proti landed ceně té položky."
        )
        target_options = list(range(len(results_sales)))
        target_i = st.selectbox(
            "Položka",
            target_options,
            format_func=lambda i: str(results_sales.iloc[i][_INVOICE_COL_NAME]),
            key="landed_target_row",
        )
        if not isinstance(target_i, int) or target_i not in target_options:
            target_i = 0
        landed_unit = float(results_sales.iloc[target_i][_COL_UNIT_CZK])
        target_sale = st.number_input(
            "Cílová prodejní cena (Kč / j.)",
            min_value=0.0,
            step=0.1,
            format="%.2f",
            key="landed_target_sale",
        )
        priced = _nakup_margin_from_sale(landed_unit, float(target_sale))
        if priced is None:
            st.caption(f"Landed je {_nakup_num(landed_unit, 2)} Kč/j. Zadej cílovou cenu nad nulu.")
        else:
            markup_pct, margin_back = priced
            back_a, back_b, back_c = st.columns(3)
            back_a.metric("Landed Kč/j.", f"{_nakup_num(landed_unit, 2)} Kč")
            back_b.metric("Přirážka", f"{_nakup_num(markup_pct, 1)} %")
            back_c.metric("Marže", f"{_nakup_num(margin_back, 1)} %")
            st.caption("Přirážka je (prodej − landed) / landed. Marže je (prodej − landed) / prodej.")
            if float(target_sale) <= landed_unit:
                st.warning("Cílová cena je na landed nebo pod ním. Prodával bys bez marže, nebo se ztrátou.")

    with st.expander("Rozpis dopravy, cla a druhého prodeje", expanded=False):
        st.markdown(_nakup_fit_html([
            ("Kabel", "40%", ""),
            (f"{other_name} €", "30%", "num"),
            (f"{other_name} Kč", "30%", "num"),
        ], other_rows), unsafe_allow_html=True)
        freight_rows = []
        duty_rows = []
        for _, row in results_sales.iterrows():
            freight_rows.append([
                str(row[_INVOICE_COL_NAME]),
                _nakup_num(float(row[_COL_SHARE]) * 100.0, 2) + " %",
                _nakup_num(row[_COL_FREIGHT_C], 2),
                _kc(row[_COL_FREIGHT_C]),
                _nakup_num(row[_COL_FREIGHT_I], 2),
                _kc(row[_COL_FREIGHT_I]),
                _nakup_num(row[_COL_DECL], 2),
                _kc(row[_COL_DECL]),
            ])
            duty_rows.append([
                str(row[_INVOICE_COL_NAME]),
                _nakup_num(row[_COL_DUTY_BASE], 2),
                _kc(row[_COL_DUTY_BASE]),
                _nakup_num(row[_INVOICE_COL_DUTY], 1) + " %",
                _nakup_num(row[_COL_DUTY_EUR], 2),
                _kc(row[_COL_DUTY_EUR]),
            ])
        st.markdown(_nakup_fit_html([
            ("Kabel", "18%", ""),
            ("Podíl", "8%", "num"),
            ("Proclení €", "12%", "num"),
            ("Proclení Kč", "14%", "num"),
            ("Po Česku €", "12%", "num"),
            ("Po Česku Kč", "14%", "num"),
            ("Deklarace €", "11%", "num"),
            ("Deklarace Kč", "11%", "num"),
        ], freight_rows), unsafe_allow_html=True)
        st.markdown(_nakup_fit_html([
            ("Kabel", "22%", ""),
            ("Základ cla €", "16%", "num"),
            ("Základ cla Kč", "18%", "num"),
            ("Clo %", "10%", "num"),
            ("Clo €", "16%", "num"),
            ("Clo Kč", "18%", "num"),
        ], duty_rows), unsafe_allow_html=True)

    def _money_metric(col, label: str, eur_value: float) -> None:
        col.metric(
            label,
            f"{_nakup_num(eur_value, 2)} €",
            delta=f"{_nakup_num(float(eur_value) * float(eur_czk), 0)} Kč",
            delta_color="off",
        )

    st.markdown("#### Souhrn")
    sum_a, sum_b, sum_c, sum_d = st.columns(4)
    sum_a.metric("Metráž / ks", _nakup_num(results_sales[_INVOICE_COL_QTY].sum(), 0))
    _money_metric(sum_b, "Zboží", float(results_sales[_COL_ROW_EUR].sum()))
    _money_metric(sum_c, "Do proclení", float(results_sales[_COL_FREIGHT_C].sum()))
    _money_metric(sum_d, "Po Česku", float(results_sales[_COL_FREIGHT_I].sum()))
    sum_e, sum_f, sum_g, sum_h = st.columns(4)
    _money_metric(sum_e, "Clo", float(results_sales[_COL_DUTY_EUR].sum()))
    _money_metric(sum_f, "Deklarace", float(results_sales[_COL_DECL].sum()))
    _money_metric(sum_g, "Landed", float(results_sales[_COL_LANDED].sum()))
    qty_sum = float(results_sales[_INVOICE_COL_QTY].sum())
    sum_h.metric(
        "Průměr landed / j.",
        f"{_nakup_num(float(results_sales[_COL_LANDED].sum()) / qty_sum, 3)} €",
        delta=f"{_nakup_num(float(results_sales[_COL_LANDED].sum()) * float(eur_czk) / qty_sum, 2)} Kč",
        delta_color="off",
        help="Vážený průměr přes všechny řádky faktury. U mixu metrů a kusů sleduj cenu v tabulce po položkách.",
    )

    with st.expander("Co udělá pohyb kurzu", expanded=False):
        st.caption(
            "Ceny v nabídce zůstanou. Pohybuje se jen kurz a s ním landed v korunách. "
            "Položka v korunách se nemění. Euro jede s EUR/CZK, dolar s USD/CZK."
        )
        deal_ccys = {str(freight_ccy), str(inland_ccy)}
        if _INVOICE_COL_CCY in invoice.columns:
            deal_ccys.update(str(value) for value in invoice[_INVOICE_COL_CCY].tolist())
        base_czk = _nakup_landed_czk(
            invoice, entry_ccy, freight_customs_eur, str(freight_ccy),
            inland_eur, str(inland_ccy), customs_czk, float(eur_czk), float(usd_czk),
            zero_duty, count_customs, count_inland,
        )

        def _fx_rows(label: str, shocked_eur: float, shocked_usd: float) -> list[str] | None:
            if base_czk is None:
                return None
            moved = _nakup_landed_czk(
                invoice, entry_ccy, freight_customs_eur, str(freight_ccy),
                inland_eur, str(inland_ccy), customs_czk, shocked_eur, shocked_usd,
                zero_duty, count_customs, count_inland,
            )
            if moved is None:
                return None
            diff = moved - base_czk
            sign = "+" if diff > 0 else ""
            return [label, _nakup_num(moved, 0) + " Kč", f"{sign}{_nakup_num(diff, 0)} Kč"]

        fx_rows: list[list[str]] = []
        for pct in (-3, -1, 1, 3):
            row = _fx_rows(f"EUR/CZK {pct:+d} %", float(eur_czk) * (1.0 + pct / 100.0), float(usd_czk))
            if row:
                fx_rows.append(row)
        if "USD" in deal_ccys and usd_czk:
            for pct in (-3, -1, 1, 3):
                row = _fx_rows(
                    f"USD/CZK {pct:+d} %",
                    float(eur_czk),
                    float(usd_czk) * (1.0 + pct / 100.0),
                )
                if row:
                    fx_rows.append(row)
        elif "USD" not in deal_ccys:
            st.caption("Dolar v téhle nabídce není, USD/CZK s ní nepohne.")
        if fx_rows:
            st.markdown(_nakup_fit_html([
                ("Pohyb kurzu", "40%", ""),
                ("Landed Kč", "30%", "num"),
                ("Rozdíl", "30%", "num"),
            ], fx_rows), unsafe_allow_html=True)
        else:
            st.info("Pohyb kurzu teď nejde dopočítat.")

    st.download_button(
        "⬇️ Stáhnout Excel",
        data=excel_bytes,
        file_name=f"pbcable_nakup_{now_prague().strftime('%Y-%m-%d')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="landed_excel_download",
        help="Žluté buňky se přepisují. Clo, landed a prodej se dopočítají vzorci.",
    )
    excel_note = (
        "V Excelu přepište žluté buňky. Vlevo je cena nákup a landed, clo je sbalené vpravo. "
        "Doprava do proclení mění clo, dovoz po Česku jen landed cenu. "
        "Způsob Přirážka nebo Marže přepne sloupec Prodej."
    )
    if include_metal:
        excel_note += " Podíl kovu a volba měď nebo hliník přepíšou novou nákupní cenu."
    st.caption(excel_note)

    with st.expander("Přednákupní kontrola — než potvrdíš objednávku", expanded=False):
        st.caption("Rychlý checklist, ať na nic nezapomeneš. Odškrtnutí se drží jen v prohlížeči.")
        _checklist = [
            ("chk_validity", "Platnost nabídky ještě běží"),
            ("chk_moq", "Minimální odběr (MOQ) splněn"),
            ("chk_lead", "Dodací lhůta sedí na náš termín"),
            ("chk_drum", "Kabel se vejde na buben(y)"),
            ("chk_pay", "Platební podmínky OK (záloha / splatnost)"),
            ("chk_incoterm", "Incoterm — jasné, kdo platí dopravu, clo a pojištění"),
            ("chk_ccy", "Měna a kurz ověřené"),
            ("chk_cert", "Certifikáty / schválení (pokud je třeba)"),
        ]
        done = 0
        col_l, col_r = st.columns(2)
        for i, (ckey, clabel) in enumerate(_checklist):
            target = col_l if i % 2 == 0 else col_r
            if target.checkbox(clabel, key=ckey):
                done += 1
        total = len(_checklist)
        if done == total:
            st.success(f"Hotovo — {done}/{total}. Můžeš objednat.")
        elif done == 0:
            st.info(f"Zatím nic neodškrtnuto (0/{total}).")
        else:
            st.warning(f"Odškrtnuto {done}/{total}. Zbývá dořešit zbytek.")

    with st.expander("Paměť posledních nákupů", expanded=False):
        st.caption(
            "Uloží se do prohlížeče na tomhle počítači, nejvýš 8 výpočtů. "
            "Na jiném zařízení to neuvidíš. Na disk ani na GitHub to nejde."
        )
        memory_note = st.text_input(
            "Poznámka (dodavatel)",
            key="nakup_memory_note",
            placeholder="třeba Helukabel, nabídka 24.11.",
        )
        if st.button("Uložit tento nákup", key="nakup_memory_save"):
            snap_rows = []
            for pos, (_, row) in enumerate(results_sales.iterrows()):
                ccy = entry_ccy
                if _INVOICE_COL_CCY in invoice.columns and pos < len(invoice):
                    raw_ccy = str(invoice.iloc[pos].get(_INVOICE_COL_CCY, entry_ccy))
                    if raw_ccy in _LANDED_CCYS:
                        ccy = raw_ccy
                price = float(invoice.iloc[pos][_INVOICE_COL_PRICE]) if pos < len(invoice) else 0.0
                kg_value = None
                if _COL_KG in invoice.columns and pos < len(invoice):
                    kg_raw = pd.to_numeric(pd.Series([invoice.iloc[pos].get(_COL_KG)]), errors="coerce").iloc[0]
                    if pd.notna(kg_raw) and float(kg_raw) > 0:
                        kg_value = round(float(kg_raw), 2)
                snap_rows.append({
                    "name": str(row[_INVOICE_COL_NAME]),
                    "qty": float(row[_INVOICE_COL_QTY]),
                    "ccy": ccy,
                    "price": round(price, 4),
                    "hs": str(row[_INVOICE_COL_HS]),
                    "duty": float(row[_INVOICE_COL_DUTY]),
                    "landed_czk": round(float(row[_COL_UNIT_CZK]), 2),
                    "kg": kg_value,
                })
            snap = {
                "at": now_prague().strftime("%d.%m.%Y %H:%M"),
                "note": str(memory_note or "").strip()[:80],
                "origin": origin,
                "incoterm": incoterm,
                "atr": bool(is_atr_turkey),
                "entry_ccy": entry_ccy,
                "freight": round(float(freight_customs_eur), 2),
                "freight_ccy": str(freight_ccy),
                "inland": round(float(inland_eur), 2),
                "inland_ccy": str(inland_ccy),
                "customs_czk": round(float(customs_czk), 2),
                "landed_czk": round(float(results_sales[_COL_LANDED].sum()) * float(eur_czk), 2),
                "rows": snap_rows,
            }
            _nakup_memory_save([snap] + _nakup_memory_rows())
            st.success("Uloženo do prohlížeče.")
        memory = _nakup_memory_rows()
        if not memory:
            st.caption("Zatím nic uloženého.")
        else:
            memory_rows = []
            for item in memory:
                names = ", ".join(
                    str(row.get("name") or "")
                    for row in (item.get("rows") or [])
                    if str(row.get("name") or "").strip()
                )
                memory_rows.append([
                    str(item.get("at") or "—"),
                    str(item.get("note") or "—"),
                    _nakup_num(item.get("landed_czk"), 0) + " Kč",
                    names or "—",
                ])
            st.markdown(_nakup_fit_html([
                ("Kdy", "18%", ""),
                ("Poznámka", "22%", ""),
                ("Landed", "18%", "num"),
                ("Položky", "42%", ""),
            ], memory_rows), unsafe_allow_html=True)
            c_pick, c_load = st.columns([3, 1.2])
            with c_pick:
                pick_idx = st.selectbox(
                    "Načíst uložený nákup do faktury",
                    options=list(range(len(memory))),
                    format_func=lambda idx: (
                        f"{memory[idx].get('at', '—')} · "
                        f"{memory[idx].get('note') or 'bez poznámky'} · "
                        f"{_nakup_num(memory[idx].get('landed_czk'), 0)} Kč"
                    ),
                    key="nakup_memory_pick",
                )
            with c_load:
                st.markdown("<div style='height:1.65rem;'></div>", unsafe_allow_html=True)
                if st.button("Načíst do faktury", key="nakup_memory_load", use_container_width=True):
                    st.session_state["_nakup_pending_restore"] = memory[int(pick_idx)]
                    st.rerun()
            compare_rows = []
            for _, row in results_sales.iterrows():
                found, prev = _nakup_memory_match(
                    str(row[_INVOICE_COL_NAME]),
                    memory,
                    skip_close_to=float(row[_COL_UNIT_CZK]),
                )
                if not found or not prev or prev.get("landed_czk") in (None, 0):
                    continue
                now_unit = float(row[_COL_UNIT_CZK])
                then_unit = float(prev["landed_czk"])
                gap = (now_unit / then_unit - 1.0) * 100.0 if then_unit else None
                compare_rows.append([
                    str(row[_INVOICE_COL_NAME]),
                    _nakup_num(now_unit, 2) + " Kč",
                    _nakup_num(then_unit, 2) + " Kč",
                    _signed_pct(gap),
                    str(found.get("at") or "—"),
                ])
            if compare_rows:
                st.markdown("**Stejný kabel minule**")
                st.markdown(_nakup_fit_html([
                    ("Kabel", "28%", ""),
                    ("Teď Kč/j.", "18%", "num"),
                    ("Minule Kč/j.", "18%", "num"),
                    ("Rozdíl", "16%", "num"),
                    ("Uloženo", "20%", ""),
                ], compare_rows), unsafe_allow_html=True)
            else:
                st.caption("U uložených nákupů není kabel se stejným názvem.")
            if st.checkbox("Chci smazat uložené nákupy", key="nakup_memory_arm"):
                if st.button("Smazat uložené", key="nakup_memory_clear"):
                    _nakup_memory_save([])
                    st.info("Uložené nákupy jsou pryč.")

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)

def _render_offer_scorecard() -> None:
    """Víc nabídek vedle sebe. Vítěz a procentní rozdíl přepočtené na koruny."""
    cnb = fetch_cnb_rates()
    eur_czk = _get_eur_czk_rate(cnb)
    usd_czk = float(((cnb or {}).get("USD") or {}).get("rate") or 0)
    st.markdown("#### Srovnání nabídek vedle sebe")
    if not eur_czk or eur_czk <= 0:
        st.info("Kurz ČNB není k dispozici, nemůžu přepočítat nabídky na koruny.")
        return
    st.caption(
        "Zadej landed cenu a měnu u každé nabídky. Přepočet kurzem ČNB (€ "
        + format_num(eur_czk, 3) + " Kč"
        + (f", $ {format_num(usd_czk, 3)} Kč" if usd_czk else "")
        + "). Vítěz je nejlevnější v korunách."
    )
    if not isinstance(st.session_state.get("offer_scorecard_data"), pd.DataFrame):
        st.session_state["offer_scorecard_data"] = pd.DataFrame([
            {"Nabídka": "Dodavatel A", "Landed cena": 0.0, "Měna": "EUR",
             "Dodání (dny)": 0, "MOQ": "", "Platnost do": ""},
            {"Nabídka": "Dodavatel B", "Landed cena": 0.0, "Měna": "USD",
             "Dodání (dny)": 0, "MOQ": "", "Platnost do": ""},
        ])
    if (
        "offer_scorecard_editor" not in st.session_state
        and isinstance(st.session_state.get("offer_scorecard_live"), pd.DataFrame)
        and not st.session_state["offer_scorecard_live"].empty
    ):
        st.session_state["offer_scorecard_data"] = st.session_state["offer_scorecard_live"].copy().reset_index(drop=True)
    edited = st.data_editor(
        st.session_state["offer_scorecard_data"],
        key="offer_scorecard_editor",
        num_rows="dynamic",
        use_container_width=True,
        hide_index=True,
        column_config={
            "Nabídka": st.column_config.TextColumn("Nabídka", width="medium"),
            "Landed cena": st.column_config.NumberColumn("Landed cena", min_value=0.0, format="%.2f", default=0.0),
            "Měna": st.column_config.SelectboxColumn("Měna", options=list(_LANDED_CCYS), width="small", default="EUR"),
            "Dodání (dny)": st.column_config.NumberColumn("Dodání (dny)", min_value=0, step=1, default=0),
            "MOQ": st.column_config.TextColumn("MOQ", width="small"),
            "Platnost do": st.column_config.TextColumn("Platnost do", width="small"),
        },
    )
    st.session_state["offer_scorecard_live"] = edited.copy()

    rows = []
    for _, r in edited.iterrows():
        val = pd.to_numeric(pd.Series([r.get("Landed cena")]), errors="coerce").iloc[0]
        if pd.isna(val) or float(val) <= 0:
            continue
        ccy = str(r.get("Měna") or "EUR")
        if ccy not in _LANDED_CCYS:
            ccy = "EUR"
        if ccy == "CZK":
            czk = float(val)
        elif ccy == "USD":
            if not usd_czk:
                continue
            czk = float(val) * usd_czk
        else:
            czk = float(val) * eur_czk
        lead_raw = pd.to_numeric(pd.Series([r.get("Dodání (dny)")]), errors="coerce").iloc[0]
        rows.append({
            "name": str(r.get("Nabídka") or "—"),
            "czk": czk,
            "ccy": ccy,
            "val": float(val),
            "lead": lead_raw,
            "moq": str(r.get("MOQ") or ""),
            "valid": str(r.get("Platnost do") or ""),
        })
    if len(rows) < 2:
        st.caption("Zadej aspoň dvě nabídky s cenou, ať je co porovnat.")
        return

    best = min(rows, key=lambda x: x["czk"])
    worst = max(rows, key=lambda x: x["czk"])
    out_rows = []
    for r in rows:
        gap = (r["czk"] / best["czk"] - 1.0) * 100.0
        gap_str = "— vítěz" if r is best else f"+{format_num(gap, 2)} %"
        lead_str = f"{int(r['lead'])} d" if pd.notna(r["lead"]) and float(r["lead"]) > 0 else "—"
        out_rows.append([
            r["name"],
            f"{_nakup_num(r['val'], 2)} {_LANDED_CCY_MARK[r['ccy']]}",
            _nakup_num(r["czk"], 0) + " Kč",
            gap_str,
            lead_str,
            r["moq"] or "—",
            r["valid"] or "—",
        ])
    st.markdown(_nakup_fit_html([
        ("Nabídka", "20%", ""),
        ("Landed", "16%", "num"),
        ("Landed Kč", "16%", "num"),
        ("Rozdíl", "12%", "num"),
        ("Dodání", "10%", "num"),
        ("MOQ", "13%", ""),
        ("Platnost", "13%", ""),
    ], out_rows), unsafe_allow_html=True)
    saving = worst["czk"] - best["czk"]
    if saving > 0:
        st.success(
            f"Nejlevnější: {best['name']} — {_nakup_num(best['czk'], 0)} Kč. "
            f"Proti nejdražší ušetříš {_nakup_num(saving, 0)} Kč."
        )
    else:
        st.success(f"Nejlevnější: {best['name']} — {_nakup_num(best['czk'], 0)} Kč.")


def render_offer_compare() -> None:
    """Víc nabídek vedle sebe nebo pohyb kovu mezi dvěma dny. Do faktury se to neplete."""
    section_header("🤝", "Porovnání nabídek")
    st.caption(
        "Srovnej víc nabídek vedle sebe (vítěz v Kč), nebo porovnej cenu kovu mezi dvěma dny."
    )
    _render_offer_scorecard()
    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("#### Tehdy vs dnes (pohyb kovu)")
    st.caption("Napíšeš dvě ceny a Excel rozdělí rozdíl na kov, kurz a ostatní.")
    _render_metal_date_compare(embedded=False)




# GPS: Link4Future (IMEI) i Jagich (číslo kontejneru). Seznam spravuje UI.
_LINK4FUTURE_API = "https://iot.link4future.com/prod-api/unLoginTrackContainer"
_LINK4FUTURE_TTL = 900
_JAGICH_API_URLS = (
    "https://super.jagich.com/api/Track/index",
    "http://super.jagich.com/api/Track/index",
)
_GPS_TRACKERS_PATH = Path(__file__).resolve().parent / "gps_trackers.json"
_GPS_SESSION_KEY = "gps_trackers"
_GPS_HYDRATED_KEY = "gps_trackers_hydrated"
_GPS_HYDRATE_AT_KEY = "gps_hydrated_at"
_GPS_HYDRATE_TTL = 30
_GPS_LS_KEY = "pbcable_gps_trackers_v3"
_GPS_LS_KEY_LEGACY = "pbcable_gps_trackers_v2"
_GPS_GH_REPO_DEFAULT = "Glock17G5/nakupni-dashboard"
_GPS_GH_BRANCH = "main"
_GPS_GH_FILE = "gps_trackers.json"
_GPS_GH_SHA_KEY = "gps_github_sha"
_GPS_SYNC_ERR_KEY = "gps_sync_error"
_LIVE_TRAIL_COLORS = ("#38BDF8", "#F59E0B", "#10B981", "#E07A5F", "#A78BFA", "#F472B6")
_ISO_CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{6,7}$")
_JAGICH_PORT_CS = {
    "西安": "Xi'an",
    "布拉格": "Praha",
    "马拉舍维奇": "Małaszewicze",
    "阿拉山口": "Alashankou",
    "霍尔果斯": "Khorgos",
    "成都": "Čcheng-tu",
    "重庆": "Čchung-čching",
    "郑州": "Čeng-čou",
    "武汉": "Wu-chan",
    "苏州": "Su-čou",
}


def _parse_link4future_imei(text: str) -> str | None:
    """IMEI z veřejného odkazu (?devNo= / containerNo=) nebo holé číslo."""
    raw = (text or "").strip()
    m = re.search(r"(?:devNo|containerNo)=(\d{10,20})", raw, re.I)
    if m:
        return m.group(1)
    m = re.fullmatch(r"\d{10,20}", raw)
    return m.group(0) if m else None


def _parse_jagich_container(text: str) -> str | None:
    """Číslo kontejneru z Jagich odkazu (?val=) nebo ISO kód (HNKU6426761)."""
    raw = (text or "").strip()
    if not raw:
        return None
    m = re.search(r"(?:[?&#]val=)([A-Za-z]{4}\d{6,7})", raw, re.I)
    if m:
        return m.group(1).upper()
    if "jagich.com" in raw.lower():
        m = re.search(r"([A-Za-z]{4}\d{6,7})", raw)
        if m:
            return m.group(1).upper()
    compact = re.sub(r"[\s-]", "", raw).upper()
    if _ISO_CONTAINER_RE.fullmatch(compact):
        return compact
    return None


def _parse_gps_input(text: str) -> tuple[str, str] | None:
    """Z odkazu nebo kódu vrátí (provider, device_id)."""
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if "jagich.com" in low or re.search(r"[?&#]val=", low):
        cntr = _parse_jagich_container(raw)
        if cntr:
            return ("jagich", cntr)
    imei = _parse_link4future_imei(raw)
    if imei:
        return ("link4future", imei)
    if "link4future" in low:
        return None
    cntr = _parse_jagich_container(raw)
    if cntr:
        return ("jagich", cntr)
    return None


def _gps_row_key(row: dict) -> str:
    provider = str(row.get("provider") or "link4future")
    return f"{provider}:{row.get('imei') or ''}"


def _normalize_gps_arrived(raw) -> str:
    """Datum příjezdu jako YYYY-MM-DD, nebo prázdný řetězec."""
    dt = _parse_gps_date(raw)
    return dt.strftime("%Y-%m-%d") if dt else ""


def _parse_gps_date(raw) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt, n in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
        ("%d.%m.%Y %H:%M:%S", 19),
        ("%d.%m.%Y %H:%M", 16),
        ("%d.%m.%Y", 10),
    ):
        try:
            return datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def _gps_is_arrived(row: dict) -> bool:
    return bool(_normalize_gps_arrived(row.get("arrived")))


def _days_cs(n: int) -> str:
    if n == 1:
        return "1 den"
    if 2 <= (n % 10) <= 4 and not 12 <= (n % 100) <= 14:
        return f"{n} dny"
    return f"{n} dní"


def _gps_transit_days(row: dict, *, strict_signal: bool = False) -> int | None:
    """
    Kalendářní dny expedice → příjezd. Bez data vrací None.
    strict_signal=True bere jen skutečný 1. GPS signál (vyhne se zkreslení, když se tracker přidal až v půlce cesty).
    """
    raw_start = row.get("first_signal") if strict_signal else (row.get("first_signal") or row.get("added"))
    start = _parse_gps_date(raw_start)
    end = _parse_gps_date(row.get("arrived"))
    if start is None or end is None:
        return None
    return max((end.date() - start.date()).days, 0)


def _gps_share_url(provider: str, device: str) -> str:
    if provider == "jagich":
        return f"http://gps.jagich.com/yz-en/#/Main?val={device}"
    return f"https://iot.link4future.com/unLoginHistoryTrack?devNo={device}"


def _jagich_port_label(name: str) -> str:
    raw = str(name or "").strip()
    return _JAGICH_PORT_CS.get(raw, raw)


def _normalize_gps_tracker(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    raw_id = str(item.get("imei") or item.get("url") or item.get("devNo") or "")
    provider = str(item.get("provider") or "").strip().lower()
    device = None
    if provider == "jagich":
        device = _parse_jagich_container(raw_id) or _parse_jagich_container(
            str(item.get("container") or "")
        )
    elif provider == "link4future":
        device = _parse_link4future_imei(raw_id)
    else:
        parsed = _parse_gps_input(raw_id)
        if parsed:
            provider, device = parsed
        else:
            device = _parse_link4future_imei(raw_id)
            provider = "link4future" if device else ""
    if not device or provider not in ("link4future", "jagich"):
        return None
    container = str(item.get("container") or item.get("label") or item.get("name") or "").strip()
    description = str(item.get("description") or item.get("popis") or "").strip()
    added = str(item.get("added") or "").strip()
    first_signal = str(item.get("first_signal") or "").strip()
    arrived = _normalize_gps_arrived(item.get("arrived") or item.get("arrived_at") or "")
    updated = str(item.get("updated") or "").strip()
    return {
        "provider": provider,
        "imei": device,
        "container": container or device,
        "description": description,
        "added": added,
        "first_signal": first_signal,
        "arrived": arrived,
        "updated": updated,
    }


def _touch_gps_row(row: dict) -> None:
    row["updated"] = now_prague().strftime("%Y-%m-%d %H:%M:%S")


def _gps_provider_label(provider: str) -> str:
    return "Jagich" if provider == "jagich" else "Link4Future"


def _gps_row_ts(row: dict) -> datetime | None:
    return _parse_gps_date((row or {}).get("updated"))


def _gps_merge_row(base: dict, extra: dict) -> dict:
    """Sloučí dva záznamy stejného trackeru. Novější `updated` vyhraje; příjezd ze starší kopie se nesmaže omylem."""
    out = dict(base)
    extra = extra or {}
    fs = (extra.get("first_signal") or "").strip()
    old = (out.get("first_signal") or "").strip()
    if fs and (not old or fs < old):
        out["first_signal"] = fs
    if extra.get("added") and not out.get("added"):
        out["added"] = extra["added"]
    bu = _gps_row_ts(out)
    eu = _gps_row_ts(extra)
    extra_newer = bool(eu and (bu is None or eu > bu))
    if extra_newer:
        if extra.get("container"):
            out["container"] = extra["container"]
        if extra.get("description") is not None:
            out["description"] = extra.get("description") or ""
        out["arrived"] = _normalize_gps_arrived(extra.get("arrived"))
        if extra.get("added"):
            out["added"] = extra["added"]
        out["updated"] = extra.get("updated") or out.get("updated") or ""
        if extra.get("provider"):
            out["provider"] = extra["provider"]
        if extra.get("imei"):
            out["imei"] = extra["imei"]
    elif bu is None and eu is None:
        if extra.get("description") and not out.get("description"):
            out["description"] = extra["description"]
        extra_name = str(extra.get("container") or "").strip()
        if extra_name and extra_name != str(extra.get("imei") or ""):
            if not out.get("container") or out["container"] == out.get("imei"):
                out["container"] = extra_name
        if _gps_is_arrived(extra) and not _gps_is_arrived(out):
            out["arrived"] = extra["arrived"]
    return out


def _merge_gps_lists(*lists) -> list[dict]:
    merged: dict[str, dict] = {}
    for lst in lists:
        for item in lst or []:
            row = _normalize_gps_tracker(item) if isinstance(item, dict) else None
            if row is None:
                continue
            key = _gps_row_key(row)
            if not key or key.endswith(":"):
                continue
            if key not in merged:
                merged[key] = dict(row)
            else:
                merged[key] = _gps_merge_row(merged[key], row)
    return list(merged.values())


def _gps_list_signature(items: list[dict]) -> str:
    rows = []
    for row in _normalize_gps_list(items):
        rows.append((
            _gps_row_key(row),
            str(row.get("container") or ""),
            str(row.get("description") or ""),
            str(row.get("first_signal") or ""),
            str(row.get("arrived") or ""),
        ))
    rows.sort()
    return json.dumps(rows, ensure_ascii=False)


def _normalize_gps_list(items) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    if not isinstance(items, list):
        return out
    for item in items:
        row = _normalize_gps_tracker(item)
        if row is None:
            continue
        key = _gps_row_key(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _read_gps_trackers_file() -> list[dict]:
    try:
        raw = json.loads(_GPS_TRACKERS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    return _normalize_gps_list(raw)


def _gps_local_storage():
    try:
        from streamlit_local_storage import LocalStorage
        return LocalStorage()
    except Exception:
        return None


def _parse_gps_ls_value(raw) -> list[dict] | None:
    """None = v úložišti nic / ještě nenačteno. Prázdný seznam je platný (uživatel smazal vše)."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return _normalize_gps_list(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            return None
        if isinstance(parsed, list):
            return _normalize_gps_list(parsed)
    return None


def _read_gps_trackers_ls() -> list[dict] | None:
    ls = _gps_local_storage()
    if ls is None:
        return None
    items = None
    try:
        items = _parse_gps_ls_value(ls.getItem(_GPS_LS_KEY))
    except Exception:
        items = None
    if items is None:
        try:
            items = _parse_gps_ls_value(ls.getItem(_GPS_LS_KEY_LEGACY))
        except Exception:
            items = None
    return items


def _gps_secret_str(*names: str) -> str | None:
    for name in names:
        try:
            val = st.secrets[name]
        except Exception:
            continue
        if val is None:
            continue
        text = str(val).strip()
        if text:
            return text
    try:
        nested = st.secrets["github"]
        token = nested["token"] if nested is not None else None
        text = str(token or "").strip()
        if text:
            return text
    except Exception:
        pass
    return None


def _gps_github_token() -> str | None:
    return _gps_secret_str("GPS_GITHUB_TOKEN", "GITHUB_TOKEN")


def _gps_github_repo() -> str:
    return _gps_secret_str("GPS_GITHUB_REPO") or _GPS_GH_REPO_DEFAULT


def _gps_github_headers(*, with_auth: bool) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pbcable-dashboard",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _gps_github_token()
    if with_auth and token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _gps_github_contents_url() -> str:
    repo = _gps_github_repo()
    return f"https://api.github.com/repos/{repo}/contents/{_GPS_GH_FILE}"


def _gps_github_read_sha() -> tuple[str, int]:
    """Vrátí (sha, HTTP kód). 0 = síťová chyba."""
    try:
        r = requests.get(
            f"{_gps_github_contents_url()}?ref={_GPS_GH_BRANCH}",
            headers=_gps_github_headers(with_auth=True),
            timeout=25,
        )
    except Exception:
        return "", 0
    if r.status_code != 200:
        return "", r.status_code
    sha = str((r.json() or {}).get("sha") or "")
    if sha:
        st.session_state[_GPS_GH_SHA_KEY] = sha
    return sha, 200


def _fetch_gps_trackers_github() -> list[dict] | None:
    """Aktuální seznam z GitHubu (sdílený napříč telefony i PC). None = nepodařilo se."""
    repo = _gps_github_repo()
    token = _gps_github_token()
    try:
        if token:
            url = f"{_gps_github_contents_url()}?ref={_GPS_GH_BRANCH}"
            r = requests.get(url, headers=_gps_github_headers(with_auth=True), timeout=25)
            r.raise_for_status()
            payload = r.json()
            sha = str(payload.get("sha") or "")
            if sha:
                st.session_state[_GPS_GH_SHA_KEY] = sha
            raw = base64.b64decode(
                str(payload.get("content") or "").replace("\n", "")
            ).decode("utf-8")
            parsed = json.loads(raw)
        else:
            url = (
                f"https://raw.githubusercontent.com/{repo}/{_GPS_GH_BRANCH}/"
                f"{_GPS_GH_FILE}?t={int(time.time())}"
            )
            r = requests.get(
                url,
                headers={"User-Agent": "pbcable-dashboard", "Cache-Control": "no-cache"},
                timeout=25,
            )
            r.raise_for_status()
            parsed = r.json()
    except Exception:
        return None
    if not isinstance(parsed, list):
        return None
    return _normalize_gps_list(parsed)


def _push_gps_trackers_github(text: str) -> str | None:
    """Zapíše seznam na GitHub. None = ok, jinak kód chyby."""
    token = _gps_github_token()
    if not token:
        return "missing_token"
    sha, get_status = _gps_github_read_sha()
    if get_status in (401, 403):
        return "forbidden"
    if get_status == 404:
        return "not_found"
    payload = text if text.endswith("\n") else text + "\n"
    body = {
        "message": "Aktualizace GPS kontejnerů",
        "content": base64.b64encode(payload.encode("utf-8")).decode("ascii"),
        "branch": _GPS_GH_BRANCH,
    }
    if sha:
        body["sha"] = sha
    try:
        r = requests.put(
            _gps_github_contents_url(),
            headers=_gps_github_headers(with_auth=True),
            json=body,
            timeout=25,
        )
        if r.status_code in (409, 422):
            sha, _ = _gps_github_read_sha()
            if sha:
                body["sha"] = sha
            r = requests.put(
                _gps_github_contents_url(),
                headers=_gps_github_headers(with_auth=True),
                json=body,
                timeout=25,
            )
        if r.status_code in (401, 403):
            return "forbidden"
        if r.status_code == 404:
            return "not_found"
        r.raise_for_status()
        new_sha = str((r.json() or {}).get("content", {}).get("sha") or "")
        if new_sha:
            st.session_state[_GPS_GH_SHA_KEY] = new_sha
    except Exception:
        return "push_failed"
    return None


def _gps_sync_error_text(code: str | None) -> str | None:
    if not code:
        return None
    if code == "missing_token":
        return t(
            "Na GitHub se to neuložilo: v Streamlit Cloud chybí secret GITHUB_TOKEN "
            "(Settings → Secrets u appky, ne v nastavení GitHubu). Po uložení dejte Reboot."
        )
    if code == "forbidden":
        return t(
            "GitHub token nemá právo zápisu. U tokenu pbcable-gps nastavte repository "
            "nakupni-dashboard a oprávnění Contents: Read and write, token vložte do Streamlit Secrets, Reboot."
        )
    if code == "not_found":
        return t("GitHub nenašel repo Glock17G5/nakupni-dashboard nebo soubor gps_trackers.json.")
    return t("Zápis na GitHub selhal. Zkontrolujte GITHUB_TOKEN ve Streamlit Secrets a dejte Reboot.")


def _hydrate_gps_trackers(*, force: bool = False) -> None:
    """Spojí GitHub + soubor + prohlížeč. Dorazilo z PC se nenechá přepsat starší kopií."""
    now = time.time()
    last = float(st.session_state.get(_GPS_HYDRATE_AT_KEY) or 0)
    if (
        not force
        and st.session_state.get(_GPS_HYDRATED_KEY)
        and (now - last) < _GPS_HYDRATE_TTL
    ):
        return
    gh = _fetch_gps_trackers_github()
    file_rows = _read_gps_trackers_file()
    ls_rows = _read_gps_trackers_ls()
    session_rows = None
    if st.session_state.get(_GPS_HYDRATED_KEY):
        raw_session = st.session_state.get(_GPS_SESSION_KEY)
        if isinstance(raw_session, list):
            session_rows = raw_session
    sources: list[list[dict]] = []
    if gh is not None:
        sources.append(gh)
    if file_rows:
        sources.append(file_rows)
    if ls_rows:
        sources.append(ls_rows)
    if session_rows:
        sources.append(session_rows)
    items = _merge_gps_lists(*sources) if sources else []
    st.session_state[_GPS_SESSION_KEY] = items
    st.session_state[_GPS_HYDRATED_KEY] = True
    st.session_state[_GPS_HYDRATE_AT_KEY] = now
    if (
        gh is not None
        and _gps_github_token()
        and _gps_list_signature(items) != _gps_list_signature(gh)
    ):
        _save_gps_trackers(items, pause=False)


def _gps_trackers() -> list[dict]:
    _hydrate_gps_trackers()
    rows = st.session_state.get(_GPS_SESSION_KEY) or []
    return list(rows) if isinstance(rows, list) else []


def _save_gps_trackers(items: list[dict], *, pause: bool = True) -> str | None:
    """Uloží seznam: GitHub (sdílené) + relace + prohlížeč. Vrací kód chyby GitHubu."""
    items = _normalize_gps_list(items)
    st.session_state[_GPS_SESSION_KEY] = items
    st.session_state[_GPS_HYDRATED_KEY] = True
    text = json.dumps(items, ensure_ascii=False, indent=2)
    err = _push_gps_trackers_github(text)
    st.session_state[_GPS_SYNC_ERR_KEY] = err
    try:
        _GPS_TRACKERS_PATH.write_text(text + "\n", encoding="utf-8")
    except Exception:
        pass
    ls = _gps_local_storage()
    if ls is not None:
        try:
            ls.setItem(_GPS_LS_KEY, text)
            if pause:
                time.sleep(0.4)
        except Exception:
            pass
    return err


def _add_gps_tracker(container: str, description: str, url_or_imei: str) -> str | None:
    """Přidá zásilku. Vrací chybovou hlášku, nebo None při úspěchu."""
    parsed = _parse_gps_input(url_or_imei)
    if not parsed:
        return t("Vložte odkaz GPS (Link4Future ?devNo= nebo Jagich ?val= / číslo kontejneru).")
    provider, device = parsed
    name = (container or "").strip()
    if not name:
        got = _fetch_gps_track(provider, device)
        name = str((got or {}).get("label") or "").strip() or device
    rows = _gps_trackers()
    now = now_prague().strftime("%d.%m.%Y")
    new_key = f"{provider}:{device}"
    for row in rows:
        if _gps_row_key(row) == new_key:
            row["container"] = name
            row["description"] = (description or "").strip()
            _touch_gps_row(row)
            err = _save_gps_trackers(rows)
            return _gps_sync_error_text(err)
    rows.append({
        "provider": provider,
        "imei": device,
        "container": name,
        "description": (description or "").strip(),
        "added": now,
        "first_signal": "",
        "arrived": "",
        "updated": now_prague().strftime("%Y-%m-%d %H:%M:%S"),
    })
    err = _save_gps_trackers(rows)
    return _gps_sync_error_text(err)


def _delete_gps_tracker(key: str) -> str | None:
    err = _save_gps_trackers([row for row in _gps_trackers() if _gps_row_key(row) != key])
    return _gps_sync_error_text(err)


def _gps_close_row_dialogs() -> None:
    st.session_state["gps_edit_key"] = None
    st.session_state["gps_arrive_key"] = None
    st.session_state["gps_delete_key"] = None


def _render_gps_delete_form(row_key: str, container: str) -> None:
    """Smazání jen po zadání APP_KEY."""
    with st.form(f"del_gps_form_{row_key}"):
        st.warning(t("Smazat {name}? Zmizí z mapy i z archivu.").format(name=container))
        pw = st.text_input(
            t("Heslo k dashboardu"),
            type="password",
            key=f"gps_del_pw_{row_key}",
        )
        ok_col, cancel_col, _sp = st.columns([1, 1, 3])
        with ok_col:
            confirmed = st.form_submit_button(t("Opravdu smazat"), type="primary")
        with cancel_col:
            cancelled = st.form_submit_button(t("Zrušit"))
    if cancelled:
        st.session_state["gps_delete_key"] = None
        st.rerun()
    if confirmed:
        if not _key_matches(pw.strip(), _load_app_key()):
            st.error(t("Špatné heslo, kontejner nebyl smazán."))
            return
        st.session_state["gps_delete_key"] = None
        err = _delete_gps_tracker(row_key)
        if err:
            st.error(err)
            return
        st.rerun()


def _mark_gps_arrived(key: str, arrived) -> str | None:
    """Označí zásilku jako doručenou (datum). Zmizí z mapy, zůstane v archivu."""
    arrived_s = _normalize_gps_arrived(arrived)
    if not arrived_s:
        return t("Vyberte datum, kdy zásilka dorazila.")
    rows = _gps_trackers()
    found = False
    for row in rows:
        if _gps_row_key(row) != key:
            continue
        row["arrived"] = arrived_s
        _touch_gps_row(row)
        found = True
        break
    if not found:
        return t("Kontejner v seznamu už není.")
    err = _save_gps_trackers(rows)
    if err:
        return _gps_sync_error_text(err)
    return None


def _reopen_gps_tracker(key: str) -> str | None:
    """Vrátí doručenou zásilku zpět na mapu."""
    rows = _gps_trackers()
    found = False
    for row in rows:
        if _gps_row_key(row) == key:
            row["arrived"] = ""
            _touch_gps_row(row)
            found = True
            break
    if not found:
        return t("Kontejner v seznamu už není.")
    err = _save_gps_trackers(rows)
    return _gps_sync_error_text(err)


def _format_gps_dt(raw: str | None, *, with_time: bool = False) -> str:
    """'2026-07-17 09:59:56' → 17.07.2026 nebo 17.07.2026 09:59."""
    if not raw:
        return "—"
    s = str(raw).strip()
    dt = None
    for fmt, n in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
        ("%d.%m.%Y %H:%M", 16),
        ("%d.%m.%Y", 10),
    ):
        try:
            dt = datetime.strptime(s[:n], fmt)
            break
        except ValueError:
            continue
    if dt is None:
        return s
    if with_time and (dt.hour or dt.minute or dt.second):
        return dt.strftime("%d.%m.%Y %H:%M")
    return dt.strftime("%d.%m.%Y")


def _update_gps_tracker(
    old_key: str,
    container: str,
    description: str,
    url_or_imei: str,
) -> str | None:
    """Upraví jméno, objednávku nebo GPS odkaz. Vrací chybu, nebo None."""
    parsed = _parse_gps_input(url_or_imei)
    if not parsed:
        return t("Vložte odkaz GPS (Link4Future ?devNo= nebo Jagich ?val= / číslo kontejneru).")
    provider, device = parsed
    name = (container or "").strip()
    if not name:
        return t("Vyplňte jméno kontejneru.")
    rows = _gps_trackers()
    new_key = f"{provider}:{device}"
    if new_key != old_key and any(_gps_row_key(r) == new_key for r in rows):
        return t("Tento GPS odkaz už má jiný kontejner v seznamu.")
    found = False
    for row in rows:
        if _gps_row_key(row) != old_key:
            continue
        if new_key != old_key:
            row["first_signal"] = ""
        row["provider"] = provider
        row["imei"] = device
        row["container"] = name
        row["description"] = (description or "").strip()
        _touch_gps_row(row)
        found = True
        break
    if not found:
        return t("Kontejner v seznamu už není.")
    err = _save_gps_trackers(rows)
    if new_key != old_key:
        fetch_link4future_track.clear()
        fetch_jagich_track.clear()
    return _gps_sync_error_text(err)


def _remember_first_signals(first_by_key: dict[str, str]) -> None:
    """První GPS signál = vložení do kontejneru / expedice. Uloží se jednou, starší vyhraje."""
    if not first_by_key:
        return
    rows = _gps_trackers()
    changed = False
    for row in rows:
        first_t = (first_by_key.get(_gps_row_key(row)) or "").strip()
        if not first_t:
            continue
        old = (row.get("first_signal") or "").strip()
        if not old or first_t < old:
            row["first_signal"] = first_t
            _touch_gps_row(row)
            changed = True
    if changed:
        _save_gps_trackers(rows, pause=False)


def _mapbox_fit(lats: list[float], lons: list[float]) -> tuple[float, float, float]:
    """Střed a zoom, aby šla do výřezu celá trasa."""
    lat_min, lat_max = min(lats), max(lats)
    lon_min, lon_max = min(lons), max(lons)
    center_lat = (lat_min + lat_max) / 2.0
    center_lon = (lon_min + lon_max) / 2.0
    lat_span = max((lat_max - lat_min) * 1.25, 0.6)
    lon_span = max((lon_max - lon_min) * 1.25, 0.6)
    span = max(lat_span, lon_span * max(0.35, math.cos(math.radians(center_lat))))
    zoom = math.log2(max(360.0 / span, 1.01)) - 0.35
    return center_lat, center_lon, float(max(2.3, min(zoom, 11.5)))


def _downsample_track(points: list[dict], max_n: int = 280) -> list[dict]:
    if len(points) <= max_n:
        return points
    step = max(1, len(points) // max_n)
    out = points[::step]
    if out[-1] is not points[-1]:
        out.append(points[-1])
    return out


def _show_plotly_map(fig: go.Figure | None) -> None:
    """Mapa s zoom kolečkem — na rozdíl od finančních grafů."""
    if fig is None:
        return
    st.markdown('<div class="chart-wrap">', unsafe_allow_html=True)
    st.plotly_chart(
        fig,
        use_container_width=True,
        config={
            "displayModeBar": False,
            "displaylogo": False,
            "responsive": True,
            "scrollZoom": True,
            "modeBarButtonsToRemove": ["lasso2d", "select2d"],
        },
    )
    st.markdown("</div>", unsafe_allow_html=True)


def _new_osm_map(lats: list[float], lons: list[float], height: int = 520) -> go.Figure:
    center_lat, center_lon, zoom = _mapbox_fit(lats, lons)
    light = st.session_state.get("ui_theme") == "light"
    fig = go.Figure()
    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        paper_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=0, r=0, t=8, b=0),
        height=height,
        hoverlabel=_HOVER_LABEL,
        legend=dict(
            orientation="h",
            yanchor="top",
            y=0.98,
            x=1,
            xanchor="right",
            bgcolor="rgba(0,0,0,0)",
            font=dict(
                family="IBM Plex Mono, monospace",
                size=10,
                color="#121820" if light else "#E9EDF3",
            ),
        ),
        map=dict(
            style="carto-positron" if light else "carto-darkmatter",
            center=dict(lat=center_lat, lon=center_lon),
            zoom=zoom,
        ),
    )
    return fig


@st.cache_data(ttl=_LINK4FUTURE_TTL, show_spinner=False)
def fetch_link4future_track(imei: str) -> dict | None:
    """Veřejné JSON API Link4Future (bez loginu) — historie bodů jednoho IMEI."""
    try:
        r = requests.get(
            _LINK4FUTURE_API,
            params={"containerNo": imei},
            headers={
                "User-Agent": "pbcable-dashboard",
                "Accept": "application/json, text/plain, */*",
                "Referer": f"https://iot.link4future.com/unLoginHistoryTrack?devNo={imei}",
            },
            timeout=40,
        )
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("code") not in (0, "0"):
        return None
    data = payload.get("data") or {}
    raw = data.get("containerRawDataList") or []
    points: list[dict] = []
    for row in raw:
        try:
            lat = float(row.get("locationLat"))
            lon = float(row.get("locationLng"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(lat) or not math.isfinite(lon):
            continue
        fix = str(row.get("labelOne") or row.get("locationType") or "").strip()
        points.append({
            "t": str(row.get("reportTime") or ""),
            "lat": lat,
            "lon": lon,
            "loc": str(row.get("location") or "").strip(),
            "fix": fix,
            "bat": row.get("batteryPower"),
            "temp": row.get("temperatureInside") or row.get("temperatureOutside"),
            "ref": str(row.get("referenceNo") or "").strip(),
        })
    if not points:
        return None
    points.sort(key=lambda p: p["t"])
    first = points[0]
    last = points[-1]
    lbs_n = sum(1 for p in points if "LBS" in str(p["fix"]).upper())
    sat_n = sum(1 for p in points if str(p["fix"]).upper().startswith("SAT"))
    return {
        "provider": "link4future",
        "imei": imei,
        "label": last.get("ref") or imei,
        "points": points,
        "first": first,
        "last": last,
        "lbs_n": lbs_n,
        "sat_n": sat_n,
        "n": len(points),
        "route": "",
    }


@st.cache_data(ttl=_LINK4FUTURE_TTL, show_spinner=False)
def fetch_jagich_track(container_no: str) -> dict | None:
    """Veřejné JSON API Jagich (bez loginu) — historie bodů podle čísla kontejneru."""
    headers = {
        "User-Agent": "pbcable-dashboard",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "http://gps.jagich.com",
        "Referer": f"http://gps.jagich.com/yz-en/#/Main?val={container_no}",
    }
    payload = {"serchType": "1", "serchText": container_no}
    data = None
    for url in _JAGICH_API_URLS:
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=40)
            r.raise_for_status()
            parsed = r.json()
        except Exception:
            continue
        if isinstance(parsed, dict) and parsed.get("code") in (1, "1"):
            data = parsed.get("data") or {}
            break
    if not isinstance(data, dict):
        return None
    points: list[dict] = []
    tracks = data.get("track") or []
    if isinstance(tracks, list):
        for block in tracks:
            raw = (block or {}).get("trackList") or []
            if not isinstance(raw, list):
                continue
            for row in raw:
                if not isinstance(row, dict):
                    continue
                try:
                    lat = float(row.get("latitude"))
                    lon = float(row.get("longtitude") or row.get("longitude"))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(lat) or not math.isfinite(lon):
                    continue
                points.append({
                    "t": str(row.get("time") or ""),
                    "lat": lat,
                    "lon": lon,
                    "loc": str(row.get("address") or data.get("location") or "").strip(),
                    "fix": "GPS",
                    "bat": None,
                    "temp": None,
                    "ref": str(data.get("caseNumber") or container_no).strip(),
                })
    if not points:
        return None
    points.sort(key=lambda p: p["t"])
    first = points[0]
    last = points[-1]
    ports = data.get("ports") or []
    route_parts: list[str] = []
    if isinstance(ports, list):
        for port in ports:
            if not isinstance(port, dict):
                continue
            label = _jagich_port_label(port.get("portCn") or port.get("portEn") or "")
            if label:
                route_parts.append(label)
    route = " → ".join(route_parts)
    return {
        "provider": "jagich",
        "imei": container_no,
        "label": str(data.get("caseNumber") or container_no).strip(),
        "points": points,
        "first": first,
        "last": last,
        "lbs_n": 0,
        "sat_n": len(points),
        "n": len(points),
        "route": route,
    }


def _fetch_gps_track(provider: str, device: str) -> dict | None:
    if provider == "jagich":
        return fetch_jagich_track(device)
    return fetch_link4future_track(device)


_GPS_LAST_SEEN_KEY = "gps_last_seen"


def _gps_last_seen(row_key: str) -> dict:
    seen = st.session_state.get(_GPS_LAST_SEEN_KEY) or {}
    item = seen.get(row_key) if isinstance(seen, dict) else None
    return item if isinstance(item, dict) else {}


def _gps_store_last_seen(tracks: list[dict]) -> None:
    seen = dict(st.session_state.get(_GPS_LAST_SEEN_KEY) or {})
    for tr in tracks:
        key = str(tr.get("row_key") or "")
        last = tr.get("last") or {}
        if not key or not isinstance(last, dict):
            continue
        seen[key] = {
            "t": str(last.get("t") or ""),
            "loc": str(last.get("loc") or ""),
        }
    st.session_state[_GPS_LAST_SEEN_KEY] = seen


def _fix_label(fix: str) -> str:
    u = (fix or "").upper()
    if "LBS" in u:
        return t("LBS (buňka)")
    if u.startswith("SAT") or u == "GPS":
        return t("GPS (satelit)")
    return fix or "—"


def _render_gps_on_the_way(active_rows: list[dict], arrived_rows: list[dict]) -> None:
    """Seznam zásilek hned. Živá poloha se kreslí až potom."""
    if active_rows:
        st.markdown(f"**{t('Na cestě')}**")
        editing = st.session_state.get("gps_edit_key")
        arriving = st.session_state.get("gps_arrive_key")
        deleting = st.session_state.get("gps_delete_key")
        for row in active_rows:
            row_key = _gps_row_key(row)
            provider = row.get("provider") or "link4future"
            first_t = row.get("first_signal") or ""
            seen = _gps_last_seen(row_key)
            where = ""
            if seen.get("loc") or seen.get("t"):
                loc = str(seen.get("loc") or "—")
                if len(loc) > 80:
                    loc = loc[:77] + "…"
                where = (
                    "<br>" + html.escape(t("Poslední poloha")) + ": "
                    + html.escape(_format_gps_dt(seen.get("t"), with_time=True))
                    + " · " + html.escape(loc)
                )
            source = _gps_provider_label(provider)
            kind = "jagich" if provider == "jagich" else "link4"
            st.markdown(
                f"""
                <div class="gps-shipment {kind}">
                    <div class="gps-shipment-name">{html.escape(str(row['container']))}</div>
                    <div class="gps-shipment-meta">
                        {html.escape(str(row.get('description') or '—'))} · {html.escape(source)}<br>
                        {html.escape(t('Expedice'))} {html.escape(_format_gps_dt(first_t))}{where}
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            col_d, col_e, col_f = st.columns(3)
            with col_d:
                if st.button(t("Dorazilo"), key=f"arrive_gps_{row_key}", use_container_width=True):
                    _gps_close_row_dialogs()
                    st.session_state["gps_arrive_key"] = row_key
                    st.rerun()
            with col_e:
                if st.button(t("Upravit"), key=f"edit_gps_{row_key}", use_container_width=True):
                    _gps_close_row_dialogs()
                    st.session_state["gps_edit_key"] = row_key
                    st.session_state[f"gps_e_name_{row_key}"] = row["container"]
                    st.session_state[f"gps_e_desc_{row_key}"] = row.get("description") or ""
                    st.session_state[f"gps_e_url_{row_key}"] = _gps_share_url(provider, row["imei"])
                    st.rerun()
            with col_f:
                if st.button(t("Smazat"), key=f"del_gps_{row_key}", use_container_width=True):
                    _gps_close_row_dialogs()
                    st.session_state["gps_delete_key"] = row_key
                    st.rerun()

            if deleting == row_key:
                _render_gps_delete_form(row_key, row["container"])

            if arriving == row_key:
                with st.form(f"arrive_gps_form_{row_key}"):
                    arrive_date = st.date_input(
                        t("Datum příjezdu"),
                        value=now_prague().date(),
                        key=f"gps_arrive_date_{row_key}",
                    )
                    save_col, cancel_col, _sp = st.columns([1, 1, 3])
                    with save_col:
                        saved_arr = st.form_submit_button(t("Uložit příjezd"), type="primary")
                    with cancel_col:
                        cancelled_arr = st.form_submit_button(t("Zrušit"))
                if cancelled_arr:
                    st.session_state["gps_arrive_key"] = None
                    st.rerun()
                if saved_arr:
                    err = _mark_gps_arrived(row_key, arrive_date)
                    if err:
                        st.error(err)
                    else:
                        st.session_state["gps_arrive_key"] = None
                        st.success(t("Zásilka je v archivu. Na telefonu / PC stiskněte Obnovit GPS."))
                        st.rerun()

            if editing == row_key:
                with st.form(f"edit_gps_form_{row_key}"):
                    e1, e2, e3 = st.columns([1.1, 1.4, 1.8])
                    with e1:
                        edit_name = st.text_input(
                            t("Jméno kontejneru"),
                            key=f"gps_e_name_{row_key}",
                        )
                    with e2:
                        edit_desc = st.text_input(
                            t("Číslo vydané objednávky"),
                            key=f"gps_e_desc_{row_key}",
                        )
                    with e3:
                        edit_url = st.text_input(
                            t("Odkaz GPS / IMEI / číslo kontejneru"),
                            key=f"gps_e_url_{row_key}",
                        )
                    save_col, cancel_col, _sp = st.columns([1, 1, 3])
                    with save_col:
                        saved = st.form_submit_button(t("Uložit"), type="primary")
                    with cancel_col:
                        cancelled = st.form_submit_button(t("Zrušit"))
                if cancelled:
                    st.session_state["gps_edit_key"] = None
                    st.rerun()
                if saved:
                    err = _update_gps_tracker(row_key, edit_name, edit_desc, edit_url)
                    if err:
                        st.error(err)
                    else:
                        st.session_state["gps_edit_key"] = None
                        st.success(t("Údaje uloženy."))
                        st.rerun()
    elif not arrived_rows:
        st.info(t("Seznam je prázdný. Přidejte první kontejner formulářem výše."))
    else:
        st.info(t("Žádný kontejner teď není na cestě."))


_RAIL_ETA_LAST = 5


def _recent_rail_samples(
    arrived_rows: list[dict],
    limit: int = _RAIL_ETA_LAST,
) -> tuple[tuple[str, int], ...]:
    """
    Nejnovější doručené kontejnery s reálným 1. GPS signálem (expedice → příjezd).
    Když žádný kontejner nemá first_signal, použije záložně datum přidání.
    """
    def _collect(strict: bool) -> list[tuple[datetime, str, int]]:
        scored: list[tuple[datetime, str, int]] = []
        for row in arrived_rows:
            days = _gps_transit_days(row, strict_signal=strict)
            end = _parse_gps_date(row.get("arrived"))
            if days is None or end is None:
                continue
            name = str(row.get("container") or "").strip() or "—"
            scored.append((end, name, int(days)))
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored

    picked = _collect(strict=True) or _collect(strict=False)
    return tuple((name, days) for _end, name, days in picked[:limit])


@st.fragment
def _render_rail_arrival_calc(samples: tuple[tuple[str, int], ...]) -> None:
    """Datum nakládky na vlak → příjezd podle průměru a nejdelší poslední cesty."""
    st.markdown("**Předpokládaný příjezd**")
    if not samples:
        st.caption(
            "Až v archivu bude doručený kontejner s datem expedice a příjezdu, "
            "spočítá se tady příjezd od nakládky na vlak."
        )
        return

    with st.container(border=True):
        load_date = st.date_input(
            "Datum nakládky na vlak",
            value=now_prague().date(),
            format="DD.MM.YYYY",
            key="rail_load_date",
        )
        if load_date is None:
            return
        durations = [days for _name, days in samples]
        avg = int(sum(durations) / len(durations) + 0.5)
        slow = max(durations)
        avg_when = (load_date + timedelta(days=avg)).strftime("%d.%m.%Y")
        slow_when = (load_date + timedelta(days=slow)).strftime("%d.%m.%Y")
        c_avg, c_max = st.columns(2)
        with c_avg:
            st.markdown(
                '<div class="spread-card">'
                '<div class="spread-label">Příjezd podle průměru</div>'
                f'<div class="spread-value" style="color:#38BDF8;">{avg_when}</div>'
                f'<div class="spread-details">{_days_cs(avg)} od nakládky</div>'
                "</div>",
                unsafe_allow_html=True,
            )
        with c_max:
            st.markdown(
                '<div class="spread-card">'
                '<div class="spread-label">Příjezd podle nejdelší cesty</div>'
                f'<div class="spread-value" style="color:#E07A5F;">{slow_when}</div>'
                f'<div class="spread-details">{_days_cs(slow)} od nakládky</div>'
                "</div>",
                unsafe_allow_html=True,
            )
        basis = ", ".join(f"{name} ({_days_cs(days)})" for name, days in samples)
        st.caption(
            f"Z posledních {len(samples)} doručených: {basis}. "
            "Dny jsou od prvního GPS signálu (expedice) do data příjezdu."
        )


def render_container_tracking() -> None:
    """Kontejnery na cestě — živé GPS (Link4Future + Jagich), admin."""
    section_header(
        "📍", t("Kontejnery na cestě (GPS tracking)"),
        badge_html(True, "Link4Future + Jagich"),
    )
    gps_health_slot = st.empty()
    st.caption(
        t(
            "Přidejte zásilku (jméno kontejneru, číslo vydané objednávky, odkaz GPS). "
            "Funguje Link4Future (?devNo= / IMEI) i Jagich (?val= / číslo kontejneru). "
            "Až kontejner dorazí, zadejte datum příjezdu — zmizí z mapy, ale zůstane v archivu "
            "s dobou cesty (expedice → příjezd). "
            "Expedice = první GPS signál. "
            "Smazání vyžaduje heslo k dashboardu. "
            "Stav se sdílí mezi PC a telefonem — na druhém zařízení stiskněte Obnovit GPS. "
        )
        + t(
            "Živá poloha se obnovuje max. jednou za {mins} min.",
            mins=_LINK4FUTURE_TTL // 60,
        )
    )

    with st.form("add_gps_tracker", clear_on_submit=True):
        c_name, c_desc, c_url = st.columns([1.1, 1.4, 1.8])
        with c_name:
            new_name = st.text_input(t("Jméno kontejneru"), placeholder="HNKU6426761")
        with c_desc:
            new_desc = st.text_input(
                t("Číslo vydané objednávky"),
                placeholder=t("např. 26VO00238"),
            )
        with c_url:
            new_url = st.text_input(
                t("Odkaz GPS / IMEI / číslo kontejneru"),
                placeholder="http://gps.jagich.com/yz-en/#/Main?val=…",
                help=t("Link4Future: ?devNo= / IMEI. Jagich: ?val= nebo číslo kontejneru."),
            )
        added = st.form_submit_button(t("Přidat GPS"), type="primary")
    if added:
        err = _add_gps_tracker(new_name, new_desc, new_url)
        if err:
            st.error(err)
        else:
            st.success(t("Kontejner je v seznamu. Na jiném zařízení stiskněte Obnovit GPS."))
            st.rerun()

    col_btn, col_hint = st.columns([1.1, 3.2])
    with col_btn:
        if st.button(t("Obnovit GPS"), use_container_width=True):
            fetch_link4future_track.clear()
            fetch_jagich_track.clear()
            st.session_state[_GPS_HYDRATED_KEY] = False
            st.session_state[_GPS_HYDRATE_AT_KEY] = 0
            st.rerun()
    with col_hint:
        st.caption(t("Načte seznam z cloudu (Dorazilo z PC / telefonu) a znovu stáhne polohu."))

    all_rows = _gps_trackers()
    active_rows = [row for row in all_rows if not _gps_is_arrived(row)]
    arrived_rows = [row for row in all_rows if _gps_is_arrived(row)]
    _render_rail_arrival_calc(_recent_rail_samples(arrived_rows))
    _render_gps_on_the_way(active_rows, arrived_rows)

    tracks: list[dict] = []
    failed: list[str] = []
    first_by_key: dict[str, str] = {}
    if active_rows:
        from concurrent.futures import ThreadPoolExecutor

        def _gps_one(trk: dict) -> tuple[dict, dict | None]:
            provider = trk.get("provider") or "link4future"
            return trk, _fetch_gps_track(provider, trk["imei"])

        with st.spinner(t("Stahuji polohu GPS…")):
            if len(active_rows) == 1:
                fetched = [_gps_one(active_rows[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(active_rows))) as pool:
                    fetched = list(pool.map(_gps_one, active_rows))
        for trk, got in fetched:
            if got is None:
                failed.append(trk["container"])
                continue
            provider = trk.get("provider") or "link4future"
            first_t = str((got.get("first") or {}).get("t") or "")
            row_key = _gps_row_key(trk)
            if first_t:
                first_by_key[row_key] = first_t
            label = trk["container"]
            if trk.get("description"):
                label = f"{trk['container']} · {trk['description']}"
            tracks.append({
                **got,
                "provider": provider,
                "label": label,
                "container": trk["container"],
                "description": trk.get("description") or "",
                "first_signal": trk.get("first_signal") or first_t,
                "row_key": row_key,
            })
        if first_by_key:
            _remember_first_signals(first_by_key)
            all_rows = _gps_trackers()
            active_rows = [row for row in all_rows if not _gps_is_arrived(row)]
            arrived_rows = [row for row in all_rows if _gps_is_arrived(row)]
        _gps_store_last_seen(tracks)

    if not active_rows:
        gps_state = ("ok", "GPS", "nic na cestě")
    elif failed and not tracks:
        gps_state = ("bad", "GPS", "nenačteno: " + ", ".join(failed))
    elif failed:
        gps_state = ("warn", "GPS", f"{len(tracks)} živě · {', '.join(failed)}")
    else:
        gps_state = ("ok", "GPS", f"{len(tracks)} živě")
    gps_health_slot.markdown(_health_html([gps_state]), unsafe_allow_html=True)

    if tracks:
        all_lats = [p["lat"] for tr in tracks for p in tr["points"]]
        all_lons = [p["lon"] for tr in tracks for p in tr["points"]]
        fig = _new_osm_map(all_lats, all_lons, height=420)
        for i, tr in enumerate(tracks):
            color = _LIVE_TRAIL_COLORS[i % len(_LIVE_TRAIL_COLORS)]
            pts = _downsample_track(tr["points"])
            last = tr["last"]
            name = tr["container"]
            hover_name = tr["label"]
            fig.add_trace(go.Scattermap(
                lat=[p["lat"] for p in pts],
                lon=[p["lon"] for p in pts],
                mode="lines",
                line=dict(width=9, color=color),
                opacity=0.28,
                name=f"{name} · záře",
                showlegend=False,
                hoverinfo="skip",
            ))
            fig.add_trace(go.Scattermap(
                lat=[p["lat"] for p in pts],
                lon=[p["lon"] for p in pts],
                mode="lines",
                line=dict(width=4, color=color),
                name=f"{name} · stopa",
                showlegend=False,
                hoverinfo="skip",
            ))
            fig.add_trace(go.Scattermap(
                lat=[p["lat"] for p in pts],
                lon=[p["lon"] for p in pts],
                mode="markers",
                marker=dict(size=5, color=color, opacity=0.55),
                name=f"{name} · body",
                showlegend=False,
                hovertext=[
                    f"<b>{hover_name}</b><br>{p['t']}<br>{_fix_label(p['fix'])}<br>"
                    f"{p['loc'] or '—'}"
                    for p in pts
                ],
                hoverinfo="text",
            ))
            fig.add_trace(go.Scattermap(
                lat=[last["lat"]],
                lon=[last["lon"]],
                mode="markers+text",
                marker=dict(size=14, color=color),
                text=[name],
                textposition="top right",
                textfont=dict(
                    size=12,
                    color="#111827" if st.session_state.get("ui_theme") == "light" else "#F2F5F9",
                ),
                name=name,
                hovertext=(
                    f"<b>{hover_name}</b><br>{last['t']}<br>{_fix_label(last['fix'])}<br>"
                    f"{last['loc'] or '—'}"
                    + (
                        f"<br>baterie {last['bat']} %"
                        if last.get("bat") is not None
                        else ""
                    )
                ),
                hoverinfo="text",
            ))
        _show_plotly_map(fig)

        cards_html: list[str] = ['<div class="gps-track-grid">']
        for tr in tracks:
            last = tr["last"]
            bat = last.get("bat")
            bat_s = f"{bat:.0f} %" if isinstance(bat, (int, float)) else "—"
            loc = last.get("loc") or "—"
            if len(loc) > 90:
                loc = loc[:87] + "…"
            extra = tr.get("description") or ""
            exped = _format_gps_dt(tr.get("first_signal") or (tr.get("first") or {}).get("t"), with_time=True)
            last_s = _format_gps_dt(last.get("t"), with_time=True)
            provider = tr.get("provider") or "link4future"
            route = tr.get("route") or ""
            if provider == "jagich":
                meta = (
                    f"{t('Jagich')} · {tr['n']} {t('bodů')}"
                    + (f"<br>{html.escape(str(route))}" if route else "")
                )
            else:
                meta = (
                    f"{html.escape(_fix_label(last.get('fix', '')))} · {t('baterie')} {html.escape(bat_s)}<br>"
                    f"{tr['n']} {t('bodů')} · LBS {tr['lbs_n']} / sat {tr['sat_n']}"
                )
            extra_html = f"{html.escape(str(extra))}<br>" if extra else ""
            cards_html.append(
                "<div class='spread-card'>"
                f"<div class='spread-label'>{html.escape(str(tr['container']))}</div>"
                "<div class='spread-value' style='color:#3b82f6;font-size:1.0rem;'>"
                f"{html.escape(last_s)}"
                "</div>"
                "<div class='spread-details' style='margin-top:6px;line-height:1.35;color:#B8C2D0;'>"
                f"{extra_html}"
                f"{html.escape(t('Expedice (1. signál): '))}{html.escape(exped)}<br>"
                f"{meta}<br>"
                f"{html.escape(loc)}"
                "</div>"
                "</div>"
            )
        cards_html.append("</div>")
        _unsafe_html("".join(cards_html))
    elif active_rows:
        st.markdown(
            f'<div class="error-box">{t("Živá poloha teď není dostupná (GPS API neodpovědělo).")}</div>',
            unsafe_allow_html=True,
        )

    _render_gps_archive(arrived_rows)

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)


def _render_gps_archive(arrived_rows: list[dict]) -> None:
    """Doručené zásilky: tabulka + graf doby přepravy."""
    if not arrived_rows:
        return

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)
    st.markdown(f"**{t('Doručené zásilky')}**")
    st.caption(t("Z mapy pryč, tady zůstávají. Doba cesty = expedice (1. GPS) → datum příjezdu."))
    arrived_rows = sorted(
        arrived_rows,
        key=lambda r: str(r.get("arrived") or ""),
        reverse=True,
    )

    table_rows: list[dict] = []
    for row in arrived_rows:
        days = _gps_transit_days(row)
        provider = row.get("provider") or "link4future"
        table_rows.append({
            "Kontejner": row["container"],
            "Objednávka": row.get("description") or "—",
            "GPS": "Jagich" if provider == "jagich" else "Link4Future",
            "Expedice": _format_gps_dt(row.get("first_signal") or row.get("added")),
            "Dorazilo": _format_gps_dt(row.get("arrived")),
            "Doba": _days_cs(days) if days is not None else "—",
            "_days": days,
            "_key": _gps_row_key(row),
        })

    days_vals = [r["_days"] for r in table_rows if r["_days"] is not None]
    by_src: dict[str, list[int]] = {}
    for rec in table_rows:
        if rec["_days"] is None:
            continue
        by_src.setdefault(rec["GPS"], []).append(int(rec["_days"]))
    if days_vals:
        avg_d = sum(days_vals) / len(days_vals)
        kpi = st.columns(3)
        with kpi[0]:
            st.markdown(
                f'<div class="spread-card"><div class="spread-label">{t("Doručeno")}</div>'
                f'<div class="spread-value" style="color:#3b82f6;">{len(arrived_rows)}</div></div>',
                unsafe_allow_html=True,
            )
        with kpi[1]:
            st.markdown(
                f'<div class="spread-card"><div class="spread-label">{t("Průměrná doba")}</div>'
                f'<div class="spread-value" style="color:#3b82f6;">{_days_cs(round(avg_d))}</div></div>',
                unsafe_allow_html=True,
            )
        with kpi[2]:
            st.markdown(
                f'<div class="spread-card"><div class="spread-label">{t("Rozsah")}</div>'
                f'<div class="spread-value" style="color:#3b82f6;">{_days_cs(min(days_vals))} – {_days_cs(max(days_vals))}</div></div>',
                unsafe_allow_html=True,
            )

        src_order = [name for name in ("Link4Future", "Jagich") if name in by_src]
        if src_order:
            st.caption(t("Průměr podle GPS dodavatele (expedice → příjezd)."))
            src_cols = st.columns(len(src_order))
            for i, name in enumerate(src_order):
                vals = by_src[name]
                avg_src = sum(vals) / len(vals)
                color = "#34C98E" if name == "Jagich" else "#3b82f6"
                with src_cols[i]:
                    st.markdown(
                        f'<div class="spread-card"><div class="spread-label">{html.escape(name)}</div>'
                        f'<div class="spread-value" style="color:{color};">{_days_cs(round(avg_src))}</div>'
                        f'<div class="spread-details">{len(vals)} kontejnerů · '
                        f'{_days_cs(min(vals))} – {_days_cs(max(vals))}</div></div>',
                        unsafe_allow_html=True,
                    )

        chart_rows = [r for r in table_rows if r["_days"] is not None]
        colors = ["#34C98E" if r["GPS"] == "Jagich" else "#3b82f6" for r in chart_rows]
        fig = go.Figure(
            go.Bar(
                x=[r["Kontejner"] for r in chart_rows],
                y=[r["_days"] for r in chart_rows],
                marker_color=colors,
                customdata=[r["GPS"] for r in chart_rows],
                hovertemplate="<b>%{x}</b><br>%{customdata}<br>%{y} dní<extra></extra>",
            )
        )
        fig.add_trace(go.Scatter(
            x=[None], y=[None], mode="markers",
            marker=dict(size=8, color="#3b82f6"),
            name="Link4Future",
            hoverinfo="skip",
        ))
        fig.add_trace(go.Scatter(
            x=[None], y=[None], mode="markers",
            marker=dict(size=8, color="#34C98E"),
            name="Jagich",
            hoverinfo="skip",
        ))
        fig.update_layout(
            separators=_PLOT_SEPARATORS,
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor=_PLOT_BG,
            margin=dict(l=8, r=8, t=8, b=8),
            height=280,
            hoverlabel=_HOVER_LABEL,
            yaxis={**_TICK_AXIS, "title": t("Dny na cestě")},
            xaxis={**_TICK_AXIS, "title": "", "showgrid": False},
            legend=dict(
                orientation="h",
                yanchor="bottom",
                y=1.02,
                x=0,
                bgcolor="rgba(0,0,0,0)",
                font=dict(size=11, color="#C9D3E0"),
            ),
            showlegend=True,
        )
        _show_plotly(fig)

    show_df = pd.DataFrame([{k: r[k] for k in ("Kontejner", "Objednávka", "GPS", "Expedice", "Dorazilo", "Doba")} for r in table_rows])
    st.dataframe(show_df, use_container_width=True, hide_index=True)

    for row, rec in zip(arrived_rows, table_rows):
        row_key = rec["_key"]
        st.markdown(
            f"""
            <div class="gps-shipment {'jagich' if rec['GPS'] == 'Jagich' else 'link4'}">
                <div class="gps-shipment-name">{html.escape(str(rec['Kontejner']))}</div>
                <div class="gps-shipment-meta">
                    {html.escape(str(rec['Objednávka']))} · {html.escape(str(rec['GPS']))}<br>
                    {html.escape(str(rec['Dorazilo']))} · {html.escape(str(rec['Doba']))}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        col_b, col_c = st.columns(2)
        with col_b:
            if st.button(t("Na cestě"), key=f"reopen_gps_{row_key}", use_container_width=True):
                err = _reopen_gps_tracker(row_key)
                if err:
                    st.error(err)
                else:
                    st.rerun()
        with col_c:
            if st.button(t("Smazat"), key=f"del_arr_gps_{row_key}", use_container_width=True):
                _gps_close_row_dialogs()
                st.session_state["gps_delete_key"] = row_key
                st.rerun()
        if st.session_state.get("gps_delete_key") == row_key:
            _render_gps_delete_form(row_key, rec["Kontejner"])


# ── Logistika silniční (ČR, SK, Turecko, EU) ─────────────────────────────────

_DOMESTIC_ROAD_FACTOR = 1.3
_DOMESTIC_LDM_PER_EUR_PALLET = 0.4
_DOMESTIC_MIN_PRICE_CZK = 1200.0

_DOMESTIC_SOLO_MAX_KG = 7500.0
_DOMESTIC_SOLO_LABEL = "Sólo náklaďák (do 7,5 t)"
_DOMESTIC_SOLO_LEGACY_LABELS = frozenset({
    "Sólo náklaďák (do 9.5t)",
    "Sólo náklaďák (do 9,5 t)",
})

_DOMESTIC_VEHICLE_ORDER = [
    "Kamion (návěs 24t)",
    _DOMESTIC_SOLO_LABEL,
    "Plachtová dodávka (do 1,6 t)",
]

_DOMESTIC_VEHICLE_PROFILES: dict[str, dict[str, float]] = {
    "Kamion (návěs 24t)": {
        "max_w": 24000.0,
        "max_l": 13.6,
        "def_rate": 45.0,
        "fix_handling": 600.0,
        "fix_hub_km": 30.0,
        "default_w": 24000.0,
        "default_l": 6.0,
        "ltl_exp": 0.55,
        "ltl_floor": 0.48,
        "min_price": 1200.0,
        "l_per_100": 32.0,
    },
    _DOMESTIC_SOLO_LABEL: {
        "max_w": _DOMESTIC_SOLO_MAX_KG,
        "max_l": 7.2,
        "def_rate": 30.0,
        "fix_handling": 350.0,
        "fix_hub_km": 25.0,
        "default_w": 5000.0,
        "default_l": 2.0,
        "ltl_exp": 0.42,
        "ltl_floor": 0.55,
        "min_price": 1200.0,
        "l_per_100": 18.0,
    },
    "Plachtová dodávka (do 1,6 t)": {
        "max_w": 1600.0,
        "max_l": 4.0,
        "def_rate": 20.0,
        "fix_handling": 200.0,
        "fix_hub_km": 15.0,
        "default_w": 800.0,
        "default_l": 0.8,
        "ltl_floor": 0.88,
        "min_price": 900.0,
        "l_per_100": 11.0,
    },
}

# Výchozí sazby 45 / 30 / 20 platí při této naftě. Dál se hýbe jen palivo.
_DIESEL_BASE_CZK = 40.0
_MBENZIN_DIESEL_URL = "https://www.mbenzin.cz/Prumerne-ceny-benzinu"


def _diesel_adjusted_rate(base_rate: float, l_per_100: float, diesel_czk: float) -> float:
    """Sazba = základ + (l/100 km) × (nafta teď − nafta v základu)."""
    return round(base_rate + (l_per_100 / 100.0) * (diesel_czk - _DIESEL_BASE_CZK), 1)


def _js_int32(value: int) -> int:
    """Stejné oříznutí na 32 bitů, jaké dělá JavaScript u operátoru ^."""
    value = int(value) & 0xFFFFFFFF
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def _mbenzin_js_shift(body: str) -> int:
    """Posun znaků z ověřovací stránky. V prohlížeči má typeof funkce délku 8."""
    match = re.search(
        r"t=\((typeof [^)]+(?:\+typeof [^)]+)*)\)\.length\s*-\s*(\d+)",
        body or "",
    )
    if not match:
        return 0
    width = len("function") * match.group(1).count("typeof")
    return width - int(match.group(2))


def _mbenzin_cookie_from_challenge(html: str) -> str | None:
    """Přístupová cookie. mBenzin ji skládá v JS a vzorec se při každém načtení mění."""
    script = re.search(r"<script>(.*?)</script>", html or "", re.S)
    body = script.group(1) if script else ""
    nums = re.search(r"var d=\[([0-9,]+)\]", body)
    loop = re.search(r"v=d\[i\];(.*?)s\+=String\.fromCharCode", body, re.S)
    if nums and loop:
        data = [int(part) for part in nums.group(1).split(",") if part]
        ops = re.findall(
            r"v\s*(\^|\+|-)=\((\d+)\+\(i\*(\d+)\)%(\d+)\)",
            loop.group(1),
        )
        shift = _mbenzin_js_shift(body)
        if data and ops:
            chars: list[str] = []
            for index, raw in enumerate(data):
                value = raw
                for op, base, step, mod in ops:
                    delta = int(base) + (index * int(step)) % int(mod)
                    if op == "^":
                        value = _js_int32(value) ^ _js_int32(delta)
                    elif op == "-":
                        value = value - delta
                    else:
                        value = value + delta
                code = (int(value) + shift) & 0xFFFF
                if code > 255:
                    chars = []
                    break
                chars.append(chr(code))
            token = "".join(chars)
            if re.fullmatch(r"[A-Za-z0-9]+", token):
                return token
    plain = re.search(r"mb_vratna=([A-Za-z0-9]+)", html or "")
    if plain and "var d=[" not in (html or ""):
        return plain.group(1)
    return None


_MBENZIN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "cs-CZ,cs;q=0.9",
}


def _mbenzin_confirm(session, html: str, token: str) -> None:
    """Po cookie mBenzin ještě čeká na potvrzení. Bez něj server stránku s cenou nedostane."""
    script = re.search(r"<script>(.*?)</script>", html or "", re.S)
    body = script.group(1) if script else ""
    found = re.search(r'fetch\("(/[^"?]+)', body)
    path = found.group(1) if found else "/_vratna/potvrd"
    try:
        session.get(
            "https://www.mbenzin.cz" + path,
            params={"t": token, "z": "Europe/Prague"},
            headers={**_MBENZIN_HEADERS, "Cookie": f"mb_vratna={token}"},
            timeout=20,
        )
    except Exception:
        return


def _mbenzin_diesel_once() -> dict | None:
    """Jedno stažení celostátního průměru nafty. Neúspěch se neukládá."""
    try:
        session = requests.Session()
        res = session.get(_MBENZIN_DIESEL_URL, headers=_MBENZIN_HEADERS, timeout=20)
        if "tile-value" not in (res.text or ""):
            token = _mbenzin_cookie_from_challenge(res.text or "")
            if not token:
                return None
            session.cookies.set("mb_vratna", token, domain="www.mbenzin.cz", path="/")
            _mbenzin_confirm(session, res.text or "", token)
            res = session.get(
                _MBENZIN_DIESEL_URL,
                headers={
                    **_MBENZIN_HEADERS,
                    "Cookie": f"mb_vratna={token}",
                    "Referer": _MBENZIN_DIESEL_URL,
                },
                timeout=20,
            )
        res.encoding = "utf-8"
        soup = BeautifulSoup(res.text, "lxml")
    except Exception:
        return None
    price = None
    stations = None
    for tile in soup.select("div.tile"):
        label_el = tile.select_one(".tile-label")
        value_el = tile.select_one(".tile-value")
        if not label_el or not value_el:
            continue
        if "naft" not in label_el.get_text(strip=True).lower():
            continue
        match = re.search(r"(\d+[.,]\d+)", value_el.get_text())
        if not match:
            continue
        price = float(match.group(1).replace(",", "."))
        sub_el = tile.select_one(".tile-sub")
        if sub_el:
            stations_match = re.search(r"(\d[\d\s]*)\s*cen", sub_el.get_text())
            if stations_match:
                stations = int(re.sub(r"\s+", "", stations_match.group(1)))
        break
    if price is None:
        plain = re.search(
            r"průměrná cena nafty\s*(\d+[.,]\d+)",
            soup.get_text(" ", strip=True),
            re.I,
        )
        if plain:
            price = float(plain.group(1).replace(",", "."))
    if price is None or not (20.0 <= price <= 80.0):
        return None
    day = None
    for cell in soup.find_all("td"):
        text = cell.get_text(strip=True)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = text
            break
    return {"czk": price, "date": day, "stations": stations, "source": "mbenzin"}


_KURZY_DIESEL_URL = "https://www.kurzy.cz/komodity/benzin-nafta-cena/"


def _kurzy_diesel_once() -> dict | None:
    """Denní cena nafty u českých pump, když mBenzin ověření nepustí."""
    try:
        res = requests.get(_KURZY_DIESEL_URL, headers=_MBENZIN_HEADERS, timeout=20)
        res.encoding = "utf-8"
        soup = BeautifulSoup(res.text, "lxml")
    except Exception:
        return None
    best: dict | None = None
    for table in soup.select("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [
            cell.get_text(" ", strip=True).lower()
            for cell in header_row.find_all(["th", "td"])
        ]
        if "datum" not in headers or "nafta" not in headers:
            continue
        price_at = headers.index("nafta")
        for row in table.find_all("tr")[1:]:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
            if len(cells) <= price_at:
                continue
            day_match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", cells[0])
            price_match = re.search(r"(\d+[.,]\d+)", cells[price_at])
            if not day_match or not price_match:
                continue
            price = float(price_match.group(1).replace(",", "."))
            if not (20.0 <= price <= 80.0):
                continue
            day = (
                f"{int(day_match.group(3)):04d}-"
                f"{int(day_match.group(2)):02d}-"
                f"{int(day_match.group(1)):02d}"
            )
            if best is None or day > str(best["date"]):
                best = {"czk": price, "date": day, "stations": None, "source": "kurzy"}
    return best


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def _fetch_mbenzin_diesel_cached() -> dict:
    """Úspěšná cena nafty. Výjimka se do cache neukládá, ať se další pokus zkusí znovu."""
    data = _mbenzin_diesel_once()
    if not data:
        data = _kurzy_diesel_once()
    if not data:
        raise RuntimeError("mBenzin")
    return data


def fetch_mbenzin_diesel() -> dict | None:
    """Celostátní průměr nafty z mBenzin (Kč/l). Neúspěch držíme jen 10 minut."""
    fail_until = float(st.session_state.get("_mbenzin_fail_until") or 0)
    if time.time() < fail_until:
        return None
    try:
        data = _fetch_mbenzin_diesel_cached()
    except Exception:
        st.session_state["_mbenzin_fail_until"] = time.time() + 10 * 60
        return None
    st.session_state.pop("_mbenzin_fail_until", None)
    return data

_NOMINATIM_HEADERS = {"User-Agent": "pbcable-dashboard"}


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Vzdušná vzdálenost mezi dvěma body na Zemi (km)."""
    r_earth_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r_earth_km * c


_LOGISTICS_CZSK = ("CZ", "SK")
_LOGISTICS_INTL = (
    "CZ", "SK", "TR", "DE", "AT", "HU", "PL", "RO", "BG",
    "RS", "HR", "SI", "IT", "NL", "BE", "FR", "GB", "GR", "MK", "AL",
)
_LOGISTICS_COUNTRY_LABEL = {
    "CZ": "ČR", "SK": "SK", "TR": "TR", "DE": "DE", "AT": "AT", "HU": "HU",
    "PL": "PL", "RO": "RO", "BG": "BG", "RS": "RS", "HR": "HR", "SI": "SI",
    "IT": "IT", "NL": "NL", "BE": "BE", "FR": "FR", "GB": "GB", "GR": "GR",
    "MK": "MK", "AL": "AL",
}
_LOGISTICS_COUNTRY_ALIASES = (
    ("CZ", ("czech", "česko", "czechia")),
    ("SK", ("slovak", "slovensko")),
    ("TR", ("turkey", "türkiye", "turkiye", "turecko")),
    ("DE", ("germany", "deutschland", "německo", "nemecko")),
    ("AT", ("austria", "österreich", "osterreich", "rakousko")),
    ("HU", ("hungary", "magyar", "maďarsko", "madarsko")),
    ("PL", ("poland", "polska", "polsko")),
    ("RO", ("romania", "rumunsko")),
    ("BG", ("bulgaria", "bulharsko")),
    ("RS", ("serbia", "srbsko")),
    ("HR", ("croatia", "chorvatsko")),
    ("SI", ("slovenia", "slovinsko")),
    ("IT", ("italy", "italia", "itálie", "italie")),
    ("GR", ("greece", "hellas", "řecko", "recko")),
)


def _resolve_logistics_country(
    country_code: str,
    country_name: str,
    allowed: tuple[str, ...],
) -> str | None:
    """ISO země, pokud je v povoleném seznamu."""
    allowed_set = {str(x).upper() for x in allowed}
    cc = str(country_code or "").upper()
    if cc in allowed_set:
        return cc
    name = str(country_name or "").lower()
    for iso, words in _LOGISTICS_COUNTRY_ALIASES:
        if iso in allowed_set and any(w in name for w in words):
            return iso
    return None


def _resolve_cz_sk_country(country_code: str, country_name: str) -> str | None:
    """Zpětná kompatibilita: jen ČR / SK."""
    return _resolve_logistics_country(country_code, country_name, _LOGISTICS_CZSK)


def _search_photon(q: str, allowed: tuple[str, ...]) -> list[dict]:
    """
    Geokódování přes Photon (Komoot, OSM data) — funguje i ze sdílených
    cloudových IP, kde Nominatim blokuje.
    """
    url = "https://photon.komoot.io/api/"
    params = {"q": q, "limit": 15, "lang": "default"}
    try:
        resp = requests.get(url, params=params, headers=_NOMINATIM_HEADERS, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError):
        return []

    features = data.get("features") if isinstance(data, dict) else None
    if not isinstance(features, list):
        return []

    results: list[dict] = []
    seen: set[tuple] = set()
    for feat in features:
        if not isinstance(feat, dict):
            continue
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        country = _resolve_logistics_country(
            props.get("countrycode", ""), props.get("country", ""), allowed
        )
        if country is None:
            continue
        try:
            lon = float(coords[0])
            lat = float(coords[1])
        except (IndexError, TypeError, ValueError):
            continue

        name = str(props.get("name") or "").strip()
        street = str(props.get("street") or "").strip()
        housenr = str(props.get("housenumber") or "").strip()
        primary = name or (f"{street} {housenr}".strip())
        locality = str(
            props.get("city")
            or props.get("district")
            or props.get("county")
            or props.get("state")
            or ""
        ).strip()
        postcode = str(props.get("postcode") or "N/A").strip() or "N/A"
        country_label = str(props.get("country") or "").strip()

        line_parts = [
            p for p in (primary, locality, postcode if postcode != "N/A" else "", country_label) if p
        ]
        display_name = ", ".join(dict.fromkeys(line_parts)) or q

        key = (round(lat, 4), round(lon, 4), display_name)
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "lat": lat,
            "lon": lon,
            "display_name": display_name,
            "postcode": postcode,
            "country": country,
        })
    return results


def _search_nominatim(q: str, allowed: tuple[str, ...]) -> list[dict]:
    """Geokódování přes OSM Nominatim — záloha (funguje hlavně lokálně)."""
    time.sleep(1)
    url = "https://nominatim.openstreetmap.org/search"
    codes = ",".join(c.lower() for c in allowed)
    params = {
        "q": q,
        "countrycodes": codes,
        "format": "json",
        "addressdetails": 1,
        "limit": 12,
    }
    try:
        resp = requests.get(
            url, params=params, headers=_NOMINATIM_HEADERS, timeout=15
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError):
        return []

    if not isinstance(data, list):
        return []

    results: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        addr = item.get("address") or {}
        country = _resolve_logistics_country(
            addr.get("country_code", ""), addr.get("country", ""), allowed
        )
        if country is None:
            continue
        postcode = addr.get("postcode") or addr.get("postal_code") or "N/A"
        try:
            results.append({
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "display_name": str(item.get("display_name", q)),
                "postcode": str(postcode),
                "country": country,
            })
        except (KeyError, TypeError, ValueError):
            continue
    return results


@st.cache_data(ttl=86400, show_spinner=False)
def search_logistics_location(query: str, countries: tuple[str, ...]) -> list[dict]:
    """Vyhledání míst v povolených zemích. Photon, záloha Nominatim."""
    q = (query or "").strip()
    if len(q) < 2 or not countries:
        return []
    hits = _search_photon(q, countries)
    if hits:
        return hits
    return _search_nominatim(q, countries)


def search_domestic_location(query: str) -> list[dict]:
    """Zpětná kompatibilita — jen ČR a SK."""
    return search_logistics_location(query, _LOGISTICS_CZSK)


def _location_select_label(loc: dict) -> str:
    country = str(loc.get("country") or "CZ").upper()
    country_lbl = _LOGISTICS_COUNTRY_LABEL.get(country, country)
    return f'{loc["display_name"]} ({country_lbl} · PSČ: {loc["postcode"]})'


def _render_location_search(
    section_title: str,
    input_key: str,
    select_key: str,
    default_query: str = "",
    *,
    countries: tuple[str, ...] = _LOGISTICS_CZSK,
    placeholder: str = "např. Metylovice, Košice, Senec, Praha 1, 040 01",
    spinner: str = "Vyhledávám…",
) -> dict | None:
    """Vyhledání a výběr místa — text_input + selectbox pod ním."""
    st.markdown(f"**{section_title}**")
    query = st.text_input(
        "🔍 Vyhledat město, ulici nebo PSČ",
        value=default_query,
        key=input_key,
        placeholder=placeholder,
    )
    q = query.strip()
    if not q:
        return None

    # Váha, nafta ani vozidlo adresu nemění. Síť jen při novém textu.
    memo = st.session_state.setdefault("_log_geo_memo", {})
    memo_key = (q, tuple(countries))
    if memo_key in memo:
        hits = memo[memo_key]
    else:
        with st.spinner(spinner):
            hits = search_logistics_location(q, countries)
        memo[memo_key] = hits

    if not hits:
        st.caption("Žádné výsledky — upřesněte město nebo zemi (např. Gebze Turecko).")
        return None

    idx = st.selectbox(
        "Vyberte adresu",
        range(len(hits)),
        format_func=lambda i: _location_select_label(hits[i]),
        key=select_key,
    )
    return hits[idx]


# Průměrná rychlost pro záložní odhad času jízdy (OSRM nedostupné)
_DOMESTIC_AVG_SPEED_KMH = 65.0


@st.cache_data(ttl=86400, show_spinner=False)
def get_driving_distance(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> tuple[float, bool, float | None, list[tuple[float, float]]]:
    """
    Silniční vzdálenost v km, doba jízdy v minutách a body trasy (OSRM).
    Vrací (km, použito_osrm, minuty | None, [(lat, lon), ...]).
    Při selhání API: haversine × 1,3, čas None a úsečka mezi konci.
    """
    url = (
        "https://router.project-osrm.org/route/v1/driving/"
        f"{lon1},{lat1};{lon2},{lat2}?overview=simplified&geometries=geojson"
    )
    try:
        resp = requests.get(url, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != "Ok":
            raise ValueError(str(data.get("message", "OSRM error")))
        routes = data.get("routes") or []
        if not routes:
            raise ValueError("OSRM: no routes")
        dist_km = float(routes[0]["distance"]) / 1000.0
        if dist_km <= 0:
            raise ValueError("OSRM: invalid distance")
        duration_min: float | None
        try:
            duration_min = float(routes[0]["duration"]) / 60.0
            if duration_min <= 0:
                duration_min = None
        except (KeyError, TypeError, ValueError):
            duration_min = None
        coords: list[tuple[float, float]] = []
        for point in (routes[0].get("geometry") or {}).get("coordinates") or []:
            if isinstance(point, (list, tuple)) and len(point) >= 2:
                coords.append((float(point[1]), float(point[0])))
        if len(coords) < 2:
            coords = [(lat1, lon1), (lat2, lon2)]
        return dist_km, True, duration_min, coords
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
        fallback_km = haversine_distance(lat1, lon1, lat2, lon2) * _DOMESTIC_ROAD_FACTOR
        return fallback_km, False, None, [(lat1, lon1), (lat2, lon2)]


def _log_route_key(start: dict, dest: dict) -> tuple:
    return (
        round(float(start["lat"]), 4),
        round(float(start["lon"]), 4),
        round(float(dest["lat"]), 4),
        round(float(dest["lon"]), 4),
    )


def _log_saved_route(start: dict | None, dest: dict | None):
    """Trasa z minulého běhu. Nový dotaz na OSRM formulář nezdrží."""
    saved = st.session_state.get("_log_route")
    if not start or not dest or not isinstance(saved, dict):
        return None
    if saved.get("key") != _log_route_key(start, dest):
        return None
    result = saved.get("result")
    if isinstance(result, tuple) and len(result) == 4:
        return result
    return None


def _format_drive_time(minutes: float | None) -> str:
    """Formát doby jízdy: '4 h 05 min' / '35 min' / '—'."""
    if minutes is None or minutes <= 0:
        return "—"
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


_VEHICLE_OSRM_TIME_FACTOR = {
    # Empirický koeficient pro smíšenou trasu (dálnice + I. třída + průjezdy).
    # Není to poměr 130/85. Čistá dálnice by byla asi 1,53, ve městě jede kamion skoro jako osobák.
    "truck": 1.22,
    "solo": 1.15,
    "van": 1.05,
}


def _transit_estimate(
    drive_min: float | None,
    *,
    border_h: float = 0.0,
    border_days: int = 0,
    wait_days: int = 0,
) -> dict:
    """
    Orientační doba přepravy: čistá jízda + pauzy AETR + nakládka/vykládka + hranice/čekání.
    AETR: 45 min pauza jen po 4,5 h jízdy v rámci jednoho dne (při 9 h je 1 pauza, druhá splývá s 11 h nočním klidem).
    """
    drive = max(0.0, float(drive_min or 0.0))
    border_days = max(0, int(border_days or 0))
    wait_days = max(0, int(wait_days or 0))
    delay_days = border_days + wait_days
    if delay_days:
        border_h = float(delay_days) * 24.0
    full_days, rem_min = divmod(drive, 540.0)
    breaks_count = int(full_days) + (1 if rem_min > 270.0 + 1e-6 else 0)
    breaks_min = breaks_count * 45.0
    handling_min = 120.0
    border_min = max(0.0, float(border_h or 0.0)) * 60.0
    drive_days = max(1, math.ceil(drive / (9.0 * 60.0))) if drive else 1
    overnight_min = max(0, drive_days - 1) * 11.0 * 60.0
    wheel_plus = handling_min + drive + breaks_min + border_min
    total_min = wheel_plus + overnight_min

    if delay_days:
        calendar_days = drive_days + delay_days
        when = "druhý den" if calendar_days == 2 else f"za {_days_cs(calendar_days)}"
    elif border_min < 60 and wheel_plus <= 12 * 60:
        calendar_days = 1
        when = "stejný den (po nakládce)"
    elif border_min < 60 and drive_days == 1 and wheel_plus <= 24 * 60:
        calendar_days = 1
        when = "do 24 hodin"
    else:
        calendar_days = max(
            drive_days + (1 if border_min >= 180 else 0),
            max(1, math.ceil(total_min / (24 * 60))),
        )
        if calendar_days <= 1:
            calendar_days = 2
        when = "druhý den" if calendar_days == 2 else f"za {_days_cs(calendar_days)}"

    if border_days and wait_days:
        border_bit = f"hranice TR/EU {_days_cs(border_days)} + čekání {_days_cs(wait_days)}"
    elif border_days:
        border_bit = f"hranice TR/EU {_days_cs(border_days)}"
    elif wait_days:
        border_bit = f"čekání {_days_cs(wait_days)}"
    elif border_min:
        border_bit = f"hranice {_format_drive_time(border_min)}"
    else:
        border_bit = None
    bits = [
        f"jízda {_format_drive_time(drive)}" if drive else None,
        f"pauzy AETR {_format_drive_time(breaks_min)}" if breaks_min else None,
        "nakládka/vykládka 2 h",
        border_bit,
        f"noční odpočinek {_format_drive_time(overnight_min)}" if overnight_min else None,
    ]
    detail = " · ".join(b for b in bits if b)
    moving_min = max(0.0, total_min - border_min)
    return {
        "drive_min": drive,
        "breaks_min": breaks_min,
        "handling_min": handling_min,
        "border_min": border_min,
        "overnight_min": overnight_min,
        "total_min": total_min,
        "moving_min": moving_min,
        "calendar_days": calendar_days,
        "when": when,
        "detail": detail,
        "border_days": border_days,
        "wait_days": wait_days,
    }


def _domestic_vehicle_key(v_type: str) -> str:
    if "Dodávka" in v_type:
        return "van"
    if "Sólo" in v_type:
        return "solo"
    return "truck"


def _domestic_normalize_vehicle_type(v_type: str) -> str:
    """Mapuje zastaralé názvy vozidel (např. sólo 9,5 t) na aktuální profil."""
    if v_type in _DOMESTIC_VEHICLE_PROFILES:
        return v_type
    if v_type in _DOMESTIC_SOLO_LEGACY_LABELS or "Sólo" in v_type:
        return _DOMESTIC_SOLO_LABEL
    if "Dodávka" in v_type:
        return "Plachtová dodávka (do 1,6 t)"
    if "Kamion" in v_type:
        return "Kamion (návěs 24t)"
    return _DOMESTIC_VEHICLE_ORDER[0]


def _domestic_vehicle_option_label(v_type: str) -> str:
    profile = _DOMESTIC_VEHICLE_PROFILES[v_type]
    return (
        f"{v_type} — max {format_num(profile['max_w'], 0)} kg / "
        f"{profile['max_l']:.1f} LDM"
    )


def _domestic_suggest_vehicle(weight_kg: float, ldm: float) -> str:
    """Nejmenší vozidlo z katalogu, které pojme váhu i LDM (dodávka → sólo → kamion)."""
    for v_type in reversed(_DOMESTIC_VEHICLE_ORDER):
        profile = _DOMESTIC_VEHICLE_PROFILES[v_type]
        if weight_kg <= profile["max_w"] and ldm <= profile["max_l"]:
            return v_type
    return _DOMESTIC_VEHICLE_ORDER[0]


def _logistics_vehicle_prices(
    weight_kg: float,
    ldm: float,
    dist_km: float | None,
    nafta_czk: float,
) -> dict[str, float]:
    """Cena zásilky na každém voze, který ji uveze. Bez trasy prázdné."""
    if dist_km is None or dist_km <= 0:
        return {}
    prices: dict[str, float] = {}
    for v_type in _DOMESTIC_VEHICLE_ORDER:
        profile = _DOMESTIC_VEHICLE_PROFILES[v_type]
        if weight_kg > profile["max_w"] or ldm > profile["max_l"]:
            continue
        rate = _diesel_adjusted_rate(profile["def_rate"], profile["l_per_100"], nafta_czk)
        quote = _domestic_compute_quote(
            dist_km, weight_kg, ldm, profile, rate, _domestic_vehicle_key(v_type),
        )
        price = quote.get("price_czk")
        if price is not None:
            prices[v_type] = float(price)
    return prices


def _pin_logistics_vehicle() -> None:
    st.session_state["log_vehicle_pinned"] = True


def _pin_logistics_rate(pin_key: str) -> None:
    """Ručně přepsaná sazba nebo cena nafty zůstane i po načtení nové pumpy."""
    st.session_state[pin_key] = True


def _domestic_capacity_info(
    weight_kg: float,
    ldm: float,
    profile: dict[str, float],
) -> dict[str, float | bool | str]:
    """Vytížení vozu — váha vs. LDM, včetně přetížení."""
    max_w, max_l = profile["max_w"], profile["max_l"]
    cap_w = weight_kg / max_w
    cap_l = ldm / max_l
    podil_kapacity = max(cap_w, cap_l)
    return {
        "podil_kapacity": podil_kapacity,
        "cap_pct": podil_kapacity * 100.0,
        "cap_w_pct": cap_w * 100.0,
        "cap_l_pct": cap_l * 100.0,
        "binding": "váha" if cap_w >= cap_l else "LDM",
        "overload": podil_kapacity > 1.0,
        "progress": min(1.0, podil_kapacity),
    }


def _domestic_compute_fix_fee(
    profile: dict[str, float],
    rate_czk_km: float,
) -> dict[str, float]:
    """
    Fixní složka = manipulace (nakládka/vykládka) + dojezd k regionálnímu hubu (km × sazba).
    U kamionu při 45 CZK/km: 600 + 30×45 ≈ 1 950 Kč (Metylovice → aglomerace ~30 km).
    """
    handling = profile.get("fix_handling", 0.0)
    hub_km = profile.get("fix_hub_km", 0.0)
    positioning = hub_km * rate_czk_km
    return {
        "fix_handling": handling,
        "fix_hub_km": hub_km,
        "fix_positioning": positioning,
        "fix_fee": handling + positioning,
    }


def _domestic_ltl_coefficient(
    podil_for_ltl: float,
    profile: dict[str, float],
    vehicle_key: str,
) -> float:
    """
    LTL koeficient dle typu vozidla (orientační tržní model CZ).
    Kamion: dokládka ^0,55 · sólo: ^0,42 · dodávka: min. 88 % km sazby (celý vůz).
    """
    floor = profile.get("ltl_floor", 0.5)
    if vehicle_key == "van":
        return max(floor, podil_for_ltl)
    exp = profile.get("ltl_exp", 0.55)
    return max(floor, podil_for_ltl ** exp)


def _render_domestic_capacity_bar(cap: dict[str, float | bool | str]) -> None:
    """Vizuální ukazatel vytížení vozidla."""
    pct = cap["cap_pct"]
    progress_val = cap["progress"]
    binding = cap["binding"]
    if cap["overload"]:
        st.progress(
            1.0,
            text=f"Vytížení vozu: {pct:.0f} % — PŘETÍŽENÍ",
        )
    else:
        st.progress(
            float(progress_val),
            text=f"Vytížení vozu: {pct:.0f} %",
        )
    st.caption(
        f"Váha {cap['cap_w_pct']:.0f} % · LDM {cap['cap_l_pct']:.0f} % · "
        f"limituje: **{binding}**"
    )


def _render_domestic_price_breakdown(quote: dict) -> None:
    """Vizuální rozpad ceny: fixní složky (manipulace + přistavení) vs LTL km složka."""
    price_czk = quote.get("price_czk")
    if not quote.get("price_valid") or price_czk is None or price_czk <= 0:
        return

    parts = [
        ("Manipulace", float(quote.get("fix_handling", 0.0)), "#64748b"),
        ("Přistavení k hubu", float(quote.get("fix_positioning", 0.0)), "#94a3b8"),
        ("Kilometrová složka (LTL)", float(quote.get("km_part", 0.0)), "#0D6EFD"),
    ]
    model_total = sum(v for _, v, _ in parts)
    price = float(price_czk)
    if price > model_total + 0.5:
        parts.append(("Dorovnání na min. cenu", price - model_total, "#f59e0b"))

    fig = go.Figure()
    for name, val, color in parts:
        if val <= 0:
            continue
        pct = val / price * 100.0
        fig.add_trace(go.Bar(
            y=[""],
            x=[val],
            name=name,
            orientation="h",
            marker=dict(color=color),
            text=f"{pct:.0f} %",
            textposition="inside",
            insidetextanchor="middle",
            textfont=dict(family="IBM Plex Mono, monospace", size=11, color="#ffffff"),
            hovertemplate=f"<b>{name}</b>: %{{x:,.0f}} CZK ({pct:.0f} %)<extra></extra>",
        ))

    fig.update_layout(
        separators=_PLOT_SEPARATORS,
        barmode="stack",
        height=120,
        margin=dict(l=10, r=10, t=10, b=10),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor=_PLOT_BG,
        showlegend=True,
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.15,
            xanchor="left",
            x=0,
            font=dict(family="IBM Plex Mono, monospace", size=10, color=_PLOT_TICK_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        xaxis=dict(visible=False, range=[0, price]),
        yaxis=dict(visible=False),
        hoverlabel=_HOVER_LABEL,
    )
    st.markdown("**Rozpad ceny — fixní vs kilometrová složka**")
    if _chart_table_selected("chart_view_domestic_price"):
        price_rows = [
            {
                "Složka": name,
                "CZK": format_num(val, 0),
                "Podíl": f"{val / price * 100:.0f} %",
            }
            for name, val, _color in parts
            if val > 0
        ]
        st.dataframe(pd.DataFrame(price_rows), use_container_width=True, hide_index=True)
    else:
        _show_plotly(fig, toolbar=False)
    fix_fee = float(quote.get("fix_fee", 0.0))
    km_part = float(quote.get("km_part", 0.0))
    st.caption(
        f"Fixní složka {format_num(fix_fee, 0)} CZK ({fix_fee / price * 100:.0f} %) · "
        f"kilometrová LTL složka {format_num(km_part, 0)} CZK ({km_part / price * 100:.0f} %)"
    )


def _domestic_compute_quote(
    dist_km: float,
    weight_kg: float,
    ldm: float,
    profile: dict[str, float],
    rate_czk_km: float,
    vehicle_key: str,
) -> dict[str, float | bool | str | None]:
    """Kapacita + cena k jednání; při přetížení cena None."""
    cap = _domestic_capacity_info(weight_kg, ldm, profile)
    overload = cap["overload"]
    podil_for_ltl = min(1.0, cap["podil_kapacity"])
    ltl_koef = _domestic_ltl_coefficient(podil_for_ltl, profile, vehicle_key)

    km_part = dist_km * rate_czk_km * ltl_koef
    fix_parts = _domestic_compute_fix_fee(profile, rate_czk_km)
    fix_fee = fix_parts["fix_fee"]
    min_price = profile.get("min_price", _DOMESTIC_MIN_PRICE_CZK)

    price_czk: float | None = None
    ftl_price: float | None = None
    if not overload:
        price_czk = max(min_price, km_part + fix_fee)
        ftl_price = max(min_price, dist_km * rate_czk_km + fix_fee)

    return {
        **cap,
        "ltl_koef": ltl_koef,
        "km_part": km_part,
        **fix_parts,
        "price_czk": price_czk,
        "ftl_price_czk": ftl_price,
        "price_valid": not overload,
    }


def _render_domestic_pallet_cheat_sheet() -> None:
    """Tahák — specifikace vozidel a tabulka palet 1–34."""
    with st.expander("ℹ️ Tahák: Počet EUR palet vs. Ložné metry (LDM)"):
        st.markdown(
            "**🚚 Typy vozidel a technické specifikace:**<br>"
            "• **Kamion (plachtový návěs 24 t):** délka 13,6 m · šířka 2,48 m · "
            "výška 2,7–3,0 m · **max 24 t / 13,6 LDM** · až 34 EUR palet<br>"
            "• **Sólo náklaďák (do 7,5 t):** délka cca 7,2 m · šířka 2,48 m · "
            "výška cca 2,7 m · **max 7,5 t / 7,2 LDM** · cca 18 EUR palet<br>"
            "• **Plachtová dodávka (do 1,6 t):** délka 4,2–4,8 m · šířka 2,2 m · "
            "výška 2,0–2,3 m · **max 1,6 t / 4,0 LDM** · 8–10 EUR palet<br><br>"
            "Počet EUR palet se sám přepočte na ložné metry: **1 paleta = 0,4 LDM**.",
            unsafe_allow_html=True,
        )


_DOMESTIC_CARGO_PRESETS = [
    "Kabel na dřevěných bubnech",
    "Kabel na dřevěných bubnech položených na paletách",
    "Vlastní popis",
]

_DOMESTIC_LOAD_CONTACT_KEYS = ["bez_kontaktu", "radim_kochan", "lukas_filak"]

_DOMESTIC_LOAD_CONTACTS: dict[str, dict[str, str]] = {
    "bez_kontaktu": {
        "label": "Bez kontaktu na nakládce",
        "name": "",
        "email": "",
        "phone": "",
    },
    "radim_kochan": {
        "label": "Radim Kocháň",
        "name": "Radim Kocháň",
        "email": "radim.kochan@pbcable.cz",
        "phone": "+420 605 497 552",
    },
    "lukas_filak": {
        "label": "Lukáš Filák",
        "name": "Lukáš Filák",
        "email": "lukas.filak@pbcable.cz",
        "phone": "+420 734 222 733",
    },
}


def _domestic_load_contact_display(key: str) -> str:
    """Text kontaktu na nakládce pro poptávku (prázdný = bez kontaktu)."""
    if key == "bez_kontaktu":
        return ""
    person = _DOMESTIC_LOAD_CONTACTS[key]
    return (
        f"{person['name']}\n"
        f"e-mail: {person['email']}\n"
        f"telefon: {person['phone']}"
    )


def _domestic_price_eur(price_czk: float | None) -> tuple[float | None, float | None]:
    """Převod CZK → EUR kurzem ČNB. Vrací (EUR, eur_czk)."""
    if price_czk is None:
        return None, None
    eur_czk = _get_eur_czk_rate(fetch_cnb_rates())
    if not eur_czk or eur_czk <= 0:
        return None, eur_czk
    return price_czk / eur_czk, eur_czk


def _render_domestic_shipment_form() -> dict:
    """Formulář zboží, termínů a kontaktu pro poptávku dopravy."""
    with st.expander("Poptávka pro dopravce", expanded=False):
        return _render_domestic_shipment_fields()


def _render_domestic_shipment_fields() -> dict:
    cargo_choice = st.selectbox(
        "Přepravované zboží",
        _DOMESTIC_CARGO_PRESETS,
        key="domestic_cargo_preset",
    )
    cargo_custom = ""
    if cargo_choice == "Vlastní popis":
        cargo_custom = st.text_area(
            "Vlastní popis zboží",
            placeholder="např. měděný drát na cívkách, 12 palet…",
            key="domestic_cargo_custom",
        ).strip()
        if not cargo_custom:
            st.warning("Doplňte vlastní popis zboží pro kompletní poptávku.")
    cargo_desc = cargo_custom if cargo_choice == "Vlastní popis" else cargo_choice

    pickup_mode = st.radio(
        "Termín nakládky",
        ["Možno hned", "Konkrétní termín"],
        horizontal=True,
        key="domestic_pickup_mode",
    )
    load_date = None
    unload_date = None
    if pickup_mode == "Konkrétní termín":
        today = now_prague().date()
        c_load, c_unload = st.columns(2)
        with c_load:
            load_date = st.date_input(
                "Datum nakládky",
                value=today,
                key="domestic_load_date",
            )
        with c_unload:
            unload_date = st.date_input(
                "Datum vykládky",
                value=today + timedelta(days=1),
                key="domestic_unload_date",
            )

    with st.expander("Kontakt na nakládce", expanded=False):
        load_contact_key = st.selectbox(
            "Osoba na nakládce",
            _DOMESTIC_LOAD_CONTACT_KEYS,
            format_func=lambda k: _DOMESTIC_LOAD_CONTACTS[k]["label"],
            key="domestic_load_contact_key",
        )
        if load_contact_key != "bez_kontaktu":
            person = _DOMESTIC_LOAD_CONTACTS[load_contact_key]
            st.caption(
                f"{person['email']} · {person['phone']}"
            )
        else:
            st.caption("V poptávce nebude uveden kontakt na nakládce.")

    load_contact_text = _domestic_load_contact_display(load_contact_key)

    unload_contact = st.text_input(
        "Kontakt na vykládce (volitelně)",
        placeholder="jméno, telefon, e-mail, časové okno…",
        key="domestic_unload_contact",
    )
    request_note = st.text_area(
        "Poznámka pro dopravce (volitelně)",
        placeholder="např. vazačná páska, pomoc s vykládkou, rampa…",
        key="domestic_request_note",
    )

    return {
        "cargo_desc": cargo_desc or "—",
        "pickup_mode": pickup_mode,
        "load_date": load_date,
        "unload_date": unload_date,
        "load_contact_key": load_contact_key,
        "load_contact_text": load_contact_text,
        "unload_contact": unload_contact.strip(),
        "request_note": request_note.strip(),
    }


def _format_domestic_transport_request(
    *,
    start_loc: dict,
    dest_loc: dict,
    v_type: str,
    weight_kg: float,
    ldm: float,
    eur_pallets: int,
    road_km: float,
    used_osrm: bool,
    shipment: dict,
    drive_min: float | None = None,
    transit: dict | None = None,
) -> str:
    """Sestaví text poptávky dopravy k odeslání dopravci (bez interní kalkulace)."""
    start_cc = start_loc.get("country", "CZ")
    dest_cc = dest_loc.get("country", "CZ")
    lines = [
        "POPTÁVKA DOPRAVY — pbcable s.r.o.",
        f"Vygenerováno: {now_prague().strftime('%d.%m.%Y %H:%M')}",
        "",
        "Dobrý den,",
        "poptáváme přepravu níže uvedené zásilky. Prosíme o zaslání cenové nabídky "
        "a potvrzení volné kapacity vozidla.",
        "",
        "── Trasa ──",
        f"Nakládka: {start_loc['display_name']} ({start_cc})",
        f"Vykládka: {dest_loc['display_name']} ({dest_cc})",
        f"Vzdálenost: cca {format_num(road_km, 0)} km"
        + (" (OSRM)" if used_osrm else " (odhad)"),
    ]
    if drive_min:
        lines.append(f"Čistá jízda: {_format_drive_time(drive_min)}")
    if transit:
        lines.append(
            f"Orientační doba na cestě: {_format_drive_time(transit.get('moving_min'))} "
            f"— {transit.get('when')}"
        )
        if transit.get("detail"):
            lines.append(f"Skladba času: {transit['detail']}")
    lines.extend([
        "",
        "── Náklad ──",
        f"Požadovaný typ vozidla: {v_type}",
        f"Zboží: {shipment['cargo_desc']}",
        f"Hmotnost: {format_num(weight_kg, 0)} kg",
        f"Ložné metry: {ldm:.1f} LDM",
    ])
    if eur_pallets > 0:
        lines.append(f"EUR palety: {eur_pallets} ks")
    lines.extend([
        "",
        "── Termíny ──",
    ])
    if shipment["pickup_mode"] == "Možno hned":
        lines.append("Nakládka: možno ihned / dle dohody")
        lines.append("Vykládka: dle dohody")
    else:
        if shipment["load_date"]:
            lines.append(f"Datum nakládky: {shipment['load_date'].strftime('%d.%m.%Y')}")
        if shipment["unload_date"]:
            lines.append(f"Datum vykládky: {shipment['unload_date'].strftime('%d.%m.%Y')}")
    if shipment.get("load_contact_text"):
        lines.extend(["", "── Kontakt na nakládce ──", shipment["load_contact_text"]])
    elif shipment.get("load_contact_key") == "bez_kontaktu":
        lines.extend(["", "── Kontakt na nakládce ──", "Bez uvedeného kontaktu"])
    if shipment["unload_contact"]:
        lines.extend(["", "── Kontakt na vykládce ──", shipment["unload_contact"]])
    if shipment["request_note"]:
        lines.extend(["", "── Poznámka ──", shipment["request_note"]])

    lines.append("")
    lines.append("Předem děkujeme za Vaši nabídku a zprávu o dostupnosti.")
    lines.append("S pozdravem,")
    lines.append("Nákupní a logistické oddělení pbcable s.r.o.")
    return "\n".join(lines)


_LOG_QUOTES_KEY = "pbcable_log_quotes"
_LOG_QUOTES_MAX = 40


def _parse_log_quotes(raw) -> list[dict]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict) and item.get("start") and item.get("dest") and item.get("ltl") is not None:
            out.append(item)
    return out[:_LOG_QUOTES_MAX]


def _log_quotes() -> list[dict]:
    """Historie z tohoto prohlížeče. Než doběhne úložiště, nesmí se přepsat prázdným seznamem."""
    if st.session_state.get("_log_quotes_hydrated") and isinstance(st.session_state.get("_log_quotes"), list):
        return st.session_state["_log_quotes"]
    store = st.session_state.get("pbcable_theme_store")
    if not isinstance(store, dict):
        return []
    loaded = bool(st.session_state.get("_theme_boot")) and bool(store)
    if _LOG_QUOTES_KEY not in store and not loaded:
        return []
    rows = _parse_log_quotes(store.get(_LOG_QUOTES_KEY))
    st.session_state["_log_quotes"] = rows
    st.session_state["_log_quotes_hydrated"] = True
    return rows


def _quote_signature(row: dict) -> tuple:
    return (
        row.get("start"),
        row.get("dest"),
        row.get("km"),
        row.get("vehicle"),
        row.get("kg"),
        row.get("ldm"),
        row.get("pallets"),
        row.get("diesel"),
        row.get("rate"),
        row.get("border_days"),
        row.get("ltl"),
        row.get("ftl"),
        row.get("deal_eur"),
    )


def _write_log_quotes(rows: list[dict]) -> None:
    rows = rows[:_LOG_QUOTES_MAX]
    st.session_state["_log_quotes"] = rows
    st.session_state["_log_quotes_hydrated"] = True
    store = st.session_state.get("pbcable_theme_store")
    if isinstance(store, dict):
        store[_LOG_QUOTES_KEY] = rows
    try:
        from streamlit_local_storage import _st_local_storage
    except Exception:
        return
    _st_local_storage(
        method="setItem",
        itemKey=_LOG_QUOTES_KEY,
        itemValue=rows,
        key="set_pbcable_log_quotes",
    )


def _remember_log_quote(row: dict) -> bool:
    """Uloží kalkulaci, když stejná trasa se stejnou naftou a cenou ještě v historii není."""
    rows = list(_log_quotes())
    sig = _quote_signature(row)
    if any(_quote_signature(old) == sig for old in rows):
        return False
    rows.insert(0, row)
    _write_log_quotes(rows)
    return True


def _clear_log_quotes() -> None:
    _write_log_quotes([])


def _format_log_quote_line(row: dict) -> str:
    vehicle = str(row.get("vehicle") or "").split("(")[0].strip()
    head = " · ".join(
        bit
        for bit in (
            str(row.get("saved") or ""),
            f"{row.get('start')} → {row.get('dest')}",
            f"{format_num(row.get('km'), 0)} km",
            vehicle,
            f"{format_num(row.get('kg'), 0)} kg",
            f"{format_num(row.get('ldm'), 1)} LDM",
        )
        if bit
    )
    diesel = f"nafta {format_num(row.get('diesel'), 2)} Kč/l"
    if row.get("diesel_date"):
        diesel += f" ({row['diesel_date']})"
    tail = [
        f"LTL {format_num(row.get('ltl'), 0)} CZK",
        f"FTL {format_num(row.get('ftl'), 0)} CZK",
    ]
    if row.get("deal_eur") is not None:
        tail = [
            f"jednání {format_num(row.get('deal_eur'), 0)} EUR",
            f"odhad LTL {format_num(row.get('ltl'), 0)} CZK",
            f"odhad FTL {format_num(row.get('ftl'), 0)} CZK",
        ]
    if row.get("ltl_eur") is not None and row.get("deal_eur") is None:
        tail.append(f"{format_num(row.get('ltl_eur'), 0)} / {format_num(row.get('ftl_eur'), 0)} EUR")
    tail.extend([diesel, f"sazba {format_num(row.get('rate'), 1)} Kč/km"])
    if row.get("when"):
        tail.append(str(row["when"]))
    border = int(row.get("border_days") or 0)
    if border:
        tail.append(f"hranice {_days_cs(border)}")
    return head + "  \n" + " · ".join(tail)


def _render_log_quote_history() -> None:
    rows = _log_quotes()
    st.markdown("**Uložené kalkulace**")
    st.caption(
        "Po výpočtu se trasa uloží sama, s cenou a naftou z toho dne. "
        "Drží se v tomto prohlížeči. Na GitHub ani do poptávky pro dopravce se neposílá."
    )
    if not rows:
        return
    visible = rows[:12]
    older = rows[12:]
    for row in visible:
        st.markdown(_format_log_quote_line(row))
    if older:
        with st.expander(f"Starší kalkulace ({len(older)})"):
            for row in older:
                st.markdown(_format_log_quote_line(row))
    if st.button("Vymazat uložené kalkulace", key="log_quotes_clear"):
        _clear_log_quotes()
        st.rerun()


@st.fragment
def _logistics_quote_panel() -> None:
    """Váha, sazba a cena. Změna čísel znovu nekreslí mapu."""
    start_loc = st.session_state.get("_log_start_loc")
    dest_loc = st.session_state.get("_log_dest_loc")
    scope = st.session_state.get("_log_scope") or "czsk"
    carrier_eur = 0.0
    toll_eur = 0.0
    wait_eur_day = 0.0
    wait_days = 0
    saved_route = (
        _log_saved_route(start_loc, dest_loc) if start_loc and dest_loc else None
    )

    col_form, col_result = st.columns([1, 1])
    with col_form:
        with st.container(border=True):
            start_cc = str((start_loc or {}).get("country") or "")
            dest_cc = str((dest_loc or {}).get("country") or "")
            involves_tr = "TR" in {start_cc.upper(), dest_cc.upper()}
            border_days = 0
            if involves_tr:
                border_days = int(st.number_input(
                    "Čekání na hranici TR/EU (dny)",
                    min_value=0,
                    max_value=14,
                    value=3,
                    step=1,
                    key="logistics_tr_border_days",
                    help=(
                        "Kapıkule / Kapitan Andreevo. Fronta se mění, často 2–5 dní. "
                        "Tyhle dny se přičtou k jízdě. Nula = bez čekání."
                    ),
                ))
                st.caption(
                    "Odhad příjezdu = dny jízdy + tohle čekání. "
                    "Dny se násobí sazbou čekání v ceně k jednání."
                )
            elif scope == "intl":
                st.caption(
                    "Výchozí cena se počítá ze silničních kilometrů a nafty. "
                    "Mýto, čekání nebo pevnou nabídku dopravce můžete doplnit níže."
                )

            st.markdown("#### Parametry nákladu a vozidla")
            waha = st.number_input(
                "Váha (kg)",
                min_value=1.0,
                value=24000.0,
                step=50.0,
                key="log_cargo_kg",
            )

            eur_pallets = st.number_input(
                "Počet EUR palet (volitelně)",
                min_value=0,
                max_value=34,
                value=0,
                step=1,
                key="log_cargo_pallets",
            )
            if eur_pallets > 0:
                ldm_auto = float(eur_pallets) * _DOMESTIC_LDM_PER_EUR_PALLET
                ldm = ldm_auto
                st.number_input(
                    "Ložné metry (LDM)",
                    min_value=0.1,
                    value=ldm_auto,
                    step=0.1,
                    format="%.1f",
                    disabled=True,
                    key=f"log_cargo_ldm_pallet_{eur_pallets}",
                    help=f"Automaticky: {eur_pallets} palet × 0,4 LDM = {ldm_auto:.1f} LDM",
                )
            else:
                ldm = st.number_input(
                    "Ložné metry (LDM)",
                    min_value=0.1,
                    value=6.0,
                    step=0.1,
                    format="%.1f",
                    key="log_cargo_ldm",
                )

            saved_route = _log_saved_route(start_loc, dest_loc)
            pick_km = float(saved_route[0]) if saved_route else None
            diesel_now = fetch_mbenzin_diesel()
            nafta_for_pick = float(diesel_now["czk"]) if diesel_now else float(_DIESEL_BASE_CZK)
            # Pokud uživatel ručně přepsal cenu nafty u aktuálního vozu, použijeme ji i pro porovnání vozidel
            prev_v = st.session_state.get("domestic_v_type_selector_v75")
            if prev_v in _DOMESTIC_VEHICLE_ORDER:
                prev_vi = _DOMESTIC_VEHICLE_ORDER.index(prev_v)
                if st.session_state.get(f"log_diesel_pinned_v{prev_vi}") and f"log_diesel_v{prev_vi}" in st.session_state:
                    nafta_for_pick = float(st.session_state[f"log_diesel_v{prev_vi}"])
            vehicle_prices = _logistics_vehicle_prices(float(waha), float(ldm), pick_km, nafta_for_pick)
            if vehicle_prices:
                recommended_v = min(vehicle_prices, key=vehicle_prices.get)
            else:
                recommended_v = _domestic_suggest_vehicle(float(waha), float(ldm))
            cargo_sig = (round(float(waha)), round(float(ldm), 1), None if pick_km is None else round(pick_km))
            if st.session_state.get("log_vehicle_sig") != cargo_sig:
                st.session_state["log_vehicle_sig"] = cargo_sig
                st.session_state["log_vehicle_pinned"] = False
            if (
                not st.session_state.get("log_vehicle_pinned")
                and recommended_v in _DOMESTIC_VEHICLE_ORDER
            ):
                st.session_state["domestic_v_type_selector_v75"] = recommended_v
            v_type_raw = st.selectbox(
                "Druh vozidla",
                _DOMESTIC_VEHICLE_ORDER,
                format_func=_domestic_vehicle_option_label,
                key="domestic_v_type_selector_v75",
                on_change=_pin_logistics_vehicle,
                help=f"Sólo: pevný limit {_DOMESTIC_SOLO_MAX_KG:.0f} kg (7,5 t). "
                "Při změně váhy nebo LDM se rovnou vybere nejlevnější vůz, který náklad uveze.",
            )
            v_type = _domestic_normalize_vehicle_type(v_type_raw)
            profile = _DOMESTIC_VEHICLE_PROFILES[v_type]
            max_w = profile["max_w"]
            max_l = profile["max_l"]
            def_rate = profile["def_rate"]
            vehicle_key = _domestic_vehicle_key(v_type)
            v_idx = _DOMESTIC_VEHICLE_ORDER.index(v_type)
            if vehicle_prices and recommended_v in vehicle_prices:
                bits = [
                    f"{name.split('(')[0].strip()} {format_num(price, 0)} Kč"
                    for name, price in sorted(vehicle_prices.items(), key=lambda item: item[1])
                ]
                if v_type == recommended_v:
                    st.caption("Nejlevnější vůz pro tuhle váhu a trasu: " + " · ".join(bits))
                else:
                    st.info(
                        f"Levněji vychází **{recommended_v}** "
                        f"({format_num(vehicle_prices[recommended_v], 0)} Kč). "
                        "Nechávám vámi vybraný vůz. Změňte váhu a výběr se přepne sám. "
                        + " · ".join(bits)
                    )

            diesel = diesel_now
            l_per_100 = float(profile["l_per_100"])
            diesel_prefill = float(diesel["czk"]) if diesel else float(_DIESEL_BASE_CZK)
            diesel_key = f"log_diesel_v{v_idx}"
            diesel_pin = f"log_diesel_pinned_v{v_idx}"
            if st.session_state.pop(f"log_diesel_reset_pending_{v_idx}", False):
                st.session_state[diesel_pin] = False
            if not st.session_state.get(diesel_pin):
                st.session_state[diesel_key] = float(diesel_prefill)
            nafta_czk = st.number_input(
                "Cena nafty (Kč/l)",
                min_value=15.0,
                max_value=120.0,
                value=float(diesel_prefill),
                step=0.1,
                format="%.2f",
                key=diesel_key,
                on_change=_pin_logistics_rate,
                args=(diesel_pin,),
                help=(
                    "Předvyplněno z aktuální ceny nafty. Ručně zadaná cena zůstane, "
                    "i když se načte nová. Když se nenačte, počítá se ze 40 Kč/l."
                ),
            )
            fetched_differs = bool(diesel) and abs(float(nafta_czk) - diesel_prefill) >= 0.005
            if fetched_differs:
                st.caption(
                    f"Načtená nafta je {format_num(diesel_prefill, 2)} Kč/l. "
                    f"Vaše {format_num(float(nafta_czk), 2)} zůstává."
                )
                if st.button("Vzít načtenou naftu", key=f"log_diesel_reset_{v_idx}"):
                    st.session_state[diesel_pin] = False
                    st.session_state[f"log_diesel_reset_pending_{v_idx}"] = True
                    if _fragment_only_run():
                        st.rerun(scope="fragment")
                    st.rerun()
            suggested_rate = _diesel_adjusted_rate(def_rate, l_per_100, float(nafta_czk))
            rate_key = f"domestic_sazba_v{v_idx}"
            pin_key = f"domestic_sazba_pinned_v{v_idx}"
            if st.session_state.pop(f"log_rate_reset_pending_{v_idx}", False):
                st.session_state[pin_key] = False
            if not st.session_state.get(pin_key):
                st.session_state[rate_key] = float(suggested_rate)
            sazba = st.number_input(
                "Sazba za celé auto (CZK/km)",
                min_value=0.0,
                value=float(suggested_rate),
                step=0.1,
                format="%.1f",
                key=rate_key,
                on_change=_pin_logistics_rate,
                args=(pin_key,),
            )
            if st.button("Přepočítat sazbu z nafty", key=f"log_rate_reset_{v_idx}"):
                st.session_state[pin_key] = False
                st.session_state[f"log_rate_reset_pending_{v_idx}"] = True
                if _fragment_only_run():
                    st.rerun(scope="fragment")
                st.rerun()
            st.caption(
                f"Vzorec z nafty {format_num(nafta_czk, 2)} Kč/l dává {format_num(suggested_rate, 1)} Kč/km. "
                "Ručně přepsaná sazba zůstane, dokud nezmáčknete přepočet."
            )
            st.session_state["_log_diesel_pub"] = (diesel, float(nafta_czk))

            carrier_eur = 0.0
            toll_eur = 0.0
            wait_eur_day = 0.0
            wait_days = int(border_days)
            if scope == "intl":
                st.markdown("#### Mýto, čekání a nabídka dopravce")
                carrier_eur = float(st.number_input(
                    "Nabídka dopravce (EUR, 0 = počítat ze silnice)",
                    min_value=0.0,
                    value=0.0,
                    step=50.0,
                    format="%.0f",
                    key="logistics_carrier_eur",
                    help="Nechte 0 a cena se spočítá ze silničních kilometrů a nafty. Při zadání částky > 0 se vezme nabídka dopravce.",
                ))
                toll_eur = float(st.number_input(
                    "Mýto a poplatky (EUR)",
                    min_value=0.0,
                    value=0.0,
                    step=10.0,
                    format="%.0f",
                    key="logistics_toll_eur",
                ))
                wait_eur_day = float(st.number_input(
                    "Čekání (EUR/den)",
                    min_value=0.0,
                    value=0.0,
                    step=10.0,
                    format="%.0f",
                    key="logistics_wait_eur_day",
                    help="Krátí se dny na hranici. U Turecka jsou to dny z pole nahoře.",
                ))
                if not involves_tr:
                    wait_days = int(st.number_input(
                        "Dny čekání",
                        min_value=0,
                        max_value=14,
                        value=0,
                        step=1,
                        key="logistics_wait_days",
                    ))

            _render_domestic_pallet_cheat_sheet()
            shipment_form = _render_domestic_shipment_form()

    with col_result:
        if not saved_route:
            st.caption("Cena se doplní po výběru obou adres.")
        else:
            road_km, used_osrm, drive_min, _route_coords = saved_route
            dist_help = (
                "Reálná silniční trasa (OSRM)"
                if used_osrm
                else "Záložní odhad: vzdušná vzdálenost × 1,3 (OSRM nedostupné)"
            )
            if drive_min is not None:
                speed_k = _VEHICLE_OSRM_TIME_FACTOR.get(vehicle_key, 1.2)
                drive_min = float(drive_min) * speed_k
                eta_help = (
                    f"Čistá jízda dle OSRM ×{speed_k:.2f} pro {v_type}. "
                    "Empirický koeficient smíšené trasy, ne poměr 130/85. "
                    "Bez pauz AETR, nakládky a hranice."
                )
            else:
                drive_min = road_km / _DOMESTIC_AVG_SPEED_KMH * 60.0
                eta_help = (
                    f"Záložní odhad jízdy: {format_num(road_km, 0)} km ÷ "
                    f"{_DOMESTIC_AVG_SPEED_KMH:.0f} km/h (OSRM čas nedostupný)"
                )
            extra_wait_days = int(wait_days) if (scope == "intl" and not involves_tr) else 0
            transit = _transit_estimate(drive_min, border_days=border_days, wait_days=extra_wait_days)
            dist = road_km
            quote = _domestic_compute_quote(
                dist, waha, ldm, profile, sazba, vehicle_key
            )
            st.markdown("**Vytížení vozidla**")
            _render_domestic_capacity_bar(quote)

            if quote["overload"]:
                st.error(
                    f"🚨 POZOR: Náklad přesahuje kapacitu vozidla **{v_type}**! "
                    f"(Využití {quote['cap_pct']:.0f} % · max {format_num(max_w, 0)} kg / {max_l} LDM). "
                    f"Zvolte větší vozidlo nebo snižte náklad. **Cenu nelze spočítat.**",
                    icon="🚨",
                )
            else:
                gap = abs(float(quote["cap_w_pct"]) - float(quote["cap_l_pct"]))
                if gap >= 20:
                    st.info(
                        f"Váha je na {float(quote['cap_w_pct']):.0f} % a ložné metry na "
                        f"{float(quote['cap_l_pct']):.0f} %. Cenu táhne {quote['binding']}."
                    )
                if (
                    vehicle_key == "truck"
                    and float(waha) >= 0.9 * float(max_w)
                    and float(ldm) + 0.05 < float(max_l)
                ):
                    st.caption(
                        f"Váha plní celé auto. {float(ldm):.1f} LDM cenu nesnižuje. "
                        f"Celý návěs je {float(max_l):.1f} LDM."
                    )

            ltl_koef = quote["ltl_koef"]
            cap_pct = quote["cap_pct"]
            price_czk = quote["price_czk"]

            t1, t2 = st.columns(2)
            t3, t4 = st.columns(2)
            t1.metric(
                "Vzdálenost silniční",
                f"{format_num(road_km, 0)} km",
                help=dist_help,
            )
            t2.metric(
                "Čistá jízda",
                _format_drive_time(drive_min),
                help=eta_help,
            )
            t3.metric(
                "Doba na cestě",
                _format_drive_time(transit["moving_min"]),
                help=transit["detail"],
            )
            t4.metric(
                "Na místě orientačně",
                transit["when"],
                help=(
                    "Nakládka + jízda (max 9 h / den) + pauzy řidiče "
                    "+ dny čekání na hranici TR/EU. Není slib dopravce."
                ),
            )
            st.caption(transit["detail"])

            price_eur, eur_czk = _domestic_price_eur(price_czk)
            ftl_price = quote.get("ftl_price_czk")
            ftl_eur, _eur_rate = _domestic_price_eur(ftl_price)
            if eur_czk is None:
                eur_czk = _eur_rate
            eur_help = (
                f"Kurz ČNB {eur_czk:.4f} CZK/EUR"
                if eur_czk
                else "Kurz ČNB EUR/CZK není k dispozici"
            )
            deal_eur = None
            wait_eur = float(wait_eur_day) * int(wait_days)
            extra_eur = float(toll_eur) + wait_eur
            extra_czk = (extra_eur * eur_czk) if eur_czk else 0.0
            # Mýto a čekání u mezinárodní dokládky jedou stejným LTL koeficientem jako kilometrová sazba, ne čistým podílem palet.
            ltl_extra_eur = extra_eur * float(ltl_koef)
            ltl_extra_czk = extra_czk * float(ltl_koef)
            intl_ltl_eur = ((price_eur + ltl_extra_eur) if price_eur is not None else None) if (scope == "intl" and quote["price_valid"] and price_czk is not None) else price_eur
            intl_ftl_eur = ((ftl_eur + extra_eur) if ftl_eur is not None else None) if (scope == "intl" and quote["price_valid"] and ftl_price is not None) else ftl_eur
            intl_ltl_czk = (price_czk + ltl_extra_czk) if (scope == "intl" and quote["price_valid"] and price_czk is not None) else price_czk
            intl_ftl_czk = ((ftl_price + extra_czk) if ftl_price is not None else None) if (scope == "intl" and quote["price_valid"] and ftl_price is not None) else ftl_price
            if scope == "intl" and float(carrier_eur) > 0:
                deal_eur = float(carrier_eur) + extra_eur
            if quote["price_valid"] and intl_ltl_czk is not None:
                quote_row = {
                    "saved": now_prague().strftime("%d. %m. %Y %H:%M"),
                    "start": str((start_loc or {}).get("display_name") or "").split(",")[0].strip(),
                    "dest": str((dest_loc or {}).get("display_name") or "").split(",")[0].strip(),
                    "km": int(round(float(road_km))),
                    "vehicle": str(v_type).split("(")[0].strip(),
                    "kg": int(round(float(waha))),
                    "ldm": round(float(ldm), 1),
                    "pallets": int(eur_pallets),
                    "diesel": round(float(nafta_czk), 2),
                    "diesel_date": str((diesel or {}).get("date") or ""),
                    "rate": round(float(sazba), 1),
                    "border_days": int(border_days) + int(extra_wait_days),
                    "ltl": int(round(float(intl_ltl_czk))),
                    "ftl": int(round(float(intl_ftl_czk))) if intl_ftl_czk else None,
                    "ltl_eur": None if intl_ltl_eur is None else int(round(float(intl_ltl_eur))),
                    "ftl_eur": None if intl_ftl_eur is None else int(round(float(intl_ftl_eur))),
                    "when": str(transit.get("when") or ""),
                }
                if deal_eur is not None:
                    quote_row["deal_eur"] = int(round(deal_eur))
                _remember_log_quote(quote_row)
            if scope == "intl":
                if float(carrier_eur) > 0:
                    deal_czk = deal_eur * eur_czk if (deal_eur is not None and eur_czk) else None
                    d1, d2 = st.columns(2)
                    d1.metric(
                        "Cena dopravce celkem",
                        f"{format_num(deal_eur, 0)} EUR",
                        help="Zadaná nabídka dopravce + mýto a poplatky + čekání.",
                    )
                    d2.metric(
                        "V korunách",
                        f"{format_num(deal_czk, 0)} Kč" if deal_czk is not None else "—",
                        help=eur_help,
                    )
                    st.caption(
                        f"Nabídka {format_num(carrier_eur, 0)} EUR + mýto {format_num(toll_eur, 0)} EUR "
                        f"+ čekání {format_num(wait_eur_day, 0)} EUR/den × {int(wait_days)} dní."
                    )
                    if quote["price_valid"] and price_czk is not None:
                        est_eur_txt = f"{format_num(price_eur, 0)} EUR · " if price_eur is not None else ""
                        st.caption(
                            f"Srovnání s odhadem ze silnice a nafty (bez mýta a čekání): "
                            f"{est_eur_txt}{format_num(price_czk, 0)} Kč."
                        )
                elif quote["price_valid"] and price_czk is not None:
                    p_eur, p_ftl_eur = st.columns(2)
                    p_czk, p_ftl = st.columns(2)
                    p_eur.metric(
                        "Odhad zásilky (LTL v EUR)",
                        f"{format_num(intl_ltl_eur, 0)} EUR" if intl_ltl_eur is not None else "—",
                        help="Odhad ze silničních kilometrů a nafty + zadané mýto a čekání.",
                    )
                    p_ftl_eur.metric(
                        "Celé auto (FTL v EUR)",
                        f"{format_num(intl_ftl_eur, 0)} EUR" if intl_ftl_eur is not None else "—",
                        help="Celý vůz ze silničních kilometrů a nafty + zadané mýto a čekání.",
                    )
                    p_czk.metric(
                        "Odhad zásilky (CZK)",
                        f"{format_num(intl_ltl_czk, 0)} Kč",
                        help=eur_help,
                    )
                    p_ftl.metric(
                        "Celé auto (CZK)",
                        f"{format_num(intl_ftl_czk, 0)} Kč" if intl_ftl_czk is not None else "—",
                        help=eur_help,
                    )
                    if extra_eur > 0:
                        st.caption(
                            f"Mýto {format_num(toll_eur, 0)} EUR + čekání {format_num(wait_eur, 0)} EUR "
                            f"({format_num(wait_eur_day, 0)} EUR/den × {int(wait_days)} dní): "
                            f"u FTL 100 % ({format_num(extra_eur, 0)} EUR), u LTL stejný koeficient jako u kilometrů "
                            f"({float(ltl_koef) * 100:.0f} %, {format_num(ltl_extra_eur, 0)} EUR). "
                            "Není to čistý podíl palet. Pevnou nabídku dopravce zadejte vlevo."
                        )
                    else:
                        st.caption(
                            "Odhad ze silničních kilometrů a dnešní nafty (mýto a čekání jsou zatím 0 EUR). "
                            "Mýto mimo ČR, sazbu za čekání nebo pevnou nabídku dopravce můžete doplnit vlevo."
                        )
                else:
                    st.warning("Vozidlo je na tuhle váhu nebo ložné metry malé. Vyberte větší vůz nebo zadejte nabídku dopravce.")
                if vehicle_key == "van" and quote["price_valid"]:
                    st.caption("Dodávka se v tom odhadu cení skoro jako celé auto, nejméně z 88 % kilometrů.")
            else:
                p_czk, p_ftl = st.columns(2)
                p_eur, p_ftl_eur = st.columns(2)
                if quote["price_valid"] and price_czk is not None:
                    p_czk.metric(
                        "LTL — tahle zásilka",
                        f"{format_num(price_czk, 0)} CZK",
                        help="Dokládka: z kilometrů se platí víc než samotný podíl nákladu. K tomu nakládka a dojezd.",
                    )
                    p_ftl.metric(
                        "FTL — celé auto",
                        f"{format_num(ftl_price, 0)} CZK" if ftl_price else "—",
                        help="Stejná trasa, vůz naplněný. Srovnání, jestli se LTL ještě vyplatí.",
                    )
                    p_eur.metric(
                        "LTL v EUR",
                        f"{format_num(price_eur, 0)} EUR" if price_eur is not None else "—",
                        help=eur_help,
                    )
                    p_ftl_eur.metric(
                        "FTL v EUR",
                        f"{format_num(ftl_eur, 0)} EUR" if ftl_eur is not None else "—",
                        help=eur_help,
                    )
                    if ftl_price and float(cap_pct) < 98:
                        share = float(price_czk) / float(ftl_price) * 100.0
                        st.caption(
                            f"Vytížení {float(cap_pct):.0f} % (limituje {quote['binding']}). "
                            f"LTL z kilometrů bere {float(ltl_koef) * 100:.0f} %, ne jen podíl nákladu. "
                            f"Tahle zásilka je {share:.0f} % ceny celého auta na stejné trase."
                        )
                        if share >= 80:
                            st.info(
                                "Tahle zásilka vychází skoro jako celé auto. Vezměte celé auto."
                            )
                    else:
                        st.caption(f"Vytížení {float(cap_pct):.0f} %. Cena je za celé auto.")
                    if vehicle_key == "van":
                        st.caption("Dodávka se cení skoro jako celé auto, nejméně z 88 % kilometrů.")
                    _render_domestic_price_breakdown(quote)
                else:
                    p_czk.metric("LTL — tahle zásilka", "—")
                    p_ftl.metric("FTL — celé auto", "—")
                    p_eur.metric("LTL v EUR", "—")
                    p_ftl_eur.metric("FTL v EUR", "—")
                    st.caption("Cena není k dispozici — přetížení vozidla.")

            request_text = _format_domestic_transport_request(
                start_loc=start_loc,
                dest_loc=dest_loc,
                v_type=v_type,
                weight_kg=waha,
                ldm=ldm,
                eur_pallets=int(eur_pallets),
                road_km=road_km,
                used_osrm=used_osrm,
                shipment=shipment_form,
                drive_min=drive_min,
                transit=transit,
            )
            st.markdown("---")
            st.markdown("**📋 Text poptávky pro dopravce (generováno automaticky)**")
            st.code(request_text, language="text")
            st.download_button(
                label="⬇️ Stáhnout poptávku jako textový soubor (.txt)",
                data=request_text.encode("utf-8-sig"),
                file_name=f"poptavka_dopravy_{now_prague().strftime('%Y-%m-%d')}.txt",
                mime="text/plain",
                use_container_width=True,
            )

    _render_log_quote_history()


@st.fragment
def render_domestic_logistics() -> None:
    """Kalkulačka silniční přepravy — ČR/SK i zahraničí (Turecko, EU)."""
    section_header("🚛", t("Logistika — kalkulačka přepravy"))
    log_health_slot = st.empty()
    log_health: dict = {"diesel": None, "typed": None, "route": None}

    scope = st.radio(
        "Oblast trasy",
        ("czsk", "intl"),
        format_func=lambda v: (
            "ČR a Slovensko" if v == "czsk" else "Zahraničí — Turecko, EU…"
        ),
        horizontal=True,
        key="logistics_scope",
    )
    countries = _LOGISTICS_CZSK if scope == "czsk" else _LOGISTICS_INTL
    if scope == "czsk":
        start_default, dest_default = "Metylovice", ""
        place_hint = "např. Metylovice, Košice, Senec, Praha 1, 040 01"
    else:
        start_default, dest_default = "Gebze", "Metylovice"
        place_hint = "např. Gebze, Istanbul, Denizli, Bursa, Wien, Budapest"

    col_form, col_result = st.columns([1, 1])

    with col_form:
        with st.container(border=True):
            start_loc = _render_location_search(
                t("Odkud (Start)"),
                f"log_start_q_{scope}",
                f"log_start_s_{scope}",
                default_query=start_default,
                countries=countries,
                placeholder=place_hint,
            )
            dest_loc = _render_location_search(
                t("Kam (Cíl)"),
                f"log_dest_q_{scope}",
                f"log_dest_s_{scope}",
                default_query=dest_default,
                countries=countries,
                placeholder=place_hint,
            )


    st.session_state["_log_start_loc"] = start_loc
    st.session_state["_log_dest_loc"] = dest_loc
    st.session_state["_log_scope"] = scope

    with col_result:
        if not start_loc or not dest_loc:
            st.info("Vyberte startovní a cílovou adresu pro výpočet a náhled poptávky.")
        else:
            route_key = _log_route_key(start_loc, dest_loc)
            known_route = _log_saved_route(start_loc, dest_loc)
            if known_route:
                road_km, used_osrm, drive_min, route_coords = known_route
            else:
                with st.spinner("Počítám silniční trasu (OSRM)…"):
                    road_km, used_osrm, drive_min, route_coords = get_driving_distance(
                        start_loc["lat"], start_loc["lon"], dest_loc["lat"], dest_loc["lon"],
                    )
                st.session_state["_log_route"] = {
                    "key": route_key,
                    "result": (road_km, used_osrm, drive_min, route_coords),
                }
            log_health["route"] = (bool(used_osrm), float(road_km))


            start_short = start_loc["display_name"].split(",")[0].strip()
            dest_short = dest_loc["display_name"].split(",")[0].strip()
            start_cc = str(start_loc.get("country") or "CZ").upper()
            dest_cc = str(dest_loc.get("country") or "CZ").upper()
            start_lbl = _LOGISTICS_COUNTRY_LABEL.get(start_cc, start_cc)
            dest_lbl = _LOGISTICS_COUNTRY_LABEL.get(dest_cc, dest_cc)
            st.markdown(
                "<div style='background:rgba(77,159,255,0.10); padding:12px; border-radius:10px; "
                "border:1px solid rgba(77,159,255,0.28); border-left:4px solid #4D9FFF; margin-bottom:16px;'>"
                "<span style='font-family:Inter, system-ui, sans-serif; font-size:1.1rem; "
                "font-weight:700;' class='route-banner-title'>"
                f"📍 {html.escape(start_short)} "
                f"<span class='route-banner-sub' style='font-size:0.85rem;'>"
                f"({html.escape(start_lbl)} · PSČ: {html.escape(str(start_loc.get('postcode', 'N/A')))})</span> "
                f"&nbsp;➡️&nbsp; "
                f"{html.escape(dest_short)} "
                f"<span class='route-banner-sub' style='font-size:0.85rem;'>"
                f"({html.escape(dest_lbl)} · PSČ: {html.escape(str(dest_loc.get('postcode', 'N/A')))})</span>"
                "</span></div>",
                unsafe_allow_html=True,
            )

            route_lats = [c[0] for c in route_coords]
            route_lons = [c[1] for c in route_coords]
            route_fig = _new_osm_map(route_lats, route_lons, height=320)
            route_fig.add_trace(go.Scattermap(
                lat=route_lats,
                lon=route_lons,
                mode="lines",
                line=dict(width=10, color="#38BDF8"),
                opacity=0.28,
                name="Trasa — záře",
                showlegend=False,
                hoverinfo="skip",
            ))
            route_fig.add_trace(go.Scattermap(
                lat=route_lats,
                lon=route_lons,
                mode="lines",
                line=dict(width=4, color="#38BDF8"),
                name="Trasa",
                showlegend=False,
                hoverinfo="skip",
            ))
            route_fig.add_trace(go.Scattermap(
                lat=[route_lats[0], route_lats[-1]],
                lon=[route_lons[0], route_lons[-1]],
                mode="markers",
                marker=dict(size=14, color=["#0D6EFD", "#EF4444"]),
                hovertext=[start_short, dest_short],
                hoverinfo="text",
                name="Místa",
                showlegend=False,
            ))
            _show_plotly_map(route_fig)
            map_note = "silnice OSRM" if used_osrm else "úsečka, OSRM nedostupné"
            st.caption(f"Modrá nakládka · červená vykládka · {map_note}")


    _logistics_quote_panel()
    diesel_pub = st.session_state.get("_log_diesel_pub") or (None, None)
    route = log_health.get("route")
    pills = [_diesel_health(diesel_pub[0], diesel_pub[1])]
    if route:
        used_road, road = route
        if used_road:
            pills.append(("ok", "Trasa", f"silnice {format_num(road, 0)} km"))
        else:
            pills.append(("warn", "Trasa", f"vzdušná čára {format_num(road, 0)} km"))
    log_health_slot.markdown(_health_html(pills), unsafe_allow_html=True)

    st.markdown('<div class="section-divider"></div>', unsafe_allow_html=True)


# ──────────────────────────────────────────────────────────────────────────────
#  SEKCE: NÁSTROJE & TIPY (kalkulačky pro sklad / nákup / provoz)
# ──────────────────────────────────────────────────────────────────────────────

# Fill factor — IEC třídy lanění (MIN / GOLD střed / MAX)
# A_kov [mm²] = π × d²/4 × fill_factor
_FILL_FACTOR_ROWS: list[dict] = [
    {
        "cls": "Třída 1",
        "typ": "Plný (Solid — jeden drát)",
        "mat": "CU / AL",
        "min": 0.99, "gold": 1.00, "max": 1.00,
        "svg": "solid",
    },
    {
        "cls": "Třída 2",
        "typ": "Laněný (Nezhutněný)",
        "mat": "CU / AL",
        "min": 0.74, "gold": 0.77, "max": 0.80,
        "svg": "stranded",
    },
    {
        "cls": "Třída 2",
        "typ": "Laněný (Zhutněný — Compacted)",
        "mat": "CU / AL",
        "min": 0.85, "gold": 0.89, "max": 0.93,
        "svg": "compacted",
    },
    {
        "cls": "Třída 5",
        "typ": "Ohebný (Flexibilní)",
        "mat": "CU",
        "min": 0.72, "gold": 0.76, "max": 0.80,
        "svg": "flex5",
    },
    {
        "cls": "Třída 6",
        "typ": "Velmi ohebný (svařovací atd.)",
        "mat": "CU",
        "min": 0.65, "gold": 0.70, "max": 0.75,
        "svg": "flex6",
    },
]


def _fill_factor_cross_section_svg(kind: str, size: int = 120) -> str:
    """
    Schematický průřez vodiče (SVG) — solid / stranded / compacted / flex5 / flex6.
    Barevně Cu-odstín; mezery mezi dráty ukazují fill factor.
    """
    # měď: výplň + okraj; pozadí obálky
    fill, stroke, gap = "#C47A3A", "#8B5A2B", "#1A1F28"
    cx = cy = size / 2
    R = size * 0.42  # vnější obálka

    def wire(x: float, y: float, r: float, *, compact: bool = False) -> str:
        # compact = mírně „zmáčknutý“ elipsovitý tvar
        if compact:
            return (
                f'<ellipse cx="{x:.1f}" cy="{y:.1f}" rx="{r * 1.08:.1f}" ry="{r * 0.92:.1f}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="0.8"/>'
            )
        return (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="0.7"/>'
        )

    parts = [
        f'<svg viewBox="0 0 {size} {size}" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">',
        f'<circle cx="{cx}" cy="{cy}" r="{R + 2}" fill="{gap}" stroke="#2C3442" stroke-width="1.2"/>',
    ]

    if kind == "solid":
        parts.append(wire(cx, cy, R * 0.92))
    elif kind in ("stranded", "compacted"):
        compact = kind == "compacted"
        # 1 + 6 (7-drátové lano) — u compacted větší dráty = méně mezer
        r = R * (0.36 if compact else 0.30)
        ring = R * (0.62 if compact else 0.68)
        parts.append(wire(cx, cy, r, compact=compact))
        for i in range(6):
            ang = math.radians(60 * i - 90)
            parts.append(wire(cx + ring * math.cos(ang), cy + ring * math.sin(ang), r, compact=compact))
    elif kind == "flex5":
        # více menších drátů (≈ 1+6+12 styl, zjednodušeně náhodně-pravidelná mříž v kruhu)
        r = R * 0.155
        coords: list[tuple[float, float]] = [(cx, cy)]
        for ring_i, (n, rad) in enumerate([(6, 0.38), (12, 0.72)], start=1):
            for i in range(n):
                ang = math.radians(360 * i / n - 90 + (15 if ring_i == 2 else 0))
                coords.append((cx + R * rad * math.cos(ang), cy + R * rad * math.sin(ang)))
        for x, y in coords:
            parts.append(wire(x, y, r))
    else:  # flex6 — ještě jemnější dráty
        r = R * 0.095
        coords = [(cx, cy)]
        for n, rad in [(6, 0.26), (12, 0.48), (18, 0.72)]:
            for i in range(n):
                ang = math.radians(360 * i / n - 90)
                coords.append((cx + R * rad * math.cos(ang), cy + R * rad * math.sin(ang)))
        for x, y in coords:
            parts.append(wire(x, y, r))

    parts.append("</svg>")
    return "".join(parts)


def _circle_area_mm2(diameter_mm: float) -> float:
    """Geometrická plocha kruhu z průměru [mm] → mm²."""
    return math.pi * (diameter_mm ** 2) / 4.0


def render_fill_factor_calculator() -> None:
    """
    Fill factor: průměr vodiče → u každého schématu průřezu hned MIN / GOLD / MAX [mm²].
    """
    section_header("📐", t("Fill factor — průřez vodiče z průměru"))
    st.markdown(
        '<div class="info-box" style="margin-bottom:8px;">'
        "Zadej <strong>vnější průměr vodiče (mm)</strong> — pod každým schématem "
        "uvidíš odhad průřezu kovu <strong>MIN / GOLD / MAX</strong> "
        "(π × d²/4 × fill factor). Orientační hodnoty."
        "</div>",
        unsafe_allow_html=True,
    )

    diameter = st.number_input(
        "Průměr vodiče [mm]",
        min_value=0.10,
        max_value=100.0,
        value=19.13,
        step=0.01,
        format="%.2f",
        key="fill_factor_diameter",
        help="Naměřený / katalogový vnější průměr jádra (Cu/Al), ne celého kabelu.",
    )
    area = _circle_area_mm2(float(diameter))

    st.markdown(
        '<div class="fill-legend">'
        f'<span class="card-extra">Geometrická plocha: <strong>{format_num(area, 2)} mm²</strong></span>'
        '<span class="fill-chip fill-min" style="background:rgba(240,86,94,0.14);border:1px solid rgba(240,86,94,0.25);">MIN</span>'
        '<span class="fill-chip fill-gold" style="background:rgba(250,204,21,0.14);border:1px solid rgba(250,204,21,0.28);">GOLD</span>'
        '<span class="fill-chip fill-max" style="background:rgba(52,201,142,0.14);border:1px solid rgba(52,201,142,0.25);">MAX</span>'
        '<span class="card-extra">+ fill factor (ff) u každé hodnoty</span>'
        '</div>',
        unsafe_allow_html=True,
    )

    cards: list[str] = []
    for r in _FILL_FACTOR_ROWS:
        a_min = area * r["min"]
        a_gold = area * r["gold"]
        a_max = area * r["max"]
        cards.append(
            f'<div class="fill-gallery-card">'
            f'{_fill_factor_cross_section_svg(r["svg"], size=56)}'
            f'<div class="fill-gallery-title">{r["cls"]}</div>'
            f'<div class="fill-gallery-sub">{r["typ"]}</div>'
            f'<div class="fill-card-vals">'
            f'<div class="fill-card-row fill-min"><span>MIN</span>'
            f'<span>{format_num(a_min, 1)} mm²'
            f'<span class="fill-card-ff">ff {r["min"]:.2f}</span></span></div>'
            f'<div class="fill-card-row fill-gold"><span>GOLD</span>'
            f'<span>{format_num(a_gold, 1)} mm²'
            f'<span class="fill-card-ff">ff {r["gold"]:.2f}</span></span></div>'
            f'<div class="fill-card-row fill-max"><span>MAX</span>'
            f'<span>{format_num(a_max, 1)} mm²'
            f'<span class="fill-card-ff">ff {r["max"]:.2f}</span></span></div>'
            f'</div></div>'
        )

    st.markdown(
        f'<div class="fill-gallery">{"".join(cards)}</div>',
        unsafe_allow_html=True,
    )
    st.caption(
        "Hodnoty v mm² · A = π × d²/4 × fill factor · tmavé mezery = vzduch · "
        "Compacted = zhutněné lano · stejný průměr ≠ stejný průřez u různých tříd."
    )


def _drum_layer_plan(
    flange_mm: float,
    core_mm: float,
    width_mm: float,
    cable_mm: float,
    clearance_mm: float,
    target_m: float | None = None,
) -> dict:
    """
    Návin po vrstvách (řadách):
      závity na vrstvu = floor(l₂ / D)
      střední průměr i-té vrstvy = Kd + (2i+1)·D   (i od 0)
      délka plné vrstvy = závity · π · průměr_vrstvy
    Každá další vrstva má větší obvod — délka se automaticky zvětšuje.
    target_m: pokud zadáno, naplánuje jen potřebný návin (poslední vrstva může být částečná).
    """
    empty = {
        "f_eff": None, "turns_per_layer": 0, "max_layers": 0,
        "capacity_m": None, "layers_used": 0, "turns_total": 0.0,
        "length_m": 0.0, "fits": None, "rows": [],
    }
    if min(flange_mm, core_mm, width_mm, cable_mm) <= 0:
        return empty
    f_eff = flange_mm - 2.0 * clearance_mm
    if f_eff <= core_mm + cable_mm:
        return {**empty, "f_eff": f_eff}
    turns_per = int(math.floor(width_mm / cable_mm))
    if turns_per < 1:
        return {**empty, "f_eff": f_eff}
    # max. počet vrstev: vnější okraj poslední vrstvy ≤ F_eff
    # okraj vrstvy i: Kd + 2·(i+1)·D
    max_layers = int(math.floor((f_eff - core_mm) / (2.0 * cable_mm)))
    if max_layers < 1:
        return {**empty, "f_eff": f_eff, "turns_per_layer": turns_per}

    rows: list[dict] = []
    length_mm = 0.0
    turns_total = 0.0
    layers_used = 0
    remaining_mm = None if target_m is None else max(float(target_m), 0.0) * 1000.0

    for i in range(max_layers):
        mean_d = core_mm + (2 * i + 1) * cable_mm
        full_len = turns_per * math.pi * mean_d  # mm
        if remaining_mm is None:
            # plná kapacita
            rows.append({
                "Vrstva": i + 1,
                "Ø středu [mm]": round(mean_d, 1),
                "Závity": turns_per,
                "Délka [m]": round(full_len / 1000.0, 2),
            })
            length_mm += full_len
            turns_total += turns_per
            layers_used = i + 1
        else:
            if remaining_mm <= 0:
                break
            if full_len <= remaining_mm + 1e-9:
                use_turns = turns_per
                use_len = full_len
            else:
                # částečná vrstva — počet závitů úměrný zbývající délce
                use_turns = remaining_mm / (math.pi * mean_d)
                use_len = remaining_mm
            rows.append({
                "Vrstva": i + 1,
                "Ø středu [mm]": round(mean_d, 1),
                "Závity": round(use_turns, 1),
                "Délka [m]": round(use_len / 1000.0, 2),
            })
            length_mm += use_len
            turns_total += use_turns
            layers_used = i + 1
            remaining_mm -= use_len

    # kapacita celého bubnu (vždy spočítat)
    cap_mm = 0.0
    for i in range(max_layers):
        mean_d = core_mm + (2 * i + 1) * cable_mm
        cap_mm += turns_per * math.pi * mean_d

    fits = None
    if target_m is not None:
        fits = (remaining_mm is not None) and (remaining_mm <= 1e-6)

    return {
        "f_eff": f_eff,
        "turns_per_layer": turns_per,
        "max_layers": max_layers,
        "capacity_m": cap_mm / 1000.0,
        "layers_used": layers_used,
        "turns_total": turns_total,
        "length_m": length_mm / 1000.0,
        "fits": fits,
        "rows": rows,
    }


def _drum_schematic_svg(fd: float, kd: float, l2: float) -> str:
    """Kompaktní SVG schéma bubnu s popisky Fd / Kd / l2."""
    w, h = 140, 78
    display_w, display_h = 120, 68
    scale = 52.0 / max(fd, 1.0)
    flange_h = max(fd * scale, 14)
    core_h = max(kd * scale, 5)
    drum_w = max(min(l2 * scale * 0.85, 58), 22)
    cx, cy = w / 2, h / 2 + 2
    x0 = cx - drum_w / 2
    flange_w = 5
    wind_h = max((flange_h - core_h) / 2 - 2, 2)
    parts = [
        f'<svg width="{display_w}" height="{display_h}" viewBox="0 0 {w} {h}" '
        f'xmlns="http://www.w3.org/2000/svg" aria-hidden="true" '
        f'style="display:block;flex-shrink:0;max-width:120px;height:auto;">',
        f'<rect x="{x0 - flange_w:.1f}" y="{cy - flange_h / 2:.1f}" width="{flange_w}" '
        f'height="{flange_h:.1f}" rx="1.5" fill="#8D99AB" stroke="#2C3442"/>',
        f'<rect x="{x0 + drum_w:.1f}" y="{cy - flange_h / 2:.1f}" width="{flange_w}" '
        f'height="{flange_h:.1f}" rx="1.5" fill="#8D99AB" stroke="#2C3442"/>',
        f'<rect x="{x0:.1f}" y="{cy - core_h / 2:.1f}" width="{drum_w:.1f}" '
        f'height="{core_h:.1f}" fill="#C47A3A" stroke="#8B5A2B"/>',
        f'<rect x="{x0:.1f}" y="{cy - flange_h / 2 + 2:.1f}" width="{drum_w:.1f}" '
        f'height="{wind_h:.1f}" fill="rgba(77,159,255,0.18)" '
        f'stroke="rgba(77,159,255,0.35)" stroke-dasharray="2 2"/>',
        f'<text x="{cx}" y="10" text-anchor="middle" fill="#8D99AB" '
        f'font-size="7.5" font-family="Inter, system-ui, sans-serif">čelo / jádro / šířka</text>',
        "</svg>",
    ]
    return "".join(parts)


_DRUM_BEND_LABELS = {
    "12 × průměr — poloměr (mírnější / VDE)": 12,
    "15 × průměr — poloměr (běžné HELUKABEL)": 15,
    "20 × průměr — poloměr": 20,
    "25 × průměr — poloměr": 25,
    "30 × průměr — poloměr": 30,
    "40 × průměr — poloměr (nejpřísnější)": 40,
}
_DRUM_BEND_DEFAULT = "15 × průměr — poloměr (běžné HELUKABEL)"
_DRUM_BEND_OLD_LABELS = {
    "12 × průměr kabelu (mírnější / VDE)": "12 × průměr — poloměr (mírnější / VDE)",
    "15 × průměr kabelu (běžné HELUKABEL)": _DRUM_BEND_DEFAULT,
    "20 × průměr kabelu": "20 × průměr — poloměr",
    "25 × průměr kabelu": "25 × průměr — poloměr",
    "30 × průměr kabelu": "30 × průměr — poloměr",
    "40 × průměr kabelu (nejpřísnější)": "40 × průměr — poloměr (nejpřísnější)",
}


def _drum_core_min_mm(bend_n: float, d_cab: float) -> float:
    """Katalog udává poloměr ohybu. Průměr jádra je dvojnásobek."""
    return 2.0 * float(bend_n) * float(d_cab)


def _drum_preset_labels(ktg_all: list) -> list[str]:
    return ["Vlastní rozměry"] + [
        f"{d['label']} — čelo {d['Fd']} / jádro {d['Kd']} / šířka {d['I2']} mm"
        for d in ktg_all
    ]


def _apply_drum_ktg_preset(ktg_all: list) -> None:
    """Předvolba z minula doplní rozměry dřív, než se kreslí výsledek."""
    if not ktg_all:
        return
    preset = st.session_state.get("drum_ktg_preset", "Vlastní rozměry")
    if preset == "Vlastní rozměry":
        st.session_state["_drum_preset_applied"] = preset
        return
    labels = _drum_preset_labels(ktg_all)
    if preset not in labels:
        return
    d0 = ktg_all[labels.index(preset) - 1]
    if st.session_state.get("_drum_preset_applied") == preset:
        return
    st.session_state["drum_fd"] = float(d0["Fd"])
    st.session_state["drum_kd"] = float(d0["Kd"])
    st.session_state["drum_l2"] = float(d0["I2"])
    st.session_state["drum_max_load"] = float(d0["max_kg"])
    st.session_state["drum_empty_mass"] = float(d0["mass"])
    st.session_state["drum_kd_mode"] = "Průměr"
    st.session_state["_drum_preset_applied"] = preset
    st.session_state["_drum_preset_i1"] = float(d0["I1"])
    st.session_state["_drum_preset_mass"] = float(d0["mass"])


def render_drum_capacity_calculator() -> None:
    """
    Kapacita bubnu + plán návinu po vrstvách + doporučení min. KTG dle ohybu.
    Horní souhrn se vykresluje přes st.empty() až z čerstvých vstupů (nulové zpoždění).
    """
    section_header("🪵", t("Kapacita bubnu — co se vejde na buben"))
    old_bend = st.session_state.get("drum_bend_factor")
    if old_bend in _DRUM_BEND_OLD_LABELS:
        st.session_state["drum_bend_factor"] = _DRUM_BEND_OLD_LABELS[old_bend]

    _ktg_all = ktg_wood_drums() if ktg_wood_drums is not None else []
    _apply_drum_ktg_preset(_ktg_all)
    st.session_state.setdefault("drum_fd", 1000.0)
    st.session_state.setdefault("drum_l2", 560.0)
    st.session_state.setdefault("drum_kd", 500.0)
    st.session_state.setdefault("drum_kd_circ", 1571.0)
    st.session_state.setdefault("drum_cable_d", 20.0)
    st.session_state.setdefault("drum_target_m", 0.0)
    st.session_state.setdefault("drum_clearance_mode", "1 × průměr kabelu")
    st.session_state.setdefault("drum_clearance_mm", 20.0)
    st.session_state.setdefault("drum_bend_factor", _DRUM_BEND_DEFAULT)
    st.session_state.setdefault("drum_kg_km", 0.0)
    st.session_state.setdefault(
        "drum_empty_mass",
        float(st.session_state.get("_drum_preset_mass") or 0.0),
    )
    st.session_state.setdefault("drum_max_load", 0.0)
    if _ktg_all:
        st.session_state.setdefault("drum_ktg_preset", "Vlastní rozměry")
    top_summary_slot = st.empty()

    if st.session_state.get("drum_kd_mode") == "Obvod (metr)":
        st.session_state["drum_kd_mode"] = "Obvod v mm"
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.markdown("##### Buben")
        if _ktg_all:
            st.selectbox(
                "Předvolba KTG",
                options=_drum_preset_labels(_ktg_all),
                key="drum_ktg_preset",
                help="Standardní KTG předvyplní čelo, jádro a šířku. Nebo nech vlastní rozměry.",
            )
        fd = st.number_input(
            "Výška čela [mm]",
            min_value=50.0, max_value=5000.0, step=10.0,
            key="drum_fd",
            help="Jak vysoké je čelo bubnu (= vnější průměr čela, katalogově Fd).",
        )
        l2 = st.number_input(
            "Šířka návinu [mm]",
            min_value=20.0, max_value=3000.0, step=10.0,
            key="drum_l2",
            help="Vnitřní šířka mezi čely, kam se ukládá kabel. Ne celková šířka přes čela.",
        )
        i1_hint = st.session_state.get("_drum_preset_i1")
        if i1_hint and st.session_state.get("drum_ktg_preset") not in (None, "Vlastní rozměry"):
            st.caption(f"Přes čela {format_num(i1_hint, 0)} mm")
    with c2:
        st.markdown("##### Jádro")
        kd_mode = st.radio(
            "Zadat jako",
            options=["Průměr", "Obvod v mm"],
            horizontal=True,
            key="drum_kd_mode",
            help="Když nejde změřit průměr, omotej pásmo kolem jádra a napiš milimetry. Průměr = obvod / π.",
        )
        if kd_mode.startswith("Obvod"):
            circ = st.number_input(
                "Obvod jádra [mm]",
                min_value=60.0, max_value=15000.0, step=1.0,
                key="drum_kd_circ",
                help="Naměřený obvod jádra metrem. Průměr = obvod / π.",
            )
            kd = float(circ) / math.pi
        else:
            kd = st.number_input(
                "Průměr jádra [mm]",
                min_value=20.0, max_value=4000.0, step=10.0,
                key="drum_kd",
                help="Průměr válce, na který se točí kabel (katalogově Kd).",
            )
        st.caption(f"Průměr jádra {format_num(kd, 1)} mm")
    with c3:
        st.markdown("##### Kabel")
        d_cab = st.number_input(
            "Průměr kabelu [mm]",
            min_value=1.0, max_value=200.0, step=0.5,
            format="%.1f", key="drum_cable_d",
        )
        target_m = st.number_input(
            "Metrů na buben",
            min_value=0.0, max_value=100000.0, step=10.0,
            key="drum_target_m",
            help="0 = jen kolik se vejde. Jinak spočítá závity a řady pro tuhle délku.",
        )
        clearance_mode = st.selectbox(
            "Rezerva u čela",
            options=["1 × průměr kabelu", "2 × průměr kabelu", "Vlastní [mm]"],
            key="drum_clearance_mode",
            help="Mezera mezi horní vrstvou kabelu a okrajem čela.",
        )
        if clearance_mode == "Vlastní [mm]":
            clearance = st.number_input(
                "Rezerva [mm]",
                min_value=0.0, max_value=500.0, step=1.0,
                key="drum_clearance_mm",
            )
        else:
            mult = 1.0 if clearance_mode.startswith("1") else 2.0
            clearance = mult * float(d_cab)
        st.caption(f"Rezerva {format_num(clearance, 1)} mm")
    with c4:
        st.markdown("##### Ohyb a váha")
        bend_label = st.selectbox(
            "Ohyb jádra",
            options=list(_DRUM_BEND_LABELS.keys()),
            key="drum_bend_factor",
            help=(
                "Číslo z katalogu je poloměr ohybu. Průměr jádra musí být aspoň "
                "dvojnásobek, tedy 2 × N × průměr kabelu."
            ),
        )
        st.caption("Katalog udává poloměr. Průměr jádra je dvojnásobek.")
        bend_n = _DRUM_BEND_LABELS[bend_label]
        kg_per_km = st.number_input(
            "Kabel [kg/km]",
            min_value=0.0, max_value=50000.0, step=10.0,
            key="drum_kg_km",
            help="Z katalogu kabelu. 0 = váhu nepočítat.",
        )
        empty_mass = st.number_input(
            "Prázdný buben [kg]",
            min_value=0.0, max_value=20000.0, step=1.0,
            key="drum_empty_mass",
            help="U KTG předvolby se předvyplní. Jinak zadej ručně, nebo 0.",
        )
        max_load = st.number_input(
            "Nosnost [kg]",
            min_value=0.0, max_value=50000.0, step=50.0,
            key="drum_max_load",
            help="Max. hmotnost kabelu na bubnu, bez prázdného bubnu. 0 = nelimitovat.",
        )

    kd_min = _drum_core_min_mm(bend_n, d_cab)
    bend_ok = kd >= kd_min

    st.markdown(
        f"##### Nejmenší vhodný buben z katalogu "
        f"(jádro ≥ **{format_num(kd_min, 0)} mm**, tedy 2 × {bend_n:g} × průměr kabelu)"
    )
    if ktg_min_drums_for_bend is None:
        st.caption("Tabulky KTG nejsou nasazené (`helukabel_tables.py`).")
    else:
        suited = ktg_min_drums_for_bend(float(d_cab), kd_min / float(d_cab))
        if not suited:
            st.warning(
                f"Žádný standardní KTG buben nemá jádro ≥ {format_num(kd_min, 0)} mm "
                f"pro kabel Ø {format_num(d_cab, 1)} mm. Zvol mírnější ohyb nebo tenčí kabel."
            )
        else:
            best = suited[0]
            st.success(
                f"Nejmenší KTG: **{best['label']}** — "
                f"čelo {best['Fd']} / jádro {best['Kd']} / šířka návinu {best['I2']} mm "
                f"(nosnost {best['max_kg']} kg)."
            )
            show_n = min(8, len(suited))
            with st.expander(f"Další vhodné bubny z katalogu ({show_n})"):
                rec = pd.DataFrame([
                    {
                        "KTG": d["label"],
                        "Výška čela": d["Fd"],
                        "Průměr jádra": d["Kd"],
                        "Šířka návinu": d["I2"],
                        "Jádro / kabel": round(d["Kd"] / d_cab, 1),
                        "Nosnost [kg]": d["max_kg"],
                    }
                    for d in suited[:show_n]
                ])
                st.dataframe(rec, use_container_width=True, hide_index=True)
                if len(suited) > show_n:
                    st.caption(f"… a dalších {len(suited) - show_n} větších KTG splňuje ohyb.")

    cap = _drum_layer_plan(fd, kd, l2, d_cab, clearance, target_m=None) if kd < fd else None
    plan = (
        _drum_layer_plan(fd, kd, l2, d_cab, clearance, target_m=float(target_m))
        if (kd < fd and target_m and target_m > 0)
        else None
    )
    capacity_m = float(cap["capacity_m"]) if (cap is not None and cap.get("capacity_m") is not None) else None
    weight_limit_m: float | None = None
    if max_load > 0 and kg_per_km > 0:
        weight_limit_m = max_load / (kg_per_km / 1000.0)
    usable_m = capacity_m
    limit_note = ""
    if capacity_m is not None and weight_limit_m is not None and weight_limit_m < capacity_m:
        usable_m = weight_limit_m
        limit_note = (
            f" Limit nosnosti {format_num(max_load, 0)} kg "
            f"→ max {format_num(weight_limit_m, 0)} m."
        )
    target_weight_ok = True
    if target_m and target_m > 0 and weight_limit_m is not None:
        target_weight_ok = float(target_m) <= weight_limit_m + 1e-6

    with top_summary_slot.container():
        if kd >= fd:
            st.markdown(
                '<div class="error-box" style="margin:0 0 10px;font-size:1.05rem;text-align:left;">'
                "Průměr jádra musí být menší než výška čela.</div>",
                unsafe_allow_html=True,
            )
        elif cap is None or capacity_m is None or usable_m is None:
            st.markdown(
                '<div class="error-box" style="margin:0 0 10px;font-size:1.05rem;text-align:left;">'
                "Po odečtení rezervy nezůstává prostor pro návin. Zmenši rezervu nebo zkontroluj rozměry."
                "</div>",
                unsafe_allow_html=True,
            )
        else:
            geom_fits = True if plan is None else bool(plan.get("fits"))
            if not bend_ok:
                fit_note = ""
                if plan is not None and not geom_fits:
                    fit_note = (
                        f" Na buben se {format_num(target_m, 0)} m nevejde "
                        f"(kapacita ≈ {format_num(capacity_m, 0)} m)."
                    )
                elif plan is not None and not target_weight_ok:
                    fit_note = (
                        f" Zadaná délka {format_num(target_m, 0)} m překračuje nosnost bubnu "
                        f"(max {format_num(weight_limit_m, 0)} m)."
                    )
                st.markdown(
                    '<div class="warning-box" style="margin:0 0 10px;font-size:1.08rem;line-height:1.35;">'
                    "⚠️ <strong>Jádro je malé pro zvolený ohyb</strong> — "
                    f"jádro {format_num(kd, 0)} mm, potřeba {format_num(kd_min, 0)} mm. "
                    f"Katalog {bend_n:g} × je poloměr, průměr jádra je dvojnásobek."
                    f"{limit_note}{fit_note}</div>",
                    unsafe_allow_html=True,
                )
            elif plan is not None and not geom_fits:
                st.markdown(
                    '<div class="error-box" style="margin:0 0 10px;font-size:1.05rem;text-align:left;">'
                    f"Na tento buben se <strong>{format_num(target_m, 0)} m</strong> nevejde "
                    f"(kapacita ≈ {format_num(capacity_m, 0)} m)."
                    f"{limit_note}</div>",
                    unsafe_allow_html=True,
                )
            elif plan is not None and not target_weight_ok:
                st.markdown(
                    '<div class="error-box" style="margin:0 0 10px;font-size:1.05rem;text-align:left;">'
                    f"Rozměrově se {format_num(target_m, 0)} m vejde, ale <strong>překračuje nosnost "
                    f"{format_num(max_load, 0)} kg</strong> (max {format_num(weight_limit_m, 0)} m)."
                    "</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    '<div class="success-box" style="margin:0 0 10px;font-size:1.02rem;">'
                    f"✅ <strong>Ohyb OK</strong> — jádro {format_num(kd, 0)} mm ≥ "
                    f"{format_num(kd_min, 0)} mm. Katalog {bend_n:g} × je poloměr, "
                    "průměr jádra je dvojnásobek."
                    f"{limit_note}</div>",
                    unsafe_allow_html=True,
                )
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Kolik se vejde", f"{capacity_m:,.0f} m".replace(",", " "))
            m2.metric("Použitelná délka", f"{usable_m:,.0f} m".replace(",", " "))
            m3.metric("Max. řad / závity", f"{cap['max_layers']} / {cap['turns_per_layer']}")
            if plan is not None and geom_fits and target_weight_ok:
                m4.metric("Namotáno", f"{plan['length_m']:.1f} m")
            elif plan is not None:
                m4.metric("Chci namotat", f"{target_m:,.0f} m".replace(",", " "))
            else:
                m4.metric("Závity v řadě", str(cap["turns_per_layer"]))
            st.caption(
                "Kabely se ve výpočtu skládají přímo na sebe, ne do mezer mezi závity. "
                "Ve skutečnosti se jich často vejde o něco víc."
            )

    if kd >= fd or cap is None or capacity_m is None or usable_m is None:
        return

    st.markdown(
        f'<div style="display:flex;gap:10px;align-items:center;flex-wrap:nowrap;'
        f'margin:4px 0 8px;max-width:560px;">'
        f'<div style="width:120px;flex:0 0 120px;line-height:0;">'
        f'{_drum_schematic_svg(fd, kd, l2)}'
        f'</div>'
        f'<div class="card-extra" style="font-size:0.82rem;line-height:1.35;margin:0;">'
        f'Čelo <strong>{format_num(fd, 0)}</strong> · '
        f'jádro <strong>{format_num(kd, 0)}</strong> · '
        f'šířka <strong>{format_num(l2, 0)}</strong> · '
        f'kabel <strong>{format_num(d_cab, 1)}</strong> mm<br>'
        f'Rezerva <strong>{format_num(clearance, 1)}</strong> → '
        f'max. průměr návinu <strong>{format_num(cap["f_eff"], 1) if cap["f_eff"] is not None else "—"}</strong> mm · '
        f'závity/řada <strong>{cap["turns_per_layer"]}</strong>'
        f'</div></div>',
        unsafe_allow_html=True,
    )

    if plan is not None:
        st.markdown("##### Plán návinu pro zadanou délku")
        if plan["fits"]:
            st.caption(
                f"{plan['layers_used']} řad · {plan['turns_total']:.1f} závitů · "
                f"namotáno {plan['length_m']:.1f} m"
            )
            plan_df = pd.DataFrame(plan["rows"]).rename(columns={
                "Vrstva": "Řada",
                "Ø středu [mm]": "Průměr řady [mm]",
            })
            st.dataframe(plan_df, use_container_width=True, hide_index=True)
            st.caption(
                "Každá další řada má větší průměr → delší závit. "
                "Poslední řada může být jen částečně zaplněná."
            )
        else:
            st.error(
                f"Na tento buben se **{format_num(target_m, 0)} m** nevejde "
                f"(kapacita ≈ {format_num(capacity_m, 0)} m, max {cap['max_layers']} vrstev "
                f"× {cap['turns_per_layer']} závitů). "
                "Zvětši buben / šíři, nebo sniž rezervu."
            )
            if plan["rows"]:
                st.dataframe(pd.DataFrame(plan["rows"]), use_container_width=True, hide_index=True)
    else:
        with st.expander("Rozpis kapacity po vrstvách", expanded=False):
            st.dataframe(pd.DataFrame(cap["rows"]), use_container_width=True, hide_index=True)

    # ── Hmotnost návinu ───────────────────────────────────────────────────────
    length_for_weight = float(plan["length_m"]) if (plan and plan.get("fits")) else (
        float(target_m) if target_m and target_m > 0 else usable_m
    )
    if kg_per_km > 0 and length_for_weight > 0:
        cable_kg = length_for_weight * (kg_per_km / 1000.0)
        total_kg = cable_kg + float(empty_mass or 0.0)
        st.markdown("##### Hmotnost návinu")
        ww1, ww2, ww3 = st.columns(3)
        with ww1:
            st.metric(
                "Kabel",
                f"{cable_kg:,.0f} kg".replace(",", " "),
                help=f"{format_num(length_for_weight, 0)} m × {format_num(kg_per_km, 0)} kg/km",
            )
        with ww2:
            st.metric("Prázdný buben", f"{float(empty_mass or 0):,.0f} kg".replace(",", " "))
        with ww3:
            st.metric("Celkem (buben + kabel)", f"{total_kg:,.0f} kg".replace(",", " "))
        if max_load > 0:
            if cable_kg > max_load:
                st.error(
                    f"Kabel **{format_num(cable_kg, 0)} kg** překračuje nosnost bubnu "
                    f"**{format_num(max_load, 0)} kg**."
                )
            else:
                st.caption(
                    f"Využití nosnosti: {cable_kg / max_load * 100:.0f} % "
                    f"({format_num(cable_kg, 0)} / {format_num(max_load, 0)} kg kabelu)."
                )
        elif target_m and target_m > 0 and not (plan and plan.get("fits")):
            st.caption("Váha počítaná z cílové délky — na buben se ale celá nevejde.")
        elif not (target_m and target_m > 0):
            st.caption("Váha = použitelná kapacita bubnu (plný návin). Zadej metry výš pro konkrétní délku.")

    # ── Porovnání dvou bubnů ──────────────────────────────────────────────────
    st.markdown("##### Porovnání dvou bubnů")
    st.caption(
        "Buben A = rozměry výše. Buben B vyber z KTG (nebo zadej vlastní) — "
        "stejný kabel, rezerva a ohyb."
    )
    cmp_on = st.checkbox("Zapnout porovnání s druhým bubnem", key="drum_cmp_on")
    if cmp_on:
        b_src = st.radio(
            "Buben B",
            options=["Z katalogu KTG", "Vlastní rozměry"],
            horizontal=True,
            key="drum_cmp_src",
        )
        if b_src.startswith("Z katalogu") and _ktg_all:
            b_labels = [
                f"{d['label']} — čelo {d['Fd']} / jádro {d['Kd']} / šířka {d['I2']}"
                for d in _ktg_all
            ]
            # výchozí: nejmenší KTG dle ohybu, jinak 101/10
            default_i = 0
            if ktg_min_drums_for_bend is not None:
                suited_b = ktg_min_drums_for_bend(float(d_cab), kd_min / float(d_cab))
                if suited_b:
                    for i, d in enumerate(_ktg_all):
                        if d["label"] == suited_b[0]["label"]:
                            default_i = i
                            break
            b_pick = st.selectbox(
                "KTG buben B", options=b_labels, index=default_i, key="drum_cmp_ktg",
            )
            b_drum = _ktg_all[b_labels.index(b_pick)]
            fd_b, kd_b, l2_b = float(b_drum["Fd"]), float(b_drum["Kd"]), float(b_drum["I2"])
            empty_b = float(b_drum["mass"])
            max_load_b = float(b_drum["max_kg"])
            label_b = b_drum["label"]
        else:
            st.session_state.setdefault("drum_cmp_fd", 1250.0)
            st.session_state.setdefault("drum_cmp_kd", 630.0)
            st.session_state.setdefault("drum_cmp_l2", 670.0)
            st.session_state.setdefault("drum_cmp_empty", 0.0)
            st.session_state.setdefault("drum_cmp_load", 0.0)
            bc1, bc2, bc3 = st.columns(3)
            with bc1:
                fd_b = st.number_input(
                    "B — výška čela", min_value=50.0, max_value=5000.0, step=10.0, key="drum_cmp_fd",
                )
            with bc2:
                kd_b = st.number_input(
                    "B — průměr jádra", min_value=20.0, max_value=4000.0, step=10.0, key="drum_cmp_kd",
                )
            with bc3:
                l2_b = st.number_input(
                    "B — šířka návinu", min_value=20.0, max_value=3000.0, step=10.0, key="drum_cmp_l2",
                )
            empty_b = st.number_input(
                "B — prázdný buben [kg]", min_value=0.0, max_value=20000.0, step=1.0, key="drum_cmp_empty",
            )
            max_load_b = st.number_input(
                "B — nosnost [kg]", min_value=0.0, max_value=50000.0, step=50.0, key="drum_cmp_load",
            )
            label_b = "Vlastní B"

        if kd_b >= fd_b:
            st.warning("U bubnu B musí být jádro menší než čelo.")
        else:
            cap_b = _drum_layer_plan(fd_b, kd_b, l2_b, d_cab, clearance, target_m=None)
            plan_b = None
            if target_m and target_m > 0:
                plan_b = _drum_layer_plan(
                    fd_b, kd_b, l2_b, d_cab, clearance, target_m=float(target_m),
                )
            cap_a_m = capacity_m
            cap_b_m = float(cap_b["capacity_m"] or 0)
            usable_b = cap_b_m
            if max_load_b > 0 and kg_per_km > 0:
                lim_b = max_load_b / (kg_per_km / 1000.0)
                usable_b = min(usable_b, lim_b)

            bend_a = "✅" if bend_ok else "⚠️"
            bend_b = "✅" if kd_b >= kd_min else "⚠️"
            fits_a = "—"
            fits_b = "—"
            layers_a = turns_a = layers_b = turns_b = "—"
            weight_ok_a = True
            weight_ok_b = True
            if target_m and target_m > 0:
                if max_load > 0 and kg_per_km > 0:
                    weight_ok_a = (float(target_m) * kg_per_km / 1000.0) <= max_load + 1e-6
                if max_load_b > 0 and kg_per_km > 0:
                    weight_ok_b = (float(target_m) * kg_per_km / 1000.0) <= max_load_b + 1e-6
                fits_a = (
                    "ano" if (plan and plan.get("fits") and weight_ok_a)
                    else ("ne (přetížení váhou)" if (plan and plan.get("fits")) else "ne")
                )
                fits_b = (
                    "ano" if (plan_b and plan_b.get("fits") and weight_ok_b)
                    else ("ne (přetížení váhou)" if (plan_b and plan_b.get("fits")) else "ne")
                )
                if plan and plan.get("fits"):
                    layers_a = str(plan["layers_used"])
                    turns_a = f"{plan['turns_total']:.0f}"
                if plan_b and plan_b.get("fits"):
                    layers_b = str(plan_b["layers_used"])
                    turns_b = f"{plan_b['turns_total']:.0f}"

            cmp_rows = [
                {"Údaj": "Název", "Buben A (výše)": "Aktuální", "Buben B": label_b},
                {"Údaj": "Čelo / jádro / šířka [mm]",
                 "Buben A (výše)": f"{format_num(fd, 0)} / {format_num(kd, 0)} / {format_num(l2, 0)}",
                 "Buben B": f"{format_num(fd_b, 0)} / {format_num(kd_b, 0)} / {format_num(l2_b, 0)}"},
                {"Údaj": "Ohyb (jádro ≥ 2×N×D)",
                 "Buben A (výše)": bend_a,
                 "Buben B": bend_b},
                {"Údaj": "Kapacita [m]",
                 "Buben A (výše)": f"{cap_a_m:,.0f}".replace(",", " "),
                 "Buben B": f"{cap_b_m:,.0f}".replace(",", " ")},
                {"Údaj": "Použitelná délka [m]",
                 "Buben A (výše)": f"{usable_m:,.0f}".replace(",", " "),
                 "Buben B": f"{usable_b:,.0f}".replace(",", " ")},
                {"Údaj": "Max. řad / závity v řadě",
                 "Buben A (výše)": f"{cap['max_layers']} / {cap['turns_per_layer']}",
                 "Buben B": f"{cap_b['max_layers']} / {cap_b['turns_per_layer']}"},
            ]
            if target_m and target_m > 0:
                cmp_rows += [
                    {"Údaj": f"Vejde se {format_num(target_m, 0)} m?",
                     "Buben A (výše)": fits_a, "Buben B": fits_b},
                    {"Údaj": "Řady / závity pro cíl",
                     "Buben A (výše)": f"{layers_a} / {turns_a}",
                     "Buben B": f"{layers_b} / {turns_b}"},
                ]
            if kg_per_km > 0:
                la = float(plan["length_m"]) if (plan and plan.get("fits")) else (
                    float(target_m) if target_m and target_m > 0 else usable_m
                )
                lb = float(plan_b["length_m"]) if (plan_b and plan_b.get("fits")) else (
                    float(target_m) if target_m and target_m > 0 else usable_b
                )
                ca = la * kg_per_km / 1000.0 if la > 0 else 0.0
                cb = lb * kg_per_km / 1000.0 if lb > 0 else 0.0
                cmp_rows += [
                    {"Údaj": "Váha kabelu [kg]",
                     "Buben A (výše)": f"{ca:,.0f}".replace(",", " "),
                     "Buben B": f"{cb:,.0f}".replace(",", " ")},
                    {"Údaj": "Prázdný buben [kg]",
                     "Buben A (výše)": f"{float(empty_mass or 0):,.0f}".replace(",", " "),
                     "Buben B": f"{empty_b:,.0f}".replace(",", " ")},
                    {"Údaj": "Celkem [kg]",
                     "Buben A (výše)": f"{ca + float(empty_mass or 0):,.0f}".replace(",", " "),
                     "Buben B": f"{cb + empty_b:,.0f}".replace(",", " ")},
                ]
            st.dataframe(pd.DataFrame(cmp_rows), use_container_width=True, hide_index=True)
            # rychlý verdikt (geometrie + nosnost)
            if target_m and target_m > 0 and plan and plan_b:
                ok_a = bool(plan.get("fits")) and weight_ok_a
                ok_b = bool(plan_b.get("fits")) and weight_ok_b
                if ok_a and not ok_b:
                    st.info("Pro zadanou délku a váhu vyhoví **buben A**, buben B nestačí.")
                elif ok_b and not ok_a:
                    st.info("Pro zadanou délku a váhu vyhoví **buben B**, buben A nestačí.")
                elif ok_a and ok_b:
                    if fd_b < fd:
                        st.success("Oba bubny délku zvládnou — **B má menší čelo** (kompaktnější).")
                    elif fd < fd_b:
                        st.success("Oba bubny délku zvládnou — **A má menší čelo** (kompaktnější).")
                    else:
                        st.success("Oba bubny zadanou délku zvládnou.")
            elif cap_b_m > cap_a_m * 1.05:
                st.caption(f"Buben B má větší kapacitu (+{cap_b_m - cap_a_m:,.0f} m).".replace(",", " "))
            elif cap_a_m > cap_b_m * 1.05:
                st.caption(f"Buben A má větší kapacitu (+{cap_a_m - cap_b_m:,.0f} m).".replace(",", " "))

    st.caption(
        "Model: ideální těsný návin (závity vedle sebe, vrstvy na sobě). "
        "V praxi bývá délka o něco nižší (mezery, tuhost kabelu)."
    )


def _render_helu_quick_find() -> None:
    """Hledání kódu kabelu / bubnu hned nahoře v Nástrojích — bez listování katalogu."""
    if search_catalog is None or decode_cable_designation is None:
        return
    q = st.text_input(
        t("Rychlé hledání — kód kabelu, buben KTG, téma"),
        placeholder="H07RN-F 3G1,5 · NYY-J · 101 · 800 · ohyb",
        key="helu_quick_q",
        help=t("Rozkladač a bubny hned tady. Klepnutím otevřete katalogovou sekci."),
    )
    q_stripped = (q or "").strip()
    if len(q_stripped) < 2:
        return
    decoded = decode_cable_designation(q_stripped)
    if decoded and len(decoded) >= 2:
        st.success(" · ".join(m for _p, _c, m in decoded[:8]))
        st.dataframe(
            pd.DataFrame(decoded, columns=["Část", "Znak", "Význam"]),
            use_container_width=True,
            hide_index=True,
        )
        if open_helu_section is not None and st.button(
            t("Otevřít rozkladač v katalogu"),
            key="helu_quick_codes",
            use_container_width=True,
        ):
            st.session_state["tools_hub_select_id"] = "helu"
            open_helu_section("codes", cable=q_stripped)
            st.rerun()
    drums = lookup_ktg_drums(q_stripped) if lookup_ktg_drums is not None else []
    if drums:
        for drum in drums[:6]:
            st.info(drum["title"])
        first_code = str(drums[0].get("code") or "")
        if open_helu_section is not None and st.button(
            t("Otevřít rozměry bubnů"),
            key="helu_quick_drum",
            use_container_width=True,
        ):
            st.session_state["tools_hub_select_id"] = "helu"
            open_helu_section("ktg", drum_code=first_code)
            st.rerun()
    hits = [h for h in search_catalog(q_stripped) if h.get("kind") not in ("Kód", "Buben")]
    if hits:
        st.caption(t("Další zásahy v katalogu"))
        cols = st.columns(2)
        for i, hit in enumerate(hits[:8]):
            label = f"{hit['kind']}: {hit['title']}"
            if len(label) > 64:
                label = label[:61] + "…"
            with cols[i % 2]:
                if st.button(label, key=f"helu_quick_hit_{i}", use_container_width=True):
                    st.session_state["tools_hub_select_id"] = "helu"
                    if open_helu_section is not None:
                        open_helu_section(
                            hit["key"],
                            scan_file=str(hit.get("file") or ""),
                        )
                    st.rerun()
    elif not decoded and not drums:
        st.caption(t("Nic nenalezeno. Zkuste NYY, H07, 101, 800 nebo slovo ohyb / proud."))


def render_tools_and_tips() -> None:
    """Hub praktických kalkulaček a tipů pro sklad, nákup i provoz."""
    section_header("🧰", t("Nástroje & tipy"))
    st.markdown(
        '<div class="info-box" style="margin-bottom:14px;">'
        + t(
            "Hned nahoře hledejte <strong>kód kabelu</strong> nebo <strong>buben KTG</strong>. "
            "Pod tím je kalkulačka fill factor a celý katalog HELUKABEL. "
            "Kapacita bubnu má teď vlastní sekci 🪵."
        )
        + "</div>",
        unsafe_allow_html=True,
    )
    _render_helu_quick_find()

    _tool_ids = ("fill", "helu")
    _tool_labels = {
        "fill": t("Fill factor — průřez vodiče z průměru"),
        "helu": t("Technické tabulky HELUKABEL (katalog)"),
    }
    tool_id = st.selectbox(
        t("Nástroj"),
        options=_tool_ids,
        format_func=lambda i: _tool_labels[i],
        key="tools_hub_select_id",
        help=t("Seznam se bude rozšiřovat o další kalkulačky a tipy."),
    )
    st.markdown("<br>", unsafe_allow_html=True)

    if tool_id == "fill":
        render_fill_factor_calculator()
    elif tool_id == "helu":
        if render_helukabel_catalog is None:
            st.error(
                t(
                    "Modul `helukabel_tables.py` není nasazený. "
                    "Nahraj ho do kořene repozitáře na GitHub (vedle `app.py`) "
                    "a ideálně i složku `assets/helukabel/` se skeny."
                )
            )
        else:
            render_helukabel_catalog()

# ──────────────────────────────────────────────────────────────────────────────
#  FOOTER
# ──────────────────────────────────────────────────────────────────────────────

def render_footer() -> None:
    """Footer s metadaty a upozorněním."""
    now = now_prague()
    st.markdown(f"""
    <div class="dash-footer">
        <div>
            {t("Zdroje: Westmetall, ČNB, Yahoo, Link4Future / Jagich")}
            &nbsp;·&nbsp; {now.strftime("%d.%m.%Y %H:%M")}
        </div>
        <div style="margin-top:6px;">
            {t("Ceny a výpočty jsou orientační. Nejsou investiční poradenství. Data z veřejných zdrojů se mohou zpozdit.")}
        </div>
    </div>
    """, unsafe_allow_html=True)


# ==============================================================================
# ─────────────────────────────────────────────────────────────────────────────
#  ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────
# ==============================================================================

def _fragment_only_run() -> bool:
    """True jen když běží samostatný fragment, ne celá aplikace."""
    from streamlit.runtime.scriptrunner_utils.script_run_context import (
        get_script_run_ctx,
    )

    ctx = get_script_run_ctx()
    return bool(ctx and getattr(ctx, "fragment_ids_this_run", None))


@st.fragment(run_every=0.4)
def _kick_section_paint() -> None:
    """Po úspěšném krátkém běhu spustí vykreslení nové sekce.

    Samotný st.rerun() starý obsah nesmaže. Nejdřív musí doběhnout celý skript,
    Streamlit pak sundá grafy předchozí stránky a teprve potom se sekce kreslí.
    """
    if not _fragment_only_run():
        return
    if not st.session_state.get("_dash_hold"):
        return
    st.session_state["_dash_hold"] = False
    page = st.session_state.get("_dash_defer_page")
    if isinstance(page, str):
        st.session_state["_dash_painted_page"] = page
    st.rerun()


_PAGE_ALIASES = {
    "Kovy": "🔩 Kovy",
    "Kurzy": "💱 Kurzy",
    "Ropa": "🛢️ Ropa",
    "Nákup": "📦 Nákup",
    "Porovnání nabídek": "🤝 Nabídky",
    "Nabídky": "🤝 Nabídky",
    "Kontejnery": "📍 Kontejnery",
    "Logistika": "🚛 Logistika",
    "Buben": "🪵 Kapacita bubnu",
    "Kapacita bubnu": "🪵 Kapacita bubnu",
    "Nástroje": "🧰 Nástroje",
}


def _normalize_page_label(value: str, allowed: list[str]) -> str | None:
    """Starý název sekce bez ikony přemapuje na aktuální tlačítko."""
    if value in allowed:
        return value
    mapped = _PAGE_ALIASES.get(value.strip())
    if mapped in allowed:
        return mapped
    tail = value.split(" ", 1)[-1]
    for label in allowed:
        if label == tail or label.endswith(" " + tail):
            return label
    return None


def _saved_ui_theme() -> str | None:
    """Volba z prohlížeče. První běh ještě nic nevrátí, další už ano."""
    try:
        from streamlit_local_storage import _st_local_storage
    except Exception:
        return None
    _st_local_storage(method="getAll", key="pbcable_theme_store", default={})
    data = st.session_state.get("pbcable_theme_store")
    if not isinstance(data, dict):
        return None
    saved = data.get("pbcable_theme")
    return saved if saved in ("light", "dark") else None


def _sync_ui_theme() -> str:
    if st.session_state.get("ui_theme") not in ("light", "dark"):
        st.session_state["ui_theme"] = "dark"
    if st.session_state.get("_theme_boot"):
        return st.session_state["ui_theme"]
    saved = _saved_ui_theme()
    store = st.session_state.get("pbcable_theme_store")
    if isinstance(store, dict):
        st.session_state["_theme_boot"] = True
        if saved and saved != st.session_state["ui_theme"]:
            st.session_state["ui_theme"] = saved
            st.rerun()
    return st.session_state["ui_theme"]


def _set_ui_theme(mode: str) -> None:
    st.session_state["ui_theme"] = mode
    st.session_state["_theme_boot"] = True
    try:
        from streamlit_local_storage import _st_local_storage
    except Exception:
        return
    _st_local_storage(
        method="setItem",
        itemKey="pbcable_theme",
        itemValue=mode,
        key="set_pbcable_theme",
    )
    store = st.session_state.get("pbcable_theme_store")
    if isinstance(store, dict):
        store["pbcable_theme"] = mode


def _render_section_nav(page_specs: list, page_key: str) -> str:
    """Tři skupiny sekcí. Aktivní tlačítko je vyplněné."""
    groups = (
        ("Trh", ("kovy", "kurzy", "ropa")),
        ("Práce", ("nakup", "nabidky", "logistika", "buben")),
        ("Provoz", ("kontejnery", "nastroje")),
    )
    by_id = {page_id: label for label, page_id, _fn in page_specs}
    current = st.session_state.get(page_key)
    if not isinstance(current, str) or current not in {label for label, _pid, _fn in page_specs}:
        current = page_specs[0][0]
        st.session_state[page_key] = current
    row_keys = {"Trh": "nav_row_trh", "Práce": "nav_row_prace", "Provoz": "nav_row_provoz"}
    with st.container(key="nav_groups"):
        for title, ids in groups:
            labels = [by_id[page_id] for page_id in ids if page_id in by_id]
            if not labels:
                continue
            with st.container(key=row_keys[title]):
                st.markdown(f'<div class="nakup-kicker">{title}</div>', unsafe_allow_html=True)
                for label in labels:
                    if st.button(
                        label,
                        key=f"{page_key}__{label}",
                        type="primary" if label == current else "secondary",
                    ):
                        st.session_state[page_key] = label
                        st.rerun()
    return str(st.session_state.get(page_key) or page_specs[0][0])


def main() -> None:
    """Hlavní funkce – sestaví celý dashboard voláním dílčích render funkcí."""
    _sync_ui_theme()
    _use_plot_theme()
    is_supplier = st.session_state.get(_SESSION_ROLE) == "supplier"
    page_key = "dash_page_supplier" if is_supplier else "dash_page_admin"
    page_specs = [
        ("🔩 Kovy", "kovy", render_metals),
        ("💱 Kurzy", "kurzy", render_fx),
        ("🛢️ Ropa", "ropa", render_oil_plastics),
        ("📦 Nákup", "nakup", render_landed_cost_pricing),
        ("🤝 Nabídky", "nabidky", render_offer_compare),
        ("📍 Kontejnery", "kontejnery", render_container_tracking),
        ("🚛 Logistika", "logistika", render_domestic_logistics),
        ("🪵 Kapacita bubnu", "buben", render_drum_capacity_calculator),
        ("🧰 Nástroje", "nastroje", render_tools_and_tips),
    ]
    if is_supplier:
        page_specs = [item for item in page_specs if item[1] not in ("nakup", "kontejnery", "buben")]
    tabs_list = [label for label, _page_id, _fn in page_specs]
    page_memory = page_key + "_mem"
    # Tlačítko vzhledu je nad přepínačem sekcí a běh ukončí dřív.
    # Bez téhle paměti by se sekce vrátila na Kovy.
    if page_key not in st.session_state and page_memory in st.session_state:
        remembered = st.session_state.get(page_memory)
        if remembered in tabs_list:
            st.session_state[page_key] = remembered
    for state_key in (page_key, "_dash_painted_page", "_dash_defer_page"):
        current = st.session_state.get(state_key)
        if not isinstance(current, str) or current in tabs_list:
            continue
        fixed = _normalize_page_label(current, tabs_list)
        if fixed:
            st.session_state[state_key] = fixed
        else:
            st.session_state.pop(state_key, None)
    # Přepnutí sekce: jeden krátký úspěšný běh bez těla stránky.
    # Jinak na telefonu zůstanou grafy kovů pod novou sekcí, dokud doběhne GPS.
    pending = st.session_state.get(page_key)
    painted = st.session_state.get("_dash_painted_page")
    if isinstance(pending, str) and isinstance(painted, str) and pending != painted:
        st.session_state["_dash_hold"] = True
        st.session_state["_dash_defer_page"] = pending
    else:
        st.session_state["_dash_hold"] = False

    _render_app_branding()
    render_data_export()
    render_header()
    render_global_controls()

    renderers = {label: fn for label, _page_id, fn in page_specs}
    page_ids = {label: page_id for label, page_id, _fn in page_specs}
    page = _render_section_nav(page_specs, page_key)
    st.session_state[page_memory] = page
    if st.session_state.get("_dash_hold"):
        _kick_section_paint()
    else:
        if isinstance(page, str):
            st.session_state["_dash_painted_page"] = page
        if page_ids.get(page) == "kovy":
            render_morning_briefing()
        renderers.get(page, renderers[tabs_list[0]])()

    render_footer()
    # Až po formuláři. Kdyby se režim přepnul nahoře, Streamlit by běh
    # ukončil dřív a smazal rozepsanou trasu v logistice.
    _light = st.session_state.get("ui_theme") == "light"
    if st.button(
        "🌙" if _light else "☀️",
        key="theme_toggle",
        help="Tmavý režim" if _light else "Světlý režim",
    ):
        _set_ui_theme("dark" if _light else "light")
        st.rerun()


if __name__ == "__main__":
    main()
