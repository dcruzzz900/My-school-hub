"""In-memory stand-in for the boto3 S3 client that Cloudflare R2 speaks, with the calls the backup code uses
(upload_file, download_file, head_object incl. Metadata, get/put/delete_object, paginated list_objects_v2) and fault injection.
Test-only."""
import datetime
import io
import os


class FakeClientError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeR2:
    def __init__(self, page_size=1000, secret_in_errors=None):
        self.objects = {}                 # (bucket, key) -> dict(Body, Metadata, ContentType, LastModified)
        self.fail_with = None             # exception raised by every call (outage)
        self.fail_uploads = 0             # next N upload_file calls raise
        self.truncate_uploads = False     # store a damaged copy
        self.corrupt_uploads = False      # store same-size garbage
        self.drop_metadata = False
        self.page_size = page_size
        self.calls = []
        self.secret_in_errors = secret_in_errors

    def _guard(self, name):
        self.calls.append(name)
        if self.fail_with is not None:
            raise self.fail_with

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        self._guard("upload")
        if self.fail_uploads > 0:
            self.fail_uploads -= 1
            msg = "Could not connect to the endpoint URL: https://abc123.r2.cloudflarestorage.com/bucket/key"
            if self.secret_in_errors:
                msg += f" (using access key {self.secret_in_errors})"
            raise ConnectionError(msg)
        with open(Filename, "rb") as fh:
            data = fh.read()
        if self.truncate_uploads:
            data = data[: len(data) // 2]
        if self.corrupt_uploads:
            data = bytes(b ^ 0xFF for b in data[:64]) + data[64:]
        extra = ExtraArgs or {}
        self.objects[(Bucket, Key)] = {"Body": data, "Metadata": {} if self.drop_metadata else dict(extra.get("Metadata") or {}),
                                       "ContentType": extra.get("ContentType"), "LastModified": datetime.datetime.now(datetime.timezone.utc)}

    def download_file(self, Bucket, Key, Filename):
        self._guard("download")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise FakeClientError("404", 404)
        with open(Filename, "wb") as fh:
            fh.write(obj["Body"])

    def put_object(self, Bucket, Key, Body, ContentType=None, Metadata=None, **_):
        self._guard("put")
        self.objects[(Bucket, Key)] = {"Body": bytes(Body), "Metadata": dict(Metadata or {}), "ContentType": ContentType,
                                       "LastModified": datetime.datetime.now(datetime.timezone.utc)}

    def get_object(self, Bucket, Key):
        self._guard("get")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise FakeClientError("NoSuchKey", 404)
        return {"Body": io.BytesIO(obj["Body"]), "ContentLength": len(obj["Body"])}

    def head_object(self, Bucket, Key):
        self._guard("head")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise FakeClientError("404", 404)
        return {"ContentLength": len(obj["Body"]), "Metadata": dict(obj["Metadata"]), "ContentType": obj["ContentType"]}

    def delete_object(self, Bucket, Key):
        self._guard("delete")
        self.objects.pop((Bucket, Key), None)

    def list_objects_v2(self, Bucket, Prefix="", ContinuationToken=None, **_):
        self._guard("list")
        keys = sorted(k for (b, k) in self.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        chunk = keys[start:start + self.page_size]
        more = start + self.page_size < len(keys)
        out = {"Contents": [{"Key": k, "Size": len(self.objects[(Bucket, k)]["Body"]), "LastModified": self.objects[(Bucket, k)]["LastModified"]} for k in chunk],
               "IsTruncated": more}
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def names(self, bucket="bkt", prefix="db-backups/"):
        return sorted(k[len(prefix):] for (b, k) in self.objects if b == bucket and k.startswith(prefix) and k.endswith(".sqlite"))
