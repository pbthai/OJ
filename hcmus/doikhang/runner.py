"""Gọi docker cho đấu trường, bố cục thư mục trên máy chủ, khoá chỗ chạy.

Module thuần: không import Django, để kiểm được bằng python3 trơn. Phần đọc settings
và ghi cơ sở dữ liệu nằm ở tasks.py.

Đúng mục 7 và 8 của hợp đồng:
  - Web KHÔNG BAO GIỜ chạy mã sinh viên, chỉ gọi `sudo -n docker run` với bộ cờ cố
    định, khác nhau đúng phần gắn thư mục và lệnh bên trong.
  - Gọi bằng danh sách đối số, không qua shell, nên tên hiển thị có ký tự gì cũng
    không chèn được lệnh.
  - Mã nguồn bot của giảng viên (bi-mat/) không bao giờ được gắn vào container dịch
    bài hay chạy trận, chỉ gắn ở container cài đặt.
  - Mỗi container tối đa 120 giây, quá thì `sudo -n docker kill`.
"""
import errno
import fcntl
import logging
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import unicodedata
import uuid

from hcmus.doikhang import kiem_tep

logger = logging.getLogger('hcmus')

DEFAULT_IMAGE = 'vnoj/judge-tiervnoj:latest'
TIME_LIMIT_SECONDS = 120
MAX_STDOUT = 20 * 1024 * 1024
MAX_STDERR = 64 * 1024
COMPILE_TMPFS = '256m'
RUN_TMPFS = '16m'
# Hợp đồng không nói tmpfs cho container cài đặt. Nó dịch trọng tài và mọi bot, nặng
# hơn một lần dịch bài, nên cho bằng mức của lần dịch.
INSTALL_TMPFS = '256m'
DEFAULT_SLOTS = 2
# Thư mục /out ghi được nằm trên đĩa máy chủ, xem run_container.
MAX_COMPILE_OUTPUT = 64 * 1024 * 1024
MAX_INSTALL_OUTPUT = 256 * 1024 * 1024
MAX_EXECUTABLE = 32 * 1024 * 1024

SLUG_PATTERN = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
BOT_PATTERN = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')
DIGEST_PATTERN = re.compile(r'[0-9a-f]{64}')
VERSION_PATTERN = re.compile(r'[0-9A-Za-z][0-9A-Za-z._-]{0,19}')
IMAGE_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}')
CONTAINER_NAME_PATTERN = re.compile(r'dk-[0-9a-f]{32}')


class RunnerError(RuntimeError):
    """Lỗi phía máy chủ (thiếu tệp, cài đặt hỏng), không phải lỗi của sinh viên."""


def _validate(pattern, value, name):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError('%s không hợp lệ: %r' % (name, value))
    return value


# ------------------------------------------------------------------ bố cục

