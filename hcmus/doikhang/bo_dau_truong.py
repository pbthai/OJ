"""Đọc và kiểm bộ đấu trường (mục 7 hợp đồng), chép phần công khai, dựng bộ khởi đầu.

Module thuần: không import Django, để kiểm được bằng python3 trơn.

Thư mục công khai trên máy chủ được gắn vào /arena của MỌI container, kể cả container
dịch bài sinh viên. Sinh viên viết `#include "/arena/..."` là kéo được bất kỳ tệp nào
trong đó vào bài, và thông báo lỗi biên dịch in luôn nội dung ra. Vì vậy chép theo
DANH SÁCH TRẮNG ở mục 8 hợp đồng chứ không chép "mọi thứ trừ bots/": thư mục bộ trong
kho mã còn có tools/, thu/, HOP-DONG.md, có tệp ghi cả địa chỉ máy chủ.
"""
import json
import os
import re
import shutil
import tempfile
import zipfile

SLUG_PATTERN = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
BOT_PATTERN = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')
VERSION_PATTERN = re.compile(r'[0-9A-Za-z][0-9A-Za-z._-]{0,19}')
ENTRY_PATTERN = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*/?')

# Mục 8 hợp đồng: những gì nằm trong thư mục gắn vào /arena (prebuilt/ do cài đặt dựng).
PUBLIC_FILES = ('arena.json', 'MO-TA.md', 'HUONG-DAN.md', 'include', 'src', 'mau', 'cong-cu',
             'skeleton', 'dich.sh', 'chay.sh', 'cai_dat.sh')
REQUIRED_FILES = ('arena.json', 'MO-TA.md', 'include/tranhmo.h', 'src/vo.cpp', 'dich.sh', 'chay.sh',
            'cai_dat.sh')
EXCLUDED_FILES = ('bots', 'prebuilt')
MAX_ARENA_JSON = 1024 * 1024
IGNORED_NAMES = ('__pycache__', '__MACOSX')


class PackageError(ValueError):
    """Bộ đấu trường sai. Thông điệp cho giảng viên đọc."""


def _string(d, key, limit, required=True):
    v = d.get(key, '' if not required else None)
    if not isinstance(v, str) or (required and not v.strip()) or len(v) > limit:
        raise PackageError('"%s" phải là chuỗi%s, tối đa %d ký tự'
                    % (key, ' không rỗng' if required else '', limit))
    return v.strip()


def _integer(d, key, default=None):
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise PackageError('"%s" phải là số nguyên' % key)
    return v


def validate_arena(d):
    """Kiểm nội dung arena.json, trả về bản đã chuẩn hoá."""
    if not isinstance(d, dict):
        raise PackageError('arena.json phải là một đối tượng JSON')
    slug = d.get('slug')
    if not isinstance(slug, str) or not SLUG_PATTERN.fullmatch(slug):
        raise PackageError('"slug" chỉ gồm chữ thường, số, gạch ngang, gạch dưới: %r' % (slug,))
    name = _string(d, 'name', 100)
    version = d.get('version')
    if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
        raise PackageError('"version" không hợp lệ: %r' % (version,))

    map_index = d.get('maps')
    if not isinstance(map_index, list) or not map_index:
        raise PackageError('"maps" phải là danh sách không rỗng')
    map_entries, seen = [], set()
    for map_entry in map_index:
        if not isinstance(map_entry, dict):
            raise PackageError('mỗi phần tử "maps" phải là đối tượng')
        count = _integer(map_entry, 'index')
        if not 0 <= count <= 9999 or count in seen:
            raise PackageError('số bản đồ %r trùng hoặc ngoài 0..9999' % count)
        seen.add(count)
        map_entries.append({'index': count, 'name': _string(map_entry, 'name', 100)})

    bot = d.get('bots', [])
    if not isinstance(bot, list):
        raise PackageError('"bots" phải là danh sách')
    bot_entries, seen = [], set()
    for b in bot:
        if not isinstance(b, dict):
            raise PackageError('mỗi phần tử "bots" phải là đối tượng')
        bot_slug = b.get('slug')
        if not isinstance(bot_slug, str) or not BOT_PATTERN.fullmatch(bot_slug) or bot_slug in seen:
            raise PackageError('slug bot %r trùng hoặc không hợp lệ' % (bot_slug,))
        seen.add(bot_slug)
        bot_entries.append({'slug': bot_slug, 'name': _string(b, 'name', 60),
                       'description': _string(b, 'description', 500, required=False),
                       'level': _integer(b, 'level', 0)})

    starter = d.get('starterKit', [])
    if not isinstance(starter, list):
        raise PackageError('"starterKit" phải là danh sách')
    starter_entries = []
    for entry in starter:
        if (not isinstance(entry, str) or not ENTRY_PATTERN.fullmatch(entry)
                or '..' in entry.split('/') or entry.split('/')[0] in EXCLUDED_FILES):
            raise PackageError('mục bộ khởi đầu %r không hợp lệ (không được chứa bots/, '
                        'prebuilt/, "..")' % (entry,))
        starter_entries.append(entry)

    return {'slug': slug, 'name': name, 'version': version, 'maps': map_entries,
            'bots': bot_entries, 'starterKit': starter_entries}


