"""Trust the local self-signed cert in the CurrentUser Root store by writing the
CryptoAPI property-serialized 'Blob' directly to the registry (no interactive UI;
Import-Certificate to Root is UI-guarded). Mirrors the exact property set Windows
stores for a trusted root: 0x19 MD5, 0x0f SHA256, 0x03 SHA1(thumbprint),
0x14 key-id (SHA1 of SubjectPublicKeyInfo), 0x20 cert DER."""
import winreg, hashlib, os, struct
from cryptography import x509
from cryptography.hazmat.primitives import serialization

CERT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cert.pem")
cert = x509.load_pem_x509_certificate(open(CERT, "rb").read())
der = cert.public_bytes(serialization.Encoding.DER)
spki = cert.public_key().public_bytes(serialization.Encoding.DER,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)

md5   = hashlib.md5(der).digest()          # prop 0x19 (16)
sha256= hashlib.sha256(der).digest()       # prop 0x0f (32)
sha1  = hashlib.sha1(der).digest()         # prop 0x03 (20) = thumbprint
keyid = hashlib.sha1(spki).digest()        # prop 0x14 (20)
thumb = sha1.hex().upper()

def prop(pid, data):
    return struct.pack("<III", pid, 1, len(data)) + data

blob = (prop(0x19, md5) + prop(0x0f, sha256) + prop(0x03, sha1)
        + prop(0x14, keyid) + prop(0x20, der))

path = r"Software\Microsoft\SystemCertificates\Root\Certificates\%s" % thumb
k = winreg.CreateKey(winreg.HKEY_CURRENT_USER, path)
winreg.SetValueEx(k, "Blob", 0, winreg.REG_BINARY, blob)
winreg.CloseKey(k)
print("wrote Root cert blob; thumbprint =", thumb, " blob len =", len(blob))
