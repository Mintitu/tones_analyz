import os
import re
import threading
import time
from pathlib import Path

import requests
from flask import Flask, request

app = Flask(__name__)

GITHUB_USER = "Mintitu"
REPO_NAME = "tones_analyz"
EMAIL_IMPLICIT = "george.tones@yahoo.com"
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# comanda Telegram -> workflow GitHub.
#   files   = numele exacte incercate pe rand (.github/workflows/); 'keyword' = rezerva: daca niciun nume nu exista,
#             caut in lista de workflow-uri unul al carui nume de fisier contine cuvantul.
COMMANDS = {
    "signals":   {"files": ["1-Signals.yaml", "1-Signals.yml"], "keyword": "signals",
                  "desc": "Semnale Swing (/signals backtest, /signals all)"},
    "analiza":   {"files": ["1.Analiza.yaml", "1.Analiza.yml"], "keyword": "analiza",
                  "desc": "Analiza Portofoliului"},
    "drop":      {"files": ["1.SP500-drop.yaml", "1.SP500-drop.yml", "1.sp500-drop.yaml", "1.sp500-drop.yml"],
                  "keyword": "drop", "desc": "Scaderi Mari S&P500 + oportunitati swing"},
    "week":      {"files": ["2.Weekly.yml", "2.Weekly.yml"], "keyword": "weekly",
                  "desc": "Raport Saptamanal"},
    "dividende": {"files": ["3.Dividende.yml", "3.Dividende.yml"], "keyword": "dividende",
                  "desc": "Raport Dividende"},
    "capital":   {"files": ["4.CapitalGain.yml", "4.CapitalGain.yml"], "keyword": "capitalgain",
                  "desc": "Raport Capital Gain"},
    "email":     {"files": ["trimite_email.yml", "trimite_email.yml"], "keyword": "email",
                  "desc": "Trimite 3 fisiere pe email (/email adresa)"},
}
ALIASES = {"weekly": "week", "dividend": "dividende", "gain": "capital", "capitalgain": "capital",
           "capital_gain": "capital"}
SIGNALS_MODES = {"": "scan", "scan": "scan", "backtest": "backtest", "all": "both", "toate": "both", "both": "both"}

GH_PAT = os.environ.get("GH_PAT", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://tones-analyz.onrender.com").rstrip("/")


# ----------------------------------------------------------------------------- Telegram
def setup_webhook():
    """Seteaza webhook-ul DOAR daca nu e deja setat corect.
    Important: NU stergem mesajele in asteptare (drop_pending_updates), altfel comanda care a trezit
    serverul s-ar pierde la fiecare pornire."""
    if not TELEGRAM_BOT_TOKEN:
        print("Lipseste TELEGRAM_BOT_TOKEN in Render > Environment.")
        return
    wanted = BASE_URL + "/"
    try:
        info = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getWebhookInfo", timeout=15).json()
        if info.get("ok") and info.get("result", {}).get("url") == wanted:
            print("Webhook deja setat corect; nu il schimb.")
            return
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setWebhook",
                          json={"url": wanted}, timeout=15)
        print(f"setWebhook -> {wanted} : HTTP {r.status_code} {r.json().get('description', '')}")
    except Exception:
        print("Eroare la verificarea/setarea webhook-ului (conexiune).")  # fara exceptie: contine tokenul


def setup_commands():
    """Meniul de comenzi din Telegram (apare cand scrii '/')."""
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        commands = [{"command": k, "description": v["desc"][:250]} for k, v in COMMANDS.items()]
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands",
                          json={"commands": commands}, timeout=15)
        print(f"setMyCommands: HTTP {r.status_code}")
    except Exception:
        print("Eroare la setarea meniului de comenzi.")


def send_telegram_message(chat_id, text):
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                      json={"chat_id": chat_id, "text": text}, timeout=15)
    except Exception:
        print("Nu am putut trimite mesajul pe Telegram.")


