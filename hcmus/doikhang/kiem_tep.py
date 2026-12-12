"""Kiểm tệp sinh viên nộp cho đấu trường, đọc tệp zip, tính băm.

Module thuần: không import Django, để kiểm được bằng python3 trơn.

Mọi thông điệp lỗi (FileError) viết cho sinh viên năm nhất đọc, nên nói rõ tệp nào và
phải sửa gì, không nói chung chung "tệp không hợp lệ".
"""
import hashlib
import io
import json
import re
import stat
import zipfile
import zlib

ALLOWED_SUFFIXES = ('.h', '.hpp', '.cpp')
# Tối đa bốn tầng, mỗi tầng bắt đầu bằng chữ, số hoặc gạch dưới. Dùng fullmatch chứ
# không dùng ^...$: '$' của Python khớp cả trước một dấu xuống dòng ở cuối chuỗi.
PATH_PATTERN = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*){0,3}')
FORBIDDEN_NAMES = 'tranhmo.h'

MAX_FILES = 40
MAX_FILE_SIZE = 128 * 1024
MAX_TOTAL_SIZE = 256 * 1024
# Zip: cỡ tệp tải lên, và số mục kể cả thư mục và tệp bị bỏ qua (chặn zip có hàng
# chục nghìn mục rỗng chỉ để bắt máy chủ duyệt).
MAX_ZIP_SIZE = 2 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000


class FileError(ValueError):
    """Bài nộp bị từ chối. Thông điệp hiện thẳng cho sinh viên."""


def validate_path(path):
    """Ném FileError nếu đường dẫn tương đối của một tệp nộp không hợp lệ."""
    if not isinstance(path, str) or not path:
        raise FileError('Có tệp không có tên.')
    name = path.rsplit('/', 1)[-1]
    if name.lower() == FORBIDDEN_NAMES:
        raise FileError('Không nộp kèm %s: hệ thống dùng bản của giảng viên. Bỏ tệp "%s" ra '
                     'rồi nộp lại.' % (FORBIDDEN_NAMES, path))
    if not PATH_PATTERN.fullmatch(path) or '..' in path:
        raise FileError('Tên hoặc đường dẫn "%s" không dùng được. Chỉ dùng chữ không dấu, số, '
                     'dấu chấm, gạch ngang, gạch dưới; không bắt đầu bằng dấu chấm; tối đa '
                     'bốn tầng thư mục.' % path)
    if not name.endswith(ALLOWED_SUFFIXES):
        raise FileError('Tệp "%s" không phải .h, .hpp hay .cpp (đuôi viết thường). Chỉ nộp mã '
                     'nguồn C++.' % path)


