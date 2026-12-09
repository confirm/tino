'''MCP (Model Context Protocol) server exposing TINO as tools for AI agents.

The server is mounted into the main FastAPI app as a Streamable HTTP ASGI
sub-application at ``/mcp``. It reuses TINO's existing services and enforces the
same per-bucket role model as the REST API.

Authentication follows the MCP OAuth 2.0 specification: TINO acts as a *Resource
Server* and delegates authentication to the configured OIDC provider (it still
enforces its own per-bucket authorization). MCP clients
identify themselves to that provider with a `Client ID Metadata Document
<https://datatracker.ietf.org/doc/draft-ietf-oauth-client-id-metadata-document/>`_
(CIMD) — their ``client_id`` is an HTTPS URL the provider dereferences, so there is
no Dynamic Client Registration — obtain an access token, and present it to TINO as a
Bearer token. TINO validates the token against the provider's JWKS and runs each
tool as that user, with their real group memberships driving bucket access.
'''

import binascii
import logging
from base64 import b64decode, b64encode
from contextvars import ContextVar
from urllib.parse import urlparse

import anyio
import httpx
import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import BlobResourceContents, EmbeddedResource, ToolAnnotations

from .. import config
from ..auth import ROLE_HIERARCHY, resolve_role
from ..dependencies import get_bucket_service, get_collab_manager, get_compiler_service, \
    get_file_service, get_git_service, get_notifier, get_search_service
from ..models import FileEdit, User
from ..services.edit import apply_edits
from .instructions import server_instructions

logger = logging.getLogger(__name__)

#: The authenticated user for the in-flight MCP request.
_current_user: ContextVar[User | None] = ContextVar('mcp_user', default=None)

_INSTRUCTIONS = server_instructions()

#: Search queries shorter than this are ignored (the tool returns an empty list).
MCP_MIN_QUERY_LEN = 2

#: Maximum number of file results the ``search`` tool returns across all buckets.
MCP_MAX_RESULTS = 50

#: Maximum decoded size (bytes) of a file written via ``write_binary_file``.
MCP_MAX_BINARY_BYTES = 1_000_000

#: Maximum size (bytes) of a PDF returned via ``export_pdf``.
MCP_MAX_PDF_BYTES = 10_000_000


# ── Authentication (OAuth Resource Server) ──


