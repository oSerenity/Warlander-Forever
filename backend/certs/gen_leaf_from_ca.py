"""Issue a new TLS leaf cert signed by the ALREADY-TRUSTED local CA
(warlander-playfab-ca.cer / key.pem.bak-2377only, thumb 750BA11B..., in
CurrentUser\\Root). The leaf carries all the SANs the game talks to, INCLUDING
the PlayFab PubSub / Azure SignalR hosts. Because it chains to the trusted CA,
NO Root-store change is needed. Writes cert.pem (leaf + CA chain) and key.pem."""
import datetime, os
from cryptography import x509
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = os.path.dirname(os.path.abspath(__file__))
CA_CERT = os.path.join(HERE, "warlander-playfab-ca.cer")
CA_KEY  = os.path.join(HERE, "key.pem.bak-2377only")
CERT = os.path.join(HERE, "cert.pem")
KEY  = os.path.join(HERE, "key.pem")

SANS = [
    "2377d.playfabapi.com", "s.playfabapi.com", "*.playfabapi.com",
    "telemetry.deeparc.net", "*.deeparc.net", "deeparc.net",
    "pubsub-signalr-prod-westus3-002.service.signalr.net",
    "*.service.signalr.net",
]

ca_raw = open(CA_CERT, "rb").read()
try: ca = x509.load_pem_x509_certificate(ca_raw)
except Exception: ca = x509.load_der_x509_certificate(ca_raw)
ca_key = serialization.load_pem_private_key(open(CA_KEY, "rb").read(), password=None)

leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
now = datetime.datetime.now(datetime.timezone.utc)
subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "warlander-local-tls")])
cert = (
    x509.CertificateBuilder()
    .subject_name(subj)
    .issuer_name(ca.subject)                       # issued BY the trusted CA
    .public_key(leaf_key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - datetime.timedelta(days=1))
    .not_valid_after(now + datetime.timedelta(days=3650))
    .add_extension(x509.SubjectAlternativeName([x509.DNSName(s) for s in SANS]), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
    .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
    .sign(ca_key, hashes.SHA256())
)
leaf_pem = cert.public_bytes(serialization.Encoding.PEM)
ca_pem   = ca.public_bytes(serialization.Encoding.PEM)
with open(CERT, "wb") as f:
    f.write(leaf_pem + ca_pem)                     # leaf first, then CA chain
with open(KEY, "wb") as f:
    f.write(leaf_key.private_bytes(serialization.Encoding.PEM,
                                   serialization.PrivateFormat.TraditionalOpenSSL,
                                   serialization.NoEncryption()))
print("issued leaf signed by CA 750BA11B; SANs:", SANS)
print("wrote", CERT, "(leaf+CA) and", KEY)
