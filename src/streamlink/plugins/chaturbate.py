"""
$description model live-streaming
$url chaturbate.com
$type live
"""

import codecs
import io
import json
import logging
import re
import threading
from urllib.parse import urlparse

from requests import Response
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

from streamlink.plugin import Plugin, PluginError, pluginmatcher
from streamlink.plugin.api import validate
from streamlink.stream.hls import HLSStream

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

log = logging.getLogger(__name__)


class _ImpersonateAdapter(HTTPAdapter):
    """
    The video edge servers (*.live.mmcdn.com) reject Python's TLS fingerprint
    with "403 w3: Forbidden". Requests to them go through curl_cffi, which
    presents itself as Chrome; every other request goes through requests as usual.
    """

    _HOST_SUFFIX = '.mmcdn.com'
    _DROP_HEADERS = {'user-agent', 'accept', 'accept-encoding', 'connection'}

    def __init__(self, fallback):
        super().__init__()
        self._fallback = fallback
        # curl_cffi sessions are not thread-safe, and streamlink downloads segments in a thread pool
        self._local = threading.local()

    def _cffi_session(self):
        session = getattr(self._local, 'session', None)
        if session is None:
            session = self._local.session = cffi_requests.Session(impersonate='chrome')
        return session

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        host = urlparse(request.url).hostname or ''
        if not host.endswith(self._HOST_SUFFIX):
            return self._fallback.send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)

        headers = {k: v for k, v in request.headers.items() if k.lower() not in self._DROP_HEADERS}
        if isinstance(timeout, tuple) and None in timeout:
            timeout = None
        r = self._cffi_session().request(
            request.method,
            request.url,
            headers=headers,
            data=request.body,
            timeout=timeout or 30,
            verify=verify,
            allow_redirects=False,
        )

        resp = Response()
        resp.status_code = r.status_code
        resp.reason = r.reason
        # curl already decoded the body: drop the encoding headers so requests doesn't try again
        resp.headers = CaseInsensitiveDict(
            {k: v for k, v in r.headers.items() if k.lower() not in ('content-encoding', 'content-length')}
        )
        resp.encoding = get_encoding_from_headers(resp.headers)
        resp.raw = io.BytesIO(r.content)
        resp.url = request.url
        resp.request = request
        resp.connection = self
        return resp


@pluginmatcher(re.compile(
    r'https?://(?:www\.)?chaturbate\.com/[\w-]+'
))
class Chaturbate(Plugin):
    _video_streaming_re = re.compile(
        r'initialRoomDossier\s*=\s*(["\'])(?P<value>(?:(?!\1).)+)\1'
    )
    
    _json_data_schema = validate.Schema({
        'hls_source': validate.any('', validate.url())
    })

    def _lowercase_escape(self, str):
        unicode_escape = codecs.getdecoder('unicode_escape')
        return re.sub(r'\\u[0-9a-fA-F]{4}', lambda m: unicode_escape(m.group(0))[0], str)

    def _get_streams(self):
        page = self.session.http.get(self.url)
        match = self._video_streaming_re.search(page.text)
        
        if match:
            dossier = match.group('value')
            dossier = self._lowercase_escape(dossier)
            data = json.loads(dossier)
            
            try:
                data = self._json_data_schema.validate(data)
            except PluginError:
                return

            hls_url = data['hls_source']
            if hls_url == '':
                return

            if cffi_requests is not None:
                fallback = self.session.http.get_adapter('https://')
                if not isinstance(fallback, _ImpersonateAdapter):
                    self.session.http.mount('https://', _ImpersonateAdapter(fallback))
            else:
                log.warning('curl_cffi is not installed: the video servers may answer 403 Forbidden')

            yield from HLSStream.parse_variant_playlist(self.session, hls_url).items()


__plugin__ = Chaturbate