class OIDCTokenVerifier(TokenVerifier):  # pylint: disable=too-few-public-methods
    '''Validate provider-issued JWT access tokens against the OIDC JWKS.

    On success the token's claims are turned into a :class:`~tino.models.User`
    (username + groups) and bound to the request context for the tools to use.

    When ``audience`` is set, the token's ``aud`` claim must contain it (i.e. the
    MCP resource URL), otherwise the token is rejected.
    '''

    def __init__(self, discovery_url: str, groups_claim: str, audience: str | None = None) -> None:
        self._discovery_url = discovery_url
        self._groups_claim = groups_claim
        self._audience = audience
        self._issuer: str | None = None
        self._jwks_client: jwt.PyJWKClient | None = None
        self._lock = anyio.Lock()
        logger.debug(
            'OIDCTokenVerifier configured: discovery=%s, groups_claim=%s, audience=%s',
            discovery_url, groups_claim, audience,
        )

    async def _ensure_metadata(self) -> None:
        '''Lazily fetch the issuer and JWKS URI from the discovery document.'''
        if self._jwks_client is not None:
            return
        async with self._lock:
            if self._jwks_client is not None:
                return
            logger.debug('Fetching OIDC discovery from %s', self._discovery_url)
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(self._discovery_url, timeout=10)
                    resp.raise_for_status()
                    meta = resp.json()
            except httpx.HTTPStatusError as exc:
                logger.error(
                    'OIDC discovery failed: url=%s, status=%d',
                    self._discovery_url, exc.response.status_code,
                )
                raise
            except httpx.HTTPError as exc:
                logger.error(
                    'OIDC discovery network error: url=%s, error=%s',
                    self._discovery_url, exc,
                )
                raise
            self._issuer = meta['issuer']
            self._jwks_client = jwt.PyJWKClient(meta['jwks_uri'])
            logger.info(
                'OIDC metadata loaded: issuer=%s, jwks_uri=%s',
                self._issuer, meta['jwks_uri'],
            )

    @staticmethod
    def _safe_claims(token: str) -> dict:
        '''Decode the JWT payload without verification for diagnostic logging.'''
        try:
            return jwt.decode(token, options={
                'verify_signature': False,
                'verify_exp': False,
                'verify_iss': False,
                'verify_aud': False,
            })
        except Exception:  # pylint: disable=broad-exception-caught
            return {}

    async def verify_token(self, token: str) -> AccessToken | None:  # pylint: disable=too-many-return-statements
        '''Validate the JWT and bind the resolved user to the request context.'''
        logger.debug('Verifying MCP bearer token (%d chars)', len(token))
        try:
            await self._ensure_metadata()
            signing_key = await anyio.to_thread.run_sync(
                self._jwks_client.get_signing_key_from_jwt, token,
            )
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=['RS256'],
                issuer=self._issuer,
                # Signature, issuer and expiry are always validated, the audience
                # only when configured: providers issue CIMD-flow tokens without
                # ``aud`` unless RFC 8707 resource indicators stamp the requested
                # resource into it (e.g. Keycloak's experimental
                # ``resource-indicators`` feature). Without it, a token issued to
                # another client in the same realm is accepted here and
                # constrained only by per-bucket authorization. See ADR-10.
                audience=self._audience,
                options={'verify_aud': self._audience is not None},
            )
        except jwt.ExpiredSignatureError as exc:
            unverified = self._safe_claims(token)
            logger.warning(
                'MCP token rejected (expired): %s (iss=%s, exp=%s, azp=%s)',
                exc, unverified.get('iss'), unverified.get('exp'),
                unverified.get('azp'),
            )
            return None
        except jwt.InvalidIssuerError as exc:
            unverified = self._safe_claims(token)
            logger.warning(
                'MCP token rejected (issuer mismatch, expected=%s): %s'
                ' (iss=%s, exp=%s, azp=%s)',
                self._issuer, exc, unverified.get('iss'),
                unverified.get('exp'), unverified.get('azp'),
            )
            return None
        except (jwt.InvalidAudienceError, jwt.MissingRequiredClaimError) as exc:
            # MissingRequiredClaimError is raised for a token without ``aud``.
            unverified = self._safe_claims(token)
            logger.warning(
                'MCP token rejected (audience mismatch, expected=%s): %s'
                ' (aud=%r, azp=%s). Enable RFC 8707 resource indicators on the'
                ' OIDC provider, or set TINO_MCP_AUDIENCE_ENABLED=false',
                self._audience, exc, unverified.get('aud'), unverified.get('azp'),
            )
            return None
        except jwt.InvalidSignatureError as exc:
            unverified = self._safe_claims(token)
            logger.warning(
                'MCP token rejected (bad signature): %s (iss=%s, exp=%s, azp=%s)',
                exc, unverified.get('iss'), unverified.get('exp'),
                unverified.get('azp'),
            )
            return None
        except jwt.DecodeError as exc:
            logger.warning('MCP token rejected (malformed JWT): %s', exc)
            return None
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # Network errors, JWKS fetch failures, or anything else.
            is_network = isinstance(exc, (httpx.HTTPError, OSError))
            reason = 'network/JWKS' if is_network else type(exc).__name__
            logger.warning('MCP token rejected (%s): %s', reason, exc)
            return None

        user = User(
            username=claims.get('preferred_username', claims.get('sub', '')),
            email=claims.get('email', ''),
            groups=claims.get(self._groups_claim) or [],
        )
        _current_user.set(user)
        logger.info('MCP authenticated user: %s', user.username)
        # ``aud``/``azp``/``client_id`` are logged for auth diagnostics. CIMD tokens
        # carry no ``aud`` without resource indicators (see the audience note above);
        # ``azp`` holds the client's CIMD URL. ``aud`` uses %r as it may be a string or list.
        logger.debug(
            'MCP token details: user=%s, email=%s, groups=%s, iss=%s, exp=%s, '
            'aud=%r, azp=%s, client_id=%s',
            user.username, user.email, user.groups,
            claims.get('iss'), claims.get('exp'),
            claims.get('aud'), claims.get('azp'), claims.get('client_id'),
        )

        return AccessToken(
            token=token,
            client_id=claims.get('azp') or claims.get('client_id', ''),
            scopes=claims.get('scope', '').split(),
            expires_at=claims.get('exp'),
        )


