"""Bounded Xiaoetong plain/AES-128 TS validation and full-media download."""
from __future__ import annotations

import contextlib
import hashlib
from http.cookiejar import DefaultCookiePolicy
import ipaddress
import io
import math
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit

from .network import _url_parts, public_session
from .downloader import _valid_audio

MEDIA_HOST = 'encrypt-k-vod.xet.tech'
KEY_HOST = 'app.xiaoe-tech.com'
MAX_MANIFEST = 1024 * 1024
MAX_SEGMENT = 8 * 1024 * 1024
FULL_TOTAL_BYTES = 4 * 1024**3
MAX_FULL_SEGMENTS = 10000
FULL_SECONDS = 1800
METHODS = {'NONE', 'AES-128', 'SAMPLE-AES', 'SAMPLE-AES-CTR'}
KEYFORMATS = {'identity', 'com.apple.streamingkeydelivery',
              'urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed',
              'urn:uuid:9a04f079-9840-4286-ab92-e65be0885f95'}


class ProbeError(ValueError):
    pass


def manifest_url(value):
    parts = _url_parts(value, {MEDIA_HOST})
    if not parts.path.lower().endswith('.m3u8') or parts.fragment:
        raise ProbeError('invalid_manifest_url')
    return value


def child_host(value, base):
    # Syntax only: no DNS lookup or request is made for child resources.
    if (not isinstance(value, str) or not value or value != value.strip()
            or re.search(r'[\x00-\x20\x7f\\]', value)):
        raise ProbeError('invalid_child_url')
    parts = _url_parts(urljoin(base, value))
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ProbeError('invalid_child_url')
    if (parts.fragment or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host)
            or host.rsplit('.', 1)[-1] in {'local', 'localhost', 'lan', 'internal', 'invalid', 'test', 'onion'}):
        raise ProbeError('invalid_child_url')
    return host


def attributes(value):
    attrs, offset = {}, 0
    while offset < len(value):
        match = re.match(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^,\r\n]+)(,|$)', value[offset:])
        if not match or match[1] in attrs:
            raise ProbeError('malformed_manifest')
        raw = match[2]
        if raw.startswith('"'):
            raw = raw[1:-1]
        elif '"' in raw or raw != raw.strip():
            raise ProbeError('malformed_manifest')
        attrs[match[1]] = raw
        offset += match.end()
        if match[3] and offset == len(value):
            raise ProbeError('malformed_manifest')
    if not attrs:
        raise ProbeError('malformed_manifest')
    return attrs


