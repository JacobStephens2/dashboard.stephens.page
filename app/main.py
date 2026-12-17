import asyncio
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Form, Query, Request, Depends, HTTPException, Body
from fastapi.exception_handlers import http_exception_handler as default_http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from .auth import (
    verify_password, issue_session_cookie, clear_session_cookie,
    is_authenticated, require_auth,
)
from . import passkey
from . import totp as totp_mod
from .config import CACHE_TTL_SECONDS, PASSKEY_ORIGINS, TOOLS_FEED_TOKEN
from .data import creighton, macros, dailydozen, exodus, artifact, event as event_app, skylar, clowder
from . import uptime, system, newsletter as nl, blog as blog_mod, gpt_image as gpt_image_mod, llm_spend as llm_spend_mod, jsnet as jsnet_mod

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / 'app' / 'templates'))

ADAPTERS = [creighton, macros, dailydozen, exodus, artifact, event_app, skylar, clowder]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await uptime.init_db()
    task = asyncio.create_task(uptime.loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title='Stephens.page Dashboard', lifespan=lifespan)
app.mount('/static', StaticFiles(directory=str(BASE_DIR / 'static')), name='static')


# --- Small in-memory cache (per-section) --------------------------------------

_cache: dict[str, tuple[float, object]] = {}

async def cached(key: str, coro_factory):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL_SECONDS:
        return hit[1]
    value = await coro_factory()
    _cache[key] = (now, value)
    return value


async def gather_safely(fns):
    """Run coroutines in parallel; on error, swap in the exception so the UI
    can render a degraded row instead of failing the whole page."""
    return await asyncio.gather(*[fn() for fn in fns], return_exceptions=True)


# --- Filters ------------------------------------------------------------------

def humanbytes(n):
    if n is None:
        return '—'
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != 'B' else f"{int(n)} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def humanduration(seconds):
    if seconds is None:
        return '—'
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return ' '.join(parts)


def humandate(epoch):
    if not epoch:
        return '—'
    import datetime
    return datetime.datetime.fromtimestamp(int(epoch)).strftime('%Y-%m-%d %H:%M')


templates.env.filters['humanbytes'] = humanbytes
templates.env.filters['humanduration'] = humanduration
templates.env.filters['humandate'] = humandate


# --- Routes -------------------------------------------------------------------

def _safe_next(raw: str | None) -> str:
    """Same-origin relative redirect only (e.g. /muxboard/). Reject protocol-relative."""
    if not raw:
        return '/'
    raw = raw.strip()
    if not raw.startswith('/') or raw.startswith('//'):
        return '/'
    return raw


@app.get('/login', response_class=HTMLResponse)
async def login_form(request: Request, error: str | None = None, next: str | None = None):
    dest = _safe_next(next or request.query_params.get('next'))
    if is_authenticated(request):
        return RedirectResponse(dest, status_code=303)
    return templates.TemplateResponse(
        request, 'login.html', {
            'error': error,
            'totp_enabled': totp_mod.is_enabled(),
            'next': dest,
        })


@app.post('/login')
async def login_submit(
    request: Request,
    password: str = Form(...),
    code: str = Form(''),
    next: str = Form('/'),
):
    dest = _safe_next(next)
    if not verify_password(password):
        return RedirectResponse(f'/login?error=1&next={dest}', status_code=303)
    if totp_mod.is_enabled() and not totp_mod.verify(code):
        return RedirectResponse(f'/login?error=1&next={dest}', status_code=303)
    response = RedirectResponse(dest, status_code=303)
    issue_session_cookie(response)
    return response


@app.post('/logout')
async def logout():
    response = RedirectResponse('/login', status_code=303)
    clear_session_cookie(response)
    return response


# --- Passkeys (WebAuthn) ------------------------------------------------------

PK_CHAL_COOKIE = 'pk_chal'

def _passkey_origin(request: Request) -> str:
    origin = request.headers.get('origin')
    if origin not in PASSKEY_ORIGINS:
        raise HTTPException(status_code=400, detail='unrecognized origin')
    return origin