class Layout:
    """Bố cục thư mục trên máy chủ (mục 8 hợp đồng), dưới một gốc chung.

        <goc>/dau-truong/<slug>/          gắn vào /arena, chỉ thứ công khai
        <goc>/bi-mat/<slug>/bots/          mã nguồn bot, chỉ gắn lúc cài đặt
        <goc>/bo-nho-dem/<slug>/<băm>      chương trình sinh viên đã dịch, quyền 0111
        <goc>/bo-nho-dem/<slug>/bots/<bot> chương trình bot, quyền 0111
        <goc>/bo-nho-dem/<slug>/bo-khoi-dau/<phiên bản>.zip
        <goc>/khoa/slot-<i>.lock           khoá chỗ chạy
        <goc>/tam/                         thư mục tạm cho từng lần dịch, xoá ngay sau đó

    Mọi tên ghép vào đường dẫn đều được kiểm theo mẫu, nên không có '..' hay '/' lọt vào.
    """

    def __init__(self, root):
        if not isinstance(root, str) or not os.path.isabs(root):
            raise ValueError('gốc đấu trường phải là đường dẫn tuyệt đối: %r' % (root,))
        self.root = os.path.normpath(root)

    def arena_directory(self):
        return os.path.join(self.root, 'dau-truong')

    def arena(self, slug):
        return os.path.join(self.root, 'dau-truong', _validate(SLUG_PATTERN, slug, 'slug'))

    def private_directory(self, slug):
        return os.path.join(self.root, 'bi-mat', _validate(SLUG_PATTERN, slug, 'slug'))

    def private_bots(self, slug):
        return os.path.join(self.private_directory(slug), 'bots')

    def cache_directory(self, slug):
        return os.path.join(self.root, 'bo-nho-dem', _validate(SLUG_PATTERN, slug, 'slug'))

    def executable(self, slug, digest):
        return os.path.join(self.cache_directory(slug), _validate(DIGEST_PATTERN, digest, 'băm'))

    def bot_directory(self, slug):
        return os.path.join(self.cache_directory(slug), 'bots')

    def bot(self, slug, bot_slug):
        return os.path.join(self.bot_directory(slug), _validate(BOT_PATTERN, bot_slug, 'slug bot'))

    def starter_cache(self, slug):
        return os.path.join(self.cache_directory(slug), 'bo-khoi-dau')

    def starter_zip(self, slug, version):
        return os.path.join(self.starter_cache(slug),
                            _validate(VERSION_PATTERN, version, 'phiên bản') + '.zip')

    def lock_directory(self):
        return os.path.join(self.root, 'khoa')

    def temporary(self):
        return os.path.join(self.root, 'tam')

    def create_layout(self):
        """Tạo các thư mục cấp một nếu chưa có. Chỉ user chạy site đọc được, trừ
        dau-truong (công khai). Docker gắn thư mục bằng root nên không cần mở quyền
        thư mục cha cho nobody."""
        for name, mode in (('dau-truong', 0o755), ('bi-mat', 0o700), ('bo-nho-dem', 0o700),
                            ('khoa', 0o700), ('tam', 0o700)):
            p = os.path.join(self.root, name)
            os.makedirs(p, exist_ok=True)
            os.chmod(p, mode)

    def validate_package_directory(self, directory, slug):
        """Thư mục bộ ghi trong cơ sở dữ liệu phải đúng là <goc>/dau-truong/<slug>.

        Chặn trường hợp ai đó sửa Arena.directory trỏ ra chỗ khác: thư mục đó được gắn
        vào container chạy mã sinh viên, trỏ nhầm về /home/deploy là lộ hết bí mật.
        """
        parent = os.path.realpath(self.arena_directory())
        expected = os.path.join(parent, _validate(SLUG_PATTERN, slug, 'slug'))
        p = os.path.normpath(directory or self.arena(slug))
        # Giải liên kết mềm ở thư mục cha, nhưng KHÔNG ở chính thư mục bộ: nó phải là
        # thư mục thật, không phải liên kết trỏ đi chỗ khác.
        actual = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        if actual != expected or os.path.islink(expected):
            raise RunnerError('thư mục bộ %r không phải %r' % (directory, expected))
        return expected


# ------------------------------------------------------------------ lệnh docker

def new_container_name():
    return 'dk-' + uuid.uuid4().hex


def _validate_mount(path):
    """Đường dẫn gắn vào -v: tuyệt đối, không có ký tự làm vỡ cú pháp -v."""
    if (not isinstance(path, str) or not os.path.isabs(path)
            or any(c in path for c in ':,\n\r\x00')):
        raise ValueError('đường dẫn gắn không hợp lệ: %r' % (path,))
    return path