# ----------------------------------------------------------------------------- GitHub
def _headers():
    return {"Authorization": f"Bearer {GH_PAT}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def trigger_workflow(workflow, inputs=None):
    """workflow = nume de fisier (ex. 1-Signals.yaml) sau id numeric."""
    url = f"https://api.github.com/repos/{GITHUB_USER}/{REPO_NAME}/actions/workflows/{workflow}/dispatches"
    body = {"ref": "main"}
    if inputs:
        body["inputs"] = inputs
    return requests.post(url, json=body, headers=_headers(), timeout=20)


def list_workflows():
    r = requests.get(f"https://api.github.com/repos/{GITHUB_USER}/{REPO_NAME}/actions/workflows?per_page=100",
                     headers=_headers(), timeout=20)
    return r.json().get("workflows", []) if r.ok else None


def gh_error_text(res):
    text = res.text[:300]
    if res.status_code == 422 and "workflow_dispatch" in res.text:
        text += "\n(Workflow-ul nu are 'workflow_dispatch:' in fisierul .yaml.)"
    return f"Eroare GitHub {res.status_code}: {text}"


def latest_run_id(workflow):
    """Cel mai nou id de rulare (pornita manual) al workflow-ului; 0 daca nu exista sau nu se poate afla."""
    try:
        r = requests.get(f"https://api.github.com/repos/{GITHUB_USER}/{REPO_NAME}/actions/workflows/{workflow}/runs"
                         f"?event=workflow_dispatch&per_page=1", headers=_headers(), timeout=20)
        runs = r.json().get("workflow_runs", []) if r.ok else []
        return runs[0]["id"] if runs else 0
    except Exception:
        return 0


def confirm_run(chat_id, workflow, name, before_id):
    """Dupa pornire: verifica ca a aparut cu adevarat o rulare noua si trimite linkul (sau un avertisment)."""
    try:
        for _ in range(5):
            time.sleep(5)
            r = requests.get(f"https://api.github.com/repos/{GITHUB_USER}/{REPO_NAME}/actions/workflows/{workflow}/runs"
                             f"?event=workflow_dispatch&per_page=3", headers=_headers(), timeout=20)
            runs = [x for x in (r.json().get("workflow_runs", []) if r.ok else []) if x["id"] > before_id]
            if runs:
                send_telegram_message(chat_id, f"Rulare pornita ({name}): {runs[0]['html_url']}")
                return
        send_telegram_message(chat_id, f"GitHub a acceptat comanda, dar nu vad nicio rulare noua pentru {name} dupa 25 s. "
                                       f"Verifica fila Actions (workflow-ul poate avea o eroare de configurare).")
    except Exception:
        print("Nu am putut confirma rularea.")


def start_workflow(chat_id, workflow, name, ok_text, inputs, note=""):
    """Trimite comanda de pornire; la succes lanseaza in fundal verificarea ca rularea chiar a aparut."""
    before = latest_run_id(workflow)
    res = trigger_workflow(workflow, inputs)
    print(f"GitHub API ({name}) status: {res.status_code}")
    if res.status_code != 204:
        send_telegram_message(chat_id, gh_error_text(res))
        return
    send_telegram_message(chat_id, f"{ok_text} ({name}){note}")
    threading.Thread(target=confirm_run, args=(chat_id, workflow, name, before), daemon=True).start()


def pick_workflows(workflows, spec):
    """Workflow-urile care se potrivesc comenzii: intai numele exacte (in ordinea din spec), apoi cuvantul-cheie."""
    exact = []
    for want in spec["files"]:                                  # potrivire exacta, apoi fara diferente de litere
        for w in workflows:
            if Path(w["path"]).name == want and w not in exact:
                exact.append(w)
    for want in spec["files"]:
        for w in workflows:
            if Path(w["path"]).name.lower() == want.lower() and w not in exact:
                exact.append(w)
    others = [w for w in workflows if spec["keyword"] in Path(w["path"]).name.lower() and w not in exact]
    return exact + others


def run_command(chat_id, key, ok_text, inputs=None):
    """Gaseste workflow-ul comenzii in lista din repo (rezistent la litere mari/mici, .yml/.yaml, duplicate),
    verifica ca e activ si il porneste."""
    spec = COMMANDS[key]
    try:
        workflows = list_workflows()
        if workflows is None:                                   # lista indisponibila: incerc numele pe rand
            for name in spec["files"]:
                res = trigger_workflow(name, inputs)
                print(f"GitHub API ({name}) status: {res.status_code}")
                if res.status_code != 404:
                    if res.status_code == 204:
                        send_telegram_message(chat_id, f"{ok_text} ({name})")
                    else:
                        send_telegram_message(chat_id, gh_error_text(res))
                    return
            send_telegram_message(chat_id, f"Nu gasesc workflow-ul pentru /{key} si nu pot lista workflow-urile "
                                           f"(verifica GH_PAT: Actions Read and write).")
            return

        matches = pick_workflows(workflows, spec)
        if not matches:
            names = ", ".join(Path(w["path"]).name for w in workflows) or "niciunul"
            send_telegram_message(chat_id, f"Nu gasesc workflow pentru /{key}. Workflow-uri existente: {names}")
            return
        target = matches[0]
        tname = Path(target["path"]).name
        if target.get("state", "active") != "active":
            send_telegram_message(chat_id, f"Workflow-ul {tname} este dezactivat (stare: {target.get('state')}). "
                                           f"Activeaza-l din fila Actions (butonul 'Enable workflow') si incearca din nou.")
            return
        note = ""
        if len(matches) > 1:
            others = ", ".join(Path(w["path"]).name for w in matches[1:])
            note = f"\nAtentie: mai exista si {others}. Sterge-l pe cel vechi din .github/workflows/."
        start_workflow(chat_id, target["id"], tname, ok_text, inputs, note)
    except Exception:
        send_telegram_message(chat_id, "Eroare la conectarea cu GitHub.")


HELP = ("Sunt treaz. Comenzi:\n/signals [backtest|all] - semnale swing\n/analiza - analiza portofoliului\n"
        "/drop - scaderi mari S&P 500\n/week - raport saptamanal\n/dividende - raport dividende\n"
        "/capital - raport capital gain\n/email [adresa] - trimite fisierele pe email")


@app.route("/", methods=["GET", "POST"])
@app.route("/webhook", methods=["POST"])
def home():
    if request.method == "GET":
        return "Botul este activ!", 200

    data = request.get_json(silent=True) or {}
    message = data.get("message")
    if not message:
        return "OK", 200

    chat_id = message["chat"]["id"]
    parts = (message.get("text") or "").split()
    raw = parts[0].split("@")[0].lstrip("/").lower() if parts and parts[0].startswith("/") else ""
    command = ALIASES.get(raw, raw)
    arg = parts[1] if len(parts) > 1 else ""

    if not ALLOWED_CHAT_ID:
        send_telegram_message(chat_id, f"Chat ID-ul tau este {chat_id}. Pune-l in Render > Environment "
                                       f"ca TELEGRAM_CHAT_ID.")
        return "OK", 200
    if str(chat_id) != ALLOWED_CHAT_ID:
        return "OK", 200  # ignora pe oricine altcineva

    if command == "signals":
        mode = SIGNALS_MODES.get(arg.lower())
        if mode is None:
            send_telegram_message(chat_id, "Foloseste: /signals (semnale de azi), /signals backtest, /signals all")
        else:
            what = {"scan": "semnalele de azi", "backtest": "backtestul", "both": "semnalele de azi si backtestul"}[mode]
            send_telegram_message(chat_id, f"Pornesc {what} pe GitHub...")
            run_command(chat_id, "signals", "GitHub Actions a pornit. Rezultatul vine in cateva minute.",
                        inputs={"mode": mode})

    elif command == "email":
        destinatar = arg or EMAIL_IMPLICIT
        if not EMAIL_RE.match(destinatar):
            send_telegram_message(chat_id, "Adresa de email nu este valida. Exemplu: /email nume@domeniu.com")
        else:
            send_telegram_message(chat_id, f"Trimit cele 3 fisiere pe email la {destinatar}...")
            run_command(chat_id, "email", "Workflow-ul de email a pornit. Emailul ajunge in cateva minute.",
                        inputs={"destinatar": destinatar})

    elif command in COMMANDS:                       # analiza, drop, week, dividende, capital
        send_telegram_message(chat_id, f"Pornesc /{command} pe GitHub...")
        run_command(chat_id, command, "GitHub Actions a pornit. Rezultatul vine in cateva minute.")

    else:
        # Orice alt mesaj/comanda trezeste serverul si primeste confirmare
        send_telegram_message(chat_id, HELP)

    return "OK", 200


setup_webhook()
setup_commands()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