def _set_challenge_cookie(resp, tok: str):
    resp.set_cookie(PK_CHAL_COOKIE, tok, max_age=passkey.CHALLENGE_TTL,
                    httponly=True, secure=True, samesite='strict', path='/passkey')


@app.get('/passkey/available')
async def passkey_available():
    return {'available': passkey.has_credentials()}


@app.get('/passkey/auth/options')
async def passkey_auth_options():
    if not passkey.has_credentials():
        raise HTTPException(status_code=404, detail='no passkeys registered')
    opts_json, tok = passkey.authentication_options()
    resp = JSONResponse(content=json.loads(opts_json))
    _set_challenge_cookie(resp, tok)
    return resp


@app.post('/passkey/auth/verify')
async def passkey_auth_verify(request: Request, credential: dict = Body(...)):
    origin = _passkey_origin(request)
    tok = request.cookies.get(PK_CHAL_COOKIE)
    try:
        passkey.verify_authentication(credential, tok, origin)
    except Exception as e:
        logging.warning('passkey auth failed: %s', e)
        raise HTTPException(status_code=401, detail='passkey verification failed')
    resp = JSONResponse(content={'ok': True})
    resp.delete_cookie(PK_CHAL_COOKIE, path='/passkey')
    issue_session_cookie(resp)
    return resp


@app.get('/passkey', response_class=HTMLResponse)
async def passkey_manage(request: Request, _: None = Depends(require_auth)):
    return templates.TemplateResponse(request, 'passkeys.html',
                                      {'credentials': passkey.list_credentials()})


@app.get('/passkey/register/options')
async def passkey_register_options(request: Request, _: None = Depends(require_auth)):
    opts_json, tok = passkey.registration_options()
    resp = JSONResponse(content=json.loads(opts_json))
    _set_challenge_cookie(resp, tok)
    return resp


@app.post('/passkey/register/verify')
async def passkey_register_verify(request: Request, payload: dict = Body(...),
                                  _: None = Depends(require_auth)):
    origin = _passkey_origin(request)
    tok = request.cookies.get(PK_CHAL_COOKIE)
    try:
        passkey.verify_registration(payload.get('credential', {}), tok, origin,
                                    payload.get('name', 'passkey'))
    except Exception as e:
        logging.warning('passkey registration failed: %s', e)
        raise HTTPException(status_code=400, detail='passkey registration failed')
    resp = JSONResponse(content={'ok': True})
    resp.delete_cookie(PK_CHAL_COOKIE, path='/passkey')
    return resp


@app.post('/passkey/credentials/delete')
async def passkey_delete(request: Request, payload: dict = Body(...),
                         _: None = Depends(require_auth)):
    ok = passkey.delete_credential(payload.get('id', ''))
    return {'ok': ok}


# --- TOTP (authenticator-app 2FA) ---------------------------------------------

@app.get('/totp', response_class=HTMLResponse)
async def totp_manage(request: Request, error: str | None = None,
                      _: None = Depends(require_auth)):
    if totp_mod.is_enabled():
        return templates.TemplateResponse(request, 'totp.html', {'enabled': True})
    secret = totp_mod.new_secret()  # pending until confirmed with a live code
    return templates.TemplateResponse(request, 'totp.html', {
        'enabled': False, 'secret': secret,
        'qr': totp_mod.qr_data_uri(secret), 'error': error,
    })


@app.post('/totp/enable')
async def totp_enable(request: Request, secret: str = Form(...), code: str = Form(...),
                      _: None = Depends(require_auth)):
    if not totp_mod.enable(secret, code):
        return RedirectResponse('/totp?error=1', status_code=303)
    return RedirectResponse('/totp', status_code=303)


@app.post('/totp/disable')
async def totp_disable(request: Request, _: None = Depends(require_auth)):
    totp_mod.disable()
    return RedirectResponse('/totp', status_code=303)


@app.get('/', response_class=HTMLResponse)
async def home(request: Request, _: None = Depends(require_auth)):
    return templates.TemplateResponse(request, 'dashboard.html')


