"""
companies_v1.py — one list of companies, peer groups, names and colours, shared by
ice_rds_app_v5.py, sql_agent_v5.py and chat_charts_v3.py so they always agree.

Peer groups come from ice_rds_app_v3_scaled.py (the sec_newrun notebook's
company_groups, minus tickers the SEC lookup could not find: FI, BK, COOP, LC).
No database access and no Streamlit here, so it can be imported anywhere.
"""
import re

# Core peers: default selection and fixed colours.
COMPANY_ORDER = ["ICE", "NDAQ", "CME", "CBOE"]
COMPANY_COLORS = ["#2563EB", "#F59E0B", "#16A34A", "#9333EA"]
EXTRA_COLORS = ["#0EA5E9", "#EF4444", "#14B8A6", "#EC4899", "#84CC16", "#F97316",
                "#6366F1", "#78716C", "#A855F7", "#22C55E", "#E11D48", "#0891B2"]

PEER_GROUPS = {
    "Focus peers (ICE project)": [
        "ICE", "CME", "NDAQ", "CBOE", "SPGI", "MCO", "MSCI", "FDS",
        "TW", "MKTX", "BLND", "NCNO"],
    "ICE and original trading peers": [
        "ICE", "CME", "NDAQ", "CBOE", "MKTX", "TW", "BGC", "VIRT"],
    "Financial data and analytics": [
        "SPGI", "MCO", "MSCI", "FDS", "VRSK", "EFX", "FICO"],
    "Financial software and lending technology": [
        "BLND", "NCNO", "BR", "SSNC", "FIS", "FISV", "JKHY", "QTWO", "ALKT", "DAVE"],
    "Payments and transaction networks": [
        "V", "MA", "AXP", "PYPL", "XYZ", "GPN", "FOUR", "FLY", "PAYO",
        "EEFT", "WU", "RELY", "CPAY", "WEX", "RPAY", "ACIW"],
    "Brokerage and investment banking": [
        "SCHW", "IBKR", "HOOD", "LPLA", "RJF", "SF", "JEF", "PIPR", "PJT",
        "EVR", "MC", "GS", "MS"],
    "Asset management and custody": [
        "BLK", "STT", "NTRS", "TROW", "BEN", "IVZ", "AMG", "APAM",
        "VCTR", "FHI", "SEIC", "AB", "WT"],
    "Alternative investment managers": [
        "BX", "KKR", "APO", "ARES", "CG", "TPG", "OWL", "HLNE", "STEP"],
    "Mortgage origination servicing and property information": [
        "RKT", "UWMC", "PFSI", "LDI", "FNF", "FAF", "STC", "NMIH",
        "ESNT", "RDN", "MTG", "ACT"],
    "Banking and credit ecosystem": [
        "JPM", "BAC", "C", "WFC", "USB", "PNC", "TFC", "COF", "FITB", "RF",
        "CFG", "KEY", "HBAN", "MTB", "ALLY", "SYF", "SOFI", "UPST"],
}
ALL_COMPANIES = "All companies"
ALL_TICKERS = list(dict.fromkeys(t for tickers in PEER_GROUPS.values() for t in tickers))

# Names people use in questions (lowercase, matched as whole words after apostrophes
# are removed: "Moody's" -> "moody"). Tickers themselves are matched separately.
COMPANY_ALIASES = {
    "ICE": ["ice", "intercontinental exchange", "intercontinental", "nyse"],
    "NDAQ": ["nasdaq"],
    "CME": ["cme group", "chicago mercantile"],
    "CBOE": ["cboe global", "chicago board options"],
    "SPGI": ["s&p global", "sp global", "standard & poors"],
    "MCO": ["moody", "moodys"],
    "MSCI": ["msci"],
    "FDS": ["factset"],
    "TW": ["tradeweb"],
    "MKTX": ["marketaxess"],
    "BLND": ["blend labs"],
    "NCNO": ["ncino"],
    "BGC": ["bgc group"],
    "VIRT": ["virtu"],
    "VRSK": ["verisk"],
    "EFX": ["equifax"],
    "FICO": ["fair isaac"],
    "BR": ["broadridge"],
    "SSNC": ["ss&c"],
    "FIS": ["fidelity national information"],
    "FISV": ["fiserv"],
    "JKHY": ["jack henry"],
    "QTWO": ["q2 holdings"],
    "ALKT": ["alkami"],
    "V": ["visa"],
    "MA": ["mastercard"],
    "AXP": ["american express", "amex"],
    "PYPL": ["paypal"],
    "XYZ": ["block inc"],
    "GPN": ["global payments"],
    "FOUR": ["shift4"],
    "PAYO": ["payoneer"],
    "EEFT": ["euronet"],
    "WU": ["western union"],
    "RELY": ["remitly"],
    "CPAY": ["corpay"],
    "RPAY": ["repay holdings"],
    "ACIW": ["aci worldwide"],
    "SCHW": ["schwab", "charles schwab"],
    "IBKR": ["interactive brokers"],
    "HOOD": ["robinhood"],
    "LPLA": ["lpl financial"],
    "RJF": ["raymond james"],
    "SF": ["stifel"],
    "JEF": ["jefferies"],
    "PIPR": ["piper sandler"],
    "PJT": ["pjt partners"],
    "EVR": ["evercore"],
    "MC": ["moelis"],
    "GS": ["goldman", "goldman sachs"],
    "MS": ["morgan stanley"],
    "BLK": ["blackrock"],
    "STT": ["state street"],
    "NTRS": ["northern trust"],
    "TROW": ["t rowe", "t. rowe price", "t rowe price"],
    "BEN": ["franklin resources", "franklin templeton"],
    "IVZ": ["invesco"],
    "AMG": ["affiliated managers"],
    "APAM": ["artisan partners"],
    "VCTR": ["victory capital"],
    "FHI": ["federated hermes"],
    "SEIC": ["sei investments"],
    "AB": ["alliancebernstein"],
    "WT": ["wisdomtree"],
    "BX": ["blackstone"],
    "KKR": ["kkr"],
    "APO": ["apollo"],
    "ARES": ["ares management"],
    "CG": ["carlyle"],
    "TPG": ["tpg"],
    "OWL": ["blue owl"],
    "HLNE": ["hamilton lane"],
    "STEP": ["stepstone"],
    "RKT": ["rocket companies"],
    "UWMC": ["uwm holdings", "united wholesale mortgage"],
    "PFSI": ["pennymac"],
    "LDI": ["loandepot"],
    "FNF": ["fidelity national financial"],
    "FAF": ["first american"],
    "STC": ["stewart information"],
    "NMIH": ["nmi holdings"],
    "ESNT": ["essent"],
    "RDN": ["radian"],
    "MTG": ["mgic"],
    "ACT": ["enact holdings"],
    "JPM": ["jpmorgan", "jp morgan", "jpmorgan chase"],
    "BAC": ["bank of america"],
    "C": ["citigroup", "citi"],
    "WFC": ["wells fargo"],
    "USB": ["us bancorp", "u.s. bancorp"],
    "PNC": ["pnc"],
    "TFC": ["truist"],
    "COF": ["capital one"],
    "FITB": ["fifth third"],
    "RF": ["regions financial"],
    "CFG": ["citizens financial"],
    "KEY": ["keycorp"],
    "HBAN": ["huntington bancshares", "huntington"],
    "MTB": ["m&t bank"],
    "ALLY": ["ally financial"],
    "SYF": ["synchrony"],
    "SOFI": ["sofi"],
    "UPST": ["upstart"],
}