def summarize(body, base):
    if len(body) > MAX_MANIFEST:
        raise ProbeError('manifest_too_large')
    text = body.decode('utf-8')
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text):
        raise ProbeError('malformed_manifest')
    lines = text.splitlines()
    if not lines or lines[0] != '#EXTM3U':
        raise ProbeError('not_m3u8')
    durations, children, keys, session_keys = [], 0, 0, 0
    methods, formats, key_hosts, key_schemes = set(), set(), set(), set()
    pending, endlist, unknown_tags = None, False, 0
    known = {'EXT-X-VERSION', 'EXT-X-TARGETDURATION', 'EXT-X-MEDIA-SEQUENCE',
             'EXT-X-DISCONTINUITY-SEQUENCE', 'EXT-X-PLAYLIST-TYPE', 'EXT-X-BYTERANGE',
             'EXT-X-DISCONTINUITY', 'EXT-X-PROGRAM-DATE-TIME', 'EXT-X-INDEPENDENT-SEGMENTS',
             'EXT-X-START', 'EXT-X-MAP', 'EXT-X-I-FRAMES-ONLY', 'EXT-X-GAP', 'EXT-X-DATERANGE'}
    for line in lines[1:]:
        if not line:
            continue
        if line != line.strip():
            raise ProbeError('malformed_manifest')
        if not line.startswith('#'):
            child_host(line, base)
            if pending == 'variant':
                children += 1
            elif isinstance(pending, float):
                durations.append(pending)
            else:
                raise ProbeError('malformed_manifest')
            pending = None
            continue
        tag, _, value = line[1:].partition(':')
        if tag == 'EXTINF':
            if pending is not None or ',' not in value:
                raise ProbeError('malformed_manifest')
            try:
                duration = float(value.split(',', 1)[0])
            except ValueError:
                raise ProbeError('invalid_duration') from None
            if not math.isfinite(duration) or duration <= 0:
                raise ProbeError('invalid_duration')
            pending = duration
        elif tag == 'EXT-X-STREAM-INF':
            if pending is not None:
                raise ProbeError('malformed_manifest')
            attributes(value)
            pending = 'variant'
        elif tag == 'EXT-X-ENDLIST':
            if value or endlist:
                raise ProbeError('malformed_manifest')
            endlist = True
        elif tag in {'EXT-X-KEY', 'EXT-X-SESSION-KEY'}:
            attrs = attributes(value)
            method, keyformat = attrs.get('METHOD'), attrs.get('KEYFORMAT', 'identity')
            if not method or (method == 'NONE' and (tag == 'EXT-X-SESSION-KEY' or set(attrs) != {'METHOD'})):
                raise ProbeError('malformed_manifest')
            if method != 'NONE':
                if not attrs.get('URI'):
                    raise ProbeError('malformed_manifest')
                scheme = urlsplit(urljoin(base, attrs['URI'])).scheme
                if scheme == 'https':
                    key_hosts.add(child_host(attrs['URI'], base))
                key_schemes.add(scheme if scheme in {'https', 'http', 'skd', 'data'} else 'unknown')
            methods.add(method if method in METHODS else 'unknown')
            formats.add(keyformat if keyformat in KEYFORMATS else 'unknown')
            keys += tag == 'EXT-X-KEY'
            session_keys += tag == 'EXT-X-SESSION-KEY'
        elif tag in {'EXT-X-MEDIA', 'EXT-X-I-FRAME-STREAM-INF'}:
            attrs = attributes(value)
            if 'URI' in attrs:
                child_host(attrs['URI'], base)
                children += 1
            elif tag == 'EXT-X-I-FRAME-STREAM-INF':
                raise ProbeError('malformed_manifest')
        elif tag.startswith('EXT'):
            unknown_tags += tag not in known
            if 'URI=' in value:
                attrs = attributes(value)
                for name, uri in attrs.items():
                    if name == 'URI' or name.endswith('-URI'):
                        child_host(uri, base)
    if pending is not None or (durations and children) or (endlist and children):
        raise ProbeError('malformed_manifest')
    duration = math.fsum(durations)
    if not math.isfinite(duration):
        raise ProbeError('invalid_duration')
    classification = 'requires_review'
    if methods and methods <= {'NONE', 'AES-128'} and formats == {'identity'}:
        classification = 'standard_aes128_candidate' if 'AES-128' in methods else 'no_encryption_declared'
    elif not methods:
        classification = 'no_key_tag_observed'
    if unknown_tags or not durations and not children or key_schemes - {'https'}:
        classification = 'requires_review'
    return {'playlist_type': 'media' if durations else 'master' if children else 'unknown',
            'segment_count': len(durations), 'extinf_duration_seconds': duration, 'endlist': endlist,
            'child_playlist_count': children, 'key_count': keys, 'session_key_count': session_keys,
            'methods': sorted(methods), 'keyformats': sorted(formats), 'key_uri_hosts': sorted(key_hosts),
            'key_uri_schemes': sorted(key_schemes),
            'encryption_classification': classification, 'unknown_tag_count': unknown_tags,
            'child_urls_checked': 'syntax_only_not_dns_or_network_verified',
            'drm_verified': False, 'complete_media_verified': False}


class NoCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False