def _noauth_user() -> User:
    '''Build the implicit admin user used when ``TINO_AUTH_DISABLED`` is set.'''
    return User(username='tino', email='tino@localhost', groups=list(config.TINO_ADMIN_GROUPS))


class _DevAdminMiddleware:  # pylint: disable=too-few-public-methods
    '''Inject an implicit admin user when ``TINO_AUTH_DISABLED`` is set (dev only).'''

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        user = _noauth_user()
        logger.debug('DevAdminMiddleware injecting implicit admin: %s', user.username)
        token = _current_user.set(user)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user.reset(token)


def _build_auth_kwargs() -> dict:
    '''Return the MCPServer auth kwargs, or an empty dict when auth is disabled.'''
    if config.TINO_AUTH_DISABLED:
        logger.info('MCP auth disabled (TINO_AUTH_DISABLED)')
        return {}
    if not (config.TINO_OIDC_ISSUER_URL and config.TINO_BASE_URL):
        logger.warning('MCP auth not configured (missing OIDC_ISSUER_URL or BASE_URL)')
        return {}
    issuer = config.TINO_OIDC_ISSUER_URL
    resource_url = f'{config.TINO_BASE_URL}/mcp'
    audience = resource_url if config.TINO_MCP_AUDIENCE_ENABLED else None
    logger.info('MCP auth: issuer=%s, resource=%s, audience=%s', issuer, resource_url, audience)
    return {
        'token_verifier': OIDCTokenVerifier(
            config.TINO_OIDC_DISCOVERY_URL, config.TINO_OIDC_GROUPS_CLAIM, audience,
        ),
        'auth': AuthSettings(
            issuer_url=issuer,
            resource_server_url=resource_url,
            # The audience is checked by OIDCTokenVerifier (TINO_MCP_AUDIENCE_ENABLED),
            # which rejects foreign tokens before binding the user to the request.
            validate_token_resource=False,
            required_scopes=[],
        ),
    }


_auth_kwargs = _build_auth_kwargs()

# Allow the configured base URL host (plus localhost for dev).
_allowed_hosts = ['localhost:*', '127.0.0.1:*']
if config.TINO_BASE_URL:
    _allowed_hosts.append(urlparse(config.TINO_BASE_URL).netloc)
_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=_allowed_hosts,
)

# Transport options (stateless_http, json_response, path, transport security)
# moved from the constructor to streamable_http_app() in mcp SDK 2.x.
mcp = MCPServer(
    'TINO',
    instructions=_INSTRUCTIONS,
    **_auth_kwargs,
)
logger.info(
    'MCPServer instance created: stateless_http=True, auth_configured=%s',
    'token_verifier' in _auth_kwargs,
)


# ── Authorization helpers ──


def _require(slug: str, min_role: str) -> User:
    '''Resolve the current user and enforce *min_role* on *slug*.

    Returns the resolved ``User``. Raises ``PermissionError`` if the user lacks
    the role, or ``FileNotFoundError`` if the bucket does not exist.
    '''
    user = _current_user.get()
    if user is None:
        raise PermissionError('Not authenticated')

    bucket = get_bucket_service().get(slug)
    if bucket is None:
        raise FileNotFoundError(f'Bucket not found: {slug}')

    role = resolve_role(user, bucket.access, slug)
    if role is None or ROLE_HIERARCHY[role] < ROLE_HIERARCHY[min_role]:
        logger.warning(
            'MCP authorization denied: user=%s, bucket=%s, required=%s, actual=%s',
            user.username, slug, min_role, role,
        )
        raise PermissionError(f"'{min_role}' role required for bucket '{slug}'")

    logger.debug(
        'MCP authorization granted: user=%s, bucket=%s, role=%s',
        user.username, slug, role,
    )
    return user


# ── Tools ──

# Behaviour hints for MCP clients (e.g. to auto-approve reads and confirm writes).
# All tools act on TINO's own buckets only, hence ``open_world_hint=False``.

#: Tools that only read state and never modify a bucket.
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