# --- Newsletter manager (backed by the Rust service's admin API) --------------

async def _newsletter_render(request: Request, flash: str | None = None, flash_kind: str = 'ok'):
    try:
        data = await nl.fetch()
        try:
            post_list = await nl.posts()
        except Exception:
            post_list = []
        ctx = {
            'stats': data.get('stats', {}),
            'subscribers': data.get('subscribers', []),
            'sends': data.get('sends', []),
            'posts': post_list,
            'error': None,
        }
    except Exception as e:
        logging.warning('newsletter admin fetch failed: %s', e)
        ctx = {'stats': {}, 'subscribers': [], 'sends': [], 'posts': [], 'error': str(e)}
    ctx['flash'] = flash
    ctx['flash_kind'] = flash_kind
    return templates.TemplateResponse(request, 'partials/newsletter.html', ctx)


async def _blog_render(request: Request, flash: str | None = None, flash_kind: str = 'ok'):
    try:
        ctx = {'posts': blog_mod.load_posts(), 'error': None}
    except Exception as e:
        logging.warning('blog admin fetch failed: %s', e)
        ctx = {'posts': [], 'error': str(e)}
    ctx['preview_user'] = blog_mod.DRAFT_USER
    ctx['preview_set'] = blog_mod.preview_password_set()
    ctx['flash'] = flash
    ctx['flash_kind'] = flash_kind
    return templates.TemplateResponse(request, 'partials/blog.html', ctx)


@app.get('/api/blog', response_class=HTMLResponse)
async def api_blog(request: Request, _: None = Depends(require_auth)):
    return await _blog_render(request)


@app.post('/api/blog/publish', response_class=HTMLResponse)
async def api_blog_publish(request: Request, slug: str = Form(...), _: None = Depends(require_auth)):
    try:
        blog_mod.set_published(slug.strip(), True)
        return await _blog_render(request, f'Published {slug}.', 'ok')
    except Exception as e:
        return await _blog_render(request, f'Publish failed: {e}', 'err')


@app.post('/api/blog/preview-password', response_class=HTMLResponse)
async def api_blog_preview_password(request: Request, password: str = Form(...), _: None = Depends(require_auth)):
    # Same hash file as the jacobstephens.net tab: one password opens drafts on
    # both blogs, so setting it here replaces it there too.
    try:
        await run_in_threadpool(blog_mod.set_preview_password, password)
        return await _blog_render(request, 'Draft preview password set for both blogs.', 'ok')
    except Exception as e:
        return await _blog_render(request, f'Could not set the password: {e}', 'err')


@app.post('/api/blog/unpublish', response_class=HTMLResponse)
async def api_blog_unpublish(request: Request, slug: str = Form(...), _: None = Depends(require_auth)):
    try:
        blog_mod.set_published(slug.strip(), False)
        return await _blog_render(request, f'Unpublished {slug}.', 'ok')
    except Exception as e:
        return await _blog_render(request, f'Unpublish failed: {e}', 'err')


async def _jsnet_render(request: Request, flash: str | None = None, flash_kind: str = 'ok'):
    try:
        ctx = {
            'posts': jsnet_mod.load_posts(),
            'state': jsnet_mod.site_state(),
            'site_url': jsnet_mod.SITE_URL,
            'preview_user': jsnet_mod.DRAFT_USER,
            'preview_set': jsnet_mod.preview_password_set(),
            'error': None,
        }
    except Exception as e:
        logging.warning('jacobstephens.net admin fetch failed: %s', e)
        ctx = {
            'posts': [],
            'state': {'ok': False, 'dirty': [], 'reason': ''},
            'site_url': jsnet_mod.SITE_URL,
            'preview_user': jsnet_mod.DRAFT_USER,
            'preview_set': False,
            'error': str(e),
        }
    ctx['flash'] = flash
    ctx['flash_kind'] = flash_kind
    return templates.TemplateResponse(request, 'partials/jsnet.html', ctx)


