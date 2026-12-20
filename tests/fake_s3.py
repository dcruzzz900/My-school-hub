"""In-memory stand-in for a boto3 S3 client (what Cloudflare R2 speaks). Test-only."""
import io
from collections import Counter


class FakeClientError(Exception):
    """Same shape as botocore.exceptions.ClientError: .response['Error']['Code']."""
    def __init__(self, code, status=None):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeS3Client:
    def __init__(self, page_size=1000):
        self.objects = {}            # (bucket, key) -> {"Body": bytes, "ContentType": str}
        self.calls = Counter()
        self.fail_with = None        # set to an exception instance to simulate an outage
        self.page_size = page_size

    def _guard(self, name):
        self.calls[name] += 1
        if self.fail_with is not None:
            raise self.fail_with

    def put_object(self, Bucket, Key, Body, ContentType=None, **_kw):
        self._guard("put")
        assert isinstance(Body, (bytes, bytearray)), "Body must be bytes"
        self.objects[(Bucket, Key)] = {"Body": bytes(Body), "ContentType": ContentType}
        return {"ETag": '"x"'}

    def get_object(self, Bucket, Key):
        self._guard("get")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise FakeClientError("NoSuchKey", 404)
        return {"Body": io.BytesIO(obj["Body"]), "ContentType": obj["ContentType"], "ContentLength": len(obj["Body"])}

    def head_object(self, Bucket, Key):
        self._guard("head")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise FakeClientError("404", 404)            # real HEAD errors carry the bare status code
        return {"ContentLength": len(obj["Body"]), "ContentType": obj["ContentType"]}

    def delete_object(self, Bucket, Key):
        self._guard("delete")
        self.objects.pop((Bucket, Key), None)            # S3/R2 deletes are idempotent
        return {}

    def list_objects_v2(self, Bucket, Prefix="", ContinuationToken=None, **_kw):
        self._guard("list")
        keys = sorted(k for (b, k) in self.objects if b == Bucket and k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        chunk = keys[start:start + self.page_size]
        more = start + self.page_size < len(keys)
        out = {"Contents": [{"Key": k, "Size": len(self.objects[(Bucket, k)]["Body"])} for k in chunk], "IsTruncated": more}
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def keys(self, bucket="bucket"):
        return sorted(k for (b, k) in self.objects if b == bucket)
