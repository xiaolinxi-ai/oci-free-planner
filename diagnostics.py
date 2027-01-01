"""Log only fixed labels and encrypted launch diagnostics. No private key on runners."""
import base64
import json
import os
import sys
from pathlib import Path

import oci
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MARKER = "OCI_LAUNCH_ERROR_V1 "
CONTEXT = MARKER.encode("ascii")
KNOWN = frozenset({"InternalError", "InternalServerError", "OutOfHostCapacity",
                   "OutOfCapacity", "QuotaExceeded", "LimitExceeded", "InvalidParameter",
                   "NotAuthorizedOrNotFound", "InsufficientServiceLimit", "ServiceUnavailable"})
MAX_ERRORS = 32


def oaep():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=CONTEXT)


def encrypt(public, report):
    key = serialization.load_pem_public_key(public.encode("ascii"))
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 3072:
        raise ValueError("Unexpected diagnostic key")
    session, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
    payload = json.dumps(report, ensure_ascii=False).encode("utf-8")
    body = AESGCM(session).encrypt(nonce, payload, CONTEXT)
    return MARKER + base64.b64encode(key.encrypt(session, oaep()) + nonce + body).decode("ascii")


def decrypt(private, encoded):
    raw = base64.b64decode(encoded, validate=True)
    session = private.decrypt(raw[:384], oaep())
    return json.loads(AESGCM(session).decrypt(raw[384:396], raw[396:], CONTEXT))


def report_failure(client, wr, name, instance, generation):
    """Optional evidence only. The independently verified FAILED status decides recovery."""
    public = os.getenv("OCI_DIAGNOSTIC_PUBLIC_KEY")
    if not public:
        print("::warning::未配置诊断公钥，未记录错误详情。")
        return
    try:
        params = {}
        count = 0
        for _ in range(8):
            page = client.list_work_request_errors(wr.id, **params)
            for item in page.data:
                if count >= MAX_ERRORS:
                    print("::warning::工作请求错误条数超出上限，已截断。")
                    return
                code = str(item.code)
                message = str(item.message)
                report = dict(name=name, generation=generation, work_request_id=wr.id,
                              instance_id=instance, time_finished=str(wr.time_finished),
                              code=code[:256], message=message[:4096],
                              truncated=len(message) > 4096 or len(code) > 256,
                              timestamp=str(getattr(item, "timestamp", "")))
                line = encrypt(public, report)
                print(f"{name} · 创建失败详情 · {code if code in KNOWN else 'Other'} · 已加密")
                print(line, flush=True)
                count += 1
            if not page.next_page:
                if not count:
                    print("工作请求未返回错误条目。")
                return
            params["page"] = page.next_page
        print("::warning::工作请求错误分页超出上限，已截断。")
    except oci.exceptions.ServiceError as exc:
        if exc.status == 429:
            raise
        status = exc.status if type(exc.status) is int else "unknown"
        print(f"::warning::ListWorkRequestErrors HTTP {status}，未能完整记录详情。")
    except Exception:
        # SDK transport exceptions can include the full request URL and IDs.
        print("::warning::读取或加密创建失败详情异常，已隐藏原文。")


if __name__ == "__main__":
    if os.environ.get("GITHUB_ACTIONS") or len(sys.argv) != 2:
        sys.exit("Local only: pipe the workflow log here and pass the private key path.")
    private = serialization.load_pem_private_key(Path(sys.argv[1]).read_bytes(), password=None)
    for line in sys.stdin:
        if MARKER in line:
            encoded = line.partition(MARKER)[2].strip()
            print(json.dumps(decrypt(private, encoded), ensure_ascii=False))
