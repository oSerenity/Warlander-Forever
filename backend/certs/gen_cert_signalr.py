"""Regenerate the local backend's self-signed TLS cert, ADDING the PlayFab
PubSub / Azure SignalR hosts to the SAN so the game's wss:// Party connection
passes TLS against our backend. Backs up the existing cert/key, writes new
cert.pem + key.pem, and prints the DER path to import into CurrentUser\\Root."""
import datetime, os, shutil
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = os.path.dirname(os.path.abspath(__file__))
CERT = os.path.join(HERE, "cert.pem")
KEY  = os.path.join(HERE, "key.pem")
DER  = os.path.join(HERE, "cert-signalr.der")

SANS = [
    "2377d.playfabapi.com",
    "s.playfabapi.com",
    "*.playfabapi.com",
    "telemetry.deeparc.net",
    "*.deeparc.net",
    "deeparc.net",
    # --- PlayFab PubSub / Azure SignalR (Party real-time transport) ---
    "pubsub-signalr-prod-westus3-002.service.signalr.net",
    "*.service.signalr.net",
]

# back up existing
for p in (CERT, KEY):
    if os.path.exists(p):
        b = p + ".bak-presignalr"
        if not os.path.exists(b):
            shutil.copy2(p, b)
            print("backed up", os.path.basename(p), "->", os.path.basename(b))

key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "2377d.playfabapi.com")])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (
    x509.CertificateBuilder()
    .subject_name(subj).issuer_name(subj)
    .public_key(key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - datetime.timedelta(days=1))
    .not_valid_after(now + datetime.timedelta(days=3650))
    .add_extension(x509.SubjectAlternativeName([x509.DNSName(s) for s in SANS]), critical=False)
    .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    .sign(key, hashes.SHA256())
)
with open(KEY, "wb") as f:
    f.write(key.private_bytes(serialization.Encoding.PEM,
                              serialization.PrivateFormat.TraditionalOpenSSL,
                              serialization.NoEncryption()))
with open(CERT, "wb") as f:
    f.write(cert.public_bytes(serialization.Encoding.PEM))
with open(DER, "wb") as f:
    f.write(cert.public_bytes(serialization.Encoding.DER))
print("wrote", CERT)
print("wrote", KEY)
print("wrote", DER)
print("SAN:", SANS)