#: Tools that modify a bucket only additively (nothing is overwritten or lost).
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

#: Tools that modify a bucket and may overwrite or remove existing content.
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


@mcp.tool(annotations=_READ_ONLY)
def list_buckets() -> list[dict]:
    '''List all buckets the current user can access, with their role on each.

    Buckets may include an ``instructions`` field with specific guidance for
    working with that bucket's content.  Always read and follow these
    instructions before making changes.
    '''
    user = _current_user.get()
    if user is None:
        raise PermissionError('Not authenticated')

    logger.debug('MCP list_buckets called by user=%s', user.username)
    results = []
    for bucket in get_bucket_service().list():
        role = resolve_role(user, bucket.access, bucket.slug)
        if role is not None:
            entry = {
                'slug': bucket.slug,
                'description': bucket.description,
                'role': role,
            }
            if bucket.name:
                entry['name'] = bucket.name
            if bucket.mcp_instructions:
                entry['instructions'] = bucket.mcp_instructions
            results.append(entry)
    logger.debug('MCP list_buckets returning %d buckets for user=%s', len(results), user.username)
    return results


@mcp.tool(annotations=_READ_ONLY)
def list_files(bucket: str) -> list[dict]:
    '''List all files and directories in a bucket.'''
    logger.debug('MCP list_files called: bucket=%s', bucket)
    _require(bucket, 'viewer')
    return [entry.model_dump() for entry in get_file_service().list(bucket)]


@mcp.tool(annotations=_READ_ONLY)
def search(query: str, bucket: str | None = None) -> list[dict]:
    '''Search file names and contents across the buckets you can access.

    Pass *bucket* to limit the search to a single bucket, or omit it to search
    every accessible bucket. Each result is a file with ``name_match`` and any
    matching content ``snippets`` (line number + text). Prefer this over listing
    every bucket and reading files one by one when locating a document.
    '''
    user = _current_user.get()
    if user is None:
        raise PermissionError('Not authenticated')

    needle = query.strip()
    if len(needle) < MCP_MIN_QUERY_LEN:
        return []

    if bucket is not None:
        _require(bucket, 'viewer')
        slugs = [bucket]
    else:
        slugs = [b.slug for b in get_bucket_service().list()
                 if resolve_role(user, b.access, b.slug) is not None]

    logger.debug('MCP search %r over %d bucket(s) (user: %s)',
                 needle, len(slugs), user.username)

    results: list[dict] = []
    for slug in slugs:
        remaining = MCP_MAX_RESULTS - len(results)
        if remaining <= 0:
            break
        hits = get_search_service().search_bucket(slug, needle, limit=remaining)
        results.extend(r.model_dump() for r in hits)

    return results


@mcp.tool(annotations=_READ_ONLY)
def read_file(bucket: str, path: str, offset: int | None = None,
              limit: int | None = None) -> str:
    '''Read the text content of a file in a bucket.

    Without *offset* and *limit* the whole file is returned as-is. For large
    files, pass *offset* (1-based first line) and/or *limit* (maximum number of
    lines), e.g. to read around a ``search`` hit. The selected lines are then
    prefixed with their line number and a tab; leave that prefix out when using
    the text as ``old_string`` in ``edit_file``.
    '''
    logger.debug('MCP read_file called: bucket=%s, path=%s, offset=%s, limit=%s',
                 bucket, path, offset, limit)
    _require(bucket, 'viewer')

    # If the file is open in the web UI, return the live collab-room content so
    # reads reflect unsaved edits rather than the (older) on-disk copy.
    content = get_collab_manager().get_content(bucket, path)

    if content is None:
        result = get_file_service().read(bucket, path)
        if result is None:
            raise FileNotFoundError(f'File not found: {bucket}/{path}')
        if result.get('binary'):
            raise ValueError(f'File is binary and cannot be read as text: {bucket}/{path}')
        content = result['content']

    if offset is None and limit is None:
        return content

    return _numbered_lines(content, 1 if offset is None else offset, limit)