def check_key_shape(body, base, referer, summary, key_buffer=None, *, check_stop=None):
    result = {'status': 'not_attempted', 'attempted': False, 'http_status': None,
              'content_type': None, 'content_length': None, 'exactly_16_bytes': None}
    if (summary['playlist_type'] != 'media' or summary['key_count'] != 1
            or summary['session_key_count'] or summary['methods'] != ['AES-128']
            or summary['keyformats'] != ['identity'] or summary['unknown_tag_count']
            or summary['key_uri_hosts'] != [KEY_HOST] or summary['key_uri_schemes'] != ['https']):
        result['reason'] = 'unsupported_key_declaration'
        return result
    try:
        line = next(line for line in body.decode('utf-8').splitlines() if line.startswith('#EXT-X-KEY:'))
        attrs = attributes(line.partition(':')[2])
        if (set(attrs) - {'METHOD', 'URI', 'IV', 'KEYFORMAT', 'KEYFORMATVERSIONS'}
                or attrs.get('KEYFORMATVERSIONS', '1') != '1'):
            result['reason'] = 'unsupported_key_declaration'
            return result
        url = urljoin(base, attrs['URI'])
        _url_parts(url, {KEY_HOST})
        with public_session('', {KEY_HOST}) as session:
            session.cookies.set_policy(NoCookies())
            result['attempted'] = True
            if check_stop:
                check_stop()
            with session.get(url, headers={'Referer': referer, 'Accept-Encoding': 'identity'},
                             stream=True, allow_redirects=False, timeout=8, verify=True) as response:
                result['http_status'] = response.status_code
                content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
                result['content_type'] = content_type if content_type in {
                    'application/octet-stream', 'application/json', 'text/plain'} else 'other'
                length = response.headers.get('Content-Length')
                if length is not None and length.isascii() and length.isdecimal() and len(length) <= 16:
                    value = int(length)
                    if value <= 2**53 - 1:
                        result['content_length'] = value
                if response.status_code in {401, 403}:
                    result['status'] = 'auth_required'
                elif 300 <= response.status_code < 400:
                    result['status'] = 'redirect_blocked'
                elif response.status_code != 200:
                    result['status'] = 'http_error'
                else:
                    size = 0
                    # One-byte chunks keep the total cap at 17 even across HTTP chunk boundaries.
                    chunks = iter(response.iter_content(chunk_size=1))
                    while True:
                        if check_stop:
                            check_stop()
                        chunk = next(chunks, None)
                        if chunk is None:
                            break
                        size += len(chunk)
                        if key_buffer is not None and size <= 16:
                            key_buffer.extend(chunk)
                        if size >= 17:
                            break
                    result.update(status='length_16_candidate' if size == 16 else 'non_16_length',
                                  exactly_16_bytes=size == 16)
    except Exception as exc:
        result.update(status='timeout' if type(exc).__name__ in {'Timeout', 'ReadTimeout', 'ConnectTimeout', 'TimeoutError'}
                      else 'request_failed', error_type=type(exc).__name__)
    if key_buffer is not None and result['exactly_16_bytes'] is not True:
        key_buffer.clear()
    return result