@app.get('/api/jsnet', response_class=HTMLResponse)
async def api_jsnet(request: Request, _: None = Depends(require_auth)):
    return await _jsnet_render(request)


@app.post('/api/jsnet/publish', response_class=HTMLResponse)
async def api_jsnet_publish(request: Request, slug: str = Form(...), _: None = Depends(require_auth)):
    try:
        # publish.py rewrites the site and the push talks to GitHub, so keep
        # both off the event loop.
        await run_in_threadpool(jsnet_mod.set_published, slug.strip(), True)
        return await _jsnet_render(request, f'Published {slug}, committed and pushed.', 'ok')
    except Exception as e:
        return await _jsnet_render(request, f'Publish failed: {e}', 'err')


@app.post('/api/jsnet/unpublish', response_class=HTMLResponse)
async def api_jsnet_unpublish(request: Request, slug: str = Form(...), _: None = Depends(require_auth)):
    try:
        await run_in_threadpool(jsnet_mod.set_published, slug.strip(), False)
        return await _jsnet_render(request, f'{slug} is a draft again, committed and pushed.', 'ok')
    except Exception as e:
        return await _jsnet_render(request, f'Unpublish failed: {e}', 'err')


@app.post('/api/jsnet/preview-password', response_class=HTMLResponse)
async def api_jsnet_preview_password(request: Request, password: str = Form(...), _: None = Depends(require_auth)):
    try:
        await run_in_threadpool(jsnet_mod.set_preview_password, password)
        # Deliberately says nothing about the value itself.
        return await _jsnet_render(request, 'Draft preview password updated.', 'ok')
    except Exception as e:
        return await _jsnet_render(request, f'Could not set the password: {e}', 'err')


@app.get('/api/newsletter', response_class=HTMLResponse)
async def api_newsletter(request: Request, _: None = Depends(require_auth)):
    return await _newsletter_render(request)


async def _gpt_image_render(request: Request, flash: str | None = None, flash_kind: str = 'ok'):
    try:
        ctx = gpt_image_mod.stats()
    except Exception as e:
        logging.warning('inkvoke stats failed: %s', e)
        ctx = {
            'total_attempts': 0,
            'successes': 0,
            'failures': 0,
            'unique_emails': 0,
            'honeypots': 0,
            'recent': [],
            'gallery_items': [],
            'gallery_total': 0,
            'gallery_visible': 0,
            'gallery_hidden': 0,
            'gallery_manifest': str(getattr(gpt_image_mod, 'GALLERY_MANIFEST', '')),
            'public_base': getattr(gpt_image_mod, 'PUBLIC_BASE', 'https://inkvoke.dev'),
            'path': str(getattr(gpt_image_mod, 'TRIALS_PATH', '')),
            'error': str(e),
        }
    ctx['flash'] = flash
    ctx['flash_kind'] = flash_kind
    return templates.TemplateResponse(request, 'partials/gpt_image.html', ctx)


@app.get('/api/gpt-image', response_class=HTMLResponse)
async def api_gpt_image(request: Request, _: None = Depends(require_auth)):
    return await _gpt_image_render(request)


async def _llm_spend_render(request: Request):
    try:
        ctx = llm_spend_mod.stats()
    except Exception as e:
        logging.warning('llm spend stats failed: %s', e)
        ctx = {
            'total_usd': 0.0,
            'request_count': 0,
            'input_tokens': 0,
            'output_tokens': 0,
            'cached_input_tokens': 0,
            'alert_threshold_usd': 5.0,
            'remaining_to_alert': 5.0,
            'over_alert': False,
            'alerted_5usd': False,
            'model': 'gpt-5.6-luna',
            'note': '',
            'path': str(getattr(llm_spend_mod, 'SPEND_PATH', '')),
            'updated_at': 0,
            'last_request': None,
            'recent': [],
            'error': str(e),
        }
    return templates.TemplateResponse(request, 'partials/llm_spend.html', ctx)


@app.get('/api/llm-spend', response_class=HTMLResponse)
async def api_llm_spend(request: Request, _: None = Depends(require_auth)):
    return await _llm_spend_render(request)