def _numbered_lines(content: str, offset: int, limit: int | None) -> str:
    '''Return lines ``offset`` .. ``offset + limit - 1`` prefixed with their number.

    Lines are split like the search tool does, so its line numbers match.
    '''
    if offset < 1:
        raise ValueError('offset must be 1 or greater')
    if limit is not None and limit < 1:
        raise ValueError('limit must be 1 or greater')

    lines = content.splitlines()
    if offset > len(lines):
        raise ValueError(f'offset {offset} is past the end of the file ({len(lines)} lines)')

    end = len(lines) if limit is None else offset - 1 + limit
    return '\n'.join(
        f'{number:>6}\t{line}'
        for number, line in enumerate(lines[offset - 1:end], start=offset)
    )


@mcp.tool(annotations=_DESTRUCTIVE)
async def write_file(bucket: str, path: str, content: str) -> dict:
    '''Create or overwrite a text file in a bucket. Requires the editor role.'''
    user = _require(bucket, 'editor')
    modified = get_file_service().write(bucket, path, content)

    if modified is None:
        raise ValueError(f'Invalid path: {path}')

    # Push the new content into any open collab room so connected web-UI clients
    # see it, and the room's eventual flush doesn't overwrite this write.
    await get_collab_manager().reload_rooms(bucket, [path])
    logger.info('MCP wrote %s/%s (user: %s)', bucket, path, user.username)
    await get_notifier().notify(bucket)
    return {'path': path, 'modified': modified}


@mcp.tool(annotations=_DESTRUCTIVE)
async def edit_file(bucket: str, path: str, edits: list[FileEdit]) -> dict:
    '''Change part of an existing text file by exact string replacement. Requires the editor role.

    Prefer this over ``write_file`` for changes to existing files: only the
    changed snippets are sent. Each edit replaces ``old_string`` with
    ``new_string``. ``old_string`` must match the file exactly (including
    whitespace and indentation) and occur exactly once, unless ``replace_all``
    is set; include enough surrounding lines to make it unique.

    Edits apply in order, each to the result of the previous one, and
    atomically: if any edit fails, the file is left unchanged. If the file is
    open in the web editor, the edits are merged into the live document, so
    collaborators' unsaved changes are kept.
    '''
    user = _require(bucket, 'editor')

    if not edits:
        raise ValueError('No edits given')

    applied = []

    def transform(text):
        new_text, splices = apply_edits(text, edits)
        applied.extend(splices)
        return new_text, splices

    modified = await get_collab_manager().edit_file(bucket, path, transform)

    logger.info('MCP edited %s/%s: %d replacement(s) (user: %s)',
                bucket, path, len(applied), user.username)
    await get_notifier().notify(bucket)
    return {'path': path, 'modified': modified, 'replacements': len(applied)}


def _decode_base64(content: str) -> bytes:
    '''Strictly decode base64, tolerating line breaks and a ``data:`` URL prefix.

    Raises ``ValueError`` for invalid base64 or content over
    :data:`MCP_MAX_BINARY_BYTES`. A grossly oversized payload is rejected from
    its encoded length before decoding; the exact limit is checked afterwards.
    '''
    if content.startswith('data:') and ';base64,' in content:
        content = content.split(';base64,', 1)[1]

    content = ''.join(content.split())
    too_large = ValueError(f'File too large (max. {MCP_MAX_BINARY_BYTES} bytes)')

    # Each 4 base64 chars hold 3 bytes; padding makes this an upper bound.
    if len(content) // 4 * 3 > MCP_MAX_BINARY_BYTES + 2:
        raise too_large

    try:
        data = b64decode(content, validate=True)
    except binascii.Error as exc:
        raise ValueError(f'content_base64 is not valid base64: {exc}') from exc

    if len(data) > MCP_MAX_BINARY_BYTES:
        raise too_large

    return data


