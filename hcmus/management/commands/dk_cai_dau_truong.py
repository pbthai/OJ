"""Cài hoặc cập nhật một bộ đấu trường lên máy chủ (mục 7, 8 hợp đồng).

    python manage.py dk_cai_dau_truong /home/deploy/tranhmo --chi-kiem   # chỉ kiểm
    python manage.py dk_cai_dau_truong /home/deploy/tranhmo              # cài

Các bước:
  1. Đọc và kiểm arena.json cùng thư mục bộ (--chi-kiem dừng ở đây, không ghi gì).
  2. Giữ MỌI chỗ chạy, để không trận hay lần dịch nào đọc thư mục bộ đang bị thay.
  3. Chép phần công khai (danh sách trắng mục 8, không có bots/ và prebuilt/) và chép
     bots/ sang thư mục tạm.
  4. Chạy cai_dat.sh trong container: bộ mới chỉ đọc ở /arena, mã bot chỉ đọc ở /bots,
     thư mục tạm ghi được ở /out. Đây là container duy nhất từng thấy mã bot.
  5. Đặt trongtai vào prebuilt/ (0755), thay thư mục dau-truong/<slug>/ và
     bi-mat/<slug>/bots/, chép chương trình bot vào bo-nho-dem/<slug>/bots/ (0111).
  6. Tạo hoặc cập nhật Arena và các hàng bot; đổi phiên bản thì tính lại băm mọi
     chiến thuật để chúng được dịch lại; xoá đệm bộ khởi đầu; đồng bộ nhóm menu.
"""
import os
import re
import shutil

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from hcmus.doikhang import bo_dau_truong, kiem_tep, runner, tasks


