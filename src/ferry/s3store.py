"""Small S3 transport; conditional PUTs only, deliberately no DELETE operation.

Call probe() before create() or replace(). Each save carries a fresh metadata id, independent
of its body or writer. Keep Undecided.save and pass it to retry() to resume that
same save. An unresolved request must never be treated as a refusal. Every body
must be unique (include a counter and writer): a repeated body can repeat an etag
and make an old If-Match valid again; the transport cannot prevent that ABA case.
Resolve an Undecided save before starting another save of the same key, or your
own earlier write may look like another writer's. Lost means not the current
version: a save may have been written and replaced before it was confirmed.
After Lost read again; never assume your change is missing.
Timeouts apply per connect and per read, not to the whole call; callers with a
deadline must check their own clock.

This four-operation client avoids adding botocore to ferry's PyYAML runtime
baseline and keeps save identity explicit instead of hiding writes behind SDK
retries. The cost is maintaining our own signer; published AWS SigV4 fixtures
check it. The caller supplies a credentials function returning (access, secret,
session token or None), called for every request; no lookup, caching or refresh
happens here. Write 401/403 raises AccessDenied carrying the save for retry with
new credentials, never Written or Lost. Credential XML codes such as ExpiredToken
also raise AccessDenied regardless of status. Other refused PUTs carry their save
in WriteRefused, or Undecided on retry. Reads do not retry a 4xx.
"""
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import ssl
import threading
import time
from urllib.parse import quote, urlsplit
from typing import Optional
import uuid
import xml.etree.ElementTree as ET

class StoreError(RuntimeError):
    """Sanitized transport or protocol failure; bounded public diagnostics only."""

    def __init__(self, message, status=None, code=None):
        self.status = status if isinstance(status, int) and 100 <= status <= 599 else None
        self.code = code if isinstance(code, str) and 0 < len(code) <= 64 and all(
            c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in code) else None
        super().__init__(message)


def error_code(body):
    """Extract only the protocol code, never message or body text."""
    try:
        root = ET.fromstring(body)
        return next((node.text for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "Code"), None)
    except (ET.ParseError, LookupError):
        return None

class _CredentialsError(StoreError):
    """Credentials could not be obtained; no request was sent."""

class Unreachable(StoreError):
    """No usable response from the endpoint after bounded retries."""

class BucketMissing(StoreError):
    """The endpoint reports NoSuchBucket, not an absent object."""

class ConditionsNotEnforced(StoreError):
    """The endpoint failed an explicit conditional-write proof."""

class _SigningError(StoreError):
    """Signing failed before any request was sent."""

class WriteRefused(StoreError):
    """PUT refused; retain the save rather than silently starting another."""

    def __init__(self, save, status=None, code=None):
        super().__init__("S3 write refused", status, code)
        self.save = save

class AccessDenied(WriteRefused):
    """Read/write authentication failed; reconciliation retains the same save."""

    def __init__(self, save=None, status=None, code=None):
        StoreError.__init__(self, "S3 access denied", status, code)
        self.save = save

class Undecided(StoreError):
    """A write may have happened; retain save and resume with store.retry(save)."""

    def __init__(self, save, *, rejected_match=False, status=None, code=None):
        super().__init__("S3 write outcome undecided", status, code)
        self.save = save
        self._rejected_match = rejected_match


@dataclass(frozen=True, repr=False)
class Save:
    """One immutable write: bare etag condition and identity, not wire form."""
    key: str
    body: bytes
    condition: tuple
    save_id: str


@dataclass(frozen=True)
class Written:
    etag: str = field(repr=False)


@dataclass(frozen=True)
class Lost:
    pass


LOST = Lost()


@dataclass(frozen=True)
class Object:
    body: bytes = field(repr=False)
    etag: str = field(repr=False)


