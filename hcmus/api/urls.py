import re

from django.urls import path, re_path

from hcmus.api.core import api_view
from hcmus.api.endpoints import handle
from hcmus.api.registry import ENDPOINTS

urlpatterns = [
    path(re.sub(r'{(\w+)}', lambda match: '<int:id>' if match[1] == 'id' else '<str:' + match[1] + '>',
                endpoint.path.lstrip('/')), api_view(endpoint)(handle), name='hcmus_api_' + endpoint.name)
    for endpoint in ENDPOINTS
]
# Unknown paths and methods still pass through key authentication and JSON errors.
urlpatterns.append(re_path(r'^.*$', api_view()(handle)))