@mcp.tool(annotations=_DESTRUCTIVE)
async def write_binary_file(bucket: str, path: str, content_base64: str) -> dict:
    '''Create or overwrite a binary file (e.g. an image) from base64. Requires the editor role.

    Only suited to small files: the content is limited to 1 MB after decoding.
    Line breaks in the base64 and a ``data:...;base64,`` prefix are accepted.
    For text files (including SVG) use ``write_file`` instead.
    '''
    user = _require(bucket, 'editor')
    data = _decode_base64(content_base64)

    # Evict any open collab room (without flushing), so a pending flush can't
    # overwrite the binary content with a stale text buffer.
    async with get_collab_manager().lock_path(bucket, path):
        if not get_file_service().upload(bucket, path, data):
            raise ValueError(f'Invalid path: {path}')

    logger.info('MCP wrote binary %s/%s (%d bytes) (user: %s)',
                bucket, path, len(data), user.username)
    await get_notifier().notify(bucket)
    return {'path': path, 'size': len(data)}


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_file(bucket: str, path: str) -> dict:
    '''Delete a file from a bucket. Requires the editor role.'''
    user = _require(bucket, 'editor')

    # Evict any open collab room (without flushing) around the delete, so a
    # pending flush can't re-create the file the tool just removed.
    async with get_collab_manager().lock_path(bucket, path):
        if not get_file_service().delete(bucket, path):
            raise FileNotFoundError(f'File not found: {bucket}/{path}')

    logger.info('MCP deleted %s/%s (user: %s)', bucket, path, user.username)
    await get_notifier().notify(bucket)
    return {'deleted': path}


@mcp.tool(annotations=_DESTRUCTIVE)
async def rename_file(bucket: str, old_path: str, new_path: str) -> dict:
    '''Rename or move a file within a bucket. Requires the editor role.

    Fails if the source is missing, the destination already exists, or the path
    is invalid.
    '''
    user = _require(bucket, 'editor')

    # Flush & evict any open collab room for the source, so collaborators'
    # unsaved edits move along and a later flush can't re-create the old path.
    async with get_collab_manager().lock_path(bucket, old_path, flush=True):
        if not get_file_service().rename(bucket, old_path, new_path):
            raise ValueError(
                f'Invalid path or target exists: {old_path} -> {new_path}')

    logger.info('MCP renamed %s/%s -> %s (user: %s)',
                bucket, old_path, new_path, user.username)
    await get_notifier().notify(bucket)
    return {'old_path': old_path, 'new_path': new_path}


@mcp.tool(annotations=_WRITE)
async def create_dir(bucket: str, path: str) -> dict:
    '''Create an empty directory in a bucket. Requires the editor role.

    Fails if the directory already exists or the path is invalid.  Note that git
    does not track empty directories, so a created directory only persists once
    it contains a committed file.
    '''
    user = _require(bucket, 'editor')

    if not get_file_service().create_dir(bucket, path):
        raise ValueError(f'Directory already exists or invalid path: {path}')

    logger.info('MCP created dir %s/%s (user: %s)', bucket, path, user.username)
    await get_notifier().notify(bucket)
    return {'path': path}


@mcp.tool(annotations=_DESTRUCTIVE)
async def rename_dir(bucket: str, old_path: str, new_path: str) -> dict:
    '''Rename or move a directory and all its contents. Requires the editor role.'''
    user = _require(bucket, 'editor')

    # Flush & evict any open collab rooms under the directory before moving it.
    await get_collab_manager().evict_under(bucket, old_path, flush=True)
    affected = get_file_service().rename_dir(bucket, old_path, new_path)

    if affected is None:
        raise ValueError(
            f'Invalid path or target exists: {old_path} -> {new_path}')

    logger.info('MCP renamed dir %s/%s -> %s (user: %s)',
                bucket, old_path, new_path, user.username)
    await get_notifier().notify(bucket)
    return {'old_path': old_path, 'new_path': new_path, 'affected': affected}


@mcp.tool(annotations=_DESTRUCTIVE)
async def delete_dir(bucket: str, path: str) -> dict:
    '''Delete a directory and all its contents. Requires the editor role.'''
    user = _require(bucket, 'editor')

    # Evict any open collab rooms under the directory before deleting it.
    await get_collab_manager().evict_under(bucket, path)
    affected = get_file_service().delete_dir(bucket, path)

    if affected is None:
        raise FileNotFoundError(f'Directory not found: {bucket}/{path}')

    logger.info('MCP deleted dir %s/%s (%d files) (user: %s)',
                bucket, path, len(affected), user.username)
    await get_notifier().notify(bucket)
    return {'deleted': path, 'affected': affected}


