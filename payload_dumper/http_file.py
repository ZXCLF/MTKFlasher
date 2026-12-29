import io
from threading import Lock

from . import mtio

# httpx 只服务 URL 模式：本地文件路径不强制安装。做成模块级可选导入，
# 这样 readinto1 的 except 分支能引用到同一个名字（此前在 __init__ 里
# 局部 import，超时分支会抛 NameError 而不是重试）。
try:
    import httpx
except ImportError:  # pragma: no cover - 由 __init__ 给出明确提示
    httpx = None

_HTTP_ERRORS = (httpx.HTTPError,) if httpx is not None else (OSError,)


class HttpRangeFileMTIO(mtio.MTIOBase):
    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def readinto1(self, off: int, sz: int, buf) -> int:
        if off < 0 or sz < 0:
            raise ValueError("invalid range")
        if sz == 0:
            return 0
        if off >= self.size:
            return 0

        end_pos = min(off + sz - 1, self.size - 1)
        expected_size = max(0, end_pos - off + 1)
        received = 0

        retry_count = 0

        while received < expected_size:
            headers = {"Range": f"bytes={off+received}-{end_pos}"}
            before = received
            try:
                with self.client.stream("GET", self.url, headers=headers) as r:
                    if r.status_code != 206:
                        raise io.UnsupportedOperation(f"Remote did not return partial content: {self.url} {r.status_code} {r.request.headers}")
                    encoding = (r.headers.get("Content-Encoding") or "").lower()
                    if encoding not in ("", "identity"):
                        raise io.UnsupportedOperation(
                            f"remote applied content-encoding {encoding} "
                            f"to a range response")
                    content_range = r.headers.get("Content-Range", "").strip()
                    if content_range:
                        try:
                            unit, _, spec = content_range.partition(" ")
                            start_s, _, rest = spec.partition("-")
                            _end_s, _, total_s = rest.partition("/")
                            if (unit.lower() != "bytes"
                                    or int(start_s) != off + received
                                    or (total_s not in ("", "*")
                                        and int(total_s) != self.size)):
                                raise ValueError
                        except ValueError:
                            raise io.UnsupportedOperation(
                                f"unexpected Content-Range: {content_range}")
                    for chunk in r.iter_raw(8192):
                        # 服务端可能多给：只写还缺的部分，绝不越界写 buf。
                        room = expected_size - received
                        piece = chunk[:room]
                        buf[received : received + len(piece)] = piece
                        received += len(piece)
                        with self.lock:
                            self.transferred_bytes += len(piece)
                        if received >= expected_size:
                            break
            except _HTTP_ERRORS as e:
                retry_count += 1
                print(f'range request failed, {retry_count=} {e}')
                if retry_count >= self.max_retry:
                    raise
                continue
            if received > before:
                retry_count = 0
            else:
                # 206 但没有数据：没有进展就不能无限重试（否则线程永久挂住）。
                retry_count += 1
                if retry_count >= self.max_retry:
                    raise IOError(
                        "remote returned no data at offset 0x%x" % (off + received))
        return received

    def readinto(self, off: int, size: int, ba) -> int:
        if self.closed():
            raise ValueError('closed!')

        return self.readinto1(off, size, ba)

    def read(self, off: int, size: int) -> bytes:
        if self.closed():
            raise ValueError('closed!')
        if size < 0:
            raise ValueError("negative read size")

        ba = bytearray(size)
        n = self.readinto1(off, size, ba)
        return bytes(ba[:n])

    def __init__(self, url: str, max_retry=10, headers=None, timeout=30.0):
        if httpx is None:
            raise ImportError(
                "URL mode requires httpx: pip install httpx")
        client = httpx.Client(timeout=timeout, follow_redirects=True)
        self.url = url
        self.client = client
        self.max_retry = max_retry
        if headers is not None:
            self.client.headers.update(headers)
        # Range 偏移必须落在原始文件字节上；不能让 httpx 自动解压。
        self.client.headers["Accept-Encoding"] = "identity"
        try:
            h = None
            try:
                h = client.head(url)
            except httpx.HTTPError:
                h = None
            accepts_ranges = False
            size = 0
            if h is not None and h.status_code == 200:
                accepts_ranges = (
                    h.headers.get("Accept-Ranges", "").lower() == "bytes")
                try:
                    size = int(h.headers.get("Content-Length", 0) or 0)
                except ValueError:
                    size = 0
            if not accepts_ranges or size <= 0:
                with client.stream(
                        "GET", url,
                        headers={"Range": "bytes=0-0"}) as r:
                    if r.status_code != 206:
                        raise ValueError(
                            f"Remote does not support ranges: {url} "
                            f"{r.status_code} {r.request.headers}")
                    content_range = r.headers.get("Content-Range", "")
                    total = (content_range.rsplit("/", 1)[-1]
                             if "/" in content_range else "")
                    try:
                        size = int(total)
                    except ValueError:
                        raise ValueError(
                            f"Remote has no length: {url} {content_range}")
            if size <= 0:
                raise ValueError(f"Remote has no length: {url}")
            self.size = size
            self.transferred_bytes = 0
            self.lock = Lock()
        except Exception:
            client.close()
            raise

    def get_size(self) -> int:
        return self.size

    def set_size(self, size: int):
        raise NotImplementedError()

    def write(self, off: int, content: bytes) -> int:
        raise NotImplementedError()

    def close(self):
        if not self.client.is_closed:
            self.client.close()

    def closed(self) -> bool:
        return self.client.is_closed

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


if __name__ == "__main__":
    from ziputil import get_zip_stored_entry_offset
    hf = HttpRangeFileMTIO('OTA_LINK_TO_TEST')
    sz = hf.get_size()
    print(sz)
    off, esz = get_zip_stored_entry_offset(hf, 'payload.bin')
    print(f'got payload.bin {off=} {esz=}')
    #data = mio.read(sz - 4096, 4096)
    #with open('out.bin', 'wb') as f:
        #f.write(data)
    hf.close()