def read_arena(directory):
    """Đọc và kiểm <directory>/arena.json."""
    p = os.path.join(directory, 'arena.json')
    if os.path.islink(p) or not os.path.isfile(p):
        raise PackageError('không có tệp arena.json trong %s' % directory)
    if os.path.getsize(p) > MAX_ARENA_JSON:
        raise PackageError('arena.json lớn bất thường')
    with open(p, 'rb') as f:
        try:
            d = json.loads(f.read().decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as e:
            raise PackageError('arena.json không phải JSON UTF-8 hợp lệ: %s' % e) from None
    return validate_arena(d)


def _regular_file(p):
    return os.path.isfile(p) and not os.path.islink(p)


def validate_package(directory):
    """Kiểm cả thư mục bộ trước khi cài. Trả (arena, danh sách cảnh báo)."""
    if not os.path.isdir(directory):
        raise PackageError('không có thư mục %s' % directory)
    arena = read_arena(directory)
    for rel in REQUIRED_FILES:
        if not _regular_file(os.path.join(directory, rel)):
            raise PackageError('thiếu tệp bắt buộc %s' % rel)
    warnings = []
    for b in arena['bots']:
        d = os.path.join(directory, 'bots', b['slug'])
        if os.path.islink(d) or not os.path.isdir(d):
            raise PackageError('thiếu thư mục bots/%s cho bot "%s"' % (b['slug'], b['name']))
        if not any(n.endswith('.cpp') for n in os.listdir(d)):
            warnings.append('bots/%s không có tệp .cpp ở tầng đầu' % b['slug'])
    if not arena['bots']:
        warnings.append('arena.json không khai bot nào, sinh viên sẽ không có đối thủ')
    for entry in arena['starterKit']:
        p = os.path.join(directory, entry.rstrip('/'))
        if os.path.islink(p) or not os.path.exists(p):
            raise PackageError('mục bộ khởi đầu %s không có trong bộ' % entry)
        if entry.split('/')[0] not in PUBLIC_FILES:
            raise PackageError('mục bộ khởi đầu %s nằm ngoài phần công khai %s' % (entry, PUBLIC_FILES))
    if os.path.isdir(os.path.join(directory, 'prebuilt')):
        warnings.append('bỏ qua thư mục prebuilt/ có sẵn trong bộ, cài đặt sẽ dựng lại')
    extras = sorted(n for n in os.listdir(directory)
                  if n not in PUBLIC_FILES and n not in EXCLUDED_FILES and not n.startswith('.'))
    if extras:
        warnings.append('không chép lên máy chủ (ngoài danh sách công khai): ' + ', '.join(extras))
    return arena, warnings


# ------------------------------------------------------------------ chép

def _ignored(name):
    return name.startswith('.') or name in IGNORED_NAMES


def _copy_tree(source, destination, script=()):
    """Chép cây thư mục, KHÔNG theo liên kết mềm (bỏ hẳn), bỏ tệp ẩn. Đặt quyền rõ:
    thư mục 0755, tệp 0644, tệp tên trong script hoặc đuôi .sh thì 0755."""
    os.makedirs(destination, exist_ok=True)
    os.chmod(destination, 0o755)
    copied = []
    with os.scandir(source) as it:
        entries = sorted(it, key=lambda e: e.name)
    for e in entries:
        if _ignored(e.name) or e.is_symlink():
            continue
        dp = os.path.join(destination, e.name)
        if e.is_dir(follow_symlinks=False):
            copied += [e.name + '/' + x for x in _copy_tree(e.path, dp, script)]
        elif e.is_file(follow_symlinks=False):
            shutil.copyfile(e.path, dp)
            os.chmod(dp, 0o755 if (e.name.endswith('.sh') or e.name in script) else 0o644)
            copied.append(e.name)
    return copied


def copy_public(package, destination):
    """Chép phần công khai của bộ sang thư mục dich (mới, chưa tồn tại)."""
    os.mkdir(destination)
    os.chmod(destination, 0o755)
    copied = []
    for entry in PUBLIC_FILES:
        p = os.path.join(package, entry)
        if os.path.islink(p) or not os.path.exists(p):
            continue
        if os.path.isdir(p):
            copied += [entry + '/' + x for x in _copy_tree(p, os.path.join(destination, entry))]
        else:
            dp = os.path.join(destination, entry)
            shutil.copyfile(p, dp)
            os.chmod(dp, 0o755 if entry.endswith('.sh') else 0o644)
            copied.append(entry)
    return copied


def copy_bots(package, bots_destination):
    """Chép bots/ của bộ sang thư mục bí mật (mới). Quyền đọc được để container cài đặt
    (nobody) đọc qua chỗ gắn; thư mục bi-mat/ phía trên là 0700 nên user khác trên máy
    không vào được."""
    source = os.path.join(package, 'bots')
    if os.path.islink(source) or not os.path.isdir(source):
        os.makedirs(bots_destination)
        return []
    return _copy_tree(source, bots_destination)


# ------------------------------------------------------------------ bộ khởi đầu

def _excluded(rel):
    parts = rel.split('/')
    return parts[0] in EXCLUDED_FILES or 'bots' in parts or '..' in parts


def starter_files(directory, arena):
    """Danh sách (đường dẫn tuyệt đối, tên trong zip) theo arena['starterKit'].

    Không bao giờ có gì dưới bots/ hay prebuilt/, kể cả khi ai đó sửa arena.json:
    thư mục cài trên máy chủ vốn không có bots/, đây là lớp chặn thứ hai.
    """
    output, seen = [], set()

    def added(abs_p, rel):
        if rel not in seen and not _excluded(rel):
            seen.add(rel)
            output.append((abs_p, rel))

    def walk(abs_d, rel_d):
        with os.scandir(abs_d) as it:
            entries = sorted(it, key=lambda e: e.name)
        for e in entries:
            if _ignored(e.name) or e.is_symlink():
                continue
            rel = rel_d + '/' + e.name
            if _excluded(rel):
                continue
            if e.is_dir(follow_symlinks=False):
                walk(e.path, rel)
            elif e.is_file(follow_symlinks=False):
                added(e.path, rel)

    for entry in arena['starterKit']:
        rel = entry.rstrip('/')
        if _excluded(rel):
            continue
        p = os.path.join(directory, rel)
        if os.path.islink(p):
            continue
        if os.path.isdir(p):
            walk(p, rel)
        elif os.path.isfile(p):
            added(p, rel)
    return output


def build_starter_zip(directory, arena, zip_destination):
    """Dựng tệp zip bộ khởi đầu, ghi nguyên tử. Mọi tệp nằm dưới một thư mục gốc
    <slug>-<phiên bản>/ để giải nén ra không bung tung toé."""
    root = '%s-%s/' % (arena['slug'], arena['version'])
    zip_directory = os.path.dirname(zip_destination)
    os.makedirs(zip_directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.moi-', suffix='.zip', dir=zip_directory)
    try:
        with os.fdopen(fd, 'wb') as f:
            with zipfile.ZipFile(f, 'w', zipfile.ZIP_DEFLATED) as zf:
                for abs_p, rel in starter_files(directory, arena):
                    zf.write(abs_p, root + rel)
        os.chmod(temporary, 0o600)
        os.replace(temporary, zip_destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return zip_destination