@mcp.tool(annotations=_READ_ONLY)
def compile_typst(bucket: str, path: str) -> dict:
    '''Compile a Typst file to verify it is valid.

    Returns ``{"success": true, "pages": N}`` when compilation succeeds, or
    ``{"success": false, "error": "..."}`` with the compiler error otherwise.
    Use this after editing to check your work before committing.
    '''
    logger.debug('MCP compile_typst called: bucket=%s, path=%s', bucket, path)
    _require(bucket, 'viewer')

    try:
        pages = get_compiler_service().compile_svg(bucket, path)
        return {'success': True, 'pages': len(pages)}
    except FileNotFoundError as exc:
        raise FileNotFoundError(str(exc)) from exc
    except RuntimeError as exc:
        return {'success': False, 'error': str(exc)}


@mcp.tool(annotations=_READ_ONLY)
def export_pdf(bucket: str, path: str) -> EmbeddedResource:
    '''Compile a Typst file and return the PDF as an embedded resource.

    The PDF is returned base64-encoded (MIME type ``application/pdf``). Fails
    with the compiler error if compilation fails, or if the PDF exceeds
    :data:`MCP_MAX_PDF_BYTES`.
    '''
    logger.debug('MCP export_pdf called: bucket=%s, path=%s', bucket, path)
    user = _require(bucket, 'viewer')

    pdf_path = get_compiler_service().compile_pdf(bucket, path)
    try:
        data = pdf_path.read_bytes()
    finally:
        pdf_path.unlink(missing_ok=True)

    if len(data) > MCP_MAX_PDF_BYTES:
        raise ValueError(f'PDF is too large ({len(data)} bytes, max {MCP_MAX_PDF_BYTES})')

    name = path.rsplit('/', maxsplit=1)[-1].removesuffix('.typ') + '.pdf'
    logger.info('MCP exported PDF %s/%s (%d bytes) (user: %s)',
                bucket, path, len(data), user.username)
    return EmbeddedResource(type='resource', resource=BlobResourceContents(
        uri=f'tino://{bucket}/{name}',
        mime_type='application/pdf',
        blob=b64encode(data).decode(),
    ))


@mcp.tool(annotations=_READ_ONLY)
def git_status(bucket: str) -> list[dict]:
    '''Return the working-tree status (modified, untracked, deleted) of a bucket.'''
    logger.debug('MCP git_status called: bucket=%s', bucket)
    _require(bucket, 'viewer')
    return [s.model_dump() for s in get_git_service().status(bucket)]


@mcp.tool(annotations=_READ_ONLY)
def git_log(bucket: str, path: str | None = None, max_count: int = 20) -> list[dict]:
    '''Return commit history for a bucket, optionally filtered to a single file.'''
    logger.debug('MCP git_log called: bucket=%s, path=%s', bucket, path)
    _require(bucket, 'viewer')
    commits = get_git_service().log(bucket, path, max_count=max_count)
    return [c.model_dump() for c in commits]


async def commit(bucket: str, message: str, files: list[str] | None = None) -> dict:
    '''Commit changes in a bucket. Requires the committer role.

    If *files* is omitted, all changed files in the working tree are committed.
    '''
    user = _require(bucket, 'committer')

    if files is None:
        files = [s.path for s in get_git_service().status(bucket)]

    if not files:
        raise ValueError('Nothing to commit')

    result = get_git_service().commit(
        bucket, files, message, author=user.username, email=user.email,
    )
    logger.info('MCP committed %s: %r (user: %s)', bucket, message, user.username)
    await get_notifier().notify(bucket)
    return result.model_dump()


# Register the commit tool only when enabled, so deployments can offer a
# read/write-but-no-commit MCP surface (agents edit, humans commit).
if config.TINO_MCP_COMMIT_ENABLED:
    mcp.tool(annotations=_WRITE)(commit)


# Build the ASGI app once. In dev (auth disabled) an admin user is injected;
# otherwise the OAuth resource-server machinery enforces authentication.
_base_app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    # The handler sits at the sub-app root; the app mounts it under /mcp.
    streamable_http_path='/',
    transport_security=_transport_security,
)
if config.TINO_AUTH_DISABLED:
    mcp_asgi_app = _DevAdminMiddleware(_base_app)
    logger.info('MCP ASGI app built with DevAdminMiddleware (auth disabled)')
else:
    mcp_asgi_app = _base_app
    logger.info('MCP ASGI app built with OAuth token verification')
