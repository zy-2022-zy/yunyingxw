"""Bridge OpenSSL's SM2 DER ciphertext and the platform's hexadecimal format."""

import hashlib
import os
import re
import subprocess

from pyasn1.codec.der.decoder import decode
from pyasn1.codec.der.encoder import encode
from pyasn1.error import PyAsn1Error
from pyasn1.type import namedtype, univ


class CryptoError(Exception):
    pass


class _Sm2Ciphertext(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("x", univ.Integer()),
        namedtype.NamedType("y", univ.Integer()),
        namedtype.NamedType("digest", univ.OctetString()),
        namedtype.NamedType("ciphertext", univ.OctetString()),
    )


class PlatformCrypto:
    def __init__(self, executable: str, public_key: str, private_key: str, order: str):
        self.executable = executable
        self.public_key = public_key
        self.private_key = private_key
        self.digest_first = order == "c1c3c2"

    def _openssl(self, args: list[str], data: bytes) -> bytes:
        try:
            result = subprocess.run(
                [self.executable, *args],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CryptoError("SM2/SM3 处理失败，请核对 OpenSSL、密钥和平台报文格式。") from exc
        return result.stdout

    def encrypt(self, plaintext: bytes) -> str:
        der = self._openssl(["pkeyutl", "-encrypt", "-pubin", "-inkey", self.public_key], plaintext)
        try:
            fields, remaining = decode(der, asn1Spec=_Sm2Ciphertext())
            if remaining:
                raise ValueError("Unexpected DER suffix")
            c1 = b"\x04" + int(fields["x"]).to_bytes(32, "big") + int(fields["y"]).to_bytes(32, "big")
            c3 = fields["digest"].asOctets()
            c2 = fields["ciphertext"].asOctets()
            if len(c3) != 32 or not c2:
                raise ValueError("Unexpected SM2 ciphertext length")
        except (PyAsn1Error, ValueError, OverflowError) as exc:
            raise CryptoError("无法编码 SM2 密文，请核对平台公钥格式。") from exc
        return (c1 + (c3 + c2 if self.digest_first else c2 + c3)).hex()

    def decrypt(self, ciphertext: str) -> bytes:
        if len(ciphertext) < 196 or len(ciphertext) % 2 or not ciphertext.startswith("04") or not re.fullmatch(
            r"[0-9a-fA-F]+", ciphertext
        ):
            raise CryptoError("平台 data 不是约定的 SM2 十六进制密文。")
        raw = bytes.fromhex(ciphertext)
        if self.digest_first:
            c3, c2 = raw[65:97], raw[97:]
        else:
            c3, c2 = raw[-32:], raw[65:-32]
        fields = _Sm2Ciphertext()
        fields["x"] = int.from_bytes(raw[1:33], "big")
        fields["y"] = int.from_bytes(raw[33:65], "big")
        fields["digest"] = c3
        fields["ciphertext"] = c2
        return self._openssl(
            ["pkeyutl", "-decrypt", "-inkey", self.private_key, "-passin", "pass:"],
            encode(fields),
        )

    def sign(self, data: bytes) -> str:
        try:
            digest = hashlib.new("sm3", data).digest()
        except ValueError:
            digest = self._openssl(["dgst", "-sm3", "-binary"], data)
        return digest.hex().upper()
