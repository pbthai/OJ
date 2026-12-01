"""Tách khung stdout của trọng tài (mục 5 hợp đồng) và dựng tóm tắt tiếng Việt.

Module thuần: không import Django, để kiểm được bằng python3 trơn.

Khuôn đầu ra:

    RESULT <winning_team> <gold_a> <gold_b> <wins_a> <wins_b>
    ### FILE nhat_ky.jsonl <số byte>
    <đúng chừng ấy byte>
    ### FILE loi_a.txt <số byte>
    ...
    ### END

Đọc theo SỐ BYTE chứ không theo dòng: stderr của sinh viên có thể chứa đúng một dòng
"### FILE" hay "### END", đọc theo dòng là lệch. Sau phần nội dung có thể có hoặc không
có một dấu xuống dòng ngăn cách (hợp đồng không nói rõ), nên chấp nhận cả hai.
"""
import json
import re

RESULT_PATTERN = re.compile(rb'RESULT (-?\d{1,9}) (-?\d{1,9}) (-?\d{1,9}) (-?\d{1,9}) (-?\d{1,9})')
FILE_PATTERN = re.compile(rb'### FILE ([A-Za-z0-9_.-]{1,64}) (\d{1,10})')
END_LINE = b'### END'

ERROR_NAMES = {
    'initialization': 'khởi tạo sai',
    'unexpectedExit': 'dừng đột ngột',
    'timeout': 'quá giờ',
    'exception': 'ném ngoại lệ',
    'protocol': 'sai giao thức',
}
MAX_SUMMARY = 300


class FrameError(ValueError):
    """Đầu ra của trọng tài không đúng khuôn."""


def _read_line(data, position):
    """Một dòng tiêu đề bắt đầu tại position. Trả (dòng, vị trí sau dòng). Dòng cuối có
    thể thiếu dấu xuống dòng."""
    last = data.find(b'\n', position)
    if last < 0:
        line, suffix = data[position:], len(data)
    else:
        line, suffix = data[position:last], last + 1
    if line.endswith(b'\r'):
        line = line[:-1]
    return line, suffix


def parse_frame(data):
    """bytes stdout -> {'winningTeam', 'gold': [a, b], 'wins': [a, b], 'payload': {tên: bytes}}.

    Ném FrameError khi sai khuôn, kể cả khi đầu ra bị cắt giữa chừng (thiếu ### END).
    """
    if not isinstance(data, (bytes, bytearray)):
        raise FrameError('đầu ra không phải bytes')
    data = bytes(data)
    position = 0
    # Bỏ dòng trống ở đầu, nếu có.
    while position < len(data) and data[position] in b' \t\r\n':
        position += 1
    if position >= len(data):
        raise FrameError('trọng tài không in gì ra stdout')
    line, position = _read_line(data, position)
    m = RESULT_PATTERN.fullmatch(line.strip())
    if not m:
        raise FrameError('dòng đầu không phải RESULT: %r' % line[:80])
    winning_team, gold_a, gold_b, wins_a, wins_b = (int(x) for x in m.groups())
    if winning_team not in (0, 1, -1):
        raise FrameError('winningTeam phải là 0, 1 hoặc -1, nhận %d' % winning_team)

    payload = {}
    while True:
        if position >= len(data):
            raise FrameError('thiếu dòng ### END, đầu ra có thể bị cắt')
        line, position = _read_line(data, position)
        if not line.strip():
            continue
        if line.strip() == END_LINE:
            break
        m = FILE_PATTERN.fullmatch(line.strip())
        if not m:
            raise FrameError('dòng tiêu đề lạ: %r' % line[:80])
        name = m.group(1).decode('ascii')
        n = int(m.group(2))
        if name in payload:
            raise FrameError('tệp %s xuất hiện hai lần' % name)
        if position + n > len(data):
            raise FrameError('tệp %s khai %d byte nhưng chỉ còn %d byte'
                           % (name, n, len(data) - position))
        payload[name] = data[position:position + n]
        position += n
        # Một dấu xuống dòng ngăn cách sau nội dung, nếu có.
        if data.startswith(b'\r\n', position):
            position += 2
        elif data.startswith(b'\n', position):
            position += 1

    if 'nhat_ky.jsonl' not in payload:
        raise FrameError('thiếu tệp nhat_ky.jsonl')
    payload.setdefault('loi_a.txt', b'')
    payload.setdefault('loi_b.txt', b'')
    return {'winningTeam': winning_team, 'gold': [gold_a, gold_b], 'wins': [wins_a, wins_b],
            'payload': payload}


def read_violations(log):
    """Các lần phạm luật trong nhật ký JSONL (mục 6). Bỏ qua dòng và khoá lạ.

    Ra danh sách {'game', 'team', 'error', 'detail'}; 'team' là 0 (A), 1 (B) hoặc None khi
    nhật ký không cho biết phe đó do bên nào điều khiển.
    """
    if isinstance(log, (bytes, bytearray)):
        log = bytes(log).decode('utf-8', 'replace')
    team_by_side = {}
    output = []
    for line in log.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        kind = o.get('kind')
        if kind == 'start':
            side_teams = o.get('teamBySide')
            if isinstance(side_teams, list) and len(side_teams) == 2:
                team_by_side[o.get('game')] = side_teams
        elif kind == 'end':
            violation = o.get('violation')
            if not isinstance(violation, dict):
                continue
            side = violation.get('side')
            side_teams = team_by_side.get(o.get('game'))
            team = None
            if side_teams is not None and side in (0, 1) and side_teams[side] in (0, 1):
                team = side_teams[side]
            game = o.get('game')
            output.append({'game': game if isinstance(game, int) else None, 'team': team,
                       'error': str(violation.get('error') or ''), 'detail': str(violation.get('detail') or '')})
    return output


def _truncate(text, limit):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def summary(result, violations=()):
    """Một câu tiếng Việt cho danh sách trận, ví dụ "A thắng 2-0, 61-37 vàng".

    Số của bên thắng đứng trước, như cách đọc tỉ số thể thao. Hoà thì theo thứ tự A-B.
    Có phạm luật thì nói rõ bên nào, ván nào, lỗi gì.
    """
    winning_team = result['winningTeam']
    gold_a, gold_b = result['gold']
    wins_a, wins_b = result['wins']
    if winning_team == 0:
        sentence = 'A thắng %d-%d, %d-%d vàng' % (wins_a, wins_b, gold_a, gold_b)
    elif winning_team == 1:
        sentence = 'B thắng %d-%d, %d-%d vàng' % (wins_b, wins_a, gold_b, gold_a)
    else:
        sentence = 'Hoà %d-%d, %d-%d vàng' % (wins_a, wins_b, gold_a, gold_b)
    added = []
    for violation in violations:
        team = {0: 'A', 1: 'B'}.get(violation.get('team'), '?')
        error = ERROR_NAMES.get(violation.get('error'), violation.get('error') or 'lỗi lạ')
        game = violation.get('game')
        prefix = 'ván %d: ' % (game + 1) if isinstance(game, int) else ''
        detail = _truncate(violation.get('detail') or '', 100)
        added.append('%s%s phạm luật, %s%s' % (prefix, team, error, ' (%s)' % detail if detail else ''))
    if added:
        suffix = '; '.join(added)
        sentence += '. ' + suffix[0].upper() + suffix[1:]
    return _truncate(sentence, MAX_SUMMARY)
