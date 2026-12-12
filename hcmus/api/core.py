"""Xác thực chỉ bằng khóa, lỗi HTTP, hạn mức và phân trang."""
import hashlib
import hmac
import ipaddress
import logging
import math
import re
import time
import uuid
from datetime import timedelta
from functools import wraps

from django.contrib.auth.models import AnonymousUser
from django.core import signing
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt

from hcmus.api.models import ApiKey, ApiLog
from hcmus.api.registry import BASE
from hcmus.services.api_access import Access, eligible
from judge.models import MiscConfig, Profile

TOKEN = re.compile(r'Bearer ojk_([a-z0-9]{8})\.([A-Za-z0-9_-]{43})\Z')
logger = logging.getLogger(__name__)
POLICY = '"read";q=60;w=60, "export";q=10;w=60'


class APIError(Exception):
    def __init__(self, status, code, detail, errors=None):
        self.status, self.code, self.detail, self.errors = status, code, detail, errors


def mode():
    return MiscConfig.objects.filter(key='hcmus_api').values_list('value', flat=True).first() or ''


def client_ip(request):
    # nginx translates REMOTE_ADDR; never trust an arbitrary forwarded header.
    try:
        return str(ipaddress.ip_address(request.META.get('REMOTE_ADDR', '')))
    except ValueError:
        return None


def json_response(data, status=200):
    return JsonResponse(data, status=status, json_dumps_params={'ensure_ascii': False, 'allow_nan': False})


def problem(request, error):
    titles = {400: 'Tham số không hợp lệ', 401: 'Không xác thực được', 403: 'Thiếu scope',
              404: 'Không tìm thấy', 405: 'Phương thức không được hỗ trợ', 422: 'Vượt giới hạn dữ liệu',
              429: 'Quá hạn mức', 500: 'Lỗi máy chủ', 503: 'API tạm ngừng'}
    data = {'type': BASE + '/guide#' + error.code.lower(), 'title': titles[error.status],
            'status': error.status, 'detail': error.detail, 'instance': request.path,
            'code': error.code, 'request_id': request.api_request_id}
    if error.errors is not None:
        data['errors'] = error.errors
    response = json_response(data, error.status)
    response['Content-Type'] = 'application/problem+json'
    if error.status in (401, 403):
        response['WWW-Authenticate'] = f'Bearer error="{error.code}"'
    if error.status in (429, 503):
        response['Retry-After'] = str(getattr(request, 'api_retry_after', 60))
    if error.status == 405:
        response['Allow'] = 'GET'
    return response


def authenticate(request, authorization):
    request.user = AnonymousUser()
    request.profile = None
    current_mode = mode()
    if current_mode not in ('on', 'staff'):
        raise APIError(503, 'API_DISABLED', 'API chưa được bật trên site này.')
    match = TOKEN.fullmatch(authorization)
    key = ApiKey.objects.select_related('user', 'user__profile').filter(prefix=match[1]).first() if match else None
    digest = hashlib.sha256(match[2].encode('ascii')).hexdigest() if match else '0' * 64
    valid_hash = hmac.compare_digest(key.secret_hash if key else '0' * 64, digest)
    if (not key or not valid_hash or key.revoked_at or key.expires_at <= timezone.now() or
            not eligible(key.user) or not hasattr(key.user, 'profile') or not key.user.profile.is_totp_enabled or
            (current_mode == 'staff' and not key.user.is_staff)):
        raise APIError(401, 'invalid_token', 'Khóa không hợp lệ hoặc đã hết hạn.')
    request.api_key = key
    request.user, request.profile = key.user, key.user.profile
    request.api_access = Access(key)
    # Conditional UPDATE is atomic, including concurrent requests on multiple workers.
    now = timezone.now()
    ApiKey.objects.filter(pk=key.pk).filter(Q(last_used_at__isnull=True) |
                                            Q(last_used_at__lte=now - timedelta(minutes=1))).update(
        last_used_at=now, last_used_ip=client_ip(request))