# Tickers that are also everyday words: only matched when written in CAPITALS.
# Tickers of 1-2 letters (C, V, MA, MS, ...) are always capitals-only.
WORD_TICKERS = {"ACT", "KEY", "FLY", "OWL", "DAVE", "FOUR", "RELY", "STEP", "ALLY",
                "HOOD", "XYZ", "BEN", "MTG", "USB", "ARES", "APO", "WEX", "STC"}


def _word(phrase):
    """Regex for a whole word/phrase; '-' and '&' count as part of a word, so
    'c-suite' and 'S&P' never match the tickers C or P."""
    return r"(?<![\w&-])" + re.escape(phrase) + r"(?![\w&-])"


def find_tickers(question):
    """Tickers named in a question, in display order.
    - Capitals: 'C', 'MA', 'KEY' match only as written in capitals ('Citigroup (C)').
    - Lowercase tickers of 3+ letters that are not everyday words also match ('ndaq').
    - Company names from COMPANY_ALIASES match in any case ('Moody's', 'jpmorgan')."""
    found = set()
    shouting = question.isupper()      # an all-caps question: skip 1-2 letter tickers
    for t in ALL_TICKERS:
        if shouting and len(t) <= 2:
            continue
        if re.search(_word(t), question):
            found.add(t)
    text = re.sub(r"['’]", "", re.sub(r"['’]s\b", "", question.lower()))
    for t in ALL_TICKERS:
        if len(t) >= 3 and t not in WORD_TICKERS and re.search(_word(t.lower()), text):
            found.add(t)
        if any(re.search(_word(a), text) for a in COMPANY_ALIASES.get(t, [])):
            found.add(t)
    return ordered_tickers(found)


def ticker_key(t):
    """Sort key: core peers first (fixed order), then alphabetical."""
    return (COMPANY_ORDER.index(t), "") if t in COMPANY_ORDER else (len(COMPANY_ORDER), str(t))


def ordered_tickers(tickers):
    return sorted(set(tickers), key=ticker_key)


def ticker_color(ticker):
    """Fixed colour per company, the same in every chart and every selection."""
    if ticker in COMPANY_ORDER:
        return COMPANY_COLORS[COMPANY_ORDER.index(ticker)]
    position = ALL_TICKERS.index(ticker) if ticker in ALL_TICKERS else sum(map(ord, str(ticker)))
    return EXTRA_COLORS[position % len(EXTRA_COLORS)]


def group_options(group):
    """(companies offered in the sidebar, default selection) for a peer group."""
    if group not in PEER_GROUPS:                          # "All companies"
        return list(ALL_TICKERS), list(COMPANY_ORDER)
    if group in ("Focus peers (ICE project)", "ICE and original trading peers"):
        return list(PEER_GROUPS[group]), list(COMPANY_ORDER)
    # Keep ICE and the core peers available so a group can be compared against them.
    extra = [t for t in PEER_GROUPS[group] if t not in COMPANY_ORDER]
    return COMPANY_ORDER + extra, ["ICE"] + extra[:3]


def group_for(tickers, current_group):
    """Peer group that can show these tickers: the current one if it already offers
    all of them, otherwise 'All companies' (used by the chat's Open in Dashboard)."""
    options, _ = group_options(current_group)
    return current_group if all(t in options for t in tickers) else ALL_COMPANIES