def first_segment(body, base, summary):
    plain = (summary['key_count'] == 0 and not summary['methods'] and not summary['keyformats']
             and not summary['key_uri_hosts'] and not summary['key_uri_schemes'])
    if (summary['playlist_type'] != 'media' or not summary['endlist']
            or summary['session_key_count'] or summary['unknown_tag_count']
            or not plain and (summary['key_count'] != 1 or summary['methods'] != ['AES-128']
                or summary['keyformats'] != ['identity'] or summary['key_uri_hosts'] != [KEY_HOST]
                or summary['key_uri_schemes'] != ['https'])):
        raise ProbeError('unsupported_segment_manifest')
    lines = body.decode('utf-8').splitlines()
    allowed = {'EXTM3U', 'EXTINF', 'EXT-X-KEY', 'EXT-X-VERSION', 'EXT-X-TARGETDURATION',
               'EXT-X-MEDIA-SEQUENCE', 'EXT-X-ENDLIST', 'EXT-X-PLAYLIST-TYPE',
               'EXT-X-DISCONTINUITY', 'EXT-X-DISCONTINUITY-SEQUENCE',
               'EXT-X-PROGRAM-DATE-TIME', 'EXT-X-INDEPENDENT-SEGMENTS'}
    if any(line.startswith('#EXT') and line[1:].partition(':')[0] not in allowed for line in lines):
        raise ProbeError('unsupported_segment_manifest')
    first = next(i for i, line in enumerate(lines) if line and not line.startswith('#'))
    keys = [i for i, line in enumerate(lines) if line.startswith('#EXT-X-KEY:')]
    if (plain and keys) or (not plain and (len(keys) != 1 or keys[0] >= first)):
        raise ProbeError('key_not_before_first_segment')
    attrs = {} if plain else attributes(lines[keys[0]].partition(':')[2])
    if (set(attrs) - {'METHOD', 'URI', 'IV', 'KEYFORMAT', 'KEYFORMATVERSIONS'}
            or attrs.get('KEYFORMATVERSIONS', '1') != '1'):
        raise ProbeError('unsupported_segment_manifest')
    sequences = [(i, line.partition(':')[2]) for i, line in enumerate(lines)
                 if line.partition(':')[0] == '#EXT-X-MEDIA-SEQUENCE']
    if (len(sequences) > 1 or sequences and (sequences[0][0] >= first
            or not re.fullmatch(r'[0-9]{1,20}', sequences[0][1]))):
        raise ProbeError('invalid_media_sequence')
    sequence = int(sequences[0][1]) if sequences else 0
    if sequence >= 2**64:
        raise ProbeError('invalid_media_sequence')
    if 'IV' in attrs:
        if not re.fullmatch(r'0[xX][0-9A-Fa-f]{1,32}', attrs['IV']):
            raise ProbeError('invalid_segment_iv')
        iv = int(attrs['IV'], 16)
    else:
        iv = sequence
    url = urljoin(base, lines[first])
    parts = _url_parts(url, {MEDIA_HOST})
    if not parts.path.lower().endswith('.ts') or parts.fragment:
        raise ProbeError('unsupported_segment_url')
    # None identifies only the observed no-KEY form, not METHOD=NONE or mixed protection.
    return url, None if plain else iv.to_bytes(16, 'big')


def reject_media_io(*args):
    raise ProbeError('external_media_reference')


def check_segment(target, key_buffer, referer):
    result = {'status': 'not_attempted', 'attempted': False, 'http_status': None, 'download_bytes': 0}
    phase = 'download'
    try:
        from Cryptodome.Cipher import AES
        from Cryptodome.Util.Padding import unpad
        import av
        url, iv = target
        _url_parts(url, {MEDIA_HOST})
        if (iv is None and key_buffer) or (iv is not None and (len(key_buffer) != 16 or len(iv) != 16)):
            raise ProbeError('key_or_iv_not_verified')
        with public_session('', {MEDIA_HOST}) as session:
            session.cookies.set_policy(NoCookies())
            result['attempted'] = True
            with session.get(url, headers={'Referer': referer, 'Accept-Encoding': 'identity'},
                             stream=True, allow_redirects=False, timeout=8, verify=True) as response:
                result['http_status'] = response.status_code
                if response.status_code in {401, 403}:
                    raise ProbeError('auth_required')
                if 300 <= response.status_code < 400:
                    raise ProbeError('redirect_blocked')
                if response.status_code != 200:
                    raise ProbeError('http_error')
                ciphertext = bytearray()
                while len(ciphertext) < MAX_SEGMENT:
                    chunk = response.raw.read(min(65536, MAX_SEGMENT - len(ciphertext)), decode_content=True)
                    if not chunk:
                        break
                    ciphertext.extend(chunk)
                    result['download_bytes'] = len(ciphertext)
                # shortcut: an exact-limit segment is rejected; increase only after measuring real need.
                if len(ciphertext) >= MAX_SEGMENT:
                    raise ProbeError('segment_size_limit')
        if not ciphertext or iv is not None and len(ciphertext) % AES.block_size:
            raise ProbeError('invalid_ciphertext_length')
        plaintext = ciphertext
        if iv is not None:
            phase = 'decrypt'
            plaintext = unpad(AES.new(bytes(key_buffer), AES.MODE_CBC, iv).decrypt(ciphertext), AES.block_size)
        phase = 'decode'
        frames, samples, duration, rates = 0, 0, 0.0, set()
        with av.open(io.BytesIO(plaintext), mode='r', format='mpegts',
                     options={'protocol_whitelist': 'file'}, io_open=reject_media_io) as media:
            if not media.streams.audio:
                raise ProbeError('no_audio_stream')
            for frame in media.decode(audio=0):
                if getattr(frame, 'is_corrupt', False):
                    raise ProbeError('corrupt_audio_frame')
                if frame.samples <= 0 or frame.sample_rate <= 0:
                    raise ProbeError('invalid_audio_frame')
                frames += 1
                samples += frame.samples
                duration += frame.samples / frame.sample_rate
                rates.add(frame.sample_rate)
        if not frames or not samples or not math.isfinite(duration):
            raise ProbeError('no_decoded_audio')
        result.update(status='first_segment_audio_decoded', audio_frames=frames, audio_samples=samples,
                      audio_duration_seconds=duration, sample_rates_hz=sorted(rates))
    except Exception as exc:
        status = str(exc) if type(exc) is ProbeError else {
            'download': 'segment_request_failed', 'decrypt': 'padding_or_decryption_failed',
            'decode': 'audio_decode_failed'}[phase]
        result.update(status=status, error_type=type(exc).__name__)
    return result