@app.post('/api/gpt-image/gallery/show', response_class=HTMLResponse)
async def api_gpt_image_gallery_show(request: Request, id: str = Form(...),
                                    _: None = Depends(require_auth)):
    try:
        item = gpt_image_mod.set_gallery_hidden(id.strip(), False)
        label = item.get('id') or id
        return await _gpt_image_render(request, f'Showing {label} in the public gallery.', 'ok')
    except Exception as e:
        return await _gpt_image_render(request, f'Show failed: {e}', 'err')


@app.post('/api/gpt-image/gallery/hide', response_class=HTMLResponse)
async def api_gpt_image_gallery_hide(request: Request, id: str = Form(...),
                                    _: None = Depends(require_auth)):
    try:
        item = gpt_image_mod.set_gallery_hidden(id.strip(), True)
        label = item.get('id') or id
        return await _gpt_image_render(request, f'Hid {label} from the public gallery.', 'ok')
    except Exception as e:
        return await _gpt_image_render(request, f'Hide failed: {e}', 'err')


@app.post('/api/newsletter/send', response_class=HTMLResponse)
async def api_newsletter_send(request: Request, slug: str = Form(...),
                              force: str = Form(''), _: None = Depends(require_auth)):
    try:
        res = await nl.send(slug.strip(), force=bool(force))
        return await _newsletter_render(request, res.get('message', 'Send started.'), 'ok')
    except Exception as e:
        return await _newsletter_render(request, f'Send failed: {e}', 'err')


@app.post('/api/newsletter/unsubscribe', response_class=HTMLResponse)
async def api_newsletter_unsubscribe(request: Request, email: str = Form(...),
                                     _: None = Depends(require_auth)):
    try:
        res = await nl.unsubscribe(email.strip())
        n = res.get('affected', 0)
        return await _newsletter_render(request, f'Unsubscribed {email} ({n} row).', 'ok')
    except Exception as e:
        return await _newsletter_render(request, f'Failed: {e}', 'err')


@app.post('/api/newsletter/delete', response_class=HTMLResponse)
async def api_newsletter_delete(request: Request, email: str = Form(...),
                                _: None = Depends(require_auth)):
    try:
        res = await nl.delete(email.strip())
        n = res.get('affected', 0)
        return await _newsletter_render(request, f'Deleted {email} ({n} row).', 'ok')
    except Exception as e:
        return await _newsletter_render(request, f'Failed: {e}', 'err')


@app.post('/api/newsletter/add', response_class=HTMLResponse)
async def api_newsletter_add(request: Request, email: str = Form(...), _: None = Depends(require_auth)):
    try:
        res = await nl.add(email.strip())
        return await _newsletter_render(request, res.get('message', 'Added.'), 'ok' if res.get('ok') else 'err')
    except Exception as e:
        return await _newsletter_render(request, f'Add failed: {e}', 'err')


@app.get('/api/newsletter/sent/{send_id}', response_class=HTMLResponse)
async def api_newsletter_sent(request: Request, send_id: int, _: None = Depends(require_auth)):
    try:
        return HTMLResponse(await nl.sent_html(send_id))
    except Exception as e:
        return HTMLResponse(f'<p style="font-family:sans-serif">Could not load the sent email: {e}</p>', status_code=502)