def validate_files(payload):
    """Kiểm cả bộ tệp nộp. Vào: {đường dẫn: bytes}. Ra: {đường dẫn: str}.

    Ném FileError ở lỗi đầu tiên gặp, theo thứ tự đường dẫn, để thông báo ổn định giữa
    các lần nộp.
    """
    if not payload:
        raise FileError('Chưa có tệp nào.')
    if len(payload) > MAX_FILES:
        raise FileError('Nộp %d tệp, quá mức %d tệp.' % (len(payload), MAX_FILES))
    total = 0
    result = {}
    for path in sorted(payload):
        validate_path(path)
        data = payload[path]
        if len(data) > MAX_FILE_SIZE:
            raise FileError('Tệp "%s" lớn %d KB, quá mức %d KB mỗi tệp.'
                         % (path, (len(data) + 1023) // 1024, MAX_FILE_SIZE // 1024))
        total += len(data)
        if total > MAX_TOTAL_SIZE:
            raise FileError('Tổng dung lượng các tệp quá mức %d KB.' % (MAX_TOTAL_SIZE // 1024))
        if b'\x00' in data:
            raise FileError('Tệp "%s" có byte NUL, không phải tệp văn bản. Có thể em chọn nhầm '
                         'tệp đã dịch.' % path)
        try:
            result[path] = data.decode('utf-8')
        except UnicodeDecodeError:
            raise FileError('Tệp "%s" không lưu bằng UTF-8. Mở bằng trình soạn thảo, lưu lại với '
                         'mã hoá UTF-8 rồi nộp.' % path) from None
    if not any(p.endswith('.cpp') for p in result):
        raise FileError('Phải có ít nhất một tệp .cpp (chứa hàm createTeam).')
    # Một tên vừa là tệp vừa là thư mục ("a.h" và "a.h/b.cpp") thì không ghi ra đĩa được.
    seen = set(result)
    for path in result:
        parts = path.split('/')
        for i in range(1, len(parts)):
            parent = '/'.join(parts[:i])
            if parent in seen:
                raise FileError('"%s" vừa là tệp vừa là thư mục.' % parent)
    return result


def _is_symlink(info):
    """Mục zip có phải liên kết mềm hay tệp đặc biệt không. Zip tạo trên Unix ghi kiểu
    tệp ở 16 bit cao của external_attr; zip tạo trên Windows để 0 ở đó."""
    kind = (info.external_attr >> 16) & 0o170000
    return kind not in (0, stat.S_IFREG)


def read_zip(data):
    """Đọc tệp zip nộp lên. Ra {đường dẫn: bytes}, CHƯA kiểm nội dung (gọi validate_files).

    Kiểm cỡ từng mục theo phần đầu mục trước khi đọc, rồi khi đọc vẫn chặn ở mức tối
    đa vì phần đầu mục có thể nói dối. Bỏ thư mục, bỏ __MACOSX/ và mọi thứ có thành phần
    bắt đầu bằng dấu chấm (.DS_Store, .vscode/...), từ chối liên kết mềm. Mọi tệp chung
    một thư mục gốc thì bỏ lớp đó.
    """
    if len(data) > MAX_ZIP_SIZE:
        raise FileError('Tệp zip lớn quá %d KB.' % (MAX_ZIP_SIZE // 1024))
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError, EOFError):
        raise FileError('Không đọc được tệp zip. Nén lại bằng chức năng nén zip của hệ điều '
                     'hành rồi nộp.') from None
    with zf:
        entries = zf.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise FileError('Tệp zip có quá nhiều mục (%d).' % len(entries))
        selected = []
        for info in entries:
            name = info.filename.replace('\\', '/')
            if info.is_dir() or name.endswith('/'):
                continue
            parts = name.split('/')
            if parts[0] == '__MACOSX' or any(p.startswith('.') for p in parts if p):
                continue
            if _is_symlink(info):
                raise FileError('Tệp zip có liên kết mềm hoặc tệp đặc biệt ("%s"). Chỉ nén tệp '
                             'mã nguồn thật.' % name)
            # Chỉ nhận hai kiểu nén mọi công cụ zip thường dùng. Với bzip2 và lzma, một số
            # bản Python giải nén cả khối trước rồi mới cắt theo cỡ yêu cầu, nên giới hạn
            # khi đọc không chặn được zip bom.
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise FileError('Tệp "%s" trong zip dùng kiểu nén lạ. Nén lại bằng zip thường '
                             '(chức năng nén của hệ điều hành).' % name)
            selected.append((name, info))
        if not selected:
            raise FileError('Tệp zip không có tệp nào.')
        if len(selected) > MAX_FILES:
            raise FileError('Tệp zip có %d tệp, quá mức %d tệp.' % (len(selected), MAX_FILES))
        total = 0
        for name, info in selected:
            if info.file_size > MAX_FILE_SIZE:
                raise FileError('Tệp "%s" trong zip lớn %d KB, quá mức %d KB mỗi tệp.'
                             % (name, (info.file_size + 1023) // 1024, MAX_FILE_SIZE // 1024))
            total += info.file_size
            if total > MAX_TOTAL_SIZE:
                raise FileError('Tổng dung lượng các tệp trong zip quá mức %d KB.'
                             % (MAX_TOTAL_SIZE // 1024))

        # Bỏ lớp thư mục gốc chung, ví dụ zip nén cả thư mục "baitap/".
        prefix = {name.split('/', 1)[0] for name, _ in selected}
        strip_root = len(prefix) == 1 and all('/' in name for name, _ in selected)

        result = {}
        total = 0
        for name, info in selected:
            path = name.split('/', 1)[1] if strip_root else name
            if path in result:
                raise FileError('Tệp zip có hai mục cùng tên "%s".' % path)
            try:
                with zf.open(info) as f:
                    content = f.read(MAX_FILE_SIZE + 1)
            except (RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error,
                    EOFError, OSError, ValueError):
                raise FileError('Không đọc được "%s" trong zip (có mật khẩu, hoặc kiểu nén lạ). '
                             'Nén lại bằng zip thường.' % name) from None
            if len(content) > MAX_FILE_SIZE:
                raise FileError('Tệp "%s" trong zip lớn quá %d KB.' % (name, MAX_FILE_SIZE // 1024))
            total += len(content)
            if total > MAX_TOTAL_SIZE:
                raise FileError('Tổng dung lượng các tệp trong zip quá mức %d KB.'
                             % (MAX_TOTAL_SIZE // 1024))
            result[path] = content
        return result


def compute_digest(version, payload):
    """sha256 của phiên bản đấu trường và các tệp đã sắp xếp theo đường dẫn.

    Gói thành một mảng JSON nên không có cách ghép hai bộ tệp khác nhau ra cùng một
    chuỗi. Cùng bản và cùng mã thì cùng băm, nên dùng lại được chương trình đã dịch.
    """
    packed = json.dumps([str(version), sorted(payload.items())], ensure_ascii=False,
                     separators=(',', ':'))
    return hashlib.sha256(packed.encode('utf-8')).hexdigest()


def to_json(payload):
    """{đường dẫn: nội dung} -> chuỗi JSON để cất vào Strategy.payload."""
    return json.dumps(dict(sorted(payload.items())), ensure_ascii=False)


def from_json(text):
    """Ngược của to_json. Chuỗi hỏng thì trả {} chứ không ném."""
    try:
        d = json.loads(text or '{}')
    except ValueError:
        return {}
    if not isinstance(d, dict):
        return {}
    return {str(k): str(v) for k, v in d.items()}