def probe(url, referer, key_shape=False, checkpoint=None, segment_check=False, on_manifest=None, *, check_stop=None):
    report = {'status': 'blocked', 'x1_passed': False, 'http_status': None}
    try:
        current = manifest_url(url)
        parts = _url_parts(referer)
        if (not re.fullmatch(r'[a-z0-9]+\.h5\.xiaoeknow\.com', parts.hostname)
                or not re.fullmatch(r'/v4/course/alive/l_[A-Za-z0-9_-]+', parts.path)
                or parts.query or parts.fragment):
            raise ProbeError('invalid_referer')
        with public_session('', {MEDIA_HOST}) as session:
            session.cookies.set_policy(NoCookies())
            for redirects in range(3):
                if check_stop:
                    check_stop()
                with session.get(current, headers={'Referer': referer}, stream=True,
                                 allow_redirects=False, timeout=8, verify=True) as response:
                    report['http_status'] = response.status_code
                    if response.status_code in {301, 302, 303, 307, 308}:
                        if redirects == 2:
                            raise ProbeError('redirect_limit')
                        location = response.headers.get('Location')
                        if not location:
                            raise ProbeError('invalid_redirect')
                        current = manifest_url(urljoin(current, location))
                        continue
                    if response.status_code != 200:
                        raise ProbeError('http_error')
                    length = response.headers.get('Content-Length')
                    if length and (not length.isdecimal() or int(length) > MAX_MANIFEST):
                        raise ProbeError('manifest_too_large')
                    body = bytearray()
                    chunks = iter(response.iter_content(16384))
                    while True:
                        if check_stop:
                            check_stop()
                        chunk = next(chunks, None)
                        if chunk is None:
                            break
                        if len(body) + len(chunk) > MAX_MANIFEST:
                            raise ProbeError('manifest_too_large')
                        body.extend(chunk)
                    report['manifest_sha256'] = hashlib.sha256(body).hexdigest()
                    report['summary'] = summarize(bytes(body), current)
                    report['status'] = 'observed'
                    with contextlib.suppress(ValueError):
                        report['manifest_identity_sha256'] = manifest_identity(bytes(body), current, report['summary'])
                    if on_manifest:
                        on_manifest(bytes(body), current, report)
                        return report
                    if key_shape or segment_check:
                        target, key_buffer = None, bytearray() if segment_check else None
                        if segment_check:
                            try:
                                target = first_segment(bytes(body), current, report['summary'])
                            except Exception as exc:
                                report['segment_check'] = {'status': 'not_attempted', 'attempted': False,
                                    'reason': str(exc) if type(exc) is ProbeError else 'unsupported_segment_manifest'}
                                return report
                        report['key_shape'] = {'status': 'not_completed', 'attempted': None, 'exactly_16_bytes': None}
                        if checkpoint:
                            checkpoint(report)
                        try:
                            if segment_check and target[1] is None:
                                report['key_shape'] = {'status': 'not_required', 'attempted': False, 'exactly_16_bytes': None}
                            else:
                                report['key_shape'] = check_key_shape(bytes(body), current, referer, report['summary'], key_buffer)
                            if segment_check:
                                report['segment_check'] = {'status': 'not_attempted', 'attempted': False, 'reason': 'key_not_verified'}
                                if target[1] is None or report['key_shape']['exactly_16_bytes'] is True:
                                    report['segment_check'] = {'status': 'not_completed', 'attempted': None}
                                    if checkpoint:
                                        checkpoint(report)
                                    report['segment_check'] = check_segment(target, key_buffer, referer)
                        finally:
                            if key_buffer is not None:
                                key_buffer[:] = bytes(len(key_buffer))
                                key_buffer.clear()
                    return report
    except Exception as exc:
        report['error_category'] = str(exc) if type(exc) is ProbeError else 'diagnostic_error'
        report['error_type'] = type(exc).__name__
    return report