class Command(BaseCommand):
    help = 'Cài hoặc cập nhật một bộ đấu trường từ thư mục bộ trên máy chủ.'

    def add_arguments(self, parser):
        parser.add_argument('package_path', help='Thư mục bộ, có arena.json ở gốc.')
        parser.add_argument('--chi-kiem', dest='check_only', action='store_true',
                            help='Chỉ đọc và kiểm bộ, không ghi gì.')
        parser.add_argument('--han-giay', dest='timeout_seconds', type=int, default=runner.TIME_LIMIT_SECONDS,
                            help='Hạn cho container dựng prebuilt, mặc định %d giây như mục 8 '
                                 'hợp đồng. Chỉ nới khi máy chủ quá chậm để dịch hết bot.'
                                 % runner.TIME_LIMIT_SECONDS)
        parser.add_argument('--cho-giay', dest='wait_seconds', type=int, default=900,
                            help='Chờ tối đa bấy nhiêu giây để các trận đang chạy xong.')

    def handle(self, *args, **o):
        package = os.path.realpath(o['package_path'])
        try:
            arena, warnings = bo_dau_truong.validate_package(package)
        except bo_dau_truong.PackageError as e:
            raise CommandError('Bộ sai: %s' % e) from None
        self.stdout.write('Bộ %s: "%s", phiên bản %s, %d bản đồ, %d bot (%s).' % (
            arena['slug'], arena['name'], arena['version'], len(arena['maps']),
            len(arena['bots']), ', '.join(b['slug'] for b in arena['bots']) or 'không có'))
        for c in warnings:
            self.stdout.write(self.style.WARNING('  Cảnh báo: ' + c))
        if o['check_only']:
            self.stdout.write(self.style.SUCCESS('Bộ hợp lệ. Chưa cài gì (--chi-kiem).'))
            return
        if o['timeout_seconds'] > runner.TIME_LIMIT_SECONDS:
            self.stdout.write(self.style.WARNING(
                'Hạn container %d giây, quá mức %d giây của hợp đồng (mục 8).'
                % (o['timeout_seconds'], runner.TIME_LIMIT_SECONDS)))

        layout = tasks.get_layout()
        layout.create_layout()
        slug = arena['slug']
        try:
            old_version = bo_dau_truong.read_arena(layout.arena(slug))['version']
        except bo_dau_truong.PackageError:
            old_version = None

        self.stdout.write('Giữ mọi chỗ chạy (chờ các trận đang chạy xong)...')
        try:
            slots = runner.acquire_all_slots(layout.lock_directory(), tasks.slot_count(),
                                         max_wait=o['wait_seconds'])
        except TimeoutError as e:
            raise CommandError(str(e)) from None
        temporary = runner.create_temp_directory(layout.temporary())
        try:
            file_count = self._build_and_replace(package, arena, layout, temporary, o['timeout_seconds'], slots[0])
            recompile_count, removed_count = self._write_database(arena, layout, old_version)
        finally:
            runner.remove_directory(temporary)
            for c in slots:
                c.release()
            if os.path.exists(temporary):
                # Thư mục con do container tạo thuộc nobody, user chạy site không xoá được.
                self.stdout.write(self.style.WARNING(
                    'Không xoá hết thư mục tạm %s (có tệp do container tạo, thuộc nobody). '
                    'Xoá tay khi rảnh: sudo rm -rf %s' % (temporary, temporary)))

        from hcmus.doikhang.quyen import sync_group
        added, removed = sync_group()
        self.stdout.write(self.style.SUCCESS(
            'Đã cài %s (%s -> %s): %d tệp công khai, %d bot. %d chiến thuật sẽ dịch lại, xoá %d '
            'chương trình cũ trong bộ nhớ đệm. Nhóm menu: thêm %d, bớt %d.' % (
                slug, old_version or 'chưa cài', arena['version'], file_count, len(arena['bots']),
                recompile_count, removed_count, added, removed)))

    # -------------------------------------------------------------- tệp

    def _build_and_replace(self, package, arena, layout, temporary, timeout_seconds, slot):
        slug = arena['slug']
        public = os.path.join(temporary, 'cong-khai')
        bots = os.path.join(temporary, 'bots')
        output = runner.create_output_directory(os.path.join(temporary, 'ra'))
        copied = bo_dau_truong.copy_public(package, public)
        bo_dau_truong.copy_bots(package, bots)

        self.stdout.write('Dựng trọng tài và bot trong container (có thể mất vài phút)...')
        name = runner.new_container_name()
        result = runner.run_container(runner.install_command(name, tasks.image(), public, bots, output),
                                   name, timeout=timeout_seconds, max_stdout=1024 * 1024,
                                   output_directory=output, max_output=runner.MAX_INSTALL_OUTPUT, slot=slot)
        if result.timed_out or result.disk_exceeded or result.exit_code != 0:
            raise CommandError('cai_dat.sh không thành (mã thoát %s%s%s).\n--- stdout ---\n%s\n'
                               '--- stderr ---\n%s' % (
                                   result.exit_code, ', quá hạn' if result.timed_out else '',
                                   ', ghi ra quá cỡ' if result.disk_exceeded else '',
                                   runner.decode_text(result.stdout[-8192:], 8192),
                                   runner.decode_text(result.stderr[-8192:], 8192)))
        referee = os.path.join(output, 'trongtai')
        if not os.path.isfile(referee):
            raise CommandError('cai_dat.sh không tạo ra /out/trongtai')
        missing = [b['slug'] for b in arena['bots']
                 if not os.path.isfile(os.path.join(output, 'bots', b['slug']))]
        if missing:
            raise CommandError('cai_dat.sh không tạo ra chương trình bot: ' + ', '.join(missing))

        try:
            prebuilt = os.path.join(public, 'prebuilt')
            os.mkdir(prebuilt)
            os.chmod(prebuilt, 0o755)
            runner.write_executable(referee, os.path.join(prebuilt, 'trongtai'), 0o755)
            for b in arena['bots']:
                # Ghi vào thư mục tạm trước, thay một lượt sau khi mọi thứ đã sẵn.
                runner.write_executable(os.path.join(output, 'bots', b['slug']),
                                        os.path.join(temporary, 'bot-moi', b['slug']), 0o111)
        except PermissionError:
            raise CommandError('Không đọc được chương trình cai_dat.sh dựng ra: phải để tệp '
                               'đọc được bởi user chạy site (umask 022).') from None

        # Thay thư mục công khai: cũ dời vào thư mục tạm (xoá theo), mới dời vào chỗ.
        destination = layout.arena(slug)
        if os.path.lexists(destination):
            os.rename(destination, os.path.join(temporary, 'cong-khai-cu'))
        os.rename(public, destination)

        # Thay mã nguồn bot trong thư mục bí mật.
        private_directory = layout.private_directory(slug)
        os.makedirs(private_directory, exist_ok=True)
        os.chmod(private_directory, 0o700)
        bots_destination = layout.private_bots(slug)
        if os.path.lexists(bots_destination):
            os.rename(bots_destination, os.path.join(temporary, 'bots-cu'))
        os.rename(bots, bots_destination)

        # Chương trình bot: thay từng tệp nguyên tử, bỏ tệp của bot không còn khai.
        bot_directory = layout.bot_directory(slug)
        os.makedirs(bot_directory, mode=0o700, exist_ok=True)
        available = set()
        for b in arena['bots']:
            os.replace(os.path.join(temporary, 'bot-moi', b['slug']), layout.bot(slug, b['slug']))
            available.add(b['slug'])
        for filename in os.listdir(bot_directory):
            if filename not in available and not filename.startswith('.'):
                os.unlink(os.path.join(bot_directory, filename))

        shutil.rmtree(layout.starter_cache(slug), ignore_errors=True)
        return len(copied)

    # -------------------------------------------------------------- cơ sở dữ liệu

    def _write_database(self, arena, layout, old_version):
        from hcmus.doikhang.models import Strategy, Arena

        slug = arena['slug']
        directory = layout.arena(slug)
        recompile_count = 0
        with transaction.atomic():
            arena_record, new = Arena.objects.get_or_create(
                slug=slug, defaults={'name': arena['name'], 'directory': directory})
            if not new:
                Arena.objects.filter(id=arena_record.id).update(name=arena['name'], directory=directory)
            available = []
            for b in arena['bots']:
                available.append(b['slug'])
                if not Strategy.objects.filter(arena=arena_record, author__isnull=True,
                                                 bot_slug=b['slug']).update(
                        name=b['name'][:60], hidden=False, status=Strategy.OK, compile_log=''):
                    Strategy.objects.create(arena=arena_record, author=None, bot_slug=b['slug'],
                                              name=b['name'][:60], payload='{}', digest='',
                                              status=Strategy.OK)
            # Bot bỏ khỏi arena.json: ẩn chứ không xoá, trận cũ vẫn xem lại được.
            Strategy.objects.filter(arena=arena_record, author__isnull=True).exclude(
                bot_slug__in=available).update(hidden=True)

            if old_version != arena['version']:
                # Băm gồm phiên bản, nên bản dịch cũ không còn khớp vỏ và header mới. Đánh
                # dấu chờ dịch; trận dùng tới sẽ tự dịch lại.
                note = ('Đấu trường lên phiên bản %s, sẽ dịch lại khi chạy trận.'
                           % arena['version'])
                for strategy_record in (Strategy.objects.filter(arena=arena_record, author__isnull=False)
                           .only('id', 'payload', 'digest').iterator()):
                    digest = kiem_tep.compute_digest(arena['version'], kiem_tep.from_json(strategy_record.payload))
                    if digest != strategy_record.digest:
                        Strategy.objects.filter(id=strategy_record.id).update(
                            digest=digest, status=Strategy.PENDING, compile_log=note)
                        recompile_count += 1

            in_use = set(Strategy.objects.filter(arena=arena_record, author__isnull=False)
                            .values_list('digest', flat=True))

        # Chương trình sinh viên không còn chiến thuật nào trỏ tới (băm cũ).
        removed_count = 0
        counts = layout.cache_directory(slug)
        if os.path.isdir(counts):
            for filename in os.listdir(counts):
                if re.fullmatch(r'[0-9a-f]{64}', filename) and filename not in in_use:
                    try:
                        os.unlink(os.path.join(counts, filename))
                        removed_count += 1
                    except OSError:
                        pass
        return recompile_count, removed_count
