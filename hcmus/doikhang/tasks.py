"""Celery task của đấu trường: dịch chiến thuật và chạy trận (mục 7, 8 hợp đồng).

Nạp từ cuối hcmus/tasks.py để celery autodiscover đăng ký.

Mỗi lúc tối đa HCMUS_DOIKHANG_SO_CONTAINER container đấu trường (mặc định 2) để chừa
CPU cho máy chấm. Chỗ chạy là khoá flock không chặn trên <goc>/khoa/slot-<i>.lock;
không còn chỗ thì task tự hẹn lại sau 3 giây, tối đa 400 lần (khoảng 20 phút).
"""
import logging
import os
import zlib

from celery import shared_task
from celery.exceptions import MaxRetriesExceededError
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from hcmus.doikhang import bo_dau_truong, khung, kiem_tep, runner
from hcmus.doikhang.models import Strategy, Match

logger = logging.getLogger('hcmus')

MAX_COMPILE_LOG = 32 * 1024
# 16 KB moi ban moi van, loat mac dinh hai van: truncate_by_game chia deu cho tung van.
# Khop voi cau "toi da 16 KB moi van" trong MO-TA.md va HUONG-DAN.md.
MAX_SIDE_STDERR = 32 * 1024
MAX_ERROR = 16 * 1024
MAX_RETRIES = 400
RETRY_DELAY = 3
SERVER_ERROR = ('Máy chủ gặp lỗi khi dịch (không phải lỗi của bài). Hệ thống sẽ dịch lại sau, '
               'hoặc khi em chạy trận bằng bản này.')


def root():
    return getattr(settings, 'HCMUS_DOIKHANG_GOC', '/home/deploy/doikhang')


def image():
    return getattr(settings, 'HCMUS_DOIKHANG_IMAGE', runner.DEFAULT_IMAGE)


def slot_count():
    return int(getattr(settings, 'HCMUS_DOIKHANG_SO_CONTAINER', runner.DEFAULT_SLOTS))


def get_layout():
    return runner.Layout(root())


def package_directory(arena, layout=None):
    """Thư mục bộ đã cài của đấu trường, đã kiểm nằm đúng chỗ (xem Layout.validate_package_directory)."""
    layout = layout or get_layout()
    return layout.validate_package_directory(arena.directory, arena.slug)


def version(arena, layout=None):
    """Phiên bản trong arena.json của bộ đã cài, dùng để tính băm."""
    return bo_dau_truong.read_arena(package_directory(arena, layout))['version']


# ------------------------------------------------------------------ dịch

def _update_strategy(strategy_record, status, compile_log):
    strategy_record.status = status
    strategy_record.compile_log = compile_log
    Strategy.objects.filter(id=strategy_record.id).update(status=status, compile_log=compile_log)