def docker_command(name, image, arena, mounts, tmpfs, inner_command, allow_exec=True):
    """Danh sách đối số cho subprocess, đúng khuôn mục 8 hợp đồng.

    gan: danh sách (nguồn trên máy, đích trong container, chỉ đọc?).
    inner_command: script và đối số chạy bằng sh trong container.
    allow_exec: cho chạy tệp từ /tmp. Container dịch và cài cần (g++ ghi tệp tạm);
        container chạy trận KHÔNG cần nên để noexec cho chặt (phòng thủ chiều sâu;
        fork/clone trong trận cũng đã bị seccomp chặn).
    """
    _validate(CONTAINER_NAME_PATTERN, name, 'tên container')
    _validate(IMAGE_PATTERN, image, 'ảnh docker')
    if not re.fullmatch(r'\d{1,4}m', tmpfs):
        raise ValueError('tmpfs không hợp lệ: %r' % (tmpfs,))
    tmpfs_opt = ('exec' if allow_exec else 'noexec') + ',size=' + tmpfs
    args = ['sudo', '-n', 'docker', 'run', '--rm', '--name', name,
            '--network=none', '--read-only', '--tmpfs', '/tmp:' + tmpfs_opt,
            '--memory=1280m', '--memory-swap=1280m', '--cpus=1', '--pids-limit=64',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '-u', '65534:65534',
            '-v', _validate_mount(arena) + ':/arena:ro']
    for source, destination, read_only in mounts:
        args += ['-v', '%s:%s%s' % (_validate_mount(source), _validate_mount(destination), ':ro' if read_only else '')]
    args += ['--entrypoint', 'sh', image]
    for x in inner_command:
        if not isinstance(x, str) or '\x00' in x:
            raise ValueError('đối số không hợp lệ: %r' % (x,))
        args.append(x)
    return args


def compile_command(name, image, arena, source, output):
    """Dịch một bài nộp: nguồn chỉ đọc ở /src, thư mục ra ghi được ở /out."""
    return docker_command(name, image, arena, [(source, '/src', True), (output, '/out', False)],
                       COMPILE_TMPFS, ['/arena/dich.sh', '/src', '/out'])


def run_command(name, image, arena, executable_a, executable_b, map_index, name_a, name_b):
    """Chạy một loạt: hai chương trình chỉ đọc, KHÔNG gắn thư mục ghi được nào."""
    if not isinstance(map_index, int) or isinstance(map_index, bool) or not 0 <= map_index <= 9999:
        raise ValueError('bản đồ không hợp lệ: %r' % (map_index,))
    return docker_command(name, image, arena,
                       [(executable_a, '/bins/a', True), (executable_b, '/bins/b', True)],
                       RUN_TMPFS, ['/arena/chay.sh', '/bins/a', '/bins/b', str(map_index),
                                    name_a, name_b],
                       allow_exec=False)


def install_command(name, image, arena, bots, output):
    """Dựng prebuilt lúc cài: bots chỉ đọc ở /bots, thư mục ra ghi được ở /out.

    Đây là container DUY NHẤT được thấy mã nguồn bot. Lúc này chưa có mã sinh viên nào.
    """
    return docker_command(name, image, arena, [(bots, '/bots', True), (output, '/out', False)],
                       INSTALL_TMPFS, ['/arena/cai_dat.sh', '/bots', '/out'])


# ------------------------------------------------------------------ chạy container

class ContainerResult:
    __slots__ = ('exit_code', 'stdout', 'stderr', 'timed_out', 'output_exceeded', 'disk_exceeded')

    def __init__(self, exit_code, stdout, stderr, timed_out, output_exceeded, disk_exceeded=False):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out
        self.output_exceeded = output_exceeded
        self.disk_exceeded = disk_exceeded

    def __repr__(self):
        return ('KetQuaContainer(ma_thoat=%r, stdout=%d byte, stderr=%d byte, qua_han=%r, '
                'qua_co=%r, qua_dia=%r)' % (self.exit_code, len(self.stdout), len(self.stderr),
                                            self.timed_out, self.output_exceeded, self.disk_exceeded))


def kill_command(name):
    return ['sudo', '-n', 'docker', 'kill', _validate(CONTAINER_NAME_PATTERN, name, 'tên container')]


