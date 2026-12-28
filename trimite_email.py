"""
Trimite pe email fisierele de raport DEJA existente in repo (nu genereaza nimic). Ruleaza in GitHub Actions
(workflow-ul trimite_email.yaml). Implicit: CapitalGain.md, CapitalGainTG.txt, Dividende.md, DividendeTG.txt.

Parola si adresele NU se scriu aici. Se pun in GitHub: Settings > Secrets and variables > Actions:
  EMAIL_SENDER   = adresa de pe care se trimite (ex. nume@yahoo.com)
  EMAIL_PASSWORD = parola de APLICATIE (Yahoo/Gmail cer parola de aplicatie, nu parola contului)
Destinatarul vine din comanda /email adresa (sau adresa implicita din workflow).
"""
import os
import re
import smtplib
import ssl
import subprocess
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FISIERE = [f.strip() for f in os.environ.get(
    "FISIERE", "CapitalGain.md,CapitalGainTG.txt,Dividende.md,DividendeTG.txt").split(",") if f.strip()]
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))          # STARTTLS
SMTP_BY_DOMAIN = {
    "yahoo.com": "smtp.mail.yahoo.com", "yahoo.ro": "smtp.mail.yahoo.com",
    "gmail.com": "smtp.gmail.com",
    "outlook.com": "smtp-mail.outlook.com", "hotmail.com": "smtp-mail.outlook.com",
}


def esec(mesaj):
    print(f"EROARE: {mesaj}")
    sys.exit(1)   # workflow-ul devine rosu, ca sa vezi ca nu s-a trimis


def smtp_host(sender):
    host = os.environ.get("SMTP_HOST", "").strip()
    if host:
        return host
    domain = sender.split("@")[-1].lower()
    if domain not in SMTP_BY_DOMAIN:
        esec(f"nu cunosc serverul SMTP pentru {domain}. Seteaza variabila SMTP_HOST in workflow.")
    return SMTP_BY_DOMAIN[domain]


def gaseste_fisier(nume):
    """Cauta fisierul in repo; daca exista mai multe, il ia pe cel mai nou."""
    candidati = [p for p in ROOT.rglob(nume) if ".git" not in p.parts]
    return max(candidati, key=lambda p: p.stat().st_mtime) if candidati else None


def data_modificarii(p):
    """Data ultimului commit care a atins fisierul (UTC), din istoricul git; None daca nu se poate afla."""
    try:
        out = subprocess.run(["git", "log", "-1", "--format=%cI", "--", str(p.relative_to(ROOT))], cwd=ROOT,
                             capture_output=True, text=True, timeout=20).stdout.strip()
        return datetime.fromisoformat(out).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if out else None
    except Exception:
        return None


def trimite(destinatar, fisiere, lipsa):
    sender = os.environ.get("EMAIL_SENDER", "").strip()
    password = os.environ.get("EMAIL_PASSWORD", "").replace(" ", "")
    if not sender or not password:
        esec("lipsesc secretele EMAIL_SENDER / EMAIL_PASSWORD din GitHub (Settings > Secrets and variables > Actions).")

    azi = datetime.now().strftime("%Y-%m-%d")
    nota = f"<p><b>Lipsesc:</b> {', '.join(lipsa)}</p>" if lipsa else ""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = destinatar
    msg["Subject"] = f"Raport portofoliu XTB - {azi}"
    msg.set_content("Raport portofoliu. Fisiere atasate: " + ", ".join(p.name for p in fisiere)
                    + (". Lipsesc: " + ", ".join(lipsa) if lipsa else ""))
    def linie(p):
        d = data_modificarii(p)
        return f"<li>{p.name}" + (f" (actualizat {d})" if d else "") + "</li>"
    msg.add_alternative(
        f"<h2>Raport portofoliu XTB</h2><p>Data trimiterii: {azi}</p>"
        f"<p>Fisiere atasate:</p><ul>{''.join(linie(p) for p in fisiere)}</ul>{nota}",
        subtype="html")
    for p in fisiere:
        subtype = "markdown" if p.suffix.lower() == ".md" else "plain"
        msg.add_attachment(p.read_bytes(), maintype="text", subtype=subtype, filename=p.name)

    host = smtp_host(sender)
    try:
        with smtplib.SMTP(host, SMTP_PORT, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(sender, password)
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        esec(f"{host} a refuzat logarea. EMAIL_PASSWORD trebuie sa fie o 'parola de aplicatie' generata din contul de email.")
    except Exception as e:
        esec(f"trimiterea a esuat ({e.__class__.__name__}) prin {host}.")


def main():
    destinatar = os.environ.get("DESTINATAR", "").strip()
    if not EMAIL_RE.match(destinatar):
        esec("adresa destinatarului lipseste sau nu e valida.")

    gasite, lipsa = [], []
    for nume in FISIERE:
        p = gaseste_fisier(nume)
        (gasite if p else lipsa).append(p or nume)
    if not gasite:
        esec("nu am gasit niciunul dintre " + ", ".join(FISIERE) + " in repo.")

    trimite(destinatar, gasite, lipsa)
    print(f"Email trimis la {destinatar} cu: " + ", ".join(p.name for p in gasite)
          + (f". Lipsesc: {', '.join(lipsa)}" if lipsa else ""))


if __name__ == "__main__":
    main()