def _compile(strategy_record, layout, slot):
    """Dịch một chiến thuật sinh viên. Chỉ gọi khi ĐANG GIỮ chỗ chạy cho.

    Trả về True nếu có chương trình chạy được ở bo-nho-dem/<slug>/<bam>.
    """
    arena_record = strategy_record.arena
    destination = layout.executable(arena_record.slug, strategy_record.digest)

    # Cùng đấu trường đã có bản dịch được cùng băm: dùng lại, không dịch nữa.
    old = (Strategy.objects.filter(arena=arena_record, digest=strategy_record.digest, status=Strategy.OK)
          .exclude(id=strategy_record.id).only('compile_log').first())
    if old is not None and os.path.exists(destination):
        _update_strategy(strategy_record, Strategy.OK, old.compile_log)
        return True

    arena = package_directory(arena_record, layout)
    payload = kiem_tep.from_json(strategy_record.payload)
    temporary = runner.create_temp_directory(layout.temporary())
    try:
        source = os.path.join(temporary, 'nguon')
        output = runner.create_output_directory(os.path.join(temporary, 'ra'))
        runner.write_sources(source, payload)
        name = runner.new_container_name()
        result = runner.run_container(runner.compile_command(name, image(), arena, source, output), name,
                                   output_directory=output, max_output=runner.MAX_COMPILE_OUTPUT, slot=slot)

        error_file = os.path.join(output, 'loi_dich.txt')
        error = runner.decode_text(runner.read_limited(error_file, 256 * 1024), 256 * 1024)
        error = runner.clean_compile_log(error, payload.keys())
        executable = os.path.join(output, 'chuongtrinh')

        # dich.sh tạo loi_dich.txt ngay khi bắt đầu. Không có tệp đó, hoặc docker trả mã
        # 125-127, là container chưa chạy được dich.sh (thiếu ảnh, sudo hỏi mật khẩu...):
        # lỗi của máy chủ chứ không phải của bài. Trả về "chờ dịch" để lần sau dịch lại,
        # đừng đóng dấu "dịch lỗi" vĩnh viễn lên bài của sinh viên.
        if not result.timed_out and (result.exit_code is None or result.exit_code in (125, 126, 127)
                               or not os.path.isfile(error_file)):
            logger.error('Container dịch chiến thuật %d không chạy được, mã %s: %s', strategy_record.id,
                         result.exit_code, runner.decode_text(result.stderr, 4096))
            _update_strategy(strategy_record, Strategy.PENDING, SERVER_ERROR)
            raise runner.RunnerError('container dịch không chạy được (mã %s)' % result.exit_code)
        if result.timed_out:
            error += '\n(Dịch quá %d giây, hệ thống đã dừng lại.)' % runner.TIME_LIMIT_SECONDS
        elif result.disk_exceeded:
            error += ('\n(Trình dịch ghi ra quá %d MB, thường do một lỗi bị báo lặp lại rất nhiều '
                    'lần. Hệ thống đã dừng lại.)' % (runner.MAX_COMPILE_OUTPUT // (1024 * 1024)))
        elif result.exit_code == 137:
            error += '\n(Trình dịch bị dừng vì dùng quá nhiều bộ nhớ.)'

        compiled = (result.exit_code == 0 and not result.timed_out and not result.disk_exceeded
                     and os.path.isfile(executable))
        if compiled and os.path.getsize(executable) > runner.MAX_EXECUTABLE:
            error += ('\n(Chương trình dịch ra lớn %d MB, quá mức %d MB. Thường do khai báo mảng '
                    'toàn cục rất lớn có giá trị khởi tạo.)'
                    % (os.path.getsize(executable) // (1024 * 1024),
                       runner.MAX_EXECUTABLE // (1024 * 1024)))
            compiled = False
        if compiled:
            try:
                runner.write_executable(executable, destination)
            except PermissionError:
                logger.error('Không đọc được chương trình dịch ra cho chiến thuật %d: dich.sh '
                             'phải để tệp chuongtrinh đọc được (umask 022).', strategy_record.id)
                _update_strategy(strategy_record, Strategy.PENDING, SERVER_ERROR)
                raise runner.RunnerError('không đọc được chuongtrinh do container dịch ra') from None
            _update_strategy(strategy_record, Strategy.OK, runner.truncate_utf8(error, MAX_COMPILE_LOG))
            return True
        if not error.strip():
            error = 'Dịch không thành (mã thoát %s).' % result.exit_code
        _update_strategy(strategy_record, Strategy.ERROR, runner.truncate_utf8(error, MAX_COMPILE_LOG))
        return False
    finally:
        runner.remove_directory(temporary)


@shared_task(name='hcmus.doikhang.tasks.dich_chien_thuat', bind=True, max_retries=MAX_RETRIES)
def compile_strategy(self, strategy_record_id):
    """Dịch một chiến thuật vừa nộp. Trận dùng chiến thuật chưa dịch cũng tự dịch nó,
    nên task này mất cũng không sao, chỉ chậm hơn."""
    strategy_record = Strategy.objects.select_related('arena').filter(id=strategy_record_id).first()
    if strategy_record is None or strategy_record.is_bot or strategy_record.status != Strategy.PENDING:
        return
    layout = get_layout()
    slot = runner.acquire_slot(layout.lock_directory(), slot_count())
    if slot is None:
        try:
            raise self.retry(countdown=RETRY_DELAY, max_retries=MAX_RETRIES)
        except MaxRetriesExceededError:
            # Giữ "chờ dịch": trận dùng tới sẽ tự dịch, trang sẽ gửi lại sau 30 phút.
            _update_strategy(strategy_record, Strategy.PENDING, 'Hệ thống đang bận nên chưa dịch được. Bài sẽ được dịch '
                                        'khi em chạy trận bằng bản này.')
            return
    try:
        # Nhận việc nguyên tử: chỉ một worker chuyển được cho -> dang.
        if not Strategy.objects.filter(id=strategy_record.id, status=Strategy.PENDING).update(
                status=Strategy.RUNNING):
            return
        _compile(strategy_record, layout, slot)
    except Exception:  # noqa: BLE001
        # Lỗi phía máy chủ: để lại "chờ dịch", trang của sinh viên sẽ gửi dịch lại sau
        # (views._retry_stale_compilations), hoặc trận dùng tới sẽ tự dịch.
        logger.exception('Dịch chiến thuật %d hỏng', strategy_record_id)
        _update_strategy(strategy_record, Strategy.PENDING, SERVER_ERROR)
    finally:
        slot.release()


def enqueue_compile(strategy_record):
    """Đưa việc dịch vào hàng đợi sau khi giao dịch hiện tại ghi xong."""
    def enqueue():
        try:
            compile_strategy.delay(strategy_record.id)
        except Exception:  # noqa: BLE001  hàng đợi chết: trận sẽ tự dịch khi chạy
            logger.exception('Không gửi được việc dịch chiến thuật %d', strategy_record.id)
    transaction.on_commit(enqueue)


# ------------------------------------------------------------------ chạy trận

class _CompilationFailed(Exception):
    pass


class _CompilationPending(Exception):
    """Một worker khác đang dịch chiến thuật của trận này: trận chờ rồi thử lại."""


# Trận chờ worker khác dịch xong tối đa chừng này lần hẹn (3 giây mỗi lần). Quá thì coi
# như việc dịch kia đã chết giữa chừng và tự dịch lấy.
MAX_COMPILE_RETRIES = 40


def _executable(strategy_record, layout, slot, force_compile=False):
    """Đường dẫn chương trình của một bên. Chưa dịch thì dịch ngay trong chỗ đang giữ.
    Dịch lỗi thì ném _CompilationFailed; worker khác đang dịch thì ném _CompilationPending."""
    arena_record = strategy_record.arena
    if strategy_record.is_bot:
        p = layout.bot(arena_record.slug, strategy_record.bot_slug)
        if not os.path.isfile(p):
            raise runner.RunnerError('chưa có chương trình bot %s, cần cài lại đấu trường'
                                    % strategy_record.bot_slug)
        return p
    strategy_record.refresh_from_db(fields=['status', 'compile_log', 'digest'])
    p = layout.executable(arena_record.slug, strategy_record.digest)
    if strategy_record.status == Strategy.OK and os.path.exists(p):
        return p
    if strategy_record.status == Strategy.ERROR:
        raise _CompilationFailed()
    if strategy_record.status == Strategy.RUNNING and not force_compile:
        raise _CompilationPending()
    # Đang chờ, bản dịch bị xoá khỏi bộ nhớ đệm, hoặc (force_compile) việc dịch kia đã chết.
    # Nhận việc nguyên tử như task dịch, để hai worker không cùng dịch một bài.
    if not Strategy.objects.filter(id=strategy_record.id, status=strategy_record.status).update(
            status=Strategy.RUNNING):
        raise _CompilationPending()
    if _compile(strategy_record, layout, slot):
        return p
    raise _CompilationFailed()


def _finish_error(match, summary, error=''):
    Match.objects.filter(id=match.id).update(
        status=Match.ERROR, finished_at=timezone.now(), summary=summary[:300],
        error=runner.truncate_utf8(error, MAX_ERROR))


def _run(match, layout, slot, force_compile=False):
    arena_record = match.arena
    arena = package_directory(arena_record, layout)
    if not os.path.isfile(os.path.join(arena, 'prebuilt', 'trongtai')):
        raise runner.RunnerError('chưa có prebuilt/trongtai, cần cài lại đấu trường')

    path, failed = {}, []
    for label, strategy_record in (('A', match.side_a), ('B', match.side_b)):
        try:
            path[label] = _executable(strategy_record, layout, slot, force_compile)
        except _CompilationFailed:
            failed.append(label)
    if failed:
        if len(failed) == 2:
            description = 'Cả hai bên dịch lỗi, không chạy trận.'
        else:
            strategy_record = match.side_a if failed[0] == 'A' else match.side_b
            description = 'Bên %s (%s) dịch lỗi, không chạy trận.' % (failed[0], strategy_record.display_name)
        _finish_error(match, description)
        return

    name_a = runner.normalize_name(match.side_a.display_name)
    name_b = runner.normalize_name(match.side_b.display_name)
    name = runner.new_container_name()
    args = runner.run_command(name, image(), arena, path['A'], path['B'], match.map_index,
                            name_a, name_b)
    result = runner.run_container(args, name, slot=slot)
    system_error = runner.decode_text(result.stderr, 8192)
    if result.timed_out:
        _finish_error(match, 'Trận chạy quá %d giây nên bị dừng.' % runner.TIME_LIMIT_SECONDS, system_error)
        return
    if result.output_exceeded:
        _finish_error(match, 'Đầu ra của trọng tài quá %d MB nên bị dừng.'
                  % (runner.MAX_STDOUT // (1024 * 1024)), system_error)
        return
    if result.exit_code != 0:
        logger.error('Trọng tài trận %d thoát mã %s: %s', match.id, result.exit_code, system_error)
        _finish_error(match, 'Lỗi hệ thống khi chạy trận (mã thoát %s).' % result.exit_code,
                  system_error)
        return
    try:
        k = khung.parse_frame(result.stdout)
    except khung.FrameError as e:
        logger.error('Trận %d: đầu ra trọng tài sai khuôn: %s', match.id, e)
        _finish_error(match, 'Lỗi hệ thống: trọng tài trả về sai khuôn.',
                  '%s\n\n%s' % (e, system_error))
        return

    log = k['payload']['nhat_ky.jsonl']
    Match.objects.filter(id=match.id).update(
        status=Match.DONE, finished_at=timezone.now(),
        gold_a=k['gold'][0], gold_b=k['gold'][1], winner=k['winningTeam'],
        summary=khung.summary(k, khung.read_violations(log)),
        log=zlib.compress(log, 6),
        stderr_a=runner.truncate_by_game(k['payload']['loi_a.txt'], MAX_SIDE_STDERR),
        stderr_b=runner.truncate_by_game(k['payload']['loi_b.txt'], MAX_SIDE_STDERR),
        error='')


@shared_task(name='hcmus.doikhang.tasks.chay_tran', bind=True, max_retries=MAX_RETRIES)
def run_match(self, tran_id):
    match = (Match.objects.select_related('arena', 'side_a__author__user',
                                        'side_b__author__user', 'side_a__arena',
                                        'side_b__arena')
            .defer('log').filter(id=tran_id).first())
    if match is None or match.status != Match.PENDING:
        return
    layout = get_layout()
    slot = runner.acquire_slot(layout.lock_directory(), slot_count())
    if slot is None:
        try:
            raise self.retry(countdown=RETRY_DELAY, max_retries=MAX_RETRIES)
        except MaxRetriesExceededError:
            _finish_error(match, 'Hệ thống bận quá lâu, trận chưa chạy được. Chạy lại sau.')
            return
    try:
        if not Match.objects.filter(id=match.id, status=Match.PENDING).update(
                status=Match.RUNNING, started_at=timezone.now()):
            return
        _run(match, layout, slot, force_compile=self.request.retries >= MAX_COMPILE_RETRIES)
    except _CompilationPending:
        # Trả trận về hàng đợi, nhả chỗ cho worker đang dịch, rồi hẹn lại.
        Match.objects.filter(id=match.id, status=Match.RUNNING).update(
            status=Match.PENDING, started_at=None)
        slot.release()
        try:
            raise self.retry(countdown=RETRY_DELAY, max_retries=MAX_RETRIES)
        except MaxRetriesExceededError:
            _finish_error(match, 'Chờ dịch chiến thuật quá lâu, trận chưa chạy được. Chạy lại sau.')
    except Exception as e:  # noqa: BLE001
        logger.exception('Chạy trận %d hỏng', tran_id)
        _finish_error(match, 'Lỗi hệ thống khi chạy trận. Báo giảng viên.', repr(e))
    finally:
        slot.release()


def enqueue_match(match):
    def enqueue():
        try:
            run_match.delay(match.id)
        except Exception:  # noqa: BLE001
            logger.exception('Không gửi được việc chạy trận %d', match.id)
            _finish_error(match, 'Không gửi được trận vào hàng đợi. Thử lại sau.')
    transaction.on_commit(enqueue)
