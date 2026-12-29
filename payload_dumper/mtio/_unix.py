from . import MTIOBase
import os

# no-op
def set_file_sparse(handle, is_sparse: bool):
    pass

class UnixMTFile(MTIOBase):
    def __init__(self, path: str, mode: str):
        plus = '+' in mode
        is_r = 'r' in mode or plus
        is_w = 'w' in mode or 'a' in mode or plus
        if 'a' in mode:
            flags = (os.O_RDWR if is_r else os.O_WRONLY)
            flags |= os.O_CREAT | os.O_APPEND
        elif 'w' in mode:
            flags = (os.O_RDWR if plus else os.O_WRONLY)
            flags |= os.O_CREAT | os.O_TRUNC
        elif plus:
            flags = os.O_RDWR | os.O_CREAT
        elif 'r' in mode:
            flags = os.O_RDONLY
        else:
            raise ValueError('mode')
        flags |= os.O_CLOEXEC
        self.fd = os.open(path, flags)
        self.can_read = is_r
        self.can_write = is_w
        self._closed = False

    def close(self):
        if self._closed:
            return
        os.close(self.fd)
        self._closed = True

    def closed(self) -> bool:
        return self._closed

    def writable(self) -> bool:
        return self.can_write

    def readable(self) -> bool:
        return self.can_read

    # return 0 when read at eof
    def read(self, off: int, size: int) -> bytes:
        if self._closed:
            raise ValueError('Closed!')

        if not self.can_read:
            raise ValueError('Can\'t read!')

        if size == 0:
            return b''

        chunks = []
        remain = size

        while remain > 0:
            r = os.pread(self.fd, remain, off)
            n = len(r)
            if n == 0:
                break
            remain -= n
            off += n
            chunks.append(r)

        return b''.join(chunks)

    def readinto(self, off: int, size: int, ba) -> int:
        if size <= 0:
            return 0
        r = self.read(off, min(size, len(ba)))
        ba[:len(r)] = r
        return len(r)

    def write(self, off: int, content: bytes) -> int:
        if self._closed:
            raise ValueError('Closed!')

        if not self.can_write:
            raise ValueError('Can\'t write!')

        mem = memoryview(content)
        written = 0

        while written < len(mem):
            d = os.pwrite(self.fd, mem[written:], off + written)
            if d == 0:
                raise OSError('write made no progress')
            written += d
        return written

    def get_size(self) -> int:
        if self._closed:
            raise ValueError('Closed!')
        return os.fstat(self.fd).st_size

    def set_size(self, size: int):
        if self._closed:
            raise ValueError('Closed!')
        os.ftruncate(self.fd, size)


    def set_sparse(self, is_sparse: bool):
        pass