def require_scope(request, scope):
    if scope and scope not in request.api_key.scopes:
        raise APIError(403, 'insufficient_scope', f'Khóa cần scope {scope}.')


def rate_limit(request, export=False):
    bucket, maximum = ('export', 10) if export else ('read', 60)
    now = time.time()
    window = int(now // 60)
    reset = 60 - int(now % 60)
    key = f'hcmus-api-rate:{request.api_key.pk}:{bucket}:{window}'
    if cache.add(key, 1, timeout=120):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            # Cache eviction between add and incr: retry atomically.
            if cache.add(key, 1, timeout=120):
                count = 1
            else:
                count = cache.incr(key)
    request.api_rate = {'bucket': bucket, 'limit': maximum, 'remaining': max(0, maximum - count), 'reset': reset}
    request.api_retry_after = reset
    if count > maximum:
        raise APIError(429, 'RATE_LIMITED', 'Đã vượt hạn mức của khóa. Hãy thử lại sau.')


def parameters(request, endpoint):
    values, errors = {}, []
    for name in request.GET:
        if name not in endpoint.parameters:
            errors.append({'field': name, 'detail': 'Tham số không được hỗ trợ.'})
    for name, schema in endpoint.parameters.items():
        raw = request.GET.get(name)
        if raw is None:
            if 'default' in schema:
                values[name] = schema['default']
            continue
        try:
            if len(request.GET.getlist(name)) != 1 or len(raw) > 4096:
                raise ValueError
            kind = schema['type']
            if kind == 'integer':
                if not re.fullmatch(r'[0-9]+', raw):
                    raise ValueError
                value = int(raw)
            elif kind == 'number':
                value = float(raw)
                if not math.isfinite(value):
                    raise ValueError
            elif kind == 'boolean':
                if raw not in ('true', 'false'):
                    raise ValueError
                value = raw == 'true'
            elif schema.get('format') == 'date-time':
                value = parse_datetime(raw)
                if value is None or timezone.is_naive(value):
                    raise ValueError
            else:
                value = raw
                if not value:
                    raise ValueError
            if 'enum' in schema and value not in schema['enum']:
                raise ValueError
            if 'minimum' in schema and value < schema['minimum']:
                raise ValueError
            if 'maximum' in schema and value > schema['maximum']:
                raise ValueError
            values[name] = value
        except (ValueError, TypeError, OverflowError):
            errors.append({'field': name, 'detail': 'Giá trị không đúng kiểu hoặc ngoài giới hạn.'})
    for low, high in (('since', 'until'), ('points_min', 'points_max')):
        if low in values and high in values and values[low] > values[high]:
            errors.append({'field': high, 'detail': f'Phải lớn hơn hoặc bằng {low}.'})
    if errors:
        raise APIError(400, 'INVALID_PARAMETERS', 'Hãy sửa các tham số sau.', errors)
    return values


def cursor_context(request):
    query = sorted((key, value) for key, value in request.GET.items() if key != 'cursor')
    return hashlib.sha256(repr((request.api_key.pk, request.path, query)).encode()).hexdigest()


def page_items(request, rows):
    offset = 0
    context = cursor_context(request)
    cursor = request.api_params.get('cursor')
    if cursor:
        try:
            data = signing.loads(cursor, salt='hcmus-api-page', max_age=86400)
            if data['context'] != context or type(data['offset']) is not int or not 0 <= data['offset'] <= 1000000:
                raise ValueError
            offset = data['offset']
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            raise APIError(400, 'INVALID_PARAMETERS', 'Con trỏ không hợp lệ hoặc đã hết hạn.',
                           [{'field': 'cursor', 'detail': 'Dùng next_cursor của cùng truy vấn và khóa.'}])
    limit = request.api_params.get('limit', 100)
    selected = list(rows[offset:offset + limit + 1])
    next_cursor = None
    if len(selected) > limit:
        next_cursor = signing.dumps({'offset': offset + limit, 'context': context}, salt='hcmus-api-page')
        query = request.GET.copy()
        query['cursor'] = next_cursor
        request.api_next_link = request.path + '?' + query.urlencode()
    return selected[:limit], next_cursor


def page(request, rows, extra=None, serializer=None):
    items, next_cursor = page_items(request, rows)
    if serializer:
        items = [serializer(item) for item in items]
    return json_response({**(extra or {}), 'items': items, 'next_cursor': next_cursor})


def audit(request, status):
    ApiLog.objects.create(key=request.api_key, user=request.user, ip=client_ip(request), method=request.method,
                          path=request.path[:512], status=status, request_id=request.api_request_id,
                          object_type=request.api_endpoint.name,
                          object_id=str(request.api_object_id)[:150], summary=request.api_audit)


def api_view(endpoint=None):
    def decorate(handler):
        @csrf_exempt
        @wraps(handler)
        def view(request, **kwargs):
            request.no_profile_update = True
            # Django's default error reporter does not redact HTTP_AUTHORIZATION.
            # Consume it before any possible 4xx/5xx response is logged by Django.
            authorization = request.META.pop('HTTP_AUTHORIZATION', '')
            request.__dict__.pop('headers', None)
            request.api_request_id = 'r_' + uuid.uuid4().hex
            request.api_audit = None
            request.api_object_id = ''
            request.api_endpoint = endpoint
            try:
                authenticate(request, authorization)
                export = bool(endpoint and 'format' in endpoint.parameters and
                              request.GET.get('format') in ('csv', 'xlsx'))
                rate_limit(request, export)
                if endpoint is None:
                    raise Http404
                if request.method != endpoint.method:
                    raise APIError(405, 'METHOD_NOT_ALLOWED', 'Endpoint này chỉ nhận GET.')
                request.api_params = parameters(request, endpoint)
                response = handler(request, **kwargs)
                if request.api_audit is not None:
                    audit(request, response.status_code)
                    request.api_audit = None
            except Http404:
                response = problem(request, APIError(404, 'NOT_FOUND', 'Không tìm thấy đối tượng trong phạm vi.'))
            except APIError as error:
                response = problem(request, error)
            except Profile.DoesNotExist:
                response = problem(request, APIError(401, 'invalid_token', 'Khóa không hợp lệ hoặc đã hết hạn.'))
            except Exception as error:
                # Never attach request, traceback locals or exception text: those may
                # contain Authorization or student source. Request id is enough to correlate.
                logger.error('API request %s failed (%s)', request.api_request_id, type(error).__name__)
                request.api_audit = None
                response = problem(request, APIError(500, 'INTERNAL_ERROR', 'Không xử lý được yêu cầu.'))
            if request.api_audit is not None:
                try:
                    audit(request, response.status_code)
                except Exception as error:
                    logger.error('API audit %s failed (%s)', request.api_request_id, type(error).__name__)
                    response = problem(request, APIError(500, 'INTERNAL_ERROR', 'Không ghi được nhật ký yêu cầu.'))
            response['X-Request-Id'] = request.api_request_id
            response['RateLimit-Policy'] = POLICY
            rate = getattr(request, 'api_rate', {'bucket': 'read', 'remaining': 0, 'reset': 60})
            response['RateLimit'] = f'"{rate["bucket"]}";r={rate["remaining"]};t={rate["reset"]}'
            response['Cache-Control'] = 'no-store'
            response['X-Content-Type-Options'] = 'nosniff'
            if hasattr(request, 'api_next_link'):
                response['Link'] = f'<{request.api_next_link}>; rel="next"'
            return response
        # Existing vnoj hook runs before session/auth/legacy API middleware. API
        # requests never read or mutate cookies, even malformed headers or URLs.
        view.short_circuit_middleware = True
        return view
    return decorate