def sign(method, path, query, headers, body, access, secret, region, stamp):
    """Return SigV4 headers. Paths are already S3-encoded, never normalized."""
    headers = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    digest = hashlib.sha256(body).hexdigest()
    headers["x-amz-date"] = stamp
    headers["x-amz-content-sha256"] = digest
    names = ";".join(sorted(headers))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    canonical = "\n".join((method, path, query, canonical_headers, names, digest))
    date = stamp[:8]
    scope = f"{date}/{region}/s3/aws4_request"
    message = "\n".join(("AWS4-HMAC-SHA256", stamp, scope,
                          hashlib.sha256(canonical.encode()).hexdigest()))
    key = ("AWS4" + secret).encode()
    for value in (date, region, "s3", "aws4_request"):
        key = hmac.new(key, value.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
                                f"SignedHeaders={names}, Signature={signature}")
    return headers


class S3Store:
    def __init__(self, endpoint, bucket, credentials, *, region="us-east-1",
                 virtual_hosted=False, ca_file=None, connect_timeout=5, read_timeout=10):
        # No implicit plaintext, URL credentials, query strings, or proxy redirects.
        endpoint = endpoint if "://" in endpoint else "https://" + endpoint
        parsed = urlsplit(endpoint)
        if (parsed.scheme not in ("https", "http") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/") or not bucket
                or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in bucket)
                or connect_timeout <= 0 or read_timeout <= 0):
            raise StoreError("invalid S3 configuration")
        self.endpoint, self.bucket = endpoint.rstrip("/"), bucket  # for messages
        self.host = f"{bucket}.{parsed.hostname}" if virtual_hosted else parsed.hostname
        self.port = parsed.port
        self.base = "/" if virtual_hosted else "/" + bucket + "/"
        self.tls = parsed.scheme == "https"
        invalid_ca = False
        try:
            self.context = ssl.create_default_context(cafile=ca_file) if self.tls else None
        except (OSError, ValueError):
            invalid_ca = True
        if invalid_ca:
            raise StoreError("S3 CA configuration failed")
        self.credentials, self.region = credentials, region
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self._quoted = None

    def _request(self, method, key, body=b"", headers=None, query=None):
        path = self.base + quote(key, safe="/-_.~")
        query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
                         for k, v in sorted((query or {}).items()))
        host = f"[{self.host}]" if ":" in self.host else self.host
        if self.port is not None:
            host += f":{self.port}"
        unavailable = False
        try:
            access, secret, token = self.credentials()
        except Exception:
            unavailable = True
        if unavailable:
            raise _CredentialsError("S3 credentials unavailable")
        headers = {"host": host, **(headers or {})}
        if token is not None:
            headers["x-amz-security-token"] = token
        invalid = False
        try:
            headers = sign(method, path, query, headers, body, access, secret, self.region,
                           datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        except Exception:
            invalid = True
        if invalid:
            raise _SigningError("S3 signing failed")
        connection = None
        try:
            if self.tls:
                connection = http.client.HTTPSConnection(self.host, self.port,
                    timeout=self.connect_timeout, context=self.context)
            else:
                connection = http.client.HTTPConnection(self.host, self.port,
                    timeout=self.connect_timeout)
            connection.connect()
            connection.sock.settimeout(self.read_timeout)
            connection.request(method, path + ("?" + query if query else ""), body, headers)
            response = connection.getresponse()
            data = response.read()  # IncompleteRead is an uncertainty, not a successful GET.
            return response.status, dict(response.getheaders()), data
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            if connection is not None:
                connection.close()
        raise Unreachable("S3 endpoint unreachable")

    def _read(self, key, query=None):
        # Only reads are safe to repeat silently. A 4xx is always final.
        response = None
        for attempt in range(3):
            try:
                response = self._request("GET", key, query=query)
                if response[0] < 500:
                    return response
            except _CredentialsError:
                raise
            except StoreError:
                pass
            if attempt < 2:
                time.sleep(0.05)
        raise Unreachable("S3 read retries exhausted", response[0] if response else None,
                         error_code(response[2]) if response else None)

    def _get(self, key):
        status, headers, body = self._read(key)
        headers = {k.lower(): v for k, v in headers.items()}
        code = error_code(body) if status >= 300 else None
        if code == "NoSuchBucket":
            raise BucketMissing("S3 bucket missing", status, code)
        if status in (401, 403) or code == "AccessDenied":
            raise AccessDenied(status=status, code=code)
        if status == 404 and code in (None, "NoSuchKey", "NotFound"):
            return None
        if status != 200 or not headers.get("etag"):
            raise StoreError("S3 read failed", status, code)
        return Object(body, headers["etag"]), headers.get("x-amz-meta-ferry-save-id")

    def get(self, key):
        result = self._get(key)
        return result[0] if result else None

    def versioning(self):
        """Read bucket versioning; unreadable replies never imply it is off."""
        status, _, body = self._read("", query={"versioning": ""})
        code = error_code(body) if status >= 300 else None
        if code == "NoSuchBucket":
            raise BucketMissing("S3 bucket missing", status, code)
        if status in (401, 403) or code == "AccessDenied":
            raise AccessDenied(status=status, code=code)
        if status != 200:
            raise StoreError("S3 GetBucketVersioning failed", status, code)
        try:
            root = ET.fromstring(body)
            for element in root.iter():
                element.tag = element.tag.rsplit("}", 1)[-1]
            if root.tag != "VersioningConfiguration":
                raise ValueError
            statuses = root.findall("Status")
            if not statuses:
                return "off"
            if len(statuses) == 1 and statuses[0].text in ("Enabled", "Suspended"):
                return statuses[0].text.lower()
        except (ET.ParseError, ValueError):
            pass
        raise StoreError("S3 GetBucketVersioning response invalid", status)

    def add(self, key, body):
        """Send If-None-Match without a probe, for immutable audit records.

        Servers may not enforce this on buckets with versions; the caller must
        read the oldest version. retry() resumes the same save unchanged.
        """
        return self._save(key, body, ("if-none-match", "*"))

    def create(self, key, body):
        if self._quoted is None:
            raise StoreError("S3 conditional-write probe required")
        return self._save(key, body, ("if-none-match", "*"))

    def replace(self, key, body, etag):
        if self._quoted is None:
            raise StoreError("S3 conditional-write probe required")
        return self._save(key, body, ("if-match", etag.strip('"')))

    def _save(self, key, body, condition):
        save = Save(key, body, condition, uuid.uuid4().hex)
        return self._send(save)

    def retry(self, save):
        """Resume exactly one undecided save, reading before repeating its PUT."""
        observed, read_failed = None, False
        try:
            observed = self._get(save.key)
        except AccessDenied as error:
            raise AccessDenied(save, error.status, error.code) from None
        except BucketMissing as error:
            raise WriteRefused(save, error.status, error.code) from None
        except StoreError:
            read_failed = True
        if read_failed:
            raise Undecided(save)
        if observed and observed[1] == save.save_id:
            return Written(observed[0].etag)
        return self._send(save, resuming=True)

    def _send(self, save, resuming=False, *, quoted=None, switch=True):
        quoted = self._quoted if quoted is None else quoted
        condition, value = save.condition
        if condition == "if-match":
            if quoted is None:
                raise Undecided(save)
            value = f'"{value}"' if quoted else value
        headers = {condition: value, "x-amz-meta-ferry-save-id": save.save_id}
        status, code = None, None
        credential_failure = signing_failure = False
        try:
            status, response, body = self._request("PUT", save.key, save.body, headers)
        except _CredentialsError:
            credential_failure = True
        except _SigningError:
            signing_failure = True
        except StoreError:
            pass  # The request may still be in flight; only its own id confirms it.
        else:
            response = {k.lower(): v for k, v in response.items()}
            code = error_code(body) if status >= 300 else None
            # AWS S3 Error documentation in botocore's service model; Ceph
            # v19.2.3 rgw_common.cc maps access/signature/clock codes as well.
            if status in (401, 403) or code in {
                    "ExpiredToken", "TokenRefreshRequired", "InvalidToken",
                    "InvalidAccessKeyId", "SignatureDoesNotMatch",
                    "RequestTimeTooSkewed", "AccessDenied"}:
                raise AccessDenied(save, status, code)
            if status in (200, 201) and response.get("etag"):
                return Written(response["etag"])
            if not resuming and (status in (405, 411) or (status, code) in {
                    (400, "EntityTooLarge"), (404, "NoSuchBucket"),
                    (301, "PermanentRedirect"), (400, "AuthorizationHeaderMalformed")}):
                raise WriteRefused(save, status, code)
        if credential_failure or signing_failure:
            if resuming:
                raise Undecided(save)
            raise _CredentialsError("S3 credentials unavailable") if credential_failure else _SigningError("S3 signing failed")
        observed, read_failed = None, False
        try:
            observed = self._get(save.key)
        except AccessDenied as error:
            raise AccessDenied(save, error.status, error.code) from None
        except BucketMissing as error:
            raise WriteRefused(save, error.status, error.code) from None
        except StoreError:
            read_failed = True
        if read_failed:
            raise Undecided(save, status=status, code=code)
        if observed and observed[1] == save.save_id:
            return Written(observed[0].etag)
        unchanged = (observed is not None and save.condition[0] == "if-match"
                     and observed[0].etag.strip('"') == save.condition[1].strip('"'))
        if status in (409, 412) and observed and not unchanged:
            return LOST
        if status in (409, 412) and unchanged and switch:
            try:
                self._prove_match(not quoted)
            except StoreError:
                pass  # The alternate form is never used on a real key unproven.
            else:
                result = self._send(save, resuming=True, quoted=not quoted, switch=False)
                if isinstance(result, Written):
                    self._quoted = not quoted
                return result
        # An unchanged version proves neither refusal nor ownership.
        raise Undecided(save, rejected_match=status in (409, 412) and unchanged, status=status, code=code)

    def _prove_match(self, quoted, prefix=".ferry-probe/"):
        key = prefix + uuid.uuid4().hex
        first = self.add(key, b"probe-1")
        if not isinstance(first, Written) or self.add(key, b"probe-2") != LOST:
            raise StoreError("S3 probe: create condition not enforced")
        trial_save = Save(key, b"probe-3", ("if-match", first.etag.strip('"')), uuid.uuid4().hex)
        trial = self._send(trial_save, quoted=quoted, switch=False)
        observed = self._get(key)
        if not isinstance(trial, Written) or not observed or observed[1] != trial_save.save_id:
            raise StoreError("S3 probe: save metadata missing")
        wrong_save = Save(key, b"probe-4", ("if-match", "0" * 32), uuid.uuid4().hex)
        if self._send(wrong_save, quoted=quoted, switch=False) != LOST:
            raise StoreError("S3 probe: wrong etag not refused")

    def probe(self, prefix=".ferry-probe/"):
        """Prove both conditions on throwaway keys; publish only a proven form."""
        self._quoted = None
        try:
            for quoted in (True, False):
                try:
                    self._prove_match(quoted, prefix)
                except Undecided as error:
                    if error._rejected_match:
                        continue
                    raise
                self._race_conditions(quoted, prefix)
                self._quoted = quoted
                return
        except (WriteRefused, Unreachable, BucketMissing, ConditionsNotEnforced):
            raise
        except Undecided as error:
            if error.status is None or error.status >= 500:
                raise Unreachable("S3 conditional-write probe unreachable", error.status, error.code) from None
        except StoreError:
            pass
        raise ConditionsNotEnforced("S3 conditional-write probe failed: conditions not enforced")

    def _race_conditions(self, quoted, prefix):
        # Sequential correctness is insufficient on versioned Ceph buckets.
        with ThreadPoolExecutor(max_workers=8) as workers:
            for _ in range(5):
                key = prefix + uuid.uuid4().hex
                for kind in ("if-none-match", "if-match"):
                    etag = "*" if kind == "if-none-match" else self.get(key).etag.strip('"')
                    barrier = threading.Barrier(8)
                    def contender(number):
                        save = Save(key, uuid.uuid4().hex.encode(), (kind, etag), uuid.uuid4().hex)
                        barrier.wait(timeout=10)
                        return self._send(save, quoted=quoted, switch=False)
                    results = list(workers.map(contender, range(8)))
                    if sum(isinstance(result, Written) for result in results) != 1:
                        raise ConditionsNotEnforced(
                            "S3 conditional-write probe failed: concurrent " + kind + " not enforced")

    def list(self, prefix):
        """Return keys from every ListObjectsV2 page; malformed pages fail closed."""
        keys, token, seen = [], None, set()
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token is not None:
                query["continuation-token"] = token
            status, _, body = self._read("", query=query)
            if status != 200:
                code = error_code(body) if status >= 300 else None
                raise StoreError("S3 bucket missing" if code == "NoSuchBucket" else "S3 list failed", status, code)
            try:
                root = ET.fromstring(body)
                ns = "{http://s3.amazonaws.com/doc/2006-03-01/}"
                if root.tag != ns + "ListBucketResult":
                    raise ValueError
                keys.extend(item.findtext(ns + "Key") for item in root.findall(ns + "Contents"))
                truncated = root.findtext(ns + "IsTruncated")
                if truncated == "false" and all(isinstance(k, str) for k in keys):
                    return keys
                token = root.findtext(ns + "NextContinuationToken")
                if truncated != "true" or not token or token in seen:
                    raise ValueError
                seen.add(token)
                continue
            except (ET.ParseError, LookupError, ValueError):
                pass
            raise StoreError("S3 list response invalid", status)

    def versions(self, key):
        """Oldest-first exact-key versions, including delete markers and save ids.

        Listing order breaks timestamp ties: S3 lists newest versions first.
        Never substitute a current-name GET for a version-specific read.
        """
        entries, marker, seen = [], None, set()
        while True:
            query = {"versions": "", "prefix": key}
            if marker is not None:
                query.update(zip(("key-marker", "version-id-marker"), marker))
            status, _, body = self._read("", query=query)
            if status != 200:
                raise StoreError("S3 version listing failed")
            try:
                root = ET.fromstring(body)
                # Ceph omits the namespace on some bucket configuration replies.
                for element in root.iter():
                    element.tag = element.tag.rsplit("}", 1)[-1]
                if root.tag != "ListVersionsResult":
                    raise ValueError
                for element in root:
                    if element.tag not in ("Version", "DeleteMarker"):
                        continue
                    if element.findtext("Key") != key:
                        continue
                    version_id = element.findtext("VersionId")
                    if not version_id:
                        raise ValueError
                    deleted = element.tag == "DeleteMarker"
                    if deleted:
                        entries.append(Version(version_id, None, None, True))
                        continue
                    answer, headers, data = self._read(key, query={"versionId": version_id})
                    headers = {name.lower(): value for name, value in headers.items()}
                    if answer != 200 or not headers.get("etag"):
                        raise ValueError
                    entries.append(Version(version_id, data,
                                           headers.get("x-amz-meta-ferry-save-id"), False))
                truncated = root.findtext("IsTruncated")
                if truncated == "false":
                    return list(reversed(entries))
                marker = (root.findtext("NextKeyMarker"), root.findtext("NextVersionIdMarker"))
                if truncated != "true" or not all(marker) or marker in seen:
                    raise ValueError
                seen.add(marker)
            except (ET.ParseError, ValueError, LookupError):
                raise StoreError("S3 version response invalid") from None

    def object_lock(self):
        """Return retained, unlocked-retention, none or unknown; never a gate."""
        try:
            status, _, body = self._read("", query={"object-lock": ""})
            if status == 404:
                root = ET.fromstring(body)
                code = next((node.text for node in root.iter()
                             if node.tag.rsplit("}", 1)[-1] == "Code"), None)
                return "none" if code == "ObjectLockConfigurationNotFoundError" else "unknown"
            if status != 200:
                return "unknown"
            root = ET.fromstring(body)
            for element in root.iter():
                element.tag = element.tag.rsplit("}", 1)[-1]
            if root.tag != "ObjectLockConfiguration":
                return "unknown"
            if root.findtext("ObjectLockEnabled") != "Enabled":
                return "none"
            retention = root.find("Rule/DefaultRetention")
            if retention is None:
                return "unlocked-retention"
            duration = retention.findtext("Days") or retention.findtext("Years")
            if retention.findtext("Mode") not in ("COMPLIANCE", "GOVERNANCE"):
                return "unknown"
            return "retained" if duration and int(duration) > 0 else "unknown"
        except (StoreError, ET.ParseError, ValueError, LookupError):
            return "unknown"


@dataclass(frozen=True)
class Version:
    version_id: str = field(repr=False)
    body: Optional[bytes] = field(repr=False)
    save_id: Optional[str] = field(repr=False)
    delete_marker: bool