def _kill(kill_args):
    try:
        subprocess.run(kill_args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        logger.exception('Không chạy được lệnh dừng container %s', kill_args)


def directory_size(path):
    """Tổng số byte các tệp thường trong cây, không theo liên kết mềm."""
    total = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    total += directory_size(e.path)
                elif e.is_file(follow_symlinks=False):
                    total += e.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return total


def _reap(p):
    """Chờ tiến trình docker ở máy thoát; kẹt thì giết rồi chờ thêm. Trả mã thoát."""
    try:
        return p.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
        except OSError:
            pass
        try:
            return p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return None


def run_container(args, name, timeout=TIME_LIMIT_SECONDS, max_stdout=MAX_STDOUT,
                   max_stderr=MAX_STDERR, kill_args=None, output_directory=None,
                   max_output=None, slot=None):
    """Chạy một lệnh docker run, đọc stdout tối đa max_stdout byte, hạn han giây.

    output_directory, max_output: thư mục máy được gắn ghi được vào container (/out) và cỡ tối
    đa. Thư mục đó nằm trên đĩa của máy chứ không trong tmpfs, nên giới hạn của container
    không chặn được: trình dịch in một cảnh báo lặp hàng triệu lần là đầy đĩa máy chủ.
    Vì vậy đo cỡ thư mục mỗi phần tư giây, quá thì dừng container.

    cho: chỗ chạy đang giữ. Tên container được ghi vào tệp khoá trong lúc chạy, để nếu
    worker chết đột ngột thì người lấy chỗ sau dừng giúp container còn sót (acquire_slot).

    Quá hạn, quá cỡ, hoặc có ngoại lệ giữa chừng (kể cả SoftTimeLimitExceeded của
    celery) thì `sudo -n docker kill <tên>`: giết tiến trình docker ở máy không dừng được
    container, vì container do dockerd giữ. Sau đó đóng đầu đọc của ống để tiến trình
    docker không kẹt khi ống đầy, rồi mới thả chỗ.
    """
    if kill_args is None:
        kill_args = kill_command(name)
    if slot is not None:
        slot.write_name(name)
    output, error = bytearray(), bytearray()
    timed_out = output_exceeded = disk_exceeded = False
    completed = False
    code = None
    p = None
    try:
        p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, close_fds=True)
        deadline = time.monotonic() + timeout
        interval = 0.25 if output_directory else 1.0
        sel = selectors.DefaultSelector()
        sel.register(p.stdout, selectors.EVENT_READ, 'stdout')
        sel.register(p.stderr, selectors.EVENT_READ, 'stderr')
        try:
            while sel.get_map() and not (output_exceeded or disk_exceeded):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                for key, _ in sel.select(timeout=min(remaining, interval)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    if key.data == 'stdout':
                        available = max_stdout - len(output)
                        if len(chunk) > available:
                            output += chunk[:available]
                            output_exceeded = True
                            break
                        output += chunk
                    elif len(error) < max_stderr:
                        error += chunk[:max_stderr - len(error)]
                if output_directory and max_output and directory_size(output_directory) > max_output:
                    disk_exceeded = True
        finally:
            sel.close()
        completed = True
    finally:
        if not completed or timed_out or output_exceeded or disk_exceeded:
            _kill(kill_args)
        if p is not None:
            for f in (p.stdout, p.stderr):
                try:
                    f.close()
                except OSError:
                    pass
            code = _reap(p)
        if slot is not None:
            slot.write_name('')
    return ContainerResult(code, bytes(output), bytes(error), timed_out, output_exceeded, disk_exceeded)


# ------------------------------------------------------------------ khoá chỗ chạy

class RunSlot:
    """Một chỗ chạy đang giữ (khoá flock trên tệp slot-<i>.lock).

    Trong lúc có container chạy, tệp khoá chứa tên container đó (write_name). Chạy xong
    thì xoá. Còn tên trong tệp lúc lấy chỗ nghĩa là người giữ trước đã chết giữa chừng.
    """

    def __init__(self, count, fd):
        self.count = count
        self.fd = fd

    def write_name(self, name):
        if self.fd is None:
            return
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, name.encode('ascii'), 0)

    def read_name(self):
        if self.fd is None:
            return ''
        return os.pread(self.fd, 200, 0).decode('ascii', 'ignore').strip()

    def release(self):
        if self.fd is None:
            return
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


# Hàm dừng container còn sót, tách riêng để kiểm thử thay được.
kill_stale_container = lambda name: _kill(kill_command(name))  # noqa: E731