@app.get('/api/newsletter/export.csv')
async def api_newsletter_export(request: Request, _: None = Depends(require_auth)):
    import csv
    import io
    data = await nl.fetch()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['email', 'status', 'created_at', 'confirmed_at', 'unsubscribed_at'])
    for s in data.get('subscribers', []):
        w.writerow([s.get('email'), s.get('status'), s.get('created_at'),
                    s.get('confirmed_at'), s.get('unsubscribed_at')])
    return Response(content=buf.getvalue(), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="newsletter-subscribers.csv"'})


Audience = Literal['stephens', 'games']


@app.get('/newsletter/compose', response_class=HTMLResponse)
async def newsletter_compose(request: Request, audience: Audience = Query('stephens', alias='list'),
                             _: None = Depends(require_auth)):
    data = {}
    if audience == 'games':
        try:
            data = await nl.fetch(audience)
        except Exception:
            raise HTTPException(503, 'The Games list is unavailable. Please try again later.')
    return templates.TemplateResponse(request, 'compose.html', {
        'audience': audience, 'stats': data.get('stats'), 'sends': data.get('sends', []),
    })


@app.post('/newsletter/compose/seed')
async def newsletter_compose_seed(request: Request, slug: str = Form(...), _: None = Depends(require_auth)):
    try:
        return JSONResponse(await nl.compose_seed(slug.strip()))
    except Exception as e:
        return JSONResponse({'ok': False, 'message': str(e)}, status_code=502)


@app.post('/newsletter/compose/preview', response_class=HTMLResponse)
async def newsletter_compose_preview(request: Request, audience: Audience = Form(...),
                                     body_html: str = Form(''), _: None = Depends(require_auth)):
    try:
        return HTMLResponse(await nl.preview(body_html, audience))
    except Exception as e:
        return HTMLResponse(f'<p style="font-family:sans-serif;color:#a3372a">Preview failed: {e}</p>', status_code=502)


@app.post('/newsletter/compose/send')
async def newsletter_compose_send(request: Request, audience: Audience = Form(...),
                                  delivery: Literal['test', 'confirmed'] = Form(...),
                                  subject: str = Form(''), body_html: str = Form(''),
                                  test_email: str = Form(''), _: None = Depends(require_auth)):
    test_email = test_email.strip()
    # The service interprets an empty test address as a broadcast.
    if (delivery == 'test') != bool(test_email):
        return JSONResponse({'ok': False, 'message': 'Check the test address and delivery method.'}, status_code=400)
    try:
        if audience == 'games':
            # Earlier service versions default an unrecognized list to the blog.
            data = await nl.fetch(audience)
            if delivery == 'confirmed' and not data['stats']['confirmed']:
                return JSONResponse({'ok': False, 'message': 'No confirmed Games subscribers yet.'})
        return JSONResponse(await nl.send_html(audience, subject, body_html, test_email))
    except Exception as e:
        return JSONResponse({'ok': False, 'message': str(e)}, status_code=502)


def _tools_token(request: Request) -> str:
    """Read a feed token from `Authorization: Bearer <t>` or `?token=<t>`."""
    auth = request.headers.get('authorization', '')
    if auth.startswith('Bearer '):
        return auth[7:].strip()
    return request.query_params.get('token', '')


@app.get('/stack', response_class=HTMLResponse)
@app.get('/tools', response_class=HTMLResponse)
async def tools_private(request: Request, _: None = Depends(require_auth)):
    # The full private tools page (private repo names + the 'Where to focus next' gap
    # analysis). HUMAN/session only — the gap analysis is a private self-guide and is
    # never exposed to the token feed. Generated into data/tools-private.html.
    p = BASE_DIR / 'data' / 'tools-private.html'
    if not p.exists():
        return HTMLResponse('<p>Private tools view not generated yet.</p>', status_code=503)
    return HTMLResponse(p.read_text())


@app.get('/stack.md')
async def stack_feed(request: Request):
    # LLM-friendly Markdown feed for an AI agent. With a valid bearer token (or a
    # logged-in session): the PRIVATE feed — private repo NAMES + tech distribution.
    # With NO token: the PUBLIC feed — aggregate only, no private names. WRONG token = 401.
    # ?download=1 forces a file download.
    tok = _tools_token(request)
    if tok:
        if not (TOOLS_FEED_TOKEN and secrets.compare_digest(tok, TOOLS_FEED_TOKEN)):
            raise HTTPException(status_code=401, detail='invalid tools feed token')
        name = 'tools-feed.md'          # authorized: private names
    elif is_authenticated(request):
        name = 'tools-feed.md'          # logged-in human: private names
    else:
        name = 'tools-public.md'        # no token: public aggregate, no names
    p = BASE_DIR / 'data' / name
    if not p.exists():
        raise HTTPException(status_code=503, detail='stack feed not generated yet')
    headers = ({'Content-Disposition': 'attachment; filename="jacob-stephens-stack.md"'}
               if request.query_params.get('download') else {})
    return Response(content=p.read_text(), media_type='text/markdown; charset=utf-8', headers=headers)


@app.get('/api/accounts', response_class=HTMLResponse)
async def api_accounts(request: Request, _: None = Depends(require_auth)):
    async def load():
        results = await gather_safely([a.accounts for a in ADAPTERS])
        sections = []
        for adapter, res in zip(ADAPTERS, results):
            sections.append({
                'name': adapter.LABEL,
                'activity_label': getattr(adapter, 'ACTIVITY', None),
                'accounts': [] if isinstance(res, Exception) else res,
                'error': str(res) if isinstance(res, Exception) else None,
            })
        return sections
    sections = await cached('accounts', load)
    return templates.TemplateResponse(request, 'partials/accounts.html', {'sections': sections})


@app.get('/api/signups', response_class=HTMLResponse)
async def api_signups(request: Request, _: None = Depends(require_auth)):
    async def load():
        results = await gather_safely([a.recent_signups for a in ADAPTERS])
        signups = []
        for adapter, res in zip(ADAPTERS, results):
            if isinstance(res, Exception):
                continue
            signups.extend(res)
        signups.sort(key=lambda s: (s.created_at or ''), reverse=True)
        return signups[:50]
    signups = await cached('signups', load)
    return templates.TemplateResponse(request, 'partials/signups.html', {'signups': signups})


@app.get('/api/health', response_class=HTMLResponse)
async def api_health(request: Request, _: None = Depends(require_auth)):
    async def load():
        return await gather_safely([a.health for a in ADAPTERS])
    rows = await cached('health', load)
    # Coerce exceptions into a placeholder row
    safe = []
    for adapter, r in zip(ADAPTERS, rows):
        if isinstance(r, Exception):
            from .data import Health
            safe.append(Health(app=adapter.LABEL, db_reachable=False, db_error=str(r)))
        else:
            safe.append(r)
    return templates.TemplateResponse(request, 'partials/health.html', {'rows': safe})


@app.get('/api/storage', response_class=HTMLResponse)
async def api_storage(request: Request, _: None = Depends(require_auth)):
    async def load():
        return await gather_safely([a.storage for a in ADAPTERS])
    rows = await cached('storage', load)
    safe = []
    for adapter, r in zip(ADAPTERS, rows):
        if isinstance(r, Exception):
            from .data import Storage
            safe.append(Storage(app=adapter.LABEL))
        else:
            safe.append(r)
    return templates.TemplateResponse(request, 'partials/storage.html', {'rows': safe})


@app.get('/api/system', response_class=HTMLResponse)
async def api_system(request: Request, _: None = Depends(require_auth)):
    # Cheap procfs reads; cache briefly so rapid refreshes don't re-stat disks.
    stats = await cached('system', lambda: asyncio.to_thread(system.collect))
    return templates.TemplateResponse(request, 'partials/system.html', {'s': stats})


@app.get('/api/uptime', response_class=HTMLResponse)
async def api_uptime(request: Request, _: None = Depends(require_auth)):
    state = await uptime.all_state()
    alerts = await uptime.recent_alerts(50)
    return templates.TemplateResponse(request, 'partials/uptime.html', {'state': state, 'alerts': alerts})


@app.post('/api/uptime/check-now')
async def api_uptime_check_now(_: None = Depends(require_auth)):
    await uptime.run_once()
    return {'ok': True}


@app.post('/api/refresh')
async def api_refresh(_: None = Depends(require_auth)):
    _cache.clear()
    return {'ok': True}


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    # If require_auth threw a 303, honor it as a redirect; otherwise fall back to
    # FastAPI's default handler (re-raising here would turn every 4xx into a 500).
    if exc.status_code == 303 and 'Location' in (exc.headers or {}):
        return RedirectResponse(exc.headers['Location'], status_code=303)
    return await default_http_exception_handler(request, exc)