def checked_duration(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400:
        raise ProbeError('invalid_expected_duration')
    return float(value)


def full_segments(body, base, summary, expected_duration):
    expected_duration = checked_duration(expected_duration)
    _, first_iv = first_segment(body, base, summary)
    if not 0 < summary['segment_count'] <= MAX_FULL_SEGMENTS:
        raise ProbeError('segment_count_limit')
    tolerance = min(expected_duration * 0.1, max(1.0, min(2.0, expected_duration * 0.02)))
    if abs(summary['extinf_duration_seconds'] - expected_duration) > tolerance:
        raise ProbeError('manifest_duration_mismatch')
    lines = body.decode('utf-8').splitlines()
    if any(line.partition(':')[0] in {'#EXT-X-DISCONTINUITY', '#EXT-X-DISCONTINUITY-SEQUENCE'} for line in lines):
        raise ProbeError('unsupported_discontinuity')
    key_line = next((line for line in lines if line.startswith('#EXT-X-KEY:')), '')
    explicit_iv = first_iv is not None and 'IV' in attributes(key_line.partition(':')[2])
    sequence = next((int(line.partition(':')[2]) for line in lines if line.startswith('#EXT-X-MEDIA-SEQUENCE:')), 0)
    if sequence + summary['segment_count'] - 1 >= 2**64:
        raise ProbeError('media_sequence_overflow')
    targets = []
    for line in lines:
        if not line or line.startswith('#'):
            continue
        url = urljoin(base, line)
        parts = _url_parts(url, {MEDIA_HOST})
        if not parts.path.lower().endswith('.ts') or parts.fragment:
            raise ProbeError('unsupported_segment_url')
        iv = first_iv if first_iv is None or explicit_iv else (sequence + len(targets)).to_bytes(16, 'big')
        targets.append((url, iv))
    if len(targets) != summary['segment_count']:
        raise ProbeError('segment_count_mismatch')
    return targets


def manifest_identity(body, base, summary):
    if summary['methods'] != ['AES-128']:
        raise ProbeError('unsupported_segment_manifest')
    targets = iter(full_segments(body, base, summary, summary['extinf_duration_seconds']))
    identity = hashlib.sha256(b'xiaoetong-manifest-aes128-ts-v1\0')
    for raw in body.decode('utf-8').splitlines(keepends=True):
        line = raw.rstrip('\r\n')
        if line and not line.startswith('#'):
            uri = next(targets)[0].partition('?')[0]
            _, query_separator, query = line.partition('?')
            # Only these four signature fields were observed changing between accepted replay sessions.
            fields = ([part for part in query.split('&') if part.partition('=')[0] not in {'sign', 't', 'time', 'us'}]
                      if query_separator else [])
            raw = uri + ('?' + '&'.join(fields) if fields else '') + raw[len(line):]
        identity.update(raw.encode('utf-8'))
    return identity.hexdigest()


class _Cancelled(BaseException):
    def __init__(self, error):
        self.error = error


def download(url, referer, duration, path, *, check_stop, on_progress=None):
    """Write a new TS only; the caller supplies process limits and publishes its cache."""
    from Cryptodome.Cipher import AES
    from Cryptodome.Util.Padding import unpad

    duration = checked_duration(duration)
    path = Path(path)
    if path.exists() or path.is_symlink() or path.suffix.lower() != '.ts':
        raise ProbeError('invalid_media_output')
    if not callable(check_stop) or on_progress is not None and not callable(on_progress):
        raise ProbeError('invalid_media_callback')
    started = time.monotonic()
    key_buffer = bytearray()
    statistics = {'total_segments': 0, 'completed_segments': 0, 'download_bytes': 0}
    created, completed = False, False

    def check():
        try:
            check_stop()
        except Exception as exc:
            # The diagnostic helpers sanitize Exceptions; cancellation must keep its original type.
            raise _Cancelled(exc) from None
        if time.monotonic() - started >= FULL_SECONDS:
            raise ProbeError('full_media_timeout')

    def consume(body, base, manifest_report):
        nonlocal created, completed
        check()
        targets = full_segments(body, base, manifest_report['summary'], duration)
        statistics.update(total_segments=len(targets), manifest_sha256=manifest_report['manifest_sha256'])
        if 'manifest_identity_sha256' in manifest_report:
            statistics['manifest_identity_sha256'] = manifest_report['manifest_identity_sha256']
        check()
        if targets[0][1] is not None:
            shape = check_key_shape(body, base, referer, manifest_report['summary'], key_buffer, check_stop=check)
            if shape['exactly_16_bytes'] is not True or len(key_buffer) != 16:
                raise ProbeError('key_not_verified')
        check()
        with path.open('xb', buffering=0) as output:
            created = True
            with public_session('', {MEDIA_HOST}) as session:
                session.cookies.set_policy(NoCookies())
                for segment_url, iv in targets:
                    check()
                    with session.get(segment_url, headers={'Referer': referer, 'Accept-Encoding': 'identity'},
                                     stream=True, allow_redirects=False, timeout=8, verify=True) as response:
                        if response.status_code != 200:
                            raise ProbeError('segment_http_error')
                        ciphertext = bytearray()
                        while len(ciphertext) < MAX_SEGMENT and statistics['download_bytes'] < FULL_TOTAL_BYTES:
                            check()
                            amount = min(65536, MAX_SEGMENT - len(ciphertext), FULL_TOTAL_BYTES - statistics['download_bytes'])
                            chunk = response.raw.read(amount, decode_content=True)
                            if not chunk:
                                break
                            ciphertext.extend(chunk)
                            statistics['download_bytes'] += len(chunk)
                        # shortcut: exact byte-budget boundaries are rejected without reading beyond the limit.
                        if len(ciphertext) >= MAX_SEGMENT or statistics['download_bytes'] >= FULL_TOTAL_BYTES:
                            raise ProbeError('media_size_limit')
                    if not ciphertext or iv is not None and len(ciphertext) % AES.block_size:
                        raise ProbeError('invalid_ciphertext_length')
                    check()
                    plaintext = ciphertext
                    if iv is not None:
                        try:
                            plaintext = unpad(AES.new(bytes(key_buffer), AES.MODE_CBC, iv).decrypt(ciphertext), AES.block_size)
                        except ValueError:
                            raise ProbeError('padding_or_decryption_failed') from None
                    if output.write(plaintext) != len(plaintext):
                        raise ProbeError('partial_write_failed')
                    statistics['completed_segments'] += 1
                    if on_progress:
                        on_progress({name: statistics[name] for name in ('total_segments', 'completed_segments', 'download_bytes')})
        check()
        if not _valid_audio(path, duration):
            raise ProbeError('full_audio_validation_failed')
        check()
        completed = True

    try:
        check()
        result = probe(url, referer, on_manifest=consume, check_stop=check)
        if result.get('error_category') or result.get('status') != 'observed' or not completed:
            raise ProbeError(result.get('error_category', 'full_media_incomplete'))
        return statistics
    except _Cancelled as exc:
        raise exc.error from None
    finally:
        key_buffer[:] = bytes(len(key_buffer))
        key_buffer.clear()
        if created and not completed:
            path.unlink(missing_ok=True)