def _try_lock(lock_directory, i):
    fd = os.open(os.path.join(lock_directory, 'slot-%d.lock' % i), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        # flock khoá theo từng lần mở tệp, nên hai lần thử trong cùng một tiến trình
        # cũng loại trừ nhau (khác lockf/fcntl kiểu POSIX).
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    slot = RunSlot(i, fd)
    try:
        old = slot.read_name()
        if CONTAINER_NAME_PATTERN.fullmatch(old):
            # Worker trước chết khi container còn chạy (khởi động lại celery giữa trận):
            # flock tự nhả theo tiến trình nhưng container thì không. Dừng nó trước khi
            # dùng chỗ, để số container không vượt mức.
            logger.warning('Chỗ chạy %d còn container sót %s, dừng nó', i, old)
            kill_stale_container(old)
        if old:
            slot.write_name('')
    except BaseException:
        slot.release()
        raise
    return slot


def acquire_slot(lock_directory, slot_count=DEFAULT_SLOTS):
    """Lấy một chỗ trống, không chờ. Không còn chỗ thì trả None."""
    os.makedirs(lock_directory, mode=0o700, exist_ok=True)
    for i in range(slot_count):
        slot = _try_lock(lock_directory, i)
        if slot is not None:
            return slot
    return None


def acquire_all_slots(lock_directory, slot_count=DEFAULT_SLOTS, max_wait=600, interval=1.0):
    """Giữ MỌI chỗ, chờ tối đa max_wait giây. Dùng lúc cài đặt, để không trận nào
    chạy trong lúc thay thư mục bộ. Hết giờ thì ném TimeoutError."""
    os.makedirs(lock_directory, mode=0o700, exist_ok=True)
    held = {}
    deadline = time.monotonic() + max_wait
    try:
        while True:
            for i in range(slot_count):
                if i not in held:
                    slot = _try_lock(lock_directory, i)
                    if slot is not None:
                        held[i] = slot
            if len(held) == slot_count:
                return [held[i] for i in range(slot_count)]
            if time.monotonic() >= deadline:
                raise TimeoutError('chờ quá %d giây mà chưa giữ được mọi chỗ chạy' % max_wait)
            time.sleep(interval)
    except BaseException:
        for slot in held.values():
            slot.release()
        raise


# ------------------------------------------------------------------ tệp và thư mục

def create_temp_directory(temp_directory):
    """Thư mục tạm mới dưới <goc>/tam, quyền 0700 (mkdtemp)."""
    os.makedirs(temp_directory, mode=0o700, exist_ok=True)
    return tempfile.mkdtemp(prefix='dk-', dir=temp_directory)


def remove_directory(path):
    shutil.rmtree(path, ignore_errors=True)
    if os.path.exists(path):
        logger.warning('Không xoá hết được thư mục tạm %s', path)


def create_output_directory(path):
    """Thư mục ra cho container ghi (/out): tạo mới, chế độ 0777 (đặt thẳng, không qua
    umask). Thư mục cha là thư mục tạm 0700 nên user khác trên máy không chạm được."""
    os.mkdir(path)
    os.chmod(path, 0o777)
    return path


def _create_parents(root, parts):
    current = root
    for p in parts:
        current = os.path.join(current, p)
        if not os.path.isdir(current):
            os.mkdir(current)
            os.chmod(current, 0o755)


def write_sources(directory, payload):
    """Ghi bộ tệp {đường dẫn: nội dung} ra thư mục mới cho container dịch đọc.

    Đặt quyền rõ ràng (thư mục 0755, tệp 0644): nobody trong container phải đọc được,
    kể cả khi umask của user chạy site là 077.
    """
    os.mkdir(directory)
    os.chmod(directory, 0o755)
    for path, content in sorted(payload.items()):
        kiem_tep.validate_path(path)      # đã kiểm lúc nộp, kiểm lại cho chắc
        parts = path.split('/')
        _create_parents(directory, parts[:-1])
        destination = os.path.join(directory, *parts)
        with open(destination, 'xb') as f:
            f.write(content.encode('utf-8'))
        os.chmod(destination, 0o644)


def write_executable(source, destination, mode=0o111):
    """Chép chương trình vào bộ nhớ đệm, đặt quyền, thay nguyên tử bằng os.replace.

    Quyền 0111: chỉ chạy, không đọc. ELF chạy được mà không cần quyền đọc, nên trọng
    tài vẫn exec được, còn đội kia không đọc trộm được chương trình đối thủ.
    """
    directory = os.path.dirname(destination)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.moi-', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as g:
            with open(source, 'rb') as f:
                shutil.copyfileobj(f, g)
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read_limited(path, limit):
    """Đọc tối đa limit byte. Không có tệp thì trả b''."""
    try:
        with open(path, 'rb') as f:
            return f.read(limit)
    except FileNotFoundError:
        return b''


# ------------------------------------------------------------------ chuỗi

def truncate_utf8(text, max_bytes, note='\n... (đã cắt bớt)'):
    """Cắt chuỗi còn tối đa max_bytes byte UTF-8, không cắt giữa một ký tự."""
    b = text.encode('utf-8')
    if len(b) <= max_bytes:
        return text
    extra = len(note.encode('utf-8'))
    return b[:max(max_bytes - extra, 0)].decode('utf-8', 'ignore') + note


def decode_text(b, max_bytes):
    """bytes -> str đã cắt, thay byte UTF-8 hỏng, bỏ NUL (cơ sở dữ liệu không ưa)."""
    s = bytes(b).decode('utf-8', 'replace').replace('\x00', '')
    return truncate_utf8(s, max_bytes)


_GAME_PATTERN = re.compile(r'(?m)^(?==== Ván \d+ ===$)')
_SEPARATOR_PATTERN = re.compile(r'(?m)^=== Ván \d+ ===$')


def truncate_by_game(b, max_bytes):
    """stderr của một bên (các ván ngăn bằng dòng "=== Ván N ===") -> chuỗi tối đa
    max_bytes byte. Quá cỡ thì chia đều cho từng ván, để ván 1 in đầy không làm mất
    hẳn phần của ván 2."""
    s = decode_text(b, 4 * max_bytes + 4096)
    # Bên không in gì ra cerr vẫn còn các vạch "=== Ván N ===" do trọng tài chèn.
    # Coi chuỗi chỉ gồm vạch và khoảng trắng là rỗng, để nhánh "Không in gì." của
    # trang trận hiện đúng thay vì một khối chỉ có mấy dòng vạch.
    if not _SEPARATOR_PATTERN.sub('', s).strip():
        return ''
    if len(s.encode('utf-8')) <= max_bytes:
        return s
    parts = [x for x in _GAME_PATTERN.split(s) if x]
    if len(parts) <= 1:
        return truncate_utf8(s, max_bytes)
    new = max_bytes // len(parts)
    return ''.join(truncate_utf8(x, new, note='\n... (đã cắt bớt)\n') for x in parts)


def normalize_name(text, limit=80):
    """Tên hiển thị gửi cho trọng tài: bỏ ký tự điều khiển và ký tự định dạng (kể cả
    ký tự đảo chiều chữ), gộp khoảng trắng, cắt độ dài."""
    cleaned = ''.join(' ' if c.isspace() else c for c in str(text)
                   if c.isspace() or not unicodedata.category(c).startswith('C'))
    cleaned = ' '.join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - 1].rstrip() + '…'
    return cleaned or '?'


_TEMP_PATTERN = re.compile(r"/tmp/(?:[^\s:'\"`()<>]*/)?")
_ARENA_PREFIXES = (('/arena/include/', ''), ('/arena/src/', ''))


def clean_compile_log(text, files):
    """Bỏ tiền tố đường dẫn tạm trong thông báo của trình dịch, để sinh viên thấy
    "ai/doi.cpp:12:5: error" thay vì "/tmp/abc/src/ai/doi.cpp:12:5: error".

    files: các đường dẫn tương đối em đã nộp. Đường dẫn dài khớp trước, nên
    "ai/doi.cpp" không bị nhầm thành "doi.cpp".
    """
    files = [p for p in files if p]
    if files:
        alternatives = '|'.join(re.escape(p) for p in sorted(files, key=len, reverse=True))
        suffix = r")(?=[\s:'\"`()<>,;]|$)"
        text = re.sub(r"(?:/[^\s:'\"`()<>/]+)+?/(" + alternatives + suffix, r'\1', text)
        # dich.sh dịch trong bản chép ở /tmp bằng đường dẫn "./ai/doi.cpp": bỏ "./".
        text = re.sub(r"(?<![\w./-])\./(" + alternatives + suffix, r'\1', text)
    for old, new in _ARENA_PREFIXES:
        text = text.replace(old, new)
    return _TEMP_PATTERN.sub('', text)
